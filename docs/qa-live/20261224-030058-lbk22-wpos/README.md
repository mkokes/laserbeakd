# Live T1 Pro Re-Verification: LBK-22 wpos Resolution ($G / $#) (`dbe90ea`)

**Date:** 2026-12-24 03:00–03:02 CST  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/followups-22-50-24-25` @ `dbe90ea`  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM9)`, VID:PID `1A86:7523`, GRBL 1.1h vendor fork (`THMG LS WIFI V1.1`), 115200 baud, 55x55 mm bed  
**Evidence Folder:** `docs/qa-live/20261224-030058-lbk22-wpos/`

---

## Executive Summary & PASS / FAIL Table

| # | Check / Feature | Status | Real Numbers / Diagnostic Evidence |
|---|---|---|---|
| 1 | **probe(COM9) → attach → home; get_status: wpos non-null & = mpos - wco** | **PASS** | `probe(COM9)` succeeded in **2.339 s** (`ok: true`, `banner: "Grbl 1.1h"`, `version: "1.1h.20261006:"`, `producer: "THMG LS WIFI V1.1"`). `attach` in **1.609 s**, `home` in **1.778 s**. `get_status` returned **non-null `wpos: [0.0, 0.0, 0.0]`** at both top-level and `machine_status.wpos` (`mpos: [0.0, 0.0, 0.0]`, derived `wco: [0.0, 0.0, 0.0]`). Defect LBK-22-F1 verified resolved on live hardware. Persistent offsets left at zero to preserve EEPROM calibration; non-zero math proven in `test_delta9_fixes.py`. |
| 2 | **D11-1 Characterisation: prompt $G / $# response & first-poll timing** | **PASS** | Raw serial characterisation: `$G` replied in **7.70 ms** (verbatim line: `[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F300 S150]`); `$#` replied in **27.93 ms** (verbatim first line: `[G54:0.000,0.000,0.000]`). In daemon, the first `get_status` poll after attach completed in **45.40 ms** (0.0454 s), adding only **37.14 ms** of overhead over subsequent cached polls (**8.26 ms**). Zero stream timeout stall. Zero late-ok / ack-shift during burn. |
| 3 | **Smoke Burn: frame → immediate send (Idle wait), job 13/13, end_state Idle** | **PASS** | Job `20261224-030107-lbk22-wpos-burn1`: 13 lines, 10×10 mm square (bbox 22.5–32.5 mm), S150, F300, 1 pass. `frame()` called, then `send()` immediately without polling. `send()` blocked for **5.882 s** on the Idle gate while framing traced, then unblocked into streaming. Job completed: **`state: done`**, **`lines_ok: 13/13`**, **`lines_total: 13`**, **`end_state: Idle`**, `duration_s: 10.293`. Post-burn `get_status` confirmed **`wpos: [0.0, 0.0, 0.0]`** consistent with origin `mpos: [0.0, 0.0, 0.0]`, beam off (`fs: [0.0, 0.0]`). |
| 4 | **Final Cleanup: audit verify chain, clean shutdown, COM9 released** | **PASS** | Final status: `state: Idle`, `homed: true`, `mpos: [0.0, 0.0, 0.0]`, `fs: [0.0, 0.0]`. Admin RPC `shutdown` returned `ok: true` in **0.002 s**. Daemon pid 40368 exited in **0.957 s**; `daemon.json` removed in **0.0 s**. Audit chain verified: `(True, "ok")` with **296 records**. Raw serial post-shutdown query on COM9 returned `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` (beam off, port released cleanly). |

---

## Detailed Findings

### Check 1: wpos Resolution After Attach & Home (LBK-22-F1 Re-test)
In the previous QA round (`20261224-022735-lbk22-idlegate`), Check 2 failed because Hanboost T1 Pro GRBL 1.1h status reports omit the `WCO:` field (`$10=1` mask), leaving `_last_wco = None` and `wpos = None`.
At commit `dbe90ea`, `cody` introduced coordinate resolution querying `$G` + `$#` once per attachment on `request_status()` when the machine is not in motion/hold/alarm.

**Evidence from `status_wpos.json` (after home):**
```json
{
  "state": "idle",
  "machine_id": "hanboost-t1-pro",
  "port": "COM9",
  "attached": true,
  "homed": true,
  "machine_status": {
    "state": "Idle",
    "wpos": [0.0, 0.0, 0.0],
    "mpos": [0.0, 0.0, 0.0],
    "fs": [0.0, 0.0],
    "fields": {}
  },
  "wpos": [0.0, 0.0, 0.0],
  "mpos": [0.0, 0.0, 0.0],
  "fs": [0.0, 0.0]
}
```
- Top-level `wpos`: `[0.0, 0.0, 0.0]` (non-null)
- `machine_status.wpos`: `[0.0, 0.0, 0.0]` (non-null)
- `mpos`: `[0.0, 0.0, 0.0]`
- Derived `wco`: `[0.0, 0.0, 0.0]` (`wpos = mpos - wco = [0.0, 0.0, 0.0]`)

### Check 2: Characterisation of `$G` / `$#` for D11-1
Audit item D11-1 questioned whether the Hanboost T1 Pro controller answers `$#` promptly, or if a late reply / timeout could cause an ack-shift on subsequent lines.

**Direct Controller Serial Timings (`ghash_raw_replies.json`):**
1. `$G`: **7.70 ms** total round-trip.
   ```text
   [GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F300 S150]
   ok
   ```
2. `$#`: **27.93 ms** total round-trip.
   ```text
   [G54:0.000,0.000,0.000]
   [G55:0.000,0.000,0.000]
   [G56:0.000,0.000,0.000]
   [G57:0.000,0.000,0.000]
   [G58:0.000,0.000,0.000]
   [G59:0.000,0.000,0.000]
   [G28:0.000,0.000,0.000]
   [G30:0.000,0.000,0.000]
   [G92:0.000,0.000,0.000]
   [TLO:0.000]
   [PRB:0.000,0.000,0.000:0]
   ok
   ```

**Daemon Poll Latency (`first_poll_timing.json`):**
- First `get_status` poll after attach: **45.40 ms** (includes both `$G` and `$#` query round-trips).
- Second `get_status` poll (cached WCO): **8.26 ms**.
- Total overhead of `$G` + `$#` resolution: **37.14 ms**.
- Timeout check: `timeout_occurred: false` (far below 5.0 s stream timeout).

### Check 3: Smoke Burn & Idle-Gate Execution
- Fixture: 10×10 mm square (22.5..32.5 mm), S150 (15% PWM), F300 mm/min, 1 pass, 13 lines.
- `frame()` called at `t = 0`.
- `send()` called immediately without waiting for `Idle`.
- `send()` blocked for **5.882 s** waiting for framing motion to settle.
- Streaming executed cleanly: 13 lines delivered, 13 `ok` acknowledgments received, zero errors.
- Job duration: **10.293 s**.
- End state: **`Idle`**, beam off (`FS:0,0`), head returned to `MPos:0.000,0.000,0.000`.
- Status post-job: `wpos: [0.0, 0.0, 0.0]`, `mpos: [0.0, 0.0, 0.0]`.

### Check 4: Audit Verification & Port Release
- Audit log verified via `verify_audit_chain`: returned `(True, "ok")` with **296 records**.
- Admin RPC `shutdown` completed in **0.002 s**.
- Daemon process PID 40368 terminated in **0.957 s**.
- `daemon.json` removed in **0.0 s**.
- Post-exit raw serial query directly on `COM9` at 115200 baud:
  `<Idle|MPos:0.000,0.000,0.000|FS:0,0>`
  Confirming COM9 was cleanly released by the daemon, the machine is Idle, and the laser beam is completely off.

---

## Verdict
**ALL 4 CHECKS PASSED.**
Defect LBK-22-F1 is resolved. Coordinate resolution via `$G` and `$#` executes in under 40 ms on the Hanboost T1 Pro with zero timeout risk, zero ack-shift, and consistent `wpos` derivation before, during, and after burn operations.
