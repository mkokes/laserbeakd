# LBK-9 — Live T1 Pro smoke evidence (2026-12-23)

Durable copy of the artifacts produced by the live-hardware smoke pass of LBK-9 (Mantis) on a
Hanboost T1 Pro attached on `COM8` (`USB\VID_1A86&PID_7523`). The narrative, per-step verdicts
and defects are in [`../qa-report.md`](../qa-report.md), section "Live T1 Pro Smoke (LBK-9, live
hardware)".

| Path | What it is |
|---|---|
| `20261223-162843-lbk9-square-10mm/` | Burn job: 10 × 10 mm square **outline**, S150, F300, 1 pass, bbox 22.5–32.5 mm. Ended `Watchdog` (trailing `M5` ok-timeout) — see LBK-9-F2. |
| `20261223-162843-lbk9-abort-240seg/` | Abort job: the same 10 × 10 mm outline drawn as a 240-segment polygon (249 lines) so the stream was long enough to abort mid-flight (`abort` at 26/249). Ended `Aborted`, `errors []`. |
| `diagnostics/` | Raw evidence for the two probe/M5 findings plus the full RPC transcript and audit verification (below). |

**Re-verification pass (2026-12-23 17:00, HEAD `2d5ed8f`, fixes LBK-18..21):**

| Path | What it is |
|---|---|
| `20261223-170000-lbk9-square-10mm/` | Burn job, same outline/envelope: **13/13 ok**, `end_state Idle`, `duration_s 10.291`, no watchdog (LBK-9-F2 fixed). |
| `20261223-170006-lbk9-abort-240seg/` | Abort job (249 lines), aborted at 25/249: one abort marker + one feed-hold/soft-reset trail line, `lines_ok 25 == lines_done 25`, `errors []` (LBK-9-F3 fixed). Contains the replicate (2nd) abort run on the same job. |
| `diagnostics/reverify-2d5ed8f/` | `probe_default.json`/`probe_summary.json` (probe ok/healthy, `banner_source soft_reset`, timings, `diff {}`, but empty `version`/`producer` — LBK-9-F5), `abort-run1/` (first abort run's evidence/result), `run_log.json`, `audit-verify.json` (56 records, 28 new seq 29→56), `direct_status.json` (raw `?` after daemon exit), daemon stdout/stderr. |

The re-verification narrative is in [`../qa-report.md`](../qa-report.md), section "Live T1 Pro Smoke re-verification (LBK-9, LBK-18..21)".

**Delta-2 audit re-verification pass (2026-12-23 17:54–18:04, HEAD `589a780` on `fix/delta2-audit`, fixes LBK-26..31):**

| Path | What it is |
|---|---|
| `20261223-175602-lbk9-square-10mm/` | Burn job, same outline/envelope: **13/13 ok**, `end_state Idle`, `duration_s 10.293`, no watchdog; 35 in-wait `?` status updates (0.2 s) while the trailing `M5` wait ran 8.089 s. |
| `20261223-175718-lbk9-parked-head/` | LBK-27 QA fixture (hand-written G-code, 8 lines, S150, `G1 F0.001` 1 mm). The head crawled (~0.35 mm/s) instead of parking, the guard did not trip, and the CH340 dropped off the USB bus at 3.9 s → job `end_state Error`. See LBK-9-F6 / LBK-9-F7. |
| `diagnostics/reverify-589a780/` | `probe_fresh.json`, `probe_refusals.json` (denied:attached / denied:busy), `burn_timeline.json` (ack timeline + in-wait status samples), `parked_head.json`, `hardware_disconnect.json` + PnP/event/USB census, `shutdown_rpc.json`, `shutdown_http.json`, `audit-verify.json` (94 records, 38 new seq 57→94), `lbk26_28_checks.json`, `run_log.json`, daemon stdout/stderr (all stderr empty). |

Narrative: [`../qa-report.md`](../qa-report.md), section "Live T1 Pro Smoke — delta-2 audit fixes (fix/delta2-audit @ 589a780)".

**Delta-3 audit re-verification pass (2026-12-23 18:47–18:56, HEAD `d86ebf6` on `fix/delta2-audit`, fixes LBK-32..LBK-39):**

| Path | What it is |
|---|---|
| `20261223-184838-lbk9-square-10mm/` | Burn job, same outline/envelope: **13/13 ok**, `end_state Idle`, `duration_s 10.294`, no watchdog, `warnings []`; 35 in-wait `?` cache updates (0.2 s) during the 8.09 s trailing `M5` wait. |
| `20261223-184953-lbk9-parked-head/` | LBK-32/36 QA fixture (same 8 lines, S150, `G1 F0.001` 1 mm). The head crept at **0.363 mm/s**; the trailing `M5` was acked after **2.81 s** of in-wait, shorter than the LBK-36 **5.0 s** floor → job `done` 8/8, `end_state Idle`, **no `laser_on_no_motion`**. See LBK-9-F9 in the report. |
| `20261223-185157-lbk9-dwell-probe/` | QA probe (`G4 P1.5` after `M3 S150`): the daemon's stream guard rejected the line before sending and the watchdog intervention chain ran live — `! G4 P1.5`, `guard violation`, `feed hold -> M5 -> soft reset`, `end_state GuardViolation`, `homed false`, beam off. |
| `20261223-185241-lbk9-abort-240seg/` | Abort job (249 lines, same `job.gcode` as `20261223-170006-lbk9-abort-240seg`), aborted at 61/249: one `<` marker + one trail line, `lines_ok 61 == lines_done 61`, `errors []`, `end_state Aborted`; `abort` → `{aborted true, was_streaming true, delivered true}`. |
| `20261223-184859-lbk9-slow30/`, `20261223-184859-lbk9-lowfeed/` | LBK-34 **prepare-only** jobs: preset feed F30 (S300) / F1 honoured, `feed_below_min_feed` in preflight + preview, `warnings`, `; WARNING:` gcode header, `G1 F30` / `G1 F1`. Neither was armed or sent. |
| `diagnostics/reverify-d86ebf6/` | `probe_fresh.json`, `probe_gating.json` (baud `-32602` `denied:params`, attached + `\\.\COM8` / `//./COM8` / `\\.\com8` `-32003` `denied:attached`), `settings_diff.json` (`{}`), `burn_timeline.json` (ack timeline + in-wait samples), `parked_head.json` (creep 0.363 mm/s, in-wait 2.81 s), `dwell_probe.json`, `lbk32_36_default_threshold_sim.json` (in-process defaults: 1 mm → no trip; 4 mm → `Watchdog` at 5.511 s), `abort.json`, `lbk34_slow_preset.json`, `status_schema.json` (`link/serial_lost/serial_error/machine_status_stale`), `shutdown_rpc.json`, `final_serial.json` (raw `?` after exit), `audit-verify.json` (138 records, 44 new seq 95→138), `run_log.json`, `analysis.json`, daemon stdout/stderr (stderr empty). |

Narrative: [`../qa-report.md`](../qa-report.md), section "Live T1 Pro Smoke — delta-3 audit fixes (fix/delta2-audit @ d86ebf6)".

**Delta-5 follow-up re-verification pass (2026-12-23 21:39–21:41, HEAD `c33190b` on `fix/delta5-followups`, fixes LBK-40..LBK-48):**

| Path | What it is |
|---|---|
| `20261223-213911-lbk9-square-10mm/` | Burn A (regression): 10 × 10 mm square **outline**, S150, F300, 1 pass. **13/13 ok**, `end_state Idle`, `duration_s 10.288`, no watchdog, in-wait polls recorded. |
| `20261223-213930-lbk9-slow-s80-f30/` | Burn B (key slow path, LBK-43/45): 4 × 4 mm square outline, S80, F30 (0.5 mm/s), 1 pass. Perimeter 16 mm -> **33.964 s** burn with trailing `M5` ok withheld for the drain. **13/13 ok**, `end_state Idle`, `errors []`, **no `ok_timeout`**, **no `laser_on_no_motion`**, in-wait polls continuously recorded during the 34 s wait. |
| `20261223-214011-lbk9-mixed-feed/` | Burn C (D6-1 regression check live, LBK-46): mixed-feed fast then slow (G1 F300 10 mm = 2 s, then G1 F20 4 mm = 12 s), S80. **12/12 ok**, `end_state Idle`, `duration_s 14.800`, **no false trip** (the shape that false-tripped at `814d747` completes cleanly). |
| `20261223-214034-lbk9-raster-dither/` | Burn D (dense short-segment raster, LBK-45): 10 × 10 mm PNG dither at S80 F300. **72/72 ok**, `end_state Idle`, `duration_s 18.714`, **no false trip** from every-line extended wait, no `ok_timeout`. |
| `20261223-214101-lbk9-abort-240seg/` | Abort test (240-segment polygon, 249 lines): aborted mid-stream at 61/249: `lines_ok 61 == lines_done 61`, single `<` marker + single trail line, `end_state Aborted`, `abort` -> `{aborted true, was_streaming true, delivered true}`. |
| `diagnostics/reverify-c33190b/` | `probe_fresh.json` (COM9 ok/healthy, banner `Grbl 1.1h`, 53 settings, `diff {}`), `settings_diff.json`, `burn_a_timeline.json`, `burn_b_timeline.json` (34 s wait timeline + in-wait status updates), `burn_c_timeline.json` (FIFO yardstick advance proof), `burn_d_timeline.json` (dense short-segment ack timeline), `abort.json`, `shutdown_rpc.json` (read/machine refusals `-32001`, admin exit in 1.007 s), `final_serial.json` (post-exit raw `?` `<Idle|MPos:23.795,32.496,0.000|FS:0,0>` beam off, port released), `audit-verify.json` (202 records, valid chain), `run_log.json`, `summary.json`, daemon stdout/stderr (stderr 0 bytes). |

Narrative: [`../qa-report.md`](../qa-report.md), section "Live T1 Pro Smoke — delta-5 follow-up fixes (fix/delta5-followups @ c33190b)".

Each job folder holds `evidence.log` (every line written to GRBL with its `ok`/error and the
daemon's end-of-job record), `result.json` (prepare-time fields + runtime outcome), `preview.png`,
`job.gcode` and `input.svg`. `result.json gcode_sha256` equals the sha256 of the committed
`job.gcode` in both folders.

## diagnostics/

| File | Contents |
|---|---|
| `live_run_log.json` | Every RPC response, `get_job` snapshot, `get_status` poll and grant/mint CLI result from the run. |
| `probe_default.json`, `probe_settle02.json` | `probe` RPC results on COM8 (both `ok=false`, `error="no GRBL banner within timeout"`) — LBK-9-F1. |
| `raw_serial_probe.out` | Raw pyserial session: open behaviour, blank-line `ok`, `$I`, `$$`, `?`, banner after Ctrl-X, DTR/RTS toggle. Source of the `$I`/`$$` capture. |
| `settings_diff.json` | Live `$$` (53 numeric settings) diffed against the seeded profile's `grbl_settings` → `{}` (all 9 keys match). |
| `m5_sync_beam_off_test.out` | Control experiment, beam off (no `M3`, S stays 0): per-line `ok` latency for the same geometry incl. the trailing `M5` (0.004–0.006 s) — isolates LBK-9-F2 to GRBL's laser-mode planner sync. |
| `audit-verify.json` | `verify_audit_chain` result (`ok`, 28 records seq 1→28), last hash, `audit.jsonl` sha256, per-record action/actor list (tokens omitted). |

## How the run was driven

- Tool: `.venv/Scripts/python.exe -m laserbeakd serve` (loopback RPC, port 55414, admin port 55413).
- Agent side: `laserbeakd.rpc.DaemonClient` on one persistent connection per phase, so session ids
  were stable for `laserbeakd grant design|machine --session <id>` and
  `laserbeakd mint-grant send --job-id <job_id>` (human-only admin channel, run from the CLI).
- Power cap: `prepare_job` has no S/F override, so the QA-only material preset
  `config/materials/qa-lowpower.json` (`power_s 150`, `feed_mm_per_min 300`, `passes 1`) was added
  to the **data root** (`%LOCALAPPDATA%\laserbeakd`) and passed as `material_id`. No production
  code, machine profile or `$$` setting was changed (`set_profile` was deliberately not called).
- Not committed: `%LOCALAPPDATA%\laserbeakd\logs\audit.jsonl` itself (contains single-use grant
  tokens); its verification summary is in `diagnostics/audit-verify.json`.
