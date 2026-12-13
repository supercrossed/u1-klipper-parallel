# Klipper Parallel v0.1.1-alpha

**Early alpha: tested in simulation and in real Klipper
batch mode, not yet on a real Snapmaker U1.** Use it only if you are ready to
stop the printer by hand, and follow `docs/Parallel_Testing.md` step by step
before you print.

## New since v0.1.0-alpha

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
