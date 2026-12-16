# Configuration files

Copy this whole folder to your printer. You only edit the files marked with
a pencil.

| File | What it is |
|---|---|
| `parallel.cfg` ✏️ | Main file for the U1. Pick **one** lane layout here |
| `user/variables.cfg` ✏️ | When and how lanes are preloaded, purge, tip shaping, waiting |
| `user/materials.cfg` ✏️ | Per filament type: temperatures, preheat time, distances, speeds, purge length |
| `user/hooks.cfg` ✏️ | Your own G-Code before / after a swap, for the purge and for your filament cutter |
| `user/print_start.cfg` ✏️ | The print start of the U1 as a macro. Only used with the `*-start-simple.gcode` files |
| `lanes/*.cfg` ✏️ | Motors, sensors and distances of your MMU. Only the layout you picked |
| `orcaslicer/*.gcode` | Machine G-code to copy into OrcaSlicer: for Klipper Parallel, AFC or Happy Hare, the start G-code as a standard and a simple version. Which one: `docs/Parallel_Slicer.md` |
| `core/u1-heads.cfg` | The four U1 toolheads and the tool change |
| `core/macros.cfg` | The macros that use your settings |
| `examples/manual-stepper.cfg` | No MMU: move any motor during a print |
| `examples/mainline-toolchanger.cfg` | Toolchanger with current Klipper (not a U1) |

## Lane layouts

| File | For |
|---|---|
| `lanes/u1-steppers.cfg` | Own lane motors, two per toolhead |
| `lanes/u1-native-plus-stepper.cfg` | U1 feeders plus one lane motor per toolhead |
| `lanes/u1-afc.cfg` | AFC-Klipper-Add-On (Box Turtle and others) |
| `lanes/u1-afc-emu.cfg` | AFC with an EMU (virtual hub): 5 lanes, two on toolhead 0, one on each other toolhead |
| `lanes/u1-happy-hare.cfg` | Happy Hare, one gear motor per gate (experimental) |
| `lanes/u1-emu.cfg` | One MMU with Happy Hare (EMU) on toolhead 1, one spool on each other toolhead (experimental) |

## Install on a Snapmaker U1 (extended firmware)

The firmware image already has this folder in
`/usr/local/share/klipper-parallel/config/parallel`. Copy it and put the main
file one level up, where the firmware includes it by itself. Only for the
first installation, it would overwrite your settings after an update:

```
cd /home/lava/printer_data/config/extended/klipper
cp -r /usr/local/share/klipper-parallel/config/parallel .
cp parallel/parallel.cfg parallel.cfg
chown -R 1000:1000 parallel parallel.cfg
```

Then edit the files in Fluidd or Mainsail, restart Klipper and run
`PARALLEL_STATUS`.

## Tune a preload

1. Printer idle, toolhead parked, filament ready: `PARALLEL_TEST_PREPARE T=4 MATERIAL=PETG TEMP=245`
2. Change a value without a restart: `PARALLEL_TUNE MATERIAL=PETG LOAD_TEMP=235 GRIP_DISTANCE=25`
3. Try again. When it is good, copy the values into `user/materials.cfg`.

Full guide: `docs/Parallel_U1_Setup.md` and `docs/Parallel_Materials.md`.
Test print: `docs/Parallel_Test_Cube.md`.
