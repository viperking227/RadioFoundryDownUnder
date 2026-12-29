<!-- SPDX-License-Identifier: MIT -->
<!-- Copyright (c) 2026 The RadioFoundry Authors -->

# P25T roaming monitor

This directory contains a read-only P25T dashboard, its local HTTP bridge, and radio-free tests. The bridge imports
`DebugLink` from the shared `../rfoundry_debug.py`; it does not include a second debug-link implementation.

## Demo without a radio

From the repository root, run:

```sh
python3 "tools/Trunking Serial Mointor/p25t_dashboard_server.py" --demo
```

Open http://127.0.0.1:8765/ in a browser. The page is labelled `DEMO` and uses synthetic data; no radio hardware or
serial port is accessed. Use `--http-port PORT` to select another local HTTP port and `--interval SECONDS` to change
the update interval.

In PowerShell, quote the complete path because the directory name contains spaces:

```powershell
py "tools/Trunking Serial Mointor/p25t_dashboard_server.py" --demo
```

You can also change into the directory first:

```powershell
cd "tools/Trunking Serial Mointor"
py p25t_dashboard_server.py --demo
```

Opening `p25t_dashboard.html` directly in a browser also starts its built-in synthetic demo. Both demo paths change the
synthetic site after the eleventh poll so the site-history behavior can be exercised without a radio.

## Live radio data

Live mode needs Python 3 and pyserial. Connect a radio with a RadioFoundry debug link, then select its serial device:

```sh
python3 "tools/Trunking Serial Mointor/p25t_dashboard_server.py" --port /dev/ttyACM0
```

On Windows, use the radio's COM port:

```powershell
py "tools/Trunking Serial Mointor/p25t_dashboard_server.py" --port COM3
```

Open http://127.0.0.1:8765/. If `--port` is omitted, `rfoundry_debug.py` uses its normal radio discovery or
`RFOUNDRY_PORT` setting. The monitor only requests version and paged views with the `p25t.` prefix from `p25_trunk`,
the `rssi` prefix from `core`, the `p25.` engine prefix, and the `p25v.` voice prefix from `p25`. Engine and voice
view errors are visible in their panels and in `/api/state`; they do not disconnect the other views.

## Traffic and call history

The normalized state includes the real debug-link fields `p25t.tg`, `p25t.src`, `p25t.dst`, `p25t.unit_call`, and
`p25t.enc`. The **Live traffic** panel shows the current voice call's group talkgroup or unit destination, source,
voice frequency, site, and encrypted status. A unit call uses `dst`; a group call uses `tg`. Missing, zero, or
not-heard values are labelled instead of being filled with invented values.

`/api/state` includes `traffic` (the active call, or `null`) and `traffic_history` (newest first, including the active
call). The host keeps up to 100 call segments in each of the live and demo modes. A segment starts when voice starts,
when its target or voice channel changes, or when a new call starts after leaving voice. Polling an unchanged active
call updates its duration without adding duplicates. Voice exit, a target/channel change, a mode change, or a link
disconnect finalizes the segment with its end time and duration. History entries contain start, end, duration, target,
source, voice channel, site, and encrypted status. The direct-file demo generates explicitly synthetic calls and keeps
the same UI and history behavior.

## Talkgroup debug panel

The **Talkgroup debug** panel shows the current TG ID, group/unit/none call type, source, destination, encryption,
voice frequency, and site from the existing normalized debug-link state and active call. The optional numeric **Watch
TG** input is browser-local: blank or `0` watches any talkgroup. It does not send a radio command or change the
debug-link view.

The status is updated on every poll and when the watch input changes. Its precedence is **ALL CLEAR** when there is
no active voice call or usable target, **ENCRYPTED** when an active call has `enc=1`, **OTHER TG** when a watched
talkgroup differs from an active group call, **WATCHED TG** when they match, **UNIT CALL** for an active unit call,
and **ACTIVE TG** otherwise. Missing or unrecognized encryption is shown as **Unknown** and never as encrypted.

## Trunking metadata

**Trunking metadata** is a collapsed-by-default table of existing raw `p25_trunk` fields. It includes refused grants
and talkgroups, wrong-call detections, grants/follows/encrypted skips, multi-block and PDU counters, and registration,
affiliation, request, and denial fields. Labels are expanded, raw keys remain visible, values use safe text rendering,
and missing or disconnected values remain **Unknown**. The original raw debug-link panel is unchanged.

## Site history and raw debug-link data

`/api/state` includes `site_history`, newest first, with up to 100 segments in each of the live and demo modes. A segment
starts when a known P25T site or control-channel identity is first seen and when RFSS, site, WACN, System ID, NAC, control
channel, or control-channel frequency changes. Unchanged polls update its duration and available RSSI without adding a
duplicate. Entries contain start, end, duration, active, RFSS/site, WACN/System ID/NAC, control channel/frequency, and
RSSI when available. A site change, mode change, or disconnect finalizes the active segment. For site-change detection,
missing and unknown/not-heard fields retain the last known identity value rather than causing a site change. An all-unknown
sample leaves the active segment unchanged; a later genuinely different known identity finalizes it and starts a new
segment. This retention affects only site-change detection; raw and current-state values still report missing or unknown
values. The **Site history** panel shows the same data, and site changes appear in the event timeline.

The model also preserves the original `p25_trunk` and `core` dictionaries as `raw_data` in `/api/state`; normalized state
is unchanged. **Raw debug-link data** is a closed-by-default collapsible panel with human-readable field names, raw keys,
raw values, and source views. It includes core RSSI and synthetic demo values, uses text rendering, and reports missing
or disconnected data explicitly. Hover or keyboard-focus an important field or counter to see its explanation. The
server exposes engine and voice dictionaries as `p25` and `p25_voice`; the page also accepts the direct-file demo's
`p25v` section.

## Interpreting voice diagnostics

Follower retunes and frozen `p25v` counters alone do not prove a firmware fault. Engine `p25.played`, `p25.rx`, and
`p25.voice` counters distinguish rejected calls from missing decoder frames. PCM audio is still required for
audio-quality judgement.

This dashboard is a read-only debug-link monitor and **does not provide audio**. Listening to call audio requires a
separate USRP/PPP audio path; no audio firmware is changed by this tool.

## Roam Bench

The **Roam Bench** panel is available through the local HTTP bridge in both live and labelled demo modes. Start,
stop, clear, and CSV export affect only the host's local bench state. The bridge remains bound to `127.0.0.1`; these
controls do not send debug-link or radio commands. Each mode has its own bounded capture of up to 600 timestamped
samples. Samples include RSSI, follower and call state, site identity, control/voice channels, and counters. The
summary reports site changes and minimum/maximum nonzero RSSI.

Use **Start capture**, **Stop capture**, **Clear capture**, and **CSV download** in the panel. The same operations are
available at `POST /api/bench/start`, `POST /api/bench/stop`, `POST /api/bench/clear`, and
`GET /api/bench/capture.csv`. `/api/state` exposes the current mode's capture as `roam_bench`, including its samples,
summary, duration, and latest scenario result. A CSV request may use `?mode=live` or `?mode=demo` to select a mode.

The scenario selector runs a host-side model with explicit synthetic threshold and hysteresis inputs. It models
nonzero RSSI averaging, two-second weak persistence, 500 ms sample freshness, recovery and candidate margin,
verified candidate identity, and voice/PTT/pending-request suppression. Select a scenario and choose **Run scenario**
to see expected and observed results and PASS/FAIL. **HOST MODEL / SYNTHETIC results do not validate live RF roaming
or radio behavior.** Opening the HTML directly with `file:` disables bench controls and shows a bridge-required
notice; it does not invent a live capture.

## Persistent firmware capture comparison

The **Saved Firmware Captures** panel stores sessions in SQLite. The server uses
`tools/Trunking Serial Mointor/p25t_captures.sqlite3` by default; select another file with
`--capture-db PATH`. The database contains capture metadata and every sample, not just the bounded
in-memory graph buffer. A stopped capture survives server restarts. If the server stops while a
capture is active or paused, reopening the database marks that session `stopped` and `interrupted`;
it is not silently resumed or treated as a complete session.

For a firmware comparison at site `002-16`:

1. Connect the read-only debug link and start the dashboard. Enter a label, `002-16`, and optional
   notes, then select **Start saved capture**. The observed RFSS/site, WACN, system ID, NAC, and
   control channel are saved with the session. Firmware board, release/Git identity, and version
   come from the read-only version view.
2. Capture the first firmware, then select **Stop saved capture**. Perform any firmware change
   separately using the approved procedure; this dashboard never flashes, reboots, writes registers,
   injects keys, transmits, or presses PTT.
3. Start a second saved capture on the same site with the new firmware identity, capture samples,
   and stop it. Select the first session as **Baseline** and the second as **Current**, then select
   **Compare selected**. The panel shows the verdict, score, baseline/current values, deltas, and
   reasons for every metric. **Detail** shows saved metadata and a CSV link includes all samples.

The HTTP API provides `POST /api/captures/start` and `/api/captures/stop` with JSON metadata,
`GET /api/captures`, `GET /api/captures/ID`, `GET /api/captures/ID/csv`, and
`GET /api/captures/compare?baseline_id=ID&current_id=ID`. Comparison also accepts a JSON POST to
`/api/captures/compare`. The existing `/api/bench/start`, `/api/bench/stop`, and bench CSV routes
use the same persistent capture sessions.

### Continuous live capture

Select **Continuous live capture** in **Captures & compare** to opt in to automatic persistent
capture in live mode. The dashboard starts a SQLite segment without **Start saved capture** and
continues capturing on each live poll until the option is cleared. Demo mode never enables or
records a continuous segment; its manual capture controls remain separate.

A known site-identity change finishes the current segment and starts a new one before the changed
sample is saved. Firmware identity changes do the same. Missing or unknown site fields use the
existing last-known site fallback, so a transient unknown sample does not create a false segment.
Each segment therefore contains one observed site identity and one firmware identity. Use
**Finish segment** to finish the current segment and immediately start the next one while live
polling and capture continue. This is a host-side operation, not a radio operation. The saved list
refreshes as segments roll over or are finished.

The HTTP routes are `POST /api/captures/continuous` with `{"enabled": true}` or
`{"enabled": false}`, and `POST /api/captures/continuous/finish` with an empty JSON object.
`/api/state` exposes the option, current segment, status, sample count, and rollover information as
`continuous_capture`. The existing manual `/api/captures/start` and `/api/captures/stop` routes and
their behavior are unchanged.

Continuous segments remain subject to the existing comparison rules: only stopped, complete,
same-mode captures with identical known site identities and single-firmware identities can be
compared. Counter comparisons do not claim PCM/audio quality.

Live and demo sessions are separate databases records and can never be used as each other's
baseline. Comparison requires the same known site identity and the same `live` or `demo` mode.
Active, paused, and interrupted sessions are rejected with HTTP 409 until a new complete session
is started. A session with a site change or a firmware change during the session is also rejected
with HTTP 409; split it into single-site, single-firmware sessions before comparing. A user-supplied
site ID is a label/expectation, not a substitute for the observed identity.

Stopped sessions with no samples, fewer than two valid samples, no positive observed time span, or
no positive duration return an **inconclusive** result with a zero score rather than a better/worse verdict.

Comparisons use counter deltas and rates per observed second, never raw cumulative totals as the
score input. Counter resets are counted and adjusted using the post-reset value, with the adjustment
shown in the metric details. Missing samples break the observed counter chain and make that metric
inconclusive rather than treating missing values as zero. The result includes sample validity and
duration, RSSI count/minimum/maximum/mean, control-channel CRC, loss, hunt, retune, fallback and skip
rates, and available Phase 2 and `p25v.*` voice-path counters. `p25t.p2_sync_misses` and related
`p2` fields are included when a debug-link view supplies them; fields absent from the view remain
`missing`. The current view does not provide `p25t.p2_sync_misses`, so the dashboard does not invent
it. External SDRTrunk reference counts are not available and are not fabricated.

The deterministic score is documented in each comparison response. Each complete comparable metric
contributes its fixed weight: `+weight` for better, `-weight` for worse, and zero for equal. The
score is `100 * signed weight / comparable weight`, from -100 to +100. Missing or gapped metrics are
not scored. **Better** requires at least +10, **worse** requires at most -10, and less than 20%
comparable weight is always **inconclusive**. The panel also shows the individual outcomes, so the
score is never the only result.

These counters do not measure subjective decoded audio quality. PCM audio capture is required for
that assessment; no audio-quality verdict is inferred from voice counters.

## Tests

Run the focused tests from this directory. They use fake links and a loopback HTTP server, not radio hardware. The
inline JavaScript tests use Node.js; without it, those tests are skipped:

```sh
cd "tools/Trunking Serial Mointor"
python3 -m unittest -v test_p25t_dashboard.py test_p25t_captures.py test_p25t_continuous.py
```

In PowerShell:

```powershell
cd "tools/Trunking Serial Mointor"
py -m unittest -v test_p25t_dashboard.py test_p25t_captures.py test_p25t_continuous.py
```
