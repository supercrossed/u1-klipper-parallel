# OrcaSlicer settings and machine G-code

The printer can only preload a tool if it knows what comes next. A script
reads the finished G-Code file and adds the tool order, filament types,
temperatures and the time to the next change.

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

| Who changes the tools | Use |
|---|---|
| Klipper Parallel (own lane motors, U1 feeders, AFC or Happy Hare with `tool_changes: parallel`) | `--replace-t` |
| AFC or Happy Hare (`tool_changes: framework`) | leave it out |

## 2. Machine G-code

*Printer settings (pencil next to the printer) → Machine G-code*. Save it as
a printer profile of your own.

### Machine start G-code

Keep the start G-code of your profile with **one change: only the first tool
may be purged at the start.**

The standard U1 profile picks up and purges every used tool. With more tools
than heads this loads and unloads filament for minutes before the print.
Klipper Parallel purges a new filament at its first change anyway.

In the profile of OrcaSlicer, delete everything from `; purge first tool`
to the `{endif}` before `; purge initial tool`. The result is:

```gcode
PRINT_START TOOL_TEMP={first_layer_temperature[initial_tool]} BED_TEMP=[first_layer_bed_temperature] TOOL=[initial_tool]

M83
G1 F{travel_speed * 60}
M109 T[initial_tool] S{first_layer_temperature[initial_tool]}
T[initial_tool]
G92 E0

; ---- keep the "purge initial tool" lines of your profile here ----
```

Do the same with a Snapmaker Orca or AFC start G-code: keep its homing,
cleaning and bed mesh, use `T{initial_extruder}` only, and remove lines that
heat or purge the other tools.

You do not have to add anything about filaments. The script inserts it:

```gcode
PARALLEL_SET_SEQUENCE SEQ=0,4,0,1 PREPARE=0
PARALLEL_SET_MATERIAL T=0 MATERIAL="PLA" TEMP=220
PARALLEL_SET_MATERIAL T=4 MATERIAL="PETG" TEMP=245
```

If you do not want to use the script's values, add `--no-materials` and
write these `PARALLEL_SET_MATERIAL` lines at the **top** of the start
G-code yourself:

```gcode
{if is_extruder_used[0]}PARALLEL_SET_MATERIAL T=0 MATERIAL="[filament_type[0]]" TEMP={first_layer_temperature[0]}{endif}
{if is_extruder_used[1]}PARALLEL_SET_MATERIAL T=1 MATERIAL="[filament_type[1]]" TEMP={first_layer_temperature[1]}{endif}
```

### Change filament G-code

Leave it **empty**, also with Happy Hare or AFC. OrcaSlicer then writes a plain `T4` line, which the
script looks for. Remove unload, load or purge commands from other MMU
guides, the macros do this.

### Machine end G-code

Keep it, it has to contain `PRINT_END`. The lanes are moved back there.

### Layer change and pause G-code

No change (`M601` for pause).

## 3. Other settings

| Where | Setting | Value |
|---|---|---|
| Printer → Extruders | number of extruders | one per tool, for example 8 |
| Printer → Extruders | nozzle and limits of tools 5 to 8 | same as tools 1 to 4 |
| Printer → Multimaterial | Single extruder multi material | off |
| Process → Multimaterial | Prime tower | on |
| Process → Multimaterial | Ooze prevention | off, see below |
| Filament | Filament type | correct, it selects the section in `materials.cfg` |
| Filament → Multimaterial | Ramming for multi-tool setups | off, tip shaping is in `variables.cfg` |

**Extruder number = tool + 1.** Extruder 1 in OrcaSlicer is `T0`.

Which head prints which tool is in your lane layout (`tools:`):

| Layout | Extruders | Head 0 | Head 1 | Head 2 | Head 3 |
|---|---|---|---|---|---|
| `u1-steppers.cfg`, `u1-native-plus-stepper.cfg` | 8 | T0, T4 | T1, T5 | T2, T6 | T3, T7 |
| `u1-emu.cfg` | 7 | T0 | T1, T4, T5, T6 | T2 | T3 |
| `u1-afc.cfg` | 8 | T0 to T3 | T4 to T7 | | |
| `u1-happy-hare.cfg` | 4 | T0 to T3 | | | |

**Ooze prevention and preheating.** OrcaSlicer can cool and preheat parked
tools too. Use either that or Klipper Parallel:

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

**Which colour on which tool?** Colours that follow each other often
belong on **different** heads. Only then can the next one be loaded in
advance. The first lines of the processed file tell you how many changes are
fast:

```
; parallel_preload: tool changes: 7 (fast head swaps: 6, same-head lane swaps: 1, unmapped: 0)
```

For this line the script has to know your lanes:
`--printer-cfg /home/lava/printer_data/config/extended/klipper/parallel/lanes/u1-steppers.cfg`

Try it with the [multicolour cube](Parallel_Test_Cube.md).

## All options of the script

| Option | Default | Meaning |
|---|---|---|
| `--replace-t` | off | `T<n>` becomes `PARALLEL_TOOL_CHANGE T=<n>` |
| `--lookahead N` | 1 | preload the next N tools after each change (one per head) |
| `--lead-time S` | 0 | preload S seconds before the change. `preload_lead_time` in `materials.cfg` is the better choice |
| `--no-materials` | | do not send filament types and temperatures |
| `--no-eta` | | do not send the time to the next change. `preheat_time` then has no effect |
| `--printer-cfg FILE` | | file with your `[parallel_lane]` sections |
| `--mode prepare\|sequence\|none` | prepare | `sequence`: only send the tool order |
| `--accel`, `--max-velocity` | 5000, 500 | for the time estimate |
| `--force` | | process a file again |
| `-o FILE` | | write a new file instead of changing this one |
| `--spread-axis`, `--spread-distance`, `--lane-velocity`, `--lane-accel`, `--printer-accel`, `--safety` | | move a lane together with print moves, see [How it works](Parallel_Operations.md#other-ways-to-move-a-lane) |

A file is processed only once. All other lines stay exactly as they were.

**Happy Hare:** do not use its start and end macros (`MMU_START_SETUP`,
`MMU_START_LOAD_INITIAL_TOOL`, `MMU_END`) with `tool_changes: parallel`. Load `[parallel_preload]` after `[mmu_server]` in Moonraker.
Happy Hare's own processing then still runs.
