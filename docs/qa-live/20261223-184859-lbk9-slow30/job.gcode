; laserbeakd from lbk9-square-10mm.svg
; machine hanboost-t1-pro | bed 55 x 55 mm | margin 0.5 mm
; artwork 10.00 x 10.00 mm | scale 1.0000 | mode vector
; preset qa-slow30 | power S300 of $1000 | feed F30 mm/min | passes 1
; WARNING: preset feed F30 mm/min is below the profile's min_feed_mm_per_min=60 mm/min; using F30 as requested (slower burn, more energy per mm)
G21
G90
M5
G0 X0.000 Y0.000
M3 S300
G0 X22.500 Y32.500
G1 F30
G1 X32.500 Y32.500
G1 X32.500 Y22.500
G1 X22.500 Y22.500
G1 X22.500 Y32.500
M5
G0 X0.000 Y0.000
