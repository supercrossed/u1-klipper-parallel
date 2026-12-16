# AFC and Happy Hare

Klipper Parallel works next to
[AFC-Klipper-Add-On](https://github.com/ArmoredTurtle/AFC-Klipper-Add-On)
and [Happy Hare](https://github.com/moggieuk/Happy-Hare). **Install and
calibrate them first, and make sure that normal tool changes work.** Then
add Klipper Parallel.

| | Written for | Tested |
|---|---|---|
| AFC | `main`, December 2026 | unit tests with a stand-in for AFC. The real AFC code was loaded once by hand in Klipper batch mode, with no lane moves and no automated test |
| Happy Hare | version 4 (4.2.0). Version 3 may work | the real 4.2.0 code in a simulated printer, with an EMU |

Neither has run together with Klipper Parallel on a real printer yet.

None of their files is replaced. Klipper Parallel borrows their motors while
it needs them.

## Who does the tool changes?

Set it in `parallel/user/variables.cfg`:

```ini
[parallel_lanes]
tool_changes: parallel      # or: framework (the default)
```

| | `parallel` (the full preload) | `framework` |
|---|---|---|
| Tool change by | Klipper Parallel | AFC / Happy Hare, as before |
| During the print | the parked toolhead is unloaded and loaded completely | the next filament moves up to the hub |
| What you gain | the whole unload and load | the way to the hub, [little with AFC](#2-afc-files-to-check-configafc) |
| Use it if | filaments are on two or more toolheads, for example an MMU on one and single spools on the others | all filaments go through one toolhead, or for a first test |
| Slicer script | with `--replace-t` | without `--replace-t` |
| Machine G-code ([files](Parallel_Slicer.md#which-one-do-i-need)) | set A | AFC: set B, Happy Hare: set C |
| Works with | AFC, Happy Hare 4 | AFC, Happy Hare |

**How much time does it save?** The big gain needs `parallel` and filaments
that follow each other on different toolheads. If one MMU feeds only one
toolhead, there is no parked toolhead to preload, and only the way to the hub
is saved.

One MMU on one toolhead works well if **another toolhead prints in between**.
See
[One MMU on one toolhead](#one-mmu-on-one-toolhead-with-a-filament-cutter).

## AFC

### 1. Install

* Flash the image with AFC (`U1_extended-afc-parallel_...`). Turn on
  *Settings → Maintenance → Advanced Mode* on the printer and restart it. Open
  `http://<printer-ip>/firmware-config` and turn on *Enable
  AFC-Klipper-Add-On Plugin* under *Snapmaker Components*. Every new firmware
  image turns it off again.
* Set AFC up with the [AFC guide for the
  U1](https://afcproject.dev/initial-startup/01-overview.html#snapmaker-u1)
  until `T0`, `T1` and so on work without Klipper Parallel.

### 2. AFC files to check (`config/AFC/`)

| File | Section | Check |
|---|---|---|
| `AFC_Hardware.cfg` | `[AFC_extruder e0]` ... `[AFC_extruder e3]` | one per toolhead. Its name is used in the unit |
| | | if an MMU feeds this toolhead instead of the U1 feeder: remove `custom_load_cmd`, `feed_module` and `feed_channel`, they are for the U1 feeder |
| `AFC_Turtle_1.cfg` | `[AFC_BoxTurtle Turtle_1]` | `extruder: e0`, the toolhead this unit feeds. A second unit: `extruder: e1` |
| | `[AFC_stepper lane1]` | the lane names and `dist_hub` are needed below |
| | `[AFC_hub Turtle_1]` | `afc_bowden_length` is needed below |
| `AFC.cfg` | `[AFC]` | `default_material_temps`: used if the slicer sends no temperature |

Nothing else has to be changed. Lane numbers have to be different in every
unit: the second Box Turtle has `lane5` to `lane8`.

**`load_to_hub`:** AFC moves every new filament up to `hub_clear_move_dis`
(65 mm by default) before the hub and leaves it there (`load_to_hub: True`,
the default). Klipper Parallel starts from there and never pushes a lane into
a hub that another lane uses. It also means that `tool_changes: framework`
has only these few centimeters left to save. AFC's unload of the old lane is
never faster in this mode: that filament is in the toolhead that prints. The
big gain needs `tool_changes: parallel`.

An EMU has a virtual hub, see [AFC with an EMU](#afc-with-an-emu-virtual-hub).

### 3. Klipper Parallel files

In `parallel.cfg` choose `lanes/u1-afc.cfg`. The example has two Box
Turtles: `Turtle_1` on toolhead 0 (T0 to T3) and `Turtle_2` on toolhead 1 (T4 to
T7). For every lane set:

```ini
[parallel_lane lane5]
head: extruder1                                # the toolhead of this unit
tools: 4                                       # the same T number as in AFC
driver: afc
afc_lane: lane5                                # [AFC_stepper lane5]
gate_sensor: attr:AFC_stepper lane5:prep_state # AFC's prep sensor
staged_sensor: attr:AFC_hub Turtle_2:state     # [AFC_hub Turtle_2]
staged_distance: 200                           # dist_hub + 65 + some reserve
staged_offset: -30                             # stop BEFORE the shared hub
load_distance: 1755                            # afc_bowden_length + 30
```

`staged_offset` has to be negative. All lanes of a unit go through one hub,
and a filament waiting in it would block the others.

`gate_sensor` reports a lane that was pulled back too far. Without `accel`
a lane uses AFC's `long_moves_accel`.

Lane with its own tube to the toolhead (`hub: direct`): leave out
`staged_sensor`, set `staged_offset: 0` and let it wait a bit before the
toolhead. When it is parked, it stops on its load switch, where AFC expects
it.

### AFC with an EMU (virtual hub)

An EMU has no hub sensor. Its `[AFC_hub]` has `switch_pin: virtual`: the hub
counts as "full" while the load switch of **any** lane is pressed. So:

* Use `lanes/u1-afc-emu.cfg`. It has 5 lanes: `lane1` and `lane2` on
  toolhead 0, `lane3` to `lane5` on toolheads 1 to 3.
* Every lane uses its own load switch, never the hub:

  ```ini
  staged_sensor: attr:AFC_stepper lane1:raw_load_state
  gate_sensor: attr:AFC_stepper lane1:prep_state
  ```

  An `attr:AFC_hub` sensor on a virtual hub is replaced by the lane's load
  switch, with a message at the start.
* Set `tool_changes: parallel`. With `framework` nothing is staged on a
  virtual hub: a filament past its load switch makes the hub "full", and
  AFC's next tool change stops with "hub not clear".
* A lane is parked like AFC does it: `hub_clear_move_dis` (5 mm on the EMU)
  behind its load switch.
* Without `accel` the lanes use AFC's `long_moves_accel` (120 on the EMU).

### One AFC unit, single spools on the others

The example: `Turtle_1` on toolhead 0 with T0 to T3, one spool on each other
toolhead. Set `tool_changes: parallel`. In `lanes/u1-afc.cfg` replace `lane5`
to `lane8` by:

```ini
[parallel_lane spool1]
head: extruder1
tools: 4
driver: u1_feeder
feeder: left
channel: 0
initial_state: loaded

[parallel_lane spool2]
head: extruder2
tools: 5
driver: u1_feeder
feeder: right
channel: 0
initial_state: loaded

[parallel_lane spool3]
head: extruder3
tools: 6
driver: u1_feeder
feeder: right
channel: 1
initial_state: loaded
```

Every T number may be used only once. The spool on toolhead 1 is T4 here, not
T1, because the AFC unit already has T1. In OrcaSlicer these are 7 extruders:
1 to 4 are the AFC lanes, 5 to 7 the spools.

The unit is on another toolhead? Change `head:` of its lanes, and give the
free toolhead a spool block. The feeder of toolhead 0 is `left`, channel 1.

In `AFC_Hardware.cfg`, keep the U1 feeder lines for the toolheads with a
spool.

### 4. Things to know

* AFC's `T0`, `T1`, ... stay AFC commands. Klipper Parallel swaps toolheads with
  the U1's own `PICK_EXTRUDER` commands and does not touch them.
* When Klipper Parallel loads a parked toolhead, it tells AFC which lane is
  loaded there.
* Filament types and temperatures come from AFC if the slicer does not send
  them.
* Load and eject spools with AFC as always. Only during a pause: if
  `PARALLEL_STATUS` shows the lane as `staged`, move it back first with
  `PARALLEL_LANE_PARK LANE=lane5 WAIT=1`. At the end of a print this happens
  by itself.
* Use either `PARALLEL_TOOL_CHANGE` or AFC's `T` commands in one print, not
  both.
* AFC moves of a lane (`AFC_STEPPER_HOME`, lane commands) wait until a
  background move of that lane has ended.

### What AFC no longer does with `tool_changes: parallel`

AFC's `CHANGE_TOOL` is not used then. What it did and what does it now:

| AFC | Now |
|---|---|
| unload and load of the lane | Klipper Parallel, in the background on a parked toolhead |
| `AFC_POOP`, `AFC_KICK`, `AFC_BRUSH` (its `poop_cmd`, `kick_cmd`, `wipe_cmd`) | the purge of Klipper Parallel (`variable_purge` in `user/variables.cfg`), or your macros in `user/hooks.cfg` |
| tip forming or cut (`AFC_CUT`) | `_PARALLEL_USER_TIP` in `user/hooks.cfg`. Call `AFC_CUT` there |
| park the toolhead | the U1 toolhead swap |
| temperatures of the next and the old toolhead | `[parallel_material]` and the temperatures of the slicer |
| its prompts after an error | Klipper Parallel pauses the print with a message |

AFC still knows which lane is loaded in which toolhead, syncs the lane
motors, and loads, ejects and calibrates the lanes when you ask it.

## Happy Hare (experimental)

Happy Hare is made for current Klipper and Kalico. The Klipper of the U1 is
older. Happy Hare 4.2.0 starts with it, because Klipper Parallel supplies a
function that is missing there. There is no firmware image with Happy Hare,
you have to install it on the printer yourself.

Run `touch /oem/.debug` on the printer **before** you install it. Without it,
the U1 removes all changes to its system at the next restart. A firmware
update removes Happy Hare and this file: do both again.

### 1. Does my MMU work?

| Type | Examples | |
|---|---|---|
| One gear motor per gate (type B) | EMU, Box Turtle, QuattroBox, 3MS | yes |
| One gear motor and a selector (type A) | ERCF, Tradrack | no, the motor is needed by the gate that prints |

### 2. Happy Hare files to check (`config/mmu/`)

Names are for Happy Hare 4. "unit0" is the name of your unit. Happy Hare
writes two files for every unit.

| File | Look for | What to do |
|---|---|---|
| `base/mmu_hardware_unit0.cfg` | `extruder_name` in `[mmu_unit unit0]` | **change it** if the MMU is not on the first toolhead: `extruder1` for toolhead 1 |
| | `[mmu_stepper unit0_gear]`, `[mmu_stepper unit0_gear_1]`, ... | use the names for `lease_stepper`. The first one has no number |
| | `mmu_exit_switch_pin_<n>` or `mmu_shared_exit_switch_pin` | tells you which `staged_sensor` you have |
| `base/mmu_parameters_unit0.cfg` | `gate_homing_endstop` | the sensor Happy Hare homes to, use the same one |
| | `gate_parking_distance` | helps with `staged_distance` |
| `base/mmu_macro_vars.cfg` | `[gcode_macro _MMU_CUT_TIP_VARS]` | only with a cutter in the toolhead, see below |

### 3. Klipper Parallel files

Choose one layout in `parallel.cfg`:

| Layout | Use it if | `tool_changes` |
|---|---|---|
| `lanes/u1-happy-hare.cfg` | Happy Hare does the tool changes | `framework` |
| `lanes/u1-emu.cfg` | the MMU is on one toolhead, the other toolheads have one spool each | `parallel` |

Then set for every gate:

```ini
[parallel_lane gate1]
head: extruder1                                # the toolhead of the MMU
tools: 4                                       # T number in the slicer
driver: happy_hare
hh_gate: 1
lease_stepper: mmu_stepper unit0_gear_1
staged_sensor: switch:filament_switch_sensor mmu_exit_1
staged_distance: 30                            # rest position to sensor
staged_offset: 50                              # go on this far behind it
load_distance: 600                             # from there to the toolhead
```

| Sensor of your MMU | `staged_sensor` | `staged_offset` |
|---|---|---|
| one per gate | `switch:filament_switch_sensor mmu_exit_1` | positive, up to just before the place where the tubes join |
| one for all gates | `switch:filament_switch_sensor mmu_shared_exit` | negative |

With several units the shared sensor is called `<unit>:mmu_shared_exit`.

### 4. Things to know

* Happy Hare defines macros named `T0`, `T1`, ... The U1 has commands with the
  same names for its toolheads, and Klipper would not start. Klipper Parallel
  keeps both: `T1` is the lane that Happy Hare uses for T1, `T1 A0` is
  toolhead 1. The macros of the U1 use `T1 A0`.
* Nothing is moved while Happy Hare is busy. The gate that Happy Hare has
  selected is not moved as long as its filament is loaded.
* Filament types and temperatures come from the gate map if the slicer does
  not send them.
* With `tool_changes: parallel`:
  * Happy Hare is told after every change what is loaded
    (`MMU_RECOVER GATE=.. LOADED=..`). It can watch one gate, so it only
    watches the MMU while its toolhead prints.
  * Use `PARALLEL_TOOL_CHANGE` only. Happy Hare's `T` commands, `MMU_LOAD`
    and `MMU_UNLOAD` are for the time between prints. Klipper Parallel sees
    by itself what they loaded or unloaded.
  * Leave `MMU_START_SETUP`, `MMU_START_LOAD_INITIAL_TOOL` and `MMU_END`
    out of the machine G-code.

## One MMU on one toolhead, with a filament cutter

The example: toolhead 0 has one spool. Toolhead 1 has a 4 lane EMU with Happy
Hare, lanes 0 to 3 (Happy Hare calls them gates). The cutter in toolhead 1
only works while this toolhead is picked up.

```
toolhead 1 prints lane 0 (T1) → cut → park → toolhead 0 prints
    meanwhile: the EMU pulls lane 0 back, loads lane 1 into toolhead 1
toolhead 1 prints lane 1 (T4) ← only a toolhead swap
```

1. **Before toolhead 1 is parked, it cuts.** Klipper Parallel knows the order
   of all changes. It cuts only if toolhead 1 needs another lane next time.
2. **While toolhead 0 prints**, the old filament is pulled out cold and the next
   one is loaded.
3. **The next change is a toolhead swap** and a purge.

The cut itself is your macro. Klipper is not changed for it.

### Settings

1. `mmu_hardware_unit0.cfg`: `extruder_name: extruder1` in `[mmu_unit unit0]`
2. `parallel.cfg`: choose `lanes/u1-emu.cfg`, set the distances there
3. `user/variables.cfg`:

   ```ini
   [parallel_lanes]
   tool_changes: parallel

   [parallel_head extruder1]
   idle_unload: cut
   ```
4. `user/hooks.cfg`, the cut:

   ```ini
   [gcode_macro _PARALLEL_USER_TIP]
   description: Cut or shape the filament tip before it is pulled out
   gcode:
       {% if params.HEAD == "extruder1" %}
           _MMU_CUT_TIP
       {% endif %}
   ```

   `_MMU_CUT_TIP` is Happy Hare's cutter macro. Set the position of the
   cutter pin in `[gcode_macro _MMU_CUT_TIP_VARS]` first (`pin_loc_xy`,
   `pin_loc_compressed_xy`, `blade_pos`, `retract_length`) and test it with
   Happy Hare alone. Any other macro or plain `G1` moves work as well.
5. `unload_distance` in `user/materials.cfg`: from the place where the
   filament is after the cut, until it is out of the extruder gears. The EMU
   pulls it the rest of the way.
6. Slicer script **with** `--replace-t`, see
   [OrcaSlicer](Parallel_Slicer.md).

### The MMU is on another toolhead

The example has the MMU on toolhead 1. For toolhead 2, with single spools on
toolheads 0, 1 and 3, change:

| File | Change |
|---|---|
| `mmu_hardware_unit0.cfg` | `extruder_name: extruder2` |
| `lanes/u1-emu.cfg`, `gate0` to `gate3` | `head: extruder2`, and `tools: 2` in `gate0`. `gate1` to `gate3` keep T4, T5 and T6 |
| `lanes/u1-emu.cfg`, the spools | replace `[parallel_lane spool2]` by the block below |
| `user/variables.cfg` | `[parallel_head extruder2]` with `idle_unload: cut` |
| `user/hooks.cfg` | `params.HEAD == "extruder2"` |

```ini
[parallel_lane spool1]
head: extruder1
tools: 1
driver: u1_feeder
feeder: left
channel: 0
initial_state: loaded
```

The feeders of the other toolheads: toolhead 0 is `left`, channel 1. Toolhead
2 is `right`, channel 0. Toolhead 3 is `right`, channel 1.

### Test the cut

With the toolhead of the MMU picked up, the axes homed, and filament in it:

```gcode
M109 S220              ; a cutter macro also moves the extruder
PARALLEL_CUT           ; cuts now
PARALLEL_STATUS        ; shows "loaded=gate0 (cut)"
```

Then the whole chain with a print:
[Multicolour cube](Parallel_Test_Cube.md).

### What if it could not cut?

Without a plan, or with another order than planned, the parked toolhead still
holds an uncut filament. Then the new lane only waits before the toolhead. At
the change the printer picks up toolhead 1, cuts, and loads the lane there. This
takes longer, but nothing breaks. `PARALLEL_STATUS` counts it as "inline".

### Without a cutter

Keep `idle_unload: retract`. The parked toolhead heats up and pulls the filament
out hot.

### MMUs on several toolheads

Toolheads 1, 2 and 3 can each have their own MMU, with any number of lanes.
Example:

| Toolhead 0 | Toolhead 1 | Toolhead 2 | Toolhead 3 |
|---|---|---|---|
| prints from its spool | gets lane 3 | | |
| parked | prints | gets its lane 5 | |
| | cut, gets its next lane | prints | gets its next lane |

While one toolhead prints, all other toolheads get the lane that they need
next. The more the colours move from toolhead to toolhead, the more time there
is to preload.

With Happy Hare 4, set up one unit per toolhead:

| | Toolhead 1 | Toolhead 2 | Toolhead 3 |
|---|---|---|---|
| unit in `mmu_hardware_<unit>.cfg` | `unit0` | `unit1` | `unit2` |
| `extruder_name` | `extruder1` | `extruder2` | `extruder3` |
| `hh_gate`, for 4 lanes each | 0 to 3 | 4 to 7 | 8 to 11 |
| `lease_stepper` | `mmu_stepper unit0_gear`, `unit0_gear_1`, ... | `mmu_stepper unit1_gear`, `unit1_gear_1`, ... | `mmu_stepper unit2_gear`, ... |
| `staged_sensor: switch:filament_switch_sensor` | `mmu_exit_0` to `mmu_exit_3` | `mmu_exit_4` to `mmu_exit_7` | `mmu_exit_8` to `mmu_exit_11` |

The gate and sensor numbers go on from unit to unit, the numbers of the gear
motors start again. Start with `lanes/u1-emu.cfg`, remove the spools of
toolheads 2 and 3, and add one `[parallel_lane]` block per lane with a free T
number.

Set `idle_unload: cut` for every toolhead with a cutter, and change the `if` in
`_PARALLEL_USER_TIP`, so that it cuts on all of them:

```
{% if params.HEAD in ["extruder1", "extruder2", "extruder3"] %}
```

The U1 limits how many toolheads heat at the same time. If changes wait for
heat, increase `preheat_time`.

### The same with AFC

Choose `tool_changes: parallel` and `idle_unload: cut`, and call `AFC_CUT` in
`_PARALLEL_USER_TIP`, with the same `if` for the toolheads that have a cutter.

## How AFC and Happy Hare know about the filament

A staged filament is closer to the toolhead than they expect. Klipper Parallel
notes how far it went behind their reference sensor, and their next load
moves that much less. They still check their own sensors and stay in control
of the load.

This uses functions inside AFC and Happy Hare. If a new version changes
them, this part turns itself off and writes a line with `parallel_compat`
to `klippy.log`.
