# 20261223-175718-lbk9-parked-head — LBK-27 beam-on/no-motion check (QA fixture)

Hand-written G-code fixture (not artwork) for the LBK-27 live check: park the head with the beam on
and confirm the in-wait beam-on/no-motion rule trips before the ok-timeout.

```
G21
G90
M5
G0 X22.5 Y22.5
M3 S150
G1 F0.001
G1 X23.5 Y22.5
M5
```

- Envelope: 1 mm move at x 22.5 → 23.5, y 22.5; S150 (15 % of `$30=1000`); frame traced beam-off first.
- Created directly in the data root (`jobs/<id>/job.gcode` + `result.json`) because `prepare_job`
  only accepts artwork; armed via `arm_job`, sent with a single-use send grant from the admin CLI.
- **Outcome:** the board clamped F0.001 → `FS:1.0,150` and the head crawled (~0.084 mm per 0.24 s)
  instead of staying parked, so the no-motion rule never saw a stationary head; the job was still
  waiting on the trailing `M5` at t=3.9 s when the CH340 USB device dropped off the bus and the
  stream worker ended the job `Error` (see `../diagnostics/reverify-589a780/hardware_disconnect.json`).
  No `preview.png` (fixture, not prepared artwork).
