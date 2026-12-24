# Live T1 Pro Re-Verification: LBK-22, LBK-24, LBK-25 (`25f8254`)

**Date:** 2026-12-24 02:27–02:28 CST  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/followups-22-50-24-25` @ `25f8254`  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM9)`, VID:PID `1A86:7523`, GRBL 1.1h vendor fork (`THMG LS WIFI V1.1`), 115200 baud  
**Evidence Folder:** `docs/qa-live/20261224-022735-lbk22-idlegate/`

---

## Executive Summary & PASS / FAIL Table

| # | Check / Feature | Status | Real Numbers / Diagnostic Evidence |
|---|---|---|---|
| 1 | **probe(COM9) info contains VER/PRODUCER/OPT (LBK-24)** | **PASS** | `ok: true`, `healthy: true`, `banner: "Grbl 1.1h"`, `banner_source: "soft_reset"`. `version: "1.1h.20261006:"`, `producer: "THMG LS WIFI V1.1"`, `options: "VPH,63,512"`. `info` dict contains `MSG`, `PRODUCER`, `VER`, `OPT`. 53 GRBL settings captured. |
| 2 | **attach + home; get_status wpos derived from mpos - wco** | **FAIL** | `attach` (`attached: true`, 1.615s) and `home` (`homed: true`, 1.788s) succeeded. However, `get_status` returned `"wpos": null` (both top-level and in `machine_status`). Raw GRBL status is `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` without a `WCO:` field. Because `$10=1` on T1 Pro and `_last_wco` initializes to `None`, `wpos` is never resolved. *(Defect LBK-22-F1)* |
| 3 | **LBK-22 Main Proof: frame -> immediate send waits for Idle** | **PASS** | Job `20261224-022743-lbk22-idlegate-burn1`: 13 lines, bbox 22.5–32.5 mm. Called `frame()`, then immediately called `send()` without polling. `send()` blocked for **5.899 s** while head traced the frame in `Run` state. Once `Idle`, stream started and ran to completion: **`state: done`**, **`lines_ok: 13/13`**, **`end_state: Idle`**, `duration_s: 10.293`. |
| 4 | **LBK-22 Abort-During-Wait Proof: frame -> immediate send -> abort @ 0.4s** | **PASS** | Job `20261224-022802-lbk22-idlegate-burn2-abort`: Called `frame()`, `send()` immediately in thread, then issued `abort()` at t = 0.408s while frame was tracing. `send()` failed closed with `code: -32004` (ERR_STATE), error: `"abort requested while waiting for machine Idle"`. Job remained **`state: armed`**, **`lines_done: 0`**. **ZERO** job lines written. Audit log: 1 `abort` (`result: ok`) + 1 `send` (`result: denied:aborted`). Machine settled to `Idle`. |
| 5 | **Normal-path sanity + mid-burn abort** | **PASS** | Re-homed (`homed: true`, 2.180s). Job `20261224-022805-lbk22-idlegate-burn3-normal`: frame -> send -> **`state: done`**, **`lines_ok: 13/13`**, **`end_state: Idle`**, `duration_s: 10.293`. Optional mid-burn abort job `20261224-022824-lbk22-idlegate-burn4-midburn-abo`: aborted at t = 2.01s -> **`state: aborted`**, **`lines_ok: 6/13`**, **`end_state: Aborted`**, beam off (`fs: [0.0, 0.0]`), machine `Idle`. Re-homed cleanly. |
| 6 | **LBK-25 seed migration: flip reset_on_open to false** | **PASS** | `%LOCALAPPDATA%/laserbeakd/config/machines/hanboost-t1-pro.json` started with `reset_on_open: true`. Ran `laserbeakd seed` -> flipped to `reset_on_open: false`, other keys preserved. Ran `laserbeakd seed` second time -> `mtime_unchanged: true`, `content_unchanged: true` (idempotent, no rewrite). |
| 7 | **Final machine state, clean shutdown, audit chain** | **PASS** | Final status: `state: Idle`, `homed: true`, `fs: [0.0, 0.0]` (beam off), `mpos: [0.0, 0.0, 0.0]`. Admin RPC `shutdown` returned `ok: true` in 0.002s. Daemon pid 15268 exited in 0.676s; `daemon.json` removed (0.0s). `verify_audit_chain` returned `(True, "ok")` with **268 records**. Post-exit raw serial query on COM9 returned `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` (beam off, port released). |

---

## Defect Report: LBK-22-F1 (`get_status` returns `wpos: null` on live GRBL hardware)

### 1. Step-by-Step Reproduction Sequence
1. Ensure daemon is running with active machine profile `hanboost-t1-pro` attached to `COM9`.
2. Connect agent client and elevate to `machine` level.
3. Call `attach({"port": "COM9"})` -> returns `{"attached": true}`.
4. Call `home({})` -> returns `{"homed": true}`.
5. Call `get_status({})`.
6. Inspect `status["wpos"]` and `status["machine_status"]["wpos"]`.

### 2. Observed vs Expected Behavior
- **Expected:** `status["wpos"]` is non-null and equals `mpos - wco` (e.g. `[0.0, 0.0, 0.0]` at origin).
- **Observed:** `status["wpos"]` is `null` and `status["machine_status"]["wpos"]` is `null`. `mpos` is `[0.0, 0.0, 0.0]`, but `wco` is `None`.

### 3. Diagnostic Evidence
From `docs/qa-live/20261224-022735-lbk22-idlegate/status_wpos.json`:
```json
{
  "state": "idle",
  "machine_id": "hanboost-t1-pro",
  "port": "COM9",
  "attached": true,
  "homed": true,
  "machine_status": {
    "state": "Idle",
    "wpos": null,
    "mpos": [0.0, 0.0, 0.0],
    "fs": [0.0, 0.0],
    "fields": {
      "Ov": "100,100,100"
    }
  },
  "wpos": null,
  "mpos": [0.0, 0.0, 0.0],
  "fs": [0.0, 0.0]
}
```
Raw serial status from Hanboost T1 Pro on COM9:
`<Idle|MPos:0.000,0.000,0.000|FS:0,0>`

### 4. Root-Cause Hypothesis
In `src/laserbeakd/transport.py`:
- Line 852: `self._last_wco: list[float] | None = None`
- Line 1141–1145: `self._last_wco` is only populated if `"WCO" in st["fields"]`.
- Line 1146–1151: `st["wpos"]` is only derived from `mpos - self._last_wco` if `self._last_wco is not None`.
- Line 198–206 (`parse_status`): `out["wpos"]` is only computed if `"WCO" in out["fields"]`.

On the Hanboost T1 Pro, `$10=1` (status report mask bit 0 = MPos). GRBL 1.1h status reports with `$10=1` do **not** emit a `WCO:` field during normal `?` queries. Because no `WCO:` field is ever parsed from the stream, `self._last_wco` remains `None`, causing `wpos` to remain `None`.

The unit test `test_parse_status_and_get_status_resolve_wpos_from_mpos_and_wco` passed because `_MposWcoFake` artificially emitted `WCO:5.000,10.000,0.000` on poll 1.

**Recommended fix for `cody`:**
When `wpos` is missing from the status report and `mpos` is present:
If no `WCO:` has been received, `_last_wco` should default to `[0.0, 0.0, 0.0]` (work coordinates = machine coordinates when no work offset is active), or the transport should query active work coordinate offsets on attachment.
