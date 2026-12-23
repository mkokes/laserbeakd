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
