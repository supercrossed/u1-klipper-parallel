# Test plan for a real printer

Klipper Parallel has not run on a real U1 yet. Please work through these
steps in order. Every step uses only what was tested before. Stay next to
the printer and keep a finger near the stop button.

Step 1 works on every Klipper printer, the rest is written for the U1.

## 1. Software only

1. Install it and add `[parallel_motion]`, or on the U1 copy the config
   folder and choose your lane layout ([U1 setup](Parallel_U1_Setup.md)).
   Restart Klipper.
2. `PARALLEL_MOTION_STATUS` answers. On the U1 it shows `backend=toolhead`,
   with current Klipper `backend=motion_queuing`.
3. U1: `PARALLEL_STATUS` lists four toolheads and your lanes.
4. U1, over SSH:
   `grep -n '^[[:space:]]*vref_sw_pin' /home/lava/printer_data/config/printer*.cfg`.
   This checks `printer.cfg` and `printer_v2.cfg` (newer mainboard). It
   shows only lines that are not commented out, so it has to print nothing.
   If it prints a line, the U1 switches off the extruder motor of a parked
   toolhead, and a preload can not move it. Report it as an issue.
5. Print a normal file with one colour. It prints as before.

## 2. One motor during a print

Any motor that can turn freely. Use a `[manual_stepper]` you have, or the
example `config/parallel/examples/manual-stepper.cfg`.

1. Printer idle: `MANUAL_STEPPER STEPPER=<name> BG=1 MOVE=20 SPEED=10`.
   Check the direction and the distance.
2. During a print, at a long outer wall: the same command with `MOVE=200`.
   **The toolhead must not slow down**, and there must be no blob.
3. To see the difference, send the same command without `BG=1`. Now the toolhead
   stops for a moment.

## 3. The extruder of a parked toolhead (no MMU needed)

1. Start a print with the first toolhead. Heat a parked one:
   `SET_HEATER_TEMPERATURE HEATER=extruder1 TARGET=220`.
2. During the print:
   `BG_EXTRUDER_MOVE EXTRUDER=extruder1 DISTANCE=5 SPEED=2`. The extruder
   of toolhead 1 turns for 2.5 seconds, the print goes on. A bit of filament
   comes out at the parking place.
3. Pull it back: `DISTANCE=-5`.
4. Printer idle: start a slow move, `DISTANCE=20 SPEED=1`, and send
   `PICK_EXTRUDER1` at once. The printer may only use this toolhead after the
   move is done. There must be no error.

## 4. One lane motor

1. Without filament: `PARALLEL_LANE_STAGE LANE=b0`, then
   `PARALLEL_CANCEL`. The motor turns in the right direction and stops.
2. Set its state again: `PARALLEL_LANE_SET LANE=b0 STATE=parked`.
3. With filament: `PARALLEL_LANE_STAGE LANE=b0 WAIT=1`. The tip stops at the
   staging point, before the Y-merge. `PARALLEL_STATUS` shows `staged`.
4. `PARALLEL_LANE_PARK LANE=b0 WAIT=1`. It shows `parked`.
5. Repeat 3 and 4 without `WAIT=1` during a print.

## 5. Preload a parked toolhead

With AFC or Happy Hare this needs `tool_changes: parallel`. In the
`framework` mode, go on with step 6. The lane names and T numbers here belong to
`u1-steppers.cfg`.

1. Pick up toolhead 0 (`PICK_EXTRUDER`), so that toolhead 1 is parked. After
   `PARK_EXTRUDER` the last toolhead still counts as active and is not
   preloaded. Toolhead 1 has the filament of lane `a1`, lane `b1` is parked.
   `PARALLEL_STATUS` has to show the same
   ([U1 setup](Parallel_U1_Setup.md#5-check-what-is-loaded)). T5 is lane `b1`.
2. `PARALLEL_TEST_PREPARE T=5 MATERIAL=PLA TEMP=220`. Watch: heat, pull the
   old filament out, park `a1`, bring `b1` to the toolhead, push it into the
   gears, cool down.
3. Tune the values, see [Materials](Parallel_Materials.md).
4. Load `a1` again: `PARALLEL_PREPARE T=1 WAIT=1`. Then repeat step 2 during a
   print with toolhead 0: `PARALLEL_PREPARE T=5 NOW=1`. The print goes on, and
   the U1 does not stop because of missing filament.
5. After the print, with the axes homed: `PARALLEL_TOOL_CHANGE T=5`. It only
   swaps the toolhead and purges. `PARALLEL_STATUS` shows one fast change.

**With a cutter in the toolhead** (`idle_unload: cut`), for example an EMU on
toolhead 1 (`u1-emu.cfg`: lane `gate0` = T1, `gate1` = T4):

1. Test your cutter macro alone, slowly, without filament.
2. Toolhead 1 picked up, hot, axes homed, `gate0` loaded: `PARALLEL_CUT`.
   `PARALLEL_STATUS` shows `loaded=gate0 (cut)`.
3. Park toolhead 1 with `PICK_EXTRUDER`, then
   `PARALLEL_TEST_PREPARE T=4 MATERIAL=PLA TEMP=220`. The old filament comes
   out cold, the EMU takes it back, and `gate1` is loaded.
4. If the filament stays in the gears, increase `unload_distance`.

## 6. A complete print

1. Set up [OrcaSlicer](Parallel_Slicer.md) and slice a small model with two
   colours on two toolheads.
2. Read the report at the top of the G-Code file: how many changes are toolhead
   swaps?
3. Print it. Then the [multicolour cube](Parallel_Test_Cube.md), which uses
   every part of the preload.
4. At the end `PARALLEL_STATUS` shows the fast and the inline changes.

## 7. When something fails

* Take the filament out of a lane and prepare it. With a `gate_sensor`,
  the error is `no filament at gate` and the toolhead keeps its old filament.
  Without one, the lane goes to `error` after a few tries.
* Cancel a print while a toolhead is being prepared. All motors stop, the
  heaters go off and stay off.
* Pause a print shortly before a tool change. No parked toolhead heats up
  until you resume.

## What to send back

Open an issue with

* which step, and what happened instead
* the output of `PARALLEL_STATUS` and `PARALLEL_MOTION_STATUS`
* `klippy.log`

A warning "sensor reached ... before the slow seek window" is worth a
report too: a distance in the config is wrong.
