# Move a motor mid-print

This works on every Klipper printer and with every MCU board. You do not
need a U1 or an MMU. Install it ([README](../README.md#start-here)), then
add one section:

```ini
[parallel_motion]
```

A complete example is in
[`config/parallel/examples/manual-stepper.cfg`](../config/parallel/examples/manual-stepper.cfg).

## A manual stepper you already have

Add `BG=1` to the normal command. The config section stays as it is.

```gcode
MANUAL_STEPPER STEPPER=my_axis BG=1 MOVE=120 SPEED=50
```

| Parameter | Meaning |
|---|---|
| `MOVE=<pos>` | position to go to, in mm |
| `SPEED=` `ACCEL=` | default: the values of the config section |
| `AT=now` | start as soon as possible (default) |
| `AT=lookahead` | start exactly when the print reaches this line |
| `DELAY=<s>` | start this much later |
| `WAIT=1` | the G-Code waits until the move is done |
| `STOP=1` | slow down and stop |
| `SET_POSITION=<pos>` | set the current position |
| `ENABLE=0` / `ENABLE=1` | motor off / on |

Several moves in a row are put in a queue and run one after the other.

Good to know:

* Without `BG=1` the command works as in normal Klipper, and the print head
  stops. It first waits for a background move of the same motor.
* `STOP_ON_ENDSTOP` (homing) is not possible with `BG=1`. Home before the
  print.
* `M84` waits until background moves are finished, at most 2 minutes.
  Then it stops them.

## From the console, a macro or the print file

**Console:** type the command while the printer prints. It runs as soon as
Klipper reads it, between two print commands.

**Macro:**

```ini
[gcode_macro SWEEP]
gcode:
    MANUAL_STEPPER STEPPER=my_axis BG=1 MOVE=120 SPEED=50
    MANUAL_STEPPER STEPPER=my_axis BG=1 MOVE=0 SPEED=50
```

**Every layer from OrcaSlicer:** *Printer settings → Machine G-code → After
layer change G-code*:

```gcode
{if layer_num % 5 == 0}SWEEP{endif}
```

## A motor that only works in the background

```ini
[background_stepper my_motor]
step_pin: PE5
dir_pin: PE6
enable_pin: !PC13
microsteps: 16
rotation_distance: 22.6
velocity: 80
accel: 800
```

```gcode
BG_STEPPER STEPPER=my_motor DISTANCE=300 SPEED=80   ; relative
BG_STEPPER STEPPER=my_motor MOVE=0                  ; absolute
BG_STEPPER STEPPER=my_motor STOP=1
```

It can do two things a manual stepper can not:

* **Stop at a sensor**, also during a print:
  `BG_STEPPER STEPPER=my_motor SEEK=300 SENSOR=my_sensor OFFSET=5`
* **Follow print moves** as an extra letter in `G1`, for example
  `G1 X100 Y50 E2 A10`. See `GCODE_AXIS` in the
  [command list](Parallel_Commands.md).

## The extruder of a parked toolhead

```gcode
BG_EXTRUDER_MOVE EXTRUDER=extruder1 DISTANCE=-40 SPEED=20
```

The active extruder is refused. If a tool change needs this toolhead while it
moves, the change waits for the end of the move.

## Is it really without a stop?

`test/parallel/run_batch_tests.py` runs the real Klipper twice, with and
without background moves, and compares every step command of X, Y, Z and E.
The result is the same with the Klipper of the U1 and with current Klipper:

| Command during the print | Print |
|---|---|
| `BG_STEPPER`, `MANUAL_STEPPER ... BG=1`, `BG_EXTRUDER_MOVE` | identical |
| all three at the same time | identical |
| normal `MANUAL_STEPPER ... SYNC=0` | changed |

`PARALLEL_MOTION_STATUS` shows every background motor. `holds=` counts how
often a seek stopped to wait for the motor (see `seek_max_overshoot`),
`jumps=` how often the step generation jumped ahead by more than one piece.
Both are normal.
