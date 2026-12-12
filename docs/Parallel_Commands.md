# Klipper Parallel - G-Code commands

## Tool changes and preparation

| Command | Description |
|---|---|
| `PARALLEL_TOOL_CHANGE T=<n>` | change to slicer tool *n*. A prepared parked head means only `change_gcode` runs. If the head is still preparing, it waits. If nothing was prepared, the preparation runs inline. Same head, other lane: unload / park / load. |
| `PARALLEL_PREPARE T=<n> [WAIT=0] [TIMEOUT=]` | prepare tool *n* in the background: a full load of a parked head, or staging if the head is active. Alias: `PRELOAD_TOOL`. |
| `PARALLEL_SET_SEQUENCE SEQ=<t0,t1,...> [PREPARE=1]` | the whole tool plan of the print (inserted by the post-processor). With `auto_prepare`, it immediately prepares the next tools. |
| `PARALLEL_WAIT [T=\|LANE=\|HEAD=] [TIMEOUT=]` | wait for background lane/head operations. With no argument, waits for all of them. |
| `PARALLEL_HEAD_PREPARE HEAD=<head> LANE=<lane> [WAIT=0]` | explicitly load *lane* into parked *head* in the background |
| `PARALLEL_LANE_STAGE LANE=<lane> [WAIT=0]` | stage a lane (parked → staged) |
| `PARALLEL_LANE_PARK LANE=<lane> [WAIT=0]` | park a staged lane |
| `PARALLEL_UNSTAGE_ALL [WAIT=1]` | park every staged lane (print end) |
| `PARALLEL_CANCEL` | cancel every background lane operation and stop the lane motors |
| `PARALLEL_LANE_SET LANE=<lane> STATE=<state>` | fix bookkeeping (`empty`, `parked`, `staged`, `loaded`, `error`) |
| `PARALLEL_MAP T=<n> LANE=<lane>` / `PARALLEL_MAP RESET=1` | remap a slicer tool at runtime |
| `PARALLEL_STATUS` | heads, lanes, tool map, sequence, fast/inline counters |

## Background motion

| Command | Description |
|---|---|
| `BG_STEPPER STEPPER=<n> DISTANCE=<mm> [SPEED=] [ACCEL=] [AT=now\|lookahead] [DELAY=s] [WAIT=0]` | relative background move |
| `BG_STEPPER STEPPER=<n> MOVE=<pos> ...` | absolute background move |
| `BG_STEPPER STEPPER=<n> SEEK=<mm> SENSOR=<parallel_sensor> [TRIGGER=1] [OFFSET=] [SEEK_SPEED=] [WINDOW=] ...` | sensor-terminated background move (non-blocking, re-plans on trigger) |
| `BG_STEPPER STEPPER=<n> STOP=1` | decelerate to a stop |
| `BG_STEPPER STEPPER=<n> SET_POSITION=<pos>` | set the position (waits until idle, no toolhead flush) |
| `BG_STEPPER STEPPER=<n> ENABLE=0\|1` | driver enable at a safe future time (no flush) |
| `BG_STEPPER STEPPER=<n> GCODE_AXIS=<A..> [LIMIT_VELOCITY=] [LIMIT_ACCEL=]` | register as a virtual G1 axis. `GCODE_AXIS=` releases it. `G92 A<v>` sets the axis position. |
| `BG_STEPPER STEPPER=<n> SYNC_EXTRUDER=<extruder>` | sync to an extruder's motion (flushes, so use at a tool change). `SYNC_EXTRUDER=` unsyncs. |
| `BG_STEPPER_WAIT STEPPER=<n> [TIMEOUT=]` | wait for that stepper's background motion |
| `BG_EXTRUDER_MOVE EXTRUDER=<name> DISTANCE=<mm> [SPEED=5] [ACCEL=500] [ALLOW_COLD=0] [WAIT=0]` | stall-free move of a **parked** head's extruder (refuses the active one) |
| `PARALLEL_MOTION_STATUS` | engine backend, step generation time, every background mover |

## Sensors and coprocessors

| Command | Description |
|---|---|
| `QUERY_PARALLEL_SENSOR SENSOR=<name>` | sensor state |
| `LANE_COPRO NAME=<coprocessor> LINE="<raw line>"` | send a raw protocol line (serial) or script (klippy_uds) |

## Status objects (macros, Moonraker, UIs)

* `printer.parallel_lanes`: `lanes{name: {state, error, head, tools,
  driver, busy, op, phase, staged_travel, gate, staged_sensor}}`, `heads{name:
  {extruder, index, loaded_lane, active, busy, op, phase,
  toolhead_sensor}}`, `tool_map`, `current_tool`, `sequence`,
  `sequence_index`, `next_tools`, `changes_fast`, `changes_inline`,
  `ops_completed`, `ops_failed`, `last_error`
* `printer["background_stepper <n>"]`: `position`, `velocity`, `target`,
  `busy`, `queued`, `last_result`, `locked`, `moves`, `retargets`,
  `gcode_axis`, `axis_carry`, `synced_extruder`
* `printer["parallel_sensor <n>"]`: `triggered`, `changes`
* `printer["lane_coprocessor <n>"]`: `connected`, `version`, `channels`,
  `transport`, `positions`
