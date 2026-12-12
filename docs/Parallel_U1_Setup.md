# Snapmaker U1 setup

This fork is **Snapmaker u1-klipper 2.1.0** plus **paxx12 extended firmware
Klipper patches** plus **Klipper Parallel**. On the printer it is installed
as a *mod* of the
[SnapmakerU1 Extended Firmware](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware).
The mod only **adds** Python files (8 Klipper extras, the post-processor and
a Moonraker component). No stock file is patched, so it stays compatible
with stock firmware updates of the extended firmware.

> Custom firmware is used at your own risk. Damage caused by custom firmware
> is not covered by warranty. Read the extended firmware's warnings first.

## 1. Get a firmware image

### Option A - GitHub Actions (recommended)

1. Open this repository on GitHub → **Actions** → **U1 firmware (extended + Klipper Parallel)**.
2. **Run workflow**. The optional input is the extended firmware ref.
3. When it finishes, download the artifact `U1-extended-parallel-firmware`.
   It contains `U1_extended-parallel_<stock>_<version>_upgrade.bin` and
   `SHA256SUMS.txt`.

Tagged releases (`v*`) also attach the image to a GitHub release.

### Option B - build locally (Linux/macOS with Docker, about 20-40 min)

```bash
git clone https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware.git
git clone https://github.com/supercrossed/u1-klipper-parallel.git
u1-klipper-parallel/scripts/u1/build_extended_mod.sh SnapmakerU1-Extended-Firmware
cd SnapmakerU1-Extended-Firmware
./dev.sh make tools
./dev.sh make firmware
./dev.sh make build PROFILE=extended-supercrossed OUTPUT_FILE=firmware/U1_extended_parallel.bin
```

## 2. Flash

1. Format a USB drive as FAT32 and copy the `.bin` to its root.
2. On the printer: **Settings → About → Firmware Version → Local Update**,
   select the file and confirm. The printer reboots.
3. To go back, flash the official extended or stock image the same way.

> Keep **`components.upgrade: none`** (the default) in
> `extended/extended2.cfg`. Otherwise the cloud update check may offer an
> extended image without this mod.

### Quick install over SSH (development)

With the extended firmware already installed and SSH enabled:

```bash
scripts/u1/install_over_ssh.sh <printer-ip>
```

This copies the files and creates `/oem/.debug`, so they survive a reboot.
A firmware upgrade removes them again.

## 3. Configure Klipper

Open Fluidd/Mainsail → **Configuration** → `extended/klipper/`. Example
files are on the printer in `/usr/local/share/klipper-parallel/config/`, and
in this repository under `config/parallel/`.

1. Copy **`u1-parallel.cfg`** (core plus the 4 heads) and
   **`parallel-macros.cfg`** into `extended/klipper/`.
2. Copy **one** lane layout and edit pins and distances:

   | File | Hardware |
   |---|---|
   | `u1-lanes-native-plus-stepper.cfg` | stock feeder (lane a) plus one add-on stepper lane (lane b) per head on a Y-merge → **8 colours** |
   | `u1-lanes-steppers.cfg` | add-on stepper lanes only |
   | `u1-lanes-afc.cfg` | AFC hardware (extended-afc mod / AFC add-on) |
   | `u1-lanes-happy-hare.cfg` | Happy Hare type-B unit |
   | `u1-lanes-coprocessor.cfg` | ESP32/RP2040 lane coprocessor |

3. Restart Klipper and run `PARALLEL_STATUS` and `PARALLEL_MOTION_STATUS`.

### Distances to measure

| Option | Meaning |
|---|---|
| `staged_distance` | gate → staged sensor (or to just before the merge when there is no sensor) |
| `staged_offset` | how far past (+) or before (−) the staged sensor to stop |
| `load_distance` | staged position → toolhead sensor |
| `toolhead_offset` | how far past the toolhead sensor (into the gears) |
| `idle_unload_distance` | head extruder retract that clears the merge |
| `grip_distance` | lane + extruder push after the toolhead sensor |

### Stock feeder lanes

The stock U1 feeders are one DC motor per module, with a swing gear (ch1 =
direction A, ch2 = direction B). They can **only feed forward**, and the two
channels of a module can't run at the same time. Klipper Parallel puts the
gear back into neutral after every feed, so the head extruder can pull
freely. A native lane is parked by the **head extruder retract**, so the
Y-merge must sit close to the toolhead inlet (within
`idle_unload_distance`).

## 4. Slicer

Install the post-processor in your slicer (Snapmaker Orca / OrcaSlicer):
**Process → Others → Post-processing scripts**:

```
/usr/bin/python3 /path/to/parallel_preload.py --replace-t --lookahead 2;
```

Or let the printer process every upload automatically. Create
`extended/moonraker/parallel_preload.cfg`:

```ini
[parallel_preload]
options: --replace-t --lookahead 2
```

then restart Moonraker. See [Parallel_Slicer.md](Parallel_Slicer.md).

Map slicer tools to lanes with `tools:` in each `[parallel_lane]`. With 2
lanes per head, slicer tools 0-3 → lane a of heads 0-3, and 4-7 → lane b
(as in the examples). At runtime use `PARALLEL_MAP T=<n> LANE=<lane>`.

## 5. First tests

Follow [Parallel_Testing.md](Parallel_Testing.md) step by step, starting
with no filament and the nozzle cold, before any print.
