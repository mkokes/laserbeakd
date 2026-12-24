; laserbeakd from burn_b.svg
; machine hanboost-t1-pro | bed 55 x 55 mm | margin 0.5 mm
; artwork 4.00 x 4.00 mm | scale 1.0000 | mode vector
; preset qa-slow-s80 | power S80 of $1000 | feed F30 mm/min | passes 1
; WARNING: preset feed F30 mm/min is below the profile's min_feed_mm_per_min=60 mm/min; using F30 as requested (slower burn, more energy per mm)
G21
G90
M5
G0 X0.000 Y0.000
M3 S80
G0 X25.500 Y29.500
G1 F30
G1 X29.500 Y29.500
G1 X29.500 Y25.500
G1 X25.500 Y25.500
G1 X25.500 Y29.500
M5
G0 X0.000 Y0.000
