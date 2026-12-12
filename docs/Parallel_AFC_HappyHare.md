# AFC-Klipper-Add-On and Happy Hare

Klipper Parallel works next to AFC and Happy Hare without changing their
files. Every hook is applied at runtime, and only when the framework is
present. If a hooked method is missing in a future version, the hook turns
itself off and logs a warning.

## Two ways to combine them

### A) The framework orchestrates, Klipper Parallel stages (lowest risk)

* The slicer's `T<n>` commands go to AFC / Happy Hare as usual. Run the
  post-processor **without** `--replace-t`.
* `[parallel_lanes] prepare_on_idle_heads: False`, so Klipper Parallel never
  loads a parked head by itself.
* `PARALLEL_PREPARE T=<next>` (inserted by the post-processor) **stages**
  the next lane in the background while the print runs. The lane stepper is
  leased only while it moves.
* **Staging credit.** When the framework later loads that lane, its own
  load moves the staged distance less:
  * **Happy Hare**: `MmuFilamentMovement._load_bowden(length, start_pos)`.
    The staged travel is added to `start_pos` ("distance already consumed
    before the bowden move begins"). Happy Hare keeps full control,
    including homing to the extruder or toolhead sensor.
  * **AFC**: `unit.load_then_home(lane, distance, ...)` feeds `distance`
    from the hub towards the toolhead, then homes to the toolhead sensor.
    The staged travel is subtracted (never below 5 mm).
* After the credit is used, the lane is `parked` again from Klipper
  Parallel's point of view, and the framework owns it.
* Klipper Parallel mirrors the framework's view every second: AFC
  `tool_loaded` / `prep_state`, and Happy Hare `gate_status` empty or
  available.

### B) Klipper Parallel orchestrates (full background head preparation)

* Post-processor with `--replace-t`, `prepare_on_idle_heads: True`.
* Parked heads are emptied and loaded in the background with the
  framework's lane steppers **leased**.
* Use `on_loaded_gcode` / `on_unloaded_gcode` on each lane to update the
  framework's bookkeeping. They are queued between print commands. Example
  for AFC:

  ```ini
  [parallel_lane lane5]
  driver: afc
  afc_lane: lane5
  on_loaded_gcode: SET_LANE_LOADED LANE={params.AFC_LANE}
  ```

  Check what your AFC version's `SET_LANE_LOADED` / `UNSET_LANE_LOADED` do
  on a multi-extruder setup before relying on them. Mode A is recommended
  until this has been tested on hardware.

## AFC specifics

* Lanes: `driver: afc`, `afc_lane: <AFC lane name>`. The stepper defaults
  to `AFC_stepper <lane>`.
* Staging must stop **before a hub that other lanes of the same unit use**.
  Never push a lane past a shared hub. Use the hub sensor with a negative
  `staged_offset`, eg `staged_sensor: attr:AFC_hub Turtle_1:state`,
  `staged_offset: -30`.
* A lane that AFC reports as `tool_loaded` is never staged
  (`is_free` check).
* AFC on the U1: use the extended firmware's `extended-afc` profile (AFC
  over CAN) and add the Klipper Parallel mod to the same build, eg
  `PROFILE=extended-afc-supercrossed`.

## Happy Hare specifics

* Only **type-B** units (one gear stepper per gate) can stage a gate while
  another gate feeds. Type-A units (shared gear + selector: ERCF, Tradrack)
  are not supported for background staging.
* Lanes: `driver: happy_hare`, `hh_gate: <n>`,
  `lease_stepper: mmu_stepper <unit>_gear_<n>`.
* Sensors: wrap Happy Hare's filament sensors, eg
  `staged_sensor: switch:filament_switch_sensor mmu_gear_1`.
* The selected gate (`gate_selected`) is never staged.
* Moonraker: Happy Hare's `[mmu_server]` replaces the metadata
  pre-processor. `[parallel_preload]` chains in front of it. Load it
  **after** `[mmu_server]`.

## multiACE

multiACE (Anycubic ACE on the U1) has its own background swap engine
(`ace_bg_swap.py`). The `BG_EXTRUDER_MOVE` primitive in this fork (a
chunked, cancellable, stall-free move of a parked head's extruder) is a
drop-in building block for that kind of engine. Integrating it into
multiACE is future work.
