# Materials, preheating and tuning a preload

A *preload* puts the next filament into a parked toolhead while another toolhead
prints. You decide how hot, how far, how fast and how early. All values are
in two files of the config folder:

* `user/materials.cfg`: values per filament type
* `user/variables.cfg`: values that are the same for every filament

## What happens in a preload

| Step | Filament | Values |
|---|---|---|
| 1. Heat and pull the old filament out | old | `unload_temp`, `unload_distance`, `unload_speed` |
| 2. Bring the new filament to the toolhead | new | distances of the lane |
| 3. Heat and push it into the gears | new | `load_temp`, `grip_distance`, `grip_speed` |
| 4. Wait, cool enough not to ooze | new | `standby_temp` |
| 5. Heat for printing, shortly before the swap | new | `preheat_time`, print temperature |
| 6. Swap the toolhead, purge, print | both | `purge_length`, `purge_speed` |

Steps 1 to 5 run during the print. Only step 6 takes print time.

**Toolhead with a filament cutter** (`idle_unload: cut`): the toolhead cuts
just before it is parked. Step 1 is then done cold. `unload_temp` is only used
if it has to cut with a cold nozzle, for example at the start of a print. See
[One MMU on one toolhead](Parallel_AFC_HappyHare.md#one-mmu-on-one-toolhead-with-a-filament-cutter).

## Where the temperatures come from

The slicer script reads the filament type and the print temperature of every
filament from your G-Code file and sends them to the printer. If a value is
missing, the next source is used:

1. slicer (`PARALLEL_SET_MATERIAL`, inserted for you)
2. AFC, Happy Hare, or the filament set on the U1's screen
3. `material:` of the lane
4. `print_temp` in `materials.cfg`

The tuning values follow the same idea: first the section of the filament
type, then `[parallel_material default]`, then the `[parallel_head]`.
"PLA-CF" and "PLA Silk" use the PLA section if they have none of their own.

A temperature command in the print file or from you always wins over a
background temperature.

* **Pause:** the time to the next swap stands still, and no toolhead is
  preheated. A preload that already runs is finished.
* **`TURN_OFF_HEATERS`** (end of a print, idle timeout): a running preload
  stops with an error, and nothing heats again by itself.

## Options

```ini
[parallel_material PETG]
aliases: PCTG, PET
load_temp: 240
unload_temp: 235
standby_temp: 180
preheat_time: 45
purge_length: 70
```

| Option | Meaning | When to change it |
|---|---|---|
| `aliases` | other names that use this section | your slicer uses another name |
| `print_temp` | print temperature if nobody sends one | |
| `load_temp` | temperature to push the new filament in | it grinds or clicks: higher |
| `unload_temp` | temperature to pull the old one out | long strings or a thick tip: lower. It does not come out: higher |
| `standby_temp` | temperature while the toolhead waits. Not used if the print temperature is unknown | it oozes: lower. Preheating takes too long: higher |
| `preheat_time` | seconds before the swap to start heating | the swap waits for the heater: more. It oozes before the swap: less |
| `preload_lead_time` | load at most this many seconds before the swap, 0 = as early as possible | soft or moisture sensitive filament |
| `unload_distance` | how far the extruder pulls the old filament back | it stays in the gears: more. Lane on a U1 feeder: it has to leave the Y-merge |
| `unload_speed` | speed for it (mm/s) | soft filament: slower |
| `grip_distance` | how far it is pushed behind the toolhead sensor | it is not caught by the gears: more |
| `grip_speed` | speed for it (mm/s) | soft filament: slower |
| `purge_length` | purge after the swap (mm) | colours mix: more |
| `purge_speed` | speed for it (mm/s) | |

## Try values without a restart

1. Keep the printer idle, with the toolhead of the lane parked.
2. Preload a lane and look at the result:

   ```gcode
   PARALLEL_TEST_PREPARE T=4 MATERIAL=PETG TEMP=245
   ```

   This command waits until the lane is loaded, so it would stop a running
   print. While another toolhead prints, use these two instead:

   ```gcode
   PARALLEL_SET_MATERIAL T=4 MATERIAL=PETG TEMP=245
   PARALLEL_PREPARE T=4 NOW=1
   ```
3. Change a value. It is used at once, until the next restart:

   ```gcode
   PARALLEL_TUNE MATERIAL=PETG LOAD_TEMP=235 GRIP_DISTANCE=25
   ```
4. Put the old filament back, for example with `PARALLEL_TEST_PREPARE T=0`
   when T0 uses the same toolhead, and test again.
5. Copy the good values into `user/materials.cfg`.

`PARALLEL_TUNE MATERIAL=PETG` without values shows the current ones.

## Your own G-Code

`user/hooks.cfg` has empty macros. They get everything about the change as
parameters.

| Macro | When |
|---|---|
| `_PARALLEL_USER_BEFORE_SWAP` | before a toolhead swap or a lane change |
| `_PARALLEL_USER_AFTER_SWAP` | after the swap and the purge, before printing goes on |
| `_PARALLEL_USER_TIP` | cut or shape the filament tip. Always on the active toolhead: before it is parked (`idle_unload: cut`) or before a lane change |
| `_PARALLEL_USER_PURGE` | the whole purge, with `variable_purge: "custom"` |
| `_PARALLEL_USER_GOTO_PURGE` | move to the purge position, for printers without the macros of the U1 |

Example:

```ini
[gcode_macro _PARALLEL_USER_AFTER_SWAP]
gcode:
    {% if params.MATERIAL == "TPU" %}
        SET_PRESSURE_ADVANCE ADVANCE=0.02
    {% endif %}
```

Parameters: `TOOL`, `HEAD`, `HEAD_INDEX`, `EXTRUDER`, `LANE`, `OLD_LANE`,
`NEW_LANE` (1 = there is a new filament in the toolhead), `MATERIAL`, `TEMP`,
`OLD_MATERIAL`, `OLD_TEMP`, `LOAD_TEMP`, `UNLOAD_TEMP`, `PURGE_TEMP` (the
higher one of both print temperatures), `UNLOAD_DISTANCE`, `GRIP_DISTANCE`,
`PURGE_LENGTH`, `PURGE_SPEED`. A purge value of -1 means "not set".

In any other macro you can read
`printer.parallel_lanes.tools["4"].material`, `.temp` and `.eta` (seconds to
the swap).

## Limits of the U1

* The firmware limits how many toolheads heat at the same time. If a toolhead
  has to wait for its turn, increase `preheat_time`.
* Extruders do not move below 170 °C and not faster than 100 mm/s. One
  extrusion can be 200 mm long at most (`variable_purge_chunk`).
