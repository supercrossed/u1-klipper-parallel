# Integration hooks: Snapmaker U1, AFC-Klipper-Add-On, Happy Hare
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Everything here is applied at runtime (klippy:connect / klippy:ready) and
# only when the corresponding software is present, so this fork keeps
# working when AFC / Happy Hare are not installed and the hooks keep
# working across AFC / Happy Hare versions as long as the hooked methods
# exist.  Every hook degrades to a log message if a method is missing.
#
# Staging credit
# --------------
# When a lane managed by AFC or Happy Hare is "staged" in the background,
# its filament is already closer to the toolhead than the framework
# believes.  Both frameworks first home the filament to a reference sensor
# (AFC: the hub, Happy Hare: the gate sensor or encoder) and then feed a
# fixed distance measured FROM that reference.  So only the staging travel
# behind the reference may be deducted from the fixed distance; travel in
# front of it just makes the homing move shorter.
#
# ReferenceTracker watches the reference sensor while a lane is staged and
# returns the travel behind it (lane.ref_travel, None = not reached):
#
#   * AFC: unit.load_then_home(lane, distance, ...) feeds 'distance' from
#     the hub to the toolhead - ref_travel is deducted.  The lane is marked
#     loaded_to_hub, so AFC does not repeat the move to the hub.
#   * Happy Hare: mmu._load_gate() homes to the gate and returns the
#     "overshoot" the following bowden move has to deduct.  A lane staged
#     past the gate sensor is reported as homed with overshoot=ref_travel.
#
# After the credit is consumed the lane is marked parked again from our
# point of view and the framework owns it (it will mark it loaded).

import inspect, logging, re
from . import parallel_lanes as pl
from . import parallel_sensor
from .parallel_material import normalize

MIN_REMAINING = 5.   # never ask a framework to move less than this
TRACK_TIME = 0.010
MIRROR_TIME = 1.

def setup(mgr):
    U1Compat(mgr)
    AfcCompat(mgr)
    HappyHareCompat(mgr)

class ReferenceTracker(object):
    """Record the motor position where the reference sensor triggered."""
    def __init__(self, reactor, motor, read_state):
        self.reactor = reactor
        self.motor = motor
        self.read_state = read_state
        self.ref_pos = None
        self.timer = None
        self._poll(None)
        self.timer = reactor.register_timer(self._poll, reactor.NOW)
    def _poll(self, eventtime):
        if not self.read_state():
            self.ref_pos = None
        elif self.ref_pos is None:
            self.ref_pos = self.motor.get_position()
        return self.reactor.monotonic() + TRACK_TIME
    def finish(self, end_pos):
        self._poll(None)
        if self.ref_pos is None:
            return None
        return max(0., end_pos - self.ref_pos)
    def stop(self):
        if self.timer is not None:
            self.reactor.unregister_timer(self.timer)
            self.timer = None

def _always():
    return True

######################################################################
# Snapmaker U1
######################################################################

class U1Compat(object):
    """Defaults for the Snapmaker U1 (4 heads, per head runout sensors)."""
    def __init__(self, mgr):
        self.mgr = mgr
        self.printer = printer = mgr.printer
        self.task_config = printer.lookup_object('print_task_config', None)
        is_u1 = self.task_config is not None or \
            printer.lookup_object('extruder_list', None) is not None
        self.is_u1 = is_u1
        if not is_u1:
            return
        for head in mgr.heads.values():
            name = 'filament_motion_sensor e%d_filament' % (head.index,)
            obj = printer.lookup_object(name, None)
            if obj is None:
                continue
            if head.runout_sensor_name is None:
                head.runout_sensor_name = name
            if head.toolhead_sensor is None:
                head.toolhead_sensor = self._make_toolhead_sensor(head, name,
                                                                  obj)
        for lane in mgr.lanes.values():
            if lane.driver == 'u1_feeder':
                # Touch screen / RFID filament settings of the feeder
                lane.material_source = (
                    lambda i=lane.head.index: self._filament_type(i))
        if mgr.sync_u1_tool_map and \
           isinstance(getattr(self.task_config, 'print_task_config', None),
                      dict):
            mgr.sequence_callbacks.append(self._sync_tool_map)
        logging.info("parallel_compat: Snapmaker U1 defaults applied")
    def _filament_type(self, index):
        cfg = getattr(self.task_config, 'print_task_config', None)
        try:
            name = cfg['filament_type'][index]
        except Exception:
            return None
        return None if normalize(name) in ('', 'NONE') else name
    def _make_toolhead_sensor(self, head, name, obj):
        from . import parallel_sensor
        sname = 'u1 e%d toolhead' % (head.index,)
        # While printing the U1 only clears "filament_present" after the
        # extruder has moved detection_length further - which never happens
        # on a parked head.  The raw switch state has no such delay.
        # ("buttun" is how Snapmaker spells it.)
        if hasattr(obj, 'runout_buttun_state'):
            return parallel_sensor.AttrSensor(self.printer, sname, name,
                                              'runout_buttun_state')
        sensor = parallel_sensor.SwitchSensorWrapper(self.printer, sname,
                                                     name)
        sensor._connect()
        return sensor
    def _sync_tool_map(self, tools):
        """Tell the U1 which physical head prints which slicer tool.

        Stock commands such as "M104 T5" and the print statistics look up
        this table.  It is normally filled from the touch screen before the
        print and maps every tool above T3 to head 0.  The stock command
        (SET_PRINT_EXTRUDER_MAP) is refused while printing, but the tool
        plan is only known when the G-Code starts.
        """
        cfg = self.task_config.print_task_config
        try:
            table = list(cfg['extruder_map_table'])
            used = list(cfg['extruders_used'])
            for tool, lane in self.mgr.tool_map.items():
                if 0 <= tool < len(table) and lane.head is not None:
                    table[tool] = lane.head.index
            for tool in tools:
                lane = self.mgr.tool_map.get(tool)
                if lane is not None and lane.head.index < len(used):
                    used[lane.head.index] = True
            if table == list(cfg['extruder_map_table']) and \
               used == list(cfg['extruders_used']):
                return
            cfg['extruder_map_table'] = table
            cfg['extruders_used'] = used
            reprint = cfg.get('reprint_info')
            if isinstance(reprint, dict):
                reprint = dict(reprint)
                reprint['extruder_map_table'] = list(table)
                reprint['extruders_used'] = list(used)
                cfg['reprint_info'] = reprint
            logging.info("parallel_compat: U1 extruder map table %s", table)
        except Exception:
            logging.exception("parallel_compat: U1 tool map update failed")

######################################################################
# Common part of the AFC / Happy Hare adapters
######################################################################

def add_missing_toolhead_methods():
    """Happy Hare (4.2) calls toolhead.unregister_step_generator() on every
    Klipper without motion_queuing.  Kalico and Klipper of 2024/25 have it,
    the U1's Klipper does not.  Called while the config is read, Happy Hare
    needs it at klippy:connect."""
    try:
        import toolhead
        cls = toolhead.ToolHead
    except (ImportError, AttributeError):
        return
    if hasattr(cls, 'unregister_step_generator') or \
       not hasattr(cls, 'register_step_generator'):
        return
    def unregister_step_generator(self, handler):
        if handler in self.step_generators:
            self.step_generators.remove(handler)
    cls.unregister_step_generator = unregister_step_generator

TOOL_CMD_RE = re.compile(r"^T\d+$")

def _is_macro(func):
    return type(getattr(func, '__self__', None)).__name__ == 'GCodeMacro'

def share_tool_commands(gcode):
    """The U1 registers T0 to T3 for its four heads, Happy Hare defines
    macros with the same names.  Klipper refuses to start with both.

    Keep both: "T1" is the macro, "T1 A0" is the physical head.  The U1's
    own macros and code use "T1 A0" for a head change (resume, print start,
    flow calibration).  Called while the config is read: the extruders are
    created after all other sections."""
    register = gcode.register_command
    def register_command(cmd, func, *args, **kwargs):
        old = None
        if func is not None and TOOL_CMD_RE.match(cmd):
            old = gcode.ready_gcode_handlers.get(cmd)
        if old is None or _is_macro(old) == _is_macro(func):
            return register(cmd, func, *args, **kwargs)
        macro, head = (old, func) if _is_macro(old) else (func, old)
        def tool_command(gcmd):
            if gcmd.get('A', None) == '0':
                return head(gcmd)
            return macro(gcmd)
        logging.info("parallel_compat: %s is a macro, %s A0 the head", cmd,
                     cmd)
        register(cmd, None)
        return register(cmd, tool_command, *args, **kwargs)
    gcode.register_command = register_command

class FrameworkCompat(object):
    name = ''
    def _wait_lane(self, lane):
        """Framework (command context) wants the lane: wait for us."""
        if not lane.is_busy() or not self.mgr.can_pause:
            return
        logging.info("parallel_compat: %s waits for %s", self.name,
                     lane.op.name)
        if not lane.op.wait(self.mgr.wait_timeout):
            lane.op.cancel_requested = True
            raise self.printer.command_error(
                "Timeout waiting for background operation %s"
                % (lane.op.name,))
    def _consume(self, lane):
        lane.staged_travel = 0.
        lane.ref_travel = None
        lane.set_state(pl.LANE_PARKED)
    def _mirror_loaded(self, lane, loaded, unloaded):
        """Copy the framework's loaded state, but keep lanes that Klipper
        Parallel loaded itself, as long as the framework does not know about
        them.  Both arguments are False while the framework is not sure."""
        head = lane.head
        # It was loaded for the framework too, so the framework unloaded it
        before = lane.framework_loaded
        released = before and unloaded
        if loaded or unloaded:
            lane.framework_loaded = loaded
        stopped = head.loaded_lane is lane and lane.state == pl.LANE_ERROR
        if stopped and (before is None or before == loaded):
            return      # our unload was not finished, it does not know that
        if loaded:
            if head.loaded_lane is not lane:
                head.note_residue()
                other = head.loaded_lane
                head.loaded_lane = lane
                if other is not None and other.state == pl.LANE_LOADED:
                    other.set_state(pl.LANE_PARKED)
            if lane.state != pl.LANE_LOADED:
                # The framework loads up to the nozzle and cuts by itself
                head.needs_prime = head.needs_grip = head.cut = False
                head.pulled = 0.
                lane.set_state(pl.LANE_LOADED)
                lane.loaded_by = self.name
                lane.staged_travel = 0.
                lane.ref_travel = None
        elif (stopped and released) or lane.state == pl.LANE_LOADED and (
                released or lane.loaded_by == self.name):
            if head.loaded_lane is lane:
                head.note_residue()
                head.loaded_lane = None
                head.needs_prime = head.needs_grip = head.cut = False
                head.pulled = 0.
            lane.set_state(pl.LANE_PARKED)
    def _mirror_present(self, lane, present):
        if present is None:
            return
        if not present and lane.state in (pl.LANE_PARKED, pl.LANE_STAGED):
            lane.staged_travel = 0.
            lane.ref_travel = None
            lane.set_state(pl.LANE_EMPTY)
        elif present and lane.state == pl.LANE_EMPTY:
            lane.set_state(pl.LANE_PARKED)
    def _mirror(self, eventtime):
        for lane in self.lanes.values():
            if not lane.is_busy():
                self.refresh(lane)
        return eventtime + MIRROR_TIME
    def _start_mirror(self):
        reactor = self.printer.get_reactor()
        reactor.register_timer(self._mirror, reactor.NOW)
    # Overridden by the adapters
    def refresh(self, lane):
        pass
    def is_free(self, lane):
        return True
    def track_reference(self, lane):
        return None
    def get_material(self, lane):
        """(filament type or None, print temperature or None)"""
        return None, None
    def note_loaded(self, lane):
        pass
    def note_unloaded(self, lane):
        pass
    def note_parked(self, lane, from_loaded):
        """Back at the rest position (from_loaded), or where it was staged
        from."""
        pass
    def note_moving(self, lane, moving):
        """A background operation starts / stops to move the lane."""
        pass
    def note_active(self, lane, active):
        """The head of a loaded lane starts / stops printing (command
        context, the toolhead may be flushed)."""
        pass
    def is_synced(self, lane):
        """The framework turns the lane motor with the extruder."""
        return False
    def sensor_distance(self, lane):
        """Distance rest position -> staged sensor, None: not known"""
        return None
    def rest_offset(self, lane):
        """The lane waits this much closer than at its rest position."""
        return 0.
    def may_stage(self, lane):
        """False: a staged lane would be in the framework's way."""
        return True
    def park_sensor(self, lane):
        """(sensor, distance) for a lane without staged_sensor: park until
        the sensor clears, then move 'distance' further.  None: park by
        distance."""
        return None

######################################################################
# AFC-Klipper-Add-On
######################################################################

# AFCLaneState values (text) that mean "AFC is moving this lane"
AFC_BUSY_STATES = ('Tool Loading', 'Tool Unloading', 'HUB Loading',
                   'Ejecting', 'Calibrating', 'Infinite Runout')
# Entry points of an AFC lane stepper that read a print time before they
# swap the kinematics (drip_move of the homing): wait for us before them
AFC_MOVE_METHODS = ('do_homing_move', '_move')
AFC_HUB_CLEAR = 65.     # AFC's default hub_clear_move_dis
AFC_DIRECT_REST = 5.    # hub: direct: rest this far past the load switch

def _accepts_gcmd(fn):
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return 'gcmd' in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

class AfcCompat(FrameworkCompat):
    name = 'afc'
    def __init__(self, mgr):
        self.mgr = mgr
        self.printer = mgr.printer
        self.lanes = {}   # AFC lane name -> ParallelLane
        self.afc = None
        self.wrapped_units = set()
        self.todo = []
        # The load switch of every lane (AFC: raw_load_state)
        self.load_switches = {}
        for lane in mgr.lanes.values():
            if lane.driver == 'afc':
                afc_name = lane.driver_opts['afc_lane']
                self.lanes[afc_name] = lane
                lane.compat = self
                full_name = self._afc_lane_name(afc_name)
                if full_name is not None:
                    self.load_switches[afc_name] = self._load_switch(
                        full_name)
        if not self.lanes:
            return
        self.printer.register_event_handler("klippy:ready", self._ready)
    def _afc_lane_name(self, name):
        for prefix in ('AFC_stepper', 'AFC_lane'):
            full_name = '%s %s' % (prefix, name)
            if self.printer.lookup_object(full_name, None) is not None:
                return full_name
        return None
    def _lookup_afc_lane(self, name):
        full_name = self._afc_lane_name(name)
        if full_name is None:
            return None
        return self.printer.lookup_object(full_name)
    def _load_switch(self, full_name):
        # Called at klippy:connect: the sensor reads it from klippy:ready on.
        # The same object as a staged_sensor with this text.
        ref = 'attr:%s:raw_load_state' % (full_name,)
        cache = getattr(self.printer, '_parallel_sensors', None)
        if cache is None:
            cache = self.printer._parallel_sensors = {}
        sensor = cache.get(ref)
        if sensor is None:
            sensor = cache[ref] = parallel_sensor.AttrSensor(
                self.printer, ref, full_name, 'raw_load_state')
        return sensor
    def _ready(self):
        self.afc = self.printer.lookup_object('AFC', None)
        self._wrap_load_sequence()
        no_stage = []
        for afc_name, lane in self.lanes.items():
            obj = self._lookup_afc_lane(afc_name)
            if obj is None:
                logging.warning("parallel_compat: AFC lane '%s' not found",
                                afc_name)
                continue
            lane.afc_obj = obj
            self._protect_lane(lane, obj)
            self._take_accel(lane, obj)
            if self._virtual_hub(obj) is not None:
                self._check_virtual_hub(lane, afc_name)
                if not self.may_stage(lane):
                    no_stage.append(lane.name)
            unit = getattr(obj, 'unit_obj', None)
            if unit is None or id(unit) in self.wrapped_units:
                continue
            if not hasattr(unit, 'load_then_home'):
                logging.warning("parallel_compat: AFC unit has no"
                                " load_then_home - staging credit disabled")
                continue
            self._wrap_unit(unit)
        if no_stage:
            logging.info("parallel_compat: no staging for %s: they share a"
                         " virtual AFC hub", ", ".join(no_stage))
        self._start_mirror()
    def _take_accel(self, lane, obj):
        # No accel in [parallel_lane]: the one AFC uses for the lane
        accel = getattr(obj, 'long_moves_accel', None)
        if lane.accel_config is not None or \
           not isinstance(accel, (int, float)) or accel <= 0.:
            return
        lane.accel = float(accel)
        if lane.motor is not None and hasattr(lane.motor, 'accel'):
            lane.motor.accel = lane.accel
    def _check_virtual_hub(self, lane, afc_name):
        # The state of a virtual hub is "any load switch of the unit": it
        # can not tell where this lane is.  Use its own load switch.
        ref = lane.staged_sensor_ref or ''
        if 'AFC_hub' not in ref:
            return
        switch = self.load_switches.get(afc_name)
        if switch is None:
            return
        lane.staged_sensor = switch
        # The offset was for a hub that several lanes share
        lane.staged_offset = max(0., lane.staged_offset)
        msg = ("parallel: lane %s: '%s' is a virtual hub. Its own load"
               " switch is used instead, with staged_offset %.0f. Write"
               " staged_sensor: %s" % (lane.name, ref, lane.staged_offset,
                                       switch.name))
        logging.warning("parallel_compat: %s", msg)
        self.mgr.gcode.respond_info(msg)
    def _wrap_load_sequence(self):
        # Wait for a running staging operation BEFORE AFC looks at the lane
        orig = getattr(self.afc, 'load_sequence', None)
        if orig is None:
            return
        compat = self
        def load_sequence(cur_lane, *args, **kwargs):
            lane = compat.lanes.get(getattr(cur_lane, 'name', None))
            if lane is not None:
                compat._wait_lane(lane)
            return orig(cur_lane, *args, **kwargs)
        self.afc.load_sequence = load_sequence
    def _protect_lane(self, lane, obj):
        # AFC switches off and unsyncs every lane that is not loaded in the
        # new extruder on each extruder change - leave busy lanes alone
        orig_enable = getattr(obj, 'do_enable', None)
        if orig_enable is not None:
            def do_enable(enable, *args, **kwargs):
                if not enable and lane.is_busy():
                    return
                return orig_enable(enable, *args, **kwargs)
            obj.do_enable = do_enable
        orig_unsync = getattr(obj, 'unsync_to_extruder', None)
        if orig_unsync is not None:
            def unsync_to_extruder(*args, **kwargs):
                if lane.is_busy() and \
                   getattr(obj, '_synced_to_extruder', None) is None:
                    return
                return orig_unsync(*args, **kwargs)
            obj.unsync_to_extruder = unsync_to_extruder
        # A move or homing of AFC (AFC_STEPPER_HOME, lane commands, paths
        # that load_sequence does not cover) waits for our operation
        # BEFORE AFC reads a print time.  Its drip_move reads it before it
        # swaps the kinematics: a wait at our lease guard would leave the
        # move in the past.
        targets = [obj]
        stepper = getattr(obj, 'drive_stepper', None)
        if stepper is not None and stepper is not obj:
            targets.append(stepper)
        for target in targets:
            for name in AFC_MOVE_METHODS:
                orig = getattr(target, name, None)
                if orig is not None:
                    setattr(target, name, self._waiting(lane, orig))
    def _waiting(self, lane, orig):
        compat = self
        def method(*args, **kwargs):
            compat._wait_lane(lane)
            return orig(*args, **kwargs)
        return method
    def _wrap_unit(self, unit):
        compat = self
        orig_load = unit.load_then_home
        def load_then_home(cur_lane, distance, *args, **kwargs):
            distance = compat.credit(cur_lane, distance)
            return orig_load(cur_lane, distance, *args, **kwargs)
        unit.load_then_home = load_then_home
        orig_hub = getattr(unit, 'move_to_hub', None)
        if orig_hub is not None:
            def move_to_hub(cur_lane, dist, dir, use_homing=True, *args,
                            **kwargs):
                if not use_homing and dir > 0:
                    dist = compat.credit_to_hub(cur_lane, dist)
                return orig_hub(cur_lane, dist, dir, use_homing, *args,
                                **kwargs)
            unit.move_to_hub = move_to_hub
        self.wrapped_units.add(id(unit))
        logging.info("parallel_compat: AFC unit %s staging credit enabled",
                     getattr(unit, 'name', '?'))
    def credit_to_hub(self, afc_lane, distance):
        """Blind (not homing) move to the hub of a lane staged before it."""
        lane = self.lanes.get(getattr(afc_lane, 'name', None))
        if lane is None:
            return distance
        self._wait_lane(lane)
        if lane.state != pl.LANE_STAGED or lane.staged_travel <= 0. or \
           lane.rest_offset:
            return distance
        new = max(MIN_REMAINING, distance - lane.staged_travel)
        logging.info("parallel_compat: AFC %s move to hub %.1f -> %.1f",
                     lane.name, distance, new)
        lane.staged_travel = 0.
        return new
    def credit(self, afc_lane, distance):
        """Feed from the hub (or from the lane with a direct hub)."""
        lane = self.lanes.get(getattr(afc_lane, 'name', None))
        if lane is None:
            return distance
        self._wait_lane(lane)
        if lane.state != pl.LANE_STAGED:
            return distance
        travel = lane.ref_travel or 0.
        new = distance
        if travel > 0.:
            new = max(MIN_REMAINING, distance - travel)
        logging.info("parallel_compat: AFC %s load %.1f -> %.1f (staged %.1f"
                     " behind the hub)", lane.name, distance, new, travel)
        self._consume(lane)
        return new
    def _is_direct(self, obj):
        fn = getattr(obj, 'is_direct_hub', None)
        return bool(fn()) if fn is not None else False
    # AFC's load_to_hub (on by default) lets every lane wait
    # hub_clear_move_dis in front of the hub instead of in its lane.
    # dist_hub is the distance from the lane to this waiting place.
    def _real_hub(self, obj):
        """The hub with a sensor of its own that the lane goes through"""
        hub = getattr(obj, 'hub_obj', None)
        if hub is None or self._is_direct(obj) or \
           getattr(hub, 'is_virtual_pin', bool)():
            return None
        return hub
    def _virtual_hub(self, obj):
        """The hub that is only "any load switch of the unit" (EMU)"""
        hub = getattr(obj, 'hub_obj', None)
        if hub is None or self._is_direct(obj) or \
           not getattr(hub, 'is_virtual_pin', bool)():
            return None
        return hub
    def _own_switch(self, lane):
        """The lane's load switch, if it is its staged sensor"""
        switch = self.load_switches.get(lane.driver_opts['afc_lane'])
        if switch is not None and lane.staged_sensor is switch:
            return switch
        return None
    # On a virtual hub an idle lane rests hub_clear_move_dis behind its
    # load switch (AFC_EMU.prep_post_load), and loaded_to_hub means "ready"
    def may_stage(self, lane):
        # A filament past its load switch holds the virtual hub: AFC's
        # unload of the other lane and its next load stop with "hub not
        # clear".  Only staging for AFC's own tool changes is off.
        obj = getattr(lane, 'afc_obj', None)
        return not (lane.stage_only and obj is not None
                    and self._virtual_hub(obj) is not None)
    def park_sensor(self, lane):
        # Virtual hub: AFC parks hub_clear_move_dis behind the load switch.
        # hub: direct: the filament rests on the load switch (AFC needs
        # load_state): back until it clears, then a bit forward again.
        obj = getattr(lane, 'afc_obj', None)
        switch = self.load_switches.get(lane.driver_opts['afc_lane'])
        if obj is None or switch is None:
            return None
        if self._is_direct(obj):
            return switch, -AFC_DIRECT_REST
        hub = self._virtual_hub(obj)
        if hub is None:
            return None
        return switch, getattr(hub, 'hub_clear_move_dis', AFC_HUB_CLEAR)
    def sensor_distance(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None:
            return None
        hub = self._virtual_hub(obj)
        if hub is not None and self._own_switch(lane) is not None:
            return getattr(hub, 'hub_clear_move_dis', AFC_HUB_CLEAR)
        if self._real_hub(obj) is None or \
           'AFC_hub' not in (lane.staged_sensor_ref or ''):
            return None
        dist = getattr(obj, 'dist_hub', None)
        if dist is None:
            return None
        return dist + getattr(obj.hub_obj, 'hub_clear_move_dis',
                              AFC_HUB_CLEAR)
    def rest_offset(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None or not getattr(obj, 'loaded_to_hub', False):
            return 0.
        if self._real_hub(obj) is None:
            return 0.
        return max(0., getattr(obj, 'dist_hub', None) or 0.)
    def note_parked(self, lane, from_loaded):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None:
            return
        if self._real_hub(obj) is not None:
            obj.loaded_to_hub = not from_loaded and lane.rest_offset > 0.
        elif self._virtual_hub(obj) is not None:
            # Behind its load switch, as after AFC's own prep
            obj.loaded_to_hub = True
    def track_reference(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None:
            return None
        hub = getattr(obj, 'hub_obj', None)
        if self._is_direct(obj):
            read = _always
        elif hub is None or not hasattr(hub, 'state'):
            return None
        elif self._virtual_hub(obj) is not None:
            # The "hub" is the lane's own load switch.  AFC homes to it,
            # then feeds from there: only the travel past it counts, so a
            # lane that rested elsewhere gets no wrong credit.
            if not hasattr(obj, 'raw_load_state'):
                return None
            if obj.raw_load_state:
                return None     # where it is can not be told
            read = lambda: bool(obj.raw_load_state)
        else:
            if hub.state and not getattr(obj, 'loaded_to_hub', False):
                # Another lane's filament holds the hub sensor
                return None
            for other in getattr(hub, 'lanes', {}).values():
                if other is not obj and getattr(other, 'tool_loaded', False):
                    return None
            read = lambda: bool(hub.state)
        tracker = ReferenceTracker(self.printer.get_reactor(), lane.motor,
                                   read)
        if read is not _always:
            orig_finish = tracker.finish
            def finish(end_pos):
                res = orig_finish(end_pos)
                if res is not None:
                    # Physically true now, AFC skips its move to the hub
                    obj.loaded_to_hub = True
                return res
            tracker.finish = finish
        return tracker
    def is_free(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None:
            return False
        if getattr(obj, 'tool_loaded', False) and lane.loaded_by != 'parallel':
            return False
        status = getattr(obj, 'status', None)
        status = getattr(status, 'value', status)
        if status in AFC_BUSY_STATES:
            return False
        return obj.name not in (getattr(self.afc, 'current_loading', None),
                                getattr(self.afc, 'next_lane_load', None))
    def refresh(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None or lane.is_busy() and lane.state == pl.LANE_BUSY:
            return
        if not getattr(obj, '_afc_prep_done', True):
            return      # AFC has not read its switches and its file yet
        if not self.todo:
            loaded = bool(getattr(obj, 'tool_loaded', False))
            self._mirror_loaded(lane, loaded, not loaded)
        self._mirror_present(lane, getattr(obj, 'prep_state', None))
    def get_material(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        return (getattr(obj, 'material', None) or None,
                getattr(obj, 'extruder_temp', None) or None)
    # Lanes loaded / unloaded by Klipper Parallel on parked heads: give AFC
    # the same data its own load would (which lane is in which extruder), so
    # it syncs the right lane when that extruder is activated.  Not done
    # with SET_LANE_LOADED: that command first unsyncs and unmarks the lane
    # of the extruder that is printing.
    def note_loaded(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        if obj is not None and (self._real_hub(obj) is not None or
                                self._virtual_hub(obj) is not None):
            obj.loaded_to_hub = True
        self._queue_bookkeeping(lane, True)
    def note_unloaded(self, lane):
        self._queue_bookkeeping(lane, False)
    def _queue_bookkeeping(self, lane, loaded):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None or not self.mgr.sync_framework or lane.stage_only:
            return
        self.todo.append((obj, loaded))
        if len(self.todo) == 1:
            self.printer.get_reactor().register_callback(self._bookkeeping)
    def _bookkeeping(self, eventtime):
        while self.todo:
            entry = self.todo[0]
            self._book(*(entry + ("callback",)))
            # note_active() may have emptied the list in the meantime
            if self.todo and self.todo[0] is entry:
                self.todo.pop(0)
    def _book(self, obj, loaded, gcmd):
        try:
            if getattr(obj, 'tool_loaded', False) == loaded:
                return
            fn = obj.set_tool_loaded if loaded else obj.set_tool_unloaded
            self._call(fn, gcmd=gcmd)
            save = getattr(self.afc, 'save_vars', None)
            if save is not None:
                save()
        except Exception:
            logging.exception("parallel_compat: AFC bookkeeping for %s"
                              " failed", getattr(obj, 'name', '?'))
    def _call(self, fn, *args, gcmd="sub_command"):
        # AFC versions without gcmd argument.  Chosen from the signature:
        # a TypeError inside fn must not call it a second time.
        if _accepts_gcmd(fn):
            fn(*args, gcmd=gcmd)
        else:
            fn(*args)
    def is_synced(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        # AFC_lane keeps its stepper in drive_stepper
        for o in (obj, getattr(obj, 'drive_stepper', None)):
            if getattr(o, '_synced_to_extruder', None) is not None:
                return True
        return False
    def note_active(self, lane, active):
        # AFC syncs the lanes when the active extruder changes.  A lane
        # change on the same toolhead is none of that.
        obj = getattr(lane, 'afc_obj', None)
        if obj is None:
            return
        if not active:
            if self.is_synced(lane):
                if hasattr(obj, 'disable_buffer'):
                    obj.disable_buffer()
                self._call(obj.unsync_to_extruder)
            return
        if not lane.head.is_active():
            return
        while self.todo:
            self._book(*(self.todo.pop(0) + ("sub_command",)))
        self._book(obj, True, "sub_command")
        function = getattr(self.afc, 'function', None)
        fn = getattr(function, 'handle_activate_extruder', None)
        if fn is not None:
            self._call(fn, 0)

######################################################################
# Happy Hare
######################################################################

# Happy Hare constants (the same in v3 and v4)
HH_ACTION_IDLE = 0
HH_GATE_AVAILABLE = 1
HH_POS_UNLOADED = 0
HH_POS_HOMED_GATE = 1
HH_POS_LOADED = 10
HH_ENCODER = 'encoder'
# Sensors of one gate: mmu_entry_3, mmu_exit_3 (v3: mmu_pre_gate_3, ...)
HH_GATE_SENSOR_RE = re.compile(r"mmu_\w*?_(\d+)$")
SENSOR_SETTLE_TIME = 0.5

class HappyHareCompat(FrameworkCompat):
    name = 'happy_hare'
    def __init__(self, mgr):
        self.mgr = mgr
        self.printer = mgr.printer
        self.lanes = {}   # gate number -> ParallelLane
        self.mmu = None
        self.moving = {}  # gate number -> operations that move its lane
        for lane in mgr.lanes.values():
            if lane.driver == 'happy_hare':
                gate = lane.driver_opts['hh_gate']
                self.lanes[gate] = lane
                lane.compat = self
                lane.hh_gate = gate
        self._fix_trapq_append()
        if not self.lanes:
            return
        self.printer.register_event_handler("klippy:ready", self._ready)
    def _fix_trapq_append(self):
        # Happy Hare calls trapq_append() with the arguments of stock
        # Klipper; Snapmaker's version needs one more ("line")
        backend = self.mgr.pm.backend
        if not getattr(backend, 'trapq_has_line', False):
            return
        raw = backend.ffi_lib.trapq_append
        def trapq_append(*args):
            return raw(*(args + (0xFFFFFFFF,)))
        count = 0
        for name, obj in self.printer.lookup_objects():
            if name.startswith('mmu_stepper') and \
               getattr(obj, 'trapq_append', None) == raw:
                obj.trapq_append = trapq_append
                count += 1
        if count:
            logging.info("parallel_compat: adapted trapq_append of %d Happy"
                         " Hare steppers", count)
    def _find_mmu(self):
        obj = self.printer.lookup_object('mmu', None)
        if obj is not None and hasattr(obj, '_load_gate'):
            return obj
        for name, obj in self.printer.lookup_objects():
            if hasattr(obj, '_load_gate') and hasattr(obj, 'gate_selected'):
                return obj
        return None
    def _ready(self):
        mmu = self._find_mmu()
        if mmu is None:
            logging.warning("parallel_compat: Happy Hare controller not"
                            " found - staging disabled")
            return
        self.mmu = mmu
        orig = mmu._load_gate
        compat = self
        def _load_gate(*args, **kwargs):
            return compat.load_gate(orig, args, kwargs)
        mmu._load_gate = _load_gate
        self._start_mirror()
        logging.info("parallel_compat: Happy Hare staging credit enabled")
    # Happy Hare parameters (v4: per unit, v3: attributes of the controller)
    def _param(self, gate, name, default=None):
        mmu = self.mmu
        try:
            return getattr(mmu.mmu_unit(gate).p, name)
        except Exception:
            return getattr(mmu, name, default)
    def _gate_sensor(self, gate):
        """(read function, shared) of the sensor Happy Hare homes to."""
        endstop = self._param(gate, 'gate_homing_endstop')
        sm = getattr(self.mmu, 'sensor_manager', None)
        if endstop in (None, HH_ENCODER) or sm is None:
            return None, False
        if sm.check_gate_sensor(endstop, gate) is not None:
            return (lambda: bool(sm.check_gate_sensor(endstop, gate))), False
        # One sensor for all gates of the unit (mmu_shared_exit / mmu_gate)
        sensors = getattr(sm, 'all_sensors_map', None)
        if sensors is None:
            sensors = getattr(sm, 'all_sensors', {})
        sensor = sensors.get(endstop)
        if sensor is None:
            try:
                sensor = sensors.get(sm.get_qualified_endstop_name(
                    endstop, self.mmu.mmu_unit(gate)))
            except Exception:
                sensor = None
        helper = getattr(sensor, 'runout_helper', None)
        if helper is None:
            return None, False
        return (lambda: bool(helper.filament_present)), True
    def track_reference(self, lane):
        if self.mmu is None:
            return None
        read, shared = self._gate_sensor(lane.hh_gate)
        if read is None or (shared and read()):
            return None
        return ReferenceTracker(self.printer.get_reactor(), lane.motor, read)
    def load_gate(self, orig, args, kwargs):
        gate = getattr(self.mmu, 'gate_selected', -1)
        lane = self.lanes.get(gate)
        if lane is None:
            return orig(*args, **kwargs)
        self._wait_lane(lane)
        if lane.state != pl.LANE_STAGED:
            return orig(*args, **kwargs)
        travel, ref = lane.staged_travel, lane.ref_travel
        self._consume(lane)
        if self._param(gate, 'gate_homing_endstop') == HH_ENCODER:
            # Happy Hare measures from where the filament is now
            parked = abs(self._param(gate, 'gate_parking_distance', 0.) or 0.)
            extra = max(0., travel - parked)
            overshoot = orig(*args, **kwargs) or 0.
            logging.info("parallel_compat: HH gate %d overshoot %.1f + %.1f",
                         gate, overshoot, extra)
            return overshoot + extra
        if ref is not None:
            read, shared = self._gate_sensor(gate)
            if read is not None and read() and self._mark_homed(gate):
                logging.info("parallel_compat: HH gate %d already %.1fmm past"
                             " its sensor", gate, ref)
                return ref
        return orig(*args, **kwargs)
    def _mark_homed(self, gate):
        """Same bookkeeping as Happy Hare's successful gate homing."""
        mmu = self.mmu
        try:
            status = max(mmu.gate_status[gate], HH_GATE_AVAILABLE)
            maps = getattr(mmu, 'gate_maps', None)
            if maps is not None and hasattr(mmu, '_set_gate_homed_state'):
                maps.set_gate_status(gate, status)
                mmu._set_gate_homed_state(mmu._gate_profile())
            else:
                mmu._set_gate_status(gate, status)
                mmu._set_filament_pos_state(HH_POS_HOMED_GATE)
            return True
        except Exception:
            logging.exception("parallel_compat: unknown Happy Hare version -"
                              " gate %d is homed the normal way", gate)
            return False
    def get_material(self, lane):
        res = []
        for attr in ('gate_material', 'gate_temperature'):
            values = getattr(self.mmu, attr, None) or ()
            value = values[lane.hh_gate] if lane.hh_gate < len(values) \
                else None
            res.append(value or None)
        if not isinstance(res[1], (int, float)) or res[1] <= 0:
            res[1] = None
        return res[0], res[1]
    def is_free(self, lane):
        if self.mmu is None:
            return False
        if getattr(self.mmu, 'action', HH_ACTION_IDLE) != HH_ACTION_IDLE:
            return False
        if getattr(self.mmu, 'gate_selected', -1) != lane.hh_gate:
            return True
        # tool_changes: parallel - the gate stays selected after we loaded
        # or released it
        return (not lane.stage_only and getattr(self.mmu, 'filament_pos', -1)
                == HH_POS_UNLOADED)
    # tool_changes: parallel.  Happy Hare thinks of one filament that is
    # either loaded or not.  It is told "loaded" while the head prints (gear
    # motor synced to the extruder, runout detection, ...) and "unloaded"
    # while the head is parked and Klipper Parallel moves the filament.
    def note_active(self, lane, active):
        mmu = self.mmu
        if mmu is None:
            return
        # From now on our bookkeeping counts, not the mirrored one
        if lane.state == pl.LANE_LOADED:
            lane.loaded_by = 'parallel'
        # Happy Hare knows one loaded gate.  What it is told here is not an
        # unload by Happy Hare itself.
        for other in self.lanes.values():
            other.framework_loaded = False
        if not active:
            if getattr(mmu, 'gate_selected', -1) != lane.hh_gate or \
               getattr(mmu, 'filament_pos', None) == HH_POS_UNLOADED:
                return
            # Pulling the filament back is not a runout
            self._set_runout(False)
        self.mgr.gcode.run_script_from_command(
            "MMU_RECOVER GATE=%d LOADED=%d" % (lane.hh_gate, active))
        if active:
            lane.framework_loaded = True
            self._set_runout(True)
    def is_synced(self, lane):
        mmu = self.mmu
        if mmu is None or getattr(mmu, 'gate_selected', -1) != lane.hh_gate:
            return False
        try:
            if hasattr(mmu, 'drive'):                                   # v4
                return bool(mmu.drive().is_synced_to_extruder())
            return bool(mmu.mmu_toolhead.is_gear_synced_to_extruder())  # v3
        except Exception:
            logging.info("parallel_compat: HH gear sync state unknown")
            return False
    # While one gate prints, Happy Hare watches the sensors of all gates.  A
    # lane that we pull back from one of them is not a runout.
    def note_moving(self, lane, moving):
        if moving:
            self._suspend_sensors(lane.hh_gate, True)
            return
        # The last sensor change may still be on its way
        reactor = self.printer.get_reactor()
        reactor.register_callback(
            lambda e, g=lane.hh_gate: self._suspend_sensors(g, False),
            reactor.monotonic() + SENSOR_SETTLE_TIME)
    def _suspend_sensors(self, gate, suspend):
        count = self.moving.get(gate, 0) + (1 if suspend else -1)
        self.moving[gate] = count
        if count != (1 if suspend else 0):
            return
        sm = getattr(self.mmu, 'sensor_manager', None)
        sensors = getattr(sm, 'all_sensors_map', None)
        if sensors is None:
            sensors = getattr(sm, 'all_sensors', None) or {}
        reactor = self.printer.get_reactor()
        for name, sensor in sensors.items():
            m = HH_GATE_SENSOR_RE.search(name)
            helper = getattr(sensor, 'runout_helper', None)
            if m is None or int(m.group(1)) != gate or helper is None:
                continue
            if hasattr(helper, 'suspend_events'):
                helper.suspend_events(suspend)
            elif hasattr(helper, 'min_event_systime'):
                helper.min_event_systime = (reactor.NEVER if suspend
                                            else reactor.monotonic())
    def _set_runout(self, enable):
        # v4, v3
        names = (('_enable_filament_monitoring', '_enable_runout') if enable
                 else ('_disable_filament_monitoring', '_disable_runout'))
        for name in names:
            fn = getattr(self.mmu, name, None)
            if fn is not None:
                fn()
                return
    def refresh(self, lane):
        mmu = self.mmu
        if mmu is None or lane.is_busy() and lane.state == pl.LANE_BUSY:
            return
        gate = lane.hh_gate
        pos = getattr(mmu, 'filament_pos', None)
        if pos is not None:
            self._mirror_loaded(
                lane, pos >= HH_POS_LOADED
                and getattr(mmu, 'gate_selected', -1) == gate,
                pos == HH_POS_UNLOADED)
        status = getattr(mmu, 'gate_status', None)
        if status is not None and gate < len(status) and status[gate] >= 0:
            self._mirror_present(lane, status[gate] > 0)
