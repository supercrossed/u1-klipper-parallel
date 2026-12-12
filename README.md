# Klipper Parallel for the Snapmaker U1

**Parallel (background) motion for Klipper: preload MMU lanes into parked
toolheads while the printer keeps printing, so lane and tool changes need no
pause, unload or load.**

This repository is a fork of [Snapmaker/u1-klipper](https://github.com/Snapmaker/u1-klipper)
(2.1.0) with the Klipper patches of the
[SnapmakerU1 Extended Firmware](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware)
applied, plus **Klipper Parallel**:

| Module | What it does |
|---|---|
| `parallel_motion` | no-flush background motion engine (chunked trapq commit from a pre-step-generation hook, sensor re-targeting, lookahead-synced starts, stepper leases, toolchange interlock). Works on the U1 Klipper **and** mainline Klipper. |
| `background_stepper` | auxiliary steppers that never stall the print, virtual `G1 ... A..` axes |
| `parallel_lanes` | lanes / heads / tool map, background preparation of parked heads, staging, tool change orchestration |
| `parallel_compat` | Snapmaker U1 defaults, AFC + Happy Hare staging credit |
| `lane_coprocessor` | lanes on an ESP32/RP2040 (firmware included) or a second Klipper |
| `scripts/parallel_preload.py` | slicer post-processor + Moonraker component (tool plan, preparation, virtual-axis staging) |

Toolhead step streams are **byte-identical** with and without background
motion (`test/parallel/run_batch_tests.sh`); stock `MANUAL_STEPPER SYNC=0`
changes them.

## Quick start (U1)

1. **Get the firmware**: GitHub **Actions → U1 firmware (extended + Klipper
   Parallel) → Run workflow** → download the `.bin` artifact (or build
   locally, see the setup guide).
2. **Flash**: FAT32 USB stick → Settings → About → Firmware Version → Local
   Update.
3. **Configure**: copy `u1-parallel.cfg`, `parallel-macros.cfg` and one lane
   layout from `config/parallel/` to `extended/klipper/`.
4. **Slicer**: add `parallel_preload.py --replace-t --lookahead 2` as a
   post-processing script, or enable `[parallel_preload]` in Moonraker.
5. **Test**: follow [docs/Parallel_Testing.md](docs/Parallel_Testing.md).

## Documentation

* [Parallel operations - concepts and architecture](docs/Parallel_Operations.md)
* [U1 setup, building and flashing](docs/Parallel_U1_Setup.md)
* [Configuration reference](docs/Parallel_Config_Reference.md)
* [G-Code commands](docs/Parallel_Commands.md)
* [Slicer / post-processor / Moonraker](docs/Parallel_Slicer.md)
* [AFC and Happy Hare](docs/Parallel_AFC_HappyHare.md)
* [Lane coprocessor](docs/Parallel_Coprocessor.md)
* [Hardware test plan](docs/Parallel_Testing.md)

The original Snapmaker README is [README.U1-klipper.md](README.U1-klipper.md).

## Tests

```bash
python3 test/parallel/test_parallel.py      # planner fuzz + reactor simulation
python3 test/parallel/test_postprocess.py   # post-processor
make -C firmware/lane_coprocessor/test_host test
test/parallel/run_batch_tests.sh /tmp/atmega2560.dict   # step stream proof
```

## Status

Experimental. Everything is tested in simulation, in Klipper batch mode
(real step generation), and with host unit tests. It has **not been run on
U1 hardware yet** - please report results.

Custom firmware is used at your own risk. GPLv3, like Klipper.
