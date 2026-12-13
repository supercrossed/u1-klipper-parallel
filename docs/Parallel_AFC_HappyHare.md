# AFC and Happy Hare

Klipper Parallel works next to
[AFC-Klipper-Add-On](https://github.com/ArmoredTurtle/AFC-Klipper-Add-On)
and [Happy Hare](https://github.com/moggieuk/Happy-Hare). **Install and
calibrate them first, and make sure that normal tool changes work.** Then
add Klipper Parallel.

| | Written for | Tested |
|---|---|---|
| AFC | `main`, December 2026 | the real AFC code in a simulated printer |
| Happy Hare | version 4 (4.2.0). Version 3 may work | a small stand-in, not the real code |

None of their files is replaced. Klipper Parallel borrows their motors while
it needs them.

## Who changes the tools?

Set it in `parallel/user/variables.cfg`:

```ini
[parallel_lanes]
tool_changes: framework
```

| | `framework` (start with this) | `parallel` |
|---|---|---|
| Tool change by | AFC / Happy Hare, as before | Klipper Parallel |
| During the print | the next filament moves up to the hub | the parked head is unloaded and loaded completely |
| What you gain | the way to the hub | the whole unload and load |
| Slicer script | without `--replace-t` | with `--replace-t` |
| Works with | AFC, Happy Hare | AFC only |

**How much time does it save?** The big gain needs `parallel` and filaments
that follow each other on different heads. If one MMU feeds only one head,
there is no parked head to preload, and only the way to the hub is saved.

## AFC

### 1. Install

* Flash the image with AFC (`U1_extended-afc-parallel_...`) and turn on
  *AFC-Klipper-Add-On* in the firmware settings page.
* Set AFC up with the
  [AFC guide for the U1](https://afcproject.dev/initial-startup/01-overview.html#snapmaker-u1)
  until `T0`, `T1` and so on work without Klipper Parallel.

### 2. AFC files to check (`config/AFC/`)

| File | Section | Check |
|---|---|---|
| `AFC_Hardware.cfg` | `[AFC_extruder e0]` ... `[AFC_extruder e3]` | one per head. Its name is used in the unit |
| | | if an MMU feeds this head instead of the U1 feeder: remove `custom_load_cmd`, `feed_module` and `feed_channel`, they are for the U1 feeder |
| `AFC_Turtle_1.cfg` | `[AFC_BoxTurtle Turtle_1]` | `extruder: e0`, the head this unit feeds. A second unit: `extruder: e1` |
| | `[AFC_stepper lane1]` | the lane names and `dist_hub` are needed below |
| | `[AFC_hub Turtle_1]` | `afc_bowden_length` is needed below |
| `AFC.cfg` | `[AFC]` | `default_material_temps`: used if the slicer sends no temperature |

Nothing else has to be changed. Lane numbers have to be different in every
unit: the second Box Turtle has `lane5` to `lane8`.

### 3. Klipper Parallel files

In `parallel.cfg` choose `lanes/u1-afc.cfg`. The example has two Box
Turtles: `Turtle_1` on head 0 (T0 to T3) and `Turtle_2` on head 1 (T4 to
T7). For every lane set:

```ini
[parallel_lane lane5]
head: extruder1                                # the head of this unit
tools: 4                                       # the same T number as in AFC
driver: afc
afc_lane: lane5                                # [AFC_stepper lane5]
staged_sensor: attr:AFC_hub Turtle_2:state     # [AFC_hub Turtle_2]
staged_distance: 200                           # dist_hub + about 50
staged_offset: -30                             # stop BEFORE the shared hub
load_distance: 1755                            # afc_bowden_length + 30
```

`staged_offset` has to be negative. All lanes of a unit go through one hub,
and a filament waiting in it would block the others.

Lane with its own tube to the head (`hub: direct`): leave out
`staged_sensor`, set `staged_offset: 0` and let it wait a bit before the
head.

### 4. Things to know

* AFC's `T0`, `T1`, ... stay AFC commands. Klipper Parallel swaps heads with
  the U1's own `PICK_EXTRUDER` commands and does not touch them.
* When Klipper Parallel loads a parked head, it tells AFC which lane is
  loaded there.
* Filament types and temperatures come from AFC if the slicer does not send
  them.
* Before you eject a spool with AFC, move its lane back:
  `PARALLEL_LANE_PARK LANE=lane5 WAIT=1`.
* Use either `PARALLEL_TOOL_CHANGE` or AFC's `T` commands in one print, not
  both.

## Happy Hare (experimental)

Happy Hare is made for current Klipper and Kalico. The Klipper of the U1 is
older, so it may need manual work before Happy Hare itself runs. There is no
firmware image with Happy Hare. Klipper Parallel does not change that.

### 1. Does my MMU work?

| Type | Examples | |
|---|---|---|
| One gear motor per gate (type B) | Box Turtle, QuattroBox, 3MS | yes |
| One gear motor and a selector (type A) | ERCF, Tradrack | no, the motor is needed by the gate that prints |

### 2. Happy Hare files to check (`config/mmu/`)

Names are for Happy Hare 4.

| File | Look for | Use it for |
|---|---|---|
| `mmu_hardware.cfg` | `[mmu_stepper <unit>_gear_0]`, `_gear_1`, ... | `lease_stepper` |
| | `mmu_exit_switch_pin_<n>` or `mmu_shared_exit_switch_pin` | `staged_sensor` |
| `mmu_parameters.cfg` | `gate_homing_endstop` | the sensor Happy Hare homes to, use the same one |
| | `gate_parking_distance` | helps with `staged_distance` |

Nothing has to be changed there.

### 3. Klipper Parallel files

In `parallel.cfg` choose `lanes/u1-happy-hare.cfg`, keep `tool_changes:
framework`, and set for every gate:

```ini
[parallel_lane gate1]
head: extruder
tools: 1
driver: happy_hare
hh_gate: 1
lease_stepper: mmu_stepper mmu0_gear_1
staged_sensor: switch:filament_switch_sensor mmu_shared_exit
staged_distance: 200
staged_offset: -20
```

| Sensor of your MMU | `staged_sensor` | `staged_offset` |
|---|---|---|
| one per gate | `switch:filament_switch_sensor mmu_exit_1` | positive, up to just before the place where the tubes join |
| one for all gates | `switch:filament_switch_sensor mmu_shared_exit` | negative |

With several units the shared sensor is called `<unit>:mmu_shared_exit`.

### 4. Things to know

* The selected gate is never moved, and nothing is moved while Happy Hare
  is busy.
* Filament types and temperatures come from the gate map if the slicer does
  not send them.
* Load `[parallel_preload]` after `[mmu_server]` in Moonraker.

## How AFC and Happy Hare know about the filament

A staged filament is closer to the head than they expect. Klipper Parallel
notes how far it went behind their reference sensor, and their next load
moves that much less. They still check their own sensors and stay in control
of the load.

This uses functions inside AFC and Happy Hare. If a new version changes
them, this part turns itself off and writes a line with `parallel_compat`
to `klippy.log`.
