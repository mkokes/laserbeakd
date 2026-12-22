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
| **4. Live T1 Pro Smoke** | **BLOCKED (Not Verified)** | Hardware absent: CH340 bridge (`VID 1A86 PID 7523`) disconnected (`Get-PnpDevice` Status Unknown; only Bluetooth COM ports present). |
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
