# CLAUDE.md - context for AI assistants (Claude Code in VS Code)

Read this first. It explains what this repository is, how it is organised,
how to test changes, and what is still open.

## What this project is

**Klipper Parallel: move any motor while the printer prints.** It adds
*background (parallel) motion* to Klipper, which the single motion queue
normally does not allow: a `[manual_stepper]`, an extra motor, MMU lanes or
the extruder of a parked toolhead move while the print head keeps printing
without slowing down. General parallel motion is the purpose. The Snapmaker
U1 with an MMU is the worked example: a lane/toolhead manager uses the
slicer's tool plan to load the next filament into a parked head, so that a
tool change is only a head swap.

Background motion works on every Klipper printer and MCU. The firmware
image, the U1 feeders and `config/parallel/core/u1-heads.cfg` are for the U1.

Base: `Snapmaker/u1-klipper` 2.1.0, plus the Klipper patches of
`paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware` (commits
`6da3d24c..2fdcacd4`), plus Klipper Parallel (commits from `b7f2f444`).
The upstream remote is `https://github.com/Snapmaker/u1-klipper.git`.

Owner: GitHub `supercrossed`. The repository is public: no private data in
files or commits.

## Why: the problem being solved

Stock Klipper moves any auxiliary stepper (`MANUAL_STEPPER`, `FORCE_MOVE`,
AFC lanes, Happy Hare gears) via `toolhead.get_last_move_time()` /
`flush_step_generation()`. That empties the lookahead queue, so the head
stops. The step generator itself has no such limit: each stepper has its own
trapq. The only rule is to add motion before the global step generation time
reaches it. Klipper Parallel follows that rule directly.

## Architecture (new files - everything else is upstream U1 code)

| File | Role |
|---|---|
| `klippy/extras/parallel_motion.py` | **Engine.** `plan_move`/`plan_profile` (1D trapezoid planner, re-targetable). `MotionBackend` adapts to two Klipper generations: mainline (`motion_queuing.register_flush_callback`) and U1/old (inserts a hook at index 0 of `toolhead.step_generators` at `klippy:connect`). `BackgroundMotion` commits planned pieces to its own trapq in short chunks from that hook. `StepperLease` borrows existing steppers. It wraps `toolhead.set_extruder` as a toolchange interlock. Commands: `BG_EXTRUDER_MOVE`, `PARALLEL_MOTION_STATUS`. |
| `klippy/extras/background_stepper.py` | `[background_stepper]`: `BG_STEPPER` (move/seek/stop/enable/set position), `VirtualAxes` (`G1 ... A..` via toolhead lookahead *timing callbacks*, with no toolhead changes), `SYNC_EXTRUDER`. |
| `klippy/extras/parallel_sensor.py` | `[parallel_sensor]`: pin, wrapped filament sensor (`switch:`), polled attribute (`attr:`). Listeners get `(eventtime, state)`. |
| `klippy/extras/parallel_lanes.py` | `[parallel_lanes]` manager, `ParallelHead`, `ParallelLane`, lane motor drivers (`StepperMotor`, `LeaseMotor`, `U1FeederMotor`). Procedures run as reactor greenlets (`LaneOp`): `_proc_stage`, `_proc_park`, `_proc_load_to_head`, `_proc_prepare`. Plus `change_tool`, sequence handling and all `PARALLEL_*` commands. |
| `klippy/extras/parallel_manual.py` | `MANUAL_STEPPER ... BG=1` for every stock `[manual_stepper]`. Current Klipper: shares the stepper's trapq and keeps `commanded_pos` up to date. U1: swaps the trapq |
| `klippy/extras/parallel_material.py` | `[parallel_material]`: temperatures, preheat time, distances, purge per filament type. ETA based preheating, `PARALLEL_SET_MATERIAL`, `PARALLEL_TOOL_ETA`, `PARALLEL_PREHEAT`, `PARALLEL_TUNE` |
| `klippy/extras/parallel_lane.py`, `parallel_head.py` | thin `load_config_prefix` shims for the sections |
| `klippy/extras/parallel_compat.py` | runtime hooks: U1 defaults, AFC (`main`, December 2026) and Happy Hare (4.2.0, v3 fallback): staging credit for their next load, busy checks, filament data |
| `scripts/parallel_preload.py` | slicer post-processor **and** Moonraker component (`load_component`) **and** chained Moonraker metadata wrapper (`--pp-chain`) |
| `config/parallel/` | `parallel.cfg` (main file), `user/` (what users edit: variables, materials, hooks), `lanes/` (one per hardware layout), `core/` (U1 heads, macros), `examples/` (manual stepper, toolchanger with current Klipper) |
| `scripts/install_parallel.sh` | links the modules into a normal Klipper installation |
| `scripts/u1/build_extended_mod.sh` | generates `overlays/mods/supercrossed/` for the extended firmware (additive files only, no patches) |
| `scripts/u1/install_over_ssh.sh` | dev install onto a U1 running the extended firmware |
| `.github/workflows/u1-firmware.yaml` | builds two flashable U1 images (with and without AFC). A tag `v*` publishes them as a pre-release |
| `.github/workflows/parallel-tests.yaml` | all tests, also in an unmodified current Klipper |
| `docs/Parallel_*.md` | user documentation |
| `test/parallel/` | tests (see below) |

## Rules for changing the code

* **Never call** `toolhead.get_last_move_time()`, `dwell()`, `wait_moves()`
  or `flush_step_generation()` from background paths. That is the whole
  point. Only explicit, documented command-context operations may flush
  (`SYNC_EXTRUDER`, `SET_POSITION` waits instead).
* The engine hook (`on_step_gen`) and lookahead timing callbacks run where
  **pausing is forbidden**. No `reactor.pause` there.
* Motion appended to a trapq must start at or after
  `backend.last_step_gen_time() + kin_flush_delay`. `safe_start_time()`
  handles it, and a piece must never be appended in the past.
* Lane procedures run in greenlets: they may `reactor.pause` but must not
  touch the toolhead planner, except through the leased-stepper /
  background APIs.
* Must work on **both** Klipper generations. U1 Klipper loads extras
  *before* the toolhead, so look the toolhead up lazily. Snapmaker's
  `trapq_append` has an extra `line` argument (handled by `MotionBackend`).
* Read every config option in `__init__` (Klipper's unused-option check
  runs before `klippy:connect`).
* Keep U1 stock files untouched where possible. The extended-firmware mod is
  purely additive, so it survives stock firmware updates.
* Python 3 (U1 uses 3.x); match upstream Klipper style (4 spaces, 80 cols).

## How to test

| Test | Command |
|---|---|
| simulation and unit tests | `for t in test/parallel/test_*.py; do python3 $t; done` |
| **batch proof**: every step of X, Y, Z, E is identical with background motion | `python3 test/parallel/run_batch_tests.py` |
| every lane layout and example loads, macros run | `python3 test/parallel/run_config_tests.py` |
| the last two in another Klipper | add `--klipper <checkout of Klipper3d/klipper>` |

They need Linux, WSL or macOS with the Python packages of Klipper. Without
`--dict` the MCU dictionary is generated from the sources, no AVR compiler
is needed.

All of these are also VS Code tasks (**Terminal → Run Task → Parallel: …**).
`test/parallel/sim_harness.py` runs the real klippy reactor and real engine
against a fake printer with a filament path model (sensors toggle when
filament tips cross them). Extend it for new lane logic.

The upstream U1 test suite (`scripts/test_klippy.py`) is broken by
Snapmaker's own changes (requires `max_logical_extruder_num` etc.). Use the
`test/parallel/batch/*.cfg` configs as the model for U1 batch configs.

Klipper batch mode can't exercise greenlet operations (time does not advance
and waits return immediately). Use the simulation harness for those.

## Snapmaker U1 facts that matter

* 4 heads: `extruder`, `extruder1..3`, each on its own MCU (`e0..e3`, USB).
  The physical head change is `T<n> A0` (A0 = no slicer → extruder
  remapping). The config files use `PICK_EXTRUDER`, `PICK_EXTRUDER1`, ...
  instead, because AFC takes over the `T<n>` commands.
* Head filament sensors: `filament_motion_sensor e<n>_filament`. The U1
  pauses the print on a runout of **any** head, so background work on a
  parked head mutes that head's `runout_helper.sensor_enabled`.
* Stock feeders (`[filament_feed left|right]`): **one DC motor per module**
  with a swing gear (ch1 = direction A, ch2 = direction B). Feed-only. The
  two channels can't run together. Put the gear in neutral
  (`_hang_neutral`) after feeding.
* Slicer G-Code has bare `T<n>` lines and `; Change Tool X -> Tool Y`
  comments.
* Older toolhead: step generation runs up to about 2 s ahead of real time
  while printing, so commit chunks are 0.75 s and sensor seeks can overshoot
  about `seek_speed × 2.5 s` before reversing.

## Status / what is open

* v0.1.0-alpha. Tested in simulation, unit tests and the real Klipper in
  batch mode (U1 version and current Klipper). The real AFC code ran in batch
  mode, Happy Hare only as a stand-in. **Not yet run on a real printer.**
  Test plan: `docs/Parallel_Testing.md`.
* Keep the docs simple: short sentences, the general use first, the U1 as
  the example.
* Open ideas / TODO:
  - validate AFC "mode B" bookkeeping (`on_loaded_gcode` with
    `SET_LANE_LOADED`) on a multi-extruder AFC setup
  - Happy Hare 4: test with the real code, then let Klipper Parallel change
    the tools (`tool_changes: parallel` works with AFC only)
  - optional firmware-config UI toggle in the extended firmware mod
  - smarter post-processor lane assignment ("which spool on which head")
  - offer `BG_EXTRUDER_MOVE` to multiACE's `ace_bg_swap`
  - U1 feeder lanes: distance from the wheel tachometer instead of time

## Related upstream projects (for reference)

* Klipper mainline - https://github.com/Klipper3d/klipper
* Snapmaker U1 Klipper / Moonraker - https://github.com/Snapmaker/u1-klipper, https://github.com/Snapmaker/u1-moonraker
* U1 Extended Firmware (mods system, build) - https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware
* AFC-Klipper-Add-On - https://github.com/ArmoredTurtle/AFC-Klipper-Add-On
* Happy Hare - https://github.com/moggieuk/Happy-Hare
* multiACE (U1 ACE support, background swaps) - https://github.com/decay71/multiACE
