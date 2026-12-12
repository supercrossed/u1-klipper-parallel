# Hardware test plan (U1)

Work through these in order. Each step builds on the previous one. Keep a
hand near the screen's stop button for the first motion tests. Report
results with `PARALLEL_STATUS`, `PARALLEL_MOTION_STATUS` and
`klippy.log` (Fluidd → Logs).

## 0. Software only (no hardware added)

1. Flash the image and boot. Fluidd should show Klipper `Ready`.
2. Add only `u1-parallel.cfg` and `parallel-macros.cfg` (no lanes yet).
   Restart.
3. `PARALLEL_MOTION_STATUS` should report `backend=toolhead chunk=0.750s`.
4. `PARALLEL_STATUS` should list 4 heads, with no lanes.
5. Print a normal single-colour file. Behaviour should be identical to
   before.

## 1. Stall-free parked-head extruder move (no add-on hardware)

Uses only stock U1 hardware. It proves background motion while printing.

1. Heat a parked head (eg T1) to printing temperature: `M104 T1 S220`.
2. Start a print with T0. During the print, run:
   ```
   BG_EXTRUDER_MOVE EXTRUDER=extruder1 DISTANCE=5 SPEED=2
   ```
   * **Expected**: no hesitation of the print head. The extruder of the
     parked head 1 turns (5 mm, about 2.5 s). A little ooze into the dock
     is normal.
3. Run `BG_EXTRUDER_MOVE EXTRUDER=extruder1 DISTANCE=-5 SPEED=2` to
   retract it again.
4. Try `T1` while a long `BG_EXTRUDER_MOVE` (eg 20 mm at 1 mm/s) is
   running on extruder1. The activation of extruder1 (the last step of the
   U1 head swap) must wait until the move has finished (interlock), with no
   errors and no `Internal error in stepcompress`.

## 2. Add-on lane stepper alone

1. Configure one `background_stepper` (no lanes yet).
2. With no filament: `BG_STEPPER STEPPER=lane_b0 DISTANCE=50 SPEED=20`.
   The motor turns. Check the direction (`dir_pin` inversion).
3. During a print: `BG_STEPPER STEPPER=lane_b0 DISTANCE=500 SPEED=60`.
   Expect no print hesitation.
4. Sensor seek: put filament in front of the staged sensor:
   `BG_STEPPER STEPPER=lane_b0 SEEK=300 SENSOR=b0_staged OFFSET=5 WAIT=1`.
   The console reports `triggered` and the tip stops about 5 mm past the
   sensor.

## 3. Staging

1. Add the lanes. `PARALLEL_LANE_STAGE LANE=b0 WAIT=1` should give state
   `staged`, with the tip just before the merge.
2. `PARALLEL_LANE_PARK LANE=b0 WAIT=1` should give state `parked`.
3. Repeat during a print. Expect no hesitation.

## 4. Background head preparation (the main feature)

1. Head 1 holds lane a1, the print uses T0.
2. `PARALLEL_HEAD_PREPARE HEAD=extruder1 LANE=b1`, then watch
   `PARALLEL_STATUS`. Phases: `heat for unload → extruder retract → park a1
   → stage → load to head → grip`. Expect no print hesitation, and no
   runout pause.
3. `PARALLEL_TOOL_CHANGE T=5` (lane b1) should be a pure head swap.
   `PARALLEL_STATUS` shows `fast changes 1`.

## 5. Full print with the post-processor

1. Slice a 4+ colour model and post-process it with
   `--replace-t --lookahead 2`.
2. Check the report in the file header (fast vs same-head swaps).
3. Print. At the end, `PARALLEL_STATUS` shows the fast and inline counts,
   and `ops_failed` should be 0.

## 6. Failure handling

* Remove the filament of a lane, then prepare it. You should get `lane x:
  no filament at gate` and the head must keep its old lane.
* Block the staging path: after `retries`, the lane goes to `error` and
  `error_gcode` runs.
* `PARALLEL_CANCEL` during a preparation should stop the motors and
  cancel the operation.

## What to send back

* `PARALLEL_STATUS` before and after
* `klippy.log` (search `parallel_`)
* Any `fell behind` lines in `PARALLEL_MOTION_STATUS`. There should be
  none. If you see any, include the log.
