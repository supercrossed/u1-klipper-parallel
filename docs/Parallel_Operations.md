# Klipper Parallel - Parallel Operations

Klipper Parallel adds **background motion** to Klipper: auxiliary steppers
(MMU lanes, feeders, the extruder of a parked toolchanger head) move while
the printer keeps printing, without ever slowing the print head. On top of
that it adds a **lane / toolhead manager**. Using the tool plan from the
slicer, the manager prepares the next tool in the background, so a
multi-toolhead printer with several MMU lanes per head can change colours
without pausing, unloading and loading.

This fork targets the **Snapmaker U1** (4 heads), built on Snapmaker's
`u1-klipper` 2.1.0 plus paxx12's extended firmware patches. The same
modules also run on **mainline Klipper** (tested), so generic toolchangers
work too.

* [U1 setup and flashing](Parallel_U1_Setup.md)
* [Configuration reference](Parallel_Config_Reference.md)
* [G-Code command reference](Parallel_Commands.md)
* [Slicer / post-processor / Moonraker](Parallel_Slicer.md)
* [AFC and Happy Hare](Parallel_AFC_HappyHare.md)
* [Lane coprocessor (ESP32 / RP2040 / second Klipper)](Parallel_Coprocessor.md)
* [Hardware test plan](Parallel_Testing.md)

---

## 1. The "single motion queue" problem

Klipper plans all print head motion in one lookahead queue. Any module that
wants to move something else, for example `MANUAL_STEPPER`, `FORCE_MOVE`, an
MMU gear motor, an AFC lane or a Happy Hare gear stepper, first calls
`toolhead.get_last_move_time()` or `toolhead.flush_step_generation()`. That
**empties the lookahead queue**, so the planner has to bring the head to a
stop. On a print you see a pause or blob. With `SYNC=1`, the toolhead also
waits for the whole auxiliary move to finish.

The step generator itself has no such limit. Every stepper reads its own
trapezoid queue (*trapq*), and every MCU runs its own timed step queue. The
only real rule is:

> motion for a stepper must be in its trapq **before** the global step
> generation time reaches it.

Klipper Parallel follows that rule directly instead of going through the
toolhead.

## 2. How the background engine works (`parallel_motion`)

```
            ┌──────────── G-Code stream (single, unchanged) ────────────┐
            │  G1 ...  G1 ...  PARALLEL_PREPARE T=3  G1 ...  G1 ...     │
            └───────────────┬──────────────────────────────┬────────────┘
                            │ toolhead lookahead            │ request (no flush)
                            ▼                               ▼
                    toolhead trapq                 BackgroundMotion plan
                            │                               │  committed in
                            │                               │  short chunks
         ┌──────────────────┴───────────────────────────────┴──────────┐
         │  hook: runs right BEFORE every step generation pass          │
         │   (mainline: motion_queuing flush callback,                  │
         │    U1/older: first entry of toolhead.step_generators)        │
         └──────────────────┬───────────────────────────────┬──────────┘
                            ▼                               ▼
                  X/Y/Z/E step queues               lane / parked-head step queue
                     (MCU 1..n)                          (any MCU)
```

* **Planner**: 1D trapezoid profiles with signed velocities. It can
  re-plan while already moving, for example to stop when a sensor triggers,
  reverse after an overshoot, or switch from a fast approach to a slow one.
  Fuzz-tested over 3,000 random cases.
* **Chunked commit**: only about 0.25 s (mainline) or 0.75 s (older
  toolhead) of motion is committed past the current step generation time.
  When the toolhead *does* flush (homing, `ACTIVATE_EXTRUDER`), it never
  waits for a long background move, and a background move can be stopped
  or re-targeted at any time.
* **No toolhead calls**: the engine never calls `get_last_move_time()`,
  `dwell()`, `wait_moves()` or `flush_step_generation()`.
* **Two ways to start**: `AT=now` starts as soon as it is safe (after the
  last generated step plus a margin). `AT=lookahead` starts exactly when the
  G-Code stream reaches that point. It uses a toolhead lookahead *timing
  callback*, which never flushes.
* **Sensor seeks**: a background seek listens to a sensor. When it triggers,
  the engine works out where the stepper was at the trigger time and
  re-plans to `trigger position + offset`. No homing or drip mode is
  involved.
* **Stepper leases**: any existing stepper can be borrowed, for example the
  extruder of a parked U1 head, an AFC lane stepper or a Happy Hare gear
  stepper. While leased, it reads a private trapq through a private
  kinematic. On release, its owner's kinematic, trapq and coordinate system
  are restored, and the physical step count is kept.
* **Toolchange interlock**: `toolhead.set_extruder` is wrapped. If a head
  that is being worked on in the background gets activated by any path (U1
  `T<n>`, `ACTIVATE_EXTRUDER`, toolchanger macros), its background move
  finishes first and the stepper is handed back.

### Proof

`test/parallel/run_batch_tests.sh` runs Klipper in batch mode and compares
the MCU step streams:

| Scenario | Toolhead X/Y/Z/E step stream | Lane distance |
|---|---|---|
| `BG_STEPPER ... DISTANCE=600` (AT=now) | **byte-identical** to no move | 600.002 mm |
| `BG_STEPPER ... AT=lookahead` | **byte-identical** | 600.002 mm |
| stock `MANUAL_STEPPER ... SYNC=0` | **changed** (flush) | 600.002 mm |
| `BG_EXTRUDER_MOVE` on parked `extruder1` | **byte-identical** | -30.000 mm |

It was verified on the U1 Klipper (older toolhead) and on mainline Klipper
(motion_queuing).

## 3. The four approaches

| # | Approach | Where | Flush? | Use it for |
|---|---|---|---|---|
| 1 | `MANUAL_STEPPER ... SYNC=0` started at a stop point | stock Klipper (`PRELOAD_AT_STOP` macro) | yes, but hidden by the stop | stock firmware users, comparison |
| 2 | Lane as a **virtual G1 axis** (`G1 X.. Y.. A..`) spread by the post-processor | `background_stepper` + `parallel_preload.py --spread-axis` | none | staging that rides on print moves |
| 3 | **Coprocessor** (ESP32/RP2040 firmware or a second Klipper) | `lane_coprocessor` | none (separate timeline) | independent lane boxes, exact sensor stops |
| 4 | **No-flush plugin** (`parallel_motion`) | `background_stepper`, `BG_EXTRUDER_MOVE`, lanes | none | everything else; the default |

Approach 2 on U1: the U1 Klipper has no extra-axis support, and patching
its heavily customised toolhead would be risky. Instead, a `G1` carrying a
registered letter attaches a timing callback to the toolhead move(s) it
creates. When the planner has fixed that move's velocity profile, the
callback copies the profile, scaled by axis distance / move distance, into
the lane's trapq. The axis never limits the print move. If a move asks for
more than the axis limits allow, the remainder is carried into the next axis
moves, and finally into a background move when the axis is released. This
was verified with 8 moves plus a carry plus a background move totalling
170.001 mm (170 commanded).

## 4. Parallel logic

* **Reactor greenlets, not macros**: lane operations (stage, load, park,
  prepare head) run as reactor callbacks. They can wait for motion, heaters
  and sensors without holding the G-Code lock, while printing continues.
* **Lookahead timing callbacks**: start background motion at an exact G-Code
  position without a flush.
* **Off-host timelines**: `lane_coprocessor` (approach 3).
* **Merging in the G-Code**: `parallel_preload.py` inserts the tool plan,
  the preparation commands and optional virtual-axis staging ahead of time.

## 5. Lane / toolhead model (`parallel_lanes`)

```
 spool ─▶ lane motor ─▶ [staged sensor] ─▶ merge ─▶ [toolhead sensor] ─▶ extruder gears ─▶ nozzle
          parked            staged                         loaded (gripped)
```

* **head**: a physical extruder (U1: `extruder` … `extruder3`).
* **lane**: feeds one head through an optional merge. Drivers are
  `stepper` (`background_stepper`), `u1_feeder` (stock U1 feeder),
  `afc` / `happy_hare` / `lease` (borrowed stepper), `coprocessor`, and
  `remote`.
* **tool**: a slicer tool number. Each tool maps to one lane.

Lane states are `empty`, `parked`, `staged`, `loaded`, `busy` and `error`.

### Prepare (the key operation)

`PARALLEL_PREPARE T=n` does the most useful thing it can for tool *n*:

* **The lane's head is parked**: a full background *prepare*:
  1. check the target lane, which must have filament at its gate
  2. mute the parked head's runout sensor (otherwise the U1 would pause)
  3. if the head holds another lane: heat to `idle_unload_temp` (or skip
     this if a cutter is used), retract the head extruder (leased), and park
     the old lane
  4. stage the new lane (fast approach, then a slow seek to the staged
     sensor)
  5. feed it to the toolhead sensor (seek)
  6. *grip*: lane plus the leased head extruder push together, so the gears
     hold the filament
  7. restore the heater target and the runout sensor
* **The lane's head is the active head**: stage the lane up to its merge.
  Only the short merge → extruder distance is left for the change.

`PARALLEL_TOOL_CHANGE T=n` then does one of these:

* **another head, prepared**: runs `change_gcode` (U1: `T<head> A0`). That
  is the whole change. Counted as `changes_fast`.
* **another head, not ready**: waits for the running preparation, or runs it
  inline.
* **same head, other lane**: `unload_gcode` (tip form / cut), parks the old
  lane, loads the staged new lane, then `load_gcode`. Counted as
  `changes_inline`.

After each change, `auto_prepare` prepares the next tool of every head from
the sequence. On a U1 with 2 lanes per head, nearly every change of an
alternating print becomes a pure head swap. The post-processor's report
tells you how many changes will be same-head swaps, and how to reduce them
by placing colours that follow each other on different heads.

## 6. Safety notes

* Background unload of a parked head **heats it** (`idle_unload_temp`). With
  a toolhead cutter, use `idle_unload: cut` and `idle_unload_temp: 0`.
* Grip without heat (`grip_requires_heat: False`) pushes cold filament only
  into the gears, not into the melt zone. Keep `grip_distance` short.
* The parked head's runout sensor is muted only while a background operation
  works on it.
* A lane with a staged sensor stops by sensor. Blind distances are used only
  when no sensor is configured.
* Sensor reaction during printing on the U1: step generation runs up to
  about 2 s ahead of real time, so a seek may overshoot by up to about
  `seek_speed × 2.5 s` before it reverses back to the sensor. Place staging
  sensors at least that far before the merge (10 mm/s → 25 mm).
