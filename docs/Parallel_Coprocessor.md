# Lane coprocessor

Lane motors can run outside Klipper's timeline. Staging a lane doesn't need
to line up with the print head, so an independent controller works well and
can stop at its own sensors precisely.

## Option 1 - ESP32 / RP2040 firmware (`firmware/lane_coprocessor`)

### Build and flash

1. Edit `firmware/lane_coprocessor/include/config.h`: pins, steps/mm, limits,
   sensor polarity.
2. Install [PlatformIO](https://platformio.org/) (`pip install platformio`).
3. Build and flash:
   ```bash
   cd firmware/lane_coprocessor
   pio run -e esp32dev -t upload      # or esp32-s3, rpipico
   ```
   CI also builds all three targets. Download them from the GitHub Actions
   artifacts (`lane-coprocessor-<env>`). For RP2040, hold BOOTSEL and copy
   the `.uf2`.
4. Connect it to the U1 by USB. Find the device with
   `ls /dev/serial/by-id/`.

```ini
[lane_coprocessor mmu]
transport: serial
serial: /dev/serial/by-id/usb-Espressif_..._if00

[parallel_lane b0]
head: extruder
tools: 4
driver: coprocessor
coprocessor: mmu
channel: 0
staged_sensor: copro:mmu:0      # firmware sensor index -> exact stop
```

Host sensors also work for seeks. When the host sensor triggers, Klipper
sends `XTRIG <ch>` and the firmware re-plans to stop `offset` mm past the
point where it received it.

### Design

The core (`lib/lanecore`) is plain C++ and hardware independent. It's unit
tested on the host (`make -C firmware/lane_coprocessor/test_host test`):
moves, sensor seeks with fast/slow approach, host-triggered seeks, stop and
reverse. Motion is an online trapezoid integrated in the main loop (no
floating point inside interrupts), so a new target can be set at any time.

### Protocol (115200 baud, ASCII lines, `\n`)

Host → device:

| Line | Meaning |
|---|---|
| `HELLO` | → `HELLO lanecopro <version> <channels> <sensors>` |
| `MOVE <id> <ch> <dist> <speed> <accel>` | relative move (mm, mm/s, mm/s²) |
| `SEEK <id> <ch> <dist> <speed> <seek_speed> <window> <sensor> <trigger> <offset> <accel>` | move up to `dist`, the last `window` mm at `seek_speed`, stop `offset` past the point where `sensor` reaches `trigger`. `sensor` = -1 means wait for `XTRIG` |
| `XTRIG <ch>` | host sensor triggered |
| `STOP <ch>` | decelerate to a stop |
| `ENABLE <ch> <0\|1>` | driver enable |
| `STATUS <ch>` | → `ST <ch> <busy> <pos> <sensor bits>` |
| `SETPOS <ch> <pos>` | set the position (idle only) |
| `PING` | → `PONG` |

Device → host:

| Line | Meaning |
|---|---|
| `OK <id>` | command accepted |
| `DONE <id> <ok\|triggered\|not_triggered\|stopped\|cancelled> <pos>` | motion finished |
| `ERR <id> <message>` | rejected |
| `EV <sensor> <state>` | debounced sensor change |

## Option 2 - a second Klipper instance

Run a second Klipper (this fork) for the lane board, with its own API socket
(`-a /home/lava/printer_data/comms/klippy_mmu.sock`). The lanes there are
ordinary `[background_stepper]` and `[parallel_sensor]` sections. The main
Klipper drives them through the socket with `BG_STEPPER` scripts and polls
their status:

```ini
[lane_coprocessor mmu2]
transport: klippy_uds
uds: /home/lava/printer_data/comms/klippy_mmu.sock

[parallel_lane b2]
head: extruder2
tools: 6
driver: remote
coprocessor: mmu2
remote_stepper: lane_b2
staged_sensor: copro:mmu2:b2_staged
```

The final, extruder-synced load step always stays in the main Klipper
(`toolhead_sensor` seek plus the grip with the leased head extruder), so two
systems never own the same motor.
