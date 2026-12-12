# Klipper Parallel for Snapmaker U1

Snapmaker U1 firmware image: **paxx12 SnapmakerU1 Extended Firmware** +
**Klipper Parallel** (`extended-supercrossed` profile).

* No-flush background motion for auxiliary steppers (lanes, parked head
  extruders)
* Background preparation of parked heads from the slicer's tool plan, so
  tool changes become pure head swaps
* Lane staging for same-head changes; AFC and Happy Hare staging credit
* Virtual G1 axes, lane coprocessor (ESP32/RP2040 or a second Klipper)
* Slicer / Moonraker post-processor

**Experimental.** Read `docs/Parallel_U1_Setup.md` and follow
`docs/Parallel_Testing.md` before printing. Flash via USB: Settings → About
→ Firmware Version → Local Update.
