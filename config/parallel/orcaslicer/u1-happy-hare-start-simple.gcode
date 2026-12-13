SET_PRINT_AUTO_BED_LEVELING ENABLE=1
SET_TIME_LAPSE_CAMERA ENABLE=1
;===== Snapmaker U1, Happy Hare does the tool changes, simple =====
; Machine start G-code, short version. Homing, cleaning, bed mesh and the
; start line are in the macro START_PRINT_HAPPY_HARE in user/print_start.cfg.
; Use it with "tool_changes: framework" and the script without --replace-t.
PRINT_START

;===== Happy Hare: what the slicer knows =====
MMU_START_SETUP INITIAL_TOOL={initial_tool} TOTAL_TOOLCHANGES=!total_toolchanges! REFERENCED_TOOLS=!referenced_tools! TOOL_COLORS=!colors! TOOL_TEMPS=!temperatures! TOOL_MATERIALS=!materials! FILAMENT_NAMES=!filament_names! PURGE_VOLUMES=!purge_volumes!
MMU_START_CHECK

SET_PRINT_STATS_INFO TOTAL_LAYER={total_layer_count} CURRENT_LAYER=0
; Keep both lines, or OrcaSlicer adds its own heating and waiting
M140 S{bed_temperature_initial_layer_single}
M104 S0

;===== top cover purifier (the U1 reads these lines in the file) =====
{if min_vitrification_temperature <= 50}
SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=42 ALARM_TEMP=48 FAN_SPEED=0.6 DELAY_OFF=0 ; strong cooling
{elsif min_vitrification_temperature <= 70}
SET_PURIFIER_MODE MODE=1 DESIRE_TEMP=45 ALARM_TEMP=51 FAN_SPEED=0.6 DELAY_OFF=0 ; weak cooling
{else}
SET_PURIFIER_MODE MODE=3 DESIRE_TEMP=45 FAN_SPEED=0.6 DELAY_OFF=600 ; keep warm
{endif}

START_PRINT_HAPPY_HARE TOOL={initial_extruder} TEMP={nozzle_temperature[initial_extruder]} FIRST_TEMP={nozzle_temperature_initial_layer[initial_extruder]} BED_TEMP={bed_temperature_initial_layer_single} PLATE="{curr_bed_type}" MESH_MIN={adaptive_bed_mesh_min[0]},{adaptive_bed_mesh_min[1]} MESH_MAX={adaptive_bed_mesh_max[0]},{adaptive_bed_mesh_max[1]} PROBE_COUNT={bed_mesh_probe_count[0]},{bed_mesh_probe_count[1]} ALGORITHM=[bed_mesh_algo]
; The macro leaves it like this. The recovery after a power loss reads it here
G90
M83

; ---- add your own start G-code here ----
