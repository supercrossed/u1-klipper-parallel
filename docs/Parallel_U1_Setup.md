# Snapmaker U1 setup

From a stock U1 to the first print with preloaded toolheads. Klipper Parallel
is installed as an add-on ("mod") of the [SnapmakerU1 Extended
Firmware](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware).
It only adds files, no file of the printer is changed.

> Custom firmware is used at your own risk, damage is not covered by the
> warranty. Read the notes of the Extended Firmware first. **This is an
> alpha version that has not run on a real U1 yet.**

## What do I need for my printer?

Find your hardware here. The row has every choice you make in this guide.

| Your filaments | Image | Lane layout (step 4) | `tool_changes` (step 4) | Slicer (step 8) |
|---|---|---|---|---|
| **Happy Hare MMU (EMU) on one toolhead, single spools on the others** | without AFC | `u1-emu.cfg` | `parallel` | set A, `--replace-t` |
| Happy Hare MMUs on several toolheads | without AFC | `u1-emu.cfg`, [more lanes](Parallel_AFC_HappyHare.md#mmus-on-several-toolheads) | `parallel` | set A, `--replace-t` |
| AFC units (Box Turtle) on two or more toolheads | with AFC | `u1-afc.cfg` | `parallel` | set A, `--replace-t` |
| AFC with an EMU (virtual hub) | with AFC | `u1-afc-emu.cfg` | `parallel` | set A, `--replace-t` |
| AFC unit on one toolhead, single spools on the others | with AFC | `u1-afc.cfg`, [changed for one unit](Parallel_AFC_HappyHare.md#one-afc-unit-single-spools-on-the-others) | `parallel` | set A, `--replace-t` |
| Own lane motors | without AFC | `u1-steppers.cfg` | not used | set A, `--replace-t` |
| U1 feeders plus one lane motor per toolhead | without AFC | `u1-native-plus-stepper.cfg` | not used | set A, `--replace-t` |
| AFC, all filaments on one toolhead | with AFC | `u1-afc.cfg` | `framework` | set B, without `--replace-t` |
| Happy Hare, all filaments on one toolhead | without AFC | `u1-happy-hare.cfg` | `framework` | set C, without `--replace-t` |

* `parallel`: Klipper Parallel changes toolheads and lanes. While one toolhead
  prints, the next filament is loaded completely into a parked one. This is
  the full preload.
* `framework`: AFC or Happy Hare changes the filament as before. Klipper
  Parallel only moves the next one closer.
* The choices of a row belong together. Do not mix rows.
* A filament cutter in a toolhead needs one more setting:
  [One MMU on one toolhead](Parallel_AFC_HappyHare.md#one-mmu-on-one-toolhead-with-a-filament-cutter).

Happy Hare or AFC has to work by itself before you add Klipper Parallel.

## 1. Get the firmware image

**From GitHub (recommended).** Download it from the
[Releases page](https://github.com/supercrossed/u1-klipper-parallel/releases).
There are two images:

| Image | For |
|---|---|
| `U1_extended-parallel_...` | U1 without AFC |
| `U1_extended-afc-parallel_...` | U1 with AFC-Klipper-Add-On |

The images are based on Extended Firmware `v2.1.2-paxx12-25` (stock firmware
2.1.2). U1s with the newer mainboard (`gd32h757`, Klipper config
`printer_v2.cfg`) need this version, or a newer release that is still based
on stock 2.1.2. The images up to v0.1.2-alpha
are older: Klipper does not start on these printers. Stock firmware 2.2.0 is
not supported yet.

**Build it on GitHub.** Make a fork of this repository, then in your fork:
*Actions → U1 firmware → Run workflow*.

**Build it on your own computer** (Linux or macOS with Docker):

```bash
git clone -b v2.1.2-paxx12-25 https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware.git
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

**Update to a newer image:**

1. Flash it the same way. Your config files stay as they are, so do not repeat
   step 3.
2. Replace only the folder `core/`. It has none of your settings:

   ```bash
   cd /home/lava/printer_data/config/extended/klipper
   cp -r /usr/local/share/klipper-parallel/config/parallel/core parallel/
   chown -R 1000:1000 parallel
   ```
3. With AFC: turn on *Enable AFC-Klipper-Add-On Plugin* again
   ([AFC, step 1](Parallel_AFC_HappyHare.md#1-install)), an update turns it
   off. With Happy Hare: install it again.
4. Read the [release notes](Parallel_Release_Notes.md). They say if one of your
   files needs a change.

**Go back to another firmware:** first move
`extended/klipper/parallel.cfg` to another folder and delete
`extended/moonraker/parallel_preload.cfg`. Otherwise Klipper and Moonraker
look for modules that are not there any more. Then flash the other image the
same way.

Keep `components.upgrade: none` in `extended/extended2.cfg` (the default).
Otherwise an update could replace this image by one without Klipper
Parallel.

**Without flashing, for testing:** if the Extended Firmware with SSH is
already running, `scripts/u1/install_over_ssh.sh <printer-ip>` copies the
files and restarts Klipper and Moonraker. The next firmware update removes
them again. With the newer mainboard (`printer_v2.cfg`) the Extended Firmware
has to be `v2.1.2-paxx12-25`, or a newer release that is still based on
stock 2.1.2 (not 2.2.0).

## 3. Copy the config folder

Only for the first installation. It would overwrite your settings later.

1. On the printer: *Settings → Maintenance → Advanced Mode*, turn it on and
   restart the printer.
2. Open `http://<printer-ip>/firmware-config` in a browser and turn on *SSH
   access*. It is off by default.
3. Connect with `ssh root@<printer-ip>`. The login is in the [SSH guide of the
   Extended
   Firmware](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware/blob/develop/docs/ssh_access.md).
4. Run:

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
| `parallel/user/variables.cfg` | who does the tool changes, where to purge |
| `parallel/user/materials.cfg` | temperatures and times, see [Materials](Parallel_Materials.md) |
| `parallel/user/hooks.cfg` | only if you want your own G-Code or have a cutter |
| `parallel/user/print_start.cfg` | only with the [simple start G-code](Parallel_Slicer.md#standard-or-simple-start-g-code) |

The [table at the top](#what-do-i-need-for-my-printer) says which layout and
which `tool_changes` you need.

| Lane layout | Hardware |
|---|---|
| `u1-steppers.cfg` | own lane motors, two per toolhead = 8 colours |
| `u1-native-plus-stepper.cfg` | U1 feeders plus one lane motor per toolhead = 8 colours |
| `u1-afc.cfg` | AFC (Box Turtle and others), see [AFC and Happy Hare](Parallel_AFC_HappyHare.md) |
| `u1-afc-emu.cfg` | AFC with an EMU (virtual hub): 5 lanes, two on toolhead 0, one on each other toolhead, see [AFC with an EMU](Parallel_AFC_HappyHare.md#afc-with-an-emu-virtual-hub) |
| `u1-happy-hare.cfg` | Happy Hare does the tool changes, experimental, see the same page |
| `u1-emu.cfg` | one MMU with Happy Hare (EMU) on toolhead 1, one spool on each other toolhead = 7 colours, experimental, [see here](Parallel_AFC_HappyHare.md#one-mmu-on-one-toolhead-with-a-filament-cutter) |

The layouts are examples. One toolhead can have any number of lanes, for example
an 8 lane MMU on toolhead 1: add one `[parallel_lane]` block per lane with the
same `head:` and a free T number. Every lane needs its own motor.

Restart Klipper, then run `PARALLEL_STATUS`. It lists four toolheads and your
lanes.

### The words used here

```
spool → lane motor → [staged sensor] → Y-merge → [toolhead sensor] → extruder gears → nozzle
        "parked"       "staged"                                     "loaded"
```

* **Toolhead**: one of the four print heads of the U1, toolhead 0 to 3. In the
  config files `extruder` is toolhead 0, `extruder1` is toolhead 1. The option
  is called `head`.
* **Lane**: one filament of an MMU, with its own motor. Happy Hare calls it a
  gate. A lane belongs to one toolhead, a toolhead can have many lanes.
* **T number**: the number of a filament in the G-Code. `T4` is filament 5 in
  OrcaSlicer. `tools: 4` in a lane means that this lane is T4. It is **not** the
  number of a toolhead.
* **Parked toolhead**: another toolhead is picked up. If all four are in their
  docks (`PARK_EXTRUDER`), the last one still counts as active. Klipper
  Parallel does not preload it until you pick up another one.
* **Tool change**: the change from one T number to the next. It is a toolhead
  swap, or a lane change if both lanes feed the same toolhead.

### Distances to measure

Mark the filament at the lane motor and push it by hand.

| Option | Measure |
|---|---|
| `staged_distance` | from the rest position to the staged sensor |
| `staged_offset` | stop this far behind (+) or before (−) that sensor. It must not block the Y-merge |
| `load_distance` | from the staging point to the sensor in the toolhead |
| `toolhead_offset` | go on this far behind the toolhead sensor, up to the gears |
| `unload_distance` (materials) | from the gears back until the filament is out of them. The lane motor pulls it the rest of the way. Lane on a U1 feeder: back behind the Y-merge, the feeder can not pull |

During a print the U1 plans motor steps 1 to 2 seconds ahead, during a
`G4` even longer. Steps that are planned can not be taken back. So in the
slow part of a seek (`seek_window`) the motor never runs more than
`seek_max_overshoot` (10 mm) ahead of where it really is. If needed it
stops and waits a moment, so the seek can be slower while the U1 prints.
Keep about 15 mm of free tube behind each sensor.

If a sensor switches before the slow part, the motor is still fast and can
run on for up to 160 mm. The console then shows "sensor reached ... before
the slow seek window". Measure the distance again or use a longer
`seek_window`.

### Feeders of the U1

They can only push. One motor drives two channels, so only one of them can
run at a time. After feeding, the gear is moved to neutral and the extruder
of the toolhead can pull the filament freely. That is why the Y-merge has to be
close to the toolhead: the extruder alone has to pull the filament out of it.

### Drivers with UART

A lane motor needs its driver section like any other stepper:

```ini
[tmc2209 background_stepper lane_a0]
uart_pin: mmu:gpio20
run_current: 0.8
```

## 5. Check what is loaded

Klipper Parallel keeps track of every lane by itself, during a print and
across restarts. `PARALLEL_STATUS` shows what it knows.

| Your lanes | What you have to do |
|---|---|
| AFC or Happy Hare | nothing. Load and unload as always. Klipper Parallel reads the state from them |
| One spool per toolhead | nothing, the lane has `initial_state: loaded` |
| Several lanes per toolhead with own motors or U1 feeders | **once** after the installation, if a toolhead already has filament: tell which lane it is. Nobody else knows it |

```gcode
PARALLEL_LANE_SET LANE=a0 STATE=loaded
```

All other lanes start as `parked`. You never need this command for a normal
filament change. Use it only if the state is wrong, for example after you
pulled a filament out by hand or after a jam.

### Change a spool

**AFC, Happy Hare:** as always, with their commands or buttons. During a
pause, first move the lane back if `PARALLEL_STATUS` shows it as `staged`:
`PARALLEL_LANE_PARK LANE=gate1 WAIT=1`. At the end of a print this happens by
itself.

**Own lane motors:**

1. `PARALLEL_STATUS`: is the lane `parked`? Then go on with step 3.
2. It is `loaded`: load another lane of this toolhead, then the old one goes
   back to its rest position. Pick up another toolhead first
   (`PICK_EXTRUDER1`), then
   `PARALLEL_HEAD_PREPARE HEAD=extruder LANE=b0 WAIT=1`. It is `staged`:
   `PARALLEL_LANE_PARK LANE=a0 WAIT=1`.
3. Pull the old filament out and push the new one in, up to the rest
   position. You do not have to tell the printer.

## 6. Print start, end and cancel

The Extended Firmware calls the macros `_PRINT_START_PARALLEL`,
`_PRINT_END_PARALLEL` and `_CANCEL_PRINT_PARALLEL` by itself. Nothing to
add.

## 7. Settings of the U1

The U1 has functions of its own that load or unload filament. Set this for
toolheads with an MMU or with more than one lane:

| Function | Set it to | Why |
|---|---|---|
| Unload the filament after the print | off for these toolheads | the U1 feeder would pull at the filament of the MMU |
| Continue with another toolhead after a runout (auto refill) | off | the U1 changes to another toolhead, Klipper Parallel does not know about it |
| Flow calibration | off for these toolheads | it needs a loaded filament before the print |

You find them on the touch screen. Or once in the console, not during a
print:

```gcode
SET_PRINT_PREFERENCES AUTO_REPLENISH_FILAMENT=0
SET_PRINT_PREFERENCES END_UNLOAD_FILAMENT=[0,0,0,0]
SET_PRINT_PREFERENCES FLOW_CALIBRATE_EXTRUDERS=0
```

The last line allows the calibration for toolhead 0 only. Toolheads with
several: `FLOW_CALIBRATE_EXTRUDERS=0,2`.

## 8. Slicer

Turn on the script that reads the tool changes, and paste **one** set of
machine G-code (A, B or C, see the [table at the
top](#what-do-i-need-for-my-printer)): [OrcaSlicer
settings](Parallel_Slicer.md).

## 9. Test

Follow the [test plan](Parallel_Testing.md) before the first real print. It
starts without filament and ends with a
[multicolour cube](Parallel_Test_Cube.md).

## If something goes wrong

| Problem | Look at |
|---|---|
| Klipper does not start | the message names the section and option. To start without Klipper Parallel, move `parallel.cfg` out of `extended/klipper/` |
| `lane ... is in error state`, also with `blocks the way to toolhead` | the filament stopped somewhere on its way, for example because a print was cancelled during a preload. Find the cause. With the toolhead parked, try `PARALLEL_LANE_PARK LANE=...`. If that does not work: move the filament back by hand, then `PARALLEL_LANE_SET LANE=... STATE=parked` |
| Toolhead 1 is picked up, cut and loaded during the change | it was parked uncut. The plan is missing: slicer script with `--replace-t`? |
| Every change is slow | the header of the processed file says how many changes are toolhead swaps (needs `--printer-cfg`, see [OrcaSlicer](Parallel_Slicer.md#1-turn-on-the-script)). Put colours that follow each other on different toolheads |
| The swap waits for heat | increase `preheat_time` |
| `the heaters were turned off` | somebody sent `TURN_OFF_HEATERS` during a preload, also the end of a print. The preload stops, nothing heats again by itself |
| `T4 mapped to lanes ... and ...` | two lanes have the same number in `tools:` |
| A T number uses the wrong lane | `tools:` in the lane, or `PARALLEL_MAP T=4 LANE=b0` for one print |

For a report, please send the output of `PARALLEL_STATUS` and
`PARALLEL_MOTION_STATUS` and the `klippy.log`.
