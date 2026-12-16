# Config options

Every option, with its default. Sections can live in any included file.

## [parallel_motion]

The background motion engine. It is loaded automatically by the sections
below and has no options. It provides `BG_EXTRUDER_MOVE`,
`PARALLEL_MOTION_STATUS` and the `BG=1` parameter of every
`[manual_stepper]`.

## [background_stepper NAME]

An auxiliary stepper that never flushes the toolhead. It accepts all the
usual stepper pin options (`step_pin`, `dir_pin`, `enable_pin`,
`microsteps`, `rotation_distance`, `full_steps_per_rotation`, `gear_ratio`,
`step_pulse_duration`). TMC driver sections work as for any stepper
(`[tmc2209 background_stepper NAME]`). The driver phase is set to 0, not
read, so `endstop_phase` can not be used with it
([How it works](Parallel_Operations.md)).

| Option | Default | Description |
|---|---|---|
| `velocity` | 50 | default move speed (mm/s) |
| `accel` | 500 | default acceleration (mm/s²) |
| `seek_velocity` | 10 | default final approach speed of seeks |
| `seek_window` | 30 | default length of the slow approach (mm) |
| `seek_max_overshoot` | 10 | in the slow approach the motor never runs more than this far ahead of its real position, so it passes a sensor by at most this much (mm). It stops and waits if the step generation runs too far ahead. 0 = no limit |
| `gcode_axis` | – | register as a virtual G1 axis letter at startup |
| `axis_velocity_limit` | 30 | virtual axis speed limit (mm/s) |
| `axis_accel_limit` | 500 | virtual axis accel limit (mm/s²) |

## [parallel_sensor NAME]

Exactly one source:

| Option | Description |
|---|---|
| `pin` | MCU pin (`^PA1`, `!mmu:gpio20`) |
| `switch_sensor` | an existing filament sensor object, eg `filament_switch_sensor foo`, `filament_motion_sensor e0_filament`, Happy Hare `filament_switch_sensor mmu_exit_1` |
| `object_attr` | `<object name>:<attribute>` polled, eg `AFC_hub Turtle_1:state` |

| Option | Default | Description |
|---|---|---|
| `invert` | False | invert `switch_sensor` / `object_attr` |
| `poll_interval` | 0.010 | `object_attr` poll period (s) |

**Inline references.** Lane and toolhead options that take a sensor accept a
section name, or one of these:

* `switch:<object>` (filament sensor wrapper)
* `attr:<object>:<attribute>`
* prefix `!` to invert, eg `!my_sensor` or
  `!switch:filament_switch_sensor foo`

## [parallel_lanes]

| Option | Default | Description |
|---|---|---|
| `tool_changes` | framework | who does the tool changes of AFC and Happy Hare lanes: `framework` (AFC / Happy Hare, the lanes are only staged) or `parallel`. See [AFC and Happy Hare](Parallel_AFC_HappyHare.md) |
| `change_gcode` | `T{params.HEAD_INDEX} A0` | swaps the toolhead. The files in `config/parallel` use the `PICK_EXTRUDER` commands of the U1 instead, because AFC takes over the `T` commands |
| `arrival_gcode` | – | after a toolhead change |
| `leave_gcode` | – | before a toolhead with `idle_unload: cut` is parked, if its next use needs another lane. Cut the filament here. Needed for `cut` |
| `unload_gcode` | – | lane change on the same toolhead: unload the ACTIVE toolhead (tip form / cut / retract) |
| `load_gcode` | – | lane change on the same toolhead: after the new lane reached its filament sensor |
| `error_gcode` | – | runs (between print commands) when a background operation fails. Params: `OP`, `ERROR` |
| `auto_prepare` | True | after every change, preload the next lane of each toolhead from the sequence |
| `prepare_on_idle_heads` | True | False = never load or cut parked toolheads, only stage lanes |
| `stage_same_head` | True | pre-stage the next lane of the active toolhead |
| `wait_timeout` | 240 | max seconds a tool change waits for a preparation |
| `verbose` | False | show every step in the console. The files in `config/parallel` set it to True. Start and end of a preload, cuts, waiting and errors are always shown |
| `sync_framework` | True | tell AFC / Happy Hare which lane is loaded, if Klipper Parallel does the tool changes |
| `sync_u1_tool_map` | True | U1: `M104 T5` heats the toolhead that prints T5 |
| `state_file` | U1: a file in its config folder, others: not saved | file for the lane states, so they survive a restart. `none` = do not save. It also keeps the plan of the print (tool changes, materials). After a restart or power loss the next `PARALLEL_TOOL_CHANGE` of the same file uses it again |

**Parameters of the G-Code templates** (`change_gcode`, `arrival_gcode`,
`leave_gcode`, `unload_gcode`, `load_gcode`): `params.TOOL`, `HEAD`,
`HEAD_INDEX`, `EXTRUDER`, `LANE`, `OLD_LANE`, `NEW_LANE`, `MATERIAL`, `TEMP`,
`OLD_MATERIAL`, `OLD_TEMP`, `PURGE_TEMP`, `LOAD_TEMP`, `UNLOAD_TEMP`,
`UNLOAD_DISTANCE`, `GRIP_DISTANCE`, `PURGE_LENGTH`, `PURGE_SPEED`. They are
explained in [Materials](Parallel_Materials.md#your-own-g-code). `{rawparams}`
hands all of them on to a macro:

```ini
arrival_gcode:
    MY_ARRIVAL_MACRO {rawparams}
```

## [parallel_head NAME]

NAME is usually the extruder section name.

| Option | Default | Description |
|---|---|---|
| `extruder` | NAME | extruder section of this toolhead |
| `index` | from the name | toolhead index used by `change_gcode` (`extruder2` → 2) |
| `toolhead_sensor` | U1: `filament_motion_sensor e<index>_filament` | sensor before the extruder gears |
| `runout_sensor` | U1: same object | filament sensor object muted during background work on the parked toolhead |
| `idle_unload` | retract | how to empty a parked toolhead that holds another lane, see below |
| `idle_unload_temp` | 220 | heat to this before a `retract` unload (0 = cold) |
| `idle_unload_distance` | 60 | how far the extruder pulls the filament back (mm). It has to leave the gears. Lane on a U1 feeder: it has to leave the Y-merge |
| `idle_unload_speed` | 15 | retract speed (mm/s) |
| `idle_unload_tip_moves` | `-2:30, 1:10, -4:40` | `retract` only: shape the tip before the pull. A list of `mm:speed` (mm/s), negative = back. They count in `idle_unload_distance`. Empty = off |
| `idle_load_temp` | 0 | heat to this before the grip (0 = no heating) |
| `grip_distance` | 20 | lane + extruder combined push after the toolhead sensor |
| `grip_speed` | 5 | grip speed (mm/s) |
| `grip_requires_heat` | True | wait for `idle_load_temp` before the grip |
| `extruder_accel` | 500 | accel of background toolhead extruder moves |
| `temp_tolerance` | 5 | heater "reached" tolerance (°C) |
| `heat_timeout` | 300 | heater timeout (s) |

| `idle_unload` | Unloading a parked toolhead |
|---|---|
| `retract` | heat it, then pull the filament out with the extruder and the lane motor |
| `cut` | the toolhead has a cutter. It cuts **before** it is parked (`leave_gcode`), and is then unloaded cold. Without that cut, the new lane only waits before the toolhead, and the change is done when the toolhead is picked up |
| `none` | never unload it while it is parked. The change is done when the toolhead is picked up |

## [parallel_lane NAME]

| Option | Default | Description |
|---|---|---|
| `head` | required | `parallel_head` name |
| `tools` | – | T numbers of the slicer that this lane prints, comma separated |
| `driver` | stepper | `stepper`, `lease`, `afc`, `happy_hare`, `u1_feeder` |
| `material` | – | filament type, if neither the slicer nor AFC / Happy Hare tells it |
| `stage_only` | AFC, Happy Hare: set by `tool_changes`, others: False | only stage this lane, never load a toolhead with it |
| `speed` / `accel` | 60 / 600 | lane move speed / accel. AFC lanes without `accel`: AFC's `long_moves_accel` of the lane |
| `seek_speed` / `seek_window` | 10 / 40 | slow sensor approach |
| `load_seek_speed` | `seek_speed` | slow approach to the toolhead sensor |
| `seek_max_overshoot` | 10 | how far the lane may pass a sensor in the slow approach (mm). It stops and waits if the step generation runs too far ahead (U1 while printing, `G4`). 0 = no limit. Not used by lanes on a U1 feeder (`driver: u1_feeder`) |
| `seek_extra` | 60 | extra travel allowed past the nominal distance when seeking |
| `gate_sensor` | – | filament present at the lane gate |
| `staged_sensor` | – | sensor at the staging point (before the merge). AFC with a virtual hub (EMU): the lane's own load switch, `attr:AFC_stepper <lane>:raw_load_state` |
| `toolhead_sensor` | the toolhead's | another filament sensor than the one of the toolhead |
| `staged_distance` | 500 | rest position → staged (seek max or blind distance) |
| `staged_offset` | 0 | stop this far past (+) / before (−) the staged sensor |
| `load_distance` | 100 | staged → toolhead sensor |
| `toolhead_offset` | 0 | continue this far past the toolhead sensor |
| `park_extra` | 0 | extra retract when parking. Not used for an AFC lane on `hub: direct`: it stays on its load switch |
| `retries` / `retry_backoff` | 2 / 20 | staging retries and back-off distance |
| `sync_when_loaded` | False | sync a `stepper` lane to its toolhead extruder while that toolhead prints |
| `release_when_loaded` | True | motor off after loading, so the extruder can pull the filament freely |
| `initial_state` | parked | `empty` / `parked` / `staged` / `loaded` at startup, if no state was saved |
| `on_loaded_gcode` | – | runs (queued) when a background op loaded this lane into its toolhead. Params: `LANE`, `HEAD`, `EXTRUDER`, `STATE`, `AFC_LANE`, `HH_GATE` |
| `on_unloaded_gcode` | – | runs (queued) when a background op removed it from its toolhead |

Driver-specific options:

| Driver | Options |
|---|---|
| `stepper` | `stepper:` background_stepper name |
| `lease` | `lease_stepper:` any stepper name (force_move name, eg `manual_stepper x`, `extruder3`) |
| `afc` | `afc_lane:` (default NAME); `lease_stepper:` (default `AFC_stepper <afc_lane>`) |
| `happy_hare` | `hh_gate:` gate number; `lease_stepper:` eg `mmu_stepper unit0_gear_1` (gate 0: `unit0_gear`) |
| `u1_feeder` | `feeder:` `left`/`right`; `channel:` 0 (ch1) / 1 (ch2); `mm_per_second:` 30; `power:` 1.0 |

## [parallel_material NAME]

Values for one filament type. Every option is optional. Missing values come
from `[parallel_material default]`, then from the toolhead. What they do and
when to change them: [Materials](Parallel_Materials.md#options).

`aliases`, `print_temp`, `load_temp`, `unload_temp`, `standby_temp`,
`preheat_time`, `preload_lead_time`, `unload_distance`, `unload_speed`,
`grip_distance`, `grip_speed`, `purge_length`, `purge_speed`

## Moonraker: [parallel_preload]

| Option | Default | Description |
|---|---|---|
| `enable` | True | process every uploaded G-Code file |
| `options` | `--lookahead 1` | [options of the slicer script](Parallel_Slicer.md#all-options-of-the-script). A wrong option is an error when Moonraker starts |
| `timeout` | 900 | max seconds for one file. Moonraker's own limit of 20 s is too short for large files |

The order of `[parallel_preload]` and Happy Hare's `[mmu_server]` does not
matter.
