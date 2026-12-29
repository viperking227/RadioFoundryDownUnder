# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The RadioFoundry Authors
"""Radio-free tests for continuous live P25T capture segments."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p25t_dashboard_server as dashboard


def live_views(site=16):
    values = {key: 0 for key in dashboard.P25_KEYS}
    values.update({
        "state": 2, "on": 1, "rfss": 2, "site": site,
        "wacn": 0xABCDE, "sysid": 0x2A5, "nac": 0x293,
        "cc": 0, "cc_hz": 851033125, "blocks": 10, "crc_fail": 1,
    })
    return {"p25t." + key: str(value) for key, value in values.items()}, {"rssi_dbm": "-80"}


def unknown_site_views():
    p25, core = live_views()
    for key, value in {
        "rfss": "255", "site": "255", "wacn": "0xFFFFFF",
        "sysid": "0xFFFF", "nac": "0xFFF", "cc": "255", "cc_hz": "0",
    }.items():
        p25["p25t." + key] = value
    return p25, core


class ContinuousCaptureTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.now = [1.0]
        self.model = dashboard.DashboardModel(
            capture_db_path=str(Path(self.tempdir.name) / "continuous.sqlite3"),
            clock=lambda: self.now[0],
        )

    def tearDown(self):
        self.model.close()
        self.tempdir.cleanup()

    def poll(self, at, site=16, release="A", demo=False, unknown=False):
        self.now[0] = float(at)
        p25, core = unknown_site_views() if unknown else live_views(site)
        self.model.update(
            p25, core, version={"board": "test-radio", "release": release},
            demo=demo, now=self.now[0],
        )

    def continuous(self):
        return self.model.snapshot()["continuous_capture"]

    def test_automatic_start_and_disable_finishes_persistent_segment(self):
        self.poll(1)
        started = self.model.set_continuous_capture(True, now=1.0)
        self.assertTrue(started["enabled"])
        self.assertTrue(started["active"])
        first_id = started["capture_id"]
        self.poll(2)
        self.assertEqual(self.model.saved_capture(first_id)["sample_count"], 1)
        stopped = self.model.set_continuous_capture(False, now=3.0)
        self.assertFalse(stopped["enabled"])
        self.assertEqual(stopped["status"], "stopped")
        saved = self.model.saved_capture(first_id)
        self.assertEqual(saved["status"], "stopped")
        self.assertGreater(saved["duration"], 0)

    def test_site_identity_change_rolls_over_without_mixing_segments(self):
        self.poll(1)
        first_id = self.model.set_continuous_capture(True, now=1.0)["capture_id"]
        self.poll(2)
        self.poll(3, site=17)
        current = self.continuous()
        second_id = current["capture_id"]
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(current["last_rollover"]["reason"], "site")
        first = self.model.saved_capture(first_id)
        second = self.model.saved_capture(second_id)
        self.assertEqual(first["status"], "stopped")
        self.assertEqual(first["site_id"], "002-16")
        self.assertEqual(first["site_changes"], 0)
        self.assertGreater(first["duration"], 0)
        self.assertEqual(second["status"], "capturing")
        self.assertEqual(second["site_id"], "002-17")
        self.assertEqual(second["site_changes"], 0)
        self.poll(4, site=17)
        self.model.set_continuous_capture(False, now=5.0)
        self.assertGreater(self.model.saved_capture(second_id)["duration"], 0)

    def test_firmware_identity_change_rolls_over_without_mixing_segments(self):
        self.poll(1, release="A")
        first_id = self.model.set_continuous_capture(True, now=1.0)["capture_id"]
        self.poll(2, release="A")
        self.poll(3, release="B")
        second_id = self.continuous()["capture_id"]
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(self.continuous()["last_rollover"]["reason"], "firmware")
        first = self.model.saved_capture(first_id)
        second = self.model.saved_capture(second_id)
        self.assertEqual(first["status"], "stopped")
        self.assertEqual(first["firmware_version"], "A")
        self.assertEqual(first["firmware_changes"], 0)
        self.assertEqual(second["firmware_version"], "B")
        self.assertEqual(second["firmware_changes"], 0)
        self.assertEqual(second["status"], "capturing")

    def test_transient_unknown_site_uses_fallback_and_does_not_roll_over(self):
        self.poll(1)
        capture_id = self.model.set_continuous_capture(True, now=1.0)["capture_id"]
        self.poll(2)
        self.poll(3, unknown=True)
        self.assertEqual(self.continuous()["capture_id"], capture_id)
        self.assertTrue(self.continuous()["active"])
        self.poll(4)
        self.assertEqual(self.continuous()["capture_id"], capture_id)
        self.assertEqual(self.continuous()["rollovers"], 0)
        saved = self.model.saved_capture(capture_id)
        self.assertEqual(saved["site_changes"], 0)
        self.assertEqual(saved["site_identity"]["site"], 16)

    def test_finish_segment_starts_next_segment_while_polling_continues(self):
        self.poll(1)
        first_id = self.model.set_continuous_capture(True, now=1.0)["capture_id"]
        self.poll(2)
        finished = self.model.finish_continuous_segment(now=3.0)
        second_id = finished["capture_id"]
        self.assertNotEqual(first_id, second_id)
        self.assertTrue(finished["enabled"])
        self.assertTrue(finished["active"])
        self.assertEqual(self.model.saved_capture(first_id)["status"], "stopped")
        self.poll(4)
        self.assertEqual(self.model.saved_capture(second_id)["sample_count"], 1)
        self.assertEqual(self.model.snapshot()["updated"], 4.0)
        self.model.set_continuous_capture(False, now=5.0)

    def test_live_and_demo_are_separate_and_demo_cannot_enable_continuous(self):
        self.poll(1)
        capture_id = self.model.set_continuous_capture(True, now=1.0)["capture_id"]
        self.poll(2, demo=True)
        self.assertTrue(self.continuous()["paused"])
        self.assertEqual(self.continuous()["capture_id"], capture_id)
        with self.assertRaises(ValueError):
            self.model.set_continuous_capture(True, now=2.0)
        self.poll(4)
        self.assertTrue(self.continuous()["active"])
        self.assertEqual(self.continuous()["capture_id"], capture_id)
        self.model.set_continuous_capture(False, now=5.0)
        self.assertTrue(all(item["mode"] == "live" for item in self.model.list_captures()))

    def test_old_manual_start_stop_behavior_is_unchanged_when_continuous_is_off(self):
        self.poll(1)
        started = self.model.start_capture(now=2.0, metadata={"label": "manual"})
        manual_id = started["capture_id"]
        self.poll(3)
        stopped = self.model.stop_capture(now=4.0)
        self.assertEqual(stopped["status"], "stopped")
        self.poll(5)
        self.assertEqual(self.model.saved_capture(manual_id)["status"], "stopped")
        self.assertIsNone(self.continuous()["capture_id"])
        self.assertEqual(len(self.model.list_captures()), 1)


class ContinuousHttpTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.model = dashboard.DashboardModel(
            capture_db_path=str(Path(self.tempdir.name) / "http.sqlite3"),
            clock=lambda: 1.0,
        )
        p25, core = live_views()
        self.model.update(p25, core, version={"board": "test-radio", "release": "A"}, now=1.0)
        self.server = dashboard.DashboardServer(("127.0.0.1", 0), self.model)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tempdir.cleanup()

    def post(self, path, body):
        request = Request(
            self.base + path, data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=2) as response:
            return json.loads(response.read())

    def test_continuous_enable_finish_disable_routes_and_state(self):
        enabled = self.post("/api/captures/continuous", {"enabled": True})
        self.assertTrue(enabled["continuous_capture"]["enabled"])
        first_id = enabled["continuous_capture"]["capture_id"]
        finished = self.post("/api/captures/continuous/finish", {})
        self.assertNotEqual(finished["continuous_capture"]["capture_id"], first_id)
        self.assertEqual(self.model.saved_capture(first_id)["status"], "stopped")
        disabled = self.post("/api/captures/continuous", {"enabled": False})
        self.assertFalse(disabled["continuous_capture"]["enabled"])
        with urlopen(self.base + "/api/state", timeout=2) as response:
            state = json.loads(response.read())
        self.assertIn("continuous_capture", state)
        self.assertFalse(state["continuous_capture"]["enabled"])

    def test_continuous_controls_are_labelled(self):
        html = dashboard.HTML_PATH.read_text()
        self.assertIn('id="capture-continuous"', html)
        self.assertIn("Continuous live capture</label>", html)
        self.assertIn('id="capture-finish-segment"', html)
        self.assertIn("Finish segment</button>", html)
        self.assertIn('id="continuous-status" role="status"', html)
        self.assertIn("/api/captures/continuous/finish", html)


if __name__ == "__main__":
    unittest.main()
