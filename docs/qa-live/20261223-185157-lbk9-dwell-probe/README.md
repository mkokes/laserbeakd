# QA fixture: G4 dwell reporting probe (not a burn)

Hand-written G-code (7 lines) to see whether a `G4` dwell with `M3 S150` can hold the trailing ok
long enough to exercise the LBK-32/36 in-wait watchdog inside the 1 mm safety envelope:
`G21, G90, M5, G0 X22.5 Y22.5, M3 S150, G4 P1.5, M5`.

The daemon's stream guard rejected the line before sending it (`! G4 P1.5`,
`guard violation: unrecognised or unsupported job line: 'G4 P1.5'`) and the watchdog intervention
path ran live: feed hold -> M5 -> soft reset, `end_state GuardViolation`, `homed false`, beam off.
Only G21/G90/M5/G0/M3 reached the board; no motion beyond the rapid to 22.5,22.5 and no burn
(spindle reported 0 in every sample).
