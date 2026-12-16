# Klipper Parallel

**Move any motor while the printer prints, without stopping the print head.**

Klipper plans every move in one queue. When you move another motor with
`MANUAL_STEPPER` or `FORCE_MOVE`, Klipper empties that queue first, so the
print head stops and leaves a blob. This fork gives other motors a path of
their own. The print does not change by a single step.

```gcode
MANUAL_STEPPER STEPPER=my_axis BG=1 MOVE=120 SPEED=50   ; works mid-print
```

You can use it for anything: a camera slider, a brush, a spool holder, an
extra axis. It also works with an MMU: the next filament is loaded into a
parked toolhead while another one prints, so a colour change is only a toolhead
swap. That setup, on the **Snapmaker U1** with AFC, Happy Hare or your own
lane motors, is the worked example in this repository.

> **Experimental.** Tested in simulation and in real Klipper batch mode, but
> **not yet on a real U1**. Follow the [test plan](docs/Parallel_Testing.md).
>
> **Download for the U1:**
> [firmware images](https://github.com/supercrossed/u1-klipper-parallel/releases).
> Use v0.1.2 or newer: the older images can not preload a toolhead.

## About: what happens during a print

Example: toolhead 0 has one spool. Toolhead 1 has a 4 lane MMU (EMU) and a
filament cutter. The slicer's file tells the printer the order of all
filaments.

| | Toolhead 0 | Toolhead 1 | MMU |
|---|---|---|---|
| **1. Preload** | prints | parked. Heats up, takes lane 3 into its gears, cools down a bit so it does not ooze | feeds lane 3 to the toolhead |
| **2. Shortly before the change** | prints | heats up to the print temperature | |
| **3. Change** | parks | is picked up, purges, prints | |
| **4. Lane 3 is done** | | cuts the filament, because it needs another lane next time, and parks | |
| **5. Next filament** | is picked up, prints | parked. The cut filament is pulled out | pulls lane 3 back, then feeds the next lane |

Then it starts again at step 1. Steps 1, 2 and 5 run **while the other
toolhead prints**. The print only waits for the cut, the toolhead swap and the
purge, not for unloading and loading.

* Without a cutter, the parked toolhead heats up and pulls the filament out
  hot.
* The next lane needs another toolhead to print in between. If two lanes of
  the **same** toolhead follow each other, it has to unload and load while
  the print waits.
* If a preload is not finished in time, the change waits for it.
* Any number of lanes can feed one toolhead, and every toolhead can have its
  own MMU. Each lane needs its own motor.

Try it with the [multicolour cube](docs/Parallel_Test_Cube.md).

## What it can do

| You want to | Use | Guide |
|---|---|---|
| Move a motor you already have during a print | `MANUAL_STEPPER ... BG=1` | [Move a motor mid-print](docs/Parallel_Motion.md) |
| Add a motor that only works in the background | `[background_stepper]` | [Move a motor mid-print](docs/Parallel_Motion.md) |
| Turn the extruder of a parked toolhead | `BG_EXTRUDER_MOVE` | [Move a motor mid-print](docs/Parallel_Motion.md) |
| Preload filament into a parked toolhead | `[parallel_lane]` and the config folder | [U1 setup](docs/Parallel_U1_Setup.md) |
| Set temperatures and timing per filament | `[parallel_material]` | [Materials and preload](docs/Parallel_Materials.md) |
| Cut the filament before a toolhead is parked, and let the MMU load the next one | `idle_unload: cut` | [One MMU on one toolhead](docs/Parallel_AFC_HappyHare.md#one-mmu-on-one-toolhead-with-a-filament-cutter) |
| Combine it with AFC or Happy Hare | `driver: afc` / `driver: happy_hare` | [AFC and Happy Hare](docs/Parallel_AFC_HappyHare.md) |

## Start here

**Any printer with current Klipper:**

```bash
cd ~
git clone https://github.com/supercrossed/u1-klipper-parallel.git
u1-klipper-parallel/scripts/install_parallel.sh ~/klipper
```

Add `[parallel_motion]` to `printer.cfg` and restart Klipper. Your Klipper
stays as it is, the script only links the new modules into it. The MCUs do
not have to be flashed again. Then read
[Move a motor mid-print](docs/Parallel_Motion.md).

**Snapmaker U1:**

1. Download the firmware image from the
   [Releases page](https://github.com/supercrossed/u1-klipper-parallel/releases)
   and flash it from a USB stick.
2. Look up your hardware in [What do I need for my
   printer?](docs/Parallel_U1_Setup.md#what-do-i-need-for-my-printer)
3. Copy the folder [`config/parallel`](config/parallel) to the printer and
   choose your lane layout.
4. Paste one set of machine G-code into OrcaSlicer.
5. Work through the test plan.

Every step is in the [U1 setup guide](docs/Parallel_U1_Setup.md).

## Which printers?

| | Any Klipper printer | Snapmaker U1 |
|---|---|---|
| Move motors in the background | yes, with every MCU board | yes |
| Preload lanes and parked toolheads | yes, you write the tool change G-Code ([example](config/parallel/examples/mainline-toolchanger.cfg)) | yes, configs are ready |
| AFC, Happy Hare 4 | should work, not tested yet | AFC: stand-in only. Happy Hare: the real 4.2.0 code in simulation, experimental |
| Firmware image | not needed | yes |

## Documentation

* [Move a motor mid-print](docs/Parallel_Motion.md)
* [Snapmaker U1 setup: firmware, Klipper config, first
  start](docs/Parallel_U1_Setup.md)
* [OrcaSlicer settings and machine G-code](docs/Parallel_Slicer.md)
* [Materials, preheating and tuning a preload](docs/Parallel_Materials.md)
* [AFC and Happy Hare: which files to change](docs/Parallel_AFC_HappyHare.md)
* [Test print: multicolour cube](docs/Parallel_Test_Cube.md)
* [Commands](docs/Parallel_Commands.md) and [config
  options](docs/Parallel_Config_Reference.md)
* [How it works](docs/Parallel_Operations.md)
* [Test plan for real hardware](docs/Parallel_Testing.md)

## Tests

```bash
for t in test/parallel/test_*.py; do python3 $t; done   # simulation, unit tests
python3 test/parallel/run_batch_tests.py                # print is identical, step by step
python3 test/parallel/run_config_tests.py               # every example config loads
python3 test/parallel/run_happy_hare_test.py <Happy Hare folder>   # with the real Happy Hare
```

## Where the code comes from

A fork of [Snapmaker/u1-klipper](https://github.com/Snapmaker/u1-klipper)
2.1.0 with the Klipper patches of the [SnapmakerU1 Extended
Firmware](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware).
Klipper Parallel only adds files. The original Snapmaker README is
[README.U1-klipper.md](README.U1-klipper.md).

Custom firmware is used at your own risk. GPLv3, like Klipper.
