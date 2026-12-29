#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The RadioFoundry Authors
"""Read-only P25T monitor bridge and labelled synthetic demo."""
import argparse
import csv
import io
import json
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from p25t_capture_store import (
    BASE_COUNTER_KEYS, CaptureStore, CaptureComparisonError, P2_COUNTER_KEYS,
    P25_ENGINE_KEYS, P25V_COUNTER_KEYS, analyse_capture, canonical_site_id,
    compare_captures, firmware_identity, firmware_version,
)

HTML_PATH = Path(__file__).with_name("p25t_dashboard.html")
P25_KEYS = (
    "state", "on", "cc", "cc_hz", "voice_hz", "rfss", "site", "wacn", "sysid", "nac",
    "blocks", "crc_fail", "crc_taken", "cc_lost", "hunts", "fallback", "wrong_sys",
    "retunes", "untuned", "skips", "tg", "src", "dst", "unit_call", "enc",
    "voice_lost", "unverified", "tdma_rx", "slot", "p2_why",
) + P2_COUNTER_KEYS
CAPTURE_P25_KEYS = tuple(dict.fromkeys(P25_KEYS + P25_ENGINE_KEYS + BASE_COUNTER_KEYS))
P25V_KEYS = P25V_COUNTER_KEYS + (
    "p25v.built", "p25v.queue_max", "p25v.peak", "p25v.underrun_at",
)
COUNTER_KEYS = (
    "blocks", "crc_fail", "crc_taken", "cc_lost", "hunts", "fallback", "wrong_sys",
    "retunes", "untuned", "skips",
)
STATE_NAMES = {0: "Off", 1: "Hunting", 2: "Control channel", 3: "Voice channel"}
HISTORY_KEYS = ("rssi_dbm", "blocks", "crc_fail", "crc_taken", "crc_health")
SITE_KEYS = ("rfss", "site", "wacn", "sysid", "nac", "cc", "cc_hz")
SITE_UNKNOWN = {
    "rfss": {0xFF}, "site": {0xFF}, "wacn": {0xFFFFFF, 0xFFFFFFFF},
    "sysid": {0xFFFF}, "nac": {0xFFF}, "cc": {0xFF}, "cc_hz": {0},
}


def as_int(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip(), 0)
    except (TypeError, ValueError):
        return None


def error_text(value):
    if value is None:
        return None
    text = str(value)
    return text or value.__class__.__name__


def empty_state():
    state = {key: None for key in P25_KEYS + P25V_KEYS + P25_ENGINE_KEYS}
    state.update(
        rssi_dbm=None, crc_health=None, voice_view_error=None, engine_view_error=None,
    )
    return state


def normalize_views(p25, core, voice=None, engine=None, view_errors=None):
    state = {key: None for key in P25V_KEYS + P25_ENGINE_KEYS}
    state.update({key: as_int(p25.get("p25t." + key)) for key in P25_KEYS})
    errors = view_errors or {}
    voice_error = error_text(errors.get("p25_voice"))
    engine_error = error_text(errors.get("p25"))
    engine_source = p25 if engine is None else engine
    if engine_error is None:
        for key in P25_ENGINE_KEYS:
            state[key] = as_int(engine_source.get(key))
    if voice_error is None:
        for source in (p25, voice or {}):
            for key, value in source.items():
                if key.startswith("p25v."):
                    state[key] = as_int(value)
    state["voice_view_error"] = voice_error
    state["engine_view_error"] = engine_error
    state["rssi_dbm"] = as_int(core.get("rssi_dbm"))
    state["crc_health"] = None
    blocks, failed = state["blocks"], state["crc_fail"]
    if blocks is not None and failed is not None and blocks > 0 and 0 <= failed <= blocks:
        state["crc_health"] = round(100.0 * (blocks - failed) / blocks, 3)
    return state


def history_sample(state, now):
    sample = {key: state.get(key) for key in HISTORY_KEYS}
    sample.update(t=now, state=state.get("state"))
    return sample


def site_identity(state, previous=None):
    identity = {}
    for key in SITE_KEYS:
        value = state.get(key)
        if value is None or value in SITE_UNKNOWN[key]:
            value = previous.get(key) if previous is not None else None
        identity[key] = value
    return identity


def site_known(identity):
    return any(value is not None for value in identity.values())


def site_label(identity):
    parts = []
    if identity.get("rfss") is not None or identity.get("site") is not None:
        parts.append("RFSS %s/site %s" % (identity.get("rfss"), identity.get("site")))
    if any(identity.get(key) is not None for key in ("wacn", "sysid", "nac")):
        parts.append("WACN %s/sysid %s/NAC %s" % (
            identity.get("wacn"), identity.get("sysid"), identity.get("nac")))
    if identity.get("cc") is not None or identity.get("cc_hz") is not None:
        parts.append("CC %s/%s Hz" % (identity.get("cc"), identity.get("cc_hz")))
    return ", ".join(parts) if parts else "unknown"


def new_site_segment(identity, state, now):
    segment = {key: identity.get(key) for key in SITE_KEYS}
    segment.update(
        start=now,
        end=None,
        duration=0.0,
        active=True,
        rssi_dbm=state.get("rssi_dbm"),
    )
    return segment


def new_traffic_call(state, now):
    unit_call = state.get("unit_call")
    if unit_call == 0:
        target_type, target = "group", state.get("tg")
    elif unit_call == 1:
        target_type, target = "unit", state.get("dst")
    else:
        target_type, target = "unknown", None
    return {
        "start": now,
        "end": None,
        "duration": 0.0,
        "active": True,
        "target_type": target_type,
        "target": target,
        "tg": state.get("tg"),
        "src": state.get("src"),
        "dst": state.get("dst"),
        "unit_call": unit_call,
        "voice_hz": state.get("voice_hz"),
        "rfss": state.get("rfss"),
        "site": state.get("site"),
        "enc": state.get("enc"),
    }


def update_traffic_call(call, state, now):
    unit_call = state.get("unit_call")
    if unit_call == 0:
        target_type, target = "group", state.get("tg")
    elif unit_call == 1:
        target_type, target = "unit", state.get("dst")
    else:
        target_type, target = "unknown", None
    call.update(
        target_type=target_type,
        target=target,
        tg=state.get("tg"),
        src=state.get("src"),
        dst=state.get("dst"),
        unit_call=unit_call,
        voice_hz=state.get("voice_hz"),
        rfss=state.get("rfss"),
        site=state.get("site"),
        enc=state.get("enc"),
        duration=max(0.0, now - call["start"]),
    )


def traffic_identity(call):
    return call["target_type"], call["target"], call["voice_hz"]


ROAM_CAPTURE_LIMIT = 600
ROAM_THRESHOLD_DBM = -105
ROAM_HYSTERESIS_DB = 6
ROAM_WEAK_PERSISTENCE_S = 2.0
ROAM_FRESHNESS_S = 0.5
ROAM_SYNTHETIC_LABEL = "HOST MODEL / SYNTHETIC - not live radio validation"
CAPTURE_FIELDS = ("timestamp",) + CAPTURE_P25_KEYS + P25V_KEYS + (
    "rssi_dbm", "crc_health", "voice_view_error", "engine_view_error",
)


def capture_sample(state, now):
    sample = {"t": now, "timestamp": now}
    sample.update({key: state.get(key) for key in CAPTURE_P25_KEYS + P25V_KEYS})
    sample.update(
        rssi_dbm=state.get("rssi_dbm"), crc_health=state.get("crc_health"),
        voice_view_error=state.get("voice_view_error"),
        engine_view_error=state.get("engine_view_error"),
    )
    return sample


def capture_csv(samples):
    if hasattr(samples, "samples"):
        samples = samples.samples
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=CAPTURE_FIELDS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for sample in samples:
        row = {key: sample.get(key) for key in CAPTURE_FIELDS}
        row["timestamp"] = sample.get("timestamp", sample.get("t"))
        writer.writerow(row)
    return output.getvalue()


def _nonzero_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number == 0 or number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _boolean(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _roam_sample(t, rssi_dbm, **values):
    sample = {
        "t": t,
        "rssi_dbm": rssi_dbm,
        "state": 2,
        "on": 1,
        "ptt": False,
        "voice_request": "IDLE",
        "candidate_verified": True,
        "candidate_rssi_dbm": -90,
    }
    sample.update(values)
    return sample


ROAM_SCENARIOS = {
    "weak_fresh": {
        "label": "Weak anchor with fresh RSSI",
        "description": "A weak anchor remains weak for two seconds and has a fresh sample; a verified strong candidate is probed.",
        "expected": "Probe requested and candidate swap",
        "expected_probe": True,
        "expected_swap": True,
        "threshold_dbm": ROAM_THRESHOLD_DBM,
        "hysteresis_db": ROAM_HYSTERESIS_DB,
        "samples": [
            _roam_sample(0.0, -110),
            _roam_sample(0.5, -110),
            _roam_sample(1.0, -110),
            _roam_sample(1.5, -110),
            _roam_sample(2.0, -110),
            _roam_sample(2.1, -110),
        ],
    },
    "stale_weak": {
        "label": "Stale weak RSSI",
        "description": "The anchor has been weak for two seconds, but its last nonzero RSSI sample is older than 500 ms.",
        "expected": "No probe",
        "expected_probe": False,
        "expected_swap": False,
        "threshold_dbm": ROAM_THRESHOLD_DBM,
        "hysteresis_db": ROAM_HYSTERESIS_DB,
        "samples": [
            _roam_sample(0.0, -110),
            _roam_sample(1.0, -110),
            _roam_sample(2.0, None),
        ],
    },
    "insufficient_margin": {
        "label": "Insufficient candidate margin",
        "description": "The candidate reaches the threshold but is less than the hysteresis margin above the anchor average.",
        "expected": "Probe may be requested; no candidate swap",
        "expected_probe": None,
        "expected_swap": False,
        "threshold_dbm": ROAM_THRESHOLD_DBM,
        "hysteresis_db": ROAM_HYSTERESIS_DB,
        "samples": [
            _roam_sample(0.0, -110, candidate_rssi_dbm=-105),
            _roam_sample(0.5, -110, candidate_rssi_dbm=-105),
            _roam_sample(1.0, -110, candidate_rssi_dbm=-105),
            _roam_sample(1.5, -110, candidate_rssi_dbm=-105),
            _roam_sample(2.0, -110, candidate_rssi_dbm=-105),
            _roam_sample(2.1, -110, candidate_rssi_dbm=-105),
        ],
    },
    "voice_active": {
        "label": "Voice active",
        "description": "Voice-follower state suppresses an RSSI probe even when the anchor and candidate look eligible.",
        "expected": "No probe",
        "expected_probe": False,
        "expected_swap": False,
        "threshold_dbm": ROAM_THRESHOLD_DBM,
        "hysteresis_db": ROAM_HYSTERESIS_DB,
        "samples": [
            _roam_sample(0.0, -110),
            _roam_sample(1.0, -110),
            _roam_sample(2.1, -110, state=3),
        ],
    },
    "ptt_active": {
        "label": "PTT active",
        "description": "PTT suppresses an RSSI probe even when the anchor and candidate look eligible.",
        "expected": "No probe",
        "expected_probe": False,
        "expected_swap": False,
        "threshold_dbm": ROAM_THRESHOLD_DBM,
        "hysteresis_db": ROAM_HYSTERESIS_DB,
        "samples": [
            _roam_sample(0.0, -110),
            _roam_sample(1.0, -110),
            _roam_sample(2.1, -110, ptt=True),
        ],
    },
    "unverified_candidate": {
        "label": "Unverified candidate identity",
        "description": "A candidate without verified identity cannot trigger a probe or a swap.",
        "expected": "No probe and no swap",
        "expected_probe": False,
        "expected_swap": False,
        "threshold_dbm": ROAM_THRESHOLD_DBM,
        "hysteresis_db": ROAM_HYSTERESIS_DB,
        "samples": [
            _roam_sample(0.0, -110, candidate_verified=False),
            _roam_sample(1.0, -110, candidate_verified=False),
            _roam_sample(2.1, -110, candidate_verified=False),
        ],
    },
}
ROAM_SCENARIOS["voice_ptt"] = ROAM_SCENARIOS["voice_active"]
ROAM_SCENARIO_ALIASES = {
    "weak+fresh": "weak_fresh",
    "weak_fresh_anchor": "weak_fresh",
    "stale_weak_rssi": "stale_weak",
    "insufficient_candidate_margin": "insufficient_margin",
    "voice_or_ptt_active": "voice_ptt",
    "unverified": "unverified_candidate",
}


def scenario_list():
    return [
        {
            "id": name,
            "label": definition["label"],
            "description": definition["description"],
            "expected": definition["expected"],
            "synthetic": True,
        }
        for name, definition in ROAM_SCENARIOS.items()
        if name != "voice_ptt"
    ]


def _canonical_scenario(name):
    key = str(name).strip().lower().replace("-", "_").replace(" ", "_")
    key = ROAM_SCENARIO_ALIASES.get(key, key)
    if key not in ROAM_SCENARIOS:
        raise ValueError("Unknown roam scenario: %s" % name)
    return key


def _candidate_identity_key(identity):
    if isinstance(identity, dict):
        identity = {key: value for key, value in identity.items() if key != "verified"}
    try:
        return json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return repr(identity)


def evaluate_roam_samples(samples, threshold_dbm=ROAM_THRESHOLD_DBM,
                          hysteresis_db=ROAM_HYSTERESIS_DB,
                          weak_persistence_s=ROAM_WEAK_PERSISTENCE_S,
                          freshness_s=ROAM_FRESHNESS_S):
    threshold = float(threshold_dbm)
    hysteresis = float(hysteresis_db)
    persistence = float(weak_persistence_s)
    freshness = float(freshness_s)
    recovery = threshold + hysteresis
    anchor_sum = 0.0
    anchor_count = 0
    candidate_sum = 0.0
    candidate_count = 0
    anchor_average = None
    candidate_average = None
    weak_since = None
    last_rssi_t = None
    candidate_verified = False
    candidate_identity_seen = False
    candidate_identity_key = None
    final = {}
    probe_requested = False
    swap = False
    suppressed = False
    suppression_reason = None
    for item in samples:
        sample = dict(item)
        final = sample
        try:
            now = float(sample.get("t", sample.get("timestamp", 0)))
        except (TypeError, ValueError):
            now = 0.0
        state = as_int(sample.get("state", sample.get("follower_state")))
        control = state == 2
        was_weak = weak_since is not None and anchor_average is not None and anchor_average < recovery
        rssi = _nonzero_number(sample.get("rssi_dbm", sample.get("rssi")))
        if control and rssi is not None:
            if last_rssi_t is not None and now - last_rssi_t > freshness:
                weak_since = None
            anchor_sum += rssi
            anchor_count += 1
            anchor_average = anchor_sum / anchor_count
            if anchor_average >= recovery:
                weak_since = None
            elif anchor_average < threshold:
                if weak_since is None:
                    weak_since = now
            elif was_weak and weak_since is None:
                weak_since = now
            last_rssi_t = now
        identity_present = "candidate_identity" in sample
        identity = sample.get("candidate_identity")
        if identity_present:
            identity_key = _candidate_identity_key(identity)
            if not candidate_identity_seen or identity_key != candidate_identity_key:
                candidate_sum = 0.0
                candidate_count = 0
                candidate_average = None
                candidate_verified = False
            candidate_identity_seen = True
            candidate_identity_key = identity_key
        if isinstance(identity, dict) and "verified" in identity:
            candidate_verified = _boolean(identity.get("verified"))
        elif "candidate_verified" in sample:
            candidate_verified = _boolean(sample.get("candidate_verified"))
        if control:
            candidate_rssi = _nonzero_number(sample.get("candidate_rssi_dbm", sample.get("candidate_rssi")))
            if candidate_rssi is not None:
                candidate_sum += candidate_rssi
                candidate_count += 1
                candidate_average = candidate_sum / candidate_count
        request = str(sample.get("voice_request", sample.get("request", "IDLE"))).upper()
        pending = any(_boolean(sample.get(key)) for key in (
            "pending_request", "request_pending", "voice_request_pending"))
        voice_suppressed = state == 3 or _boolean(sample.get("voice")) or _boolean(sample.get("ptt"))
        voice_suppressed = voice_suppressed or request in ("WAIT", "QUEUED", "TALK") or pending
        control_suppressed = not control
        suppressed = control_suppressed or voice_suppressed
        if voice_suppressed:
            suppression_reason = "voice/PTT/pending request"
        elif control_suppressed:
            suppression_reason = "control channel not active"
        else:
            suppression_reason = None
        weak = weak_since is not None and anchor_average is not None and anchor_average < recovery
        weak_duration = max(0.0, now - weak_since) if weak else 0.0
        fresh = last_rssi_t is not None and 0 <= now - last_rssi_t <= freshness
        candidate_margin = None
        candidate_ok = False
        if anchor_average is not None and candidate_average is not None:
            candidate_margin = candidate_average - anchor_average
            candidate_ok = candidate_average >= threshold and candidate_margin >= hysteresis
        probe_requested = bool(
            weak and weak_duration >= persistence and fresh and
            not suppressed and candidate_verified
        )
        swap = bool(probe_requested and candidate_ok)
        if suppressed:
            reason = "suppressed: " + suppression_reason
        elif not weak:
            reason = "anchor is not weak or has recovered"
        elif weak_duration < persistence:
            reason = "weak persistence has not reached 2 s"
        elif not fresh:
            reason = "last nonzero RSSI sample is stale"
        elif not candidate_verified:
            reason = "candidate identity is not verified"
        elif not candidate_ok:
            reason = "candidate margin or threshold is insufficient"
        elif probe_requested:
            reason = "probe requested; verified candidate has sufficient margin"
        else:
            reason = "no eligible probe"
        result = {
            "anchor_average_dbm": anchor_average,
            "candidate_average_dbm": candidate_average,
            "anchor_weak": weak,
            "weak_since": weak_since,
            "weak_duration_s": weak_duration,
            "last_rssi_t": last_rssi_t,
            "last_rssi_age_s": max(0.0, now - last_rssi_t) if last_rssi_t is not None else None,
            "fresh": fresh,
            "suppressed": suppressed,
            "suppression_reason": suppression_reason,
            "candidate_verified": candidate_verified,
            "candidate_margin_db": candidate_margin,
            "candidate_acceptable": candidate_ok,
            "probe_requested": probe_requested,
            "swap": swap,
            "reason": reason,
            "nonzero_rssi_samples": anchor_count,
            "nonzero_candidate_samples": candidate_count,
            "threshold_dbm": threshold,
            "hysteresis_db": hysteresis,
            "recovery_threshold_dbm": recovery,
            "weak_persistence_s": persistence,
            "freshness_s": freshness,
        }
    if not final:
        result = {
            "anchor_average_dbm": None, "candidate_average_dbm": None,
            "anchor_weak": False, "weak_since": None, "weak_duration_s": 0.0,
            "last_rssi_t": None, "last_rssi_age_s": None, "fresh": False,
            "suppressed": False, "suppression_reason": None,
            "candidate_verified": False, "candidate_margin_db": None,
            "candidate_acceptable": False, "probe_requested": False, "swap": False,
            "reason": "no synthetic samples", "nonzero_rssi_samples": 0,
            "nonzero_candidate_samples": 0, "threshold_dbm": threshold,
            "hysteresis_db": hysteresis, "recovery_threshold_dbm": recovery,
            "weak_persistence_s": persistence, "freshness_s": freshness,
        }
    result["host_model"] = True
    result["synthetic"] = True
    result["label"] = ROAM_SYNTHETIC_LABEL
    return result


def run_roam_scenario(name, samples=None, threshold_dbm=None, hysteresis_db=None):
    key = _canonical_scenario(name)
    definition = ROAM_SCENARIOS[key]
    threshold = definition["threshold_dbm"] if threshold_dbm is None else threshold_dbm
    hysteresis = definition["hysteresis_db"] if hysteresis_db is None else hysteresis_db
    result = evaluate_roam_samples(
        definition["samples"] if samples is None else samples,
        threshold_dbm=threshold,
        hysteresis_db=hysteresis,
    )
    expected_probe = definition["expected_probe"]
    expected_swap = definition["expected_swap"]
    passed = ((expected_probe is None or result["probe_requested"] == expected_probe) and
              (expected_swap is None or result["swap"] == expected_swap))
    observed = "probe + swap" if result["probe_requested"] and result["swap"] else "probe, no swap" if result["probe_requested"] else "no probe"
    result.update(
        scenario=key,
        name=key,
        scenario_label=definition["label"],
        expected=definition["expected"],
        observed=observed,
        passed=passed,
    )
    return result


run_scenario = run_roam_scenario


class RoamScenarioRunner:
    def __init__(self, threshold_dbm=ROAM_THRESHOLD_DBM, hysteresis_db=ROAM_HYSTERESIS_DB):
        self.threshold_dbm = threshold_dbm
        self.hysteresis_db = hysteresis_db

    def run(self, name, threshold_dbm=None, hysteresis_db=None):
        threshold = self.threshold_dbm if threshold_dbm is None else threshold_dbm
        hysteresis = self.hysteresis_db if hysteresis_db is None else hysteresis_db
        return run_roam_scenario(
            name, threshold_dbm=threshold, hysteresis_db=hysteresis)

    def scenarios(self):
        return scenario_list()


class RoamCapture:
    def __init__(self, limit=ROAM_CAPTURE_LIMIT, store=None):
        if limit <= 0:
            raise ValueError("capture limit must be positive")
        self.limit = limit
        self.samples = deque(maxlen=limit)
        self.store = store
        self.capture_id = None
        self.metadata = {}
        self.active = False
        self.paused = False
        self.started_at = None
        self.stopped_at = None
        self._active_since = None
        self._elapsed = 0.0
        self._site_identity = None
        self.site_changes = 0

    def _reset_session(self):
        self.samples.clear()
        self.started_at = None
        self.stopped_at = None
        self._active_since = None
        self._elapsed = 0.0
        self._site_identity = None
        self.site_changes = 0
        self.capture_id = None
        self.metadata = {}

    def start(self, now, metadata=None):
        if self.active:
            return
        if metadata:
            self.metadata.update(metadata)
        new_session = self.store is not None and (self.capture_id is None or self.stopped_at is not None)
        if new_session:
            self._reset_session()
            if metadata:
                self.metadata.update(metadata)
                if metadata.get("site_identity") is not None:
                    self._site_identity = dict(metadata["site_identity"])
            self.started_at = now
            self.capture_id = self.store.create_capture(self.metadata, now)
        self.active = True
        self.paused = False
        self._active_since = now
        if self.started_at is None:
            self.started_at = now
        self.stopped_at = None
        if self.store is not None and self.capture_id is not None:
            self.store.update_capture(
                self.capture_id, now, status="capturing", started_at=self.started_at,
                ended_at=None, duration=self.duration(now), site_identity=self._site_identity or {},
                site_id=self.metadata.get("site_id"), site_changes=self.site_changes,
            )

    def pause(self, now):
        if self.active:
            self._elapsed += max(0.0, now - self._active_since)
            self.active = False
            self.paused = True
            self._active_since = None
            if self.store is not None and self.capture_id is not None:
                self.store.update_capture(
                    self.capture_id, now, status="paused", duration=self.duration(now),
                )

    def resume(self, now):
        if not self.active:
            self.start(now)

    def stop(self, now):
        if self.active:
            self._elapsed += max(0.0, now - self._active_since)
        if self.active or self.paused:
            self.active = False
            self.paused = False
            self._active_since = None
            self.stopped_at = now
            if self.store is not None and self.capture_id is not None:
                self.store.update_capture(
                    self.capture_id, now, status="stopped", ended_at=now,
                    duration=self.duration(now), site_identity=self._site_identity or {},
                    site_id=self.metadata.get("site_id"), site_changes=self.site_changes,
                )

    def clear(self, now=None):
        if self.store is not None and self.capture_id is not None and (self.active or self.paused):
            self.stop(now if now is not None else (self.started_at or 0.0))
        self._reset_session()

    def _update_firmware(self, version):
        if not version:
            return
        old_firmware = dict(self.metadata.get("firmware") or {})
        merged = dict(old_firmware)
        merged.update(version)
        self.metadata["firmware"] = merged
        self.metadata["firmware_identity"] = firmware_identity(merged)
        self.metadata["firmware_version"] = firmware_version(merged) or self.metadata.get("firmware_version")

    def append(self, state, now, version=None):
        if not self.active:
            return
        if version:
            self._update_firmware(version)
        sample = capture_sample(state, now)
        self.samples.append(sample)
        identity = site_identity(sample, self._site_identity)
        if site_known(identity):
            if self._site_identity is not None and site_known(self._site_identity) and identity != self._site_identity:
                self.site_changes += 1
            self._site_identity = identity
            self.metadata["site_id"] = canonical_site_id(identity) or self.metadata.get("site_id")
        if self.store is not None and self.capture_id is not None:
            changes = {
                "site_identity": self._site_identity or {},
                "site_changes": self.site_changes,
                "site_id": self.metadata.get("site_id"),
            }
            if version:
                changes["firmware"] = self.metadata.get("firmware") or version
                changes["firmware_identity"] = self.metadata.get("firmware_identity")
                changes["firmware_version"] = self.metadata.get("firmware_version")
            self.store.append_sample(
                self.capture_id, sample, now, duration=self.duration(now), **changes
            )

    def duration(self, now):
        elapsed = self._elapsed
        if self.active and self._active_since is not None:
            elapsed += max(0.0, now - self._active_since)
        return elapsed

    def summary(self):
        values = [_nonzero_number(sample.get("rssi_dbm")) for sample in self.samples]
        values = [value for value in values if value is not None]
        return {
            "site_changes": self.site_changes,
            "site_change_count": self.site_changes,
            "min_rssi_dbm": min(values) if values else None,
            "max_rssi_dbm": max(values) if values else None,
            "average_rssi_dbm": sum(values) / len(values) if values else None,
        }

    def snapshot(self, now, mode):
        persisted_count = self.store.get_capture(self.capture_id, include_samples=False)["sample_count"] if self.store is not None and self.capture_id is not None else len(self.samples)
        return {
            "mode": mode,
            "active": self.active,
            "paused": self.paused,
            "status": "capturing" if self.active else "paused" if self.paused else "stopped",
            "count": len(self.samples),
            "sample_count": len(self.samples),
            "persisted_sample_count": persisted_count,
            "capture_id": self.capture_id,
            "label": self.metadata.get("label"),
            "site_id": self.metadata.get("site_id"),
            "firmware_identity": self.metadata.get("firmware_identity"),
            "firmware_version": self.metadata.get("firmware_version"),
            "notes": self.metadata.get("notes", ""),
            "limit": self.limit,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "duration": self.duration(now),
            "samples": [dict(sample) for sample in self.samples],
            "summary": self.summary(),
        }

    def csv(self):
        return capture_csv(self.samples)


class DashboardModel:
    def __init__(self, port=None, interval=1.0, history_limit=120, event_limit=80,
                 clock=time.time, traffic_history_limit=100, site_history_limit=100,
                 roam_capture_limit=ROAM_CAPTURE_LIMIT, capture_db_path=None,
                 capture_store=None):
        self.port = port
        self.interval = interval
        self.clock = clock
        self._owns_capture_store = capture_store is None
        self.capture_store = capture_store or CaptureStore(capture_db_path or ":memory:")
        self.capture_store.recover_interrupted(self.clock())
        self._history = deque(maxlen=history_limit)
        self._events = deque(maxlen=event_limit)
        self._captures = {
            "live": RoamCapture(roam_capture_limit, store=self.capture_store),
            "demo": RoamCapture(roam_capture_limit, store=self.capture_store),
        }
        self._continuous_capture = RoamCapture(roam_capture_limit, store=self.capture_store)
        self._continuous_enabled = False
        self._continuous_rollovers = 0
        self._continuous_last_rollover = None
        self._capture_requested = {"live": False, "demo": False}
        self._bench_results = {"live": None, "demo": None}
        self._traffic_histories = {
            "live": deque(maxlen=traffic_history_limit),
            "demo": deque(maxlen=traffic_history_limit),
        }
        self._site_histories = {
            "live": deque(maxlen=site_history_limit),
            "demo": deque(maxlen=site_history_limit),
        }
        self._active_call = None
        self._active_site = None
        self._site_identity = None
        self._traffic_mode = "live"
        self._lock = threading.RLock()
        self._mode = "disconnected"
        self._current = empty_state()
        self._raw = {"p25_trunk": {}, "core": {}}
        self._view_errors = {}
        self._previous = None
        self._updated = None
        self._last_error = None
        self._version = {}

    def close(self):
        if self._owns_capture_store:
            self.capture_store.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _finish_traffic(self, now):
        if self._active_call is None:
            return
        self._active_call.update(
            active=False,
            end=now,
            duration=max(0.0, now - self._active_call["start"]),
        )
        self._active_call = None

    def _finish_site(self, now):
        if self._active_site is None:
            return
        self._active_site.update(
            active=False,
            end=now,
            duration=max(0.0, now - self._active_site["start"]),
        )
        self._active_site = None

    def _start_site(self, identity, state, now):
        self._active_site = new_site_segment(identity, state, now)
        self._site_histories[self._traffic_mode].appendleft(self._active_site)

    def _update_site(self, state, now, changed_mode=False):
        identity = site_identity(state, self._site_identity)
        if changed_mode:
            self._site_identity = identity
            if site_known(identity):
                self._start_site(identity, state, now)
            return None
        if self._site_identity is None:
            self._site_identity = identity
            if site_known(identity):
                self._start_site(identity, state, now)
            return None
        if identity == self._site_identity:
            if self._active_site is not None:
                self._active_site["duration"] = max(0.0, now - self._active_site["start"])
                if state.get("rssi_dbm") is not None:
                    self._active_site["rssi_dbm"] = state.get("rssi_dbm")
            return None
        old_label = site_label(self._site_identity)
        self._finish_site(now)
        self._site_identity = identity
        if site_known(identity):
            self._start_site(identity, state, now)
        return old_label, site_label(identity)

    def _update_traffic(self, state, now):
        if state.get("state") != 3:
            self._finish_traffic(now)
            return
        if self._active_call is not None:
            candidate = new_traffic_call(state, now)
            if traffic_identity(self._active_call) == traffic_identity(candidate):
                update_traffic_call(self._active_call, state, now)
                return
        self._finish_traffic(now)
        self._active_call = new_traffic_call(state, now)
        self._traffic_histories[self._traffic_mode].appendleft(self._active_call)

    def _event(self, message, now):
        self._events.append({"t": now, "message": message})

    def _bench_mode(self, mode=None):
        if mode is not None:
            if mode not in self._captures:
                raise ValueError("bench mode must be live or demo")
            return mode
        if self._mode in self._captures:
            return self._mode
        return self._traffic_mode if self._traffic_mode in self._captures else "live"

    def _sync_capture_mode(self, now):
        for mode, capture in self._captures.items():
            if mode == self._mode and self._capture_requested[mode]:
                capture.resume(now)
            else:
                capture.pause(now)

    def _continuous_metadata(self):
        identity = site_identity(self._current, self._site_identity)
        firmware = dict(self._version)
        return {
            "label": "live continuous capture",
            "mode": "live",
            "site_id": canonical_site_id(identity),
            "site_identity": identity,
            "notes": "Continuous live capture segment.",
            "firmware": firmware,
            "firmware_identity": firmware_identity(firmware),
            "firmware_version": firmware_version(firmware),
        }

    def _sync_continuous_mode(self, now):
        if not self._continuous_enabled:
            return
        if self._mode == "live":
            capture = self._continuous_capture
            if not capture.active and (capture.capture_id is None or capture.stopped_at is not None):
                capture.start(now, metadata=dict(capture.metadata))
            else:
                capture.resume(now)
        else:
            self._continuous_capture.pause(now)

    def _continuous_snapshot_locked(self):
        capture = self._continuous_capture
        snapshot = capture.snapshot(self.clock(), "live")
        snapshot.pop("samples")
        snapshot.pop("summary")
        snapshot.update(
            enabled=self._continuous_enabled,
            rollovers=self._continuous_rollovers,
            last_rollover=dict(self._continuous_last_rollover) if self._continuous_last_rollover else None,
        )
        return snapshot

    def set_continuous_capture(self, enabled, now=None, metadata=None):
        now = self.clock() if now is None else now
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        with self._lock:
            if enabled and self._mode != "live":
                raise ValueError("continuous capture requires live mode")
            self._continuous_enabled = enabled
            if metadata:
                self._continuous_capture.metadata.update(metadata)
            if not enabled:
                self._continuous_capture.stop(now)
            else:
                current = self._continuous_metadata()
                current.update(metadata or {})
                self._continuous_capture.metadata.update(current)
                self._sync_continuous_mode(now)
            return self._continuous_snapshot_locked()

    def _roll_continuous_capture(self, state, version, now):
        capture = self._continuous_capture
        if not capture.active:
            return
        identity = site_identity(state, capture._site_identity)
        site_changed = (
            site_known(identity) and capture._site_identity is not None and
            site_known(capture._site_identity) and identity != capture._site_identity
        )
        merged_firmware = dict(capture.metadata.get("firmware") or {})
        merged_firmware.update(version or {})
        candidate_firmware = firmware_identity(merged_firmware)
        current_firmware = capture.metadata.get("firmware_identity")
        firmware_changed = bool(
            candidate_firmware and current_firmware and candidate_firmware != current_firmware
        )
        if not site_changed and not firmware_changed:
            return
        old_id = capture.capture_id
        capture.stop(now)
        metadata = dict(capture.metadata)
        metadata.update({
            "site_id": canonical_site_id(identity) or metadata.get("site_id"),
            "site_identity": identity,
            "firmware": merged_firmware,
            "firmware_identity": candidate_firmware or current_firmware,
            "firmware_version": firmware_version(merged_firmware) or capture.metadata.get("firmware_version"),
        })
        capture.start(now, metadata=metadata)
        self._continuous_rollovers += 1
        reasons = []
        if site_changed:
            reasons.append("site")
        if firmware_changed:
            reasons.append("firmware")
        self._continuous_last_rollover = {
            "t": now, "finished_capture_id": old_id, "started_capture_id": capture.capture_id,
            "reason": "+".join(reasons),
        }
        self._event(
            "Continuous capture: finished segment #%s and started #%s (%s change)" %
            (old_id, capture.capture_id, "+".join(reasons)), now,
        )

    def finish_continuous_segment(self, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            if not self._continuous_enabled:
                raise ValueError("continuous capture is disabled")
            if self._mode != "live":
                raise ValueError("continuous capture requires live mode")
            capture = self._continuous_capture
            old_id = capture.capture_id
            capture.stop(now)
            metadata = self._continuous_metadata()
            metadata["label"] = capture.metadata.get("label") or metadata["label"]
            metadata["notes"] = capture.metadata.get("notes", metadata["notes"])
            capture.start(now, metadata=metadata)
            self._event(
                "Continuous capture: finished segment #%s and started #%s (Finish segment)" %
                (old_id, capture.capture_id), now,
            )
            return self._continuous_snapshot_locked()

    def _bench_snapshot_locked(self, mode=None):
        selected = self._bench_mode(mode)
        capture = self._captures[selected]
        result = self._bench_results[selected]
        bench = capture.snapshot(self.clock(), selected)
        bench.update(
            source_mode=self._mode,
            scenarios=scenario_list(),
            last_result=dict(result) if result is not None else None,
            bridge_required=self._mode == "disconnected",
            capture_active=capture.active,
            capture_count=len(capture.samples),
            capture_duration=capture.duration(self.clock()),
        )
        return bench

    def bench_snapshot(self, mode=None):
        with self._lock:
            return self._bench_snapshot_locked(mode)

    def start_capture(self, mode=None, now=None, metadata=None, **kwargs):
        now = self.clock() if now is None else now
        metadata = dict(metadata or kwargs or {})
        with self._lock:
            if self._mode == "disconnected":
                raise ValueError("capture requires live or demo data")
            selected = self._bench_mode(mode)
            identity = site_identity(self._current, self._site_identity)
            supplied_site = metadata.get("site_id")
            firmware = dict(self._version)
            firmware.update(metadata.get("firmware") or {})
            capture_metadata = dict(metadata)
            capture_metadata.update({
                "label": capture_metadata.get("label") or "%s capture" % selected,
                "site_id": supplied_site or canonical_site_id(identity),
                "requested_site_id": capture_metadata.get("requested_site_id", supplied_site),
                "notes": capture_metadata.get("notes", ""),
                "mode": selected,
                "firmware": firmware,
                "firmware_identity": capture_metadata.get("firmware_identity") or firmware_identity(firmware),
                "firmware_version": capture_metadata.get("firmware_version") or firmware_version(firmware),
            })
            self._capture_requested[selected] = True
            self._captures[selected].start(now, metadata=capture_metadata)
            self._sync_capture_mode(now)
            return self._bench_snapshot_locked(selected)

    def stop_capture(self, mode=None, now=None, metadata=None, **kwargs):
        now = self.clock() if now is None else now
        metadata = dict(metadata or kwargs or {})
        with self._lock:
            selected = self._bench_mode(mode)
            capture = self._captures[selected]
            if metadata:
                capture.metadata.update(metadata)
                if capture.capture_id is not None:
                    self.capture_store.update_capture(
                        capture.capture_id, now, label=capture.metadata.get("label"),
                        notes=capture.metadata.get("notes", ""),
                    )
            self._capture_requested[selected] = False
            capture.stop(now)
            return self._bench_snapshot_locked(selected)

    def clear_capture(self, mode=None):
        with self._lock:
            selected = self._bench_mode(mode)
            self._capture_requested[selected] = False
            self._captures[selected].clear(self.clock())
            self._bench_results[selected] = None
            return self._bench_snapshot_locked(selected)

    def capture_csv(self, mode=None):
        with self._lock:
            return self._captures[self._bench_mode(mode)].csv()

    def list_captures(self):
        with self._lock:
            return self.capture_store.list_captures()

    def saved_capture(self, capture_id, include_samples=True):
        with self._lock:
            return self.capture_store.get_capture(capture_id, include_samples=include_samples)

    def saved_capture_csv(self, capture_id):
        return capture_csv(self.saved_capture(capture_id)["samples"])

    def compare_saved_captures(self, baseline_id, current_id):
        with self._lock:
            baseline = self.capture_store.get_capture(baseline_id)
            current = self.capture_store.get_capture(current_id)
            return compare_captures(baseline, current)

    def run_scenario(self, name, mode=None, threshold_dbm=None, hysteresis_db=None):
        with self._lock:
            selected = self._bench_mode(mode)
            result = run_roam_scenario(
                name, threshold_dbm=threshold_dbm, hysteresis_db=hysteresis_db)
            self._bench_results[selected] = result
            return result

    def update(self, p25, core, version=None, demo=False, now=None, voice=None,
               engine=None, view_errors=None):
        now = self.clock() if now is None else now
        errors = {}
        for key, value in (view_errors or {}).items():
            text = error_text(value)
            if text is not None:
                errors[key] = text
        state = normalize_views(p25, core, voice=voice, engine=engine, view_errors=errors)
        capture_state = dict(state)
        for key in BASE_COUNTER_KEYS:
            if key not in capture_state:
                capture_state[key] = as_int(p25.get("p25t." + key))
        mode = "demo" if demo else "live"
        prefix = "DEMO " if demo else ""
        with self._lock:
            changed_mode = self._mode != mode
            if changed_mode:
                self._finish_site(now)
                self._finish_traffic(now)
                self._traffic_mode = mode
                self._site_identity = None
                self._mode = mode
                self._sync_capture_mode(now)
            previous = None if changed_mode else self._previous
            if previous is not None:
                if previous.get("state") != state.get("state"):
                    old = STATE_NAMES.get(previous.get("state"), str(previous.get("state")))
                    new = STATE_NAMES.get(state.get("state"), str(state.get("state")))
                    self._event(prefix + "State: " + old + " → " + new, now)
                changed = [key for key in COUNTER_KEYS if previous.get(key) != state.get(key)]
                if changed:
                    self._event(prefix + "Counters: " + ", ".join(
                        "%s %s → %s" % (key, previous.get(key), state.get(key)) for key in changed), now)
            elif changed_mode:
                self._event(prefix + ("synthetic data received; not radio data" if demo else "radio data received"), now)
            site_change = self._update_site(state, now, changed_mode)
            if site_change is not None:
                self._event(prefix + "Site change: " + site_change[0] + " → " + site_change[1], now)
            self._mode = mode
            self._current = state
            self._raw = {
                "p25_trunk": dict(p25), "core": dict(core), "p25": dict(engine or {}),
                "p25_voice": dict(voice or {}), "view_errors": dict(errors),
            }
            self._view_errors = dict(errors)
            self._previous = state
            self._updated = now
            self._last_error = "; ".join(errors.values()) or None
            self._version = dict(version or {})
            self._history.append(history_sample(state, now))
            self._sync_continuous_mode(now)
            if mode == "live" and self._continuous_enabled:
                self._roll_continuous_capture(capture_state, version, now)
                self._continuous_capture.append(capture_state, now, version=version)
            self._captures[mode].append(capture_state, now, version=version if not demo else None)
            self._update_traffic(state, now)

    def disconnect(self, error):
        with self._lock:
            now = self.clock()
            self._finish_site(now)
            self._finish_traffic(now)
            self._site_identity = None
            changed = self._mode != "disconnected" or self._last_error != error
            self._mode = "disconnected"
            self._sync_capture_mode(now)
            self._sync_continuous_mode(now)
            self._current = empty_state()
            self._raw = {"p25_trunk": {}, "core": {}}
            self._view_errors = {}
            self._previous = None
            self._updated = None
            self._last_error = error
            if changed:
                self._event("Disconnected: " + str(error), now)

    def snapshot(self):
        with self._lock:
            return {
                "mode": self._mode,
                "demo": self._mode == "demo",
                "port": self.port if self._mode == "live" else None,
                "updated": self._updated,
                "last_error": self._last_error,
                "view_errors": dict(self._view_errors),
                "interval": self.interval,
                "state": dict(self._current),
                "raw_data": {section: dict(values) for section, values in self._raw.items()},
                "site_history": [dict(item) for item in self._site_histories[self._traffic_mode]],
                "traffic": dict(self._active_call) if self._active_call is not None else None,
                "traffic_history": [dict(item) for item in self._traffic_histories[self._traffic_mode]],
                "history": [dict(item) for item in self._history],
                "events": [dict(item) for item in reversed(self._events)],
                "version": dict(self._version),
                "roam_bench": self._bench_snapshot_locked(self._traffic_mode),
                "continuous_capture": self._continuous_snapshot_locked(),
                "captures": self.capture_store.list_captures(),
            }


def demo_views(tick):
    tick = max(1, int(tick))
    blocks = 100 + tick // 2
    failed = tick // 17
    call_index = tick // 9
    unit_call = int(call_index % 4 == 3)
    state = 3 if tick % 9 == 0 else 1 if tick % 9 == 1 else 2
    voice_hz = 855512500 + (call_index % 2) * 12500
    if call_index % 3 == 2:
        voice_hz += 12500
    values = {
        "state": state, "on": 1, "cc": 0, "cc_hz": 851033125,
        "voice_hz": voice_hz if state == 3 else 0, "rfss": 2, "site": 4 if tick < 12 else 5,
        "wacn": 0xABCDE, "sysid": 0x2A5, "nac": 0x293,
        "tg": 0 if unit_call else 200 + call_index % 3,
        "src": 1000 + call_index, "dst": 7000000 + call_index if unit_call else 0,
        "unit_call": unit_call, "enc": int(call_index % 3 == 2),
        "blocks": blocks, "crc_fail": failed, "crc_taken": tick // 23,
        "cc_lost": tick // 13, "hunts": tick // 11, "fallback": int(tick % 31 == 0),
        "wrong_sys": 0, "retunes": tick // 19, "untuned": 0, "skips": tick // 29,
    }
    p25 = {"p25t." + key: str(value) for key, value in values.items()}
    metadata = {
        "refused": 0, "refused_tg": 0, "wrong_call": 0, "grants": 12,
        "follows": 10, "enc_skip": 0, "mfr": 4, "mbt": 2, "mbt_op": 0,
        "pdu_other": 0, "reg": 4, "req": 0, "aff_tg": 200, "deny_svc": 255,
        "deny_reason": 0, "reg_tx": 1, "reg_ok": 1, "aff_tx": 1, "aff_ok": 1,
        "req_tx": 0, "req_grant": 0, "denials": 0, "queued": 0, "timeouts": 0,
        "send_fail": 0, "inb_busy": 0,
    }
    p25.update({"p25t." + key: str(value) for key, value in metadata.items()})
    return p25, {"rssi_dbm": str(-72 - tick % 7)}


def demo_engine_voice_views(tick, p25):
    def value(key):
        return as_int(p25.get("p25t." + key))

    voice_active = value("state") == 3
    engine = {
        "p25.on": 1,
        "p25.rx": int(voice_active),
        "p25.played": int(voice_active),
        "p25.enc": value("enc"),
        "p25.src": value("src"),
        "p25.dst": value("dst"),
        "p25.nac": value("nac"),
        "p25.run.rx_tgid": value("tg"),
        "p25.rx_calls": tick // 9,
        "p25.units": tick // 5,
        "p25.voice": tick // 2 if voice_active else 0,
        "p25.voice_bad": tick // 37,
        "p25.lc_fail": 0,
        "p25.es_fail": 0,
    }
    voice = {
        "p25v.built": 1,
        "p25v.in": tick // 2 if voice_active else 0,
        "p25v.frames": max(0, tick // 2 - 1) if voice_active else 0,
        "p25v.bad": tick // 41,
        "p25v.concealed": tick // 53,
        "p25v.calls": tick // 9,
        "p25v.underruns": tick // 67,
        "p25v.underrun_at": 0,
        "p25v.overflows": 0,
        "p25v.bit_errors": tick // 71,
        "p25v.queue_max": 4,
        "p25v.peak": 1200 + tick % 5 * 80,
    }
    return (
        {key: str(item) for key, item in engine.items()},
        {key: str(item) for key, item in voice.items()},
    )


class DemoPoller:
    def __init__(self, model):
        self.model = model
        self.tick = 0
        self.stop_event = threading.Event()

    def poll_once(self):
        self.tick += 1
        p25, core = demo_views(self.tick)
        engine, voice = demo_engine_voice_views(self.tick, p25)
        self.model.update(p25, core, demo=True, engine=engine, voice=voice)
        return True

    def run(self):
        while not self.stop_event.is_set():
            self.poll_once()
            self.stop_event.wait(self.model.interval)

    def stop(self):
        self.stop_event.set()


class LivePoller:
    def __init__(self, model, link_factory=None):
        self.model = model
        self.link_factory = link_factory
        self.link = None
        self.version = None
        self.stop_event = threading.Event()

    def _open(self):
        if self.link_factory is not None:
            return self.link_factory()
        from rfoundry_debug import DebugLink
        return DebugLink(self.model.port, timeout=1.0)

    def _close(self):
        if self.link is not None:
            try:
                self.link.close()
            except Exception:
                pass
            self.link = None

    def poll_once(self):
        try:
            if self.link is None:
                self.link = self._open()
            p25 = self.link.view_prefix("p25_trunk", "p25t.")
            try:
                p25.update(self.link.view_prefix("p25_trunk_tx", "p25t."))
            except Exception as exc:
                from rfoundry_debug import DebugLinkError, ST_BAD_ARG
                if not isinstance(exc, DebugLinkError) or exc.status != ST_BAD_ARG:
                    raise
            core = self.link.view_prefix("core", "rssi")
            view_errors = {}
            try:
                voice = self.link.view_prefix("p25", "p25v.")
            except Exception as exc:
                voice = {}
                view_errors["p25_voice"] = error_text(exc)
            try:
                engine = self.link.view_prefix("p25", "p25.")
            except Exception as exc:
                engine = {}
                view_errors["p25"] = error_text(exc)
            try:
                self.version = self.link.version()
            except Exception:
                self.version = {}
            self.model.update(
                p25, core, version=self.version, voice=voice, engine=engine,
                view_errors=view_errors,
            )
            return True
        except Exception as exc:
            self._close()
            self.model.disconnect(str(exc))
            return False

    def run(self):
        try:
            while not self.stop_event.is_set():
                self.poll_once()
                self.stop_event.wait(self.model.interval)
        finally:
            self._close()

    def stop(self):
        self.stop_event.set()


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, model):
        self.model = model
        self.html = HTML_PATH.read_bytes()
        super().__init__(address, DashboardHandler)

    def server_close(self):
        super().server_close()
        self.model.close()


class DashboardHandler(BaseHTTPRequestHandler):
    get_paths = frozenset({
        "/api/bench/capture.csv", "/api/bench/csv", "/api/roam_bench/capture.csv",
        "/api/bench/scenarios", "/api/roam_bench/scenarios", "/api/captures",
        "/api/captures/compare",
    })
    post_paths = frozenset({
        "/api/bench/start", "/api/bench/stop", "/api/bench/clear",
        "/api/roam_bench/start", "/api/roam_bench/stop", "/api/roam_bench/clear",
        "/api/bench/scenario", "/api/bench/scenarios/run", "/api/roam_bench/scenario",
        "/api/captures/start", "/api/captures/stop", "/api/captures/compare",
        "/api/captures/continuous", "/api/captures/continuous/finish",
        "/api/captures/continuous/enable", "/api/captures/continuous/disable",
        "/api/captures/finish-segment",
    })
    continuous_paths = frozenset({
        "/api/captures/continuous", "/api/captures/continuous/finish",
        "/api/captures/continuous/enable", "/api/captures/continuous/disable",
        "/api/captures/finish-segment",
    })
    actions = {
        "/api/bench/start": "start",
        "/api/bench/stop": "stop",
        "/api/bench/clear": "clear",
        "/api/roam_bench/start": "start",
        "/api/roam_bench/stop": "stop",
        "/api/roam_bench/clear": "clear",
    }
    scenario_paths = frozenset({
        "/api/bench/scenario", "/api/bench/scenarios/run", "/api/roam_bench/scenario",
    })

    @classmethod
    def _capture_resource(cls, path):
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[:2] == ["api", "captures"] and parts[2].isdigit():
            return "detail", int(parts[2])
        if len(parts) == 4 and parts[:2] == ["api", "captures"] and parts[2].isdigit() and parts[3] == "csv":
            return "csv", int(parts[2])
        if len(parts) == 3 and parts[:2] == ["api", "captures"] and parts[2].endswith(".csv"):
            capture_id = parts[2][:-4]
            if capture_id.isdigit():
                return "csv", int(capture_id)
        return None

    @classmethod
    def _allowed_methods(cls, path):
        methods = []
        if path in cls.get_paths or cls._capture_resource(path):
            methods.append("GET")
        if path in cls.post_paths:
            methods.append("POST")
        return tuple(methods)

    def _method_not_allowed(self, methods):
        self.send_response(405)
        self.send_header("Allow", ", ".join(methods))
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _reject_wrong_method(self, path, method):
        allowed = self._allowed_methods(path)
        if allowed and method not in allowed:
            self._method_not_allowed(allowed)
            return True
        return False

    def _send(self, body, content_type, extra_headers=None):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send(body, "application/json; charset=utf-8")

    def _request_json(self, length):
        if length > 1048576:
            raise ValueError("Request too large")
        raw = self.rfile.read(length) if length else b"{}"
        request = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        return request

    @staticmethod
    def _capture_ids(query=None, request=None):
        query = query or {}
        request = request or {}
        def value(name):
            short_name = name.replace("_id", "")
            for key in (name, short_name):
                if key in request:
                    return request[key]
            for key in (name, short_name):
                if key in query:
                    item = query[key]
                    return item[0] if isinstance(item, list) else item
            return None
        baseline = value("baseline_id")
        current = value("current_id")
        if baseline is None or current is None:
            raise ValueError("baseline_id and current_id are required")
        return int(baseline), int(current)

    def _send_capture_error(self, exc):
        if isinstance(exc, KeyError):
            self.send_error(404, "Capture not found")
        elif isinstance(exc, CaptureComparisonError):
            self.send_error(409, str(exc))
        else:
            self.send_error(400, str(exc))

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if self._reject_wrong_method(path, "GET"):
            return
        try:
            resource = self._capture_resource(path)
            if path == "/api/state":
                self._json(self.server.model.snapshot())
            elif path == "/api/captures":
                self._json({"ok": True, "captures": self.server.model.list_captures()})
            elif path == "/api/captures/compare":
                baseline, current = self._capture_ids(query)
                result = self.server.model.compare_saved_captures(baseline, current)
                result["ok"] = True
                self._json(result)
            elif resource and resource[0] == "detail":
                capture = self.server.model.saved_capture(resource[1])
                self._json({"ok": True, "capture": capture})
            elif resource and resource[0] == "csv":
                body = self.server.model.saved_capture_csv(resource[1]).encode("utf-8")
                self._send(body, "text/csv; charset=utf-8", {
                    "Content-Disposition": "attachment; filename=p25t-capture-%d.csv" % resource[1],
                })
            elif path in ("/api/bench/capture.csv", "/api/bench/csv", "/api/roam_bench/capture.csv"):
                mode = query.get("mode", [None])[0]
                body = self.server.model.capture_csv(mode=mode).encode("utf-8")
                self._send(body, "text/csv; charset=utf-8", {
                    "Content-Disposition": "attachment; filename=p25t-roam-bench.csv",
                })
            elif path in ("/api/bench/scenarios", "/api/roam_bench/scenarios"):
                self._json({"scenarios": scenario_list(), "label": ROAM_SYNTHETIC_LABEL})
            elif path in ("/", "/index.html"):
                self._send(self.server.html, "text/html; charset=utf-8")
            else:
                self.send_error(404, "Not found")
        except (KeyError, ValueError, TypeError, CaptureComparisonError) as exc:
            self._send_capture_error(exc)

    def do_POST(self):
        path = urlsplit(self.path).path
        if self._reject_wrong_method(path, "POST"):
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("Content-Length must not be negative")
            request = self._request_json(length) if length or path in self.actions or path in self.continuous_paths or path in ("/api/captures/start", "/api/captures/stop", "/api/captures/compare") else {}
            if path in self.actions:
                action = self.actions[path]
                method = getattr(self.server.model, action + "_capture")
                if action == "start":
                    bench = method(metadata=request)
                elif action == "stop":
                    bench = method(metadata=request)
                else:
                    bench = method()
                self._json({"ok": True, "roam_bench": bench})
                return
            if path in ("/api/captures/start", "/api/captures/stop"):
                action = "start" if path.endswith("/start") else "stop"
                method = getattr(self.server.model, action + "_capture")
                bench = method(mode=request.get("mode"), metadata=request)
                capture_id = bench.get("capture_id")
                capture = self.server.model.saved_capture(capture_id, include_samples=False) if capture_id is not None else None
                self._json({"ok": True, "roam_bench": bench, "capture": capture})
                return
            if path in self.continuous_paths:
                if path.endswith("/finish") or path == "/api/captures/finish-segment":
                    continuous = self.server.model.finish_continuous_segment()
                elif path.endswith("/enable"):
                    continuous = self.server.model.set_continuous_capture(True)
                elif path.endswith("/disable"):
                    continuous = self.server.model.set_continuous_capture(False)
                else:
                    if "enabled" not in request:
                        raise ValueError("enabled is required")
                    continuous = self.server.model.set_continuous_capture(request["enabled"])
                self._json({
                    "ok": True, "continuous_capture": continuous,
                    "captures": self.server.model.list_captures(),
                })
                return
            if path == "/api/captures/compare":
                baseline, current = self._capture_ids(request=request)
                result = self.server.model.compare_saved_captures(baseline, current)
                result["ok"] = True
                self._json(result)
                return
            if path in self.scenario_paths:
                name = request.get("scenario", request.get("name"))
                if not name:
                    raise ValueError("scenario name is required")
                result = self.server.model.run_scenario(
                    name, threshold_dbm=request.get("threshold_dbm"),
                    hysteresis_db=request.get("hysteresis_db"),
                )
                self._json({
                    "ok": True, "result": result, "passed": result["passed"],
                    "observed": result["observed"],
                    "roam_bench": self.server.model.bench_snapshot(),
                })
                return
            self.send_error(404, "Not found")
        except (KeyError, ValueError, TypeError, json.JSONDecodeError, CaptureComparisonError) as exc:
            self._send_capture_error(exc)

    def _other_method(self):
        path = urlsplit(self.path).path
        allowed = self._allowed_methods(path)
        if allowed:
            self._method_not_allowed(allowed)
        else:
            self.send_error(404, "Not found")

    do_PUT = _other_method
    do_DELETE = _other_method
    do_PATCH = _other_method
    do_OPTIONS = _other_method


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only P25T roam monitor dashboard")
    parser.add_argument("--port", help="debug-link serial device or serial URL, for example COM3")
    parser.add_argument("--http-port", type=int, default=8765)
    parser.add_argument("--demo", action="store_true", help="serve labelled synthetic data without a radio")
    parser.add_argument("--interval", type=float, default=1.0, help="poll interval in seconds")
    parser.add_argument("--capture-db", default=str(Path(__file__).with_name("p25t_captures.sqlite3")),
                        help="SQLite file for saved captures")
    args = parser.parse_args(argv)
    if args.interval <= 0:
        parser.error("--interval must be greater than zero")
    model = DashboardModel(port=args.port, interval=args.interval, capture_db_path=args.capture_db)
    poller = DemoPoller(model) if args.demo else LivePoller(model)
    server = DashboardServer(("127.0.0.1", args.http_port), model)
    thread = threading.Thread(target=poller.run, name="p25t-poller", daemon=True)
    thread.start()
    print("P25T dashboard: http://127.0.0.1:%d/ (%s)" % (args.http_port, "DEMO" if args.demo else "live"), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        poller.stop()
        thread.join(timeout=2.0)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
