# Snapmaker U1 setup

From a stock U1 to the first print with preloaded toolheads. Klipper
Parallel is installed as an add-on ("mod") of the
[SnapmakerU1 Extended Firmware](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware).
It only adds files, no file of the printer is changed.

> Custom firmware is used at your own risk, damage is not covered by the
> warranty. Read the notes of the Extended Firmware first. **This is an
> alpha version that has not run on a real U1 yet.**

## 1. Get the firmware image

**From GitHub (recommended).** Download it from the *Releases* page, or
build it yourself: *Actions → U1 firmware → Run workflow*. There are two
images:

| Image | For |
|---|---|
| `U1_extended-parallel_...` | U1 without AFC |
| `U1_extended-afc-parallel_...` | U1 with AFC-Klipper-Add-On |

**On your own computer** (Linux or macOS with Docker):

```bash
git clone https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware.git
git clone https://github.com/supercrossed/u1-klipper-parallel.git
u1-klipper-parallel/scripts/u1/build_extended_mod.sh SnapmakerU1-Extended-Firmware
cd SnapmakerU1-Extended-Firmware
./dev.sh make firmware
./dev.sh make build PROFILE=extended-supercrossed OUTPUT_FILE=U1_parallel.bin
```

With AFC: `PROFILE=extended-afc-supercrossed`.

## 2. Flash it

1. Format a USB stick as FAT32 and copy the `.bin` file to it.
2. On the printer: *Settings → About → Firmware Version → Local Update*.
   Choose the file and confirm.

To go back, flash the official image the same way.

Keep `components.upgrade: none` in `extended/extended2.cfg` (the default).
Otherwise an update could replace this image by one without Klipper
Parallel.

**Without flashing, for testing:** if the Extended Firmware with SSH is
already running, `scripts/u1/install_over_ssh.sh <printer-ip>` copies the
files. The next firmware update removes them again.

## 3. Copy the config folder

Connect by SSH and run:

```bash
cd /home/lava/printer_data/config/extended/klipper
cp -r /usr/local/share/klipper-parallel/config/parallel .
cp parallel/parallel.cfg parallel.cfg
chown -R 1000:1000 parallel parallel.cfg
```

The firmware includes every `.cfg` file in `extended/klipper/` by itself.
You do not have to change `printer.cfg`.

From now on you can edit the files in Fluidd or Mainsail: *Configuration →
extended → klipper*.

## 4. Edit the config files

| File | What to do |
|---|---|
| `parallel.cfg` | remove the `#` in front of **one** lane layout |
| `parallel/lanes/<your layout>.cfg` | serial port, pins, motor settings, distances |
| `parallel/user/variables.cfg` | who changes the tools, where to purge |
| `parallel/user/materials.cfg` | temperatures and times, see [Materials](Parallel_Materials.md) |
| `parallel/user/hooks.cfg` | only if you want your own G-Code or have a cutter |

| Lane layout | Hardware |
|---|---|
| `u1-steppers.cfg` | own lane motors, two per head = 8 colours |
| `u1-native-plus-stepper.cfg` | U1 feeders plus one lane motor per head = 8 colours |
| `u1-afc.cfg` | AFC (Box Turtle and others), see [AFC and Happy Hare](Parallel_AFC_HappyHare.md) |
| `u1-happy-hare.cfg` | Happy Hare changes the tools, experimental, see the same page |
| `u1-emu.cfg` | one MMU with Happy Hare (EMU) on head 1, one spool on each other head = 7 colours, experimental, [see here](Parallel_AFC_HappyHare.md#one-mmu-on-one-head-with-a-filament-cutter) |

The layouts are examples. One head can have any number of lanes, for example
an 8 lane MMU on head 1: add one `[parallel_lane]` block per lane with the
same `head:` and a free tool number. Every lane needs its own motor.

Restart Klipper, then run `PARALLEL_STATUS`. It lists four heads and your
lanes.

### The words used here

```
spool → lane motor → [staged sensor] → Y-merge → [head sensor] → extruder gears → nozzle
        "parked"       "staged"                                     "loaded"
```

* **Lane**: one filament path with its motor. It belongs to one head.
* **Tool**: the filament number of the slicer. `tools: 4` in a lane means
  that it prints T4.

### Distances to measure

Mark the filament at the lane motor and push it by hand.

| Option | Measure |
|---|---|
| `staged_distance` | from the rest position to the staged sensor |
| `staged_offset` | stop this far behind (+) or before (−) that sensor. It must not block the Y-merge |
| `load_distance` | from the staging point to the sensor in the head |
| `toolhead_offset` | go on this far behind the head sensor, up to the gears |
| `unload_distance` (materials) | from the gears back behind the Y-merge |

During a print the U1 plans motor steps about 2 seconds ahead. A motor can
pass a sensor by up to `seek_speed × 2.5 s` before it comes back. With
`seek_speed: 10` keep 25 mm of free tube behind the sensor.

### Feeders of the U1

They can only push. One motor drives two channels, so only one of them can
run at a time. After feeding, the gear is moved to neutral and the extruder
of the head can pull the filament freely. That is why the Y-merge has to be
close to the head: the extruder alone has to pull the filament out of it.

### Drivers with UART

A lane motor needs its driver section like any other stepper:

```ini
[tmc2209 background_stepper lane_a0]
uart_pin: mmu:gpio20
run_current: 0.8
```

## 5. Tell the printer what is loaded

Once, and after you change filament by hand:

```gcode
PARALLEL_LANE_SET LANE=a0 STATE=loaded
PARALLEL_LANE_SET LANE=b0 STATE=parked
```

The states are kept across restarts. With AFC or Happy Hare you only need
this for `tool_changes: parallel`.

## 6. Print start, end and cancel

The Extended Firmware calls the macros `_PRINT_START_PARALLEL`,
`_PRINT_END_PARALLEL` and `_CANCEL_PRINT_PARALLEL` by itself. Nothing to
add.

## 7. Settings of the U1

The U1 has functions of its own that load or unload filament. Set this for
heads with an MMU or with more than one lane:

| Function | Set it to | Why |
|---|---|---|
| Unload the filament after the print | off for these heads | the U1 feeder would pull at the filament of the MMU |
| Continue with another head after a runout (auto refill) | off | the U1 changes to another head, Klipper Parallel does not know about it |
| Flow calibration | off for these heads | it needs a loaded filament before the print |

You find them on the touch screen. Or once in the console, not during a
print:

```gcode
SET_PRINT_PREFERENCES AUTO_REPLENISH_FILAMENT=0
SET_PRINT_PREFERENCES END_UNLOAD_FILAMENT=0,0,0,0
SET_PRINT_PREFERENCES FLOW_CALIBRATE_EXTRUDERS=0
```

The last line allows the calibration for head 0 only. Heads with several:
`FLOW_CALIBRATE_EXTRUDERS=0,2`.

## 8. Slicer

Choose the machine G-code and turn on the script that reads the tool
changes: [OrcaSlicer settings](Parallel_Slicer.md).

## 9. Test

Follow the [test plan](Parallel_Testing.md) before the first real print. It
starts without filament and ends with a
[multicolour cube](Parallel_Test_Cube.md).

## If something goes wrong

| Problem | Look at |
|---|---|
| Klipper does not start | the message names the section and option. To start without Klipper Parallel, move `parallel.cfg` out of `extended/klipper/` |
| `lane ... is in error state` | find the cause, move the filament to its rest position, then `PARALLEL_LANE_SET LANE=... STATE=parked` |
| Head 1 is picked up, cut and loaded during the change | it was parked uncut. The plan is missing: slicer script with `--replace-t`? |
| Every change is slow | the header of the sliced file says how many changes are head swaps. Put colours that follow each other on different heads |
| The swap waits for heat | increase `preheat_time` |
| A tool uses the wrong lane | `tools:` in the lane, or `PARALLEL_MAP T=4 LANE=b0` for one print |

For a report, please send the output of `PARALLEL_STATUS` and
`PARALLEL_MOTION_STATUS` and the `klippy.log`.
