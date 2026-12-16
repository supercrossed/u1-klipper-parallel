# How it works

You do not need this page to use Klipper Parallel. It explains why a print
normally stops, and what this project does instead.

## The problem

Klipper plans the moves of the print head in one queue, the *lookahead
queue*. It needs to know the next moves to keep the speed up. A command for
another motor (`MANUAL_STEPPER`, `FORCE_MOVE`, the motors of AFC and Happy
Hare) first asks "when does the last print move end?". To answer, Klipper
has to empty the queue, and the toolhead slows down to a stop.

The part that generates the motor steps does not have this limit. Every
motor has its own list of moves (*trapq*), and every MCU its own timed step
queue. There is only one rule:

> A move has to be in the list of its motor before step generation reaches
> that time.

Klipper Parallel follows this rule directly and never asks the print queue.

## The engine (`parallel_motion`)

```
   G-Code of the print                     background request
          │                                        │
   lookahead queue                        own plan for this motor
          │                                        │
          │     ┌─ before every step generation ───┤
          │     │  add the next short piece        │
          ▼     ▼                                  ▼
     X, Y, Z, E steps                      steps of the other motor
```

* **In short pieces.** Only 0.1 s past the step generation is handed over
  in advance. A background move can be stopped or changed at any time. The
  step generation itself runs ahead of the motor: about 0.5 s on current
  Klipper, 1 to 2 s on the U1 while it prints, longer during a `G4`.
* **No calls that stop the print.** The engine never uses
  `get_last_move_time()`, `dwell()`, `wait_moves()` or
  `flush_step_generation()`.
* **Two ways to start.** `AT=now` starts as soon as it is safe.
  `AT=lookahead` starts exactly when the print reaches that line.
* **Stops at sensors.** When the sensor switches, the engine calculates
  where the motor was at that moment and plans a new end position.
* **Borrowed motors.** The extruder of a parked toolhead, an AFC lane or a Happy
  Hare gear motor can be borrowed. Afterwards its owner gets it back as it
  was.
* **No stop for TMC drivers.** Klipper stops the print head when a motor
  with a TMC driver is switched on for the first time. Background motors
  skip that step: they set the phase of the driver to 0 instead of reading
  it. This is fine for lanes and extruders. Do not move a stepper with
  `endstop_phase` in the background, its homing would use the wrong phase.
* **Protection.** If a tool change needs a toolhead that still moves in the
  background, it waits until that move is done (up to `wait_timeout`, then
  5 minutes for the motor). On the U1 it waits before the toolhead is
  picked up. A job that starts on the toolhead after that is stopped once
  the toolhead is picked up. If the owner of a borrowed motor (AFC, Happy
  Hare) takes it while it moves, the background job stops and its lane is
  marked as an error. The job can not use the motor again. `M84` waits up
  to 2 minutes, then stops the background motion and marks those lanes as
  an error. The idle timeout does not switch the printer off while a
  background job runs.

It is plain Python on the host computer. The firmware of the MCUs stays the
same, so it does not matter which board the motor is connected to.

### Which motors can move at the same time?

Every motor with its own driver. Several background motors can run
together, each with its own speed.

| Motor | Background motion |
|---|---|
| `[manual_stepper]`, `[background_stepper]` | yes |
| lane or gear motors of AFC and Happy Hare, one motor per lane | yes |
| one gear motor for all lanes (ERCF, Tradrack) | not while it feeds the print |
| extruder of a parked toolhead | yes |
| feeders of the U1 | yes, but two lanes share a motor and run one after the other |
| X, Y, Z and the extruder that prints | no, they belong to the print |

### Proof

`test/parallel/run_batch_tests.py` prints the same file with and without
background moves in the real Klipper and compares every step command of X, Y,
Z and E.

| During the print | Print |
|---|---|
| `BG_STEPPER`, now and at an exact line | identical |
| `MANUAL_STEPPER ... BG=1`, now and at an exact line | identical |
| `BG_EXTRUDER_MOVE` of a parked toolhead | identical |
| all three motors at once | identical |
| normal `MANUAL_STEPPER ... SYNC=0` | changed |

The result is the same with the Klipper of the U1 and with current Klipper.
To test another Klipper version, add `--klipper <folder>`.

## Preloading (`parallel_lanes`)

```
spool → lane motor → [staged sensor] → Y-merge → [toolhead sensor] → extruder gears → nozzle
        "parked"       "staged"                                     "loaded"
```

A **lane** is one filament of an MMU. It feeds one **toolhead**. The slicer
knows only **T numbers**: `T4` is one lane, and the config says which one.

`PARALLEL_PREPARE T=4` does as much as possible for T4:

* **Its toolhead is parked:** load it completely. Heat, pull the old filament
  out, park the old lane, bring the new one to the toolhead, push it into the
  gears, cool down to standby.
* **Its toolhead is parked and has a cutter** (`idle_unload: cut`): the same,
  but the old filament is pulled out cold. It was cut before the toolhead was
  parked.
* **Its toolhead is printing:** bring the lane up to the Y-merge.

`PARALLEL_TOOL_CHANGE T=4` then has four possible ways:

| Situation | What happens | Counted as |
|---|---|---|
| other toolhead, already loaded | swap the toolhead | fast |
| other toolhead, not ready | wait or load it now, then swap | fast if it only had to wait, else inline |
| same toolhead, other lane | unload and load, the lane is already close | inline |
| other toolhead, its old filament was not cut | pick it up, cut, unload and load | inline |

After every change the next lanes of the plan are preloaded. With two lanes
per toolhead, colours that follow each other should be on different toolheads.
The slicer script writes into the file how many changes are toolhead swaps.

### How does Klipper know what comes next?

Klipper reads a print file line by line and cannot look ahead. So the file
has to tell it. The [slicer script](Parallel_Slicer.md) reads the whole file
before the print and adds a few lines:

| Line in the file | Where | What the printer does with it |
|---|---|---|
| `PARALLEL_SET_SEQUENCE SEQ=0,4,0,5` | start | knows every tool change of the print, in order |
| `PARALLEL_SET_MATERIAL T=4 MATERIAL=PETG TEMP=245` | start | knows filament type and temperature of every T number |
| `PARALLEL_TOOL_ETA T=4 ETA=120` | several times | knows that T4 is needed in about 120 seconds, for preheating |
| `PARALLEL_TOOL_CHANGE T=4` | instead of `T4` | changes to that lane, then looks for the next ones |

After every change the printer looks at the rest of the list. For **each**
toolhead it finds the lane that is needed next. If that lane is not loaded and
the toolhead is parked, the preload starts at once. `preheat_time` before the
swap, the toolhead heats up.

### What you see in the console

```
parallel: T4 is next for extruder1, preloading gate1 (swap in about 340 s)
parallel: T4 is ready in extruder1 after 95 s
parallel: cutting gate1 in extruder1
```

With `verbose: True` also every single step. `PARALLEL_STATUS` shows the
state of all toolheads and lanes, and what comes next.

### When does a toolhead cut?

Most cutters only work while the toolhead is picked up. So the cut has to happen
before the toolhead is parked, at a time when the next filament is not needed
yet. `PARALLEL_TOOL_CHANGE` looks at the plan of the print:

* The toolhead that is about to be parked needs **another** lane at its next
  use: it runs `leave_gcode`, which calls your cutter macro.
* It needs the **same** lane again, or is not used any more: no cut.

### AFC and Happy Hare

With AFC or Happy Hare, `tool_changes` decides who does the tool changes.
See [AFC and Happy Hare](Parallel_AFC_HappyHare.md).

## Other ways to move a lane

The preload is the normal way. There is one more: a lane can follow the
print moves as an extra axis, `G1 X100 Y50 E2 A10`. Register the letter with
`BG_STEPPER STEPPER=<name> GCODE_AXIS=A`. The slicer script can write these
moves for you with `--spread-axis`. The extra axis never slows the print. If
a print move is too fast for the lane, the rest of the way is added to the
next moves, or done at the end with `GCODE_AXIS=`.

## Safety

* Unloading and loading **heats the parked toolhead**. With a cutter in the
  toolhead (`idle_unload: cut`) only the loading needs heat.
* The U1 heats only two nozzles at the same time. A parked toolhead waits for
  its heat if the printing toolhead could need the second one. If the printing
  toolhead needs heat and both are in use, a parked toolhead stays at the
  temperature it has reached. It heats on when a nozzle is free again.
* A tool change that fails stops the print. The U1 pauses it instead: fix the
  cause (`PARALLEL_STATUS` shows it), then `RESUME` runs the tool change again.
  A background job that fails does not stop the print, the tool change tries
  it again.
* The U1 pauses the print if any toolhead runs out of filament. That check is
  off for a parked toolhead, but only while Klipper Parallel works on it.
* A lane with a staged sensor stops at the sensor. Without one, only the
  distance from the config is used.
* A motor can pass a sensor before it comes back. In the slow part of a
  seek it is at most `seek_max_overshoot` (10 mm), also while the U1 prints
  or waits in a `G4`. Leave about 15 mm of space in front of the Y-merge.
  A sensor that switches before the slow part is passed at full speed: the
  console shows a warning with the distance.
