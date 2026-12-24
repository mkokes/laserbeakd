# QA fixture: LBK-32/36 parked-head (beam-on / no-motion) check — re-run

Hand-written G-code (8 lines): `G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G1 F0.001, G1 X23.5 Y22.5, M5`
(1 mm, S150, F0.001). Written into the data-root jobs dir; framed beam-off, armed with `arm_job`,
minted and sent on COM8 on 2026-12-23 18:49:53. `prepare_job` only accepts artwork, so the fixture
is not produced by `prepare_job`; no production code, profile or `$$` setting was changed.

Result: the board clamped `F0.001` -> `FS:1.0,150`, the head crept 22.586 -> 23.495 mm at ~0.363 mm/s
and the trailing `M5` was acked at 4.403 s (in-wait 2.81 s) — the job completed 8/8 with `end_state Idle`.
No `laser_on_no_motion`, no watchdog: the 2.81 s wait is shorter than the LBK-36 5.0 s in-wait floor
(`max(watchdog_no_motion_s 2.0, IN_WAIT_NO_MOTION_FLOOR_S 5.0, stream_timeout 5.0)`). See
`../../qa-report.md` section "Live T1 Pro Smoke — delta-3 audit fixes (fix/delta2-audit @ d86ebf6)" and
`../diagnostics/reverify-d86ebf6/parked_head.json` / `lbk32_36_default_threshold_sim.json`.
