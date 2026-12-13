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

### A) On the printer (recommended)

Nothing to install on your PC. Create the file
`extended/moonraker/parallel_preload.cfg` in Fluidd or Mainsail:

```ini
[parallel_preload]
options: --replace-t --lookahead 2
```

Restart Moonraker. Every uploaded file is processed before it can be
printed, also with "Upload and print".

### B) On your PC

Needs Python 3 and the file `scripts/parallel_preload.py`. In OrcaSlicer
open *Process → Others → Post-processing Scripts* and enter:

```
Windows:  "C:\Python312\python.exe" "C:\path\to\parallel_preload.py" --replace-t --lookahead 2;
Linux:    /usr/bin/python3 "/path/to/parallel_preload.py" --replace-t --lookahead 2;
```

### `--replace-t`: yes or no?

| Who does the tool changes | Use |
|---|---|
| Klipper Parallel (own lane motors, U1 feeders, AFC or Happy Hare with `tool_changes: parallel`) | `--replace-t` |
| AFC or Happy Hare (`tool_changes: framework`) | leave it out |

## 2. Machine G-code

*Printer settings (pencil next to the printer) → Machine G-code*. Save it as
a printer profile of your own.

There is no single G-code for everything. It depends on your printer and on
who does the tool changes (`tool_changes` in `user/variables.cfg`).

### Which one do I need?

**Snapmaker U1.** Copy the whole file into the field. The files are made from
the standard U1 profile of OrcaSlicer plus the start G-code of the AFC and
Happy Hare guides. They are also on the printer, in `parallel/orcaslicer/`.

| Field | Klipper Parallel does the tool changes | AFC does the tool changes | Happy Hare does the tool changes |
|---|---|---|---|
| `tool_changes` | `parallel` | `framework` | `framework` |
| Script | with `--replace-t` | without | without |
| Machine start G-code | [u1-parallel-start](../config/parallel/orcaslicer/u1-parallel-start.gcode) | [u1-afc-start](../config/parallel/orcaslicer/u1-afc-start.gcode) | [u1-happy-hare-start](../config/parallel/orcaslicer/u1-happy-hare-start.gcode) |
| Change filament G-code | [u1-parallel-change](../config/parallel/orcaslicer/u1-parallel-change.gcode) | [afc-change](../config/parallel/orcaslicer/afc-change.gcode) | [happy-hare-change](../config/parallel/orcaslicer/happy-hare-change.gcode) |
| Machine end G-code | keep the standard | keep the standard | `MMU_END` in front of the standard |
| After layer change | keep the standard | keep the standard | add `MMU_UPDATE_HEIGHT` |
| Pause, before layer change | keep the standard | keep the standard | keep the standard |

* Your lanes belong to AFC or Happy Hare, but `tool_changes` is `parallel`?
  Use the **first** column. Do not use the `MMU_...` start and end macros
  there.
* Own lane motors or U1 feeders: always the first column.

**Every other printer:** see
[the general version](#the-general-version-for-every-other-printer).

### What is different from the standard U1 profile

The standard start G-code feeds, calibrates and primes every toolhead before the
print. With an MMU this would load and unload filament for minutes, or use
the wrong feeder.

| Part of the profile | Klipper Parallel | AFC | Happy Hare |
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

Leave the `;` for toolheads with an MMU or with more than one lane.

**Happy Hare on another toolhead than toolhead 0:** change `PICK_EXTRUDER` in
the start G-code, for example to `PICK_EXTRUDER1` for toolhead 1.

### The general version, for every other printer

Take your own G-code and add the lines from here. Lines that start with
`; ----` are the places for your own commands.

**Klipper Parallel does the tool changes**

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

Also put `_CANCEL_PRINT_PARALLEL` into your `CANCEL_PRINT` macro.

**AFC does the tool changes**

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

**Happy Hare does the tool changes**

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
| `"slicer"` | none, less waste position use | has to be large enough for a full colour change |
| `"custom"` | your macro | as you like |

**Which colour on which lane?** Colours that follow each other often
belong on **different** toolheads. Only then can the next one be loaded in
advance. The first lines of the processed file tell you how many changes are
fast:

```
; parallel_preload: tool changes: 7 (fast toolhead swaps: 6, lane changes on the same toolhead: 1, unmapped: 0)
```

For this line the script has to know your lanes:
`--printer-cfg /home/lava/printer_data/config/extended/klipper/parallel/lanes/u1-steppers.cfg`

Try it with the [multicolour cube](Parallel_Test_Cube.md).

## All options of the script

| Option | Default | Meaning |
|---|---|---|
| `--replace-t` | off | `T<n>` becomes `PARALLEL_TOOL_CHANGE T=<n>` |
| `--lookahead N` | 1 | preload the next N lanes after each change (one per toolhead) |
| `--lead-time S` | 0 | preload S seconds before the change. `preload_lead_time` in `materials.cfg` is the better choice |
| `--no-materials` | | do not send filament types and temperatures |
| `--no-eta` | | do not send the time to the next change. `preheat_time` then has no effect |
| `--printer-cfg FILE` | | file with your `[parallel_lane]` sections |
| `--mode prepare\|sequence\|none` | prepare | `sequence`: only send the order |
| `--accel`, `--max-velocity` | 5000, 500 | for the time estimate |
| `--force` | | process a file again |
| `-o FILE` | | write a new file instead of changing this one |
| `--spread-axis`, `--spread-distance`, `--lane-velocity`, `--lane-accel`, `--printer-accel`, `--safety` | | move a lane together with print moves, see [How it works](Parallel_Operations.md#other-ways-to-move-a-lane) |

A file is processed only once. All other lines stay exactly as they were.

**Happy Hare:** load `[parallel_preload]` after `[mmu_server]` in Moonraker.
Happy Hare's own processing then still runs.
