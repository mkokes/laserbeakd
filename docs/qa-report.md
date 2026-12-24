<img src="../assets/logo.svg" alt="laserbeakd logo" width="72" align="right">

# QA Report: laserbeakd MVP Verification (LBK-9)

**Date:** 2026-12-21  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `feat/mvp` (commit `06b555d`)  
**Target:** laserbeakd — agent-native laser engraver controller (GRBL over USB serial)  
**Jira Deliverable:** LBK-9  

---

## Executive Summary

| Verification Area | Status | Notes |
|---|---|---|
| **1. Code Quality & Test Gates** | **PASSED** | 116 passed, 1 skipped (`test_transport.py:202` requires `LASERBEAKD_PORT`). Ruff: all checks passed. |
| **2. Daemon E2E on Fake Harness** | **PASSED** | Full loop: detect → probe → status → prepare SVG/PNG → preview → grant → home → frame → send → mid-job get_job → abort → evidence/audit/result verification. |
| **3. Facades (MCP & HTTP)** | **PASSED** | MCP: 18 tools listed (stdio & in-memory); HTTP: strictly binds 127.0.0.1 (0.0.0.0 & external rejected), `/health` + `/rpc` verified. |
| **4. Live T1 Pro Smoke** | **PASSED — 1 new low defect** | Re-verified live on COM8 against `2d5ed8f` (2026-12-23, see [Live T1 Pro Smoke re-verification](#live-t1-pro-smoke-re-verification-lbk-9-lbk-18-21)). `probe` now ok/healthy (`banner_source soft_reset`, banner `Grbl 1.1h`, `$$` diff `{}`); the 10×10 mm S150/F300 outline burns **13/13** in 10.29 s with an 8.10 s motion-aware `M5` ok-wait and **no watchdog** (**LBK-9-F2** fixed); the mid-stream abort writes one marker + one feed-hold/soft-reset trail line with `lines_ok == lines_done == 25`, spindle reported 0 in 0.52–0.54 s (**LBK-9-F3** fixed); `shutdown` exits the serve process in 0.72 s and removes `daemon.json` (**LBK-9-F4** fixed). One new finding: `probe` still loses `$I` `VER`/`PRODUCER`/`OPT` on this board (**LBK-9-F5**, Low). LBK-22 (`send` not gated on Idle after `frame`) remains open — workaround applied. |
| **4a. Live re-verify — delta-2 audit fixes (`fix/delta2-audit` @ `589a780`)** | **PARTIAL — 2 new findings; 1 step failed, 1 blocked by a hardware USB drop** | Probe live + refused while attached (`denied:attached`) and streaming (`denied:busy`); attach/home; the 10×10 mm S150/F300 outline burns **13/13** in 10.293 s with **35 in-wait `?` status updates** (0.2 s cadence) and no watchdog; read-level/machine-level `shutdown` refused (`-32001`, `denied:admin`) and **admin-only** `shutdown` exits the daemon in 0.15 s, removes `daemon.json`; HTTP `shutdown` refused (`denied:facade`); audit chain valid (94 records, 38 new). **The LBK-27 parked-head job did not trip the beam-on/no-motion rule in 2.31 s of in-wait** because the board clamped `F0.001` → `FS 1.0` and the head crawled (0.35 mm/s) — every `?` sample saw a position delta (**LBK-9-F6**); **then the CH340 dropped off the USB bus** (17:57:26, PnP removal) → job `Error` (LBK-9-F7 state-hygiene gap), abort test and final machine state blocked. See [delta-2 audit fixes](#live-t1-pro-smoke--delta-2-audit-fixes-fixdelta2-audit--589a780). |
| **4b. Live re-verify — delta-3 audit fixes (`fix/delta2-audit` @ `d86ebf6`)** | **PARTIAL — 11 of 12 steps PASS; the parked-head trip is not exercisable with the 1 mm fixture; 1 new finding** | Probe ok/healthy (`Grbl 1.1h`, 53 settings, diff `{}`) and every probe audit record now carries `session_id`; bad bauds `-32602` `denied:params`; `COM8` / `\\.\COM8` / `//./COM8` / `\\.\com8` all refused `-32003` `denied:attached` while attached (alias bypass closed); the 10×10 mm S150/F300 outline burns **13/13** in 10.294 s with 35 in-wait `?` updates and no watchdog; a below-`min_feed` preset (F30, F1) is **honoured and flagged** (`feed_below_min_feed`, `warnings`, preview issue, `; WARNING:` header, `G1 F30`); mid-stream **abort** returns `{aborted, was_streaming, delivered}` with one marker + one trail and `lines_ok == lines_done == 61`; read/machine-level `shutdown` refused `-32001`, **admin** `shutdown` exits in 0.156 s and removes `daemon.json`; `get_status` exposes `link/serial_lost/serial_error/machine_status_stale`; audit chain valid (138 records, 44 new); stderr 0 bytes; machine left `Idle`, beam off, port released. **The LBK-32/36 parked-head creep job did NOT trip** because the fork's clamped creep finishes the 1 mm move in **2.81 s**, shorter than the new LBK-36 **5.0 s** in-wait floor (the rate rule itself is correct: a 4 mm creep with the default thresholds trips at 5.511 s in-process) — **LBK-9-F9**; the guard + intervention chain did run live on a rejected `G4` line (`GuardViolation`). See [delta-3 audit fixes](#live-t1-pro-smoke--delta-3-audit-fixes-fixdelta2-audit--d86ebf6). |
| **4c. Live re-verify — delta-5 follow-up fixes (`fix/delta5-followups` @ `c33190b`)** | **PASSED** | Re-verified live on COM9 (`USB-SERIAL CH340 (COM9)` after USB re-enumeration). All 7 verification steps **PASSED**. Fresh `probe` ok/healthy (`Grbl 1.1h`, 53 settings, diff `{}`); attach/home. Burn A (10×10 mm S150/F300) burns **13/13** in 10.288 s (`end_state Idle`, no watchdog). Burn B (**THE key new check — slow path**, 4×4 mm S80/F30, LBK-43/45) completes **13/13** in **33.964 s** with trailing `M5` ok withheld for ~34 s, **no `ok_timeout`**, **no `laser_on_no_motion`**, in-wait polls continuously recorded throughout the 34 s wait. Burn C (mixed-feed fast F300 then slow F20, D6-1 regression shape, LBK-46) completes **12/12** in **14.800 s** with **no false trip** (the shape that false-tripped at `814d747` completes cleanly). Burn D (dense short-segment raster dither, LBK-45) completes **72/72** in **18.714 s** with no false trip from every-line extended wait and no `ok_timeout`. Mid-stream **abort** on 240-seg job returns `{aborted, was_streaming, delivered}` in 0.052 s, single marker + single trail line, `lines_ok 61 == lines_done 61`. Read/machine-level `shutdown` refused `-32001`, **admin** `shutdown` exits in 1.007 s and removes `daemon.json`; stderr 0 bytes; raw `?` `<Idle|MPos:23.795,32.496,0.000|FS:0,0>` beam off; port released; audit chain valid (202 records). See [delta-5 follow-up fixes](#live-t1-pro-smoke--delta-5-follow-up-fixes-fixdelta5-followups--c33190b). |
| **4d. Live re-verify — delta-13 follow-up fixes (`fix/followups-51-53` @ `e612f19`)** | **PASSED** | Re-verified live on COM9 (`USB-SERIAL CH340 (COM9)`). All 7 verification checks **PASSED**. D12-1 drain latency regression verified eliminated: 13-line fixture duration **10.293 s** matches pre-regression baseline of **10.293 s** exactly (+0.000 s delta); `send()` Idle-gate wait **5.881 s** (baseline 5.899 s). D12-4 post-abort status responsiveness verified: next `get_status` responds in **519.18 ms** (no ~1.25 s stall). First-poll `$G`/`$#` resolution completes in **46.00 ms** with `wpos: [0.0, 0.0, 0.0]` and `wpos_source: "offsets"`. Probe captures `VER`/`PRODUCER`/`OPT`. Seed migration idempotent. Re-attach cycle cleanly restores streaming. Admin shutdown in 0.002 s, daemon exited in 0.778 s, COM9 released (`<Idle\|MPos:0,0,0\|FS:0,0>`), audit chain valid (337 records). See [delta-13 follow-up fixes](#live-t1-pro-re-verification--lbk-53-delta-13-follow-ups-fixfollowups-51-53--e612f19). |
| **5. Defects Identified** | **1 BUG FILED** | **LBK-12**: Unhandled `ConnectionResetError` in `DaemonServer` on Windows client disconnect. |

---

## 1. Test Gates & Linters

### Pytest Execution
- **Command:** `.venv/Scripts/python -m pytest -q`
- **Output:**
  ```text
  ........................................................................ [ 61%]
  ............................................s                            [100%]
  116 passed, 1 skipped in 6.96s
  ```
- **Skipped Test:**
  `SKIPPED [1] tests\test_transport.py:202: hardware test: set LASERBEAKD_PORT to a live device to run`
- **Verdict:** **PASSED**

### Ruff Linter Execution
- **Command:** `.venv/Scripts/ruff check .`
- **Output:**
  ```text
  All checks passed!
  ```
- **Verdict:** **PASSED**

---

## 2. Daemon End-to-End Verification (Fake Serial Harness)

An end-to-end integration scenario was executed over loopback TCP against a running `DaemonServer` connected to a `FakeGrblSerial` harness (`reply_delay=0.03`s) via `DaemonClient`.

### Step-by-Step Flow:
1. **Device Detection & Probe:**
   - `detect_device` returned candidate serial ports.
   - `probe(port="FAKE0", baud=115200)`: Banner `Grbl 1.1h`, `ok=True`.
2. **Status Query:**
   - `get_status`: Initial state `idle`, active machine `hanboost-t1-pro`, `attached=False`.
3. **Artwork Preparation (SVG & PNG):**
   - Elevated session level to `design` via `grant_access`.
   - `prepare_job` on SVG (vector): generated job folder `20261221-151017-test-logo`, 78 G-code lines.
   - `preview`: `0 issues found`, verdict `inside bed`.
   - `prepare_job` on PNG (dither): generated job folder `20261221-151017-test-icon`, 48 G-code lines.
   - `preview`: `1 issues found`, verdict `inside bed`.
4. **Machine Operations:**
   - Elevated session level to `machine` via `grant_access`.
   - `attach(port="FAKE0")`: `attached=True`.
   - `home`: `$H` executed, `homed=True`.
   - `arm_job` + `frame`: G0 bounding-box trace executed (9 moves, `laser_on=False`).
5. **Job Streaming & Mid-Job Abort:**
   - Minted single-use send token via `mint_grant(kind="send", scope={"job_id": ...})`.
   - `send`: stream initiated (`started=True`, `lines_total=78`).
   - `get_job` polled mid-job: verified active stream (`state='streaming'`, `lines_done=2/78`, `percent=2.6%`).
   - `abort` invoked mid-job: returned `{"aborted": True, "was_streaming": True}`.
   - Post-abort status settled cleanly back to `state='idle'`.
6. **Artifacts & Audit Inspection:**
   - **Job Folder:** `input.svg`, `job.gcode` (1,607 bytes), `preview.png` (2,094 bytes), `result.json`, `evidence.log`.
   - **result.json:** `end_state='Aborted'`, `lines_ok=3`, `lines_total=78`.
   - **evidence.log:** Realtime lines logged up to abort event (`# abort requested; stream stopped`, `# done lines_ok=3 lines_total=78 errors=0 duration_s=0.12 end_state=Aborted`).
   - **audit.jsonl:** Append-only hash chain verified valid via `verify_audit_chain` (`ok=True`). Verified audit entries for: `grant_access`, `prepare_job`, `attach`, `home`, `arm_job`, `frame`, `mint_grant`, `send`, `abort`.

- **Verdict:** **PASSED**

---

## 3. Facade Verification (MCP & HTTP)

### HTTP Facade Loopback Isolation:
- Binding to `0.0.0.0:0` rejected with `ValueError: HTTP facade binds loopback only (127.0.0.1 / ::1)`.
- Binding to `192.168.1.1:0` rejected with `ValueError: HTTP facade binds loopback only (127.0.0.1 / ::1)`.
- Bound `127.0.0.1`:
  - `GET /health` returned `200` with `{"ok": True, "service": "laserbeakd-http"}`.
  - `POST /rpc` with `ping` returned `{"pong": True, "version": "0.1.0"}`.
  - Server stopped cleanly.

### MCP Facade Tool Surface:
- **In-memory MCPServer (`build_mcp_server`):** Listed exactly 18 tools matching `TOOL_DESCRIPTIONS`:
  `abort`, `attach`, `detect_device`, `frame`, `get_job`, `get_profile`, `get_status`, `grant_access`, `home`, `list_jobs`, `list_machines`, `mint_grant`, `prepare_job`, `preview`, `probe`, `send`, `set_profile`, `use_machine`.
  Verified zero forbidden laser/fire/jog tools exist.
- **Subprocess Stdio Server (`python -m laserbeakd.mcp`):**
  - Spawned stdio subprocess, completed JSON-RPC `initialize` handshake (`protocolVersion=2024-11-05`, `serverInfo={'name': 'laserbeak', 'version': '0.1.0'}`).
  - `tools/list` over stdio returned all 18 tools with complete schemas.
  - `tools/call` for `get_status` returned valid JSON status with `session_level="read"`.

- **Verdict:** **PASSED**

---

## 4. Live Hardware Smoke Test (Hanboost T1 Pro)

- **Target Specifications:**
  - Board: Hanboost T1 Pro (ESP32 GRBL 1.1h)
  - Bridge: WCH CH340 (`USB\VID_1A86&PID_7523`)
  - Baud: 115200, LF line endings
- **Probes Attempted:**
  - Windows PnP Device Query:
    ```powershell
    Get-PnpDevice -PresentOnly | Where-Object { $_.Class -eq 'Ports' -or $_.FriendlyName -match 'CH34|CP210|USB Serial|ESP32' }
    ```
    Output: Only Bluetooth serial links (COM3, COM4, COM5, COM6).
  - Exhaustive PnP check:
    ```powershell
    Get-PnpDevice | Where-Object { $_.FriendlyName -match 'CH34|Hanboost|Laser|USB-SERIAL' }
    ```
    Output: `USB-SERIAL CH340 (COM7)` Status `Unknown` (device currently disconnected/powered off).
  - Python Serial Census (`laserbeakd devices` / `serial.tools.list_ports.comports()`):
    No USB-serial COM port detected; all enumerated ports lack VID/PID.
- **Outcome:** **BLOCKED (Not Verified)**
  Per QA directive, no hardware test was fabricated. Burn on scrap wood, framing, and live hardware abort remain unverified until physical USB data and power cables are connected to the T1 Pro.

---

## 5. Defects Filed

### **LBK-12**: DaemonServer RPC handler raises unhandled ConnectionResetError on Windows client disconnect
- **Jira Issue:** [LBK-12](https://martronics.atlassian.net/browse/LBK-12) (Under Epic LBK-1)
- **Component:** `src/laserbeakd/rpc.py` (`_Handler.handle()`)
- **Severity:** Low / Papercut
- **Reproduction Steps:**
  1. Start `DaemonServer` on Windows (`laserbeakd serve`).
  2. Connect a client via TCP socket (`DaemonClient`), execute any RPC method.
  3. Terminate or close client connection abruptly.
- **Observed Behavior:**
  Iteration over `self.rfile` raises `ConnectionResetError: [WinError 10054] An existing connection was forcibly closed by the remote host`. `socketserver.process_request_thread` dumps an unhandled exception traceback to stderr.
- **Expected Behavior:**
  Client disconnections should be handled cleanly without traceback noise.
- **Root Cause Hypothesis:**
  In `_Handler.handle()`, `for raw in self.rfile:` raises `ConnectionResetError` on Windows instead of yielding EOF. Wrapping the read loop with `except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError): pass` will cleanly transition to the `finally:` block and notify `client_disconnected(session)`.

---

## Live T1 Pro Smoke (LBK-9, live hardware)

**Date:** 2026-12-23  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `feat/mvp` (base commit `bff33ef`; evidence commit `838cd76`)  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM8)`, `USB\VID_1A86&PID_7523`, GRBL 1.1h vendor fork (`PRODUCER:THMG LS WIFI V1.1`, `VER:1.1h.20261006`), 115200 baud, LF  
**Evidence (committed):** [`docs/qa-live/`](qa-live/) — `20261223-162843-lbk9-square-10mm/`, `20261223-162843-lbk9-abort-240seg/`, `diagnostics/`

This section supersedes the BLOCKED outcome recorded in §4. Preconditions checked live: `Get-PnpDevice` listed `USB-SERIAL CH340 (COM8)` `OK` (only Bluetooth link ports COM3–COM6 besides), no LaserGRBL / LightBurn / `laserbeakd` process was running, and `%LOCALAPPDATA%\laserbeakd` did not exist. A fresh `laserbeakd seed` wrote `hanboost-t1-pro` (55×55 mm, bottom-left origin, `$30=1000`, `$32=1`, `$22=1`, settle 1.5 s, VID/PID 1A86:7523) and `wood`; all nine seeded `grbl_settings` keys matched the machine's `$$` (see step 3).

**Test job:** 10 × 10 mm square **outline** (SVG vector), S150 (15 % of `$30=1000`), F300, **1 pass**, centred → `bbox x 22.5–32.5, y 22.5–32.5`. `prepare_job` exposes no power/feed override, so the cap was applied with a QA-only material preset in the **data root** (`config/materials/qa-lowpower.json`: `power_s 150`, `feed_mm_per_min 300`, `passes 1`) referenced by `material_id`; no repo production code, machine profile or `$$` value was modified. A second job on the same 10 × 10 box (same S/F/pass, 240-segment polygon) existed only so the aborter had a stream long enough to interrupt.

### Step-by-step results

| # | Step | Result | Captured evidence |
|---|---|---|---|
| 1 | `devices` — enumeration + profile match | **PASS** | COM8 → `vid 1A86`, `pid 7523`, `description USB-SERIAL CH340 (COM8)`, `hwid USB VID:PID=1A86:7523 SER= LOCATION=1-7.2`, `machine_ids ["hanboost-t1-pro"]`, `ambiguous false`; COM3–COM6 (Bluetooth) `machine_ids []`. |
| 2 | Daemon up; initial `get_status` | **PASS** | `daemon.json` → `{"host":"127.0.0.1","port":55414,"pid":18012,"admin_port":55413}`; `state idle`, `machine_id hanboost-t1-pro`, `attached false`, `homed false`, `session_level read`. Daemon stderr empty. |
| 3 | `probe` on COM8 (banner, `$I`, `$$` diff vs profile) | **FAIL** (LIVE-1) | `probe(port="COM8", baud=115200)` → `ok=false`, `healthy=false`, `error="no GRBL banner within timeout"`, `boot_noise=["ok"]`, `settings={}`; retry `settle=0.2, timeout=5.0` identical. Banner/`$I`/`$$` captured out-of-band over raw serial (Ctrl-X reset): banner `Grbl 1.1h ['$' for help]`; `[PRODUCER:THMG LS WIFI V1.1]`, `[VER:1.1h.20261006:]`, `[OPT:VPH,63,512]`; `$$` = 53 numeric settings, **diff vs profile `grbl_settings` = `{}`** (30=1000, 32=1, 110=111=1000, 130=131=55, 21=1, 22=1, 23=3; $20=0 → `soft_limits_enforced=false`). `?` → `Idle, MPos 0.000,0.000,0.000, FS 0,0, WCO 0.000,0.000,0.000`. |
| 4 | `attach` + `home` (`$H`) | **PASS** | `attach(port="COM8")` → `{port COM8, baud 115200, attached true}` in 1.61 s; `home` → `{homed true}` in 1.78 s (3.36–3.73 s on later calls); `get_status` → `Idle`, `MPos 0,0,0`, `FS 0,0`, `homed true`; no alarm. |
| 5 | `prepare_job` + `preview` (10 × 10 mm square) | **PASS** | job `20261223-162843-lbk9-square-10mm`: `mode vector`, `power_s 150`, `feed_mm_per_min 300`, `passes 1`, `size_mm [10,10]`, `bbox {22.5, 22.5, 32.5, 32.5}`, `line_count 13`, `est_time_s 15.91`, preflight `0 issues`, `inside_bed true`, verdict `inside bed`; `preview.png` 472×472. Second job `20261223-162843-lbk9-abort-240seg`: same bbox/S/F/pass, `line_count 249`, `0 issues`, `inside bed`. |
| 6a | `frame` (beam-off `G0` trace) | **PASS** | 9 lines returned, 6 of them `G0`: `X22.5 Y22.5 → X32.5 Y22.5 → X32.5 Y32.5 → X22.5 Y32.5 → X22.5 Y22.5 → X0 Y0`; `laser_on false`; machine observed `Run` (`mpos 0.056 → 0.638`, `FS 1414,0`), then back to `Idle` at `(0,0)` with `FS 0,0`. Traced bounds = **x 22.5–32.5, y 22.5–32.5** = inside the 0.5–54.5 usable bed. Frame repeated for the abort job (9 lines, `laser_on false`). |
| 6b | mint send grant + `send` (burn) | **FAIL** (LIVE-2) | `send` → `{started true, lines_total 13}`. 11 of 13 lines `ok` (3 at 23 ms, 6 at 43 ms, a ≈2.2 s hold on `G1 F300`, then 7–11); trailing `M5` got **no `ok` for 5.0 s** → `timeout: no ok for 'M5' within 5.0s` (first seen t=7.506 s) → `# watchdog: ok_timeout offending_line=M5`, `# watchdog: feed hold -> M5 -> soft reset`. `result.json`: `lines_ok 11`, `lines_total 13`, `errors ["timeout: no ok for 'M5' within 5.0s"]`, `duration_s 7.629`, `end_state Watchdog`, `state error`. Daemon `state error`, `homed false`; machine `Idle`, `FS 0,0`. Burn stopped ≈5.1 s into the 8 s perimeter (top + right edges complete, ≈55 % of the bottom edge, ≈64 % of the 40 mm outline — estimated from the timings). |
| 7 | mid-job `get_job` + live `abort` (second job) | **PASS** | Burn job `get_job` mid-stream: `state streaming`, `lines_done 6/13` (46.2 %) at t=0.064 s … `11/13` (84.6 %) at 7.49 s. Abort job (249 lines): `abort` at t=2.334 s with `lines_done 26/249` → `{aborted true, was_streaming true}`; job settled immediately: `state aborted`, `lines_ok 27`, `errors []`, `duration_s 2.284`, `end_state Aborted`. Machine right after: `Alarm`, `MPos 22.83, 32.496`, `FS 0,150`; 0.5 s later `Idle`, `FS 0,0`; `homed false` (soft reset); re-home 3.73 s → `Idle` at `(0,0)`, `homed true`. |
| 8 | artifacts + hash-chained audit | **PASS** | `evidence.log`, `result.json`, `preview.png`, `job.gcode` (+ `input.svg`) committed for both jobs; committed `job.gcode` sha256 = `0426ac39…f2298` (burn) and `d563ba5e…ed8ac` (abort) = `result.json gcode_sha256`. `verify_audit_chain(logs/audit.jsonl)` → `(True, "ok")`, 28 records, seq 1→28 (genesis → `f4af2340db0239db…`): `grant_access` 8, `attach` 2, `home` 3, `prepare_job` 2, `frame` 2, `arm_job` 3, `mint_grant` 2, `send` 2, `intervene` 1 (watchdog, line `M5`, reason `ok_timeout`), `use_machine` 1, `abort` 1, `shutdown` 1. No denied/expired entries. Daemon stderr empty — no traceback, no LBK-12 reproduction. |
| 9 | end state Idle / beam off | **PASS** | `get_status` → `state idle`, `attached true`, `homed true`, `Idle`, `MPos 0.000,0.000,0.000`, `FS 0,0` (spindle 0). `shutdown` RPC → `{"ok": true, "was_streaming": false}` (see LIVE-4); process stopped; port free. |

**Overall: FAILED — safety gate is sound, clean burn is not.** The safety gate did exactly what it promises on real hardware: the envelope clamp/preview were green, the frame was beam-off only, the watchdog stopped the beam the moment the `M5` ack was late (`feed hold → M5 → soft reset`), and a live mid-stream `abort` stopped a 249-line job within one round-trip with the beam off and position reference cleared. But two defects block a clean live burn: `probe` cannot see a running board (LIVE-1), and a normal 4-sided outline trips the 5 s per-line timeout at the trailing `M5` (LIVE-2, High), so the job ends `Watchdog`/`error` with an incomplete outline.

### Findings (live run, report-only — not ticketed in Jira)

#### **LBK-9-F1**: `probe` cannot acquire a banner on a running T1 Pro (`ok=false`, `healthy=false`)
- **Severity:** Medium — breaks the documented detect → probe → attach pre-flight. `attach`/`home` do not depend on the probe, so the run continued.
- **Component:** `src/laserbeakd/transport.py` `probe()` (banner acquisition); profile `transport.reset_on_open` / `settle_s`.
- **Reproduction:**
  1. T1 Pro powered and idle on COM8; no process holds the port.
  2. `probe` RPC with `{"port": "COM8", "baud": 115200}` (defaults settle 1.5 s, timeout 2.0 s).
  3. Repeat with `{"port": "COM8", "baud": 115200, "settle": 0.2, "timeout": 5.0}`.
- **Observed:** both return `{"ok": false, "healthy": false, "banner": "", "producer": "", "settings": {}, "error": "no GRBL banner within timeout", "boot_noise": ["ok"]}` (`diagnostics/probe_default.json`, `probe_settle02.json`); `$I`/`$$`/`?` are never attempted. The controller is alive and answers a bare LF with `ok`, `$I` with the producer/version strings, `$$` with 53 settings and `?` with `Idle` (`diagnostics/raw_serial_probe.out`).
- **Expected:** `probe` reports the live controller healthy (banner/version/producer + settings), or triggers a reset itself.
- **Root-cause hypothesis:** `probe()` drains `settle` seconds and then waits for a banner on the assumption that "opening the port toggles DTR/RTS and resets an ESP32". With pyserial's default line state (DTR=True, RTS=True) this board does **not** reset on open — a raw 3 s read after open returned nothing; the banner only appears after a reset (Ctrl-X → `Grbl 1.1h ['$' for help]`, or a DTR toggle, ≈1 s later followed by boot `[MSG:…]` lines). So the banner is never seen: (a) no reset happens on open, and (b) if one did, the banner would arrive inside the `settle` drain window (1.5 s) and be appended to `boot_noise` instead of matching, and the blank-line nudge afterwards cannot re-trigger a banner. Both directions fail on this hardware. Fix direction: elicit the banner deterministically (Ctrl-X 0x18 or a DTR toggle, after draining), or accept a live controller that answers `$I`/`?` without a banner.

#### **LBK-9-F2**: trailing `M5` ok-timeout aborts healthy jobs — GRBL laser-mode planner sync vs fixed 5 s `stream_timeout`
- **Severity:** High — any job whose still-buffered motion when the final `M5` is written lasts > 5 s is aborted near its end: beam stopped by the watchdog mid-outline, job recorded `error`/`Watchdog`.
- **Component:** `src/laserbeakd/daemon.py` `_stream_worker` + `stream_timeout` (5.0 s), `transport.GrblStreamer.send_line`.
- **Reproduction:** run the job of this report (`20261223-162843-lbk9-square-10mm`: 13 executable lines, S150, F300, 1 pass, bbox 22.5–32.5) → `arm_job` → `frame` → `mint-grant send` → `send` → poll `get_job`.
- **Observed:** lines 1–11 `ok`; line 12 `M5` → `timeout: no ok for 'M5' within 5.0s`; `# watchdog: ok_timeout offending_line=M5`; `# watchdog: feed hold -> M5 -> soft reset`; `result.json` `lines_ok 11/13`, `duration_s 7.629`, `end_state Watchdog`, `state error`; `homed false` afterwards (soft reset). Same failing shape in the abort job's prefix: 6 lines acked at 43 ms, then a ≈2.2 s hold on `G1 F300` before lines 7+ flowed.
- **Expected:** `M5` acknowledged, `lines_ok 13/13`, `end_state Idle`.
- **Root cause (confirmed in GRBL 1.1h source):** in laser mode (`$32=1`) GRBL syncs spindle commands with the planner, so the `ok` for those lines is withheld until the planner is empty:
  - `gcode.c` `[7. Spindle control]`: `if (gc_state.modal.spindle != gc_block.modal.spindle) { … // NOTE: All spindle state changes are synced, even in laser mode. … spindle_sync(…); }` → the `M5`.
  - `gcode.c` `[4. Set spindle speed]`: `(gc_state.spindle_speed != s) || GC_PARSER_LASER_FORCE_SYNC` → `spindle_sync()` — "M3 constant power laser requires planner syncs to update the laser when changing between a G1/2/3 motion mode state and vice versa when there is no motion in the line": that is line 7 `G1 F300` (no axis words, G1 mode, M3 active) right after the `G0` rapid → the ≈2.2 s hold at `lines_done 6`.
  - `spindle_control.c`: `void spindle_sync(…) { … protocol_buffer_synchronize(); // Empty planner buffer to ensure spindle is set when programmed. … }`.
  
  When the `M5` is written, the four 10 mm sides (4 × 2 s at F300) are still queued, so the `ok` cannot arrive before ≈10.5 s — ≈8 s after the `M5`, past the daemon's flat 5.0 s per-line timeout. The daemon's single-outstanding-`ok` streamer runs ahead of the machine and treats GRBL's legitimate ack latency as a stall. Control experiment (`diagnostics/m5_sync_beam_off_test.out`): the same geometry with the beam off (no `M3`, S stays 0) → every line **including `M5`** acks in 0.004–0.006 s while the machine is still `Run`; the hold is the laser-mode sync, not serial latency. The 240-segment abort job (0.167 mm blocks, ~0.5 s buffered) never approaches 5 s, which is why it streamed cleanly.
- **Fix direction:** derive the ack timeout for laser-mode sync lines (`M3`/`M4`/`M5` and the force-sync case) from the remaining buffered motion (track queued motion time, or poll `?` until `FS` shows the planner drained before expiring the timeout) instead of a flat 5 s.

#### **LBK-9-F3**: aborted-job evidence — duplicate marker, no feed-hold/M5/reset trail, `lines_ok` +1
- **Severity:** Low (traceability only; the abort itself behaved correctly).
- **Component:** `daemon._stream_worker` abort handling → `evidence.log`.
- **Observed** (`20261223-162843-lbk9-abort-240seg`): tail is `… > G1 X25.833 Y32.500 / ok / # abort requested; stream stopped / # abort requested; stream stopped / # done lines_ok=27 lines_total=249 errors=0 duration_s=2.28 end_state=Aborted`. The marker is written twice (loop break and post-loop check). Unlike the watchdog path there is no `feed hold -> M5 -> soft reset` record, although `rpc_abort` → `GrblStreamer.abort()` did issue `!` then `0x18`; machine-side proof is indirect (`homed false`, `Alarm`→`Idle`, spindle 150→0, stopped at `mpos 22.83, 32.496` = 0.33 mm into the top edge). `lines_ok 27` vs `lines_done 26` at the moment `abort` returned: the in-flight line's `ok` was satisfied by the post-soft-reset `ok`, so one line that never executed is counted ok.
- **Expected:** one marker, the realtime abort sequence recorded (matching the watchdog path), and the post-reset `ok` not attributed to the aborted line.

#### **LBK-9-F4**: `shutdown` does not stop the daemon; a terminated daemon leaves a stale `daemon.json`
- **Severity:** Low.
- **Observed:** `shutdown` RPC → `{"ok": true, "was_streaming": false}`: the port is released and a `shutdown` audit record is written, but the `serve` process keeps answering — `get_status` afterwards still returns `state idle`, `attached false`, `port null` (`_closed` is set in `Daemon.shutdown()` and never read anywhere), and the daemon would accept `attach`/`send` again. When the process is then terminated, `daemon.json` is left behind (unlinked only in `DaemonServer.stop()`, which runs from the `serve` signal handler), so `laserbeakd status` points at a dead port until the next `serve` overwrites it. Removed manually after the run.

#### Observations (not defects)
- `get_status` returns `wpos: null` on the T1 Pro: the controller reports `MPos` + `WCO` (`$10=1`); consumers must read `mpos` (WCO is `0.000,0.000,0.000`).
- `frame` acks its 9 lines in 0.05 s and the machine keeps tracing for ~4–5 s (`get_status` right after showed `Run`, `mpos 0.056 → 0.638`). `send` is not gated on the machine being `Idle`, so a job sent immediately after `frame` is buffered behind the trace; harmless (all beam-off) but worth documenting for callers.
- `probe` opens the port directly; the daemon holds it exclusively once attached, so the probe must run before `attach`.

### Not verified in this run (deliberate)
- `set_profile` live write — skipped by design so `$$` was never changed by the daemon; `$$` was read-only inspected and matched the profile on all 9 keys.
- Raster (dither / threshold / vectorize) preparation, multi-pass jobs and `$X` alarm-unlock on live hardware.

### Evidence committed under `docs/qa-live/`

| Path | Contents |
|---|---|
| `20261223-162843-lbk9-square-10mm/` | `evidence.log` (13 lines, 11 `ok`, M5 timeout, watchdog lines), `result.json` (`end_state Watchdog`, `lines_ok 11`), `preview.png`, `job.gcode`, `input.svg` |
| `20261223-162843-lbk9-abort-240seg/` | `evidence.log` (249 lines, 27 `ok`, abort markers, `end_state Aborted`), `result.json` (`end_state Aborted`, `errors []`), `preview.png`, `job.gcode`, `input.svg` |
| `diagnostics/probe_default.json`, `probe_settle02.json` | failing `probe` results (LIVE-1) |
| `diagnostics/raw_serial_probe.out` | raw serial: open behaviour, blank-line `ok`, `$I`, `$$`, `?`, Ctrl-X banner, DTR toggle |
| `diagnostics/settings_diff.json` | live `$$` (53 numeric settings) vs profile `grbl_settings` → `diff {}` |
| `diagnostics/m5_sync_beam_off_test.out` | beam-off control experiment: per-line `ok` latency incl. `M5` (0.004–0.006 s) |
| `diagnostics/live_run_log.json` | every RPC response, job snapshot, status poll and audit summary from this run |
| `diagnostics/audit-verify.json` | `verify_audit_chain` result, 28 audit records, last hash, `audit.jsonl` sha256 |

---

## Live T1 Pro Smoke re-verification (LBK-9, LBK-18..21)

**Date:** 2026-12-23 (17:00–17:02 local)  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `feat/mvp` — fixes `e257d72..2d5ed8f` (LBK-18 `f5b20e6`, LBK-19 `17c0c48`, LBK-20 `ee756ab`, LBK-21 `2d5ed8f`), **HEAD `2d5ed8f`**, clean tree  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM8)`, `USB\VID_1A86&PID_7523` (Status `OK`, re-checked before and after), GRBL 1.1h vendor fork, 115200 baud, LF  
**Evidence (committed):** [`docs/qa-live/20261223-170000-lbk9-square-10mm/`](qa-live/20261223-170000-lbk9-square-10mm/), [`docs/qa-live/20261223-170006-lbk9-abort-240seg/`](qa-live/20261223-170006-lbk9-abort-240seg/), [`docs/qa-live/diagnostics/reverify-2d5ed8f/`](qa-live/diagnostics/reverify-2d5ed8f/)

Re-verification of the two live defects from the first pass (LBK-9-F1/F2) plus the abort-evidence and shutdown findings (LBK-9-F3/F4), which were ticketed as LBK-19, LBK-18, LBK-21 and LBK-20. Same hard safety envelope as the first pass: 10 × 10 mm **outline**, S150, F300, **1 pass**, centred (`bbox 22.5–32.5`), beam-off frame first, `set_profile` skipped, `$$` never written.

Preconditions: `Get-PnpDevice` listed `USB-SERIAL CH340 (COM8)` `OK`; no LaserGRBL / LightBurn / `laserbeakd` process running; `%LOCALAPPDATA%\laserbeakd` kept from the first pass (both job folders and `audit.jsonl` preserved), `daemon.json` absent. Fresh `laserbeakd serve` → pid `24256`, RPC port `61978`, admin port `61977`, stderr empty. `qa-lowpower` (`power_s 150`, `feed_mm_per_min 300`, `passes 1`) used as the QA-only material preset in the data root, as before; no production code or machine profile was modified.

**Test jobs:** `20261223-170000-lbk9-square-10mm` (13 lines, same SVG as the first pass, `gcode_sha256 0426ac39…f2298`) and `20261223-170006-lbk9-abort-240seg` (249 lines, same 10 × 10 box as a 240-segment polygon, `d563ba5e…ed8ac`).

### Step-by-step results

| # | Step | Result | Captured evidence |
|---|---|---|---|
| 1 | `probe` on COM8 via RPC (LBK-19) | **PASS** (1 new defect, LBK-9-F5) | `probe(port=COM8, baud=115200)` (defaults settle 1.5, timeout 2.0) → `ok true`, `healthy true`, `error ""`, `banner "Grbl 1.1h"`, **`banner_source "soft_reset"`**, `reset_used true`, `boot_noise ["ok", "Grbl 1.1h ['$' for help]"]`, `timings {settle_s 1.5, drain_s 1.611, banner_s 2.246, first_response_s 2.23, total_s 2.339}`; `status_raw <Idle\|MPos:0.000,0.000,0.000\|FS:0,0\|WCO:0.000,0.000,0.000>`; **53 settings**, `diff` vs profile `grbl_settings` = **`{}`** (9 keys: 30=1000, 32=1, 110=111=1000, 130=131=55, 21=1, 22=1, 23=3; `$20=0`). Replicate probe: identical (`drain_s 1.601`, `banner_s 2.237`, `total_s 2.329`, 53 settings). **But** `info = {"MSG": "TELNET Started 8080"}` and `version`, `producer`, `options` are all `""` — the `$I` `VER`/`PRODUCER`/`OPT` lines are lost (LBK-9-F1 is gone, LBK-9-F5 is new). Ctrl-X side effect: `homed` false after the reset (re-homed in step 2). |
| 2 | `attach` + `home` (`$H`) | **PASS** | `attach(COM8)` → `{port COM8, baud 115200, attached true}` in 1.61 s; status `homed false`, machine `Idle MPos 0,0,0 FS 0,0` (expected: the probe's Ctrl-X reset cleared the position reference). `home` → `{homed true}` in 1.78 s; status `homed true`, `Idle`, `MPos 0.000,0.000,0.000`, `FS 0,0`. |
| 3 | `prepare_job` + `preview` | **PASS** | Burn: `20261223-170000-lbk9-square-10mm`, `mode vector`, `power_s 150`, `feed_mm_per_min 300`, `passes 1`, `size_mm [10,10]`, `bbox {22.5, 22.5, 32.5, 32.5}`, `line_count 13`, `est_time_s 15.91`, preflight `0 issues`, `inside_bed true`; preview `0 issues`, verdict `inside bed`. Abort job `20261223-170006-lbk9-abort-240seg`: same bbox/S/F/pass, `line_count 249`, `0 issues`, `inside bed`. |
| 4 | `frame` (beam-off `G0` trace) + LBK-22 workaround | **PASS** | 9 lines, 6 `G0`: `X22.5 Y22.5 → X32.5 Y22.5 → X32.5 Y32.5 → X22.5 Y32.5 → X22.5 Y22.5 → X0 Y0`; `laser_on false`; traced bounds **x 22.5–32.5, y 22.5–32.5** (inside the 0.5–54.5 usable bed). Frame acked in **0.05 s** while the head kept tracing; machine reached `Idle (0,0) FS 0,0` only **5.95 s** after the call (Run, mpos 18.65 → 1.41). LBK-22 unchanged: caller must poll for Idle before `send` — done here for both jobs (5.95 s each), and re-checked (`Idle`, `mpos 0,0`, `fs [0,0]`) immediately before each `send`. |
| 5 | mint grant + `send` (burn, LBK-18) | **PASS** | `send` → `{started true, lines_total 13}` in 0.002 s. Ack timeline (get_job polled every ~8 ms): lines 1–6 `ok` by t=0.045 s; **2.115 s hold** on `G1 F300` (line 7 `ok` at 2.16 s — the force-sync, now within budget); lines 8–11 `ok` by 2.194 s; trailing **`M5` ok at 10.284 s → motion-aware wait 8.099 s** after line 11 (GRBL synced the `M5` to the planner drain of the four 2 s sides); `done` at 10.293 s. `result.json`: `lines_ok 13`, `lines_total 13`, `errors []`, `duration_s 10.291`, `end_state Idle`, `state done`. `evidence.log`: exactly 13 `> line` / `ok` pairs (incl. `> M5` / `ok`), `# done lines_ok=13 lines_total=13 errors=0 duration_s=10.29 end_state=Idle` — **no `# watchdog:` lines, no timeout, no `intervene` audit record**. Machine `Idle` at `(0,0)`, `FS 0,0`, `homed true` 1.82 s after the last ok (final `G0 X0 Y0` executing). **LBK-9-F2 fixed.** |
| 6a | mid-stream `abort` on the 249-line job (LBK-21) | **PASS** | `abort` at t=2.276 s with `lines_done 25/249` (10.0 %) → `{aborted true, was_streaming true}` in **0.051 s**; job settled in the same call: `state aborted`, `lines_ok 25`, `lines_done 25`, `errors []`, `end_state Aborted`, `duration_s 2.278`. `evidence.log` tail: `> G1 X25.667 Y32.500` / `< abort/reset before ok; line not counted` / `# abort requested; stream stopped` (**once**) / `# abort: feed hold -> soft reset (0x18); beam off; homed cleared` (**once**) / `# done lines_ok=25 lines_total=249 errors=0 duration_s=2.28 end_state=Aborted`. `lines_ok == lines_done` (no post-reset `ok` counted). Replicate abort on the same job (2nd send/abort, abort at 2.280 s, rpc 0.052 s, 25/249): identical trail, marker count 1, trail count 1, `lines_ok 25 == lines_done 25`. **LBK-9-F3 fixed.** |
| 6b | beam-off latency, no `M5` on the abort path (LBK-21 deviation) | **PASS** (bounded observation) | After each `abort` call the board was polled through `get_status` every ~30 ms; every reply was a live `?` (RPC 7–13 ms, board answering). Run 1: t=0.00–0.506 s → `Alarm`, `FS [0,150]`, `mpos 22.83, 32.496`, `homed false`; t=**0.54 s** → `Idle`, `FS [0,0]`, same mpos. Replicate: `Alarm`, `FS [0,150]` for t=0.000–0.493 s; t=**0.522 s** → `Idle`, `FS [0,0]`. Motion halted 0.33 mm into the top edge (`22.83, 32.496` vs the 22.5 start); `homed` cleared; re-home 3.73 s → `Idle (0,0)`, `homed true`. Same ≈0.5 s spindle-150→0 profile as the first pass, with no `M5` sent on the abort path: the 0x18 soft reset inside the abort RPC (written 50 ms after `!`, RPC total 0.052 s) is what blanks the beam. Caveat: the daemon owns COM8 exclusively, so the electrical PWM-off instant cannot be read out-of-band; the board's status text still reports `FS 0,150` for ~0.5 s after the reset while it is in `Alarm`, then `Idle FS 0,0`. The observable bound is 0.52–0.54 s. |
| 7 | `shutdown` RPC, process exit, `daemon.json`, CLI `status` (LBK-20) | **PASS** | `shutdown` → `{ok true, was_streaming false}`. Serve process pid `24256`: alive before, **gone 0.72 s after** the call (`tasklist /FI "PID eq 24256"`); `daemon.json` **removed 0.54 s** after the call; a client reconnect fails with no `daemon.json`. `python -m laserbeakd status` with no daemon → rc 1, stderr `laserbeakd: daemon not running (daemon not reachable: no daemon.json at C:\Users\Marty\AppData\Local\laserbeakd\daemon.json); start it with 'laserbeakd serve'`, **no traceback**. Stale `daemon.json` written by hand (`port 1`, `pid 999999`) → rc 1, stderr `laserbeakd: daemon not running (stale daemon.json at …: daemon not reachable: [WinError 10061] No connection could be made because the target machine actively refused it); start it with 'laserbeakd serve'`, **no traceback**; the stale file was removed after the test. **LBK-9-F4 fixed.** |
| 8 | artifacts, hash-chained audit, daemon stderr | **PASS** | `evidence.log`, `result.json`, `preview.png`, `job.gcode`, `input.svg` committed for both jobs; committed `job.gcode` sha256 = `0426ac39…f2298` (burn) and `d563ba5e…ed8ac` (abort) = `result.json gcode_sha256`. `verify_audit_chain` → `(True, "ok")`; **56 records** total = 28 from the first pass + **28 new** (seq 29→56), last hash `f3d79fd3…d90e90`, `audit.jsonl` sha256 `a68b4170…1270`. New records: `grant_access` 8, `attach` 1, `home` 3, `prepare_job` 2, `frame` 2, `arm_job` 3, `mint_grant` 3, `send` 3, `abort` 2, `shutdown` 1 — results `ok`/`started` only, **0 denied**, **0 `intervene`** (no watchdog this run). Daemon stderr **0 bytes** (no traceback, no LBK-12). |
| 9 | end state Idle / beam off / port released | **PASS** | Before shutdown: `get_status` → `state idle`, `attached true`, `homed true`, `Idle`, `MPos 0,0,0`, `FS [0,0]`. After the daemon exited, direct pyserial open of COM8 + `?` → `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` (port released, beam off, Idle). `USB-SERIAL CH340 (COM8)` still Status `OK`; no `laserbeakd serve` process left. |

**Overall: PASSED — all four fixes verified live; one new low defect.** Probe now reports the board healthy on this hardware with a bounded, deterministic banner acquisition (`soft_reset`, ~2.3 s) and a `$$` diff of `{}`; the 10 × 10 mm S150/F300 square completes **13/13** in 10.291 s with the trailing `M5` acked after an 8.099 s motion-aware wait and **no watchdog**; the mid-stream abort produces the corrected single-marker trail, `lines_ok == lines_done`, and the beam is reported off within 0.54 s of the abort RPC with no `M5` sent; `shutdown` exits the serve process in 0.72 s, removes `daemon.json`, and `status` is clean for both missing and stale `daemon.json`. The only new issue is cosmetic-to-low: `probe`'s `info`/`version`/`producer`/`options` are empty on the T1 Pro (LBK-9-F5).

### New finding (live run, report-only — not ticketed in Jira)

#### **LBK-9-F5**: `probe` loses the `$I` `VER`/`PRODUCER`/`OPT` lines on the T1 Pro (`info` only holds a boot `[MSG:…]`)
- **Severity:** Low (the probe is still `ok`/`healthy` with banner + 53 settings; the producer/version strings are what is lost — the report header/README/support flow relies on them).
- **Component:** `src/laserbeakd/transport.py` `probe()` — the `$I` reply loop (`_read_until(conn, lambda ln: ln.strip()=="ok" and any(_INFO_RE.match(x) for x in info_lines), …)`), vs the board's post-reset boot output.
- **Reproduction:**
  1. T1 Pro powered and idle on COM8, nothing holding the port.
  2. `probe` RPC `{"port": "COM8", "baud": 115200}` (defaults) — twice, to check determinism.
- **Observed:** both calls return `ok true`, `healthy true`, `banner "Grbl 1.1h"`, `banner_source "soft_reset"`, `reset_used true`, 53 settings, `diff {}`, **but** `info = {"MSG": "TELNET Started 8080"}` and `version ""`, `producer ""`, `options ""` (`diagnostics/reverify-2d5ed8f/probe_default.json`, `probe_summary.json`). The first pass's raw capture (`diagnostics/raw_serial_probe.out`) shows what the board actually answers to `$I`: `[PRODUCER:THMG LS WIFI V1.1]`, `[V1.0.6(8M.H35.20261006)]`, `[VER:1.1h.20261006:]`, `[OPT:VPH,63,512]`, three `[MSG:…]` lines, `ok`.
- **Expected:** `version "1.1h.20261006:"`, `producer "THMG LS WIFI V1.1"`, `options "VPH,63,512"`.
- **Root-cause hypothesis:** after the Ctrl-X the board emits `Grbl 1.1h ['$' for help]` **and an `ok`**, then (0.3–0.5 s later, while the WiFi/TELNET stack initialises) `[MSG:Local access point …]`, `[MSG:HTTP Started]`, `[MSG:TELNET Started 8080]` and a second `ok`. `probe()` drains only until a 0.1 s quiet gap after the banner, writes `$I`, and its `$I` collector stops at the **first** `ok` that follows any `[KEY:VALUE]` line — here the boot's `ok`, after the `[MSG:…]` lines that arrived ahead of the real `$I` reply. So the reply lines that follow (`PRODUCER`/`V1.0.6`/`VER`/`OPT` + the real `ok`) are never read (they are consumed as noise later). `$$` is unaffected because it discards lines until a `$n=` setting appears, and `healthy` stays true because the banner is non-empty.
- **Fix direction:** require the `$I` terminator to follow a `VER` (or `OPT`) line rather than any `[KEY:…]` line, and/or drain the reset's trailing boot burst (banner → `ok` → `[MSG:…]` → `ok`) before writing `$I` — e.g. after the Ctrl-X banner, read until an `ok` that comes after ≥2 `[MSG:`/`ok` lines or a 0.4 s quiet window, and ignore `[MSG:…]` when deciding whether `info` is satisfied.

#### Observations (not defects)
- **Stale seeded profile field (migration, no behaviour):** the existing data-root `config/machines/hanboost-t1-pro.json` (seeded by the first pass) still has `transport.reset_on_open: true`; `store.seed_defaults()` does not rewrite an existing profile, so the LBK-19 profile change only appears on a fresh data root (a unit test covers the default). `probe()` and `attach()` never read the field, and the probe behaved exactly as designed (`soft_reset`, ~2.3 s), so there is no live impact — but an existing install will report `reset_on_open true` in `get_profile`. 
- **LBK-22 still present (unchanged, out of scope):** `frame` acks in 0.05 s, the machine traces for 5.95 s; `send` is not gated on Idle, so the workaround (poll `get_status` to `Idle`, `fs[1]==0`, `mpos` at origin) was applied before both sends. Same `wpos: null` on MPos+WCO boards — `mpos` read everywhere.
- The abort path's `Alarm → Idle` transition: after the 0x18 reset the board answers `Alarm` (with `FS 0,150`) for ~0.5 s, then `Idle`, `FS 0,0`; `homed` is cleared and `$H` restores it in 3.73 s. Noted for the status semantics, not filed.
- `probe` opens COM8 exclusively and resets the board (Ctrl-X), so it must run before `attach`; the reset clears `homed` (observed in step 2).

### Not verified in this run (deliberate)
- `set_profile` live write — skipped by design so `$$` was never changed by the daemon; `$$` was read-only inspected and matched the profile on all 9 keys (`diff {}`).
- Raster (dither / threshold / vectorize) preparation, multi-pass jobs and `$X` alarm-unlock on live hardware.
- The electrical beam-off instant on the abort path (cannot be read out-of-band while the daemon owns COM8; the observable `FS` spindle-0 time is 0.52–0.54 s).

### Evidence committed under `docs/qa-live/` (re-verification run)

| Path | Contents |
|---|---|
| `20261223-170000-lbk9-square-10mm/` | `evidence.log` (13 `> line` / `ok` pairs, no watchdog), `result.json` (`end_state Idle`, `lines_ok 13`, `duration_s 10.291`), `preview.png`, `job.gcode`, `input.svg` |
| `20261223-170006-lbk9-abort-240seg/` | `evidence.log` (25 `ok`, one abort marker, one feed-hold/reset trail line, `lines_ok=25`), `result.json` (`end_state Aborted`, `errors []`), `preview.png`, `job.gcode`, `input.svg` (replicate abort, 2nd run on the same job) |
| `diagnostics/reverify-2d5ed8f/probe_default.json`, `probe_summary.json` | `probe` RPC result (ok/healthy, `banner_source soft_reset`, timings, 53 settings with `diff {}`, empty `version`/`producer`/`options`) — LBK-9-F5 |
| `diagnostics/reverify-2d5ed8f/abort-run1/` | `evidence.log`, `result.json` of the first abort run (same job folder before the replicate overwrote it) — identical trail |
| `diagnostics/reverify-2d5ed8f/run_log.json` | every RPC response, burn ack timeline, abort poll timeline (both runs), frame Idle-wait snapshots, shutdown/CLI-status results |
| `diagnostics/reverify-2d5ed8f/audit-verify.json` | `verify_audit_chain` result, 56 records (28 prior + 28 new seq 29→56), action counts, last hash, `audit.jsonl` sha256 |
| `diagnostics/reverify-2d5ed8f/direct_status.json` | raw pyserial `?` read on COM8 after daemon exit (`<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>`) |
| `diagnostics/reverify-2d5ed8f/daemon.stdout.log`, `daemon.stderr.log` | serve startup line (`pid 24256`, port `61978`); stderr empty |

---

## Live T1 Pro Smoke — delta-2 audit fixes (fix/delta2-audit @ 589a780)

**Date:** 2026-12-23 (17:54–18:04 local)  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/delta2-audit` — fixes `2690082..589a780` (LBK-26 `2347c7d`, LBK-27 `1e723fe`, LBK-28 `683144b`, LBK-29 `0823531`, LBK-30 `bbbdbca`, LBK-31 `589a780`), **HEAD `589a780`**, clean tree  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM8)`, `USB\VID_1A86&PID_7523`, GRBL 1.1h vendor fork, 115200 baud, LF — **the CH340 dropped off the USB bus at 17:57:26 during step 4 and did not come back**  
**Evidence (committed):** [`docs/qa-live/20261223-175602-lbk9-square-10mm/`](qa-live/20261223-175602-lbk9-square-10mm/), [`docs/qa-live/20261223-175718-lbk9-parked-head/`](qa-live/20261223-175718-lbk9-parked-head/), [`docs/qa-live/diagnostics/reverify-589a780/`](qa-live/diagnostics/reverify-589a780/)

Re-verification of the rev delta-2 audit findings LBK-26..LBK-31 (LBK-26 ceiling/min_feed validation, LBK-27 in-wait beam-on/no-motion watchdog, LBK-28 per-job ok-wait budget + preset feed clamp, LBK-29 gated/serialised/clamped/audited `probe`, LBK-30 admin-only `shutdown` + HTTP allowlist, LBK-31 watchdog reset grace / stuck-worker shutdown / ping gating / `F<=0`).

Preconditions: `laserbeakd devices` → `COM8` with `vid 1A86`, `pid 7523`, `hwid USB VID:PID=1A86:7523 SER= LOCATION=1-7.2`, `machine_ids ["hanboost-t1-pro"]`; no LaserGRBL / LightBurn / `laserbeakd` process running; the data root was kept (4 prior job folders + 56-record `audit.jsonl`), `daemon.json` absent. Branch gates: `pytest -q` → **200 passed, 1 skipped** (46.29 s; `tests/test_delta2_fixes.py` 33 passed); `ruff check .` → `All checks passed!`. Same hard safety envelope as before: 10 × 10 mm **outline**, S150, F300, **1 pass**, centred (`bbox 22.5–32.5`), beam-off frame first, `set_profile` skipped, `$$` never written; `qa-lowpower` (`power_s 150`, `feed_mm_per_min 300`, `passes 1`) used as before. Two extra QA-only presets (`qa-lowfeed` feed 1, `qa-highfeed` feed 5000) were added to the data root for the LBK-28 clamp check only.

**Test jobs:** `20261223-175602-lbk9-square-10mm` (same SVG as the previous two passes, 13 lines, `gcode_sha256 0426ac39…f2298`) and the QA fixture `20261223-175718-lbk9-parked-head` (8 hand-written lines: `G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G1 F0.001, G1 X23.5 Y22.5, M5`, bbox 22.5–23.5). `prepare_job` only accepts artwork, so the fixture was written into the data-root jobs dir (`job.gcode` + `result.json`), framed and armed via `arm_job`; no production code or profile was touched.

### Step-by-step results

| # | Step | Result | Captured evidence |
|---|---|---|---|
| 1 | `probe` on COM8 via RPC (fresh `serve`, not attached; LBK-29) | **PASS** | `probe(port=COM8, baud=115200)` (defaults settle 1.5, timeout 2.0) → `ok true`, `healthy true`, `error ""`, `banner "Grbl 1.1h"`, `banner_source "soft_reset"`, `reset_used true`, `boot_noise ["ok","Grbl 1.1h ['$' for help]"]`, `timings {settle_s 1.5, drain_s 1.601, banner_s 2.238, first_response_s 2.223, total_s 2.332}`, `status_raw <Idle\|MPos:0.000,0.000,0.000\|FS:0,0\|WCO:0.000,0.000,0.000>`, **53 settings**, diff vs profile `grbl_settings` = **`{}`** (30=1000, 32=1, 110=111=1000, 130=131=55, 21=1, 22=1, 23=3; `$20=0`), `timeout_s 2.0`, `settle_s 1.5`. Side effect as documented: Ctrl-X → `homed false` after the probe. Audit: `probe` → `soft_reset` (seq 57, `reset_used true`, `banner_source soft_reset`). `version`/`producer`/`options` still `""` (LBK-9-F5 unchanged). |
| 2 | `attach` + `home` (`$H`) | **PASS** | `attach(COM8)` → `{port COM8, baud 115200, attached true}` in **1.609 s**; status `homed false` (probe reset), machine `Idle MPos 0,0,0 FS 0,0`. `home` → `{homed true}` in **1.778 s**; status `homed true`, `Idle`, `MPos 0.000,0.000,0.000`, `FS [0,0]`. |
| 3 | `probe` refused once the port is attached (LBK-29) | **PASS** | `probe(COM8)` → error `code -32003` (`ERR_BUSY`), `"probe refused on 'COM8': the daemon owns that port; detach first"`, **0.001 s**; audit `probe` → `denied:attached` (seq 61); status unchanged (`attached true`, `homed true`, `Idle 0,0`). |
| 4 | `prepare_job` + `preview` + `frame` (beam-off) + LBK-22 workaround | **PASS** | `20261223-175602-lbk9-square-10mm`: `mode vector`, `power_s 150`, `feed_mm_per_min 300`, `passes 1`, `size_mm [10,10]`, `bbox {22.5, 22.5, 32.5, 32.5}`, `line_count 13`, `est_time_s 15.91`, preflight `0 issues`, `inside_bed true`; preview `0 issues`, `verdict inside bed`. `frame`: 9 lines, 6 `G0` (`22.5,22.5 → 32.5,22.5 → 32.5,32.5 → 22.5,32.5 → 22.5,22.5 → 0,0`), `laser_on false`, acked in **0.049 s**; traced bounds **x 22.5–32.5, y 22.5–32.5** (peak `mpos 32.496, 32.496`); machine back to `Idle (0,0) FS 0,0` **5.915 s** after the call — LBK-22 unchanged, Idle-poll workaround applied (re-checked `Idle`, `mpos 0,0`, `fs [0,0]` immediately before `send`). |
| 5 | `send` (burn; LBK-27 in-wait polling, LBK-28 budget) | **PASS** | `send` → `{started true, lines_total 13}` in 0.002 s. Ack timeline (`get_job` every 8 ms): lines 1–6 `ok` by 0.046 s; **2.115 s hold** on `G1 F300` (line 7 ok at 2.162 s); lines 8–11 by 2.196 s; trailing **`M5` ok at 10.285 s → 8.089 s motion-aware wait**; `done` at 10.302 s. `result.json`: `lines_ok 13`, `lines_total 13`, `errors []`, `duration_s 10.293`, `end_state Idle`, `state done`; `evidence.log` = 13 `> line` / `ok` pairs + `# done lines_ok=13 lines_total=13 errors=0 duration_s=10.29 end_state=Idle` — **no stray status lines, no watchdog, no ok_timeout, no `intervene` audit**. **In-wait `?` polling proven**: while `lines_done` stayed at 11 for 8.09 s, the daemon's cached `machine_status` was refreshed **35 times between 2.22 s and 10.09 s** (gaps 0.2 s ×24, 0.3 s ×10 — the `sync_poll_s` 0.2 s cadence) with `mpos` walking the outline `22.501,32.496 → 22.501,31.577` at `FS 300,150`, i.e. only the stream worker's in-wait poll can have produced those samples. |
| 6 | `probe` refused while a job is streaming (LBK-29) | **PASS** | Called at t=4.505 s into the burn (inside the `M5` wait): error `code -32003`, `"probe refused while a job is running: it can issue a Ctrl-X soft reset"`, 0.001 s; audit `probe` → `denied:busy` (seq 69); `homed true`, `attached true` unchanged, no reset sent, job continued to 13/13. |
| 7 | LBK-27 parked-head beam-on/no-motion job (safety check) | **FAILED — guard did not fire; hardware dropped at 3.9 s** | Fixture `20261223-175718-lbk9-parked-head` (8 lines; folder created 17:57:18), framed beam-off 22.5–23.5, armed, **sent at 17:57:22** (audit seq 74). Lines 1–7 `ok` by **1.573 s** (`G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G1 F0.001, G1 X23.5 Y22.5`), trailing `M5` in the extended ok-wait (`extra = 30 s` budget). The board **clamped `F0.001` → `FS:1.0,150`** and the head **crawled** instead of parking: `mpos` advanced `0.084–0.085 mm` every ~0.24 s (max gap between position changes **0.323 s**), `22.586 → 23.326` over 1.86–3.725 s, spindle 150. Every 0.2 s in-wait `?` sample therefore saw a position delta → `_note_watchdog_status` kept resetting `last_motion_at` → `laser_on_no_motion` never reached its 2.0 s → **no trip in 2.35 s of in-wait** (send→3.925 s). At **3.925 s** the worker hit `serial error: GetOverlappedResult failed (PermissionError(13, 'Access is denied.', None, 5))`: the **CH340 vanished from the USB bus at 17:57:26** (`DEVPKEY_Device_LastRemovalDate`, phantom since; mouse and hub on the same instance path stayed `OK`). Job ended `end_state Error`, `state error`, `lines_ok 7/8`, `errors [serial error: …]`, `duration_s 3.898`; `evidence.log` tail: `< serial error: …` / `# done lines_ok=7 lines_total=8 errors=1 duration_s=3.90 end_state=Error`; **no watchdog lines, no `intervene` record**. QA handling: `abort` → `{aborted true, was_streaming false}` (`rpc_abort` ran `streamer.abort()`, exception swallowed, `homed` set false; nothing could be delivered — the port was gone), **admin `shutdown`** → daemon exited cleanly (stderr 0 bytes), then a direct pyserial open of COM8 → `FileNotFoundError(2)`, so the ~6 s fallback abort could not be executed either. `parked_head.json`, `hardware_disconnect.json`. |
| 8 | LBK-27 normal slow-ish move not tripped | **PASS** | The F300 square (step 5): 8.089 s in-wait with beam on (spindle 150) and the head moving; 35 in-wait samples, **no `laser_on_no_motion`, no watchdog**, `lines_ok 13/13`. |
| 9 | Abort test (240-segment job, mid-stream) | **BLOCKED** | Not run: `COM8` absent from the machine for the rest of the session (polled every 8 s for 60 s, `pnputil /scan-devices` denied, re-checked at 18:04). The abort-trail code path was not exercised live in this pass. |
| 10 | `shutdown` refused to agent sessions (LBK-30) | **PASS** | Agent RPC at `read` level → error `code -32001` (`ERR_PERMISSION`), `"shutdown is admin-only: use the human CLI admin channel (the admin port: laserbeakd grant / mint-grant; no agent socket)"` (0.001 s); same refusal at `machine` level and from a fresh connection (audit `shutdown` → `denied:admin`, **6 records** incl. `grant_access` at read); daemon kept answering `ping`/`get_status`. `grant_access` at read → `-32001` admin-only; `mint_grant` at read → `-32001` level. |
| 11 | Admin `shutdown`, process exit, `daemon.json` (LBK-30) | **PASS** | No `shutdown` CLI subcommand exists, so the admin port was used directly (`DaemonClient.from_roots(roots, admin=True)`) → `{ok true, was_streaming false}` in 0.001 s; serve pid gone **0.146 s** after the call; `daemon.json` removed **1.021 s**; total **1.168 s**; stderr **0 bytes**. Audit record: actor `admin`, action `shutdown`, `args {was_streaming: false, session_id: "05dc29d128d3"}`, result `ok` (seq 94). The same admin shutdown on the daemon that had lost its port with the job in `error` (seq 76, 17:58:01; the `abort` before it was seq 75, 17:57:39) also exited cleanly with stderr 0 bytes — LBK-31(b) stuck/dead-port shutdown exercised. |
| 12 | HTTP facade allowlist + per-method levels (LBK-30) | **PASS** | `serve --http --http-port 0` (run3): `GET /health` → `200 {ok true, service laserbeakd-http}`; `POST /rpc` `ping` → `{pong true, version 0.1.0}`; `get_status` → allowed (read session, `state idle`); **`shutdown` → `-32001 "shutdown is not available over the HTTP facade"`** (single and inside a batch); `grant_access`, `mint_grant`, `arm_job` → `-32001 "… is not available over the HTTP facade"` (audit `denied:facade`, 5 records); `home` at read level → `-32001 "home requires access level 'machine', session has 'read'"` (`denied:level`); daemon still alive after all refusals (`get_status` ok); admin shutdown → pid gone **0.143 s**, `daemon.json` gone **1.005 s**, total 1.15 s, stderr 0 bytes. |
| 13 | Audit chain + new records + stderr | **PASS** | `verify_audit_chain` → **`(True, "ok")`**; **94 records** total = 56 prior + **38 new** (seq 57→94), last hash `733c1f64…1782`, `audit.jsonl` sha256 `3e2aa1ae…db2c3` (31,298 bytes). New by action: `probe` 3 (`soft_reset` 1, `denied:attached` 1, `denied:busy` 1), `grant_access` 9, `attach` 1, `home` 2, `prepare_job` 1, `frame` 2, `arm_job` 2, `mint_grant` 4, `send` 2 (`started`), `abort` 1 (QA emergency), `shutdown` 11 (4 `ok` actor `admin` with `session_id`; 5 `denied:admin`; 2 `denied:facade`). Refusals overall: `denied:admin` 6, `denied:facade` 5, `denied:level` 2, `denied:attached` 1, `denied:busy` 1. `intervene` 0 this run. All four `serve` processes (run1..run4) stderr **0 bytes** — no traceback from the in-wait polling, the OSError/dead-port path or shutdown. |
| 14 | Code-path checks (LBK-26/28/31d) | **PASS** (in-process, no hardware) | `min_feed_mm_per_min` validation: 0, 5, 9.99, -60 → `must be >= 10 mm/min`; `"fast"`, `True` → `must be a number`; 1001, 1e9 → `must be <= feed_max_mm_per_min=1000`; 10 accepted; absent → 60. `MAX_QUEUED_MOTION_S = 30.0`; `GrblStreamer(max_queued_motion_s=60|120|3600)` → `motion.max_queued_s 30.0` (5 → 5.0); `MotionModel(max_queued_s=120)` → 30.0, backlog clamped 30.0; `queued_motion_budget_s` square job `queued 12.743 s → 30.0`, parked job `30.0 → 30.0`, F20 slow job `30.0 → 30.0`. `prepare_job` with `qa-lowfeed` (feed 1) → `feed_mm_per_min 60.0`, `G1 F60`; with `qa-highfeed` (feed 5000) → `1000.0`, `G1 F1000`. Guard: `G1 F0`, `G1 F-5`, `G1 X23.5 Y22.5 F0`, `G0 X23 Y22 F0` → `rejected "F… must be > 0 on a motion line"`; `G1 F0.001` and all 8 parked-job lines accepted. `lbk26_28_checks.json`. |
| 15 | End state (Idle / beam off / port released) | **NOT CONFIRMED — hardware disconnected** | All four `serve` processes stopped cleanly, `daemon.json` absent, no `laserbeakd serve` process left. **COM8 is gone** (`USB-SERIAL CH340 (COM8)` phantom, `LastRemovalDate 17:57:26`; `laserbeakd devices` lists only COM3–COM6 Bluetooth), so the machine could not be polled: Idle/beam-off is unverified. Same-hub devices (`6&2E2C9D12`: G703 mouse, Generic USB Hub) stayed `OK`, so this was a single-device USB removal, not a host-controller reset. |

**Overall: PARTIAL — the software-side fixes pass; the LBK-27 live safety check failed and the run was cut short by a hardware USB disconnect.** Verified live: `probe` works and is refused `denied:attached` / `denied:busy` with no reset sent; attach/home; the 10 × 10 mm S150/F300 outline burns **13/13** in **10.293 s** with the trailing `M5` acked after an **8.089 s** motion-aware wait that contains **35 in-wait `?` status updates** (0.2 s cadence) and no watchdog; read-/machine-level `shutdown` is refused (`-32001`, `denied:admin`), the HTTP facade refuses `shutdown`/`grant_access`/`mint_grant`/`arm_job` and enforces the level map, admin `shutdown` exits the daemon in ~0.15 s and removes `daemon.json`; the audit chain is valid (94 records, 38 new). **Not verified:** the LBK-27 parked-head trip — the board clamped `F0.001` to `FS 1.0` and the head crawled at ~0.35 mm/s, so every 0.2 s `?` sample saw a position delta and `laser_on_no_motion` never armed its 2.0 s timer (it did not fire in 2.35 s of in-wait; the stationary branch is only covered by `tests/test_delta2_fixes.py`); 0.4 s later the CH340 dropped off the USB bus, the worker ended the job `Error` (meta gap below), and the abort test plus the final machine state could not be run. A live re-run on the hardware is required before this branch is cleared.

### New findings (live run, report-only — not ticketed in Jira)

#### **LBK-9-F6**: LBK-27 beam-on/no-motion rule treats any MPos delta as "motion" — a head creeping at the board's minimum feed is never caught
- **Severity:** Medium (safety guard coverage). The rule only fires for a completely stalled axis; the documented parked-head check (F0.001) does not trip it on this board.
- **Component:** `src/laserbeakd/daemon.py` `_note_watchdog_status` (`moved = pos != state["last_pos"]` resets `last_motion_at`) + `transport.GrblStreamer.send_line` in-wait observer (`sync_poll_s` 0.2 s).
- **Reproduction:** fixture `20261223-175718-lbk9-parked-head` (`G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G1 F0.001, G1 X23.5 Y22.5, M5`) → frame → `arm_job` → `mint-grant send` → `send` → poll `get_job`/`get_status`.
- **Observed:** lines 1–7 ok by 1.573 s; trailing `M5` waits with `extra = 30 s`; the board reports `FS:1.0,150` (F0.001 clamped to `MINIMUM_FEED_RATE`) yet `MPos` advances `0.084–0.085 mm` every ~0.24 s (max gap 0.323 s) with spindle 150 — i.e. ~0.35 mm/s, not parked. No `laser_on_no_motion` in 2.35 s of in-wait; the job was ended at 3.925 s by the USB loss, not by the watchdog (`parked_head.json`).
- **Expected:** the guard fires within ~2–4 s with `M5` still pending (or the board is driven to a true standstill so the test is representative).
- **Root-cause hypothesis:** (a) the guard's motion criterion is a non-zero position delta, so any creep above the MPos resolution resets the timer; (b) `F0.001` cannot produce a standstill here — GRBL clamps the feed to 1.0 mm/min and the vendor firmware actually crawls faster than the nominal value, so the fixture does not park the head. Fix direction: judge motion by a *minimum rate* over a window (e.g. displacement < x mm over ≥2 s, or position not advancing toward the queued target) rather than delta ≠ 0, or compare elapsed in-wait motion against the expected queued time. Re-test note: a true stall needs a physically parked axis (or a G-code that produces no step events while `S>0`), and the test must be re-run live.

#### **LBK-9-F7**: serial loss mid-job leaves the daemon `attached`, `homed true`, and serving a stale "Run / beam on" status
- **Severity:** Medium (state hygiene / operator decision-making after a lost port).
- **Component:** `src/laserbeakd/daemon.py` `_stream_worker` `except OSError` branch, `rpc_get_status` (keeps the previous `_last_machine_status` when `request_status` fails), `rpc_abort` (`was_streaming` false when state is `error`).
- **Reproduction:** during the parked-head job (step 7) the CH340 dropped off the USB bus at t=3.925 s (`GetOverlappedResult failed (PermissionError(13, 'Access is denied.', None, 5))`).
- **Observed:** job settled correctly (`end_state Error`, `state error`, `lines_ok 7/8`, `< serial error: …` in `evidence.log`, `result.json` written) and the daemon stayed up with 0 bytes stderr, **but** `get_status` afterwards returned `attached true`, `port COM8`, `homed true` and `machine_status {state Run, mpos 23.326,22.501, fs 0,150, spindle 150}` — the last **cached** sample, not a live one — with nothing marking it stale; `abort` then returned `{aborted: true, was_streaming: false}` (state was `error`) while clearing `homed`; the dead handle stayed attached until `shutdown`.
- **Expected:** on port loss clear `_homed` (position reference is gone), mark the port lost (`attached` false / `port_lost` flag), flag the cached machine status as stale (or null it) so no consumer acts on a stale `Run / FS 0,150`, and record a distinct audit/evidence event (`serial_lost`).
- **Root-cause hypothesis:** the `OSError` handler only settles the job (`end_state Error`) and returns; `get_status` catches the poll exception and keeps the old `_last_machine_status`; `rpc_abort` gates `was_streaming` on `state == "streaming"`, which is already `error`.
- **Context:** the disconnect itself is **not** attributable to the daemon: the CH340 device node disappeared from the host (PnP removal 17:57:26) while the mouse and hub on the same USB2 instance path `6&2E2C9D12` stayed `OK`; the daemon only wrote `?` every 0.2 s. System log at 17:57:27 shows `Service Control Manager 7045` (kernel service `CTIIO Service`, `ctiio64.sys` installed) and `7000` (failed to start) — worth checking on the bench whether that or the cable/board is the culprit. Machine state after the drop could not be read back (see step 15).

#### **LBK-9-F8**: `prepare_job` with a non-numeric `size_mm` returns JSON-RPC `-32603` (internal TypeError) instead of `-32602` params error
- **Severity:** Low / papercut (input validation).
- **Component:** `src/laserbeakd/daemon.py` `rpc_prepare_job` → `artwork.prepare_job(size_mm=...)` (no type check before `float()`).
- **Reproduction:** `prepare_job` RPC with `{"source": "…svg", "material_id": "qa-lowpower", "size_mm": [10, 10]}`.
- **Observed:** `{"code": -32603, "message": "TypeError: float() argument must be a string or a real number, not 'list'"}` (`run_log.json` → `phase2_prepare_frame`), i.e. an internal-error envelope for a caller mistake; the MCP schema says number, so a schema-following client is unaffected. The failed call also left an **orphan job folder** in the jobs dir (`jobs/20261223-175549-lbk9-square-10mm/` with only `input.svg`);
- **Expected:** `-32602` ("size_mm must be a number") and no job folder on a rejected request.
- **Root-cause hypothesis:** `artwork.prepare_job` creates the job folder (copies the input) before `float(size_mm)` is evaluated and has no `TypeError` handling; `rpc_prepare_job` only converts `ArtworkError` to `ERR_PARAMS`. (The orphan folder was left in the data root, not deleted, per the QA rule not to prune job history.)

### Observations (not defects)
- **LBK-28 budget is inert on the T1 Pro profile:** `queued_motion_budget_s = min(30, max(min(30, bed 110 mm / min_feed 60 × 60 = 110 s), job queued))` → always the **30 s** ceiling here (square job queued 12.743 s, parked job 30.0 s → budget 30.0 s). The job-derived term only matters with `min_feed_mm_per_min` > ~220 mm/min.
- **`daemon.json` does not publish the HTTP endpoint:** with `--http` the startup stdout line carries `"http": {"host": "127.0.0.1", "port": 52605}` but `daemon.json` has only `host/port/pid/admin_port`; a client that discovers the daemon from `daemon.json` cannot find the HTTP port.
- **`probe` `$I` loss (LBK-9-F5) unchanged:** `info {"MSG": "TELNET Started 8080"}`, `version`/`producer`/`options` `""`, 53 settings, `diff {}`.
- **`F0.001` on the T1 Pro:** board reports `FS:1.0,150` but crawls at ~0.35 mm/s — the firmware's minimum feed is not the nominal 1.0 mm/min.
- **Abort on an `error` job:** `rpc_abort` still runs `streamer.abort()` and clears `homed` but reports `was_streaming false`; with a dead port it silently swallows the failure (see LBK-9-F7).
- **No `shutdown` CLI subcommand:** the admin channel exposes `grant` and `mint-grant` only; admin `shutdown` has to be issued on the admin port (`DaemonClient.from_roots(..., admin=True)`), as done here.

### Not verified in this run (deliberate or blocked)
- LBK-27 parked-head **trip** on a truly stationary head (see LBK-9-F6) — blocked by the board clamping F0.001 and then by the USB drop.
- Mid-stream `abort` trail (240-segment job) — blocked: COM8 absent for the rest of the session.
- Final machine state (Idle / beam off) and a raw `?` read after daemon exit — blocked: COM8 absent; the operator should check the board by hand (the job was 1 mm at S150; the beam is either hardware-off with USB power or was turned off by the already-buffered `M5` when the 1 mm move finished).
- `set_profile` live write, raster jobs, `$X` unlock — skipped by design, as before.

### Evidence committed under `docs/qa-live/` (delta-2 re-verification run)

| Path | Contents |
|---|---|
| `20261223-175602-lbk9-square-10mm/` | `evidence.log` (13 `> line` / `ok` pairs, no watchdog, no stray status lines), `result.json` (`end_state Idle`, `lines_ok 13`, `duration_s 10.293`), `preview.png`, `job.gcode`, `input.svg` |
| `20261223-175718-lbk9-parked-head/` | QA fixture `job.gcode` (8 lines), `evidence.log` (`< serial error: …`, `end_state=Error`, `lines_ok=7`), `result.json` (`end_state Error`, `duration_s 3.898`), `README.md` (fixture note) |
| `diagnostics/reverify-589a780/probe_fresh.json`, `probe_refusals.json` | `probe` RPC result (ok/healthy, `soft_reset`, timings, 53 settings, `diff {}`) and the two refusals (`denied:attached` `-32003`, `denied:busy` `-32003` with `homed`/`attached` unchanged) |
| `diagnostics/reverify-589a780/burn_timeline.json` | prepare/preview/frame results, frame Idle-wait, `send` ack timeline, the **81 in-wait status samples** (35 cache updates at 0.2 s) and final job |
| `diagnostics/reverify-589a780/parked_head.json` | fixture, send, job timeline, 0.08 s status timeline (`FS 1.0,150`, mpos crawl), final job/status, evidence text |
| `diagnostics/reverify-589a780/hardware_disconnect.json`, `pnp_after_disconnect.txt`, `system_events_1750_1810.txt`, `usb_present_after.txt`, `devices_after_disconnect.json` | PnP `LastRemovalDate 17:57:26`, phantom status, same-hub devices still OK, SCM 7045/7000 events, device census, QA emergency handling |
| `diagnostics/reverify-589a780/shutdown_rpc.json`, `shutdown_http.json` | agent read/machine-level refusals, admin shutdown timings, HTTP allowlist refusals, `/health`, exit timings |
| `diagnostics/reverify-589a780/audit-verify.json` | `verify_audit_chain` `(True, "ok")`, 94 records (38 new seq 57→94), action/result counts incl. `denied:*`, last hash, `audit.jsonl` sha256 |
| `diagnostics/reverify-589a780/lbk26_28_checks.json` | min_feed validation, `MAX_QUEUED_MOTION_S` / streamer clamp, budget derivation, `prepare_job` feed clamp (F60 / F1000), guard `F<=0` rejections |
| `diagnostics/reverify-589a780/run_log.json` | every RPC response, grant/mint CLI results, timelines and checks from this run |
| `diagnostics/reverify-589a780/daemon-run{1..4}.stdout.log`, `.stderr.log` | serve startup lines (run1 pid 17380 / 62488; run3 with `--http`; run4 pid 29420 / 61257); all stderr empty |

## Live T1 Pro Smoke — delta-3 audit fixes (fix/delta2-audit @ d86ebf6)

**Date:** 2026-12-23 (18:47–18:56 local)  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/delta2-audit` — fixes `589a780..d86ebf6` (LBK-32 `c32a043`, LBK-33 `3bc76c4`, LBK-34 `50f4fa5` + `d86ebf6`, LBK-35 `242c151`, LBK-36 `8204c38`, LBK-37 `ab10895`, LBK-38 `48e9d6e`, LBK-39 `2f2b3f1`), **HEAD `d86ebf6`**, clean tree  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM8)`, `USB\VID_1A86&PID_7523`, GRBL 1.1h vendor fork, 115200 baud, LF — **on the bus for the whole pass, no USB drop** (the CH340 that had dropped at 17:57 was back)  
**Evidence (committed):** [`docs/qa-live/20261223-184838-lbk9-square-10mm/`](qa-live/20261223-184838-lbk9-square-10mm/), [`docs/qa-live/20261223-184953-lbk9-parked-head/`](qa-live/20261223-184953-lbk9-parked-head/), [`docs/qa-live/20261223-185157-lbk9-dwell-probe/`](qa-live/20261223-185157-lbk9-dwell-probe/), [`docs/qa-live/20261223-185241-lbk9-abort-240seg/`](qa-live/20261223-185241-lbk9-abort-240seg/), [`docs/qa-live/20261223-184859-lbk9-slow30/`](qa-live/20261223-184859-lbk9-slow30/), [`docs/qa-live/20261223-184859-lbk9-lowfeed/`](qa-live/20261223-184859-lbk9-lowfeed/), [`docs/qa-live/diagnostics/reverify-d86ebf6/`](qa-live/diagnostics/reverify-d86ebf6/)

Re-verification of the delta-3 audit findings LBK-32..LBK-39: LBK-32 minimum progress **rate** for the beam-on/no-motion rule (creep is no-motion) + capped sync extension; LBK-33 garbled status report = failed sample (run of 3 → device error), worker exception settles fail-closed; LBK-34 a below-`min_feed` preset feed is honoured and flagged (no silent clamp-up); LBK-35 a status report without a position field is UNKNOWN (reported feed used); LBK-36 in-wait no-motion threshold `>= max(5 s, stream_timeout)`; LBK-37 serial-loss state (link/`serial_lost`/stale cache, `abort` returns `{delivered, was_streaming}`); LBK-38 port-alias normalisation, `_serial_lock`, probe baud validation + `session_id` in the probe audit, `min_feed` floor clamp with a warning, `S <= 0` rejected, HTTP endpoint in `daemon.json`; LBK-39 `prepare_job` up-front type validation with no orphan folder.

Preconditions: `laserbeakd devices` → `COM8` `vid 1A86` `pid 7523` `machine_ids ["hanboost-t1-pro"]`; no LaserGRBL / LightBurn / `laserbeakd` process running; the data root was kept (9 prior job folders + 94-record `audit.jsonl`), `daemon.json` absent. Branch gates: `ruff check .` → `All checks passed!`; `pytest -q tests/test_delta3_fixes.py` → **32 passed in 19.64 s** (the orchestrator's full run at `d86ebf6` was **230 passed, 1 skipped**). Safety envelope unchanged: 10 × 10 mm **outline**, S150, F300, **1 pass**, centred (`bbox 22.5–32.5`), beam-off frame first, `set_profile` skipped, `$$` never written, `qa-lowpower` preset; the only extra jobs were the QA parked-head fixture (S150 / F0.001 / 1 mm) and the 240-segment abort job (same 10 × 10 outline at S150/F300), plus two **prepare-only** slow-preset jobs (never armed/sent).

**Test jobs:** `20261223-184838-lbk9-square-10mm` (13 lines, `gcode_sha256 0426ac39…f2298` — identical to the previous passes), `20261223-184953-lbk9-parked-head` (the LBK-27 QA fixture, 8 hand-written lines `G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G1 F0.001, G1 X23.5 Y22.5, M5`), `20261223-185157-lbk9-dwell-probe` (7-line probe, rejected by the guard, see step 7), `20261223-185241-lbk9-abort-240seg` (249 lines, same `job.gcode` as `20261223-170006-lbk9-abort-240seg`), `20261223-184859-lbk9-slow30` and `20261223-184859-lbk9-lowfeed` (prepare only). A QA-only preset `config/materials/qa-slow30.json` (`power_s 300`, `feed_mm_per_min 30`, `passes 1`) was added to the **data root** for step 5; the profile's `min_feed_mm_per_min` is the schema default **60** (not in the T1 Pro JSON).

### Step-by-step results

| # | Step | Result | Captured evidence |
|---|---|---|---|
| 1 | `probe` on COM8 (fresh `serve`, not attached) + `session_id` in the probe audit (LBK-38d) | **PASS** | `probe(port=COM8, baud=115200)` in **2.338 s**: `ok true`, `healthy true`, `error ""`, **`banner "Grbl 1.1h"`**, `banner_source "soft_reset"`, `reset_used true`, `boot_noise ["ok","Grbl 1.1h ['$' for help]"]`, `timings {settle_s 1.5, drain_s 1.61, banner_s 2.243, first_response_s 2.228, total_s 2.336}`, `status_raw <Idle\|MPos:0.000,0.000,0.000\|FS:0,0\|WCO:0.000,0.000,0.000>`; **53 settings**, diff vs the profile's 9 `grbl_settings` = **`{}`** (30=1000, 32=1, 110=111=1000, 130=131=55, 21=1, 22=1, 23=3; `$20=0` live; the probe result has no `diff` field, QA compared the keys in `settings_diff.json`); `homed false`, `attached false` after the Ctrl-X. Audit: probe seq **95/96** `denied:params`, **97** `soft_reset` — every probe record now carries `args.session_id` (`319e70f1b20f`), vs seq 57/69 of the delta-2 pass which had none. `version`/`producer`/`options` still `""` (LBK-9-F5 unchanged). |
| 2 | `probe` gating — bad baud, attached port, and the alias bypass (LBK-38a/c) | **PASS** | Detached: `baud "abc"` → **`-32602`** `baud must be an integer, got 'abc'` (0.001 s, audit 95 `denied:params`); `baud 0` → **`-32602`** `baud must be between 1 and 4000000, got 0` (audit 96 `denied:params`). After `attach(COM8)` + `home`: `probe COM8` → **`-32003`** `probe refused on 'COM8': the daemon owns that port; detach first` (0.002 s); **`\\.\COM8` → `-32003`** (0.002 s); **`//./COM8` → `-32003`** (0.001 s); **`\\.\com8` → `-32003`** (0.001 s) — audit 101–104 all `denied:attached`; `attached true`, `homed true`, `Idle 0,0` unchanged (no reset sent; the error text echoes the caller's alias, the refusal is by resolved port). |
| 3 | `attach` + `home`; `get_status` schema (LBK-37/38b) | **PASS** | `attach(COM8)` → `{port COM8, baud 115200, attached true}` in **1.613 s**; status `{link "attached", serial_lost false, serial_error null, machine_status_stale false, homed false, Idle 0,0 FS 0,0}`. `home` → `{homed true}` in **3.203 s**; status `homed true`, `Idle`, `MPos 0,0,0`, `FS 0,0`. `get_status` keys now: `attached, current_job, fs, homed, job_id, job_state, last_job, lines_done, lines_total, link, machine_id, machine_status, machine_status_stale, mpos, percent, port, serial_error, serial_lost, session_id, session_level, state, wpos`. `get_status` never blocked while attach/probe held `_serial_lock` (no errors in 114 job-time polls). |
| 4 | Burn — 10 × 10 mm outline, S150, F300, 1 pass (LBK-32/36 no false trip, in-wait `?` polling) | **PASS** | `prepare_job(qa-lowpower, size 10)` → `20261223-184838-lbk9-square-10mm`: `mode vector`, `power_s 150`, `feed_mm_per_min 300`, `passes 1`, `bbox 22.5–32.5`, `line_count 13`, `est_time_s 15.91`, **preflight 0 issues**, **`warnings []`** (F300 > `min_feed` 60 → no feed warning), `gcode_sha256 0426ac39…f2298`; preview `0 issues`, `verdict inside bed`. `frame`: 9 lines, 6 `G0`, **`laser_on false`**, acked in **0.052 s**, traced bounds **x 22.5–32.5, y 22.5–32.5** (peaks `32.496, 32.496`), machine `Idle` at origin **5.884 s** after the call — LBK-22 unchanged, Idle-poll workaround applied. `arm_job` + `mint-grant send` + `send` 0.004 s → `{started true, lines_total 13}`. Ack timeline: lines 1–6 `ok` by 0.040 s; **2.12 s hold on `G1 F300`** (line 7 ok at 2.167 s); lines 8–11 by 2.192 s; trailing **`M5` ok at 10.282 s → 8.09 s motion-aware wait**; `done` at 10.299 s. `result.json`: **`lines_ok 13/13`, `errors []`, `duration_s 10.294`, `end_state Idle`**, `state done`. `evidence.log`: **13 `>` / 13 `ok`, 0 `<` status lines, no watchdog, no ok_timeout, no intervene**. In-wait `?` proven: 80 `get_status` samples in 2.227–10.198 s while `lines_done` stayed 11, **35 distinct cache updates** (gaps 0.2 s ×23, 0.3 s ×11), `mpos` walking `22.501,32.496 → 22.501,31.718` at `FS 203–300`, spindle 150 — no `laser_on_no_motion`. |
| 5 | LBK-34 — slow preset is honoured and flagged (prepare/preview only, **not sent**) | **PASS** | QA preset `qa-slow30` (S300, **F30**, 1 pass; F30 < `min_feed` 60): `prepare_job` → `20261223-184859-lbk9-slow30`, **`feed_mm_per_min 30.0`** (not raised), `power_s 300`, `est_time_s 159.06`, `warnings ["preset feed F30 mm/min is below the profile's min_feed_mm_per_min=60 mm/min; using F30 as requested (slower burn, more energy per mm)"]`, `preflight {issues_found 1, issues [{code "feed_below_min_feed", message …}]}`, `preview` → `issues_found 1`, same code, `verdict inside bed`; `job.gcode` header line `; preset qa-slow30 \| power S300 of $1000 \| feed F30 mm/min \| passes 1` + **`; WARNING: preset feed F30 mm/min is below …`**, and the only feed word in the file is **`G1 F30`**. Second case `qa-lowfeed` (F1): honoured `F1`, `G1 F1`, same warning + `long_job` (`est 4771.71 s`). Neither job was armed or sent (`status_after` shows `Idle` at origin; both left as prepared history in the data root). Note: a preset at exactly `min_feed` 60 would **not** be "below" — that is why F30/F1 were used. |
| 6 | LBK-32/36 — parked-head CREEP safety test (the check that failed at `589a780`) | **FAILED — guard not exercised; the 1 mm fixture's in-wait is shorter than the new 5.0 s floor** | Job `20261223-184953-lbk9-parked-head` (8 lines, framed beam-off 22.5–23.5, armed, sent 18:49:53): lines 1–6 `ok` by 1.562 s, line 7 `G1 X23.5 Y22.5` ok at 1.593 s, trailing **`M5` ok at 4.403 s → in-wait 2.81 s** → **`done`, 8/8, `end_state Idle`, `duration_s 4.37`, `errors []`**, evidence 8 `>` / 8 `ok`, no watchdog, no `laser_on_no_motion`, no `ok_timeout`. The board again clamped `F0.001` → **`FS:1.0,150`** and the head **crept** 22.586 → 23.495 mm (0.909 mm in 2.505 s → **0.363 mm/s**; beam-on 1.862–4.367 s, 32 samples with spindle 150) — the LBK-32 rate rule correctly refuses to call that progress, **but the trailing `M5` was acked when the 1 mm move finished (2.81 s), before the 5.0 s in-wait floor** (`max(watchdog_no_motion_s 2.0, IN_WAIT_NO_MOTION_FLOOR_S 5.0, stream_timeout 5.0)`), so the timer could not reach the threshold. No abort was needed (beam off at the end: `Idle`, `FS 0,0`, spindle 0 at 23.505,22.501). `homed true`, re-home 3.189 s → `0,0` Idle. **In-process diagnostic with the DEFAULT thresholds** (fake serial, `lbk32_36_default_threshold_sim.json`): the same 1 mm creep shape (2.8 s hold, 0.35 mm/s) → completes 8/8 `Idle`, no trip; a **4 mm** creep at 0.35 mm/s (11.2 s hold) → **trips at 5.511 s**: `end_state Watchdog`, `lines_ok 7/8`, evidence `# watchdog: laser_on_no_motion offending_line=M5` + `# watchdog: feed hold -> M5 -> soft reset`, `!` and `0x18` written, `homed false`, audit `intervene {reason laser_on_no_motion, line M5}`. Unit coverage: `tests/test_delta3_fixes.py::test_creeping_head_trips_the_in_wait_intervention_before_the_budget` etc. (32 passed). A live trip needs ~1.8–2 mm of creep at the fork's 0.35 mm/s (≈5 s of in-wait) — outside the approved 1 mm QA envelope (see **LBK-9-F9**). |
| 7 | Guard + watchdog intervention chain, live (extra probe) | **PASS** (intervention chain; not the laser_on_no_motion reason) | Probe fixture `20261223-185157-lbk9-dwell-probe` (`G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G4 P1.5, M5`) to see whether a dwell could hold the ok inside the 1 mm envelope: the **stream guard rejected the line before sending** — evidence `! G4 P1.5` (not written to the port), `< guard violation: unrecognised or unsupported job line: 'G4 P1.5'`, `# watchdog: guard_violation offending_line=G4 P1.5`, `# watchdog: feed hold -> M5 -> soft reset`, `# done lines_ok=5 lines_total=7 errors=1 duration_s=1.90 end_state=GuardViolation`; job `state error`, `end_state GuardViolation`; audit `intervene` seq **126** `{line "G4 P1.5", reason "guard_violation"}`; **`homed false`** (soft reset cleared it), machine `Idle` at 22.501,22.501, **`FS 0,0` spindle 0** (every status sample spindle 0 — no burn occurred; only `G21/G90/M5/G0/M3` reached the board). Live proof that the intervention chain (feed hold → M5 → soft reset → `homed` cleared) and the guard both work; `G4` is not an allowed job line. |
| 8 | Abort re-test — 240-segment job, mid-stream (was BLOCKED at `589a780`) | **PASS** | New job `20261223-185241-lbk9-abort-240seg` (249 lines, same `job.gcode`): frame 9 lines `laser_on false`, Idle at origin 5.862 s; `send` → `{started true, lines_total 249}`; **`abort` at t=2.498 s with `lines_done 61`** → `{aborted true, was_streaming true, delivered true}` in **0.051 s** (new LBK-37 fields; audit seq 133 `{delivered true, was_streaming true, error null}`). Final job: `state aborted`, **`lines_done 61/249` (24.5 %), `end_state Aborted`, `errors []`**; `result.json` `lines_ok 61`, `duration_s 2.501`. Evidence (128 lines): **62 `>` / 61 `ok`**, **one** `< abort/reset before ok; line not counted` (the 62nd line `G1 X31.667 Y32.500` was in flight), **one** trail line `# abort: feed hold -> soft reset (0x18); beam off; homed cleared` (plus `# abort requested; stream stopped`), `# done lines_ok=61 lines_total=249 errors=0 duration_s=2.50 end_state=Aborted` — **`lines_ok 61 == lines_done 61`**, single marker, single trail. Final status: `Idle`, `MPos 23.795,32.496`, **`FS 0,0` spindle 0 (beam off)**, `homed false` (reset). |
| 9 | `shutdown` refused to agent sessions; admin shutdown (LBK-30) | **PASS** | Read-level agent RPC → **`-32001`** `shutdown is admin-only: use the human CLI admin channel (the admin port: laserbeakd grant / mint-grant; no agent socket)` (0.003 s; audit 134 `denied:admin`); `grant_access` at read → `-32001` (audit 135); `machine`-level `shutdown` → **`-32001`** (0.001 s; audit 137 `denied:admin`); `ping` still ok after the refusals. `DaemonClient.from_roots(roots, admin=True)` → `shutdown` `{ok true, was_streaming false}` in **0.002 s**; serve pid (26440) gone **0.156 s**; `daemon.json` removed **0.677 s**; total **0.835 s**; stderr **0 bytes**; audit seq **138** actor `admin`, `args {session_id "d847332f5953", was_streaming false}`, result `ok`. No `laserbeakd` process left (`Win32_Process` census). |
| 10 | LBK-37 — `get_status` link/loss schema during normal running | **PASS** (schema only; no disconnect occurred) | Throughout the pass `get_status` returned `link "attached"` (or `"detached"` before attach), `serial_lost false`, `serial_error null`, `machine_status_stale false`; after the abort `state idle` with `attached true`, `homed false`. The USB link never dropped this pass (devices still lists COM8 at the end), so the `serial_lost` transition itself was not re-exercised live; covered by `tests/test_delta3_fixes.py` (serial-loss tests passed). |
| 11 | Audit chain, new records, stderr | **PASS** | `verify_audit_chain` → **`(True, "ok")`**; **138 records** = 94 prior + **44 new** (seq 95→138), last hash `aa77338e…2065`, `audit.jsonl` sha256 `129e5235…c42c` (46,439 bytes). New by action: `probe` 7 (`soft_reset` 1, `denied:params` 2, `denied:attached` 4), `grant_access` 9, `attach` 1, `home` 3, `prepare_job` 3, `frame` 4, `arm_job` 4, `mint_grant` 4, `send` 4 (`started`), `intervene` 1 (`guard_violation`), `abort` 1, `shutdown` 3 (`denied:admin` 2, `ok` actor `admin` 1). The single `serve` process (run1, pid 26440) stderr **0 bytes**. |
| 12 | End state — Idle, beam off via raw `?`, port released | **PASS** | After the daemon exited, a direct pyserial `?` read on COM8 → **`<Idle\|MPos:23.795,32.496,0.000\|FS:0,0>`** (Idle, spindle 0 → beam off); the port re-opened cleanly (`reopen_s 0.604`, `ok` echoed → nothing else holds it); `laserbeakd devices` still lists `COM8` `1A86:7523`; `daemon.json` absent. |

**Overall: PARTIAL — every delta-3 fix verified live passes, except the LBK-32/36 parked-head trip, which the approved 1 mm fixture can no longer reach (2.81 s of in-wait vs the new 5.0 s floor).** Verified live: `probe` ok/healthy (banner `Grbl 1.1h`, 53 settings, diff `{}`) and every probe record now carries `session_id`; bad bauds → `-32602` `denied:params`; plain + **`\\.\COM8` / `//./COM8` / `\\.\com8`** aliases refused `-32003` `denied:attached` with no reset; attach/home; the 10 × 10 mm S150/F300 outline burns **13/13** in **10.294 s** with an **8.09 s** motion-aware `M5` wait containing **35 in-wait `?` cache updates** (0.2 s cadence), no watchdog, evidence clean; a below-`min_feed` preset feed (F30, F1) is honoured and flagged in `warnings`, preflight, preview and the `; WARNING:` gcode header; the guard + intervention chain ran live on a rejected `G4` line (feed hold → M5 → soft reset, `homed` cleared, beam off); mid-stream **abort** returns `{aborted, was_streaming, delivered}` and writes one marker + one trail with `lines_ok == lines_done == 61`; `shutdown` is refused `-32001` at read and machine level and the admin channel exits in 0.156 s removing `daemon.json`; `get_status` exposes `link/serial_lost/serial_error/machine_status_stale`; audit chain valid (138 records, 44 new); stderr 0 bytes; machine left `Idle`, beam off, port released. **Not verified live:** the `laser_on_no_motion` in-wait trip (LBK-32 rate rule) — the fork's clamp makes the 1 mm creep finish in 2.81 s, below the LBK-36 5.0 s floor; the rate rule and the floor are demonstrated in-process with the default thresholds (4 mm creep trips at 5.511 s, `end_state Watchdog`, `laser_on_no_motion`, `!` + `0x18`, `homed false`) and by the 32 delta-3 unit tests. A re-run needs a **~2 mm** F0.001 fixture (≈5.7 s of in-wait) or a product decision (see LBK-9-F9).

### New findings (live run, report-only — not ticketed in Jira)

#### **LBK-9-F9**: the LBK-36 5.0 s in-wait floor is longer than the LBK-27 parked-head fixture's creep — the beam-on/no-motion trip cannot be exercised live with the approved 1 mm fixture
- **Severity:** Low–Medium (safety-guard **testability / coverage**, not a wrong trip). The LBK-32 rate rule works; the fixture no longer reaches the threshold the LBK-36 change introduced.
- **Component:** `src/laserbeakd/daemon.py` `Daemon.in_wait_no_motion_s = max(watchdog_no_motion_s, IN_WAIT_NO_MOTION_FLOOR_S (5.0), stream_timeout (5.0))`, `_note_watchdog_status(..., no_motion_s=…)`, `transport.HeadProgress` (`min_rate_mm_s 0.5`); fixture `G1 F0.001` 1 mm, S150.
- **Reproduction:** job `20261223-184953-lbk9-parked-head` (`G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G1 F0.001, G1 X23.5 Y22.5, M5`) → frame → `arm_job` → `mint-grant send` → `send` → poll `get_job`/`get_status`.
- **Observed:** lines 1–7 ok by 1.593 s; the board clamps `F0.001` → `FS:1.0,150` and the head creeps 22.586 → 23.495 mm at **0.363 mm/s** (not counted as progress by the new rate rule); the trailing `M5` is acked at **4.403 s** when the 1 mm move completes → **in-wait 2.81 s < 5.0 s**, so `laser_on_no_motion` never arms past its threshold; job `done` 8/8, `end_state Idle`, no watchdog, no `ok_timeout`. Under the pre-LBK-36 2.0 s threshold the same job would have tripped at ~2 s (LBK-9-F6's original shape). (`parked_head.json`, `lbk32_36_default_threshold_sim.json`.)
- **Expected:** the parked-head safety check trips with `M5` still pending → feed hold → M5 → soft reset, `end_state Watchdog`.
- **Root-cause hypothesis:** the in-wait timer is reset only by *progress* (`>= 0.5 mm/s`), so it runs from the last real motion (the `G0` to the start point, `last_motion_at ≈ 1.4 s`), i.e. a trip needs ≈ 4.8 s of in-wait after the `G1` starts ≈ 1.8 mm of creep at 0.363 mm/s; the 1 mm fixture gives only 2.81 s. Raising the floor from 2.0 s to 5.0 s (LBK-36, to clear the 2.115 s healthy force-sync hold) removed the last live shape that tripped.
- **Fix direction (product decision for `cody`):** (a) keep the 5.0 s floor for the "ok not yet" case but allow an earlier intervention when the LBK-32 rate rule has **positive evidence of a creep** — e.g. displacement `>= 0.2 mm` with mean rate `< 0.5 mm/s` sustained `>= 2.0 s` (a healthy 2.115 s hold moves ≥ 10 mm at F300, rate ≈ 5 mm/s, so it would still be "progress"); or (b) accept the coverage limit, document "in-wait creep trip requires ≥ ~2 mm at the fork's clamp" and re-run the live check with a 2 mm F0.001 fixture under a new safety sign-off. Re-test: run the parked-head job again and check for `# watchdog: laser_on_no_motion offending_line=M5`, `end_state Watchdog`, `!` + `0x18`, `homed false`.

### Observations (not defects)
- **`done` is the last `ok`, not the end of motion:** the square job reported `done` at 10.299 s while the trailing `G0 X0.000 Y0.000` was still executing (`machine_status Run, MPos 8.326,12.020, FS 1216` at the +1.2 s sample, `Idle` at origin ~11.9 s). Unchanged from previous passes; the Idle-poll workaround before the next command is still required (LBK-22).
- **`probe` `$I` loss (LBK-9-F5) unchanged:** `info {"MSG": "TELNET Started 8080"}`, `version`/`producer`/`options` `""`, 53 settings.
- **`probe` result carries no `diff` field:** the RPC result has `settings` but no `diff`; QA compared the 9 profile keys → `{}` (`settings_diff.json`).
- **`min_feed` is 60 on the T1 Pro** (schema default, not in the profile JSON) — a preset at exactly F60 is not flagged; F30/F1 are.
- **`prepare_job` now returns `warnings: []`** in the result (LBK-34) — present (empty) for the normal F300 job too.
- **`G4` is not an allowed job line** — the stream guard rejects it before sending (step 7); useful as a live test of the guard + intervention chain.
- **`home` took 3.203 s** this pass (1.778 s at `589a780`) — the homing cycle time varies run to run; no functional impact.
- **Abort `delivered`:** the new `abort` result reports `delivered true` (the feed hold / `0x18` bytes reached the port) and `was_streaming true`; the evidence trail is `feed hold -> soft reset (0x18); beam off; homed cleared`.
- **`daemon.json` HTTP endpoint (LBK-38f)** was not re-checked live this pass (no `--http` serve run was needed for the delta-3 steps).

### Not verified in this run (deliberate or blocked)
- The `laser_on_no_motion` in-wait trip **on hardware** (LBK-32/36 live) — the approved 1 mm fixture's in-wait (2.81 s) is shorter than the 5.0 s LBK-36 floor; see LBK-9-F9 and the in-process default-threshold diagnostic.
- LBK-37 `serial_lost` transition live — no natural USB disconnect occurred (a deliberate unplug was out of scope).
- LBK-33 garbled-status handling live (unit-tested, 32 delta-3 tests passed), `--http` facade re-check, `set_profile`, raster jobs, `$X` unlock — skipped by design, as before.

### Evidence committed under `docs/qa-live/` (delta-3 re-verification run)

| Path | Contents |
|---|---|
| `20261223-184838-lbk9-square-10mm/` | `evidence.log` (13 `>`/`ok` pairs, no watchdog, no status lines), `result.json` (`end_state Idle`, `lines_ok 13`, `duration_s 10.294`, `warnings []`), `preview.png`, `job.gcode`, `input.svg` |
| `20261223-184953-lbk9-parked-head/` | QA fixture `job.gcode` (8 lines), `evidence.log` (8/8 `ok`, no watchdog), `result.json` (`end_state Idle`, `duration_s 4.37`), `README.md` (fixture note + measured creep) |
| `20261223-185157-lbk9-dwell-probe/` | QA probe `job.gcode` (`G4 P1.5`), `evidence.log` (`! G4 P1.5`, `guard violation`, `# watchdog: guard_violation`, `feed hold -> M5 -> soft reset`, `end_state=GuardViolation`), `result.json`, `README.md` |
| `20261223-185241-lbk9-abort-240seg/` | `evidence.log` (62 `>` / 61 `ok` / one `<` marker / one trail line), `result.json` (`end_state Aborted`, `lines_ok 61`, `duration_s 2.501`), `job.gcode` (249 lines), `input.svg`, `preview.png` (same gcode as `20261223-170006-lbk9-abort-240seg`) |
| `20261223-184859-lbk9-slow30/`, `20261223-184859-lbk9-lowfeed/` | Prepare-only LBK-34 jobs: `job.gcode` with the `; WARNING:` header and `G1 F30` / `G1 F1`, `result.json` (warnings + `feed_below_min_feed`), `preview.png`, `input.svg` |
| `diagnostics/reverify-d86ebf6/probe_fresh.json`, `probe_gating.json`, `settings_diff.json` | probe result (ok/healthy, timings, 53 settings), baud/alias refusals, `session_id`-bearing probe audit, settings diff `{}` |
| `diagnostics/reverify-d86ebf6/burn_timeline.json` | prepare/preview/frame, frame Idle-wait, `send` timeline, the **in-wait status samples** (35 cache updates at 0.2 s), final job/status, evidence |
| `diagnostics/reverify-d86ebf6/parked_head.json`, `dwell_probe.json`, `lbk32_36_default_threshold_sim.json` | parked-head timeline/status/samples + measured creep (0.363 mm/s, in-wait 2.81 s), the guard-violation probe, and the in-process default-threshold diagnostic (1 mm → no trip; 4 mm → trip at 5.511 s) |
| `diagnostics/reverify-d86ebf6/abort.json`, `lbk34_slow_preset.json`, `status_schema.json`, `shutdown_rpc.json`, `final_serial.json` | abort response/trail, LBK-34 prepare/preview results + gcode header, the `get_status` key set, shutdown refusals + admin exit timings, the post-exit raw `?` read |
| `diagnostics/reverify-d86ebf6/audit-verify.json` | `verify_audit_chain` `(True, "ok")`, 138 records (44 new seq 95→138), per-action counts, probe/intervene/shutdown records, last hash, sha256 |
| `diagnostics/reverify-d86ebf6/run_log.json`, `analysis.json`, `daemon-run1.stdout.log`, `.stderr.log` | every RPC response and the derived report numbers; the single serve startup line (pid 26440, ports 56746/56745), stderr empty |

## Correction — LBK-40 (delta-4 audit): the "parked-head" fixture is not a stall, and the live no-motion check is retired

**Date:** 2026-12-23 (post-audit, `fix/delta2-audit` LBK-40 commit) — **supersedes the premise of LBK-9-F9 and the step-6 "FAILED" verdict above; the historical evidence and step tables are unchanged.**

The delta-3 pass recorded step 6 as FAILED because the approved 1 mm `G1 F0.001 / S150` fixture completed `done 8/8 Idle` instead of tripping `laser_on_no_motion`, and filed **LBK-9-F9** asking for a ~2 mm fixture so the guard could be exercised live. Both the live capture and the delta-4 audit show that premise was wrong:

- **The fixture is not a parked head.** The T1 Pro fork clamps `F0.001` to `FS 1.0` and physically moves the head: 0.909 mm in 2.505 s = **0.363 mm/s ≈ F21.8** (beam on 1.862–4.367 s), and the 1 mm move completes — the trailing `M5` ok lands at 4.403 s. Under LBK-40's rule (progress is relative to the job's own commanded feed, floored at 0.05 mm/s = 3 mm/min) that motion is far *faster* than commanded and is correctly progress. **The correct outcome for that fixture is `done`/`Idle` 8/8 with no intervention**, which is what happened. F0.001 at 0.363 mm/s is speed-wise identical to a legitimate F21.8–F22 burn (honoured since LBK-34), so no speed threshold can call it a stall.
- **There is no safe live stall fixture.** A truly non-progressing beam-on head needs a physical stall or a dwell, and `G4` dwell lines are rejected before sending by the stream guard (live step 7, `GuardViolation`). The 1 mm F0.001 fixture cannot hold the trailing `M5` ok past the 5 s in-wait floor (2.81 s), and a larger F0.001 fixture would only produce a longer *legitimate* slow move.

**What the live check can and cannot prove (safety claim, corrected):**
1. A beam-on head moving as commanded — including a slow preset (F10…F30) — **completes** and the wait is bounded by the per-line base budget (5 s + ≤30 s + 1 s margin) plus the job-scaled extension cap `max(60 s, 2 × the job's own commanded motion time)`. Live-observable.
2. A beam-on head that **stops** (no position change) trips `laser_on_no_motion` at the in-wait threshold (5 s default; 2 s between lines). **Fake-harness only** (`tests/test_delta4_fixes.py`; previously the 4 mm creep / 5.511 s in-process diagnostic) — not reachable live.
3. A beam-on head moving **far slower than commanded** (e.g. commanded F300 = 5 mm/s, observed 0.3 mm/s) trips the same rule. **Fake-harness only.**

**Next live pass (recommended shape):** probe/attach/home; a 10 × 10 mm S150/F300 outline (unchanged); a **slow preset burn** (F20 or F30) that must complete `done/Idle` with the head at its commanded feed; the 1 mm `F0.001` fixture as a *slow-move completion* check (expected `done 8/8 Idle`, **no** watchdog — a trip here would be a false abort); mid-stream abort; admin shutdown. Do **not** schedule a "parked-head trip" step: the stall and under-speed interventions are demonstrated in the fake harness only, and the live no-motion trip check is retired.

## Live T1 Pro Smoke — delta-5 follow-up fixes (fix/delta5-followups @ c33190b)

**Date:** 2026-12-23 (21:39–21:41 local)  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/delta5-followups` (commit `c33190b`), clean tree  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM9)`, `USB\VID_1A86&PID_7523`, GRBL 1.1h vendor fork, 115200 baud, LF (re-enumerated as COM9 after USB replug)  
**Evidence (committed):** [`docs/qa-live/20261223-213911-lbk9-square-10mm/`](qa-live/20261223-213911-lbk9-square-10mm/), [`docs/qa-live/20261223-213930-lbk9-slow-s80-f30/`](qa-live/20261223-213930-lbk9-slow-s80-f30/), [`docs/qa-live/20261223-214011-lbk9-mixed-feed/`](qa-live/20261223-214011-lbk9-mixed-feed/), [`docs/qa-live/20261223-214034-lbk9-raster-dither/`](qa-live/20261223-214034-lbk9-raster-dither/), [`docs/qa-live/20261223-214101-lbk9-abort-240seg/`](qa-live/20261223-214101-lbk9-abort-240seg/), [`docs/qa-live/diagnostics/reverify-c33190b/`](qa-live/diagnostics/reverify-c33190b/)

Verification of delta-5 follow-up fixes across LBK-40..LBK-48:
- **LBK-40:** Progress rule relative to commanded feed (`required = max(0.05, min(0.5, commanded_mm_s * 0.5)) * 0.9`, in-wait 5 s floor + between-line 2 s; job-scaled extension cap `max(base, 2 * job motion)`).
- **LBK-42 / LBK-46:** Yardstick = feed of the segment the head is executing (FIFO advanced by wall time during an ok-wait).
- **LBK-43:** Extension cap per job, no ratchet across lines.
- **LBK-44 / LBK-47:** F3 floor documentation; feed-only/no-position evidence gated on plausibility vs commanded feed.
- **LBK-45:** Motion-aware ok-wait extended to any line with queued motion (not only planner-synced).
- **LBK-48:** Per-job extension budget and FIFO backlog accounting.

Preconditions: `laserbeakd devices` enumerated port `COM9` `vid 1A86` `pid 7523` `machine_ids ["hanboost-t1-pro"]`; no LaserGRBL / LightBurn running; data root `%LOCALAPPDATA%\laserbeakd` preserved (138 prior audit records). Pytest gates: 278 passed, 1 skipped in 140 s; ruff: all checks passed. Hard safety limits enforced: S <= 150, bounded inside 10x10 mm area, beam-off frame before every burn, no `$$` changes.

### Step-by-step results

| # | Step | Result | Captured evidence |
|---|---|---|---|
| 1 | `devices` & `probe` on COM9 + `attach` + `home` | **PASS** | `devices` detects `COM9` (`1A86:7523`, `hanboost-t1-pro`). `probe(port=COM9, baud=115200)` in **2.341 s**: `ok true`, `healthy true`, **`banner "Grbl 1.1h"`**, 53 settings, diff vs profile `grbl_settings` = **`{}`**; `homed false`, `attached false` after soft reset. Session elevated to `machine` via admin CLI `laserbeakd grant machine --session <id>`. `attach(port=COM9)` -> `{attached true}` in **1.611 s**. `home` -> `{homed true}` in **3.727 s**; settled machine `Idle` at `0,0,0`. |
| 2 | BURN A: 10x10 mm square outline, S150, F300, 1 pass (`qa-lowpower`) | **PASS** | Job `20261223-213911-lbk9-square-10mm`: `prepare_job` 13 lines, bbox 22.5–32.5, preflight 0 issues, `warnings []`. `frame` 9 lines, `laser_on false`, Idle-wait 5.878 s. Armed, minted send grant, sent. Lines 1–11 acked; trailing `M5` wait handled cleanly; stream finished in **10.299 s**; final job **`lines_ok 13/13`**, **`end_state Idle`**, **`state done`**, **`errors []`**, **`duration_s 10.288`**. Evidence: 13 `>` / 13 `ok`, **no watchdog**, **no ok_timeout**, in-wait polls recorded. |
| 3 | BURN B: Slow path — 4x4 mm outline, S80, F30, 1 pass (`qa-slow-s80`) — **THE key new check** | **PASS** | Job `20261223-213930-lbk9-slow-s80-f30`: `prepare_job` 13 lines, bbox 25.5–29.5, `warnings ["preset feed F30 mm/min is below the profile's min_feed_mm_per_min=60 mm/min; using F30 as requested (slower burn, more energy per mm)"]`. `frame` 9 lines, `laser_on false`, Idle-wait 4.787 s. Armed, minted send grant, sent. Perimeter 16 mm at F30 = 0.5 mm/s -> trailing `M5` ok withheld for the full move drain. Stream finished in **34.070 s**; final job **`lines_ok 13/13`**, **`end_state Idle`**, **`state done`**, **`errors []`**, **`duration_s 33.964`**. Evidence: 13 `>` / 13 `ok`, **no `ok_timeout`**, **no `laser_on_no_motion`**, in-wait polls continuously recorded during the 34 s wait. LBK-43/LBK-45 extension budget covered the drain cleanly. |
| 4 | BURN C: Mixed-feed fast-then-slow (D6-1 regression check live, LBK-46) | **PASS** | Job `20261223-214011-lbk9-mixed-feed`: prepared 12-line job with G1 F300 (10 mm = 2.0 s) followed by G1 F20 (4 mm = 12.0 s), S80. `frame` 9 lines, `laser_on false`, Idle-wait 5.231 s. Armed, minted send grant, sent. Stream finished in **14.876 s**; final job **`lines_ok 12/12`**, **`end_state Idle`**, **`state done`**, **`errors []`**, **`duration_s 14.800`**. Evidence: 12 `>` / 12 `ok`, **no `laser_on_no_motion` / watchdog**. Live confirmation that the FIFO yardstick advances by wall time during an ok-wait without false-tripping (fixing the D6-1 failure mode seen at `814d747`). |
| 5 | BURN D: Dense short-segment raster dither (LBK-45) | **PASS** | Job `20261223-214034-lbk9-raster-dither`: prepared 16x16 PNG dither at S80 F300, 72 G-code lines, bbox 22.5–32.5 x 23.125–31.875. `frame` 9 lines, `laser_on false`, Idle-wait 5.875 s. Armed, minted send grant, sent. Stream finished in **18.742 s**; final job **`lines_ok 72/72`**, **`end_state Idle`**, **`state done`**, **`errors []`**, **`duration_s 18.714`**. Evidence: 72 `>` / 72 `ok`, **no false trip** from every-line extended wait (LBK-45), **no `ok_timeout`**. |
| 6 | Abort re-test: 240-segment job mid-stream | **PASS** | Job `20261223-214101-lbk9-abort-240seg`: 249 lines. `frame` 9 lines, `laser_on false`, Idle-wait 6.129 s. Armed, minted send grant, sent. Triggered `abort` mid-stream at `lines_done == 61` (t = 2.499 s). `abort` returned in **0.052 s**: `{"aborted": true, "was_streaming": true, "delivered": true}`. Final job: `state aborted`, **`lines_ok 61 == lines_done 61`**, **`end_state Aborted`**, `duration_s 2.500`. Evidence: 62 `>` / 61 `ok`, **one** `< abort/reset before ok; line not counted` marker, **one** `# abort: feed hold -> soft reset (0x18); beam off; homed cleared` trail line. Machine status settled cleanly to `state idle`, `homed false`, `fs [0, 0]` (beam off). |
| 7 | Shutdown, raw serial status, audit chain | **PASS** | Read-level & machine-level agent RPC calls to `shutdown` refused with **`-32001`** (`denied:admin`). Admin `shutdown` on admin port returned `{ok true, was_streaming false}` in **0.002 s**. Serve process (pid 20652) exited in **1.007 s** (exit code 0); `daemon.json` removed immediately; serve stderr **0 bytes**. Raw serial read on COM9 via pyserial: **`<Idle\|MPos:23.795,32.496,0.000\|FS:0,0\|Ov:100,100,100>`** (beam off, Idle); port re-opened and closed cleanly (port released). Audit chain: `verify_audit_chain` returned **`(True, "ok")`** with **202 records** total (valid append-only cryptographic chain). `laserbeakd devices` still lists COM9. |

**Overall Verdict: PASSED.** All 7 verification steps passed on live Hanboost T1 Pro hardware on the re-enumerated COM9 port. The slow-feed path (Burn B, F30) completed without ok_timeout or false no-motion trips; the fast-then-slow mixed feed (Burn C) completed without false trip, confirming the LBK-46 FIFO wall-time fix live; the dense raster (Burn D) completed with zero ok_timeouts; mid-stream abort cleanly captured the single marker and trail line; admin shutdown and post-exit raw serial verification confirmed clean release and beam-off machine state.

## Live T1 Pro Re-Verification — LBK-22, LBK-24, LBK-25 (fix/followups-22-50-24-25 @ 25f8254)

**Date:** 2026-12-24 (02:27–02:28 local)  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/followups-22-50-24-25` (commit `25f8254`), clean tree  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM9)`, VID:PID `1A86:7523`, GRBL 1.1h vendor fork (`THMG LS WIFI V1.1`), 115200 baud  
**Evidence Folder:** [`docs/qa-live/20261224-022735-lbk22-idlegate/`](qa-live/20261224-022735-lbk22-idlegate/)

Verification of follow-up fixes across LBK-22, LBK-24, LBK-25:
- **LBK-24:** Probe `$I` collection now requires `VER` or `OPT` before terminating `ok`.
- **LBK-22:** Abort-aware Idle gate for `send` after `frame` (send blocks until machine is Idle; abort during wait fails closed with zero lines sent).
- **LBK-22:** Work position (`wpos`) derivation from `MPos` + `WCO`.
- **LBK-25:** Seed migration flips `transport.reset_on_open` to `false` on existing on-disk profile while preserving user edits (idempotent).

### Step-by-step results

| # | Step / Feature | Result | Captured evidence |
|---|---|---|---|
| 1 | `probe("COM9")` `$I` info collection (LBK-24) | **PASS** | `probe` returned in **2.349 s**: `ok true`, `healthy true`, `banner "Grbl 1.1h"`, `banner_source soft_reset`, `version "1.1h.20261006:"`, `producer "THMG LS WIFI V1.1"`, `options "VPH,63,512"`. `info` dict contains `MSG`, `PRODUCER`, `VER`, `OPT`. 53 settings captured. Evidence: `probe_info.json`. |
| 2 | `attach` + `home`; `get_status` `wpos = mpos - wco` | **FAIL** | `attach` (**1.615 s**) and `home` (**1.788 s**) succeeded; machine `Idle` at `mpos [0.0, 0.0, 0.0]`. However, `get_status` returned `"wpos": null` (both top-level and in `machine_status`). Raw GRBL status is `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` without a `WCO:` field. Because `$10=1` on T1 Pro and `_last_wco` initializes to `None`, `wpos` is never resolved. **Filed defect LBK-22-F1.** Evidence: `status_wpos.json`. |
| 3 | **LBK-22 Main Proof:** `frame` -> immediate `send` without polling | **PASS** | Job `20261224-022743-lbk22-idlegate-burn1`: 13 lines, bbox 22.5–32.5 mm. Called `frame()`, then immediately called `send()` without polling. `send()` blocked for **5.899 s** while head traced the frame in `Run` state. Once `Idle`, stream started and ran to completion: **`state done`**, **`lines_ok 13/13`**, **`end_state Idle`**, `duration_s 10.293`. Evidence: `job-burn1-frame-send-gate/result.json`, `evidence.log`. |
| 4 | **LBK-22 Abort-During-Wait Proof:** `frame` -> immediate `send` -> `abort` @ ~0.4s | **PASS** | Job `20261224-022802-lbk22-idlegate-burn2-abort`: Called `frame()`, `send()` immediately in thread, then issued `abort()` at t = 0.408s while frame was tracing. `send()` refused with **`code -32004`** (ERR_STATE), error: `"abort requested while waiting for machine Idle"`. Job remained **`state armed`**, **`lines_done 0`**. **ZERO** job lines written (no stream started). Audit log: 1 `abort` (`result ok`) + 1 `send` (`result denied:aborted`). Machine settled to `Idle`. Evidence: `job-burn2-abort-during-wait/`. |
| 5 | Normal-path sanity + mid-burn abort | **PASS** | Re-homed (**2.180 s**). Job `20261224-022805-lbk22-idlegate-burn3-normal`: frame -> send -> **`state done`**, **`lines_ok 13/13`**, **`end_state Idle`**, `duration_s 10.293`. Mid-burn abort job `20261224-022824-lbk22-idlegate-burn4-midburn-abo`: aborted at t = 2.01s -> **`state aborted`**, **`lines_ok 6/13`**, **`end_state Aborted`**, beam off (`fs [0.0, 0.0]`), machine `Idle`. Re-homed cleanly. Evidence: `job-burn3-normal-sanity/`, `job-burn4-midburn-abort/`. |
| 6 | LBK-25 seed migration: flip `reset_on_open` to false | **PASS** | `%LOCALAPPDATA%/laserbeakd/config/machines/hanboost-t1-pro.json` started with `reset_on_open: true`. Ran `laserbeakd seed` -> flipped to `reset_on_open: false`, other keys preserved. Ran `laserbeakd seed` second time -> `mtime_unchanged: true`, `content_unchanged: true` (idempotent, no rewrite). Evidence: `seed_migration_evidence.json`. |
| 7 | Final machine state, clean shutdown, audit chain | **PASS** | Final status: `state Idle`, `homed true`, `fs [0.0, 0.0]` (beam off), `mpos [0.0, 0.0, 0.0]`. Admin RPC `shutdown` returned `ok true` in **0.002 s**. Daemon pid 15268 exited in **0.676 s**; `daemon.json` removed (**0.0 s**). `verify_audit_chain` returned `(True, "ok")` with **268 records**. Post-exit raw serial query on COM9 returned `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` (beam off, port released). Evidence: `audit_verify.json`, `raw_serial_status.txt`. |

**Overall Verdict: PARTIAL PASS / GATED ON DEFECT.** 6 of 7 checks passed with real evidence captured on live Hanboost T1 Pro hardware on COM9:
1. LBK-24 verified live: `probe` captures `VER`, `PRODUCER`, and `OPT`.
2. LBK-22 Idle gating verified live: `send` blocks for 5.899 s during frame tracing before streaming, then completes 13/13.
3. LBK-22 abort-during-wait verified live: abort during Idle wait immediately refuses `send` (`denied:aborted`), sends 0 lines, and preserves armed job state.
4. LBK-25 seed migration verified live: flips `reset_on_open` to `false` and is idempotent on repeat runs.
5. **Defect LBK-22-F1:** `get_status` returns `"wpos": null` on real hardware because `$10=1` status reports omit `WCO:`, and `_last_wco` is initialized to `None`. Per Mantis gatekeeper rules, production code is not touched; defect report and root cause documented above for resolution by `cody`.

## Live T1 Pro Re-Verification — LBK-22 wpos Resolution ($G / $#) (fix/followups-22-50-24-25 @ dbe90ea)

**Date:** 2026-12-24 (03:00–03:02 local)  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/followups-22-50-24-25` (commit `dbe90ea`), clean tree  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM9)`, VID:PID `1A86:7523`, GRBL 1.1h vendor fork (`THMG LS WIFI V1.1`), 115200 baud, 55x55 mm bed  
**Evidence Folder:** [`docs/qa-live/20261224-030058-lbk22-wpos/`](qa-live/20261224-030058-lbk22-wpos/)

Verification of LBK-22-F1 remediation and D11-1 audit follow-up:
- **LBK-22-F1:** `get_status` now queries `$G` + `$#` once per attachment to resolve work coordinate offsets when `$10=1` omits `WCO:`. Verified live: `wpos` is now non-null (`[0.0, 0.0, 0.0]` at origin).
- **D11-1 Characterisation:** Controller answers `$G` in **7.70 ms** and `$#` in **27.93 ms**. First `get_status` poll after attach completes in **45.40 ms** (adding only 37.14 ms overhead over cached polls), with zero stream timeout stall and zero late-ok / ack-shift.
- **Smoke Burn:** 10×10 mm square (13 lines, S150, F300, 1 pass). Frame → immediate send waited **5.882 s** on the Idle gate, then streamed to completion: `lines_ok: 13/13`, `end_state: Idle`, `duration_s: 10.293`. Post-burn `wpos` remained consistent at `[0.0, 0.0, 0.0]`.
- **Shutdown & Audit:** Clean admin shutdown in **0.002 s**, daemon exited in **0.957 s**, COM9 released cleanly, audit chain verified with **296 records**.

### Step-by-step results

| # | Step / Feature | Result | Captured evidence |
|---|---|---|---|
| 1 | `probe` → `attach` → `home`; `get_status` `wpos` resolution (LBK-22-F1) | **PASS** | `probe("COM9")` in **2.339 s** (`ok: true`, `version: "1.1h.20261006:"`, `producer: "THMG LS WIFI V1.1"`). `attach` in **1.609 s**, `home` in **1.778 s**. `get_status` returned non-null **`wpos: [0.0, 0.0, 0.0]`** (both top-level and `machine_status.wpos`), matching `mpos: [0.0, 0.0, 0.0]`. Evidence: `status_wpos.json`. |
| 2 | D11-1: `$G` / `$#` timing and first-poll latency | **PASS** | Controller raw serial: `$G` answered in **7.70 ms** (`[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F300 S150]`), `$#` answered in **27.93 ms** (`[G54:0.000,0.000,0.000]`). In daemon, first `get_status` poll took **45.40 ms** vs **8.26 ms** cached poll (**37.14 ms** overhead). Zero stream timeout, zero late-ok / ack-shift. Evidence: `ghash_raw_replies.json`, `first_poll_timing.json`. |
| 3 | Smoke burn: frame → immediate send (Idle wait) → job completion | **PASS** | Job `20261224-030107-lbk22-wpos-burn1`: 13 lines, bbox 22.5–32.5 mm. Called `frame()`, then immediately called `send()`. `send()` blocked for **5.882 s** on Idle gate, then completed: **`state: done`**, **`lines_ok: 13/13`**, **`end_state: Idle`**, `duration_s: 10.293`. Post-burn `get_status`: **`wpos: [0.0, 0.0, 0.0]`**, `mpos: [0.0, 0.0, 0.0]`, beam off (`fs: [0.0, 0.0]`). Evidence: `result.json`, `evidence.log`, `status_wpos_after.json`. |
| 4 | Final cleanup: audit chain, shutdown, port release | **PASS** | `verify_audit_chain` returned `(True, "ok")` with **296 records**. Admin RPC `shutdown` in **0.002 s**. Daemon pid 40368 exited in **0.957 s**; `daemon.json` removed (0.0 s). Post-exit raw serial query on COM9: `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` (beam off, port released). Evidence: `audit_verify.json`. |

**Overall Verdict: PASSED.** Defect LBK-22-F1 is resolved on live hardware; `$G` / `$#` resolution is fast and robust; Idle-gate burn path completes cleanly.

## Live T1 Pro Re-Verification — LBK-53 Delta-13 Follow-Ups (fix/followups-51-53 @ e612f19)

**Date:** 2026-12-24 (03:58–03:59 local)  
**Tester:** Mantis (Lead QA Engineer)  
**Branch:** `fix/followups-51-53` (commit `e612f19`), clean tree  
**Hardware:** Hanboost T1 Pro — `USB-SERIAL CH340 (COM9)`, VID:PID `1A86:7523`, GRBL 1.1h vendor fork (`THMG LS WIFI V1.1`), 115200 baud, 55x55 mm bed  
**Evidence Folder:** [`docs/qa-live/20261224-035810-lbk53-delta13/`](qa-live/20261224-035810-lbk53-delta13/)

Live re-verification of delta-13 follow-up fixes (D12-1 drain latency, D12-4 post-abort status responsiveness):
- **D12-1 Drain Latency Elimination:** `_drain_stale_rx()` now checks `_rx_bytes_waiting()` (`in_waiting == 0`) and skips blocking `_read_line()` when the buffer is empty. Verified live: the 13-line fixture (10×10 mm square, S150, F300, 1 pass) completed in **10.293 s**, matching the main pre-regression baseline of **10.293 s** exactly (+0.000 s delta). The +1.3 s per-line drain latency regression is completely eliminated. `send()` Idle-gate wait time: **5.881 s** (baseline on main: 5.899 s).
- **D12-4 Post-Abort Status Responsiveness:** Aborted mid-frame-wait while `send()` was blocked on the Idle gate; `abort()` completed in **0.0518 s**; background `send()` refused fail-closed with `-32004`; the immediate NEXT `get_status` poll completed in **519.18 ms** (0.5192 s), responsive in milliseconds with zero ~1.25 s stall.
- **First-Poll Latency & Coordinate Source:** First `get_status` poll after attach completed in **46.00 ms** (including `$G` and `$#` query round-trips), vs cached poll in **7.90 ms** (**38.10 ms** resolution overhead). Zero stream timeout stall. `wpos: [0.0, 0.0, 0.0]` and `wpos_source: "offsets"` present at both top-level and `machine_status`.
- **Probe Info Collection:** `probe("COM9")` in **2.351 s** (`ok: true`, `healthy: true`) captured `VER`, `PRODUCER`, and `OPT` in `info`.
- **Seed Migration Idempotency:** `laserbeakd seed` run twice produced identical SHA256 and identical mtime (idempotent).
- **Re-Attach & Re-Send Proof:** Re-attached COM9 in **1.603 s**, homed, and burned a second 13-line job to completion (**13/13 ok**, `duration_s: 10.29`).
- **Shutdown & Port Release:** Admin RPC `shutdown` in **0.002 s**, daemon exited in **0.778 s**, `daemon.json` removed (0.0 s), audit chain verified with **337 records**, raw serial query `<Idle|MPos:0.000,0.000,0.000|FS:0,0>` confirmed COM9 released and beam off.

### Step-by-step results

| # | Step / Feature | Result | Captured evidence |
|---|---|---|---|
| 0 | Seed migration idempotency | **PASS** | `laserbeakd seed` run twice: rc=0, SHA256 `c08dbe8b...` unchanged, mtime `1798106128.97` unchanged. Evidence: `seed_migration_evidence.json`. |
| 1 | `probe("COM9")` `$I` collection (VER/PRODUCER/OPT) | **PASS** | `probe` returned in **2.351 s**: `ok true`, `healthy true`, `banner "Grbl 1.1h"`, `version "1.1h.20261006:"`, `producer "THMG LS WIFI V1.1"`, `options "VPH,63,512"`. `info` dict contains `MSG`, `PRODUCER`, `VER`, `OPT`. 53 settings captured. Evidence: `probe_info.json`. |
| 2 | `attach` → `get_status`: first-poll latency & wpos | **PASS** | `attach` in **1.616 s**. First `get_status` poll took **46.00 ms** vs **7.90 ms** cached poll (**38.10 ms** overhead). Top-level and `machine_status`: `wpos [0.0, 0.0, 0.0]`, `wpos_source "offsets"`. Zero stream timeout stall. Evidence: `first_poll_timing.json`, `status_wpos.json`. |
| 3 | Smoke burn: D12-1 drain latency verification | **PASS** | Job `20261224-035819-lbk53-burn1`: 13 lines, bbox 22.5–32.5 mm, S150, F300, 1 pass. `frame()` -> immediate `send()`. Blocked **5.881 s** on Idle gate (baseline: **5.899 s**). Streaming: **`state done`**, **`lines_ok 13/13`**, **`end_state Idle`**, `duration_s 10.293` (baseline: **10.293 s**, delta **+0.000 s**). Post-burn `wpos [0.0, 0.0, 0.0]`, `wpos_source "offsets"`. Evidence: `result.json`, `evidence.log`, `status_wpos_after.json`. |
| 4 | Abort responsiveness (D12-4 mid-frame-wait abort) | **PASS** | Job `20261224-035838-lbk53-abort-midframewait`: `frame()` called, `send()` blocked on Idle gate in thread, `abort()` at t = 0.4 s -> returned in **0.0518 s**. `send()` unblocked with `-32004` (`"abort requested while waiting for machine Idle"`). Next `get_status` poll answered in **519.18 ms** (0.5192 s), fast with no ~1.25 s stall. Machine re-homed cleanly in **2.492 s**. Evidence: `abort_timing.json`. |
| 5 | Re-attach cycle & re-send proof | **PASS** | `attach("COM9")` in **1.603 s** cleanly re-instantiated streamer. Re-homed. Job `20261224-035845-lbk53-burn2-post-reattach` streamed to completion: **`state done`**, **`lines_ok 13/13`**, `duration_s 10.29`. |
| 6 | Final cleanup: audit chain, shutdown, port release | **PASS** | `verify_audit_chain` returned `(True, "ok")` with **337 records**. Admin RPC `shutdown` in **0.002 s**. Daemon pid 25988 exited in **0.778 s**; `daemon.json` removed (0.0 s). Post-exit raw serial query on COM9: `<Idle\|MPos:0.000,0.000,0.000\|FS:0,0>` (beam off, port released). Evidence: `audit_verify.json`, `raw_serial_status.txt`. |

**Overall Verdict: PASSED.** All 7 checks passed with live hardware execution on COM9. D12-1 drain latency regression is verified fixed (10.293 s matching baseline), post-abort status is responsive (519 ms), coordinate resolution is prompt (46 ms) with `wpos_source` present, and re-attach restores clean streaming.



