; LBK-9 QA fixture: LBK-27/32/36 beam-on / no-motion (in-wait ok-wait watchdog) check
; 1 mm G1 at F0.001 (practically stationary), S150, beam on via M3
G21
G90
M5
G0 X22.5 Y22.5
M3 S150
G1 F0.001
G1 X23.5 Y22.5
M5
