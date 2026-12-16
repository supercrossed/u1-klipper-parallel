# CLAUDE.md - context for AI assistants (Claude Code in VS Code)

Read this first. It explains what this repository is, how it is organised,
how to test changes, and what is still open. Keep it up to date when you
change the design, the tests or the status.

Quick start: read "Objectives" and "Status", run the unit tests, then look
at `klippy/extras/parallel_motion.py` (engine) and `parallel_lanes.py`
(tool preload).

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

## Objectives

In this order:

1. **General parallel motion.** Any motor with its own driver moves during a
   print, and the print does not change by one step. This is the reason for
   the project, not the MMU.
2. **Universal.** It has to work with every Klipper printer and MCU. The
   engine runs in current Klipper and in the older U1 Klipper. New features
   must not depend on the U1.
3. **The worked example: U1 plus MMU.** Own lane motors, U1 feeders, AFC,
   Happy Hare 4. Everything the user tunes is in `config/parallel/user/`.
4. **A firmware image** that can be flashed to the U1 from a USB stick.

### The reference setup

The owner's printer, use it to check design decisions:

* U1, toolhead 0 has one spool. Toolhead 1 has a 4 lane EMU with Happy Hare 4.
* The filament cutter of toolhead 1 works **only while that head is active**.
* Wanted: head 1 cuts before it is parked. While head 0 prints, the EMU pulls
  the old lane back and loads the next one into head 1. The next change is
  only a head swap.
* Config: `lanes/u1-emu.cfg`, `tool_changes: parallel`, `idle_unload: cut`.
  Test print: `docs/Parallel_Test_Cube.md`.

## Base and owner

Base: `Snapmaker/u1-klipper` 2.1.0, plus the Klipper patches of
`paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware` (commits
`5156c76b..2a145979`), plus Klipper Parallel (commits from `c23efd43`).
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
| `config/parallel/` | `parallel.cfg` (main file), `user/` (what users edit: variables, materials, hooks, print_start), `lanes/` (one per hardware layout), `core/` (U1 heads, macros), `orcaslicer/` (machine G-code: the standard U1 profile merged with Klipper Parallel, AFC, Happy Hare. `*-start-simple.gcode` calls the macros in `user/print_start.cfg` instead, both versions have to do the same), `examples/` (manual stepper, toolchanger with current Klipper) |
| `scripts/install_parallel.sh` | links the modules into a normal Klipper installation |
| `scripts/u1/build_extended_mod.sh` | generates `overlays/mods/supercrossed/` for the extended firmware (additive files only, no patches) |
| `scripts/u1/install_over_ssh.sh` | dev install onto a U1 running the extended firmware |
| `.github/workflows/u1-firmware.yaml` | builds two flashable U1 images (with and without AFC). A tag `v*` publishes them as a pre-release with `docs/Parallel_Release_Notes.md` as text. Before the tag, rename "Next version (unreleased)" there to "New in v...", or the release job stops |
| `.github/workflows/parallel-tests.yaml` | all tests, also in an unmodified current Klipper |
| `docs/Parallel_*.md` | user documentation |
| `test/parallel/` | tests (see below) |

## How a tool change works

`PARALLEL_TOOL_CHANGE T=n` → `ParallelLanes.change_tool()`:

1. **Other head** (`_change_other_head`): wait for its preload. Loaded →
   "fast". Not loaded → prepare it now, "inline". Holds an uncut filament of
   another lane (`needs_active_unload()`) → swap first, then change the lane
   on the active head.
2. `_swap_head`: `_leave_head` cuts if the tool plan says that the head needs
   another lane at its next use (`_next_use`), then tells Happy Hare
   "unloaded", runs `change_gcode`, tells Happy Hare "loaded" for the new
   head, runs `arrival_gcode`.
3. **Same head** (`_change_same_head`): `unload_gcode`, lane parks, new lane
   loads, `load_gcode`. Always inline.
4. `prepare_next()` starts the preloads for the next tools of the plan.

State that survives a restart (`parallel_lanes.json`): lane states,
`head.needs_prime` (new filament, has to be purged), `head.needs_grip` (the
filament is at the toolhead sensor, but the extruder gears do not have it yet),
`head.cut`, `head.pulled` (how far an aborted unload got), `head.residue`,
`lane.in_path` (between merge and toolhead), and the plan (sequence, index,
materials, print file). `change_tool` restores the plan when its sequence is
empty and the file is the same (power loss). A lane is only ready if it is
`loaded` **and** not `needs_grip`.

A failed `PARALLEL_TOOL_CHANGE` gets `action='pause'` on the U1 (its
`CommandError` is a `CodedException`): the U1 pauses and runs the line again
after `RESUME`. Current Klipper stops the print.

`idle_unload` per head: `retract` (hot, while parked), `cut` (cut before
parking, then pulled cold), `none`. The cut is the macro
`_PARALLEL_USER_TIP`, called by `_PARALLEL_LEAVE`.

`tool_changes`: `framework` = AFC / Happy Hare change the tools, lanes are
`stage_only`. `parallel` = this module does, and tells them what is loaded
(`parallel_compat`: `note_loaded`, `note_unloaded`, `note_active`). Happy
Hare knows only one loaded gate, so it is told "unloaded" while its head is
parked, and its runout monitoring is off during that time.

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
* **TMC drivers:** on the first enable Klipper reads the phase offset after
  `toolhead.wait_moves()`, which stops the print. Every motor that moves in
  the background needs `pm.avoid_enable_stall(stepper)`.
* `MCU_stepper.set_stepper_kinematics()` calls `self.set_trapq()`. The guard of
  a lease (`StepperLease._make_guard`) must let our own calls pass
  (`in_call`).
* Stand-ins in `sim_harness.py` have to behave like the real object, also in
  what they call themselves. Batch mode never waits. Anything that can wait for
  itself needs a case in `test_real_stepper.py`.
* A `BG_STEPPER` G-Code axis may only write to the trapq while nothing of its
  own is `pending`.
* The U1 keeps a toolhead as the active extruder after `PARK_EXTRUDER`
  (`ParallelHead.is_parked()`), and its start macro picks up every toolhead
  before the first `PARALLEL_TOOL_CHANGE`. So the first change of a print is
  never a "noop" (`_use_active_lane`).
* Heater requests of others always win: `note_heater_request`,
  `note_heaters_off`. `cool_to()` never heats.
* Moonraker creates its components in random order. Anything that depends on
  another one belongs into `component_init()`.
* `[manual_stepper]` on current Klipper shares its trapq with us. After a
  background move `commanded_pos` has to be right, or the next stock move
  starts at the wrong position and Klipper shuts down.
* Happy Hare calls `toolhead.unregister_step_generator()`, which the U1 does
  not have. `parallel_compat.add_missing_toolhead_methods()` adds it.
* Happy Hare's macros `T0`... have the names of the U1's head commands.
  `parallel_compat.share_tool_commands()` keeps both: `T1` macro, `T1 A0`
  head.
* The first tool of a print is picked up before Z is homed (U1 start
  G-code): no Z move in the macros unless Z is homed.
* Do not change stock Klipper code for a printer specific feature. If a user
  has to adapt it, it belongs into a macro in `config/parallel/user/`.
* The user must not have to tell us what AFC or Happy Hare loaded or
  unloaded: `FrameworkCompat._mirror` copies it every second.
  `lane.framework_loaded` tells an unload by the framework from "unloaded"
  that we told Happy Hare ourselves.
* An operation can be aborted in every phase (`CANCEL_PRINT`), and the next
  print starts from there, also after a restart. The mirror must not turn a
  `LANE_ERROR` of ours into "loaded".
* A framework syncs its lane motor when it is told "loaded". So
  `_push_into_head` tells it **before** `load_gcode`, and
  `_follows_extruder()` says if we still have to move the lane.
* AFC `load_to_hub` (default on): a lane rests `hub_clear_move_dis` (65 mm by
  default) before the hub, not in its lane. AFC's `dist_hub` is the way to this
  place, not to the hub sensor. Distances go through `rest_offset` /
  `_staged_point()`, and AFC's `loaded_to_hub` has to be right after every
  move of ours (`note_parked`).
* AFC virtual hub (EMU, `switch_pin: virtual`): the hub state is "any load
  switch of its lanes". Lanes rest `hub_clear_move_dis` behind their own load
  switch (`raw_load_state`), and park there (`park_sensor`). No staging in
  `framework` mode (`may_stage`): a lane past its switch blocks AFC's tool
  change. `hub: direct`: a lane parks on its load switch.
* AFC's `drip_move` reads a print time before it swaps the kinematics, so
  `do_homing_move` and `_move` of an AFC lane wait for our operation first.
* Happy Hare watches the sensors of **all** gates during a print. Every
  operation that moves a lane mutes them (`note_moving`), from
  `LaneOp.begin_lane` to half a second after its end.
* Standby temperature only if the print temperature is known, or nothing heats
  the toolhead again. `PAUSE` of the U1 stores the targets, also ours
  (`note_paused_heat`).
* `prepare()` follows the plan: it never throws out the lane that a toolhead
  prints next. The slicer script may ask for a later one
  (`ScriptPrepareTest`).
* Happy Hare 4 names its files per unit: `mmu/base/mmu_hardware_unit0.cfg`.
* No digits in macro names (`U1_START` arrives as the command `U1`): Klipper
  splits a command at the first digit.
* Python 3 (U1 uses 3.x); match upstream Klipper style (4 spaces, 80 cols).

## How to test

| Test | Command |
|---|---|
| simulation and unit tests | `for t in test/parallel/test_*.py; do python3 $t; done` |
| the engine with the real `MCU_stepper` and C helper (part of the line above) | `python3 test/parallel/test_real_stepper.py` |
| **batch proof**: every step of X, Y, Z, E is identical with background motion | `python3 test/parallel/run_batch_tests.py` |
| every lane layout and example loads, macros run | `python3 test/parallel/run_config_tests.py` |
| the last two in another Klipper | add `--klipper <checkout of Klipper3d/klipper>` |
| the real Happy Hare 4 with one EMU on head 1, and three on heads 1 to 3 | `python3 test/parallel/run_happy_hare_test.py <checkout of Happy-Hare>` |

Which test for which change:

| You changed | Run |
|---|---|
| engine, manual stepper, background stepper | `test_parallel.py`, `test_real_stepper.py`, `test_manual.py`, batch proof in **both** Klipper versions |
| lanes, tool change, cutting | `test_lanes.py`, `test_change.py` (errors, print end, U1 heater queue, tip shaping, plan after a restart), `test_compat.py` (`HappyHareParkedHeadTest` is the reference setup, `test_cube` the test print, `test_three_mmus` an MMU on three heads) |
| AFC / Happy Hare code | `test_compat.py`, `run_happy_hare_test.py` |
| materials, preheating | `test_material.py` |
| slicer script | `test_postprocess.py` |
| machine G-code in `orcaslicer/` | `run_config_tests.py --only orcaslicer`: runs it through the script into klippy and compares the standard with the simple start |
| macros or config files | `run_config_tests.py`. A new lane layout has to be added there |
| commands or options | update `docs/Parallel_Commands.md` and `docs/Parallel_Config_Reference.md` |

They need Linux, WSL or macOS with the Python packages of Klipper. Without
`--dict` the MCU dictionary is generated from the sources, no AVR compiler
is needed.

All of these are also VS Code tasks (**Terminal → Run Task → Parallel: …**).
`test/parallel/sim_harness.py` runs the real klippy reactor and real engine
against a fake printer with a filament path model (sensors toggle when
filament tips cross them). Extend it for new lane logic.

The U1's Klipper does not compile `klippy/chelper/c_helper.so` by itself, the
firmware brings it along. The tests build it (`build_c_helper()` in
`make_test_dict.py`).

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
* OrcaSlicer's U1 profiles (`Snapmaker U1 (0.x nozzle)`) override the machine
  G-code of `fdm_U1`. Start G-code 20260128, change filament 20260607, end
  20260605. If they change, merge the changes into `orcaslicer/`.
* Power loss recovery (`virtual_sdcard.py`) reads `PRINT_START`,
  `SET_PURIFIER_MODE`, `G90`, `M83`, `T<n>` and others from the print file, not
  from macros. They have to stay in the slicer G-code. Recovery with
  `PARALLEL_TOOL_CHANGE` is not tested. It only knows `T<n>`, so
  `change_tool` forces a snapshot after each change (`pl_next_save_line`).
* The U1 heats only `max_heating_extruders` (2) nozzles at the same time, the
  others wait in `pending_extruders`. Background heat waits in
  `mgr.deferred_heat` so a slot stays free for the printing toolhead
  (`_must_defer_heat`, `_make_heater_room`). `_make_heater_room` runs before
  the request, because M109 waits inside `set_temperature`. A deferred target
  counts as the target (`heater_target`), so cooling cancels it.
  `sim_harness.FakeU1Heaters` is the stand-in (it also waits like M109).
* Stock macros that move filament by themselves: `SM_PRINT_AUTO_FEED`,
  `SM_PRINT_FLOW_CALIBRATE`, `SM_PRINT_PREEXTRUDE_FILAMENT` (once per tool and
  print, also called by `_PARALLEL_ARRIVAL` with `PREEXTRUDE_INDEX`, the index
  that `extruder_map_table` maps to the toolhead, and by the print start
  through `_PARALLEL_PRIME_FIRST`, which skips a filament the first change has
  purged),
  `SM_PRINT_END_AUTO_UNLOAD_FILAMENT`. `PAUSE` cools every head to 40 °C,
  `RESUME` picks the head with `T<n> A0`.
* Two mainboards: `printer.cfg` (v1) and `printer_v2.cfg` (`gd32h757`). The
  extended firmware adds `[include extended/klipper/*.cfg]` to the second one
  only from `v2.1.2-paxx12-25`, which is the pin in `u1-firmware.yaml`. Its
  `develop` branch is stock 2.2.0, whose Klipper source is not published:
  do not move the pin there before it is checked on a printer.
* Slicer G-Code has bare `T<n>` lines and `; Change Tool X -> Tool Y`
  comments.
* Older toolhead: step generation runs 1 to 2 s ahead of real time while
  printing, during `G4` as long as the dwell. The engine commits only
  `chunk_time` (0.1 s) past it, and in the slow window of a seek never more
  than `seek_max_overshoot` (10 mm) ahead of the real motor position: it
  stops and waits (`_limit_seek`). A sensor that switches before the slow
  window is passed at full speed, the engine warns.
* The owner guard stops the background job, waits only for committed
  motion (20 s at most, then it takes the stepper by force) and the
  operation fails (lane in error). Until that operation has ended the lease
  refuses `acquire()` (`block_until_free`).
* A toolhead activation waits for a job on that toolhead: up to
  `wait_timeout` for the operation, then `guard_timeout` for the move. On
  the U1 this wait is in `cmd_SWITCH_EXTRUDER` (wrapped per extruder),
  before the pick. After the pick `set_extruder` never raises and does not
  wait long: it stops the job (`STOP_WAIT_TIME`, 10 s). `M84` waits up to
  2 min, then stops all background motion.

## Status / what is open

* v0.1.3-alpha in `main`, December 2026: the fixes of an external review.
  v0.1.0 and v0.1.1 could not preload on
  a real printer: a lease waited for itself. The simulation had a simplified
  stepper and batch mode skips every wait, so no test showed it.

| What | State |
|---|---|
| Background motion, U1 Klipper and current Klipper | batch proof passes: the steps of the print are identical |
| Lanes, preload, cutting, materials, slicer script | simulation and unit tests pass |
| Happy Hare 4.2.0 | the real code loads and is told the right state in batch mode. The moves are tested with a stand-in |
| AFC (`main`, December 2026) | the real code was run in batch mode by hand. The unit tests use a stand-in, there is no CI job with the real AFC |
| `scripts/install_parallel.sh` | the CI job `current-klipper` runs it on Linux, passes |
| OrcaSlicer machine G-code (U1) | the Klipper Parallel start runs in the simulated U1, with stand-ins for the U1's own macros. AFC and Happy Hare: only checked that every U1 command exists |
| GitHub workflows, firmware image | both run and pass, the two images are built. **Not flashed yet** |
| Any real printer | **not run yet**. Test plan: `docs/Parallel_Testing.md` |

* Words in the docs, config comments and messages: **toolhead** (not head)
  for the physical one, **lane** for a filament of an MMU, **T number** for
  the number in the G-Code. Not "tool 4". "Tool change" is fine. Options,
  commands and code keep `head`, `tools`, `HEAD=`.
* The table "What do I need for my printer?" in `Parallel_U1_Setup.md` has
  every choice per hardware. Slicer G-code is called **set A** (Klipper
  Parallel), **B** (AFC), **C** (Happy Hare). Use the same names everywhere.
* Keep the docs simple: short sentences, the general use first, the U1 as
  the example.
* Next steps:
  1. Flash and test the image.
  2. Work through `docs/Parallel_Testing.md` on the U1, then the cube with
     the reference setup. Measure the distances in `lanes/u1-emu.cfg`: the
     values there are guesses.
  3. Check on the U1: position of the cutter, `unload_distance` after a cut,
     Happy Hare's `MMU_RECOVER` messages during a print.
  4. Test the engine on a printer with current Klipper.
* Open ideas / TODO:
  - validate AFC "mode B" bookkeeping (`on_loaded_gcode` with
    `SET_LANE_LOADED`) on a multi-extruder AFC setup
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
