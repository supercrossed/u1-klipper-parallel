# Klipper Parallel

**Early alpha: tested in simulation and in real Klipper
batch mode, not yet on a real Snapmaker U1.** Use it only if you are ready to
stop the printer by hand, and follow `docs/Parallel_Testing.md` step by step
before you print.

## Next version (unreleased)

Background motion:

* A background move hands over only 0.1 s in advance, so it stops faster
* A sensor seek passes the sensor by at most `seek_max_overshoot` (10 mm),
  also while the U1 prints or waits in a `G4`
* If AFC or Happy Hare takes back its motor during a background move, the
  move stops and the lane is marked as an error. It no longer waits up to
  5 minutes
* A toolhead change, `M84` and the idle timeout wait for background moves,
  but not forever
* Klipper Parallel checks at the start that the Klipper of the printer has
  what it needs, and stops with a message if not
* Background motors with a TMC driver: the driver phase is set to 0, not
  read. Do not use them with `endstop_phase`

Preload and tool change:

* A failed tool change pauses the print on the U1. `RESUME` tries it again
* Print end: the nozzle no longer waits on the part for a running preload
* The U1 heats only two nozzles at once: a preload never makes the printing
  toolhead wait for its heat
* `idle_unload: retract` shapes the tip before the pull
  (`idle_unload_tip_moves`)
* No print temperature known: the toolhead is heated to the load temperature
* The first filament is no longer purged twice at the print start
* The purge macros of the U1 no longer leave the acceleration at 10000
* The U1's prime command gets the index of the toolhead, not the T number
* The plan of the print survives a power loss
* `PARALLEL_WAIT`: one timeout for all, `ERROR=0` gives only a message
* `PARALLEL_TOOL_CHANGE PURGE_LENGTH=`, and `--replace-t` keeps the
  parameters of a `T` line

AFC:

* New lane layout `lanes/u1-afc-emu.cfg` for AFC with an EMU (virtual hub)
* Lanes on a virtual hub or `hub: direct` park on their load switch, like
  AFC does
* AFC lanes use AFC's `long_moves_accel` if `accel` is not set
* AFC's own lane moves wait for a background move of that lane

Firmware image:

* Based on Extended Firmware `v2.1.2-paxx12-25` (stock firmware 2.1.2). U1s
  with the newer mainboard (`gd32h757`, `printer_v2.cfg`) need it: with the
  older images Klipper does not start there. Stock firmware 2.2.0 is not
  supported yet
* `scripts/u1/install_over_ssh.sh` also restarts Moonraker, and says how to
  turn on the slicer script on the printer
* Test plan: check that the extruder motors of parked toolheads stay on
  (`vref_sw_pin`)

**Update:** flash the image, then replace `core/` in your config folder, see
"Update to a newer image" in `docs/Parallel_U1_Setup.md`.

## New in v0.1.2-alpha

> **Do not use the images v0.1.0 and v0.1.1 for a preload.** On a real printer
> every background move of a parked toolhead, an AFC lane or a Happy Hare gear
> waited 5 minutes for itself and then failed. The simulation did not show it.
> `MANUAL_STEPPER ... BG=1` and `[background_stepper]` did work.

Fixed, background motion:

* Borrowed motors (parked extruders, AFC, Happy Hare) work. There is now a test
  with the real step generation of Klipper
* `STOP=1` also stops a move with `DELAY=` that has not started yet
* A G-Code axis (`GCODE_AXIS=`) that moved alone and then together with the
  print could shut Klipper down
* A command with `WAIT=1` ends if the printer shuts down

Fixed, preload:

* The first filament of a print is purged if it was loaded but never purged, and
  Happy Hare is told about it
* A toolhead that was still at its print temperature did not cool down to
  `standby_temp` after a preload
* No preheating during a pause. `TURN_OFF_HEATERS` also stops the heat of a
  running preload
* A cut with a cold nozzle (start of a print) heats the toolhead first
* A preload that stopped just before the extruder gears took the filament
  (`TURN_OFF_HEATERS`, `PARALLEL_CANCEL`) was seen as finished, and the next tool
  change printed without filament
* A preload that stopped while it pulled the old filament out: the next print
  could start with this toolhead and without filament. Now the tool change
  stops with an error, or pulls only the rest
* A lane that stopped between the Y-merge and the toolhead blocks this toolhead
  for the other lanes, until you move it back
* U1 feeder: it helps to push the filament into the gears on the active
  toolhead too
* The purge temperature counts the filament that is really left in the nozzle
* Lane change on a toolhead that is parked but still active (U1): it is picked
  up first
* After a pause during a preload, the parked toolhead stayed hot until its next
  use
* `standby_temp` is only used if the print temperature is known

Fixed, AFC and Happy Hare:

* AFC: after a lane change on the same toolhead, the old lane motor was still
  synced to the extruder and the new one was not
* AFC with `load_to_hub: True` (its default): a lane that waited at the hub could be
  pushed into the tube that another lane uses
* AFC: staged lanes were forgotten after a restart
* Happy Hare: with MMUs on several toolheads, a preload could look like a runout
  and pause the print

Fixed, slicer script:

* Text such as `M117 Version 1.2.3` stopped the script
* Large files: needs much less memory, and Moonraker no longer stops it after
  20 seconds
* Works with Happy Hare's `[mmu_server]` in every order
* `--force` is gone, it wrote every command twice

New: `!name` inverts every sensor, also a `[parallel_sensor]`.

**Update:** flash the image, then replace `core/` in your config folder, see
"Update to a newer image" in `docs/Parallel_U1_Setup.md`. With AFC, turn on
*Enable AFC-Klipper-Add-On Plugin* again. Remove `--force` if you use it.

## New in v0.1.1-alpha

* **Simple print start for the U1.** OrcaSlicer calls one macro, homing,
  cleaning and bed mesh are in `user/print_start.cfg` on the printer. The long
  start G-code, based on the one of Snapmaker, is still there. Take one of the two
* Fixed: the slicer script could throw a lane out of a parked toolhead
  although the next change needed it
* Fixed: an `MMU_UNLOAD` or an unload by AFC was not noticed if Klipper
  Parallel had loaded the lane
* The docs now have one table that says what you need for your hardware, and
  one that says which G-code belongs into OrcaSlicer (set A, B or C)
* Same words everywhere: toolhead, lane, T number

**Update from v0.1.0-alpha:** your config files stay as they are. Only for
the simple print start: copy `user/print_start.cfg` into your `parallel/user/`
folder and add `[include parallel/user/print_start.cfg]` to `parallel.cfg`.

## What is in it

* Move any `[manual_stepper]` during a print with
  `MANUAL_STEPPER ... BG=1`. The print head does not stop.
* `[background_stepper]` for motors that only work in the background, with
  stops at a sensor
* Preload filament into a parked toolhead while another toolhead prints
* Filament cutter in the toolhead: it cuts before the toolhead is parked, so that
  the MMU can load the next lane while another toolhead prints
* Temperatures, preheat time, distances and purge for every filament type
* Lane layouts for own lane motors, the U1 feeders, AFC-Klipper-Add-On and
  Happy Hare 4, also for one MMU (EMU) on one toolhead. Happy Hare is
  experimental
* Background motion also works on other printers with current Klipper
  (`scripts/install_parallel.sh`)
* A script that reads the tool changes and temperatures from the OrcaSlicer
  file, on the PC or on the printer

## Which file to download

| File | For |
|---|---|
| `U1_extended-parallel_..._upgrade.bin` | U1 without AFC |
| `U1_extended-afc-parallel_..._upgrade.bin` | U1 with AFC-Klipper-Add-On |

Both are based on the paxx12 SnapmakerU1 Extended Firmware. Compare the
`.sha256` file before flashing. To flash: FAT32 USB stick, then *Settings →
About → Firmware Version → Local Update*. Flash the official image the same
way to go back.

Setup guide: `docs/Parallel_U1_Setup.md`, test print:
`docs/Parallel_Test_Cube.md`

Custom firmware is used at your own risk.
