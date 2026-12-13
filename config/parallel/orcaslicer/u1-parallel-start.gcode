SET_PRINT_AUTO_BED_LEVELING ENABLE=1
SET_TIME_LAPSE_CAMERA ENABLE=1
;===== Snapmaker U1, Klipper Parallel does the tool changes =====
; Machine start G-code. Based on the U1 profile of OrcaSlicer, 20260128.
; Use it with "tool_changes: parallel", also if the lanes belong to AFC or
; Happy Hare. The slicer script needs --replace-t.
PRINT_START
DEFECT_DETECTION_START
SET_PRINT_STATS_INFO TOTAL_LAYER={total_layer_count} CURRENT_LAYER=0
TIMELAPSE_START
M140 S{bed_temperature_initial_layer_single}
M104 T{initial_extruder} S140
M204 S10000

;===== top cover purifier =====
{if min_vitrification_temperature <= 50}
SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=42 ALARM_TEMP=48 FAN_SPEED=0.6 DELAY_OFF=0 ; strong cooling
{elsif min_vitrification_temperature <= 70}
SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=45 ALARM_TEMP=51 FAN_SPEED=0.6 DELAY_OFF=0 ; weak cooling
{else}
SET_PURIFIER_MODE MODE=3 DESIRE_TEMP=45 FAN_SPEED=0.6 DELAY_OFF=600 ; keep warm
{endif}

G28 X Y
DEFECT_DETECT_NOODLE_FIRST

;===== can every toolhead be picked up? =====
; Before the first tool change: the first preloads start behind it
SM_PRINT_CHECK_SWITCH_EXTRUDER

;===== toolheads with one spool on the U1's own feeder =====
; Remove the ; for every toolhead that has ONE spool and no MMU.
; Leave it for toolheads with an MMU or with several lanes.
;SM_PRINT_AUTO_FEED EXTRUDER=0
;SM_PRINT_FLOW_CALIBRATE EXTRUDER=0
;SM_PRINT_AUTO_FEED EXTRUDER=1
;SM_PRINT_FLOW_CALIBRATE EXTRUDER=1
;SM_PRINT_AUTO_FEED EXTRUDER=2
;SM_PRINT_FLOW_CALIBRATE EXTRUDER=2
;SM_PRINT_AUTO_FEED EXTRUDER=3
;SM_PRINT_FLOW_CALIBRATE EXTRUDER=3

;===== first filament =====
; Only this one. Klipper Parallel loads and purges the others later.
T{initial_extruder}
G90
DEFECT_DETECTION_DETECT_BED
M104 T{initial_extruder} S{nozzle_temperature[initial_extruder]}
M109 T{initial_extruder} S{nozzle_temperature[initial_extruder]}
SM_PRINT_PREEXTRUDE_FILAMENT INDEX={initial_extruder}
M104 T{initial_extruder} S{nozzle_temperature[initial_extruder] - 90}

;===== first Z homing =====
M106 S255
M106 P2 S0
MOVE_TO_DISCARD_FILAMENT_POSITION
M109 S{nozzle_temperature[initial_extruder] - 90}
ROUGHLY_CLEAN_NOZZLE_WITH_DISCARD
MOVE_TO_XY_IDLE_POSITION_EXTRUDER
M107
G28 Z I140 J140

;===== is the plate there? =====
DETECT_BED_PLATE

;===== clean the nozzle =====
M106 S255
G90
G0 Z5 F10000
MOVE_TO_DISCARD_FILAMENT_POSITION
M109 S{nozzle_temperature[initial_extruder] - 50}
ROUGHLY_CLEAN_NOZZLE
MOVE_TO_XY_IDLE_POSITION_EXTRUDER
FINELY_CLEAN_NOZZLE_STAGE_1
M104 S{nozzle_temperature[initial_extruder] - 90}
G0 Z5 F10000
MOVE_TO_DISCARD_FILAMENT_POSITION
ROUGHLY_CLEAN_NOZZLE
MOVE_TO_XY_IDLE_POSITION_EXTRUDER
FINELY_CLEAN_NOZZLE_STAGE_2

;===== exact Z homing and bed mesh =====
M106 S255
M109 S{nozzle_temperature[initial_extruder] - 90}
M190 S{bed_temperature_initial_layer_single}
M107 P2
G90
G0 Z5 F10000
WAIT_CHAMBER_TEMP TIMEOUT=180
M107

; The other toolheads may load their first filament now. Remove the ; in the
; next line if that disturbs the bed mesh.
;PARALLEL_WAIT
; ADAPTIVE=0 ADAPTIVE_MARGIN=0: OrcaSlicer has already calculated the area
{if curr_bed_type=="High Temp Plate"}
G28 Z Z_OFFSET -0.07
BED_MESH_CALIBRATE mesh_min={adaptive_bed_mesh_min[0]},{adaptive_bed_mesh_min[1]} mesh_max={adaptive_bed_mesh_max[0]},{adaptive_bed_mesh_max[1]} ALGORITHM=[bed_mesh_algo] PROBE_COUNT={bed_mesh_probe_count[0]},{bed_mesh_probe_count[1]} ADAPTIVE=0 ADAPTIVE_MARGIN=0 Z_OFFSET=-0.07
{else}
G28 Z
BED_MESH_CALIBRATE mesh_min={adaptive_bed_mesh_min[0]},{adaptive_bed_mesh_min[1]} mesh_max={adaptive_bed_mesh_max[0]},{adaptive_bed_mesh_max[1]} ALGORITHM=[bed_mesh_algo] PROBE_COUNT={bed_mesh_probe_count[0]},{bed_mesh_probe_count[1]} ADAPTIVE=0 ADAPTIVE_MARGIN=0
{endif}

;===== start line =====
G90
G1 Z1.5
G0 X85 Y1 Z2 F18000
M109 S{nozzle_temperature_initial_layer[initial_extruder]}
G1 Z0.2
M83
G1 X185 E15 F360
G1 Z1.5
G90
M106 S0

; ---- add your own start G-code here ----
