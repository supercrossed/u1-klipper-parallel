# Commands

`[ ]` marks optional parameters. `WAIT=1` lets the G-Code wait until the work
is done. Without it, the command returns at once.

## Move motors in the background

See [Move a motor mid-print](Parallel_Motion.md) for examples.

| Command | What it does |
|---|---|
| `MANUAL_STEPPER STEPPER=<name> BG=1 MOVE=<pos> [SPEED=] [ACCEL=] [AT=now\|lookahead] [DELAY=<s>] [WAIT=0]` | move a normal `[manual_stepper]` without stopping the print |
| `MANUAL_STEPPER STEPPER=<name> BG=1 STOP=1` | slow down and stop |
| `MANUAL_STEPPER STEPPER=<name> BG=1 SET_POSITION=<pos>` | set the position |
| `MANUAL_STEPPER STEPPER=<name> BG=1 ENABLE=0\|1` | motor off / on |
| `BG_STEPPER STEPPER=<name> DISTANCE=<mm> [SPEED=] [ACCEL=] [AT=now\|lookahead] [DELAY=<s>] [WAIT=0]` | move a `[background_stepper]` by a distance |
| `BG_STEPPER STEPPER=<name> MOVE=<pos> ...` | move it to a position |
| `BG_STEPPER STEPPER=<name> SEEK=<mm> SENSOR=<sensor> [TRIGGER=1] [OFFSET=] [SEEK_SPEED=] [WINDOW=] [MAX_OVERSHOOT=]` | move until the sensor switches, at most `SEEK` mm. The last `WINDOW` mm are slow, and there the motor passes the sensor by at most `MAX_OVERSHOOT` mm (default `seek_max_overshoot`) |
| `BG_STEPPER STEPPER=<name> STOP=1` | slow down and stop |
| `BG_STEPPER STEPPER=<name> SET_POSITION=<pos>` | set the position. Not while it is a G-Code axis or turns with an extruder |
| `BG_STEPPER STEPPER=<name> ENABLE=0\|1` | motor off / on |
| `BG_STEPPER STEPPER=<name> GCODE_AXIS=<letter> [LIMIT_VELOCITY=] [LIMIT_ACCEL=]` | follow print moves as an extra letter in `G1`. `GCODE_AXIS=` ends it and moves the rest of the way, if the print was too fast for the motor |
| `BG_STEPPER STEPPER=<name> SYNC_EXTRUDER=<extruder>` | turn together with an extruder. `SYNC_EXTRUDER=` ends it. **Stops the print for a moment** |
| `BG_STEPPER_WAIT STEPPER=<name> [TIMEOUT=]` | wait until this motor stands still |
| `BG_EXTRUDER_MOVE EXTRUDER=<name> DISTANCE=<mm> [SPEED=5] [ACCEL=500] [ALLOW_COLD=0] [WAIT=0]` | move the extruder of a parked toolhead |
| `PARALLEL_MOTION_STATUS` | state of every background motor. `holds=`: how often a seek waited for its motor, `jumps=`: how often the step generation jumped ahead. Both are normal |
| `QUERY_PARALLEL_SENSOR SENSOR=<name>` | state of a `[parallel_sensor]` |

## Change and preload filaments

| Command | What it does |
|---|---|
| `PARALLEL_TOOL_CHANGE T=<number> [PURGE_LENGTH=<mm>]` | change to this filament (lane and toolhead), see [How it works](Parallel_Operations.md#preloading-parallel_lanes). `PURGE_LENGTH`: purge this much of a new filament, instead of the value of the material. If the change fails, the U1 pauses the print and `RESUME` tries again. Other printers stop the print |
| `PARALLEL_PREPARE T=<number> [NOW=0] [WAIT=0] [TIMEOUT=]` | preload the lane of this T number. With `preload_lead_time` it waits for the right moment, `NOW=1` starts at once. If the plan needs another lane in this toolhead first, nothing happens, except with `NOW=1` or `WAIT=1`. Other name: `PRELOAD_TOOL` |
| `PARALLEL_SET_SEQUENCE SEQ=<0,4,1,...> [PREPARE=1]` | all tool changes of the print. The slicer script writes it |
| `PARALLEL_CUT` | cut the filament in the active toolhead now (runs `leave_gcode`). It has to be picked up. The toolhead can then be unloaded cold while it is parked. Normally this happens by itself, see `idle_unload: cut` |
| `PARALLEL_SYNC_MMU` | tell Happy Hare what is loaded (AFC is always told at once). The print end and cancel macros call it |
| `PARALLEL_WAIT [T=\|LANE=\|HEAD=] [TIMEOUT=] [ERROR=1]` | wait for one T number, lane or toolhead, or for all. `TIMEOUT` is for all of them together. A timeout is an error, with `ERROR=0` only a message |
| `PARALLEL_CANCEL` | stop all lanes and forget the plan |
| `PARALLEL_CANCEL PLAN=1` | only forget the plan, running work is finished |
| `PARALLEL_STATUS` | toolheads, lanes, T numbers, plan, number of fast changes. `(cut)` behind a lane: its filament is cut and can be pulled out cold. `(not in the gears yet)`: the preload ended too early, the next one or the tool change finishes it |

## Materials and temperatures

See [Materials](Parallel_Materials.md).

| Command | What it does |
|---|---|
| `PARALLEL_SET_MATERIAL T=<number> [MATERIAL=<type>] [TEMP=<°C>] [STANDBY=<°C>]` | tell which filament a T number is. The slicer script writes it |
| `PARALLEL_TOOL_ETA T=<number> ETA=<s>` | this filament is needed in about so many seconds. The slicer script writes it |
| `PARALLEL_PREHEAT T=<number> [TEMP=<°C>]` | heat the parked toolhead of this filament now |
| `PARALLEL_TUNE MATERIAL=<type> [<OPTION>=<value> ...]` | show or change the values of a material until the next restart |
| `PARALLEL_TEST_PREPARE T=<number> [MATERIAL=<type>] [TEMP=<°C>]` | macro: preload one filament and wait, for tuning. Not during a print, it would stop until the filament is loaded |

## Single lanes

| Command | What it does |
|---|---|
| `PARALLEL_LANE_STAGE LANE=<lane> [WAIT=0]` | bring the filament to the staging point |
| `PARALLEL_LANE_PARK LANE=<lane> [WAIT=0]` | bring it back. Also finishes an unload that was aborted, with the toolhead parked |
| `PARALLEL_UNSTAGE_ALL [WAIT=1]` | bring every staged lane back |
| `PARALLEL_HEAD_PREPARE HEAD=<toolhead> LANE=<lane> [WAIT=0]` | load this lane into a parked toolhead. On the U1, another toolhead has to be picked up: after `PARK_EXTRUDER` the last one still counts as active |
| `PARALLEL_LANE_SET LANE=<lane> STATE=<state> [TRAVEL=<mm>]` | tell where the filament is: `empty`, `parked`, `staged`, `loaded`, `error`. Nothing moves. `TRAVEL`: how far a staged filament is from its rest position |
| `PARALLEL_MAP T=<number> LANE=<lane>` | use another lane for a T number until the restart |
| `PARALLEL_MAP RESET=1` | back to the config |

## Values for macros and Moonraker

| Object | Values |
|---|---|
| `printer.parallel_lanes` | `lanes`, `heads`, `tools` (`material`, `temp`, `eta` per T number), `tool_map`, `current_tool`, `sequence`, `sequence_index`, `next_tools`, `changes_fast`, `changes_inline`, `ops_completed`, `ops_failed`, `last_error` |
| `printer["background_stepper <name>"]` | `position`, `velocity`, `target`, `busy`, `queued`, `last_result`, `locked`, `moves`, `retargets`, `gcode_axis`, `axis_carry`, `synced_extruder` |
| `printer["parallel_sensor <name>"]` | `triggered`, `changes` |
