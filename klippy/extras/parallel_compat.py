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
# its filament is already staged_travel millimetres closer to the toolhead
# than the framework believes.  The framework's own load routine must then
# move that much less:
#
#   * Happy Hare: MmuFilamentMovement._load_bowden(length, start_pos)
#     accepts start_pos = "distance already consumed before the bowden move
#     begins" - we add the staged travel for the selected gate.
#   * AFC: unit.load_then_home(lane, distance, ...) feeds 'distance' from
#     the hub towards the toolhead (then homes to the toolhead sensor) - we
#     subtract the staged travel.
#
# After the credit is consumed the lane is marked parked again from our
# point of view and the framework owns it (it will mark it loaded).

import logging
from . import parallel_lanes as pl

MIN_REMAINING = 5.   # never ask a framework to move less than this

def setup(mgr):
    U1Compat(mgr)
    AfcCompat(mgr)
    HappyHareCompat(mgr)

######################################################################
# Snapmaker U1
######################################################################

class U1Compat(object):
    """Defaults for the Snapmaker U1 (4 heads, per head runout sensors)."""
    def __init__(self, mgr):
        self.mgr = mgr
        printer = mgr.printer
        is_u1 = printer.lookup_object('extruder_list', None) is not None or \
            printer.lookup_object('print_task_config', None) is not None
        self.is_u1 = is_u1
        if not is_u1:
            return
        for head in mgr.heads.values():
            if head.runout_sensor_name is None:
                name = 'filament_motion_sensor e%d_filament' % (head.index,)
                if printer.lookup_object(name, None) is not None:
                    head.runout_sensor_name = name
            if head.toolhead_sensor is None:
                name = 'filament_motion_sensor e%d_filament' % (head.index,)
                if printer.lookup_object(name, None) is not None:
                    from . import parallel_sensor
                    head.toolhead_sensor = parallel_sensor.SwitchSensorWrapper(
                        printer, 'u1 e%d toolhead' % (head.index,), name)
                    head.toolhead_sensor._connect()
        logging.info("parallel_compat: Snapmaker U1 defaults applied")

######################################################################
# AFC-Klipper-Add-On
######################################################################

class AfcCompat(object):
    def __init__(self, mgr):
        self.mgr = mgr
        self.printer = mgr.printer
        self.lanes = {}   # AFC lane name -> ParallelLane
        for lane in mgr.lanes.values():
            if lane.driver == 'afc':
                afc_name = lane.driver_opts['afc_lane']
                self.lanes[afc_name] = lane
                lane.compat = self
        if not self.lanes:
            return
        self.printer.register_event_handler("klippy:ready", self._ready)
        self.wrapped_units = set()
    def _lookup_afc_lane(self, name):
        for prefix in ('AFC_stepper', 'AFC_lane'):
            obj = self.printer.lookup_object('%s %s' % (prefix, name), None)
            if obj is not None:
                return obj
        return None
    def _ready(self):
        for afc_name, lane in self.lanes.items():
            obj = self._lookup_afc_lane(afc_name)
            if obj is None:
                logging.warning("parallel_compat: AFC lane '%s' not found",
                                afc_name)
                continue
            lane.afc_obj = obj
            unit = getattr(obj, 'unit_obj', None)
            if unit is None or id(unit) in self.wrapped_units:
                continue
            if not hasattr(unit, 'load_then_home'):
                logging.warning("parallel_compat: AFC unit has no"
                                " load_then_home - staging credit disabled")
                continue
            self._wrap_unit(unit)
        timer = self.printer.get_reactor().register_timer(self._mirror)
        self.printer.get_reactor().update_timer(timer, self.printer
                                                .get_reactor().NOW)
    def _wrap_unit(self, unit):
        orig = unit.load_then_home
        compat = self
        def load_then_home(cur_lane, distance, *args, **kwargs):
            distance = compat.credit(cur_lane, distance)
            return orig(cur_lane, distance, *args, **kwargs)
        unit.load_then_home = load_then_home
        self.wrapped_units.add(id(unit))
        logging.info("parallel_compat: AFC unit %s staging credit enabled",
                     getattr(unit, 'name', '?'))
    def credit(self, afc_lane, distance):
        lane = self.lanes.get(getattr(afc_lane, 'name', None))
        if lane is None or lane.state != pl.LANE_STAGED:
            return distance
        if lane.is_busy():
            lane.op.wait(60.)
        travel = lane.staged_travel
        new = max(MIN_REMAINING, distance - travel)
        logging.info("parallel_compat: AFC %s load %.1f -> %.1f (staged %.1f)",
                     lane.name, distance, new, travel)
        lane.staged_travel = 0.
        lane.set_state(pl.LANE_PARKED)
        return new
    def is_free(self, lane):
        obj = getattr(lane, 'afc_obj', None)
        if obj is None:
            return False
        return not getattr(obj, 'tool_loaded', False)
    def _mirror(self, eventtime):
        # Mirror AFC's view of loaded / empty lanes into our bookkeeping
        for lane in self.lanes.values():
            obj = getattr(lane, 'afc_obj', None)
            if obj is None or lane.is_busy():
                continue
            if getattr(obj, 'tool_loaded', False):
                if lane.state != pl.LANE_LOADED:
                    lane.set_state(pl.LANE_LOADED)
                    lane.head.loaded_lane = lane
            elif lane.state == pl.LANE_LOADED:
                if lane.head.loaded_lane is lane:
                    lane.head.loaded_lane = None
                lane.set_state(pl.LANE_PARKED)
            prep = getattr(obj, 'prep_state', None)
            if prep is False and lane.state == pl.LANE_PARKED:
                lane.set_state(pl.LANE_EMPTY)
            elif prep and lane.state == pl.LANE_EMPTY:
                lane.set_state(pl.LANE_PARKED)
        return eventtime + 1.

######################################################################
# Happy Hare
######################################################################

class HappyHareCompat(object):
    def __init__(self, mgr):
        self.mgr = mgr
        self.printer = mgr.printer
        self.gates = {}   # gate number -> ParallelLane
        for lane in mgr.lanes.values():
            if lane.driver == 'happy_hare':
                gate = lane.driver_opts['hh_gate']
                self.gates[gate] = lane
                lane.compat = self
                lane.hh_gate = gate
        if not self.gates:
            return
        self.mmu = None
        self.printer.register_event_handler("klippy:ready", self._ready)
    def _find_mmu(self):
        for name in ('mmu',):
            obj = self.printer.lookup_object(name, None)
            if obj is not None and hasattr(obj, '_load_bowden'):
                return obj
        for name, obj in self.printer.lookup_objects():
            if hasattr(obj, '_load_bowden') and hasattr(obj, 'gate_selected'):
                return obj
        return None
    def _ready(self):
        mmu = self._find_mmu()
        if mmu is None:
            logging.warning("parallel_compat: Happy Hare controller not"
                            " found - staging credit disabled")
            return
        self.mmu = mmu
        orig = mmu._load_bowden
        compat = self
        def _load_bowden(length=None, start_pos=0., *args, **kwargs):
            start_pos = compat.credit(start_pos)
            return orig(length, start_pos, *args, **kwargs)
        mmu._load_bowden = _load_bowden
        reactor = self.printer.get_reactor()
        timer = reactor.register_timer(self._mirror)
        reactor.update_timer(timer, reactor.NOW)
        logging.info("parallel_compat: Happy Hare staging credit enabled")
    def credit(self, start_pos):
        gate = getattr(self.mmu, 'gate_selected', -1)
        lane = self.gates.get(gate)
        if lane is None or lane.state != pl.LANE_STAGED:
            return start_pos
        if lane.is_busy():
            lane.op.wait(60.)
        travel = lane.staged_travel
        logging.info("parallel_compat: HH gate %d start_pos %.1f -> %.1f",
                     gate, start_pos, start_pos + travel)
        lane.staged_travel = 0.
        lane.set_state(pl.LANE_PARKED)
        return start_pos + travel
    def is_free(self, lane):
        if self.mmu is None:
            return False
        return getattr(self.mmu, 'gate_selected', -1) != lane.hh_gate
    def _mirror(self, eventtime):
        mmu = self.mmu
        status = getattr(mmu, 'gate_status', None)
        if status is None:
            return eventtime + 2.
        for gate, lane in self.gates.items():
            if lane.is_busy() or gate >= len(status):
                continue
            if status[gate] == 0 and lane.state == pl.LANE_PARKED:
                lane.set_state(pl.LANE_EMPTY)
            elif status[gate] > 0 and lane.state == pl.LANE_EMPTY:
                lane.set_state(pl.LANE_PARKED)
        return eventtime + 1.
