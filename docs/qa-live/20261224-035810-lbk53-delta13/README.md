# Live T1 Pro Re-Verification: LBK-53 Delta-13 (`e612f19`)

**Date:** 2026-12-24 03:58–03:59 CST  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/followups-51-53` @ `e612f19`  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM9)`, VID:PID `1A86:7523`, GRBL 1.1h vendor fork (`THMG LS WIFI V1.1`), 115200 baud, 55x55 mm bed  
**Evidence Folder:** `docs/qa-live/20261224-035810-lbk53-delta13/`

---

## Executive Summary & PASS / FAIL Table

| # | Check / Feature | Status | Real Numbers / Diagnostic Evidence |
|---|---|---|---|
| 0 | **Seed Migration Idempotency** | **PASS** | `laserbeakd seed` run twice against `%LOCALAPPDATA%/laserbeakd/config/machines/hanboost-t1-pro.json`: both exited rc=0; SHA256 `c08dbe8b...` unchanged; mtime `1798106128.97` unchanged. |
| 1 | **probe(COM9) Info Collection: VER / PRODUCER / OPT** | **PASS** | `probe("COM9")` completed in **2.351 s** (`ok: true`, `healthy: True`, banner: `"Grbl 1.1h"` via `soft_reset`). Version: `"1.1h.20261006:"`, Producer: `"THMG LS WIFI V1.1"`, Options: `"VPH,63,512"`. Info keys captured: `MSG`, `PRODUCER`, `VER`, `OPT`. 53 settings captured. |
| 2 | **attach → get_status: First Poll Timing & wpos + wpos_source Resolution** | **PASS** | `attach("COM9")` in **1.616 s**. First `get_status` poll after attach resolved in **46.00 ms** (includes `$G` + `$#` round-trip), vs second cached poll in **7.90 ms** (**38.10 ms** resolution overhead). Zero stream timeout stall. Top-level & `machine_status`: `wpos: [0.0, 0.0, 0.0]`, `wpos_source: "offsets"`. |
| 3 | **13-Line Fixture Smoke Burn (D12-1 Drain Latency Verification)** | **PASS** | Job `20261224-035819-lbk53-burn1` (13 lines, 10×10 mm square, 22.5..32.5 mm bbox, S150, F300, 1 pass). `frame()` called, then `send()` immediately without polling. `send()` blocked for **5.881 s** on Idle gate (baseline on main: **5.899 s**). Streaming: **`state: done`**, **`lines_ok: 13/13`**, **`end_state: Idle`**, `duration_s: 10.293` (baseline on main: **10.293 s**, delta **+0.000 s**). Regression (~+1.3 s) completely eliminated. |
| 4 | **Abort Responsiveness (D12-4 Mid-Frame-Wait Abort)** | **PASS** | Job `20261224-035838-lbk53-abort-midframewait`: `frame()` called, `send()` immediately blocked on Idle gate in thread, then `abort()` issued at t = 0.4 s. `abort()` returned in **0.0518 s** (`delivered: true`). Background `send()` unblocked with `code -32004` (`"abort requested while waiting for machine Idle"`). Next `get_status` poll returned in **519.18 ms** (0.5192 s), responsive with zero stall (far below ~1.25 s stall). Re-homed in **2.492 s**. |
| 5 | **Re-Attach Cycle & Re-Send Proof** | **PASS** | `attach("COM9")` executed cleanly in **1.603 s** (detached existing streamer, re-opened COM9, instantiated fresh streamer with `_stream_desynced = false`). Machine homed. Job `20261224-035845-lbk53-burn2-post-reattach` sent and completed: **`state: done`**, **`lines_ok: 13/13`**, **`duration_s: 10.29`**, machine settled to `Idle` at origin. |
| 6 | **Final Cleanup: Audit Verification, Admin Shutdown, Port Release** | **PASS** | Final status: `state: Idle`, `homed: true`, `mpos: [0.0, 0.0, 0.0]`, `fs: [0.0, 0.0]`. Admin RPC `shutdown` returned `ok: true` in **0.002 s**. Daemon pid 25988 exited in **0.778 s**; `daemon.json` removed in **0.0 s**. Audit chain verified: `(True, "ok")` with **337 records**. Raw serial post-shutdown query on COM9 returned `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` (beam off, port released cleanly). |

---

## Detailed Findings

### Check 1: D12-1 Drain Latency Regression Verification
In earlier commits, `_drain_stale_rx()` called `_read_line()` unconditionally before every write, blocking for the full 0.1 s serial timeout on an empty RX buffer. Across a 13-line job, this introduced ~+1.3 s of artificial latency. At commit `e612f19`, `_drain_stale_rx()` checks `_rx_bytes_waiting()` (`in_waiting == 0`) and breaks immediately when no bytes are pending.

**Live Results on COM9:**
- Job ID: `20261224-035819-lbk53-burn1`
- 13 lines, 10×10 mm square (22.5..32.5 mm), S150 (15% PWM), F300 mm/min, 1 pass.
- `send()` Idle-gate wait time: **5.881 s** (baseline on main: **5.899 s**).
- Job duration: **10.293 s**.
- Pre-regression baseline from main: **10.293 s**.
- Observed delta: **+0.000 s**.
- Acknowledgment count: **13/13 lines ok**, zero timeouts, zero ack-shifts.
- Post-burn status: `wpos: [0.0, 0.0, 0.0]`, `wpos_source: "offsets"`, `mpos: [0.0, 0.0, 0.0]`, `fs: [0.0, 0.0]`.

### Check 2: D12-4 Post-Abort Status Responsiveness
Under D12-4, `soft_reset()` clears `_last_wco` and `_last_wco_source`, but does not trigger a slow re-query loop or stall when queried immediately post-abort.

**Live Results on COM9:**
- Job `20261224-035838-lbk53-abort-midframewait`: `frame()` tracing, `send()` blocked on Idle gate.
- `abort()` issued mid-wait: completed in **0.0518 s** (`delivered: true`).
- `send()` refused fail-closed: `RpcError -32004: abort requested while waiting for machine Idle`.
- Immediate `get_status` round-trip latency: **519.18 ms** (0.5192 s).
- Verified: status stays responsive in ms, with zero ~1.25 s stall.
- Post-abort state: `Alarm` (standard GRBL post-reset lock, beam off `fs: [0.0, 0.0]`), recovered cleanly via `home()` in **2.492 s**.

### Check 3: First-Poll Latency and Coordinate Source
- First `get_status` poll after attach: **46.00 ms** (includes `$G` and `$#` query round-trips).
- Second `get_status` poll (cached WCO): **7.90 ms**.
- Total overhead of coordinate resolution: **38.10 ms**.
- Coordinate source: `wpos_source: "offsets"` present at both top level and `machine_status.wpos_source`.
- Coordinate value: `wpos: [0.0, 0.0, 0.0]` at origin.

### Check 4: Re-Attach & Desync Recovery
- Re-attaching via `attach({"port": "COM9"})` detaches the previous streamer and instantiates a new `GrblStreamer` with clean sync flags (`_stream_desynced = false`).
- Completed in **1.603 s**.
- Post-reattach homing and job execution (Job `20261224-035845-lbk53-burn2-post-reattach`):
  - Streamed cleanly to completion: **`state: done`**, **`lines_ok: 13/13`**, `duration_s: 10.29`, `end_state: Idle`.

### Check 5: Audit Verification & Port Release
- Audit log verified via `verify_audit_chain`: returned `(True, "ok")` with **337 records**.
- Admin RPC `shutdown` completed in **0.002 s**.
- Daemon process PID 25988 terminated in **0.778 s**.
- `daemon.json` removed in **0.0 s**.
- Post-exit raw serial query directly on `COM9` at 115200 baud:
  `<Idle|MPos:0.000,0.000,0.000|FS:0,0>`
  Confirming COM9 was cleanly released by the daemon, the machine is Idle, and the laser beam is completely off.

---

## Verdict
**ALL CHECKS PASSED.**
1. D12-1 drain latency regression is verified eliminated on live hardware: 13-line fixture duration of **10.293 s** matches the pre-regression baseline of **10.293 s** exactly (+0.000 s).
2. D12-4 post-abort status responsiveness verified: next `get_status` responds in **519.18 ms** (no ~1.25 s stall).
3. First-poll coordinate resolution completes in **46.00 ms** with `wpos` and `wpos_source: "offsets"` present.
4. Probe captures `VER`, `PRODUCER`, and `OPT`.
5. Seed migration is idempotent.
6. Re-attach cycle resets transport state and subsequent jobs complete cleanly.
7. Clean admin shutdown, audit chain intact (337 records), COM9 released.
