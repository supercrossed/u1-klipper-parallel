# Slicer integration - `parallel_preload.py`

The printer can only prepare a tool before it is needed if it knows the
tool plan. `scripts/parallel_preload.py` reads the sliced G-Code and inserts
that plan.

## What gets inserted

```gcode
; processed by parallel_preload v1.0 2026-12-12 16:08:45
; parallel_preload: tool changes: 7 (fast head swaps: 6, same-head lane swaps: 1, unmapped: 0)
PARALLEL_SET_SEQUENCE SEQ=0,3,0,2,1,0,3 ; 7 tool changes
...
PARALLEL_TOOL_CHANGE T=3          ; was "T3" (with --replace-t)
PARALLEL_PREPARE T=0 ; for change #3
PARALLEL_PREPARE T=1 ; for change #5
```

* `PARALLEL_SET_SEQUENCE` goes before the first command.
* `PARALLEL_PREPARE T=<next>` goes right after every tool change, so
  preparation starts as soon as printing resumes. With `--lead-time S` it
  goes S seconds before the change instead (using a per-line print time
  estimate).
* `--replace-t` turns `T<n>` into `PARALLEL_TOOL_CHANGE T=<n>`, so Klipper
  Parallel orchestrates the changes. Leave it out when AFC / Happy Hare
  handle `T<n>`.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--mode prepare\|sequence\|none` | prepare | `sequence` = only the plan (firmware `auto_prepare` does the rest) |
| `--lookahead N` | 1 | prepare the next N distinct tools after each change (one per head) |
| `--lead-time S` | 0 | insert preparation S seconds before the change |
| `--replace-t` | off | `T<n>` → `PARALLEL_TOOL_CHANGE T=<n>` |
| `--printer-cfg FILE` | – | read `[parallel_lane]` sections for head awareness and a fast/inline report |
| `--accel`, `--max-velocity` | 5000, 500 | time estimate parameters (`M204` / `SET_VELOCITY_LIMIT` in the file override them) |
| `--spread-axis tool:AXIS:stepper:lane[,...]` | – | stage that tool's lane as a virtual G1 axis over the print moves before its change |
| `--spread-distance` | 400 | mm to stage for spread tools |
| `--lane-velocity`, `--lane-accel` | 30, 500 | lane limits. Every axis increment stays below them for its move |
| `--printer-accel` | 10000 | print acceleration assumed for the accel limit |
| `--safety` | 0.8 | margin applied to the limits |
| `--force` | – | process again |
| `-o FILE` | – | write elsewhere instead of in place |

Files are processed once; a marker line prevents double processing.

## OrcaSlicer / Snapmaker Orca

**Printer → Process → Others → Post-processing scripts**:

```
/usr/bin/python3 "/path/to/parallel_preload.py" --replace-t --lookahead 2 --printer-cfg "/path/to/your-lanes.cfg";
```

On Windows: `"C:\Python312\python.exe" "C:\path\parallel_preload.py" --replace-t --lookahead 2;`

The U1 G-Code from Orca contains bare `T<n>` lines (plus `; Change Tool X ->
Tool Y` comments), which is exactly what the script looks for.

## Moonraker (automatic, on the printer)

The same file is also a Moonraker component. The extended-firmware mod
installs it as `moonraker/components/parallel_preload.py`. Enable it with
`extended/moonraker/parallel_preload.cfg`:

```ini
[parallel_preload]
options: --replace-t --lookahead 2 --printer-cfg /home/lava/printer_data/config/extended/klipper/u1-lanes-native-plus-stepper.cfg
```

It chains in front of the current metadata script (stock `metadata.py`, or
Happy Hare's `mmu_server` pre-processor), so the normal metadata extraction
still runs. With Happy Hare, load `[parallel_preload]` **after**
`[mmu_server]`.

## Virtual axis staging (approach 2)

```
parallel_preload.py --spread-axis 4:A:lane_b0:b0 --spread-distance 850 \
    --lane-velocity 40 --lane-accel 800 --printer-accel 20000 file.gcode
```

Before the change to tool 4, the moves after the previous change get
`A<pos>` values (monotonic, within limits), between:

```gcode
BG_STEPPER STEPPER=lane_b0 GCODE_AXIS=A LIMIT_VELOCITY=40.0 LIMIT_ACCEL=800
G92 A0
G1 X... Y... E... A3.1250
...
BG_STEPPER STEPPER=lane_b0 GCODE_AXIS=
PARALLEL_LANE_SET LANE=b0 STATE=staged ; spread 850.0mm
```

If the window between two changes is too short, the report says how much is
missing, and the release barrier moves the rest in the background.
