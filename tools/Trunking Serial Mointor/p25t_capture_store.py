# SPDX-License-Identifier: MIT
# Copyright (c) 2026 The RadioFoundry Authors
"""SQLite persistence and deterministic comparison for saved P25T captures."""
import json
import math
import sqlite3
import threading


BASE_COUNTER_KEYS = (
    "blocks", "crc_fail", "crc_taken", "cc_lost", "hunts", "fallback",
    "wrong_sys", "retunes", "untuned", "skips", "voice_lost", "idens",
    "learned", "refused", "grants", "follows", "enc_skip", "mfr", "mbt",
    "pdu_other",
)
P2_COUNTER_KEYS = (
    "p2_sync_misses", "p2_bursts", "p2_isch", "p2_isch_bad", "p2_slips",
    "p2_duid_bad", "p2_pdus", "p2_rs_fail", "p2_crc_fail", "p2_voice",
    "p2_voice_bad", "p2_voice_bits", "p2_ess", "p2_ess_fail", "p2_seeds",
    "p2_lost", "p2_calls",
)
P25V_COUNTER_KEYS = (
    "p25v.in", "p25v.frames", "p25v.bad", "p25v.concealed", "p25v.calls",
    "p25v.underruns", "p25v.overflows", "p25v.bit_errors",
)
P25_ENGINE_KEYS = (
    "p25.on", "p25.rx", "p25.played", "p25.enc", "p25.src", "p25.dst",
    "p25.nac", "p25.run.rx_tgid", "p25.rx_calls", "p25.units", "p25.voice",
    "p25.voice_bad", "p25.lc_fail", "p25.es_fail",
)
P25_ENGINE_COUNTER_KEYS = (
    "p25.rx_calls", "p25.units", "p25.voice", "p25.voice_bad",
    "p25.lc_fail", "p25.es_fail",
)
COUNTER_KEYS = BASE_COUNTER_KEYS + P2_COUNTER_KEYS + P25V_COUNTER_KEYS + P25_ENGINE_COUNTER_KEYS
HEALTH_KEYS = (
    "tdma_rx", "slot", "p2_why", "p25v.built", "p25v.queue_max",
    "p25v.peak", "p25v.underrun_at",
)

METRIC_SPECS = (
    ("crc_fail", "counter", "lower", 10, "CRC failures"),
    ("crc_taken", "counter", "lower", 5, "Blocks taken with bad CRC"),
    ("cc_lost", "counter", "lower", 8, "Control-channel losses"),
    ("hunts", "counter", "lower", 6, "Control-channel hunts"),
    ("retunes", "counter", "lower", 6, "Receiver retunes"),
    ("fallback", "counter", "lower", 4, "Fallback events"),
    ("skips", "counter", "lower", 4, "Skipped units or calls"),
    ("rssi_dbm", "rssi", "higher", 15, "Mean RSSI"),
    ("valid_ratio", "validity", "higher", 7, "Valid sample ratio"),
    ("p2_sync_misses", "counter", "lower", 5, "Phase 2 sync misses"),
    ("p2_crc_fail", "counter", "lower", 5, "Phase 2 CRC failures"),
    ("p2_voice_bad", "counter", "lower", 5, "Phase 2 bad voice blocks"),
    ("p25v.bad", "counter", "lower", 5, "Decoded voice frames bad"),
    ("p25v.concealed", "counter", "lower", 5, "Concealed voice frames"),
    ("p25v.underruns", "counter", "lower", 4, "Voice-path underruns"),
    ("p25v.overflows", "counter", "lower", 3, "Voice-path overflows"),
    ("p25v.bit_errors", "counter", "lower", 3, "Voice-path bit errors"),
)


class CaptureComparisonError(ValueError):
    def __init__(self, message, code="incompatible"):
        super().__init__(message)
        self.code = code


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _loads(value, default):
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _clean(value):
    if value is None:
        return None
    value = float(value)
    return int(value) if value.is_integer() else value


def canonical_site_id(identity):
    if not isinstance(identity, dict):
        return None
    rfss = _number(identity.get("rfss"))
    site = _number(identity.get("site"))
    if rfss is None or site is None or rfss in (255,) or site in (255,):
        return None
    if rfss < 0 or site < 0 or rfss > 255 or site > 255:
        return None
    return "%03d-%02d" % (int(rfss), int(site))


def firmware_version(version):
    if not isinstance(version, dict):
        return None
    for key in ("release", "git", "version"):
        value = version.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return None


def firmware_identity(version):
    if not isinstance(version, dict) or not version:
        return None
    version_value = firmware_version(version)
    board = version.get("board")
    if board and version_value:
        return "%s %s" % (board, version_value)
    return version_value or board or version.get("source") or _json(version)


def _sample_value(sample, key):
    candidates = [key]
    if key.startswith("p25v."):
        candidates.append(key.replace(".", "_", 1))
    else:
        candidates.extend(("p25t." + key, key.replace("p2_", "p25t.p2_", 1)))
    for candidate in candidates:
        if candidate in sample:
            return sample.get(candidate)
    return None


def _timestamp(sample):
    return _number(sample.get("timestamp", sample.get("t")))


def _counter_analysis(samples, key):
    ordered = sorted(
        ((index, _timestamp(sample), sample) for index, sample in enumerate(samples)),
        key=lambda item: (item[1] is None, item[1] if item[1] is not None else 0, item[0]),
    )
    previous = None
    previous_t = None
    first_t = None
    last_t = None
    first_value = None
    last_value = None
    delta = 0.0
    valid_samples = 0
    missing_samples = 0
    resets = 0
    has_gaps = False
    for _, timestamp, sample in ordered:
        value = _number(_sample_value(sample, key))
        if timestamp is None or value is None:
            missing_samples += 1
            has_gaps = True
            previous = None
            previous_t = None
            continue
        if first_t is None:
            first_t = timestamp
            first_value = value
        if previous is not None and previous_t is not None:
            if value < previous:
                resets += 1
                delta += value
            else:
                delta += value - previous
        previous = value
        previous_t = timestamp
        last_t = timestamp
        last_value = value
        valid_samples += 1
    observed_duration = max(0.0, last_t - first_t) if first_t is not None and last_t is not None else 0.0
    rate = delta / observed_duration if observed_duration > 0 else None
    return {
        "delta": _clean(delta),
        "rate_per_s": _clean(rate),
        "observed_duration_s": _clean(observed_duration),
        "first_value": _clean(first_value),
        "last_value": _clean(last_value),
        "valid_samples": valid_samples,
        "missing_samples": missing_samples,
        "resets": resets,
        "reset_count": resets,
        "reset_adjusted": resets > 0,
        "has_gaps": has_gaps,
        "complete": not has_gaps,
    }


def _rssi_analysis(samples):
    values = []
    missing = 0
    for sample in samples:
        value = _number(_sample_value(sample, "rssi_dbm"))
        if value is None or value == 0:
            missing += 1
        else:
            values.append(value)
    if not values:
        return {
            "count": 0, "missing_count": missing, "min_dbm": None,
            "max_dbm": None, "average_dbm": None, "mean_dbm": None,
            "avg_dbm": None, "avg_rssi_dbm": None, "min_rssi_dbm": None,
            "max_rssi_dbm": None,
        }
    average = _clean(sum(values) / len(values))
    return {
        "count": len(values), "missing_count": missing,
        "min_dbm": _clean(min(values)), "max_dbm": _clean(max(values)),
        "average_dbm": average, "mean_dbm": average, "avg_dbm": average,
        "avg_rssi_dbm": average, "min_rssi_dbm": _clean(min(values)),
        "max_rssi_dbm": _clean(max(values)),
    }


def _sample_has_data(sample):
    for key in ("state", "rssi_dbm") + COUNTER_KEYS + HEALTH_KEYS + P25_ENGINE_KEYS:
        if _sample_value(sample, key) is not None:
            return True
    return False


def analyse_capture(capture):
    samples = list(capture.get("samples") or [])
    timestamps = [_timestamp(sample) for sample in samples]
    valid_timestamps = [
        timestamp for timestamp, sample in zip(timestamps, samples)
        if timestamp is not None and _sample_has_data(sample)
    ]
    valid_count = len(valid_timestamps)
    sample_count = len(samples)
    duration = _number(capture.get("duration"))
    if duration is None and valid_timestamps:
        duration = max(0.0, max(valid_timestamps) - min(valid_timestamps))
    duration = max(0.0, duration or 0.0)
    counters = {key: _counter_analysis(samples, key) for key in COUNTER_KEYS}
    rssi = _rssi_analysis(samples)
    health = {}
    available = []
    missing = []
    for key in HEALTH_KEYS:
        value = None
        for sample in reversed(samples):
            candidate = _sample_value(sample, key)
            if candidate is not None:
                value = candidate
                break
        health[key] = value
        (available if value is not None else missing).append(key)
    identity = capture.get("site_identity") or {}
    if isinstance(identity, str):
        identity = _loads(identity, {})
    site_id = capture.get("site_id") or canonical_site_id(identity)
    return {
        "site_id": site_id,
        "site_identity": identity,
        "site_changes": int(capture.get("site_changes") or 0),
        "split_required": bool(int(capture.get("site_changes") or 0)),
        "firmware_identity": capture.get("firmware_identity"),
        "firmware_version": capture.get("firmware_version"),
        "firmware_changed": bool(capture.get("firmware_changes") or 0),
        "sample_count": sample_count,
        "valid_sample_count": valid_count,
        "valid_samples": valid_count,
        "invalid_sample_count": sample_count - valid_count,
        "invalid_samples": sample_count - valid_count,
        "sample_validity": _clean(valid_count / sample_count) if sample_count else None,
        "valid_ratio": _clean(valid_count / sample_count) if sample_count else None,
        "duration": _clean(duration),
        "duration_s": _clean(duration),
        "duration_valid": duration > 0,
        "first_timestamp": _clean(min(valid_timestamps)) if valid_timestamps else None,
        "last_timestamp": _clean(max(valid_timestamps)) if valid_timestamps else None,
        "counter_metrics": counters,
        "rssi": rssi,
        "health": health,
        "available_fields": available,
        "missing_fields": missing,
        "audio_quality": {
            "assessed": False,
            "reason": "PCM audio capture is required for subjective audio quality; counters do not measure decoded audio quality.",
        },
    }


def _metric_value(analysis, kind, key):
    if kind == "counter":
        metric = analysis["counter_metrics"].get(key, {})
        return metric.get("rate_per_s"), metric
    if kind == "rssi":
        return analysis["rssi"].get("average_dbm"), analysis["rssi"]
    if kind == "validity":
        return analysis.get("valid_ratio"), {"sample_count": analysis["sample_count"]}
    return None, {}


def _check_capture_lifecycle(capture, label):
    status = capture.get("status")
    if capture.get("interrupted") or status == "interrupted":
        raise CaptureComparisonError(
            "%s capture was interrupted; start a new complete session." % label,
            "capture_interrupted",
        )
    if status in ("capturing", "paused", "active") or capture.get("active") or capture.get("paused"):
        raise CaptureComparisonError(
            "%s capture is %s; stop it before comparison." % (label, status or "active"),
            "capture_not_stopped",
        )


def _insufficient_capture_reasons(label, analysis):
    if analysis["sample_count"] == 0:
        return ["%s capture has no samples" % label]
    reasons = []
    if analysis["valid_sample_count"] < 2:
        reasons.append("%s capture has fewer than two valid samples" % label)
    first = analysis["first_timestamp"]
    last = analysis["last_timestamp"]
    if first is None or last is None or last <= first:
        reasons.append("%s capture has no positive observed time span" % label)
    if analysis["duration_s"] <= 0:
        reasons.append("%s capture has no positive duration" % label)
    return reasons


def compare_captures(baseline, current):
    _check_capture_lifecycle(baseline, "Baseline")
    _check_capture_lifecycle(current, "Current")
    if baseline.get("mode") != current.get("mode"):
        raise CaptureComparisonError(
            "Live and demo captures cannot be compared; select captures from the same mode.",
            "mode_mismatch",
        )
    if baseline.get("mode") not in ("live", "demo"):
        raise CaptureComparisonError("Capture mode must be live or demo.", "mode_invalid")
    if int(baseline.get("site_changes") or 0) or int(current.get("site_changes") or 0):
        raise CaptureComparisonError(
            "A capture contains site changes; split it by site before comparison.",
            "site_changed",
        )
    baseline_identity = baseline.get("site_identity") or {}
    current_identity = current.get("site_identity") or {}
    if isinstance(baseline_identity, str):
        baseline_identity = _loads(baseline_identity, {})
    if isinstance(current_identity, str):
        current_identity = _loads(current_identity, {})
    baseline_site = canonical_site_id(baseline_identity)
    current_site = canonical_site_id(current_identity)
    if not baseline_site or not current_site:
        raise CaptureComparisonError(
            "Captures must both have a known observed RFSS/site identity; a supplied site ID is only a label.",
            "unknown_site",
        )
    if baseline_site != current_site:
        raise CaptureComparisonError(
            "Captures must have the same known site identity.", "site_mismatch",
        )
    if baseline_identity != current_identity:
        raise CaptureComparisonError(
            "Captures have different RFSS/site, WACN/system/NAC, or control-channel identities.",
            "site_mismatch",
        )
    if int(baseline.get("firmware_changes") or 0) or int(current.get("firmware_changes") or 0):
        raise CaptureComparisonError(
            "A capture contains a firmware change; split it by firmware before comparison.",
            "firmware_changed",
        )
    baseline_analysis = analyse_capture(baseline)
    current_analysis = analyse_capture(current)
    insufficient = (
        _insufficient_capture_reasons("Baseline", baseline_analysis) +
        _insufficient_capture_reasons("Current", current_analysis)
    )
    components = []
    scored_weight = 0
    weighted_score = 0.0
    reasons = []
    for key, kind, direction, weight, label in METRIC_SPECS:
        baseline_value, baseline_detail = _metric_value(baseline_analysis, kind, key)
        current_value, current_detail = _metric_value(current_analysis, kind, key)
        outcome = "missing"
        reason = "Metric is unavailable in baseline or current capture."
        contribution = 0.0
        comparable = False
        if baseline_value is not None and current_value is not None:
            partial = False
            if kind == "counter":
                partial = bool(baseline_detail.get("has_gaps") or current_detail.get("has_gaps"))
                if baseline_detail.get("resets") or current_detail.get("resets"):
                    reason = "Counter reset adjusted using the post-reset value; see reset counts."
            if partial:
                outcome = "inconclusive"
                reason = "A counter has missing samples; the observed rate is not scored."
            else:
                comparable = True
                scored_weight += weight
                if baseline_value == current_value:
                    outcome = "equal"
                    reason = "Baseline and current values are equal."
                elif direction == "lower":
                    outcome = "better" if current_value < baseline_value else "worse"
                else:
                    outcome = "better" if current_value > baseline_value else "worse"
                if outcome == "better":
                    contribution = float(weight)
                    weighted_score += weight
                elif outcome == "worse":
                    contribution = float(-weight)
                    weighted_score -= weight
                else:
                    reason = "No directional difference."
                if kind == "counter" and (baseline_detail.get("resets") or current_detail.get("resets")):
                    reasons.append("%s: %s" % (label, reason))
        else:
            if kind == "counter":
                reason = "No complete observed counter rate is available; missing samples are not treated as zero."
            elif kind == "rssi":
                reason = "No nonzero RSSI samples are available."
            else:
                reason = "No timestamped samples are available."
        components.append({
            "key": key,
            "label": label,
            "kind": kind,
            "direction": direction,
            "weight": weight,
            "baseline": _clean(baseline_value),
            "current": _clean(current_value),
            "baseline_value": _clean(baseline_value),
            "current_value": _clean(current_value),
            "delta": _clean(current_value - baseline_value) if baseline_value is not None and current_value is not None else None,
            "delta_value": _clean(current_value - baseline_value) if baseline_value is not None and current_value is not None else None,
            "outcome": outcome,
            "comparable": comparable,
            "contribution": _clean(contribution),
            "reason": reason,
            "baseline_detail": baseline_detail,
            "current_detail": current_detail,
        })
        if outcome in ("missing", "inconclusive", "worse"):
            reasons.append("%s: %s" % (label, reason))
    coverage = scored_weight / 100.0
    score = round(100.0 * weighted_score / scored_weight, 3) if scored_weight else 0.0
    if insufficient:
        verdict = "inconclusive"
        verdict_reason = "Insufficient capture data: " + "; ".join(insufficient) + "."
        score = 0.0
        coverage = 0.0
    elif not scored_weight or coverage < 0.20:
        verdict = "inconclusive"
        verdict_reason = "Less than 20% of the score weight has comparable, complete metrics."
    elif score >= 10.0:
        verdict = "better"
        verdict_reason = "The deterministic weighted score is at least +10."
    elif score <= -10.0:
        verdict = "worse"
        verdict_reason = "The deterministic weighted score is at most -10."
    else:
        verdict = "inconclusive"
        verdict_reason = "The deterministic weighted score is between -10 and +10."
    return {
        "baseline_id": baseline.get("id"),
        "current_id": current.get("id"),
        "baseline": {
            "id": baseline.get("id"), "label": baseline.get("label"),
            "mode": baseline.get("mode"), "site_id": baseline_site,
            "firmware_identity": baseline.get("firmware_identity"),
            "firmware_version": baseline.get("firmware_version"),
            "sample_count": baseline_analysis["sample_count"],
            "duration_s": baseline_analysis["duration_s"],
            "analysis": baseline_analysis,
        },
        "current": {
            "id": current.get("id"), "label": current.get("label"),
            "mode": current.get("mode"), "site_id": current_site,
            "firmware_identity": current.get("firmware_identity"),
            "firmware_version": current.get("firmware_version"),
            "sample_count": current_analysis["sample_count"],
            "duration_s": current_analysis["duration_s"],
            "analysis": current_analysis,
        },
        "verdict": verdict,
        "verdict_reason": verdict_reason,
        "score": score,
        "score_range": [-100, 100],
        "score_coverage": round(coverage, 3),
        "score_formula": "For each complete comparable metric, +weight for better, -weight for worse, and 0 for equal. Score = 100 * signed weight / comparable weight. Missing or gapped metrics are not scored. Verdict: better at >= +10, worse at <= -10, otherwise inconclusive; less than 20% coverage is always inconclusive.",
        "metrics": components,
        "reasons": reasons,
        "limitations": [
            "Counter rates describe debug-link health, not subjective decoded audio quality.",
            "PCM audio capture is required for subjective audio quality assessment.",
            "External SDRTrunk reference counts are not available to this dashboard and are not included.",
        ],
    }


class CaptureStore:
    def __init__(self, path):
        self.path = str(path)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys=ON")
        if self.path != ":memory:":
            self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS captures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                site_id TEXT,
                requested_site_id TEXT,
                mode TEXT NOT NULL,
                firmware_identity TEXT,
                firmware_version TEXT,
                firmware_json TEXT NOT NULL DEFAULT '{}',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                started_at REAL,
                ended_at REAL,
                duration REAL NOT NULL DEFAULT 0,
                sample_count INTEGER NOT NULL DEFAULT 0,
                site_identity_json TEXT NOT NULL DEFAULT '{}',
                site_changes INTEGER NOT NULL DEFAULT 0,
                firmware_changes INTEGER NOT NULL DEFAULT 0,
                interrupted INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS capture_samples (
                capture_id INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                timestamp REAL,
                payload TEXT NOT NULL,
                PRIMARY KEY (capture_id, seq),
                FOREIGN KEY (capture_id) REFERENCES captures(id) ON DELETE CASCADE
            );
            """
        )
        self._connection.commit()

    def close(self):
        with self._lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
            self._connection.close()

    def _row_dict(self, row):
        if row is None:
            return None
        result = dict(row)
        result["firmware"] = _loads(result.pop("firmware_json"), {})
        result["site_identity"] = _loads(result.pop("site_identity_json"), {})
        result["interrupted"] = bool(result.get("interrupted"))
        result["split_required"] = bool(result.get("site_changes"))
        result["start"] = result.get("started_at")
        result["end"] = result.get("ended_at")
        return result

    def _apply_changes(self, capture_id, changes, now):
        allowed = {
            "label", "site_id", "requested_site_id", "mode", "notes", "status",
            "started_at", "ended_at", "duration", "site_changes", "firmware_changes",
            "interrupted", "site_identity", "firmware", "firmware_identity", "firmware_version",
        }
        assignments = []
        values = []
        firmware = changes.get("firmware")
        for key, value in changes.items():
            if key in ("site_identity", "firmware") or (firmware is not None and key in ("firmware_identity", "firmware_version")):
                continue
            if key == "firmware_changes" and firmware is not None:
                continue
            if key == "site_id" and value is None and changes.get("site_identity") is not None:
                continue
            if key not in allowed:
                raise ValueError("Unknown capture metadata field: %s" % key)
            assignments.append(key + "=?")
            values.append(value)
        if firmware is not None:
            row = self._connection.execute(
                "SELECT firmware_identity, firmware_version, firmware_json, firmware_changes FROM captures WHERE id=?",
                (capture_id,),
            ).fetchone()
            old_identity = row["firmware_identity"] if row else None
            old_version = row["firmware_version"] if row else None
            old_firmware = _loads(row["firmware_json"], {}) if row else {}
            firmware_changes = int(row["firmware_changes"] or 0) if row else 0
            if "firmware_changes" in changes:
                firmware_changes = max(firmware_changes, int(changes["firmware_changes"] or 0))
            merged = dict(old_firmware)
            merged.update(firmware)
            identity = changes.get("firmware_identity") or firmware_identity(merged)
            version = changes.get("firmware_version") or firmware_version(merged)
            if old_identity and identity and old_identity != identity:
                firmware_changes += 1
            elif old_version and version and old_version != version:
                firmware_changes += 1
            assignments.extend(("firmware_identity=?", "firmware_version=?", "firmware_json=?", "firmware_changes=?"))
            values.extend((identity, version, _json(merged), firmware_changes))
        identity = changes.get("site_identity")
        if identity is not None:
            assignments.append("site_identity_json=?")
            values.append(_json(identity))
            if changes.get("site_id") is None:
                assignments.append("site_id=?")
                values.append(canonical_site_id(identity))
        if assignments:
            assignments.append("updated_at=?")
            values.append(now)
            values.append(capture_id)
            self._connection.execute(
                "UPDATE captures SET " + ",".join(assignments) + " WHERE id=?", values
            )

    def create_capture(self, metadata, now):
        mode = metadata.get("mode", "live")
        if mode not in ("live", "demo"):
            raise ValueError("Capture mode must be live or demo")
        firmware = dict(metadata.get("firmware") or {})
        identity = metadata.get("firmware_identity") or firmware_identity(firmware)
        version = metadata.get("firmware_version") or firmware_version(firmware)
        site_identity = dict(metadata.get("site_identity") or {})
        site_id = metadata.get("site_id") or canonical_site_id(site_identity)
        requested_site_id = metadata.get("requested_site_id", metadata.get("site_id"))
        label = str(metadata.get("label") or ("%s capture" % mode)).strip() or "%s capture" % mode
        notes = str(metadata.get("notes") or "")
        with self._lock:
            cursor = self._connection.execute(
                """INSERT INTO captures
                (label,site_id,requested_site_id,mode,firmware_identity,firmware_version,
                 firmware_json,notes,status,started_at,ended_at,duration,sample_count,
                 site_identity_json,site_changes,firmware_changes,interrupted,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (label, site_id, requested_site_id, mode, identity, version, _json(firmware),
                 notes, "capturing", now, None, 0.0, 0, _json(site_identity), 0, 0, 0, now, now),
            )
            self._connection.commit()
            return cursor.lastrowid

    def append_sample(self, capture_id, sample, now, duration=0.0, **changes):
        payload = _json(sample)
        timestamp = _timestamp(sample)
        with self._lock:
            seq = self._connection.execute(
                "SELECT COALESCE(MAX(seq),-1)+1 FROM capture_samples WHERE capture_id=?", (capture_id,)
            ).fetchone()[0]
            self._connection.execute(
                "INSERT INTO capture_samples(capture_id,seq,timestamp,payload) VALUES (?,?,?,?)",
                (capture_id, seq, timestamp, payload),
            )
            changes["duration"] = duration
            self._apply_changes(capture_id, changes, now)
            self._connection.execute(
                "UPDATE captures SET sample_count=sample_count+1, updated_at=? WHERE id=?",
                (now, capture_id),
            )
            self._connection.commit()

    def update_capture(self, capture_id, now, **changes):
        with self._lock:
            self._apply_changes(capture_id, changes, now)
            self._connection.commit()
            return self.get_capture(capture_id, include_samples=False)

    def get_capture(self, capture_id, include_samples=True):
        with self._lock:
            row = self._connection.execute("SELECT * FROM captures WHERE id=?", (capture_id,)).fetchone()
            result = self._row_dict(row)
            if result is None:
                raise KeyError(capture_id)
            if include_samples:
                rows = self._connection.execute(
                    "SELECT payload FROM capture_samples WHERE capture_id=? ORDER BY seq", (capture_id,)
                ).fetchall()
                result["samples"] = [_loads(row[0], {}) for row in rows]
            else:
                result["samples"] = []
            return result

    def list_captures(self):
        with self._lock:
            rows = self._connection.execute("SELECT * FROM captures ORDER BY id DESC").fetchall()
            return [self._row_dict(row) for row in rows]

    def recover_interrupted(self, now):
        with self._lock:
            cursor = self._connection.execute(
                """UPDATE captures SET status='stopped', ended_at=COALESCE(ended_at,?),
                   interrupted=1, updated_at=? WHERE status IN ('capturing','paused')""",
                (now, now),
            )
            self._connection.commit()
            return cursor.rowcount
