;===== Snapmaker U1, Klipper Parallel does the tool changes =====
; Change filament G-code. Based on the U1 profile of OrcaSlicer, 20260607.
; Without the waiting for the temperature (M109) and SM_PRINT_PREEXTRUDE_
; FILAMENT of the profile: preheating, waiting and purging is done by
; Klipper Parallel.
; Change Tool[previous_extruder] -> Tool[next_extruder] (layer [layer_num])

{
local move_z = 1.5;
local max_speed_toolchange = 350.0;
position[2] = position[2] + 2.0;
local speed_toolchange = max_speed_toolchange;

if travel_speed < max_speed_toolchange then
      speed_toolchange = travel_speed;
endif

if print_sequence == "by object" then

    if max_layer_z < ((max_print_height - z_offset) - 2) then
        move_z = z_offset + min(((max_layer_z - z_offset) + 2), max_print_height);
    endif

endif

"G91
G1 Z" + move_z + " F600
G90
";
"G1 F" + (speed_toolchange * 60) + "
";
"M400" + "
";
"T" + next_extruder + "
";
if filament_type[next_extruder] == "PVA" then
"SET_VELOCITY_LIMIT ACCEL=3000
";
else
endif
"G90
";
}
