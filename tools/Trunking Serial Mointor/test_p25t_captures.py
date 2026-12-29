# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The RadioFoundry Authors
"""Radio-free tests for persistent P25T capture comparison."""
import csv
import io
import json
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p25t_dashboard_server as dashboard
from p25t_capture_store import CaptureComparisonError, CaptureStore, analyse_capture, compare_captures


IDENTITY = {
    "rfss": 2, "site": 16, "wacn": 0xABCDE, "sysid": 0x2A5,
    "nac": 0x293, "cc": 0, "cc_hz": 851033125,
}


def sample(t=0, blocks=10, crc=1, rssi=-80, p2=1, p2_crc=0, p2_voice=0,
           voice_bad=1, voice_concealed=0, voice_underruns=0, voice_overflows=0,
           voice_bits=0):
    return {
        "t": t, "timestamp": t, "state": 2, "on": 1, **IDENTITY,
        "blocks": blocks, "crc_fail": crc, "crc_taken": 0, "cc_lost": 0,
        "hunts": 0, "fallback": 0, "wrong_sys": 0, "retunes": 0,
        "untuned": 0, "skips": 0, "rssi_dbm": rssi,
        "p2_sync_misses": p2, "p2_crc_fail": p2_crc, "p2_voice_bad": p2_voice,
        "p25v.bad": voice_bad, "p25v.concealed": voice_concealed,
        "p25v.underruns": voice_underruns, "p25v.overflows": voice_overflows,
        "p25v.bit_errors": voice_bits,
    }


def record(store, label, firmware="A", mode="live", samples=None, identity=None,
           site_id="002-16", site_changes=0):
    identity = dict(identity or IDENTITY)
    capture_id = store.create_capture({
        "label": label, "mode": mode, "site_id": site_id,
        "site_identity": identity, "firmware": {"board": "test-radio", "release": firmware},
        "notes": label + " notes",
    }, 0.0)
    if site_changes:
        store.update_capture(capture_id, 0.0, site_changes=site_changes)
    for index, item in enumerate(samples if samples is not None else [sample(0), sample(1, blocks=20, crc=2)]):
        store.append_sample(capture_id, item, float(index + 1), duration=float(index + 1),
                            site_identity=identity, site_id=site_id, site_changes=site_changes)
    store.update_capture(capture_id, float(len(samples or [sample(0), sample(1)])) + 1,
                         status="stopped", ended_at=float(len(samples or [sample(0), sample(1)])) + 1)
    return capture_id


def engine_views():
    values = {key: "1" for key in dashboard.P25_ENGINE_KEYS}
    values.update({"p25.rx_calls": "4", "p25.voice_bad": "7"})
    return values


def live_views(blocks=10, crc=1, p2=1, voice_bad=1, rssi=-80, site=16):
    values = {key: 0 for key in dashboard.P25_KEYS}
    values.update({
        "state": 2, "on": 1, "rfss": 2, "site": site, "wacn": 0xABCDE,
        "sysid": 0x2A5, "nac": 0x293, "cc": 0, "cc_hz": 851033125,
        "blocks": blocks, "crc_fail": crc, "p2_sync_misses": p2,
    })
    p25 = {"p25t." + key: str(value) for key, value in values.items()}
    voice = {
        "p25v.built": "1", "p25v.bad": str(voice_bad), "p25v.concealed": "0",
        "p25v.underruns": "0", "p25v.overflows": "0", "p25v.bit_errors": "0",
    }
    return p25, {"rssi_dbm": str(rssi)}, voice


class CaptureStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tempdir.name) / "captures.sqlite3")

    def tearDown(self):
        self.tempdir.cleanup()

    def test_sqlite_survives_store_instances_and_server_style_reopen(self):
        store = CaptureStore(self.path)
        capture_id = record(store, "firmware A")
        store.close()
        reopened = CaptureStore(self.path)
        try:
            capture = reopened.get_capture(capture_id)
            self.assertEqual(capture["label"], "firmware A")
            self.assertEqual(capture["site_id"], "002-16")
            self.assertEqual(capture["firmware_version"], "A")
            self.assertEqual(capture["sample_count"], 2)
            self.assertEqual(len(capture["samples"]), 2)
            self.assertEqual(reopened.list_captures()[0]["id"], capture_id)
        finally:
            reopened.close()

    def test_model_start_update_stop_and_restart_persistence(self):
        model = dashboard.DashboardModel(capture_db_path=self.path, clock=lambda: 1.0)
        p25, core, voice = live_views()
        model.update(p25, core, voice=voice, version={"board": "test-radio", "release": "A"}, now=1.0)
        started = model.start_capture(now=1.0, metadata={"label": "before", "site_id": "002-16", "notes": "first"})
        capture_id = started["capture_id"]
        p25, core, voice = live_views(blocks=20, crc=2, p2=2, voice_bad=2)
        model.update(p25, core, voice=voice, version={"board": "test-radio", "release": "A"}, now=2.0)
        model.update(p25, core, voice=voice, version={"board": "test-radio", "release": "A"}, now=3.0)
        stopped = model.stop_capture(now=4.0)
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["persisted_sample_count"], 2)
        model.capture_store.close()
        reopened = dashboard.DashboardModel(capture_db_path=self.path, clock=lambda: 5.0)
        try:
            saved = reopened.saved_capture(capture_id)
            self.assertEqual(saved["label"], "before")
            self.assertEqual(saved["notes"], "first")
            self.assertEqual(saved["site_id"], "002-16")
            self.assertEqual(saved["sample_count"], 2)
            self.assertEqual(saved["samples"][-1]["p2_sync_misses"], 2)
            self.assertEqual(saved["samples"][-1]["p25v.bad"], 2)
        finally:
            reopened.capture_store.close()

    def test_interrupted_active_capture_is_explicit_after_reopen(self):
        store = CaptureStore(self.path)
        capture_id = store.create_capture({"label": "active", "mode": "live"}, 1.0)
        store.append_sample(capture_id, sample(1), 1.0, site_identity=IDENTITY, site_id="002-16")
        store.close()
        reopened = CaptureStore(self.path)
        try:
            self.assertEqual(reopened.recover_interrupted(2.0), 1)
            capture = reopened.get_capture(capture_id)
            self.assertEqual(capture["status"], "stopped")
            self.assertTrue(capture["interrupted"])
            self.assertEqual(capture["sample_count"], 1)
        finally:
            reopened.close()

    def test_firmware_change_count_is_cumulative_and_survives_restart(self):
        model = dashboard.DashboardModel(capture_db_path=self.path, clock=lambda: 1.0)
        p25, core, voice = live_views()
        model.update(p25, core, voice=voice, version={"board": "test-radio", "release": "A"}, now=1.0)
        capture_id = model.start_capture(now=1.0)["capture_id"]
        try:
            for now, release, expected in ((2.0, "A", 0), (3.0, "B", 1), (4.0, "B", 1), (5.0, "B", 1)):
                p25, core, voice = live_views(blocks=now * 10)
                model.update(
                    p25, core, voice=voice,
                    version={"board": "test-radio", "release": release}, now=now,
                )
                saved = model.saved_capture(capture_id, include_samples=False)
                self.assertEqual(saved["firmware_changes"], expected)
            model.stop_capture(now=6.0)
            model.close()
            reopened = CaptureStore(self.path)
            try:
                changed = reopened.get_capture(capture_id)
                self.assertEqual(changed["firmware_changes"], 1)
                self.assertEqual(changed["firmware_version"], "B")
                valid = record(reopened, "valid", firmware="A")
                with self.assertRaises(CaptureComparisonError) as raised:
                    compare_captures(changed, reopened.get_capture(valid))
                self.assertEqual(raised.exception.code, "firmware_changed")
            finally:
                reopened.close()
        finally:
            model.close()

    def test_active_paused_and_interrupted_captures_are_rejected(self):
        store = CaptureStore(self.path)
        try:
            valid = record(store, "valid")
            active = record(store, "active", samples=[sample(0), sample(1)])
            store.update_capture(active, 3.0, status="capturing", ended_at=None)
            with self.assertRaises(CaptureComparisonError) as raised:
                compare_captures(store.get_capture(valid), store.get_capture(active))
            self.assertEqual(raised.exception.code, "capture_not_stopped")
            store.update_capture(active, 4.0, status="paused")
            with self.assertRaises(CaptureComparisonError) as raised:
                compare_captures(store.get_capture(valid), store.get_capture(active))
            self.assertEqual(raised.exception.code, "capture_not_stopped")
            store.update_capture(active, 5.0, status="stopped", interrupted=1)
            with self.assertRaises(CaptureComparisonError) as raised:
                compare_captures(store.get_capture(valid), store.get_capture(active))
            self.assertEqual(raised.exception.code, "capture_interrupted")
        finally:
            store.close()

    def test_empty_and_insufficient_captures_are_inconclusive(self):
        store = CaptureStore(self.path)
        try:
            valid = record(store, "valid")
            empty = record(store, "empty", samples=[])
            one_sample = record(store, "one", samples=[sample(0)])
            same_timestamp = record(store, "same time", samples=[sample(0), sample(0)])
            zero_duration = record(store, "zero duration", samples=[sample(0), sample(1)])
            store.update_capture(zero_duration, 3.0, duration=0.0)
            for capture_id, reason in (
                (empty, "no samples"),
                (one_sample, "fewer than two valid samples"),
                (same_timestamp, "no positive observed time span"),
                (zero_duration, "no positive duration"),
            ):
                result = compare_captures(store.get_capture(valid), store.get_capture(capture_id))
                self.assertEqual(result["verdict"], "inconclusive")
                self.assertEqual(result["score"], 0.0)
                self.assertIn(reason, result["verdict_reason"])
        finally:
            store.close()

    def test_site_mismatch_and_site_changes_are_rejected(self):
        store = CaptureStore(self.path)
        try:
            first = record(store, "first")
            other = record(store, "other", identity=dict(IDENTITY, site=17), site_id="002-17")
            with self.assertRaises(CaptureComparisonError) as raised:
                compare_captures(store.get_capture(first), store.get_capture(other))
            self.assertEqual(raised.exception.code, "site_mismatch")
            changed = record(store, "changed", site_changes=1)
            with self.assertRaises(CaptureComparisonError) as raised:
                compare_captures(store.get_capture(first), store.get_capture(changed))
            self.assertEqual(raised.exception.code, "site_changed")
        finally:
            store.close()

    def test_matching_supplied_site_id_does_not_replace_unknown_observed_identity(self):
        store = CaptureStore(self.path)
        try:
            first = record(store, "first")
            second = record(store, "second")
            for capture_id in (first, second):
                store.update_capture(
                    capture_id, 10.0, site_identity={}, site_id="002-16",
                )
            with self.assertRaises(CaptureComparisonError) as raised:
                compare_captures(store.get_capture(first), store.get_capture(second))
            self.assertEqual(raised.exception.code, "unknown_site")
            self.assertIn("known observed RFSS/site identity", str(raised.exception))
        finally:
            store.close()

    def test_one_unknown_observed_site_identity_is_rejected(self):
        store = CaptureStore(self.path)
        try:
            known = record(store, "known")
            unknown = record(store, "unknown")
            store.update_capture(unknown, 10.0, site_identity={}, site_id="002-16")
            for baseline, current in ((known, unknown), (unknown, known)):
                with self.subTest(baseline=baseline, current=current):
                    with self.assertRaises(CaptureComparisonError) as raised:
                        compare_captures(store.get_capture(baseline), store.get_capture(current))
                    self.assertEqual(raised.exception.code, "unknown_site")
        finally:
            store.close()

    def test_counter_reset_and_missing_samples_are_not_silently_zero(self):
        samples = [sample(0, crc=10), sample(1, crc=2), sample(2, crc=None), sample(3, crc=5)]
        for item in samples:
            item.pop("p2_sync_misses", None)
        capture = {
            "samples": samples,
            "site_identity": IDENTITY, "site_id": "002-16", "mode": "live",
        }
        analysis = analyse_capture(capture)
        crc = analysis["counter_metrics"]["crc_fail"]
        self.assertEqual(crc["resets"], 1)
        self.assertEqual(crc["missing_samples"], 1)
        self.assertTrue(crc["has_gaps"])
        self.assertGreaterEqual(crc["delta"], 0)
        self.assertIsNone(analysis["counter_metrics"]["p2_sync_misses"]["rate_per_s"])

    def test_live_and_demo_cannot_be_a_baseline_for_each_other(self):
        store = CaptureStore(self.path)
        try:
            live = record(store, "live", mode="live")
            demo = record(store, "demo", mode="demo")
            with self.assertRaises(CaptureComparisonError) as raised:
                compare_captures(store.get_capture(live), store.get_capture(demo))
            self.assertEqual(raised.exception.code, "mode_mismatch")
        finally:
            store.close()

    def test_verdict_score_and_metric_deltas_are_transparent(self):
        store = CaptureStore(self.path)
        try:
            baseline = record(store, "baseline", samples=[sample(0, crc=1, rssi=-90), sample(1, blocks=20, crc=2, rssi=-90)])
            worse = record(store, "worse", firmware="B", samples=[sample(0, crc=5, rssi=-100, p2=4, voice_bad=5), sample(1, blocks=20, crc=10, rssi=-100, p2=8, voice_bad=10)])
            result = compare_captures(store.get_capture(baseline), store.get_capture(worse))
            self.assertEqual(result["verdict"], "worse")
            self.assertLess(result["score"], 0)
            crc = next(item for item in result["metrics"] if item["key"] == "crc_fail")
            self.assertEqual(crc["baseline"], 1)
            self.assertEqual(crc["current"], 5)
            self.assertEqual(crc["delta"], 4)
            self.assertEqual(crc["outcome"], "worse")
            self.assertIn("score_formula", result)
            self.assertIn("PCM audio capture", " ".join(result["limitations"]))
            self.assertIn("SDRTrunk", " ".join(result["limitations"]))
            better = compare_captures(store.get_capture(worse), store.get_capture(baseline))
            self.assertEqual(better["verdict"], "better")
            self.assertGreater(better["score"], 0)
            same = compare_captures(store.get_capture(baseline), store.get_capture(baseline))
            self.assertEqual(same["verdict"], "inconclusive")
            self.assertEqual(same["score"], 0)
        finally:
            store.close()

    def test_missing_metrics_are_reported_not_invented(self):
        store = CaptureStore(self.path)
        try:
            first = record(store, "first", samples=[sample(0), sample(1)])
            second_samples = [sample(0), sample(1)]
            for item in second_samples:
                for key in ("p2_sync_misses", "p2_crc_fail", "p2_voice_bad", "p25v.bad", "p25v.concealed", "p25v.underruns", "p25v.overflows", "p25v.bit_errors"):
                    item.pop(key, None)
            second = record(store, "second", samples=second_samples)
            result = compare_captures(store.get_capture(first), store.get_capture(second))
            missing = next(item for item in result["metrics"] if item["key"] == "p2_sync_misses")
            self.assertEqual(missing["outcome"], "missing")
            self.assertIsNone(missing["current"])
            self.assertNotIn("p2_sync_misses", store.get_capture(second)["samples"][0])
        finally:
            store.close()

    def test_engine_samples_and_csv_survive_reopen_and_old_samples_stay_blank(self):
        model = dashboard.DashboardModel(capture_db_path=self.path, clock=lambda: 1.0)
        p25, core, voice = live_views()
        model.update(p25, core, voice=voice, engine=engine_views(), now=1.0)
        capture_id = model.start_capture(now=1.0)["capture_id"]
        model.update(p25, core, voice=voice, engine=engine_views(), now=2.0)
        model.update(
            p25, core, voice={}, engine={},
            view_errors={"p25_voice": "voice unavailable"}, now=3.0,
        )
        model.stop_capture(now=4.0)
        saved = model.saved_capture(capture_id)
        self.assertEqual(saved["samples"][0]["p25.rx_calls"], 4)
        self.assertIsNone(saved["samples"][-1]["p25.on"])
        self.assertEqual(saved["samples"][-1]["voice_view_error"], "voice unavailable")
        rows = list(csv.DictReader(io.StringIO(model.saved_capture_csv(capture_id))))
        self.assertEqual(rows[0]["p25.rx_calls"], "4")
        self.assertEqual(rows[-1]["p25.on"], "")
        self.assertEqual(rows[-1]["voice_view_error"], "voice unavailable")
        model.close()
        reopened = CaptureStore(self.path)
        try:
            persisted = reopened.get_capture(capture_id)
            self.assertEqual(persisted["samples"][0]["p25.voice_bad"], 7)
            old_row = next(csv.DictReader(io.StringIO(dashboard.capture_csv([sample(0)]))))
            for key in dashboard.P25_ENGINE_KEYS:
                self.assertEqual(old_row[key], "")
            analysis = analyse_capture({"samples": [sample(0)]})
            self.assertIsNone(analysis["counter_metrics"]["p25.rx_calls"]["rate_per_s"])
        finally:
            reopened.close()


class CaptureHttpTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tempdir.name) / "http-captures.sqlite3")
        self.model = dashboard.DashboardModel(capture_db_path=self.path, clock=lambda: 1.0)
        self.server = dashboard.DashboardServer(("127.0.0.1", 0), self.model)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tempdir.cleanup()

    def request(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = Request(self.base + path, data=data, method=method,
                          headers={"Content-Type": "application/json"} if data else {})
        with urlopen(request, timeout=2) as response:
            return response.status, response.headers, response.read()

    def test_capture_start_stop_list_detail_csv_and_compare_apis(self):
        p25, core, voice = live_views()
        self.model.update(p25, core, voice=voice, version={"board": "test-radio", "release": "A"}, now=1.0)
        status, _, body = self.request("POST", "/api/captures/start", {
            "label": "HTTP A", "site_id": "002-16", "notes": "loopback", "mode": "live",
        })
        self.assertEqual(status, 200)
        capture_id = json.loads(body)["capture"]["id"]
        p25, core, voice = live_views(blocks=20, crc=2, p2=2, voice_bad=2)
        self.model.update(p25, core, voice=voice, version={"board": "test-radio", "release": "A"}, now=2.0)
        self.model.update(p25, core, voice=voice, version={"board": "test-radio", "release": "A"}, now=3.0)
        status, _, body = self.request("POST", "/api/captures/stop", {"mode": "live", "notes": "done"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["capture"]["status"], "stopped")
        _, _, body = self.request("GET", "/api/captures")
        self.assertEqual(json.loads(body)["captures"][0]["id"], capture_id)
        _, _, body = self.request("GET", "/api/captures/%d" % capture_id)
        detail = json.loads(body)["capture"]
        self.assertEqual(detail["label"], "HTTP A")
        self.assertEqual(detail["sample_count"], 2)
        _, headers, body = self.request("GET", "/api/captures/%d/csv" % capture_id)
        self.assertEqual(headers.get_content_type(), "text/csv")
        rows = list(csv.DictReader(io.StringIO(body.decode("utf-8"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["p2_sync_misses"], "2")
        second = record(self.model.capture_store, "HTTP B", firmware="B")
        _, _, body = self.request("GET", "/api/captures/compare?baseline_id=%d&current_id=%d" % (capture_id, second))
        comparison = json.loads(body)
        self.assertTrue(comparison["ok"])
        self.assertIn(comparison["verdict"], ("better", "worse", "inconclusive"))
        self.assertEqual(comparison["baseline_id"], capture_id)
        self.assertEqual(comparison["current_id"], second)

    def test_http_compare_rejects_mode_mismatch(self):
        live = record(self.model.capture_store, "live", mode="live")
        demo = record(self.model.capture_store, "demo", mode="demo")
        with self.assertRaises(HTTPError) as raised:
            self.request("GET", "/api/captures/compare?baseline_id=%d&current_id=%d" % (live, demo))
        self.assertEqual(raised.exception.code, 409)
        raised.exception.close()

    def test_http_missing_capture_is_404(self):
        with self.assertRaises(HTTPError) as raised:
            self.request("GET", "/api/captures/99999")
        self.assertEqual(raised.exception.code, 404)
        raised.exception.close()


if __name__ == "__main__":
    unittest.main()
