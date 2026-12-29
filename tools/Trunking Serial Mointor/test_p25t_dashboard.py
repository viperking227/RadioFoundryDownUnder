# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The RadioFoundry Authors
"""Radio-free tests for the P25T dashboard bridge."""
import csv
import io
import json
import shutil
import subprocess
import sys
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import p25t_dashboard_server as dashboard
import rfoundry_debug as debuglink


def make_views(state=2, blocks=10, failed=1, rssi=-80):
    values = {key: 0 for key in dashboard.P25_KEYS}
    values.update(state=state, on=1, cc=0, cc_hz=851033125, voice_hz=0,
                  rfss=1, site=2, wacn=0xABCDE, sysid=0x2A5, nac=0x293,
                  blocks=blocks, crc_fail=failed, crc_taken=failed)
    p25 = {"p25t." + key: str(value) for key, value in values.items()}
    return p25, {"rssi_dbm": str(rssi)}


def trunk_tx_views():
    return {"p25t.tx": "1", "p25t.burst_refused": "2", "p25t.p2_why": "255"}


def voice_views(tg=201, src=1001, dst=0, unit_call=0, enc=0, voice_hz=855512500):
    p25, core = make_views(state=3)
    p25.update({
        "p25t.tg": str(tg), "p25t.src": str(src), "p25t.dst": str(dst),
        "p25t.unit_call": str(unit_call), "p25t.enc": str(enc),
        "p25t.voice_hz": str(voice_hz),
    })
    return p25, core


def engine_views():
    return {
        "p25.on": "1", "p25.rx": "2", "p25.played": "3", "p25.enc": "0x1",
        "p25.src": "1001", "p25.dst": "0", "p25.nac": "0x293",
        "p25.run.rx_tgid": "201", "p25.rx_calls": "4", "p25.units": "5",
        "p25.voice": "6", "p25.voice_bad": "7", "p25.lc_fail": "8",
        "p25.es_fail": "9",
    }


def p25_voice_views():
    return {key: str(index + 1) for index, key in enumerate(dashboard.P25V_COUNTER_KEYS)}


class NormalizationTests(unittest.TestCase):
    def test_decimal_hex_rssi_and_crc_health(self):
        p25, core = make_views(blocks=8, failed=2, rssi=-91)
        p25["p25t.wacn"] = "0xABCDE"
        p25["p25t.tg"] = "201"
        p25["p25t.src"] = "1001"
        p25["p25t.dst"] = "0"
        p25["p25t.unit_call"] = "0"
        p25["p25t.enc"] = "1"
        state = dashboard.normalize_views(p25, core)
        self.assertEqual(state["state"], 2)
        self.assertEqual((state["tg"], state["src"], state["dst"], state["unit_call"], state["enc"]),
                         (201, 1001, 0, 0, 1))
        self.assertEqual(state["wacn"], 0xABCDE)
        self.assertEqual(state["rssi_dbm"], -91)
        self.assertEqual(state["crc_health"], 75.0)

    def test_bad_or_missing_values_stay_missing(self):
        p25, core = make_views()
        p25["p25t.blocks"] = "invalid"
        p25["p25t.crc_fail"] = "invalid"
        state = dashboard.normalize_views(p25, core)
        self.assertIsNone(state["blocks"])
        self.assertIsNone(state["crc_fail"])
        self.assertIsNone(state["crc_health"])
        self.assertIsNone(dashboard.normalize_views({}, {})["rssi_dbm"])

    def test_engine_values_and_missing_values(self):
        p25, core = make_views()
        engine = engine_views()
        engine["p25.nac"] = "invalid"
        state = dashboard.normalize_views(
            p25, core, voice=p25_voice_views(), engine=engine,
        )
        for key in dashboard.P25_ENGINE_KEYS:
            if key == "p25.nac":
                self.assertIsNone(state[key])
            else:
                self.assertEqual(state[key], dashboard.as_int(engine[key]))
        self.assertEqual(state["p25v.in"], 1)
        missing = dashboard.normalize_views(p25, core)
        for key in dashboard.P25_ENGINE_KEYS:
            self.assertIsNone(missing[key])

    def test_view_errors_suppress_partial_engine_and_voice_values(self):
        p25, core = make_views()
        state = dashboard.normalize_views(
            p25, core,
            voice={"p25v.in": "7"}, engine={"p25.on": "1"},
            view_errors={"p25_voice": "voice truncated", "p25": "engine truncated"},
        )
        self.assertIsNone(state["p25v.in"])
        self.assertIsNone(state["p25.on"])
        self.assertEqual(state["voice_view_error"], "voice truncated")
        self.assertEqual(state["engine_view_error"], "engine truncated")


class ModelTests(unittest.TestCase):
    def test_history_and_events_are_bounded_and_latest_first(self):
        model = dashboard.DashboardModel(history_limit=2, event_limit=2)
        p25, core = make_views(state=2, blocks=10)
        model.update(p25, core, now=1.0)
        p25, core = make_views(state=3, blocks=11, failed=2)
        model.update(p25, core, now=2.0)
        p25, core = make_views(state=3, blocks=12, failed=2)
        model.update(p25, core, now=3.0)
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "live")
        self.assertEqual(len(snapshot["history"]), 2)
        self.assertEqual([item["t"] for item in snapshot["history"]], [2.0, 3.0])
        self.assertEqual(len(snapshot["events"]), 2)
        self.assertIn("Counters:", snapshot["events"][0]["message"])
        self.assertEqual(snapshot["events"][0]["t"], 3.0)

    def test_disconnect_clears_radio_values_and_keeps_error(self):
        model = dashboard.DashboardModel()
        p25, core = make_views()
        model.update(p25, core, now=1.0)
        model.disconnect("link lost")
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "disconnected")
        self.assertEqual(snapshot["last_error"], "link lost")
        self.assertIsNone(snapshot["state"]["blocks"])
        self.assertIsNone(snapshot["updated"])
        self.assertIn("Disconnected: link lost", snapshot["events"][0]["message"])

    def test_demo_mode_is_explicit(self):
        model = dashboard.DashboardModel()
        p25, core = dashboard.demo_views(1)
        model.update(p25, core, demo=True, now=1.0)
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "demo")
        self.assertTrue(snapshot["demo"])
        self.assertIn("not radio data", snapshot["events"][0]["message"])

    def test_traffic_start_poll_end_and_restart(self):
        model = dashboard.DashboardModel()
        p25, core = voice_views()
        model.update(p25, core, now=10.0)
        snapshot = model.snapshot()
        self.assertEqual(snapshot["traffic"]["target"], 201)
        self.assertEqual(snapshot["traffic"]["target_type"], "group")
        self.assertEqual(len(snapshot["traffic_history"]), 1)
        model.update(p25, core, now=11.0)
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["traffic_history"]), 1)
        self.assertEqual(snapshot["traffic"]["duration"], 1.0)
        p25, core = make_views(state=2)
        model.update(p25, core, now=12.0)
        snapshot = model.snapshot()
        self.assertIsNone(snapshot["traffic"])
        self.assertFalse(snapshot["traffic_history"][0]["active"])
        self.assertEqual(snapshot["traffic_history"][0]["end"], 12.0)
        self.assertEqual(snapshot["traffic_history"][0]["duration"], 2.0)
        p25, core = voice_views(tg=202)
        model.update(p25, core, now=13.0)
        self.assertEqual(len(model.snapshot()["traffic_history"]), 2)
        self.assertEqual(model.snapshot()["traffic_history"][0]["target"], 202)

    def test_unit_target_and_voice_channel_changes(self):
        model = dashboard.DashboardModel()
        p25, core = voice_views(tg=201, dst=0, unit_call=0)
        model.update(p25, core, now=1.0)
        p25, core = voice_views(tg=0, dst=9991234, unit_call=1)
        model.update(p25, core, now=2.0)
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["traffic_history"]), 2)
        self.assertEqual(snapshot["traffic"]["target_type"], "unit")
        self.assertEqual(snapshot["traffic"]["target"], 9991234)
        model.update(p25, core, now=3.0)
        self.assertEqual(len(model.snapshot()["traffic_history"]), 2)
        p25, core = voice_views(tg=0, dst=9991234, unit_call=1, voice_hz=855525000)
        model.update(p25, core, now=4.0)
        self.assertEqual(len(model.snapshot()["traffic_history"]), 3)

    def test_traffic_history_bound_and_mode_separation(self):
        model = dashboard.DashboardModel(traffic_history_limit=2)
        for index in range(3):
            p25, core = voice_views(tg=200 + index)
            model.update(p25, core, now=index * 2 + 1.0)
            p25, core = make_views(state=2)
            model.update(p25, core, now=index * 2 + 2.0)
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["traffic_history"]), 2)
        self.assertEqual([item["target"] for item in snapshot["traffic_history"]], [202, 201])
        p25, core = voice_views(tg=300)
        model.update(p25, core, now=10.0)
        p25, core = make_views(state=2)
        model.update(p25, core, now=11.0)
        p25, core = dashboard.demo_views(9)
        model.update(p25, core, demo=True, now=12.0)
        self.assertEqual(len(model.snapshot()["traffic_history"]), 1)
        p25, core = make_views(state=2)
        model.update(p25, core, now=13.0)
        self.assertEqual(len(model.snapshot()["traffic_history"]), 2)
        self.assertTrue(all(item["target"] != 200 for item in model.snapshot()["traffic_history"]))

    def test_disconnect_finalizes_active_call(self):
        model = dashboard.DashboardModel(clock=lambda: 5.0)
        p25, core = voice_views()
        model.update(p25, core, now=1.0)
        model.disconnect("link lost")
        snapshot = model.snapshot()
        self.assertIsNone(snapshot["traffic"])
        self.assertFalse(snapshot["traffic_history"][0]["active"])
        self.assertEqual(snapshot["traffic_history"][0]["end"], 5.0)

    def test_site_history_tracks_only_identity_changes(self):
        model = dashboard.DashboardModel()
        p25, core = make_views()
        model.update(p25, core, now=1.0)
        model.update(p25, core, now=2.0)
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["site_history"]), 1)
        first = snapshot["site_history"][0]
        self.assertTrue(first["active"])
        self.assertEqual(first["start"], 1.0)
        self.assertEqual(first["duration"], 1.0)
        self.assertEqual((first["rfss"], first["site"], first["cc_hz"]), (1, 2, 851033125))
        self.assertEqual(first["rssi_dbm"], -80)

        p25["p25t.site"] = "3"
        p25["p25t.cc_hz"] = "851045625"
        model.update(p25, core, now=3.0)
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["site_history"]), 2)
        self.assertEqual(snapshot["site_history"][0]["site"], 3)
        self.assertTrue(snapshot["site_history"][0]["active"])
        self.assertFalse(snapshot["site_history"][1]["active"])
        self.assertEqual(snapshot["site_history"][1]["end"], 3.0)
        self.assertEqual(snapshot["site_history"][1]["duration"], 2.0)
        self.assertIn("Site change:", snapshot["events"][0]["message"])
        model.update(p25, core, now=4.0)
        self.assertEqual(len(model.snapshot()["site_history"]), 2)

    def test_site_history_retains_identity_through_unknown_samples(self):
        model = dashboard.DashboardModel()
        p25, core = make_views()
        model.update(p25, core, now=1.0)

        p25, core = make_views()
        del p25["p25t.site"]
        model.update(p25, core, now=2.0)
        p25["p25t.site"] = "255"
        model.update(p25, core, now=3.0)
        for key, value in {
            "rfss": "255", "site": "255", "wacn": "0xFFFFFF",
            "sysid": "0xFFFF", "nac": "0xFFF", "cc": "255", "cc_hz": "0",
        }.items():
            p25["p25t." + key] = value
        model.update(p25, core, now=4.0)

        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["site_history"]), 1)
        self.assertTrue(snapshot["site_history"][0]["active"])
        self.assertEqual(snapshot["site_history"][0]["site"], 2)
        self.assertFalse(any("Site change:" in event["message"] for event in snapshot["events"]))

        p25, core = make_views()
        p25["p25t.site"] = "3"
        model.update(p25, core, now=5.0)
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["site_history"]), 2)
        self.assertEqual(snapshot["site_history"][0]["site"], 3)
        self.assertTrue(snapshot["site_history"][0]["active"])
        self.assertEqual(snapshot["site_history"][1]["site"], 2)
        self.assertFalse(snapshot["site_history"][1]["active"])
        self.assertEqual(snapshot["site_history"][1]["end"], 5.0)
        site_events = [event for event in snapshot["events"] if "Site change:" in event["message"]]
        self.assertEqual(len(site_events), 1)

    def test_site_history_handles_unknown_and_finalizes_on_disconnect(self):
        model = dashboard.DashboardModel(clock=lambda: 8.0)
        model.update({}, {}, now=1.0)
        self.assertEqual(model.snapshot()["site_history"], [])
        p25, core = make_views()
        for key, value in {
            "rfss": "255", "site": "255", "wacn": "0xFFFFFF",
            "sysid": "0xFFFF", "nac": "0xFFF", "cc": "255", "cc_hz": "0",
        }.items():
            p25["p25t." + key] = value
        model.update(p25, core, now=2.0)
        self.assertEqual(model.snapshot()["site_history"], [])
        p25, core = make_views()
        model.update(p25, core, now=3.0)
        model.disconnect("link lost")
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["site_history"]), 1)
        self.assertFalse(snapshot["site_history"][0]["active"])
        self.assertEqual(snapshot["site_history"][0]["end"], 8.0)
        self.assertEqual(snapshot["raw_data"], {"p25_trunk": {}, "core": {}})

    def test_site_history_is_bounded_and_separate_by_mode(self):
        model = dashboard.DashboardModel(site_history_limit=2)
        for index, site in enumerate((2, 3, 4), start=1):
            p25, core = make_views()
            p25["p25t.site"] = str(site)
            model.update(p25, core, now=float(index))
        self.assertEqual([item["site"] for item in model.snapshot()["site_history"]], [4, 3])
        p25, core = dashboard.demo_views(1)
        model.update(p25, core, demo=True, now=4.0)
        self.assertEqual(len(model.snapshot()["site_history"]), 1)
        p25, core = dashboard.demo_views(12)
        model.update(p25, core, demo=True, now=5.0)
        self.assertEqual(len(model.snapshot()["site_history"]), 2)
        p25, core = make_views()
        model.update(p25, core, now=6.0)
        self.assertEqual(len(model.snapshot()["site_history"]), 2)
        self.assertEqual(model.snapshot()["site_history"][0]["site"], 2)

    def test_demo_stream_exercises_site_change(self):
        model = dashboard.DashboardModel()
        for tick in range(1, 13):
            p25, core = dashboard.demo_views(tick)
            model.update(p25, core, demo=True, now=float(tick))
        snapshot = model.snapshot()
        self.assertEqual(len(snapshot["site_history"]), 2)
        self.assertEqual(snapshot["site_history"][0]["site"], 5)
        self.assertEqual(snapshot["site_history"][1]["site"], 4)
        self.assertFalse(snapshot["site_history"][1]["active"])
        self.assertTrue(any("Site change:" in event["message"] for event in snapshot["events"]))

    def test_raw_views_are_preserved_without_changing_normalized_state(self):
        model = dashboard.DashboardModel()
        p25, core = make_views()
        p25["p25t.extra"] = "<raw>"
        core["core_extra"] = "value"
        model.update(p25, core, now=1.0)
        snapshot = model.snapshot()
        self.assertEqual(snapshot["raw_data"]["p25_trunk"], p25)
        self.assertEqual(snapshot["raw_data"]["core"], core)
        self.assertNotIn("extra", snapshot["state"])
        p25["p25t.site"] = "99"
        self.assertEqual(snapshot["raw_data"]["p25_trunk"]["p25t.site"], "2")

    def test_view_errors_are_in_state_raw_and_capture_sample(self):
        model = dashboard.DashboardModel(clock=lambda: 1.0)
        p25, core = make_views()
        model.update(p25, core, now=0.0)
        model.start_capture(now=0.0)
        model.update(
            p25, core, voice={}, engine={},
            view_errors={"p25_voice": "voice unavailable", "p25": "engine unavailable"},
            now=1.0,
        )
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "live")
        self.assertEqual(snapshot["state"]["voice_view_error"], "voice unavailable")
        self.assertEqual(snapshot["state"]["engine_view_error"], "engine unavailable")
        self.assertIsNone(snapshot["state"]["p25.on"])
        self.assertIsNone(snapshot["state"]["p25v.in"])
        self.assertEqual(snapshot["raw_data"]["view_errors"]["p25"], "engine unavailable")
        self.assertIn("voice unavailable", snapshot["last_error"])
        sample = snapshot["roam_bench"]["samples"][-1]
        self.assertEqual(sample["voice_view_error"], "voice unavailable")
        self.assertEqual(sample["engine_view_error"], "engine unavailable")
        self.assertIsNone(sample["p25.on"])


def run_dashboard_javascript(test_source):
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is required for dashboard JavaScript tests")
    html = dashboard.HTML_PATH.read_text()
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    script = script.split("\nsetupTalkgroup();", 1)[0]
    harness = "const document={querySelectorAll:()=>[]};\n" + script + "\n" + test_source
    result = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise AssertionError("JavaScript test failed:\n" + result.stdout + result.stderr)


class TalkgroupPanelTests(unittest.TestCase):
    def test_status_precedence_watch_and_unknown_encryption(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
const group = {target_type:"group", target:201, enc:0};
const unit = {target_type:"unit", target:9991234, enc:0};
assert.equal(talkgroupStatus(null, null), "ALL CLEAR");
assert.equal(talkgroupStatus({...group, active:false}, 201), "ALL CLEAR");
assert.equal(talkgroupStatus({...group, target:0, enc:1}, 201), "ALL CLEAR");
assert.equal(talkgroupStatus({...group, enc:1}, 202), "ENCRYPTED");
assert.equal(talkgroupStatus({...unit, enc:1}, 201), "ENCRYPTED");
assert.equal(talkgroupStatus(group, 201), "WATCHED TG");
assert.equal(talkgroupStatus(group, 202), "OTHER TG");
assert.equal(talkgroupStatus(group, 0), "ACTIVE TG");
assert.equal(talkgroupStatus(group, ""), "ACTIVE TG");
assert.equal(talkgroupStatus({...group, enc:null}, 201), "WATCHED TG");
assert.equal(talkgroupStatus({...group, enc:"unknown"}, 201), "WATCHED TG");
assert.equal(talkgroupStatus(unit, 201), "UNIT CALL");
assert.equal(normalizeWatchTg(null), null);
assert.equal(normalizeWatchTg("0"), null);
assert.equal(normalizeWatchTg("201"), 201);
""")

    def test_call_type_and_missing_display_values(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
assert.equal(talkgroupCallType(null), "None");
assert.equal(talkgroupCallType({target_type:"group", target:201}), "Group");
assert.equal(talkgroupCallType({target_type:"unit", target:9991234}), "Unit");
assert.equal(talkgroupCallType({target_type:"group", target:0}), "None");
assert.equal(formatDebugId(null), "Unknown");
assert.equal(formatDebugId(0), "None");
assert.equal(formatPanelVoice(null), "Unknown");
assert.equal(formatPanelSite(null), "Unknown");
assert.equal(formatEncrypted(null), "Unknown");
assert.equal(formatEncrypted("unknown"), "Unknown");
""")

    def test_metadata_uses_text_and_keeps_missing_values_unknown(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
const rows = [];
const body = {replaceChildren(){rows.length=0;}, append(row){rows.push(row);}};
document.querySelector = () => body;
document.createElement = () => ({children:[], append(child){this.children.push(child);}});
renderTrunkingMetadata({mode:"live", raw_data:{p25_trunk:{"p25t.refused":"<raw>", "p25t.refused_tg":null}}}, true);
assert.equal(rows.length, trunkingMetadata.length);
assert.equal(rows[0].children[2].textContent, "<raw>");
assert.equal(rows[1].children[2].textContent, "Unknown");
assert.equal(rows[2].children[2].textContent, "Unknown");
renderTrunkingMetadata({mode:"disconnected"}, false);
assert.ok(rows.every(row => row.children[2].textContent === "Unknown"));
""")

    def test_demo_metadata_stays_in_raw_views(self):
        model = dashboard.DashboardModel()
        p25, core = dashboard.demo_views(1)
        self.assertEqual(p25["p25t.grants"], "12")
        model.update(p25, core, demo=True, now=1.0)
        snapshot = model.snapshot()
        self.assertEqual(snapshot["raw_data"]["p25_trunk"]["p25t.aff_tg"], "200")
        self.assertNotIn("grants", snapshot["state"])

    def test_panel_is_accessible_collapsed_and_updated_on_poll(self):
        html = dashboard.HTML_PATH.read_text()
        self.assertIn('<section class="panel traffic-panel" aria-labelledby="talkgroup-title">', html)
        self.assertIn('id="talkgroup-status" class="state" role="status" aria-live="polite"', html)
        self.assertIn('id="watch-tg" name="watch_tg" type="number"', html)
        self.assertIn("Blank or 0 watches any talkgroup.", html)
        self.assertIn("renderTalkgroup(data);", html)
        self.assertIn('addEventListener("input"', html)
        self.assertIn('<details class="panel raw-panel" aria-labelledby="trunking-metadata-title">', html)
        self.assertNotIn('<details class="panel raw-panel" aria-labelledby="trunking-metadata-title" open', html)
        for key in ("refused", "refused_tg", "wrong_call", "grants", "follows", "enc_skip",
                    "mfr", "mbt", "mbt_op", "pdu_other", "reg", "req", "aff_tg",
                    "deny_svc", "deny_reason", "denials"):
            self.assertIn('["' + key + '"', html)
        self.assertIn("cell.textContent=text", html)


class RoamScenarioTests(unittest.TestCase):
    def test_predefined_scenarios_have_expected_results(self):
        expected = {
            "weak_fresh": (True, True),
            "stale_weak": (False, False),
            "insufficient_margin": (True, False),
            "voice_active": (False, False),
            "ptt_active": (False, False),
            "unverified_candidate": (False, False),
        }
        for name, (probe, swap) in expected.items():
            with self.subTest(name=name):
                result = dashboard.run_roam_scenario(name)
                self.assertTrue(result["passed"])
                self.assertEqual(result["probe_requested"], probe)
                self.assertEqual(result["swap"], swap)
                self.assertTrue(result["synthetic"])
                self.assertIn("HOST MODEL / SYNTHETIC", result["label"])

    def test_scenario_runners_accept_explicit_thresholds(self):
        runner = dashboard.RoamScenarioRunner()
        result = runner.run("weak_fresh", threshold_dbm=-112, hysteresis_db=8)
        self.assertEqual(result["threshold_dbm"], -112.0)
        self.assertEqual(result["hysteresis_db"], 8.0)
        model = dashboard.DashboardModel()
        result = model.run_scenario(
            "weak_fresh", mode="demo", threshold_dbm=-112, hysteresis_db=8)
        self.assertEqual(result["threshold_dbm"], -112.0)
        self.assertEqual(result["hysteresis_db"], 8.0)

    def test_zero_rssi_does_not_refresh_freshness_or_average(self):
        samples = [
            {"t": 0.0, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 1.0, "rssi_dbm": 0, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 2.1, "rssi_dbm": None, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
        ]
        result = dashboard.evaluate_roam_samples(samples)
        self.assertEqual(result["nonzero_rssi_samples"], 1)
        self.assertEqual(result["anchor_average_dbm"], -110)
        self.assertFalse(result["fresh"])
        self.assertFalse(result["probe_requested"])

    def test_only_control_channel_samples_update_rssi_and_suppress(self):
        samples = [
            {"t": 0.0, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 0.25, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 0.5, "rssi_dbm": -50, "state": 3, "candidate_verified": True, "candidate_rssi_dbm": -50},
            {"t": 0.75, "rssi_dbm": -50, "state": 1, "candidate_verified": True, "candidate_rssi_dbm": -50},
            {"t": 1.0, "rssi_dbm": -50, "state": 0, "candidate_verified": True, "candidate_rssi_dbm": -50},
        ]
        result = dashboard.evaluate_roam_samples(samples)
        self.assertEqual(result["nonzero_rssi_samples"], 2)
        self.assertEqual(result["nonzero_candidate_samples"], 2)
        self.assertEqual(result["anchor_average_dbm"], -110)
        self.assertEqual(result["candidate_average_dbm"], -90)
        self.assertEqual(result["last_rssi_t"], 0.25)
        self.assertTrue(result["suppressed"])
        self.assertFalse(result["probe_requested"])

    def test_freshness_gap_restarts_weak_persistence(self):
        samples = [
            {"t": 0.0, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 0.25, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 1.0, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
        ]
        result = dashboard.evaluate_roam_samples(samples)
        self.assertEqual(result["weak_since"], 1.0)
        self.assertEqual(result["weak_duration_s"], 0.0)
        self.assertFalse(result["probe_requested"])

    def test_recovery_hysteresis_and_pending_request_suppression(self):
        samples = [
            {"t": 0.0, "rssi_dbm": -110, "state": 2},
            {"t": 0.25, "rssi_dbm": -90, "state": 2},
            {"t": 0.5, "rssi_dbm": -90, "state": 2},
        ]
        weak = dashboard.evaluate_roam_samples(samples[:2])
        recovered = dashboard.evaluate_roam_samples(samples)
        self.assertTrue(weak["anchor_weak"])
        self.assertFalse(recovered["anchor_weak"])
        pending = dashboard.evaluate_roam_samples([
            {"t": 0.0, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 0.5, "rssi_dbm": -110, "state": 2, "candidate_verified": True, "candidate_rssi_dbm": -90},
            {"t": 1.0, "rssi_dbm": -110, "state": 2, "voice_request": "WAIT", "candidate_verified": True, "candidate_rssi_dbm": -90},
        ])
        self.assertTrue(pending["suppressed"])
        self.assertFalse(pending["probe_requested"])

    def test_candidate_identity_change_resets_average_and_verification(self):
        samples = [
            {"t": 0.0, "rssi_dbm": -110, "state": 2,
             "candidate_identity": {"nac": 1, "verified": True}, "candidate_rssi_dbm": -90},
            {"t": 0.25, "rssi_dbm": -110, "state": 2,
             "candidate_identity": {"nac": 2}, "candidate_rssi_dbm": -80},
        ]
        changed = dashboard.evaluate_roam_samples(samples)
        self.assertEqual(changed["candidate_average_dbm"], -80)
        self.assertEqual(changed["nonzero_candidate_samples"], 1)
        self.assertFalse(changed["candidate_verified"])
        self.assertFalse(changed["swap"])
        verified = dashboard.evaluate_roam_samples(samples + [
            {"t": 0.5, "rssi_dbm": -110, "state": 2,
             "candidate_identity": {"nac": 2, "verified": True}, "candidate_rssi_dbm": -80},
        ])
        self.assertEqual(verified["candidate_average_dbm"], -80)
        self.assertEqual(verified["nonzero_candidate_samples"], 2)
        self.assertTrue(verified["candidate_verified"])


class RoamCaptureTests(unittest.TestCase):
    def test_capture_is_bounded_and_contains_dashboard_fields(self):
        now = [1.0]
        model = dashboard.DashboardModel(clock=lambda: now[0], roam_capture_limit=3)
        p25, core = make_views()
        model.update(p25, core, now=now[0])
        model.start_capture(now=now[0])
        for index in range(5):
            now[0] = float(index + 2)
            p25, core = make_views(blocks=index, rssi=-80 - index)
            model.update(p25, core, now=now[0])
        bench = model.snapshot()["roam_bench"]
        self.assertEqual(bench["count"], 3)
        self.assertEqual(bench["limit"], 3)
        self.assertTrue(bench["active"])
        sample = bench["samples"][-1]
        for key in ("timestamp", "rssi_dbm", "state", "on", "rfss", "site", "wacn", "sysid", "nac", "cc", "cc_hz", "voice_hz", "tg", "src", "dst", "unit_call", "cc_lost", "hunts", "retunes"):
            self.assertIn(key, sample)
        self.assertEqual(bench["summary"]["min_rssi_dbm"], -84)
        self.assertEqual(bench["summary"]["max_rssi_dbm"], -82)
        model.stop_capture(now=10.0)
        model.update(p25, core, now=11.0)
        self.assertEqual(model.snapshot()["roam_bench"]["count"], 3)
        model.clear_capture()
        self.assertEqual(model.snapshot()["roam_bench"]["count"], 0)
        self.assertFalse(model.snapshot()["roam_bench"]["active"])

    def test_live_and_demo_captures_are_separate(self):
        model = dashboard.DashboardModel(clock=lambda: 1.0)
        p25, core = make_views()
        model.update(p25, core, now=1.0)
        model.start_capture(now=1.0)
        model.update(p25, core, now=2.0)
        p25, core = dashboard.demo_views(1)
        model.update(p25, core, demo=True, now=3.0)
        model.start_capture(mode="demo", now=3.0)
        model.update(p25, core, demo=True, now=4.0)
        self.assertEqual(model.bench_snapshot("live")["count"], 1)
        self.assertEqual(model.bench_snapshot("demo")["count"], 1)
        self.assertNotEqual(model.bench_snapshot("live")["samples"][0]["rssi_dbm"], model.bench_snapshot("demo")["samples"][0]["rssi_dbm"])

    def test_start_capture_requires_a_connected_mode(self):
        model = dashboard.DashboardModel()
        with self.assertRaises(ValueError):
            model.start_capture(now=1.0)
        self.assertFalse(model.bench_snapshot("live")["active"])

    def test_mode_switches_pause_and_resume_captures(self):
        now = [0.0]
        model = dashboard.DashboardModel(clock=lambda: now[0])
        p25, core = make_views()
        model.update(p25, core, now=0.0)
        model.start_capture(now=0.0)
        now[0] = 1.0
        model.update(p25, core, now=1.0)
        now[0] = 2.0
        p25, core = dashboard.demo_views(1)
        model.update(p25, core, demo=True, now=2.0)
        live = model.bench_snapshot("live")
        self.assertFalse(live["active"])
        self.assertTrue(live["paused"])
        self.assertEqual(live["duration"], 2.0)
        model.start_capture(mode="demo", now=2.0)
        now[0] = 3.0
        model.update(p25, core, demo=True, now=3.0)
        now[0] = 5.0
        p25, core = make_views()
        model.update(p25, core, now=5.0)
        demo = model.bench_snapshot("demo")
        self.assertFalse(demo["active"])
        self.assertTrue(demo["paused"])
        self.assertEqual(demo["duration"], 3.0)
        self.assertTrue(model.bench_snapshot("live")["active"])
        now[0] = 6.0
        model.update(p25, core, now=6.0)
        self.assertEqual(model.bench_snapshot("live")["duration"], 3.0)
        now[0] = 8.0
        p25, core = dashboard.demo_views(2)
        model.update(p25, core, demo=True, now=8.0)
        now[0] = 9.0
        model.update(p25, core, demo=True, now=9.0)
        self.assertEqual(model.bench_snapshot("demo")["duration"], 4.0)
        self.assertEqual(model.bench_snapshot("live")["duration"], 5.0)

    def test_csv_has_header_and_captured_values(self):
        model = dashboard.DashboardModel(clock=lambda: 2.0)
        p25, core = make_views()
        model.update(p25, core, now=1.0)
        model.start_capture(now=1.0)
        model.update(p25, core, now=2.0)
        rows = list(csv.DictReader(io.StringIO(model.capture_csv())))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["rssi_dbm"], "-80")
        self.assertEqual(rows[0]["cc_hz"], "851033125")
        self.assertEqual(rows[0]["timestamp"], "2.0")

    def test_csv_includes_engine_values_and_blank_unavailable_values(self):
        model = dashboard.DashboardModel(clock=lambda: 2.0)
        p25, core = make_views()
        model.update(p25, core, now=0.0)
        model.start_capture(now=0.0)
        model.update(p25, core, engine=engine_views(), now=1.0)
        model.update(p25, core, engine={}, now=2.0)
        rows = list(csv.DictReader(io.StringIO(model.capture_csv())))
        self.assertEqual(len(rows), 2)
        for key in dashboard.P25_ENGINE_KEYS:
            self.assertIn(key, rows[0])
        self.assertEqual(rows[0]["p25.on"], "1")
        self.assertEqual(rows[0]["p25.rx_calls"], "4")
        self.assertEqual(rows[1]["p25.on"], "")
        self.assertEqual(rows[1]["p25.voice_bad"], "")


class FakeLink:
    def __init__(self, fail=False, failures=None):
        self.fail = fail
        self.failures = failures or {}
        self.prefixes = []
        self.closed = False

    def view_prefix(self, section, prefix=""):
        self.prefixes.append((section, prefix))
        failure = self.failures.get((section, prefix))
        if self.fail or failure is not None:
            if isinstance(failure, Exception):
                raise failure
            raise OSError(failure or "link lost")
        p25, core = make_views()
        if section == "p25_trunk":
            values = p25
        elif section == "p25_trunk_tx":
            values = trunk_tx_views()
        elif section == "core":
            values = core
        elif section == "p25" and prefix == "p25.":
            values = engine_views()
        elif section == "p25" and prefix == "p25v.":
            values = p25_voice_views()
        else:
            values = {}
        return {key: value for key, value in values.items() if key.startswith(prefix)}

    def version(self):
        return {"version": "test"}

    def close(self):
        self.closed = True


class PagedFakeLink(FakeLink):
    view_prefix = debuglink.DebugLink.view_prefix

    def __init__(self, page_size=32, truncated=()):
        super().__init__()
        self.page_size = page_size
        self.truncated = set(truncated)
        self.requests = []

    def request(self, cmd, payload):
        self.requests.append(payload)
        section = debuglink.VIEW_SECTIONS[payload[0]]
        offset = int.from_bytes(payload[1:3], "little")
        prefix = payload[5:].decode("ascii")
        p25, core = make_views(state=3, blocks=10, failed=1, rssi=-80)
        p25["p25t.skips"] = "7"
        if section == "p25_trunk":
            values = p25
        elif section == "p25_trunk_tx":
            values = trunk_tx_views()
        elif section == "core":
            values = core
        elif section == "p25" and prefix == "p25.":
            values = engine_views()
        elif section == "p25" and prefix == "p25v.":
            values = p25_voice_views()
        else:
            values = {}
        lines = ["%s=%s\n" % (key, value) for key, value in values.items() if key.startswith(prefix)]
        matching = "".join(lines).encode("ascii")
        page = bytearray()
        next_offset = offset
        for line in matching[offset:].splitlines(keepends=True):
            if page and len(page) + len(line) > self.page_size:
                break
            page += line
            next_offset += len(line)
            if len(page) >= self.page_size:
                break
        text = ("section=%s\n" % section).encode("ascii") + bytes(page)
        if next_offset < len(matching):
            text += ("more=%d\n" % next_offset).encode("ascii")
        elif (section, prefix) in self.truncated:
            text += b"truncated=1\n"
        return 0, bytes(5) + text


class ViewPrefixTests(unittest.TestCase):
    def test_truncated_final_page_raises_section_and_prefix(self):
        link = PagedFakeLink(page_size=24, truncated={("p25", "p25.")})
        with self.assertRaises(debuglink.DebugLinkError) as caught:
            link.view_prefix("p25", "p25.")
        message = str(caught.exception)
        self.assertIn("p25", message)
        self.assertIn("p25.", message)
        self.assertIn("truncated", message)
        self.assertIn("paging", message)
        self.assertGreater(len(link.requests), 1)

    def test_normal_paged_reassembly(self):
        link = PagedFakeLink(page_size=24)
        values = link.view_prefix("p25", "p25.")
        self.assertEqual(values["p25.on"], "1")
        self.assertEqual(values["p25.es_fail"], "9")
        self.assertNotIn("truncated", values)
        self.assertGreater(len(link.requests), 1)

    def test_no_progress_error_is_preserved(self):
        link = PagedFakeLink()
        link.request = lambda cmd, payload: (0, bytes(5) + b"section=p25\nmore=0\n")
        with self.assertRaisesRegex(debuglink.DebugLinkError, "no progress past offset 0"):
            link.view_prefix("p25", "p25.")


class PollerTests(unittest.TestCase):
    def test_demo_poller_supplies_synthetic_engine_and_voice_views(self):
        self.assertEqual(len(dashboard.demo_views(1)), 2)
        model = dashboard.DashboardModel()
        poller = dashboard.DemoPoller(model)
        self.assertTrue(poller.poll_once())
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "demo")
        self.assertTrue(snapshot["demo"])
        for key in dashboard.P25_ENGINE_KEYS + dashboard.P25V_KEYS:
            self.assertIsNotNone(snapshot["state"][key], key)
        self.assertEqual(
            snapshot["raw_data"]["p25"]["p25.played"],
            str(snapshot["state"]["p25.played"]),
        )
        self.assertEqual(
            snapshot["raw_data"]["p25_voice"]["p25v.in"],
            str(snapshot["state"]["p25v.in"]),
        )

    def test_live_poller_only_reads_requested_prefixes(self):
        model = dashboard.DashboardModel()
        link = FakeLink()
        poller = dashboard.LivePoller(model, link_factory=lambda: link)
        self.assertTrue(poller.poll_once())
        self.assertEqual(link.prefixes, [
            ("p25_trunk", "p25t."), ("p25_trunk_tx", "p25t."),
            ("core", "rssi"), ("p25", "p25v."), ("p25", "p25."),
        ])
        snapshot = model.snapshot()
        self.assertEqual(snapshot["version"], {"version": "test"})
        self.assertEqual(snapshot["mode"], "live")
        expected_p25, _ = make_views()
        expected_p25.update(trunk_tx_views())
        self.assertEqual(snapshot["raw_data"]["p25_trunk"], expected_p25)
        self.assertEqual(snapshot["state"]["state"], 2)
        self.assertEqual(snapshot["state"]["p2_why"], 255)

    def test_live_poller_ignores_bad_arg_for_optional_tx_view(self):
        model = dashboard.DashboardModel()
        original_p25, _ = make_views()
        error = debuglink.DebugLinkError("tx view unsupported", debuglink.ST_BAD_ARG)
        link = FakeLink(failures={("p25_trunk_tx", "p25t."): error})
        poller = dashboard.LivePoller(model, link_factory=lambda: link)
        self.assertTrue(poller.poll_once())
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "live")
        self.assertFalse(link.closed)
        self.assertEqual(snapshot["raw_data"]["p25_trunk"], original_p25)
        self.assertNotIn("p25t.tx", snapshot["raw_data"]["p25_trunk"])
        self.assertNotIn("p25t.burst_refused", snapshot["raw_data"]["p25_trunk"])
        self.assertEqual(snapshot["state"]["p2_why"], 0)

    def test_live_poller_tx_view_errors_disconnect_and_close(self):
        cases = (
            debuglink.DebugLinkError("tx view busy", debuglink.ST_BUSY),
            OSError("tx link lost"),
        )
        for failure in cases:
            with self.subTest(failure=failure):
                model = dashboard.DashboardModel()
                link = FakeLink(failures={("p25_trunk_tx", "p25t."): failure})
                poller = dashboard.LivePoller(model, link_factory=lambda: link)
                self.assertFalse(poller.poll_once())
                snapshot = model.snapshot()
                self.assertEqual(snapshot["mode"], "disconnected")
                self.assertEqual(snapshot["last_error"], str(failure))
                self.assertTrue(link.closed)
                self.assertIsNone(poller.link)

    def test_live_poller_reassembles_normal_paged_views(self):
        model = dashboard.DashboardModel()
        link = PagedFakeLink(page_size=32)
        poller = dashboard.LivePoller(model, link_factory=lambda: link)
        self.assertTrue(poller.poll_once())
        state = model.snapshot()["state"]
        self.assertEqual(state["state"], 3)
        self.assertEqual(state["blocks"], 10)
        self.assertEqual(state["crc_fail"], 1)
        self.assertEqual(state["skips"], 7)
        self.assertEqual(state["rssi_dbm"], -80)
        self.assertEqual(state["p25.on"], 1)
        self.assertEqual(state["p25.rx_calls"], 4)
        self.assertEqual(state["p25v.in"], 1)
        self.assertGreater(len(link.requests), 2)
        self.assertTrue(any(request.endswith(b"p25.") for request in link.requests))

    def test_live_poller_reports_truncated_optional_views(self):
        model = dashboard.DashboardModel()
        link = PagedFakeLink(
            page_size=24,
            truncated={("p25", "p25v."), ("p25", "p25.")},
        )
        poller = dashboard.LivePoller(model, link_factory=lambda: link)
        self.assertTrue(poller.poll_once())
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "live")
        self.assertIn("truncated", snapshot["state"]["voice_view_error"])
        self.assertIn("truncated", snapshot["state"]["engine_view_error"])
        self.assertIsNone(snapshot["state"]["p25v.in"])
        self.assertIsNone(snapshot["state"]["p25.on"])
        self.assertIn("p25v.", snapshot["view_errors"]["p25_voice"])
        self.assertIn("p25.", snapshot["view_errors"]["p25"])

    def test_optional_view_failures_are_visible_without_disconnect(self):
        cases = (
            ("p25v.", "p25_voice", "voice_view_error", "voice unavailable", "p25v.in"),
            ("p25.", "p25", "engine_view_error", "engine unavailable", "p25.on"),
        )
        for prefix, error_key, state_key, message, missing_key in cases:
            with self.subTest(prefix=prefix):
                model = dashboard.DashboardModel()
                link = FakeLink(failures={("p25", prefix): message})
                poller = dashboard.LivePoller(model, link_factory=lambda: link)
                self.assertTrue(poller.poll_once())
                snapshot = model.snapshot()
                self.assertEqual(snapshot["mode"], "live")
                self.assertEqual(snapshot["state"][state_key], message)
                self.assertEqual(snapshot["view_errors"][error_key], message)
                self.assertIsNone(snapshot["state"][missing_key])
                self.assertIn(message, snapshot["last_error"])
                self.assertIn(message, json.dumps(snapshot["raw_data"]))

    def test_link_error_leaves_disconnected_snapshot(self):
        model = dashboard.DashboardModel()
        poller = dashboard.LivePoller(model, link_factory=lambda: FakeLink(fail=True))
        self.assertFalse(poller.poll_once())
        self.assertEqual(model.snapshot()["mode"], "disconnected")
        self.assertIn("link lost", model.snapshot()["last_error"])

    def test_core_error_still_uses_disconnect_handling(self):
        model = dashboard.DashboardModel()
        link = FakeLink(failures={("core", "rssi"): "core unavailable"})
        poller = dashboard.LivePoller(model, link_factory=lambda: link)
        self.assertFalse(poller.poll_once())
        snapshot = model.snapshot()
        self.assertEqual(snapshot["mode"], "disconnected")
        self.assertEqual(snapshot["last_error"], "core unavailable")
        self.assertIn("Disconnected: core unavailable", snapshot["events"][0]["message"])


class EndpointTests(unittest.TestCase):
    def test_demo_state_and_html_endpoints(self):
        model = dashboard.DashboardModel()
        p25, core = dashboard.demo_views(9)
        model.update(p25, core, demo=True, now=1.0)
        server = dashboard.DashboardServer(("127.0.0.1", 0), model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % server.server_port
        try:
            with urlopen(base + "/api/state", timeout=2) as response:
                payload = json.loads(response.read())
                self.assertEqual(response.status, 200)
            self.assertEqual(payload["mode"], "demo")
            self.assertTrue(payload["demo"])
            self.assertEqual(payload["state"]["blocks"], 104)
            self.assertIn("traffic", payload)
            self.assertIn("traffic_history", payload)
            self.assertIsNotNone(payload["traffic"])
            self.assertEqual(len(payload["traffic_history"]), 1)
            with urlopen(base + "/", timeout=2) as response:
                html = response.read()
                self.assertEqual(response.status, 200)
            self.assertIn(b"P25T Roam Monitor", html)
            self.assertIn(b"DEMO", html)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_roam_bench_capture_csv_and_state_endpoints(self):
        model = dashboard.DashboardModel(clock=lambda: 2.0)
        p25, core = make_views()
        model.update(p25, core, now=1.0)
        server = dashboard.DashboardServer(("127.0.0.1", 0), model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % server.server_port
        try:
            request = Request(base + "/api/roam_bench/start", data=b"{}", method="POST")
            with urlopen(request, timeout=2) as response:
                payload = json.loads(response.read())
                self.assertEqual(response.status, 200)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["roam_bench"]["active"])
            self.assertTrue(payload["roam_bench"]["capture_active"])

            model.update(p25, core, now=2.0)
            with urlopen(base + "/api/state", timeout=2) as response:
                payload = json.loads(response.read())
            bench = payload["roam_bench"]
            self.assertEqual(bench["mode"], "live")
            self.assertEqual(bench["count"], 1)
            self.assertEqual(bench["samples"][0]["rssi_dbm"], -80)
            self.assertFalse(bench["bridge_required"])
            self.assertTrue(bench["scenarios"])

            with urlopen(base + "/api/roam_bench/capture.csv", timeout=2) as response:
                rows = list(csv.DictReader(io.StringIO(response.read().decode("utf-8"))))
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "text/csv")
                self.assertEqual(response.headers["Content-Disposition"],
                                 "attachment; filename=p25t-roam-bench.csv")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["cc_hz"], "851033125")

            request = Request(base + "/api/roam_bench/stop", data=b"{}", method="POST")
            with urlopen(request, timeout=2) as response:
                payload = json.loads(response.read())
            self.assertFalse(payload["roam_bench"]["active"])
            self.assertFalse(payload["roam_bench"]["capture_active"])
            self.assertEqual(payload["roam_bench"]["count"], 1)

            request = Request(base + "/api/roam_bench/clear", data=b"{}", method="POST")
            with urlopen(request, timeout=2) as response:
                payload = json.loads(response.read())
            self.assertFalse(payload["roam_bench"]["active"])
            self.assertEqual(payload["roam_bench"]["count"], 0)
            self.assertEqual(payload["roam_bench"]["samples"], [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_roam_bench_scenario_endpoint(self):
        model = dashboard.DashboardModel()
        p25, core = dashboard.demo_views(1)
        model.update(p25, core, demo=True, now=1.0)
        server = dashboard.DashboardServer(("127.0.0.1", 0), model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = "http://127.0.0.1:%d" % server.server_port
        try:
            body = json.dumps({
                "scenario": "weak_fresh", "threshold_dbm": -108, "hysteresis_db": 8,
            }).encode("utf-8")
            request = Request(base + "/api/roam_bench/scenario", data=body,
                              headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=2) as response:
                payload = json.loads(response.read())
                self.assertEqual(response.status, 200)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["passed"])
            self.assertEqual(payload["result"]["scenario"], "weak_fresh")
            self.assertEqual(payload["result"]["threshold_dbm"], -108.0)
            self.assertEqual(payload["result"]["hysteresis_db"], 8.0)
            self.assertTrue(payload["result"]["probe_requested"])
            self.assertTrue(payload["result"]["swap"])
            self.assertTrue(payload["result"]["synthetic"])
            self.assertIn("HOST MODEL / SYNTHETIC", payload["result"]["label"])
            self.assertEqual(payload["roam_bench"]["last_result"]["scenario"], "weak_fresh")
            self.assertEqual(payload["roam_bench"]["mode"], "demo")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_bench_rejects_wrong_methods_and_negative_content_length(self):
        model = dashboard.DashboardModel()
        p25, core = dashboard.demo_views(1)
        model.update(p25, core, demo=True, now=1.0)
        server = dashboard.DashboardServer(("127.0.0.1", 0), model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(method, path, body=b"", headers=None):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            response.read()
            result = response.status, response.headers.get("Allow")
            connection.close()
            return result

        try:
            self.assertEqual(request("GET", "/api/bench/start"), (405, "POST"))
            self.assertEqual(request("POST", "/api/bench/scenarios"), (405, "GET"))
            status, _ = request(
                "POST", "/api/bench/scenario", headers={"Content-Length": "-1"})
            self.assertEqual(status, 400)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class HtmlTests(unittest.TestCase):
    def test_raw_p25_voice_and_legacy_views(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
const data = {raw_data:{p25_voice:{"p25v.in":"11"},p25v:{"p25v.in":"22","p25v.frames":"12"}}};
assert.equal(rawFieldValue(data, "p25v.in"), "11");
assert.equal(rawFieldValue({raw_data:{p25v:{"p25v.in":"22"}}}, "p25v.in"), "22");
assert.equal(rawFieldValue({raw_data:{p25:{"p25.voice":"6"}}}, "p25.voice"), "6");
const rows = [];
const body = {replaceChildren(){rows.length=0;}, append(row){rows.push(row);}};
document.querySelector = () => body;
document.createElement = () => ({children:[], append(child){this.children.push(child);}});
renderRaw(data, true);
assert.equal(rows.length, 3);
assert.equal(rows[0].children[1].textContent, "p25v.in");
assert.equal(rows[0].children[2].textContent, "11");
assert.equal(rows[0].children[3].textContent, "p25_voice");
assert.equal(rows[1].children[3].textContent, "p25v");
assert.equal(rows[2].children[1].textContent, "p25v.frames");
""")

    def test_view_errors_suppress_partial_raw_fallback(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
const data = {
 view_errors:{p25_voice:"voice truncated",p25:"engine truncated"},
 raw_data:{p25_voice:{"p25v.in":"7"},p25:{"p25.on":"1"}}
};
const state = {voice_view_error:"voice truncated",engine_view_error:"engine truncated"};
assert.equal(rawFieldValue(data, "p25v.in", state), null);
assert.equal(rawFieldValue(data, "p25.on", state), null);
assert.equal(rawFieldValue(data, "p25v.in"), "7");
""")

    def test_accessible_help_and_closed_raw_panel(self):
        html = dashboard.HTML_PATH.read_text()
        self.assertIn("<details class=\"panel raw-panel\"", html)
        self.assertNotIn("<details class=\"panel raw-panel\" open", html)
        self.assertIn("Raw debug-link data", html)
        self.assertIn("data-help=", html)
        self.assertIn("tabindex=\"0\"", html)
        self.assertIn("addEventListener(\"focus\"", html)
        for field in ("retunes", "hunts", "fallback", "wrong_sys", "cc_lost", "untuned", "skips", "crc_fail", "crc_taken", "rssi_dbm", "state"):
            self.assertIn('data-field="' + field + '"', html)
        self.assertIn("textContent=value", html)
        self.assertIn("siteHistory", html)
        self.assertIn("site:tick<12?4:5", html)

    def test_roam_bench_panel_and_bridge_required_notice(self):
        html = dashboard.HTML_PATH.read_text()
        self.assertIn('<section class="panel bench-panel" aria-labelledby="bench-title">', html)
        self.assertIn("<h2 id=\"bench-title\">Roam Bench</h2>", html)
        self.assertIn("HOST MODEL / SYNTHETIC", html)
        self.assertIn('id="bench-bridge-notice" class="meta" hidden', html)
        self.assertIn("Bridge required: open the dashboard through the local HTTP server", html)
        self.assertIn("Direct-file demo mode does not capture radio data.", html)
        for control in ("bench-start", "bench-stop", "bench-clear", "bench-csv", "bench-scenario", "bench-run", "bench-threshold", "bench-hysteresis"):
            self.assertIn('id="' + control + '"', html)
        self.assertIn('for="bench-threshold">Threshold (dBm)</label>', html)
        self.assertIn('for="bench-hysteresis">Hysteresis (dB)</label>', html)
        self.assertIn('id="bench-threshold" name="threshold_dbm" type="number" value="-105"', html)
        self.assertIn('id="bench-hysteresis" name="hysteresis_db" type="number" value="6"', html)
        self.assertIn('threshold_dbm:document.getElementById("bench-threshold").valueAsNumber', html)
        self.assertIn('hysteresis_db:document.getElementById("bench-hysteresis").valueAsNumber', html)
        self.assertIn('href="/api/bench/capture.csv"', html)
        self.assertIn('location.protocol==="file:"', html)
        self.assertIn("bench.bridge_required===true", html)
        self.assertIn('document.getElementById("bench-bridge-notice").hidden=!unavailable', html)

    def test_endpoint_exposes_raw_and_site_history(self):
        model = dashboard.DashboardModel()
        p25, core = dashboard.demo_views(12)
        model.update(p25, core, demo=True, now=1.0)
        server = dashboard.DashboardServer(("127.0.0.1", 0), model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen("http://127.0.0.1:%d/api/state" % server.server_port, timeout=2) as response:
                payload = json.loads(response.read())
            self.assertEqual(payload["raw_data"]["p25_trunk"], p25)
            self.assertEqual(payload["raw_data"]["core"], core)
            self.assertEqual(len(payload["site_history"]), 1)
            self.assertEqual(payload["site_history"][0]["site"], 5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class DashboardUiTests(unittest.TestCase):
    def test_live_overview_markup_regression(self):
        html = dashboard.HTML_PATH.read_text()
        panel_start = html.index('<section id="panel-live"')
        overview_start = html.index('<section class="live-overview"', panel_start)
        self.assertEqual(html[panel_start:overview_start].split(">", 1)[1].strip(), "")
        self.assertEqual(html.count('<article class="kpi'), 6)
        for heading in (
            "Follower state", "Receive signal", "CRC health", "Observed site",
            "Voice channel / talkgroup", "Voice / engine health",
        ):
            self.assertEqual(html.count("<h3>" + heading + "</h3>"), 1)
        for element_id in ("rssiGraph", "healthGraph", "voice-health-status", "engine-status"):
            self.assertEqual(html.count('id="' + element_id + '"'), 1)
        overview_end = html.index('<section class="charts overview-charts"', overview_start)
        overview = html[overview_start:overview_end]
        for element_id in ("voice-health-status", "engine-status"):
            self.assertIn('id="' + element_id + '"', overview)

        advanced_tag = '<details class="panel advanced-panel" id="advanced-diagnostics">'
        advanced_start = html.index(advanced_tag)
        advanced_end = html.index(
            '\n</details>\n</section>\n<section id="panel-captures"', advanced_start,
        )
        advanced = html[advanced_start:advanced_end]
        for element_id in (
            "traffic-history-title", "site-history-title", "bench-title", "raw-title", "events-title",
        ):
            self.assertIn('id="' + element_id + '"', advanced)
        self.assertIn("@media(prefers-reduced-motion:reduce)", html)
        self.assertIn("animation:none!important", html)
        self.assertIn("transition:none!important", html)

    def test_live_overview_connection_and_traffic_rendering(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
const connectionNodes = {};
for (const id of ["connection","source","updated","overview-connection","overview-source","overview-updated"]) {
 connectionNodes[id] = {className:"", textContent:""};
}
document.getElementById = id => connectionNodes[id];
function checkConnection(mode, label, source, updated) {
 renderConnection({port:"/dev/test", updated:1700000000}, mode);
 for (const id of ["connection","overview-connection"]) {
  assert.equal(connectionNodes[id].className, "badge " + mode);
  assert.equal(connectionNodes[id].textContent, label);
 }
 for (const id of ["source","overview-source"]) assert.equal(connectionNodes[id].textContent, source);
 for (const id of ["updated","overview-updated"]) assert.equal(connectionNodes[id].textContent, updated);
}
const liveTime = new Date(1700000000 * 1000).toLocaleString();
checkConnection("live", "LIVE · radio data", "Debug link · /dev/test", liveTime);
checkConnection("demo", "DEMO · synthetic data", "Synthetic test stream · not radio data", liveTime);
checkConnection("disconnected", "DISCONNECTED", "No live radio data", "—");

const trafficNodes = {};
document.getElementById = id => trafficNodes[id] || (trafficNodes[id] = {textContent:""});
renderTraffic({target_type:"group", target:201, src:1001, voice_hz:855512500});
assert.equal(trafficNodes["overview-voice"].textContent, "855.51250 MHz");
assert.equal(trafficNodes["overview-talkgroup"].textContent, "Talkgroup 201");
assert.equal(trafficNodes["overview-call-target"].textContent, "Talkgroup 201");
assert.equal(trafficNodes["overview-source-unit"].textContent, "1001");
renderTraffic(null);
assert.equal(trafficNodes["overview-voice"].textContent, "Not tuned");
assert.equal(trafficNodes["overview-talkgroup"].textContent, "Talkgroup not heard");
assert.equal(trafficNodes["overview-call-target"].textContent, "No active call");
assert.equal(trafficNodes["overview-source-unit"].textContent, "Not heard");
""")

    def test_tabs_and_test_sample_checklist_markup(self):
        html = dashboard.HTML_PATH.read_text()
        self.assertIn('role="tablist" aria-label="Dashboard views"', html)
        self.assertIn('id="tab-live" type="button" role="tab" aria-selected="true" aria-controls="panel-live"', html)
        self.assertIn('id="tab-captures" type="button" role="tab" aria-selected="false" aria-controls="panel-captures" tabindex="-1"', html)
        self.assertIn("Live monitor", html)
        self.assertIn("Captures &amp; compare", html)
        self.assertIn('id="panel-live" class="dashboard-tabpanel" role="tabpanel" aria-labelledby="tab-live"', html)
        self.assertIn('id="panel-captures" class="dashboard-tabpanel" role="tabpanel" aria-labelledby="tab-captures" hidden', html)
        self.assertLess(html.index('id="panel-live"'), html.index('id="bench-start"'))
        self.assertLess(html.index('id="panel-captures"'), html.index('id="capture-start"'))
        self.assertEqual(html.count("data-checklist-item="), 8)
        for text in (
            "no TX or radio writes", "live or demo data", "date/time and firmware identity",
            "expected and observed site identity", "duration and operating conditions",
            "started and stopped the capture", "same site and mode",
            "deltas/rates, missing samples, resets", "no audio-quality claim",
            "p2_sync_misses", "SDRTrunk",
        ):
            self.assertIn(text, html)
        self.assertIn('id="sample-checklist-progress" role="status" aria-live="polite"', html)
        self.assertIn('id="sample-checklist-reset" type="button">Reset checklist</button>', html)
        self.assertIn("localStorage", html)

    def test_tabs_support_click_and_keyboard_navigation(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
function makeTab(id, selected) {
 const attrs = {"aria-controls": id === "tab-live" ? "panel-live" : "panel-captures", "aria-selected": String(selected)};
 return {attrs, listeners:{}, tabIndex:0, focused:false,
  setAttribute(key, value){this.attrs[key]=value;}, getAttribute(key){return this.attrs[key];},
  addEventListener(key, listener){this.listeners[key]=listener;}, focus(){this.focused=true;}};
}
const tabs = [makeTab("tab-live", true), makeTab("tab-captures", false)];
const panels = {"panel-live":{hidden:false}, "panel-captures":{hidden:true}};
document.querySelectorAll = () => tabs;
document.getElementById = id => panels[id];
setupDashboardTabs();
assert.equal(tabs[0].getAttribute("aria-selected"), "true");
assert.equal(panels["panel-live"].hidden, false);
assert.equal(panels["panel-captures"].hidden, true);
tabs[1].listeners.click();
assert.equal(tabs[1].getAttribute("aria-selected"), "true");
assert.equal(tabs[0].tabIndex, -1);
assert.equal(panels["panel-live"].hidden, true);
assert.equal(panels["panel-captures"].hidden, false);
let prevented = false;
tabs[0].listeners.keydown({key:"ArrowRight", preventDefault(){prevented=true;}});
assert.equal(prevented, true);
assert.equal(tabs[1].focused, true);
tabs[1].listeners.keydown({key:"Home", preventDefault(){}});
assert.equal(tabs[0].getAttribute("aria-selected"), "true");
tabs[0].listeners.keydown({key:"End", preventDefault(){}});
assert.equal(tabs[1].getAttribute("aria-selected"), "true");
tabs[1].listeners.keydown({key:"ArrowRight", preventDefault(){}});
assert.equal(tabs[0].getAttribute("aria-selected"), "true");
""")

    def test_checklist_persists_only_progress_and_resets(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
const values = {};
globalThis.window = {localStorage:{
 getItem(key){return Object.prototype.hasOwnProperty.call(values, key) ? values[key] : null;},
 setItem(key, value){values[key]=value;}
}};
const items = ["read_only", "live_demo"].map(key => ({dataset:{checklistItem:key}, checked:false, listeners:{},
 addEventListener(name, listener){this.listeners[name]=listener;}}));
const nodes = {
 "sample-checklist-progress":{textContent:""},
 "sample-checklist-storage":{textContent:""},
 "sample-checklist-reset":{listeners:{}, addEventListener(name, listener){this.listeners[name]=listener;}}
};
document.querySelectorAll = () => items;
document.getElementById = id => nodes[id];
setupTestChecklist();
assert.equal(nodes["sample-checklist-progress"].textContent, "0 of 2 checks complete");
items[0].checked = true;
items[0].listeners.change();
assert.equal(nodes["sample-checklist-progress"].textContent, "1 of 2 checks complete");
assert.deepEqual(JSON.parse(values[CHECKLIST_STORAGE_KEY]), {read_only:true});
items[1].checked = true;
items[1].listeners.change();
assert.deepEqual(JSON.parse(values[CHECKLIST_STORAGE_KEY]), {read_only:true, live_demo:true});
nodes["sample-checklist-reset"].listeners.click();
assert.ok(items.every(item => !item.checked));
assert.equal(nodes["sample-checklist-progress"].textContent, "0 of 2 checks complete");
assert.deepEqual(JSON.parse(values[CHECKLIST_STORAGE_KEY]), {});
""")

    def test_checklist_keeps_page_local_state_when_storage_is_unavailable(self):
        run_dashboard_javascript(r"""
const assert = require("node:assert/strict");
globalThis.window = {};
const item = {dataset:{checklistItem:"read_only"}, checked:false, listeners:{},
 addEventListener(name, listener){this.listeners[name]=listener;}};
const nodes = {
 "sample-checklist-progress":{textContent:""},
 "sample-checklist-storage":{textContent:""},
 "sample-checklist-reset":{addEventListener(){}}
};
document.querySelectorAll = () => [item];
document.getElementById = id => nodes[id];
setupTestChecklist();
assert.match(nodes["sample-checklist-storage"].textContent, /page only/);
item.checked = true;
item.listeners.change();
assert.equal(nodes["sample-checklist-progress"].textContent, "1 of 1 checks complete");
assert.equal(item.checked, true);
""")


if __name__ == "__main__":
    unittest.main()
