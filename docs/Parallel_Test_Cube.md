# Test print: multicolour cube

A cube with coloured bands. It is small, it needs every part of the preload,
and it shows at once if something is missing. Do steps 1 to 5 of the
[test plan](Parallel_Testing.md) first.

The example uses one 4 lane EMU with a filament cutter on toolhead 1 and a
single spool on toolhead 0 (`lanes/u1-emu.cfg`). [Other setups](#other-setups)
are at the end.

> This print has been tested in simulation, not on a real U1 yet. Stay next
> to the printer.

## The idea

Toolhead 0 prints every second band from its spool. While it prints, toolhead
1 gets its next lane from the EMU.

| Band | Height (mm) | Filament in OrcaSlicer | Lane | Toolhead | What runs in the background |
|---|---|---|---|---|---|
| 1 | 0 to 4 | 1 (T0) | spool | 0 | EMU lane 0 is loaded into toolhead 1 |
| 2 | 4 to 8 | 2 (T1) | EMU lane 0 | 1 | lane 1 moves up, close to toolhead 1 |
| 3 | 8 to 12 | 1 (T0) | spool | 0 | lane 0 goes back, lane 1 is loaded |
| 4 | 12 to 16 | 5 (T4) | EMU lane 1 | 1 | lane 2 moves up |
| 5 | 16 to 20 | 1 (T0) | spool | 0 | lane 1 goes back, lane 2 is loaded |
| 6 | 20 to 24 | 6 (T5) | EMU lane 2 | 1 | lane 3 moves up |
| 7 | 24 to 28 | 1 (T0) | spool | 0 | lane 2 goes back, lane 3 is loaded |
| 8 | 28 to 32 | 7 (T6) | EMU lane 3 | 1 | nothing |

* **Lane 0 to 3** are the four lanes of the EMU. In the config files and in
  Happy Hare they are `gate0` to `gate3`.
* **T0 to T6** are the numbers in the G-Code, always one less than the filament
  number in OrcaSlicer. They are not toolheads. T2 and T3 are the spools on
  toolheads 2 and 3, this print does not use them.

Toolhead 1 cuts at the end of bands 2, 4 and 6. It does not cut after band 8,
because no other lane is needed.

A 4 mm band of this size prints for about 5 minutes. That is enough time for
a preload. With thinner bands the change would have to wait.

## 1. Prepare the printer

1. `user/variables.cfg` has `tool_changes: parallel`, and `idle_unload: cut`
   in `[parallel_head extruder1]`. The cut is in `_PARALLEL_USER_TIP`. See
   [One MMU on one toolhead](Parallel_AFC_HappyHare.md#one-mmu-on-one-toolhead-with-a-filament-cutter).
2. Load PLA in five colours: one on toolhead 0, four in the EMU.
3. Toolhead 1 should be empty. If it is not: home, pick it up with
   `PICK_EXTRUDER1`, and unload with `MMU_UNLOAD`.
4. `PARALLEL_STATUS` shows `spool0` as `loaded`, `gate0` to `gate3` as
   `parked`, and no lane with `ERR`. Klipper Parallel reads this from Happy
   Hare. If a lane is wrong, correct it there first (`MMU_STATUS`).

## 2. Make the cube in OrcaSlicer

1. Set up the printer profile as in [OrcaSlicer settings](Parallel_Slicer.md):
   7 extruders, script with `--replace-t`, and the machine G-code files
   `u1-parallel-start` (or `u1-parallel-start-simple`) and
   `u1-parallel-change`.
2. Choose filaments 1, 2, 5, 6 and 7 and give them the colours of your
   spools. All are PLA. Filaments 3 and 4 (T2, T3) are not used.
3. Right-click the plate: *Add Primitive → Cube*. Scale it to
   32 × 32 × 32 mm.
4. Right-click the cube: *Height range modifier*. Add the eight ranges from
   the table and select the filament of each one in the object list.
5. Layer height 0.2 mm in all ranges, 2 walls, 15 % infill, prime tower on.
6. Slice. In the preview, choose the colour scheme *Filament*. The cube has
   eight bands.

If your version of the slicer has no filament setting in the height ranges,
use the colour painting tool with the *Height range* brush.

## 3. Check the G-Code before you print

Export the file and run the script once by hand with your lane layout:

```bash
python3 scripts/parallel_preload.py --replace-t --lookahead 2 \
    --printer-cfg config/parallel/lanes/u1-emu.cfg cube.gcode -o check.gcode
```

The first lines of `check.gcode` must look like this:

```
; parallel_preload: materials: T0 PLA, T1 PLA, T4 PLA, T5 PLA, T6 PLA
; parallel_preload: tool changes: 8 (fast toolhead swaps: 8, lane changes on the same toolhead: 0, unmapped: 0)
```

and further down:

```gcode
PARALLEL_SET_SEQUENCE SEQ=0,1,0,4,0,5,0,6 PREPARE=0
```

| You see | Reason |
|---|---|
| `lane changes on the same toolhead` is not 0 | two bands that follow each other use the same toolhead |
| `unmapped` is not 0 | a T number is missing in the lane layout |
| other T numbers | filament number = T number + 1 |
| only 1 tool change | the height ranges have no filament, or *Change filament G-code* has no line that starts with `T` |
| T1 to T6 right at the start of the print | the start G-code still purges every filament, see [Machine G-code](Parallel_Slicer.md#which-one-do-i-need) |

If the script runs on the printer or in the slicer, print the original file,
not `check.gcode`. It is not processed twice, but you do not need it.

## 4. Print it

Keep the console of Fluidd or Mainsail open, with `verbose: True` in
`user/variables.cfg`.

| When | Look at |
|---|---|
| band 1 | EMU lane 0 feeds toolhead 1 while toolhead 0 prints. The print head does not stop |
| change to band 2 | only a toolhead swap, then the purge |
| end of band 2 | toolhead 1 goes to the discard position and cuts, then it is parked |
| band 3 | the old filament leaves toolhead 1, the next one comes in. Toolhead 1 heats up for the load and cools down again |
| about 40 s before band 4 | toolhead 1 heats up to its print temperature |
| change to band 4 | only a toolhead swap, then the purge |

During a background load, run `PARALLEL_MOTION_STATUS`. It shows where every
motor is and whether it is busy.

## 5. After the print

```gcode
PARALLEL_STATUS
```

The first line should show **7 fast changes and 0 inline**:

```
parallel lanes (current T6, fast changes 7, inline 0)
```

The first change counts only if another toolhead was picked up before, then it
is 8. The numbers are added up until Klipper restarts.

Then look at the cube:

| On the cube | Reason | Change |
|---|---|---|
| blobs or thin lines in the middle of a band, at the time of a preload | the print stopped or slowed down | this must not happen. Please [report it](Parallel_Testing.md#what-to-send-back) |
| first layer of a band has the old colour | purge too short | `purge_length` |
| gaps at the start of a band | the toolhead was not filled, or it oozed | `purge_length`, lower `standby_temp` |
| the change waits for heat | preheating too late | `preheat_time` |
| the change waits for the lane | the band is too short for a preload | thicker bands, higher `speed` of the lane |
| inline is not 0 | the toolhead was not ready in time | `PARALLEL_STATUS` during the print, look for `ERR` |
| the filament does not come out of toolhead 1 | not cut through, or pulled too short | the cutter, `unload_distance` |

## Print it again

After the print, toolhead 1 still holds the last colour (T6). The next cube
would need a slow change at its first T1. Cut now, so the EMU can take the
filament back while the next print runs. With the axes homed and toolhead 1
picked up and hot:

```gcode
PARALLEL_CUT
```

The plan of the next print then loads T1 in the background.

## The harder test

1. Bands of 2 mm. Some changes have to wait for the preload. The print still
   has to finish without errors.
2. Two filament types, for example PLA and PETG side by side in a prime
   tower, to check the temperatures from `materials.cfg`.
3. A cube with painted sides: three or more colours in **every** layer. Now
   the same toolhead often needs two lanes one after the other, and the header
   counts them as lane changes on the same toolhead. Expect a long print.

## Other setups

Use the same cube with other filament numbers. Colours that follow each
other have to be on different toolheads.

| Layout | T numbers of the 8 bands | Filaments in OrcaSlicer | `--replace-t` |
|---|---|---|---|
| `u1-steppers.cfg`, `u1-native-plus-stepper.cfg` | 0, 1, 4, 5, 0, 1, 4, 5 | 1, 2, 5, 6, 1, 2, 5, 6 | yes |
| `u1-afc.cfg` with `tool_changes: parallel` | 0, 4, 1, 5, 2, 6, 3, 7 | 1, 5, 2, 6, 3, 7, 4, 8 | yes |
| `u1-afc-emu.cfg` | 0, 2, 1, 3, 0, 4, 1, 2 | 1, 3, 2, 4, 1, 5, 2, 3 | yes |
| `u1-afc.cfg`, `u1-happy-hare.cfg` with `tool_changes: framework` | 0, 1, 2, 3, 0, 1, 2, 3 | 1, 2, 3, 4, 1, 2, 3, 4 | no |

In the `framework` mode, AFC or Happy Hare change the filament and the print
waits for them. `PARALLEL_STATUS` does not count these changes. Look at the
lanes: during every band, the next one is `staged`.
