# OrcaSlicer settings and machine G-code

The printer can only preload a lane if it knows what comes next. A script
reads the finished G-Code file and adds the order of the filaments, filament
types, temperatures and the time to the next change.

You change three things:

1. [turn on the script](#1-turn-on-the-script)
2. [the machine G-code](#2-machine-g-code)
3. [a few settings](#3-other-settings)

The same applies to Snapmaker Orca.

## 1. Turn on the script

Choose **one** way, not both.

### A) On the printer (recommended for the U1)

Nothing to install on your PC. Create the file
`extended/moonraker/parallel_preload.cfg` in Fluidd or Mainsail:

```ini
[parallel_preload]
options: --replace-t --lookahead 2 --printer-cfg /home/lava/printer_data/config/extended/klipper/parallel/lanes/u1-steppers.cfg
```

Write the name of your own lane layout at the end. The script then knows
which lanes share a toolhead.

Restart Moonraker. Every uploaded file is processed before it can be
printed, also with "Upload and print". A very large file (100 MB) can take a
few minutes. Happy Hare's own processing still runs after it.

### B) On your PC (every other printer)

Needs Python 3 and the file `scripts/parallel_preload.py`. In OrcaSlicer
open *Process → Others → Post-processing Scripts* and enter:

```
Windows:  "C:\Python312\python.exe" "C:\path\to\parallel_preload.py" --replace-t --lookahead 2;
Linux:    /usr/bin/python3 "/path/to/parallel_preload.py" --replace-t --lookahead 2;
```

### `--replace-t`: yes or no?

| Who does the tool changes | Use |
|---|---|
| Klipper Parallel, set A in [step 2](#which-one-do-i-need) (own lane motors, U1 feeders, AFC or Happy Hare with `tool_changes: parallel`) | `--replace-t` |
| AFC or Happy Hare, set B or C (`tool_changes: framework`) | leave it out |

## 2. Machine G-code

*Printer settings (pencil next to the printer) → Machine G-code*. Save it as
a printer profile of your own.

### Which one do I need?

You need **one** set: A, B or C. Never mix them. One set is for the whole
printer, with all its toolheads, also if only one toolhead has an MMU.

| Your Snapmaker U1 | Set |
|---|---|
| One MMU (EMU, Box Turtle, ...) on one toolhead, single spools on the others | **A** |
| MMUs on several toolheads, filaments are preloaded while another toolhead prints | **A** |
| Own lane motors, or the feeders of the U1 | **A** |
| AFC changes the filaments by itself, Klipper Parallel only moves the next one closer | B |
| Happy Hare changes the filaments by itself, Klipper Parallel only moves the next one closer | C |

Set A is the full preload. The MMU still belongs to Happy Hare or AFC, but
Klipper Parallel decides when a toolhead or a lane is changed. B and C are
for the first tests, or if all your filaments go through one toolhead.

**Every other printer:** see
[the general version](#the-general-version-for-every-other-printer).

### The files for the U1

Take one column. Delete what is in the field in OrcaSlicer and paste the
whole file. The files are also on the printer, in `parallel/orcaslicer/`.

| | A: Klipper Parallel | B: AFC | C: Happy Hare |
|---|---|---|---|
| `tool_changes` in `user/variables.cfg` | `parallel` (has no effect on own lane motors and U1 feeders) | `framework` | `framework` |
| Script (step 1) | with `--replace-t` | without `--replace-t` | without `--replace-t` |
| Machine start G-code, **standard** | [u1-parallel-start](../config/parallel/orcaslicer/u1-parallel-start.gcode) | [u1-afc-start](../config/parallel/orcaslicer/u1-afc-start.gcode) | [u1-happy-hare-start](../config/parallel/orcaslicer/u1-happy-hare-start.gcode) |
| or **simple** | [u1-parallel-start-simple](../config/parallel/orcaslicer/u1-parallel-start-simple.gcode) | [u1-afc-start-simple](../config/parallel/orcaslicer/u1-afc-start-simple.gcode) | [u1-happy-hare-start-simple](../config/parallel/orcaslicer/u1-happy-hare-start-simple.gcode) |
| Change filament G-code | [u1-parallel-change](../config/parallel/orcaslicer/u1-parallel-change.gcode) | [afc-change](../config/parallel/orcaslicer/afc-change.gcode) | [happy-hare-change](../config/parallel/orcaslicer/happy-hare-change.gcode) |
| Machine end G-code | keep the standard | keep the standard | `MMU_END` in front of the standard |
| After layer change | keep the standard | keep the standard | add `MMU_UPDATE_HEIGHT` |
| Pause, before layer change | keep the standard | keep the standard | keep the standard |

`afc-change` and `happy-hare-change` are the unchanged default lines of the
[AFC](https://www.afcproject.dev/installation/slicer-setup.html) and
[Happy Hare](https://moggieuk.github.io/Happy-Hare-Doc/Slicer-Setup/) guides.
The start files are the U1 profile plus the start lines of those guides.
`u1-parallel-change` is the change G-code of the U1 profile, without the
parts that Klipper Parallel does itself.

### Standard or simple start G-code?

Take **one** of the two. The printer does the same with both.

| | Standard | Simple |
|---|---|---|
| In OrcaSlicer | about 120 lines, like the U1 profile from Snapmaker | about 30 lines, one of them calls a macro |
| Homing, nozzle cleaning, bed mesh, start line | in OrcaSlicer | in `user/print_start.cfg` on the printer |
| You want to change something | in OrcaSlicer, then slice again | on the printer, then restart Klipper |
| *Cancel* during the start | works after the current command | works after the whole start. Use the emergency stop if something is wrong |

The standard one is long because Snapmaker's `PRINT_START` macro only resets
a few values. Everything else is in the slicer profile.

The simple one needs this line in `parallel.cfg` (new installations have it):

```ini
[include parallel/user/print_start.cfg]
```

| Set | Macro in `user/print_start.cfg` | Settings in `_START_PRINT_VARS` |
|---|---|---|
| A | `START_PRINT_PARALLEL` | `variable_spool_toolheads`, `variable_wait_before_mesh` |
| B | `START_PRINT_AFC` | none |
| C | `START_PRINT_HAPPY_HARE` | `variable_mmu_pick` |

Do not remove the other lines of the simple file. The U1 reads `PRINT_START`,
`SET_PURIFIER_MODE`, `G90` and `M83` directly from the print file to continue
after a power loss. That recovery is **not tested** with Klipper Parallel,
with neither of the two.

### What else to know about the files

"Keep the standard" means: do not change what the U1 profile has there.

With set A, do not add the `MMU_...` start and end macros of Happy Hare.

The *Change filament G-code* runs at **every** change, for single spools and
for MMU lanes. It only says which filament is next. Klipper Parallel knows
from your lane layout if that is a toolhead swap or a lane change.

### Example: EMU on toolhead 2, single spools on toolheads 0, 1 and 3

| Where | What to set |
|---|---|
| OrcaSlicer, machine G-code | set **A**: `u1-parallel-start` (or `u1-parallel-start-simple`) and `u1-parallel-change`, nothing else |
| Standard start G-code | remove the `;` in front of the two lines for `EXTRUDER=0`, `EXTRUDER=1` and `EXTRUDER=3` |
| or simple start G-code | `variable_spool_toolheads: [0, 1, 3]` in `user/print_start.cfg` |
| OrcaSlicer, number of extruders | 7 |
| Script | `--replace-t --lookahead 2 --printer-cfg .../lanes/u1-emu.cfg` |
| Printer config | `lanes/u1-emu.cfg`, changed for [toolhead 2](Parallel_AFC_HappyHare.md#the-mmu-is-on-another-toolhead) |

| Filament in OrcaSlicer | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
|---|---|---|---|---|---|---|---|
| T number | T0 | T1 | T2 | T3 | T4 | T5 | T6 |
| Toolhead | 0 | 1 | **2** | 3 | **2** | **2** | **2** |
| Filament from | spool | spool | EMU lane 0 | spool | EMU lane 1 | EMU lane 2 | EMU lane 3 |

### What is different from the standard U1 profile

Snapmaker's own start G-code feeds, calibrates and primes every toolhead
before the print. With an MMU this would load and unload filament for minutes,
or use the wrong feeder.

| Part of the profile | A: Klipper Parallel | B: AFC | C: Happy Hare |
|---|---|---|---|
| `SM_PRINT_AUTO_FEED`, `SM_PRINT_FLOW_CALIBRATE` for every toolhead | off. Turn it on for toolheads with one spool, see below | off | off |
| `M104 S0` for every toolhead | removed, it would turn off the heat of a preload | removed | removed |
| Test that picks up every used toolhead | earlier, before the first filament | kept | removed |
| First filament | `T` once, not three times | `T` once | `MMU_START_LOAD_INITIAL_TOOL` |
| Homing at the start | X Y | X Y Z, AFC needs it | X Y |
| Nozzle cleaning, plate check, bed mesh, start line | same | same | same |
| Change filament | no waiting (`M109`) before the swap and no `SM_PRINT_PREEXTRUDE_FILAMENT`. The macros heat and purge | one line from the AFC guide | one line from the Happy Hare guide |

**Toolheads with one spool on the U1's own feeder.** In `u1-parallel-start`
remove the `;` in front of the two lines of that toolhead. For the spool on
toolhead 0:

```gcode
SM_PRINT_AUTO_FEED EXTRUDER=0
SM_PRINT_FLOW_CALIBRATE EXTRUDER=0
```

Leave the `;` for toolheads with an MMU or with more than one lane. The
calibration only runs if it is turned on for that toolhead, see [Settings of
the U1](Parallel_U1_Setup.md#7-settings-of-the-u1).

With `u1-parallel-start-simple` write the toolheads into
`user/print_start.cfg` instead: `variable_spool_toolheads: [0]`.

**Set C, with Happy Hare on another toolhead than toolhead 0:** change `PICK_EXTRUDER` in
the start G-code, for example to `PICK_EXTRUDER1` for toolhead 1. With the
simple start G-code it is `variable_mmu_pick` in `user/print_start.cfg`.

### The general version, for every other printer

Take your own G-code and add the lines from here. Lines that start with
`; ----` are the places for your own commands.

**A: Klipper Parallel does the tool changes**

Machine start G-code:

```gcode
_PRINT_START_PARALLEL
; ---- add your start G-code macro here, for example: ----
PRINT_START EXTRUDER={nozzle_temperature_initial_layer[initial_tool]} BED=[bed_temperature_initial_layer_single] TOOL={initial_tool}
; ---- only the first filament, the others are loaded later ----
T{initial_tool}
; ---- add your purge line here ----
```

Change filament G-code:

```gcode
; ---- add your own lines before the change here ----
T[next_extruder]
; ---- add your own lines after the change here ----
```

Machine end G-code:

```gcode
_PRINT_END_PARALLEL
; ---- add your end G-code macro here, for example: ----
PRINT_END
```

If a lane still moves, `_PRINT_END_PARALLEL` first lifts the nozzle 5 mm and
retracts 2 mm. Then it waits for the lane, at most 2 minutes. A lane that
still moves after that is not parked.

Also put `_CANCEL_PRINT_PARALLEL` into your `CANCEL_PRINT` macro.

**B: AFC does the tool changes**

Machine start G-code:

```gcode
_PRINT_START_PARALLEL
M104 S0 ; OrcaSlicer does not add its own waiting
M140 S0
; ---- add your start G-code macro here. It loads TOOL with AFC: ----
PRINT_START EXTRUDER=[nozzle_temperature_initial_layer] BED=[bed_temperature_initial_layer_single] TOOL={initial_tool}
```

Change filament G-code:

```gcode
T[next_extruder] PURGE_LENGTH=[flush_length]
; FLUSH_START
; EXTERNAL_PURGE {flush_length}
; FLUSH_END
```

Machine end G-code: as above.

**C: Happy Hare does the tool changes**

Machine start G-code:

```gcode
_PRINT_START_PARALLEL
MMU_START_SETUP INITIAL_TOOL={initial_tool} TOTAL_TOOLCHANGES=!total_toolchanges! REFERENCED_TOOLS=!referenced_tools! TOOL_COLORS=!colors! TOOL_TEMPS=!temperatures! TOOL_MATERIALS=!materials! FILAMENT_NAMES=!filament_names! PURGE_VOLUMES=!purge_volumes!
MMU_START_CHECK
; ---- add your start G-code macro here. It must not need filament: ----
PRINT_START EXTRUDER={nozzle_temperature_initial_layer[initial_tool]} BED=[bed_temperature_initial_layer_single]
MMU_START_LOAD_INITIAL_TOOL
; ---- add your purge line here ----
SET_PRINT_STATS_INFO TOTAL_LAYER={total_layer_count}
```

Change filament G-code:

```gcode
T[next_extruder] SLICER_RETRACTION={old_retract_length} SLICER_FW_RETRACTION={use_firmware_retraction}
```

After layer change G-code:

```gcode
MMU_UPDATE_HEIGHT
SET_PRINT_STATS_INFO CURRENT_LAYER={layer_num}
```

Machine end G-code:

```gcode
_PRINT_END_PARALLEL
MMU_END
; ---- add your end G-code macro here, for example: ----
PRINT_END
```

These lines are from the [AFC slicer
guide](https://www.afcproject.dev/installation/slicer-setup.html) and the
[Happy Hare slicer
guide](https://moggieuk.github.io/Happy-Hare-Doc/Slicer-Setup/). If they
change there, use theirs and keep `_PRINT_START_PARALLEL` and
`_PRINT_END_PARALLEL`.

### Machine end G-code on the U1

Your end G-code macro belongs here. On the U1 it is `PRINT_END`, and the
standard profile already has it. The extended firmware calls
`_PRINT_START_PARALLEL`, `_PRINT_END_PARALLEL` and `_CANCEL_PRINT_PARALLEL` by
itself, so you do not add them on the U1.

You want to run something of your own at the end? Add it in front of
`PRINT_END`: that macro turns off the heaters and motors.

### What the script adds

You do not have to write anything about filaments. The script inserts it:

```gcode
PARALLEL_SET_SEQUENCE SEQ=0,4,0,1 PREPARE=0
PARALLEL_SET_MATERIAL T=0 MATERIAL=PLA TEMP=220
PARALLEL_SET_MATERIAL T=4 MATERIAL=PETG TEMP=245
```

If you do not want to use the script's values, add `--no-materials` and
write these `PARALLEL_SET_MATERIAL` lines at the **top** of the start
G-code yourself:

```gcode
{if is_extruder_used[0]}PARALLEL_SET_MATERIAL T=0 MATERIAL="[filament_type[0]]" TEMP={first_layer_temperature[0]}{endif}
{if is_extruder_used[1]}PARALLEL_SET_MATERIAL T=1 MATERIAL="[filament_type[1]]" TEMP={first_layer_temperature[1]}{endif}
```

The script looks for lines that start with `T4`. It also understands
`T4 PURGE_LENGTH=...`. `T1 A0` is a command of the U1 for a toolhead, it is not
changed.

## 3. Other settings

| Where | Setting | Value |
|---|---|---|
| Printer → Extruders | number of extruders | one per lane, for example 8 |
| Printer → Extruders | nozzle and limits of extruders 5 to 8 | same as 1 to 4 |
| Printer → Multimaterial | Single extruder multi material | off |
| Process → Multimaterial | Prime tower | on |
| Process → Multimaterial | Ooze prevention | off, see below |
| Printer → Extruder | Retraction when switching material: length and extra length on restart | 0 for every lane that shares its toolhead with other lanes, and for every lane of AFC or Happy Hare. Keep the standard for a toolhead with one spool |
| Filament | Filament type | correct, it selects the section in `materials.cfg` |
| Filament → Multimaterial | Ramming for multi-tool setups | off, tip shaping is in `variables.cfg` |

**Extruder number = T number + 1.** Extruder 1 in OrcaSlicer is `T0`. OrcaSlicer
calls every filament an extruder. Your printer still has four toolheads.

Which toolhead prints which T number is in your lane layout (`tools:`):

| Layout | Extruders | Toolhead 0 | Toolhead 1 | Toolhead 2 | Toolhead 3 |
|---|---|---|---|---|---|
| `u1-steppers.cfg`, `u1-native-plus-stepper.cfg` | 8 | T0, T4 | T1, T5 | T2, T6 | T3, T7 |
| `u1-emu.cfg` | 7 | T0 | T1, T4, T5, T6 | T2 | T3 |
| `u1-afc.cfg` | 8 | T0 to T3 | T4 to T7 | | |
| `u1-afc-emu.cfg` | 5 | T0, T1 | T2 | T3 | T4 |
| `u1-afc.cfg`, [one unit and spools](Parallel_AFC_HappyHare.md#one-afc-unit-single-spools-on-the-others) | 7 | T0 to T3 | T4 | T5 | T6 |
| `u1-happy-hare.cfg` | 4 | T0 to T3 | | | |

AFC also needs *Wipe tower type*: Type 2. Turn *Purge in prime tower* off if
AFC purges with its `POOP` macro.

**Ooze prevention and preheating.** OrcaSlicer can cool and preheat parked
toolheads too. Use either that or Klipper Parallel:

* Klipper Parallel (recommended): turn ooze prevention off in OrcaSlicer.
* OrcaSlicer: set `preheat_time: 0` in `[parallel_material default]` and
  remove it from the other sections.

If both are on, the commands in the print file win.

**Purge.** `variable_purge` in `user/variables.cfg` decides:

| Value | Purge | Prime tower |
|---|---|---|
| `"discard"` | new colours at the U1's waste position | small, only to start clean |
| `"slicer"` | none | has to be large enough for a full colour change |
| `"custom"` | your macro | as you like |

**Which colour on which lane?** Colours that follow each other often
belong on **different** toolheads. Only then can the next one be loaded in
advance. The first lines of the processed file tell you how many changes are
fast:

```
; parallel_preload: tool changes: 7 (fast toolhead swaps: 6, lane changes on the same toolhead: 1, unmapped: 0)
```

For this line the script has to know your lanes, see `--printer-cfg` in
[step 1](#1-turn-on-the-script).

Try it with the [multicolour cube](Parallel_Test_Cube.md).

## All options of the script

| Option | Default | Meaning |
|---|---|---|
| `--replace-t` | off | `T<n>` becomes `PARALLEL_TOOL_CHANGE T=<n>`. Parameters stay, for example `PURGE_LENGTH=` |
| `--lookahead N` | 1 | preload the next N lanes after each change. One per toolhead, if the script knows your lanes (`--printer-cfg`) |
| `--lead-time S` | 0 | preload S seconds before the change. `preload_lead_time` in `materials.cfg` is the better choice |
| `--no-materials` | | do not send filament types and temperatures |
| `--no-eta` | | do not send the time to the next change. `preheat_time` then has no effect |
| `--printer-cfg FILE` | | file with your `[parallel_lane]` sections |
| `--mode prepare\|sequence\|none` | prepare | `sequence`: only send the order |
| `--accel`, `--max-velocity` | 5000, 500 | for the time estimate |
| `-o FILE` | | write a new file instead of changing this one |
| `--spread-axis`, `--spread-distance`, `--lane-velocity`, `--lane-accel`, `--printer-accel`, `--safety` | | move a lane together with print moves, see [How it works](Parallel_Operations.md#other-ways-to-move-a-lane) |

A file is processed only once. Other options: slice or upload the original file
again. All other lines stay exactly as they were.
