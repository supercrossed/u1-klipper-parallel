# Lane / toolhead manager for seamless MMU + toolchanger tool changes
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Model
# =====
#
#   lane  -> feeds one physical toolhead ("head") through an optional merge
#   head  -> a physical extruder (U1: extruder, extruder1, extruder2, ...)
#   tool  -> a slicer tool number (T0..Tn).  Each tool maps to one lane.
#
# Lane states:
#   empty    no filament at the lane gate
#   parked   filament at its normal rest position (gate / hub)
#   staged   filament advanced to the staging point (just before the merge)
#   loaded   filament in the head's extruder gears (ready to print/prime)
#   busy     a background operation is moving this lane
#   error    an operation failed (see 'error' in the status)
#
# The key operation is PREPARE: while one head prints, a parked head is
# emptied (if it holds another lane) and loaded with the lane of the next
# tool - entirely with background motion (no toolhead flush, no pause).
# When the slicer then asks for that tool, the change is just the physical
# head swap.  For a lane change on the *active* head (unavoidable unload /
# load), the next lane is pre-staged up to the merge so only the short
# merge -> extruder distance remains.

import logging, json, os, re
import gcode
from . import parallel_material, parallel_motion, parallel_sensor
from .parallel_motion import MotionRequest

LANE_EMPTY = 'empty'
LANE_PARKED = 'parked'
LANE_STAGED = 'staged'
LANE_LOADED = 'loaded'
LANE_BUSY = 'busy'
LANE_ERROR = 'error'
LANE_STATES = (LANE_EMPTY, LANE_PARKED, LANE_STAGED, LANE_LOADED, LANE_BUSY,
               LANE_ERROR)

POLL_TIME = 0.050
STOP_TIMEOUT = 10.
PRESS_TIME = 1.         # the extruder starts this much after its command
START_SLACK = 0.050     # lets both motors of a combined move start together
HEAT_RETRY_TIME = 1.    # background heat that waits for a free heater slot
# Snapmaker U1: a heater within this of its target needs no slot
# (INACTIVE_EXTRUDER_TEMP_DELTA of heaters.py)
HEAT_SLOT_DELTA = 2.
DEFAULT_TIP_MOVES = "-2:30, 1:10, -4:40"
DEFAULT_LANE_ACCEL = 600.

# Characters that would end a quoted G-Code parameter or the command
UNSAFE_PARAM_R = re.compile(r'["\';#*\r\n]')

class LaneError(gcode.CommandError):
    pass

class OpCancelled(Exception):
    pass

######################################################################
# Lane motors (how a lane moves filament)
######################################################################

class _DoneRequest(object):
    """Already completed request (for motors without async support)."""
    def __init__(self, result='ok'):
        self.done = True
        self.result = result
        self.triggered = (result == 'triggered')
        self.trigger_pos = None
    def wait(self, reactor, timeout=None, can_pause=True):
        return True

class StepperMotor(object):
    """Dedicated [background_stepper]."""
    kind = 'stepper'
    def __init__(self, lane, bgs):
        self.lane = lane
        self.bgs = bgs
        self.mover = bgs.get_mover()
    def acquire(self):
        return True
    def release(self):
        return True
    def move(self, distance, speed, accel):
        return self.bgs.move(distance, speed, accel)
    def seek(self, distance, sensor, trigger, offset, speed, seek_speed,
             window, accel, max_overshoot=0.):
        return self.bgs.seek(distance, sensor, trigger, offset, speed,
                             seek_speed, window, accel,
                             max_overshoot=max_overshoot)
    def stop(self):
        self.bgs.stop()
    def set_enable(self, enable):
        self.bgs.set_enable(enable)
    def is_busy(self):
        return self.mover.is_moving()
    def can_sync(self):
        return True
    def sync_to_extruder(self, name):
        self.bgs.sync_to_extruder(name)
    def get_position(self):
        return self.mover.get_position()

class LeaseMotor(object):
    """Borrowed stepper (AFC lane stepper, Happy Hare gear stepper, ...)."""
    kind = 'lease'
    def __init__(self, lane, lease, speed, accel):
        self.lane = lane
        self.lease = lease
        self.speed = speed
        self.accel = accel
        self.users = 0
        # The owner has to wait for the complete lane operation
        lease.holders.append(lane.is_busy)
    def acquire(self):
        self.lease.acquire()
        self.users += 1
        return True
    def release(self):
        self.users = max(0, self.users - 1)
        if self.users == 0 and self.lease.active:
            self.lease.release(wait=True)
        return True
    @property
    def mover(self):
        return self.lease.mover
    def move(self, distance, speed, accel):
        req = MotionRequest('move', target=distance, relative=True,
                            speed=speed or self.speed,
                            accel=accel or self.accel)
        return self.mover.submit(req)
    def seek(self, distance, sensor, trigger, offset, speed, seek_speed,
             window, accel, max_overshoot=0.):
        req = MotionRequest('seek', target=distance, relative=True,
                            speed=speed or self.speed,
                            accel=accel or self.accel,
                            seek_speed=seek_speed, seek_window=window,
                            sensor=sensor, trigger_state=trigger,
                            trigger_offset=offset,
                            max_overshoot=max_overshoot)
        return self.mover.submit(req)
    def stop(self):
        self.mover.stop()
    def is_busy(self):
        return self.lease.active and self.mover.is_moving()
    def can_sync(self):
        return False
    def sync_to_extruder(self, name):
        raise LaneError("%s: leased steppers are synced by their owner"
                        " (AFC / Happy Hare)" % (self.lane.name,))
    def get_position(self):
        return self.lease.total_moved + (self.mover.get_position()
                                         if self.lease.active else 0.)

class U1FeederMotor(object):
    """Snapmaker U1 built-in feeder channel (experimental).

    Each U1 feed module has ONE DC motor and a swing gear: direction A
    drives channel 1, direction B drives channel 2.  So a native feeder can
    only push filament forward, and the two channels of a module can not
    move at the same time.  After feeding, the gear is put back in neutral
    so the head extruder can pull the filament freely.  Retracting a native
    lane is done by the head extruder (idle_unload_distance must clear the
    merge), so place the Y-merge close to the toolhead inlet.
    """
    kind = 'u1_feeder'
    can_retract = False
    def __init__(self, lane, feed_obj_name, channel, mm_per_second, power):
        self.lane = lane
        self.printer = lane.printer
        self.reactor = lane.reactor
        self.feed_obj_name = feed_obj_name
        self.channel = channel
        self.mm_per_second = mm_per_second
        self.power = power
        self.module_locks = lane.mgr.feeder_locks
        self.feed = None
        self.running = False
        self.stop_requested = False
        self.pos = 0.
    def _feed(self):
        if self.feed is None:
            self.feed = self.printer.lookup_object(self.feed_obj_name)
        return self.feed
    def acquire(self):
        return True
    def release(self):
        return True
    def _lock(self):
        key = self.feed_obj_name
        while self.module_locks.get(key):
            self.reactor.pause(self.reactor.monotonic() + 0.05)
        self.module_locks[key] = True
    def _unlock(self):
        self.module_locks[self.feed_obj_name] = False
    def _run(self, duration, sensor=None, trigger=True):
        # Runs inside a lane operation greenlet (may pause)
        feed = self._feed()
        motor = feed.motor
        direction = 1 if self.channel == 0 else 2  # DIR_A ch1, DIR_B ch2
        self._lock()
        self.running = True
        self.stop_requested = False
        triggered = False
        start = self.reactor.monotonic()
        try:
            motor.run(direction, self.power)
            while True:
                now = self.reactor.monotonic()
                if sensor is not None and sensor.get_state() == trigger:
                    triggered = True
                    break
                if now - start >= duration or self.stop_requested:
                    break
                self.reactor.pause(now + 0.010)
        finally:
            motor.run(0, 0)
            elapsed = self.reactor.monotonic() - start
            self.pos += elapsed * self.mm_per_second
            try:
                feed._hang_neutral(self.channel)
            except Exception:
                logging.exception("parallel_lanes: feeder neutral failed")
            self.running = False
            self._unlock()
        if self.stop_requested and not triggered:
            raise OpCancelled()     # the filament is somewhere in between
        return triggered
    def move(self, distance, speed, accel):
        if distance <= 0.:
            logging.info("parallel_lanes: %s native feeder can not retract"
                         " (%.1fmm ignored)", self.lane.name, distance)
            return _DoneRequest('ok')
        self._run(distance / self.mm_per_second)
        return _DoneRequest('ok')
    def seek(self, distance, sensor, trigger, offset, speed, seek_speed,
             window, accel, max_overshoot=0.):
        if distance <= 0.:
            return _DoneRequest('not_triggered')
        if sensor is not None and sensor.get_state() == trigger:
            hit = True
        else:
            hit = self._run(distance / self.mm_per_second, sensor, trigger)
        if hit and offset > 0.:
            self._run(offset / self.mm_per_second)
        return _DoneRequest('triggered' if hit else 'not_triggered')
    def stop(self):
        self.stop_requested = True
    def is_busy(self):
        return self.running
    def can_sync(self):
        return False
    def sync_to_extruder(self, name):
        raise LaneError("U1 feeder lanes can not be synced")
    def get_position(self):
        return self.pos

######################################################################
# Background operation (greenlet)
######################################################################

class LaneOp(object):
    def __init__(self, mgr, name, func, *args):
        self.mgr = mgr
        self.name = name
        self.func = func
        self.args = args
        self.done = False
        self.error = None
        self.result = None
        self.cancel_requested = False
        self.phase = 'queued'
        self.lanes = []             # lanes this operation has moved
        self.wait_for = []          # operations that have to finish first
        self.ready_msg = None       # shown in the console when it worked
        self.started_at = mgr.reactor.monotonic()
        mgr.reactor.register_callback(self._run)
    def _run(self, eventtime):
        try:
            for other in self.wait_for:
                self.mgr.wait_other_op(self, other)
            self.check()
            self.result = self.func(self, *self.args)
        except OpCancelled:
            self.error = 'cancelled'
        except LaneError as e:
            self.error = str(e)
        except self.mgr.printer.command_error as e:
            self.error = str(e)
        except Exception as e:
            logging.exception("parallel_lanes: operation %s failed",
                              self.name)
            self.error = "internal error: %s" % (e,)
        finally:
            for lane in self.lanes:
                # Stopped half way: the filament position is not known
                if lane.state == LANE_BUSY:
                    lane.set_state(LANE_ERROR, self.error or "interrupted")
                if lane.compat is not None:
                    lane.compat.note_moving(lane, False)
            self.done = True
            self.mgr.note_op_done(self)
    def begin_lane(self, lane):
        if lane not in self.lanes:
            self.lanes.append(lane)
            if lane.compat is not None:
                lane.compat.note_moving(lane, True)
        lane.set_state(LANE_BUSY)
    def check(self):
        if self.cancel_requested:
            raise OpCancelled()
    def set_phase(self, phase):
        self.phase = phase
        self.mgr.debug("%s: %s" % (self.name, phase))
    def wait(self, timeout=None):
        reactor = self.mgr.reactor
        eventtime = reactor.monotonic()
        end = None if timeout is None else eventtime + timeout
        while not self.done:
            if end is not None and eventtime > end:
                return False
            eventtime = reactor.pause(eventtime + POLL_TIME)
        return True

######################################################################
# Head (physical toolhead)
######################################################################

def parse_tip_moves(config, text):
    """'mm:speed, mm:speed, ...' -> [(mm, speed), ...]"""
    moves = []
    for item in text.split(','):
        item = item.strip()
        if not item:
            continue
        try:
            dist, speed = [float(v) for v in item.split(':')]
        except ValueError:
            dist = speed = None
        if speed is None or speed <= 0.:
            raise config.error(
                "Option 'idle_unload_tip_moves' in section '%s' has to be a"
                " list of mm:speed, not '%s'" % (config.get_name(), item))
        moves.append((dist, speed))
    return moves

class ParallelHead(object):
    def __init__(self, config, mgr):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.mgr = mgr
        self.name = config.get_name().split(None, 1)[1]
        self.extruder_name = config.get('extruder', self.name)
        self.index = config.getint('index', None, minval=0)
        if self.index is None:
            n = self.extruder_name
            self.index = int(n[8:]) if n.startswith('extruder') and \
                n[8:].isdigit() else 0
        self.toolhead_sensor = parallel_sensor.lookup_sensor(
            config, config.get('toolhead_sensor', None))
        self.runout_sensor_name = config.get('runout_sensor', None)
        self.idle_unload = config.getchoice(
            'idle_unload', {'none': 'none', 'retract': 'retract',
                            'cut': 'cut'}, 'retract')
        self.idle_unload_temp = config.getfloat('idle_unload_temp', 220.,
                                                minval=0.)
        self.idle_unload_distance = config.getfloat('idle_unload_distance',
                                                    60., minval=0.)
        self.idle_unload_speed = config.getfloat('idle_unload_speed', 15.,
                                                 above=0.)
        self.idle_unload_tip_moves = parse_tip_moves(config, config.get(
            'idle_unload_tip_moves', DEFAULT_TIP_MOVES))
        self.idle_load_temp = config.getfloat('idle_load_temp', 0., minval=0.)
        self.grip_distance = config.getfloat('grip_distance', 20., minval=0.)
        self.grip_speed = config.getfloat('grip_speed', 5., above=0.)
        self.grip_requires_heat = config.getboolean('grip_requires_heat',
                                                    True)
        self.extruder_accel = config.getfloat('extruder_accel', 500.,
                                              above=0.)
        self.temp_tolerance = config.getfloat('temp_tolerance', 5., minval=0.)
        self.heat_timeout = config.getfloat('heat_timeout', 300., above=0.)
        self.loaded_lane = None
        self.needs_prime = False    # new lane loaded, not purged yet
        self.needs_grip = False     # ... and not in the extruder gears yet
        self.cut = False            # filament was cut, can be pulled cold
        # By an unload that was not finished, None: not known
        self.pulled = 0.
        self.op = None
        self.lease = None
        self.lanes = []
        self.heat_set = None        # target set by a background operation
        self.heat_restore = None    # target to go back to afterwards
        self.heat_restore_fixed = False     # ... asked for by somebody
        self.heat_need = None       # temperature heat_and_wait() waits for
        self.heat_touched = False   # somebody else set this heater meanwhile
        self.heat_off = False       # TURN_OFF_HEATERS during an operation
        self.residue = ("", 0.)     # material, temp of the previous lane
        mgr.register_head(self)
    def get_extruder(self):
        return self.printer.lookup_object(self.extruder_name)
    def is_active(self):
        th = self.printer.lookup_object('toolhead')
        ext = th.get_extruder()
        return getattr(ext, 'name', None) == self.extruder_name
    def is_parked(self):
        """In its dock.  The U1 keeps a toolhead as the active extruder
        after PARK_EXTRUDER."""
        fn = getattr(self.get_extruder(), 'get_extruder_activate_status',
                     None)
        if fn is None:
            return not self.is_active()
        name, state = fn()[0]       # state 0: picked up, 1: all parked
        return state == 1 or (state == 0 and name != self.extruder_name)
    def note_residue(self):
        """The loaded lane leaves: what stays in the nozzle is its filament,
        if it has been there."""
        if self.loaded_lane is not None and not self.needs_prime:
            self.residue = self.mgr.materials.describe(self.loaded_lane)
            self.mgr.request_save()
    def needs_active_unload(self, lane):
        """Holds another lane that can only be unloaded by the active head
        (a toolhead cutter works with the head picked up)."""
        return (self.loaded_lane not in (None, lane) and not self.cut
                and not self.needs_grip
                and self.idle_unload in ('cut', 'none'))
    def get_lease(self):
        if self.lease is None:
            self.lease = self.mgr.pm.get_lease(self.extruder_name)
            self.lease.holders.append(self.is_busy)
        return self.lease
    def is_busy(self):
        return self.op is not None and not self.op.done
    # Runout suppression (U1 pauses when ANY head's sensor clears)
    def suppress_runout(self, suppress):
        if not self.runout_sensor_name:
            return
        obj = self.printer.lookup_object(self.runout_sensor_name, None)
        helper = getattr(obj, 'runout_helper', None)
        if helper is None:
            return
        if suppress:
            if not hasattr(self, '_saved_sensor_enabled'):
                self._saved_sensor_enabled = helper.sensor_enabled
            helper.sensor_enabled = False
        elif hasattr(self, '_saved_sensor_enabled'):
            helper.sensor_enabled = self._saved_sensor_enabled
            del self._saved_sensor_enabled
    # Heater helpers (usable from an operation greenlet)
    def get_target_temp(self):
        heater = self.get_extruder().get_heater()
        eventtime = self.reactor.monotonic()
        return heater.get_temp(eventtime)
    def _set_background_heat(self, temp):
        heater = self.get_extruder().get_heater()
        cur, target = heater.get_temp(self.reactor.monotonic())
        if target >= temp:
            return
        if self.heat_set is None:
            self.heat_restore = target
            self.heat_restore_fixed = self.heat_touched or \
                self.name in self.mgr.materials.preheated
        self.heat_set = temp
        self.mgr.set_heater_temp(heater, temp)
    def _check_heat_off(self):
        if self.heat_off:
            raise LaneError("%s: the heaters were turned off" % (self.name,))
    def heat_and_wait(self, op, temp):
        self._check_heat_off()
        self._set_background_heat(temp)
        if not self.mgr.can_pause:
            return
        heater = self.get_extruder().get_heater()
        eventtime = self.reactor.monotonic()
        end = eventtime + self.heat_timeout
        self.heat_need = temp
        try:
            while True:
                op.check()
                self._check_heat_off()
                cur, target = heater.get_temp(eventtime)
                if cur >= temp - self.temp_tolerance:
                    return
                if self.mgr.heat_is_deferred(heater):
                    # U1: waits for a free heater slot, not heating yet
                    end = eventtime + self.heat_timeout
                if eventtime > end:
                    raise LaneError("%s: heat timeout (%.1f/%.1f)"
                                    % (self.name, cur, temp))
                eventtime = self.reactor.pause(eventtime + 0.250)
        finally:
            self.heat_need = None
    def note_heater_request(self, temp):
        """The slicer / user set this heater: its value wins."""
        self.heat_touched = True
        if self.mgr.is_paused() and (self.heat_set is not None
                                     or self.is_busy()):
            # PAUSE stored the temperature during our operation, RESUME will
            # bring it back when nobody needs it any more
            self.mgr.materials.note_paused_heat(self)
        if self.heat_set is None:
            return
        if self.heat_need is None or temp >= self.heat_need:
            self.heat_set = self.heat_restore = None
            return
        # A background operation waits for a higher temperature: the new
        # value is applied when the operation is finished
        self.heat_restore = temp
        self.heat_restore_fixed = True
        self.reactor.register_callback(self._reassert_heat)
    def note_heaters_off(self):
        """TURN_OFF_HEATERS: nothing may switch this heater on again."""
        self.heat_set = self.heat_restore = None
        self.heat_off = self.heat_touched = True
    def begin_op(self):
        self.heat_off = self.heat_touched = False
    def resumed(self, standby):
        """The print goes on.  RESUME has set the temperature that an
        operation had used when the print was paused: nobody asked for it."""
        self.heat_touched = self.heat_restore_fixed = False
        if standby is not None and not self.is_busy():
            self.cool_to(standby)
    def _reassert_heat(self, eventtime):
        if self.heat_need is not None and self.heat_set is not None:
            self.mgr.set_heater_temp(self.get_extruder().get_heater(),
                                     self.heat_set)
    def request_temp(self, temp, lower=False):
        """Temperature for the upcoming use of this (parked) head."""
        self.heat_touched = True
        if self.heat_set is not None:
            # A background operation is using the heater
            self.heat_restore = temp
            self.heat_restore_fixed = True
            if temp <= self.heat_set:
                return
            self.heat_set = temp
        heater = self.get_extruder().get_heater()
        target = self.mgr.heater_target(heater)
        if target < temp or (lower and target > temp):
            self.mgr.set_heater_temp(heater, temp)
    def cool_to(self, temp):
        """Never heats: the heater may be off or colder by now."""
        if self.heat_set is not None:
            self.heat_restore = min(self.heat_restore, temp)
            self.heat_restore_fixed = True
            return
        heater = self.get_extruder().get_heater()
        # Also a target that still waits for a heater slot
        if self.mgr.heater_target(heater) > temp:
            self.mgr.set_heater_temp(heater, temp)
    def restore_heat(self, standby=None):
        """End of a background operation.  standby: temperature to wait at
        unless somebody asked for another one in the meantime."""
        if self.heat_set is None:
            if standby is not None and not self.heat_touched and \
               self.name not in self.mgr.materials.preheated:
                # Still at the print temperature of its last use
                self.cool_to(standby)
            return
        restore = self.heat_restore
        if standby is not None and not self.heat_restore_fixed:
            restore = standby
        self.heat_set = self.heat_restore = None
        self.mgr.set_heater_temp(self.get_extruder().get_heater(), restore)
    def can_extrude_now(self):
        heater = self.get_extruder().get_heater()
        return getattr(heater, 'can_extrude', True)
    def get_status(self, eventtime):
        return {
            'extruder': self.extruder_name,
            'index': self.index,
            'loaded_lane': self.loaded_lane.name if self.loaded_lane else "",
            'active': self.is_active(),
            'busy': self.is_busy(),
            'op': self.op.name if self.is_busy() else "",
            'phase': self.op.phase if self.is_busy() else "",
            'needs_prime': self.needs_prime,
            'needs_grip': self.needs_grip,
            'cut': self.cut,
            'toolhead_sensor': (self.toolhead_sensor.get_state()
                                if self.toolhead_sensor else None),
        }

######################################################################
# Lane
######################################################################

class ParallelLane(object):
    def __init__(self, config, mgr):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.mgr = mgr
        self.name = config.get_name().split(None, 1)[1]
        self.head_name = config.get('head')
        self.tools = [int(t) for t in config.getlist('tools', ())]
        self.config_tools = list(self.tools)
        self.driver = config.getchoice('driver', {
            'stepper': 'stepper', 'lease': 'lease', 'afc': 'afc',
            'happy_hare': 'happy_hare', 'u1_feeder': 'u1_feeder'}, 'stepper')
        self.speed = config.getfloat('speed', 60., above=0.)
        # Not set: the value of the framework (AFC), else 600
        self.accel_config = config.getfloat('accel', None, above=0.)
        self.accel = self.accel_config or DEFAULT_LANE_ACCEL
        self.seek_speed = config.getfloat('seek_speed', 10., above=0.)
        self.load_seek_speed = config.getfloat('load_seek_speed',
                                               self.seek_speed, above=0.)
        self.seek_window = config.getfloat('seek_window', 40., minval=0.)
        self.seek_max_overshoot = config.getfloat('seek_max_overshoot', 10.,
                                                  minval=0.)
        self.gate_sensor = parallel_sensor.lookup_sensor(
            config, config.get('gate_sensor', None))
        self.staged_sensor_ref = config.get('staged_sensor', None)
        self.staged_sensor = parallel_sensor.lookup_sensor(
            config, self.staged_sensor_ref)
        self._toolhead_sensor_ref = config.get('toolhead_sensor', None)
        self.toolhead_sensor = parallel_sensor.lookup_sensor(
            config, self._toolhead_sensor_ref)
        self.staged_distance = config.getfloat('staged_distance', 500.,
                                               minval=0.)
        self.staged_offset = config.getfloat('staged_offset', 0.)
        self.seek_extra = config.getfloat('seek_extra', 60., minval=0.)
        self.load_distance = config.getfloat('load_distance', 100., minval=0.)
        self.toolhead_offset = config.getfloat('toolhead_offset', 0.)
        self.park_extra = config.getfloat('park_extra', 0., minval=0.)
        self.retries = config.getint('retries', 2, minval=0)
        self.retry_backoff = config.getfloat('retry_backoff', 20., minval=0.)
        self.sync_when_loaded = config.getboolean('sync_when_loaded', False)
        self.release_when_loaded = config.getboolean('release_when_loaded',
                                                     True)
        # AFC / Happy Hare normally load the heads themselves
        self.stage_only = config.getboolean(
            'stage_only', self.driver in ('afc', 'happy_hare')
            and mgr.framework_changes)
        self.initial_state = config.getchoice(
            'initial_state', {s: s for s in (LANE_EMPTY, LANE_PARKED,
                                             LANE_STAGED, LANE_LOADED)},
            LANE_PARKED)
        # Filament type, if neither the slicer nor a framework tells it
        self.material = config.get('material', None)
        self.material_source = None
        gcode_macro = self.printer.load_object(config, 'gcode_macro')
        self.on_loaded_template = gcode_macro.load_template(
            config, 'on_loaded_gcode', '')
        self.on_unloaded_template = gcode_macro.load_template(
            config, 'on_unloaded_gcode', '')
        self.config = config
        self._read_driver_options(config)
        self.motor = None
        self.state = self.initial_state
        self.error = ""
        self.staged_travel = 0.     # distance moved since parked
        # Distance from the normal rest position to the one it was staged
        # from (AFC lets a lane rest at the hub)
        self.rest_offset = 0.
        # Staging travel behind the framework's own reference point (AFC
        # hub, Happy Hare gate sensor).  None = reference not passed
        self.ref_travel = None
        # Between merge and toolhead.  In an error state it blocks the way
        self.in_path = False
        self.loaded_by = None       # 'parallel' or the framework's name
        self.framework_loaded = None    # what the framework said last
        self.synced = False
        self.head = None
        self.op = None
        self.compat = None          # framework adapter (AFC / Happy Hare)
        mgr.register_lane(self)
    def _read_driver_options(self, config):
        # All options must be read during config parsing (unused option
        # check), the motor objects are created at klippy:connect
        o = self.driver_opts = {}
        if self.driver == 'stepper':
            o['stepper'] = config.get('stepper')
        elif self.driver in ('lease', 'afc', 'happy_hare'):
            default = None
            if self.driver == 'afc':
                o['afc_lane'] = config.get('afc_lane', self.name)
                default = 'AFC_stepper %s' % (o['afc_lane'],)
            if self.driver == 'happy_hare':
                o['hh_gate'] = config.getint('hh_gate', minval=0)
            o['lease_stepper'] = config.get('lease_stepper', default)
        elif self.driver == 'u1_feeder':
            o['feeder'] = config.get('feeder')
            o['channel'] = config.getint('channel', minval=0, maxval=1)
            o['mm_per_second'] = config.getfloat('mm_per_second', 30.,
                                                 above=0.)
            o['power'] = config.getfloat('power', 1.0, above=0., maxval=1.)
    def setup_motor(self):
        o = self.driver_opts
        if self.driver == 'stepper':
            bgs = self.printer.lookup_object(
                'background_stepper %s' % (o['stepper'],), None)
            if bgs is None:
                raise self.printer.config_error(
                    "parallel_lane %s: unknown background_stepper '%s'"
                    % (self.name, o['stepper']))
            self.motor = StepperMotor(self, bgs)
        elif self.driver in ('lease', 'afc', 'happy_hare'):
            lease = self.mgr.pm.get_lease(o['lease_stepper'])
            self.motor = LeaseMotor(self, lease, self.speed, self.accel)
        elif self.driver == 'u1_feeder':
            self.motor = U1FeederMotor(
                self, 'filament_feed %s' % (o['feeder'],), o['channel'],
                o['mm_per_second'], o['power'])
    def get_sensor_for_toolhead(self):
        if self.toolhead_sensor is not None:
            return self.toolhead_sensor
        return self.head.toolhead_sensor if self.head else None
    def serves(self, tool):
        return tool in self.tools
    def is_busy(self):
        return self.op is not None and not self.op.done
    def set_state(self, state, error=""):
        old = self.state
        self.state = state
        self.error = error
        if state not in (LANE_LOADED, LANE_BUSY):
            self.loaded_by = None
        if state in (LANE_EMPTY, LANE_PARKED, LANE_STAGED):
            self.in_path = False
        if old != state:
            self.mgr.request_save()
            self.mgr.debug("lane %s: %s -> %s%s" % (
                self.name, old, state, (" (%s)" % error) if error else ""))
            self.printer.send_event("parallel_lanes:lane_state", self, old,
                                    state)
    def get_status(self, eventtime):
        return {
            'state': self.state,
            'error': self.error,
            'head': self.head_name,
            'tools': list(self.tools),
            'driver': self.driver,
            'stage_only': self.stage_only,
            'loaded_by': self.loaded_by or "",
            'busy': self.is_busy(),
            'op': self.op.name if self.is_busy() else "",
            'phase': self.op.phase if self.is_busy() else "",
            'staged_travel': round(self.staged_travel, 2),
            'gate': (self.gate_sensor.get_state()
                     if self.gate_sensor else None),
            'staged_sensor': (self.staged_sensor.get_state()
                              if self.staged_sensor else None),
        }

######################################################################
# Manager
######################################################################

class ParallelLanes(object):
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.pm = self.printer.load_object(config, 'parallel_motion')
        from . import parallel_compat
        parallel_compat.add_missing_toolhead_methods()
        self.gcode = self.printer.lookup_object('gcode')
        parallel_compat.share_tool_commands(self.gcode)
        gcode_macro = self.printer.load_object(config, 'gcode_macro')
        self.auto_prepare = config.getboolean('auto_prepare', True)
        self.prepare_on_idle_heads = config.getboolean(
            'prepare_on_idle_heads', True)
        self.stage_same_head = config.getboolean('stage_same_head', True)
        # Who changes tools that use AFC / Happy Hare lanes
        self.framework_changes = config.getchoice(
            'tool_changes', {'framework': True, 'parallel': False},
            'framework')
        self.wait_timeout = config.getfloat('wait_timeout', 240., above=0.)
        self.verbose = config.getboolean('verbose', False)
        # Keep AFC's "lane loaded in extruder" data up to date when Klipper
        # Parallel loads a parked head with an AFC lane
        self.sync_framework = config.getboolean('sync_framework', True)
        # Snapmaker U1: make "M104 T5" etc heat the head that tool 5 uses
        self.sync_u1_tool_map = config.getboolean('sync_u1_tool_map', True)
        # Lane states survive a restart ("none" disables)
        self.state_file = config.get('state_file', None)
        # Templates
        self.change_template = gcode_macro.load_template(
            config, 'change_gcode', 'T{params.HEAD_INDEX} A0')
        self.unload_template = gcode_macro.load_template(
            config, 'unload_gcode', '')
        self.load_template = gcode_macro.load_template(
            config, 'load_gcode', '')
        self.leave_template = gcode_macro.load_template(
            config, 'leave_gcode', '')
        self.arrival_template = gcode_macro.load_template(
            config, 'arrival_gcode', '')
        self.error_template = gcode_macro.load_template(
            config, 'error_gcode', '')
        self.heads = {}
        self.lanes = {}
        self.lane_order = []
        self.feeder_locks = {}
        self.sequence_callbacks = []
        self.materials = parallel_material.MaterialPlanner(self)
        self.own_heater_request = False
        # U1 heater queue: background targets that wait for a free slot,
        # and the targets that background operations have set
        self.deferred_heat = {}
        self.bg_targets = {}
        self.heat_timer = self.reactor.register_timer(self._retry_heat)
        self.save_timer = self.reactor.register_timer(self._save_state)
        self.tool_map = {}
        self.sequence = []
        self.seq_index = -1
        self.plan_file = ""         # print file of the sequence
        self.saved_plan = None      # plan of an interrupted print
        self.purge_length = None    # (tool, mm) of PARALLEL_TOOL_CHANGE
        self.current_tool = None
        self.last_error = ""
        self.ops_completed = 0
        self.ops_failed = 0
        self.changes_fast = 0
        self.changes_inline = 0
        self.can_pause = not self.printer.lookup_object('mcu').is_fileoutput()
        self.printer.register_event_handler("klippy:connect",
                                            self._handle_connect)
        self.printer.register_event_handler("klippy:ready",
                                            self._handle_ready)
        self.printer.register_event_handler("parallel_motion:pre_activate",
                                            self._handle_pre_activate)
        self.printer.register_event_handler("parallel_motion:pre_pick",
                                            self._wait_head_op)
        self.printer.register_event_handler("parallel_motion:owner_takeover",
                                            self._handle_owner_takeover)
        self.printer.register_event_handler("parallel_motion:stopped",
                                            self._handle_motion_stopped)
        self.pm.register_busy_check(self._any_op_running)
        self.printer.register_event_handler("klippy:shutdown",
                                            self._handle_shutdown)
        self._register_commands()
    # Registration
    def register_head(self, head):
        self.heads[head.name] = head
    def register_lane(self, lane):
        self.lanes[lane.name] = lane
        self.lane_order.append(lane.name)
    def _handle_connect(self):
        for lane in self.lanes.values():
            head = self.heads.get(lane.head_name)
            if head is None:
                raise self.printer.config_error(
                    "parallel_lane %s: unknown toolhead '%s'"
                    % (lane.name, lane.head_name))
            lane.head = head
            head.lanes.append(lane)
            lane.setup_motor()
            for t in lane.tools:
                if t in self.tool_map:
                    raise self.printer.config_error(
                        "T%d mapped to lanes %s and %s"
                        % (t, self.tool_map[t].name, lane.name))
                self.tool_map[t] = lane
        held = self._load_state()
        for lane in self.lanes.values():
            if lane.state == LANE_ERROR and \
               held.get(lane.head_name) == lane.name:
                # An unload that was not finished
                lane.head.loaded_lane = lane
            if lane.state != LANE_LOADED:
                continue
            if lane.head.loaded_lane is not None:
                logging.warning("parallel_lanes: toolhead %s can not hold both"
                                " %s and %s", lane.head.name,
                                lane.head.loaded_lane.name, lane.name)
                lane.state = LANE_ERROR
                lane.error = "two lanes loaded in one toolhead"
            else:
                lane.head.loaded_lane = lane
                lane.loaded_by = 'parallel'
        self._watch_heaters()
        from . import parallel_compat
        parallel_compat.setup(self)
    def _handle_ready(self):
        for head in self.heads.values():
            # Installs the owner guard
            try:
                head.get_lease()
            except self.printer.config_error as e:
                logging.warning("parallel_lanes: can not prepare toolhead %s"
                                " in the background: %s", head.name, e)
    def _handle_shutdown(self):
        for obj in list(self.lanes.values()) + list(self.heads.values()):
            if obj.op is not None and not obj.op.done:
                obj.op.cancel_requested = True
    def _wait_head_op(self, extruder, picked=False):
        # A background operation on that head must end first (command
        # context).  Before the pick it may take up to wait_timeout.  Once
        # the toolhead is picked up (picked) the operation is stopped.
        name = getattr(extruder, 'name', None)
        for head in self.heads.values():
            if head.extruder_name != name:
                continue
            if head.is_busy() and self.can_pause:
                op = head.op
                timeout = self.wait_timeout
                if picked:
                    op.cancel_requested = True
                    timeout = parallel_motion.STOP_WAIT_TIME
                    self.respond("parallel: %s picked up, stopping %s"
                                 % (head.name, op.name))
                else:
                    self.respond("parallel: %s waits for %s"
                                 % (head.name, op.name))
                if not op.wait(timeout):
                    op.cancel_requested = True
                    raise self.printer.command_error(
                        "Timeout waiting for %s before activating %s"
                        % (op.name, head.name))
    def _handle_pre_activate(self, extruder, picked=False):
        # An extruder becomes the active one (any toolchange path)
        name = getattr(extruder, 'name', None)
        try:
            self._wait_head_op(extruder, picked)
        finally:
            for head in self.heads.values():
                if head.extruder_name == name:
                    head.suppress_runout(False)
                    self.materials.head_activated(head)
    def _any_op_running(self):
        for obj in list(self.lanes.values()) + list(self.heads.values()):
            if obj.is_busy():
                return True
        return False
    def _handle_owner_takeover(self, lease):
        # The owner of a leased stepper (AFC, Happy Hare, the toolhead)
        # needs it now: cancel the operations that use it
        for lane in self.lanes.values():
            motor = getattr(lane, 'motor', None)
            if getattr(motor, 'lease', None) is lease and lane.is_busy():
                lane.op.cancel_requested = True
        for head in self.heads.values():
            if head.lease is lease and head.is_busy():
                head.op.cancel_requested = True
    def _handle_motion_stopped(self, reason):
        # All background motion was stopped (M84 while it ran): where the
        # filament of a moving lane is, is not known any more
        for obj in list(self.lanes.values()) + list(self.heads.values()):
            if obj.is_busy():
                obj.op.cancel_requested = True
        for lane in self.lanes.values():
            if lane.state == LANE_BUSY:
                lane.set_state(LANE_ERROR, reason)
    # Lane states across restarts
    def _get_state_file(self):
        if self.state_file is not None:
            name = self.state_file.strip()
            if name.lower() in ('', 'none'):
                return None
            return os.path.expanduser(name)
        get_dir = getattr(self.printer, 'get_snapmaker_config_dir', None)
        if get_dir is None or not self.can_pause:
            return None
        return os.path.join(get_dir("persistent"), "parallel_lanes.json")
    def _load_state(self):
        """Returns the lane that every toolhead holds."""
        held = {}
        path = self.state_file = self._get_state_file()
        if path is None or not os.path.exists(path):
            return held
        try:
            with open(path) as f:
                saved = json.load(f)
            lanes = saved.get('lanes', {})
            heads = saved.get('heads', {})
            for name, lane in self.lanes.items():
                st = lanes.get(name, {})
                state = st.get('state')
                if state not in LANE_STATES or \
                   st.get('head') != lane.head_name:
                    continue
                if state == LANE_BUSY:
                    state = LANE_ERROR
                    st['error'] = "interrupted by a restart"
                lane.state = state
                lane.error = str(st.get('error', ""))
                lane.staged_travel = float(st.get('staged_travel', 0.))
                lane.rest_offset = float(st.get('rest_offset', 0.))
                lane.in_path = bool(st.get('in_path', False))
                ref = st.get('ref_travel')
                lane.ref_travel = None if ref is None else float(ref)
            for name, head in self.heads.items():
                for attr in ('needs_prime', 'needs_grip', 'cut'):
                    setattr(head, attr, bool(heads.get(name, {}).get(
                        attr, False)))
                st = heads.get(name, {})
                held[name] = st.get('loaded_lane')
                if lanes.get(held[name], {}).get('state') == LANE_BUSY:
                    head.pulled = None      # stopped somewhere
                else:
                    pulled = st.get('pulled', 0.)
                    head.pulled = None if pulled is None else float(pulled)
                material, temp = st.get('residue', ("", 0.))
                head.residue = (str(material), float(temp))
            plan = saved.get('plan')
            if isinstance(plan, dict) and plan.get('sequence'):
                self.saved_plan = plan
        except Exception:
            logging.exception("parallel_lanes: unable to read %s", path)
        return held
    def request_save(self):
        if self.state_file:
            self.reactor.update_timer(self.save_timer,
                                      self.reactor.monotonic() + 0.5)
    def _save_state(self, eventtime):
        data = json.dumps({
            'lanes': {n: {'state': l.state, 'error': l.error,
                          'head': l.head_name,
                          'staged_travel': l.staged_travel,
                          'rest_offset': l.rest_offset,
                          'in_path': l.in_path,
                          'ref_travel': l.ref_travel}
                      for n, l in self.lanes.items()},
            'heads': {n: {'needs_prime': h.needs_prime,
                          'needs_grip': h.needs_grip, 'cut': h.cut,
                          'loaded_lane': (None if h.loaded_lane is None
                                          else h.loaded_lane.name),
                          'pulled': h.pulled, 'residue': h.residue}
                      for n, h in self.heads.items()},
            'plan': self._plan_data()}, indent=1)
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, 'w') as f:
                f.write(data)
            os.replace(tmp, self.state_file)
        except Exception:
            logging.exception("parallel_lanes: unable to write %s",
                              self.state_file)
        return self.reactor.NEVER
    # The tool plan survives a power loss / restart for the same file
    def _print_file(self):
        ps = self.printer.lookup_object('print_stats', None)
        return str(getattr(ps, 'filename', "") or "")
    def _plan_data(self):
        if not self.sequence:
            return None
        return {'file': self.plan_file, 'sequence': list(self.sequence),
                'index': self.seq_index,
                'materials': {str(t): dict(info) for t, info
                              in self.materials.tools.items()}}
    def _restore_plan(self):
        plan, self.saved_plan = self.saved_plan, None
        if plan is None or self.sequence or not plan.get('file') or \
           plan.get('file') != self._print_file():
            return
        try:
            seq = [int(t) for t in plan['sequence']]
            index = min(int(plan.get('index', -1)), len(seq) - 1)
            tools = {int(t): dict(info) for t, info
                     in plan.get('materials', {}).items()}
        except (TypeError, ValueError, AttributeError):
            logging.exception("parallel_lanes: saved plan")
            return
        self.sequence, self.seq_index = seq, index
        self.plan_file = plan['file']
        for t, info in tools.items():
            self.materials.tools.setdefault(t, info)
        self._note_tools(self.sequence)
        self.respond("parallel: tool plan of %s restored (change %d of %d)"
                     % (self.plan_file, index + 1, len(seq)))
    def _force_power_loss_snapshot(self):
        # Snapmaker U1: power loss recovery picks up the toolhead of its
        # last snapshot.  Take one after this line, not only every n lines.
        vsd = self.printer.lookup_object('virtual_sdcard', None)
        lines = getattr(vsd, 'lines', None)
        if lines is not None and \
           getattr(vsd, 'pl_next_save_line', None) is not None:
            vsd.pl_next_save_line = min(vsd.pl_next_save_line, lines)
    # Heater requests that do not come from a background operation
    def _watch_heaters(self):
        pheaters = self.printer.lookup_object('heaters', None)
        orig = getattr(pheaters, 'set_temperature', None)
        if orig is None:
            return
        mgr = self
        def set_temperature(heater, *args, **kwargs):
            if mgr.own_heater_request:
                return orig(heater, *args, **kwargs)
            temp = args[0] if args else kwargs.get('temp', 0.)
            mgr.deferred_heat.pop(heater, None)
            mgr.bg_targets.pop(heater, None)
            for head in mgr.heads.values():
                if head.get_extruder().get_heater() is heater:
                    head.note_heater_request(temp)
            mgr._make_heater_room(heater, temp)
            return orig(heater, *args, **kwargs)
        pheaters.set_temperature = set_temperature
        orig_off = getattr(pheaters, 'turn_off_all_heaters', None)
        if orig_off is None:
            return
        def turn_off_all_heaters(*args, **kwargs):
            # End of a print, idle timeout: no preheating after that, and
            # an operation that still runs goes on without heat
            mgr.materials.note_heaters_off()
            mgr.deferred_heat.clear()
            mgr.bg_targets.clear()
            for head in mgr.heads.values():
                head.note_heaters_off()
            return orig_off(*args, **kwargs)
        pheaters.turn_off_all_heaters = turn_off_all_heaters
    # Helpers
    def is_paused(self):
        pr = self.printer.lookup_object('pause_resume', None)
        return bool(getattr(pr, 'is_paused', False))
    def debug(self, msg):
        logging.info("parallel_lanes: %s", msg)
        if self.verbose:
            self.gcode.respond_info("parallel: %s" % (msg,))
    def respond(self, msg):
        logging.info("parallel_lanes: %s", msg)
        self.gcode.respond_info(msg)
    def set_heater_temp(self, heater, temp):
        """Heater target of a background operation (never waits)."""
        if self.printer.is_shutdown():
            return
        self.deferred_heat.pop(heater, None)
        if self._must_defer_heat(heater, temp):
            # U1: the heater of the printing toolhead must never wait for
            # a slot that background heat uses
            self.deferred_heat[heater] = temp
            self.debug("%s waits for a free heater slot (%.0f)"
                       % (self._heater_name(heater), temp))
            self.reactor.update_timer(self.heat_timer, self.reactor.monotonic()
                                      + HEAT_RETRY_TIME)
            return
        self._set_temperature(heater, temp)
        if temp > 0.:
            self.bg_targets[heater] = temp
        else:
            self.bg_targets.pop(heater, None)
    def _set_temperature(self, heater, temp):
        pheaters = self.printer.lookup_object('heaters')
        self.own_heater_request = True
        try:
            pheaters.set_temperature(heater, temp, False)
        finally:
            self.own_heater_request = False
    def heat_is_deferred(self, heater):
        return heater in self.deferred_heat
    def heater_target(self, heater):
        """Target of a heater, or the higher one that waits for a slot."""
        target = heater.get_temp(self.reactor.monotonic())[1]
        return max(target, self.deferred_heat.get(heater, target))
    # Snapmaker U1: only max_heating_extruders nozzles heat at the same
    # time, the others wait in a queue.  Other Klipper: nothing to do.
    def _heater_slots(self):
        pheaters = self.printer.lookup_object('heaters', None)
        maxn = getattr(pheaters, 'max_heating_extruders', None)
        active = getattr(pheaters, 'active_heating_extruders', None)
        pending = getattr(pheaters, 'pending_extruders', None)
        if maxn is None or active is None or pending is None:
            return None
        return maxn, active, pending
    def _heater_name(self, heater):
        get_name = getattr(heater, 'get_name', None)
        return get_name() if get_name is not None else \
            getattr(heater, 'name', "")
    def _printing_heater_name(self):
        head = self.active_head()
        if head is None:
            return None
        return self._heater_name(head.get_extruder().get_heater())
    def _needs_slot(self, heater, temp, active):
        name = self._heater_name(heater)
        if temp <= 0. or name in active or not name.startswith('extruder'):
            return False
        cur = heater.get_temp(self.reactor.monotonic())[0]
        return cur + HEAT_SLOT_DELTA < temp
    def _must_defer_heat(self, heater, temp):
        slots = self._heater_slots()
        if slots is None:
            return False
        maxn, active, pending = slots
        printing = self._printing_heater_name()
        if self._heater_name(heater) == printing or \
           not self._needs_slot(heater, temp, active):
            return False
        if pending:
            return True         # somebody else waits already
        others = [n for n in active if n != printing]
        return len(others) >= maxn - 1
    def _retry_heat(self, eventtime):
        # Timer: must not pause
        for heater, temp in list(self.deferred_heat.items()):
            if self.printer.is_shutdown():
                self.deferred_heat.clear()
                break
            if not self._must_defer_heat(heater, temp):
                del self.deferred_heat[heater]
                self.set_heater_temp(heater, temp)
        if not self.deferred_heat:
            return self.reactor.NEVER
        return eventtime + HEAT_RETRY_TIME
    def _make_heater_room(self, heater, temp):
        """The printing toolhead asks for heat and every slot is taken:
        a background heater gives its slot back.  Before the request:
        the U1 waits for the temperature inside it (M109)."""
        slots = self._heater_slots()
        if slots is None:
            return
        maxn, active, pending = slots
        if self._heater_name(heater) != self._printing_heater_name() or \
           not self._needs_slot(heater, temp, active) or len(active) < maxn:
            return
        eventtime = self.reactor.monotonic()
        for bg, target in self.bg_targets.items():
            if self._heater_name(bg) not in active:
                continue
            cur, cur_target = bg.get_temp(eventtime)
            if cur_target != target:
                continue
            self._set_temperature(bg, 0.)   # leaves the active list
            # Hold the temperature it has reached.  Set on the heater
            # itself: set_temperature() would take the free slot again.
            bg.set_temp(min(cur, target))
            del self.bg_targets[bg]
            # Heat on when a slot is free again
            self.deferred_heat[bg] = target
            self.debug("%s gives its heater slot to the printing toolhead"
                       % (self._heater_name(bg),))
            self.reactor.update_timer(self.heat_timer,
                                      eventtime + HEAT_RETRY_TIME)
            return
    def lookup_lane(self, name):
        lane = self.lanes.get(name)
        if lane is None:
            raise self.printer.command_error("Unknown lane '%s'" % (name,))
        return lane
    def lookup_head(self, name):
        head = self.heads.get(name)
        if head is None:
            for h in self.heads.values():
                if h.extruder_name == name or str(h.index) == str(name):
                    return h
            raise self.printer.command_error("Unknown toolhead '%s'" % (name,))
        return head
    def lane_for_tool(self, tool):
        lane = self.tool_map.get(tool)
        if lane is None:
            raise self.printer.command_error("T%d is not mapped to a"
                                             " lane" % (tool,))
        return lane
    def active_head(self):
        for h in self.heads.values():
            if h.is_active():
                return h
        return None
    def note_op_done(self, op):
        if op.error:
            self.ops_failed += 1
            self.last_error = "%s: %s" % (op.name, op.error)
            logging.warning("parallel_lanes: %s failed: %s", op.name,
                            op.error)
            if op.error != 'cancelled':
                self.gcode.respond_info("parallel: %s failed: %s"
                                        % (op.name, op.error))
                self._run_error_template(op)
        else:
            self.ops_completed += 1
            if op.ready_msg is not None and self.can_pause:
                self.respond("parallel: %s after %.0f s" % (
                    op.ready_msg, self.reactor.monotonic() - op.started_at))
            self.debug("%s finished" % (op.name,))
    def _run_error_template(self, op):
        try:
            script = self._render(self.error_template, {
                'OP': op.name, 'ERROR': op.error})
        except Exception:
            logging.exception("parallel_lanes: error_gcode render")
            return
        if script.strip():
            def run(eventtime, script=script):
                try:
                    self.gcode.run_script(script)
                except Exception:
                    logging.exception("parallel_lanes: error_gcode")
            self.reactor.register_callback(run)
    def notify(self, lane, template):
        # Inform AFC / Happy Hare / user macros about a background state
        # change.  Runs through the G-Code queue (between print commands).
        try:
            script = self._render(template, {
                'LANE': lane.name, 'HEAD': lane.head.name,
                'EXTRUDER': lane.head.extruder_name,
                'STATE': lane.state,
                'AFC_LANE': lane.driver_opts.get('afc_lane', lane.name),
                'HH_GATE': getattr(lane, 'hh_gate', -1)})
        except Exception:
            logging.exception("parallel_lanes: notify render")
            return
        if not script.strip():
            return
        def run(eventtime, script=script):
            try:
                self.gcode.run_script(script)
            except Exception:
                logging.exception("parallel_lanes: notify script failed")
        self.reactor.register_callback(run)
    def _render(self, template, params):
        # Same context as a gcode_macro ("printer", "action_*", ...)
        # {rawparams} hands every parameter on to another macro
        context = template.create_template_context()
        context['params'] = params
        context['rawparams'] = " ".join(
            ['%s="%s"' % (k, UNSAFE_PARAM_R.sub('', str(v)))
             for k, v in params.items()])
        return template.render(context)
    def _run_template(self, template, params):
        script = self._render(template, params)
        if script.strip():
            self.gcode.run_script_from_command(script)
    # Motion helpers used inside operations (greenlet context)
    def _wait_req(self, op, req, stop=None):
        """Wait for a motion request.  stop() is called on cancellation.

        Motion that is already committed can not be taken back, so a
        cancelled request is waited for as well: whoever runs next must not
        find the filament still moving.
        """
        if not self.can_pause:
            return req
        eventtime = self.reactor.monotonic()
        while not req.done:
            if op is not None and op.cancel_requested:
                if stop is not None:
                    stop()
                self._wait_stopped(req)
                raise OpCancelled()
            eventtime = self.reactor.pause(eventtime + POLL_TIME)
        if req.result in ('stopped', 'cancelled'):
            raise OpCancelled()
        if req.result == 'error':
            raise LaneError("lane controller reported an error")
        return req
    def _wait_stopped(self, req):
        eventtime = self.reactor.monotonic()
        end = eventtime + STOP_TIMEOUT
        while not req.done and eventtime < end and \
              not self.printer.is_shutdown():
            eventtime = self.reactor.pause(eventtime + POLL_TIME)
    def wait_other_op(self, op, other):
        """Wait (inside operation 'op') for another operation."""
        if not self.can_pause:
            return
        eventtime = self.reactor.monotonic()
        end = eventtime + self.wait_timeout
        while not other.done:
            op.check()
            if eventtime > end:
                raise LaneError("timeout waiting for %s" % (other.name,))
            eventtime = self.reactor.pause(eventtime + POLL_TIME)
    def _lane_move(self, op, lane, distance, speed=None):
        req = lane.motor.move(distance, speed or lane.speed, lane.accel)
        return self._wait_req(op, req, lane.motor.stop)
    def _lane_seek(self, op, lane, distance, sensor, trigger, offset,
                   seek_speed=None):
        """Seek a sensor that is expected 'distance' away.

        The lane slows down to the seek speed seek_window before the
        expected position and keeps searching for seek_extra behind it, so
        the sensor does not trigger at full speed.  Motion that is already
        committed can not be stopped; in the slow window the engine keeps
        it within seek_max_overshoot of the motor.
        """
        s = 1. if distance >= 0. else -1.
        total = distance + s * lane.seek_extra
        window = lane.seek_window + lane.seek_extra
        req = lane.motor.seek(total, sensor, trigger, offset, lane.speed,
                              seek_speed or lane.seek_speed, window,
                              lane.accel,
                              max_overshoot=lane.seek_max_overshoot)
        return self._wait_req(op, req, lane.motor.stop)
    def _check_head_parked(self, head):
        if head.is_active():
            raise LaneError("toolhead %s is active - can not prepare it in the"
                            " background" % (head.name,))
    def _extruder_move(self, op, head, distance, speed):
        self._check_head_parked(head)
        lease = head.get_lease()
        mover = lease.acquire()
        try:
            req = MotionRequest('move', target=distance, relative=True,
                                speed=speed, accel=head.extruder_accel)
            mover.submit(req)
            self._wait_req(op, req, mover.stop)
        finally:
            lease.release(wait=True)
    def _combined_move(self, op, head, lane, distance, speed):
        """Move the lane and the (parked) head extruder together."""
        self._check_head_parked(head)
        lease = head.get_lease()
        mover = lease.acquire()
        motor = lane.motor
        def stop():
            mover.stop()
            motor.stop()
        try:
            motor.acquire()
            try:
                lane_mover = getattr(motor, 'mover', None)
                start = max(self.pm.backend.safe_start_time() + START_SLACK,
                            mover.end_time)
                if lane_mover is not None:
                    start = max(start, lane_mover.end_time)
                r1 = MotionRequest('move', target=distance, relative=True,
                                   speed=speed, accel=head.extruder_accel,
                                   not_before=start)
                mover.submit(r1)
                if lane_mover is not None:
                    r2 = MotionRequest('move', target=distance, relative=True,
                                       speed=speed, accel=head.extruder_accel,
                                       not_before=start)
                    lane_mover.submit(r2)
                else:
                    r2 = motor.move(distance, speed, head.extruder_accel)
                try:
                    self._wait_req(op, r1, stop)
                    self._wait_req(op, r2, stop)
                except (OpCancelled, LaneError):
                    stop()
                    self._wait_stopped(r1)
                    self._wait_stopped(r2)
                    raise
            finally:
                motor.release()
        finally:
            lease.release(wait=True)
    def _release_lane_motor(self, lane):
        # Once the extruder gears hold the filament an unsynchronized lane
        # motor would only brake it - switch the motor off
        if lane.release_when_loaded and not lane.sync_when_loaded and \
           self.can_pause and hasattr(lane.motor, 'set_enable'):
            lane.motor.set_enable(False)
    # Staged sensor helpers
    def _sensor_distance(self, lane):
        """Distance rest position -> staged sensor.  staged_distance may
        have some reserve, AFC knows the real one."""
        res = None
        if lane.compat is not None:
            res = lane.compat.sensor_distance(lane)
        return lane.staged_distance if res is None else res
    def _staged_point(self, lane):
        """Distance rest position -> staging point."""
        if lane.staged_sensor is None:
            return lane.staged_distance
        return self._sensor_distance(lane) + lane.staged_offset
    def _staged_sensor_owner(self, lane):
        """Other lane whose filament can hold a staged sensor that several
        lanes share (a hub sensor), or None."""
        for other in self.lanes.values():
            if other is lane or other.staged_sensor is not lane.staged_sensor:
                continue
            if other.state in (LANE_LOADED, LANE_BUSY) or \
               (other.state == LANE_STAGED and other.staged_offset >= 0.):
                return other
        return None
    def _check_gate(self, lane):
        if lane.gate_sensor is not None and not lane.gate_sensor.get_state():
            lane.set_state(LANE_EMPTY)
            raise LaneError("lane %s: no filament at gate" % (lane.name,))
        if lane.state == LANE_EMPTY:
            if lane.gate_sensor is None:
                raise LaneError("lane %s is empty" % (lane.name,))
            lane.set_state(LANE_PARKED)     # filament was inserted again
    def _check_path(self, head, lane):
        """A filament that stopped between merge and toolhead"""
        for other in head.lanes:
            if other not in (lane, head.loaded_lane) and other.in_path and \
               other.state == LANE_ERROR:
                raise LaneError(
                    "lane %s is in error state (%s) and blocks the way to"
                    " toolhead %s" % (other.name, other.error, head.name))
    def _check_free(self, lane):
        if lane.compat is not None:
            lane.compat.refresh(lane)
            if not lane.compat.is_free(lane):
                raise LaneError("lane %s is in use by %s" % (
                    lane.name, lane.driver))
    # Lane procedures (run inside an operation greenlet)
    def _proc_stage(self, op, lane):
        """parked -> staged (filament advanced to just before the merge)"""
        self._check_free(lane)
        if lane.state in (LANE_STAGED, LANE_LOADED):
            return lane.state
        if lane.state == LANE_ERROR:
            raise LaneError("lane %s is in error state (%s)"
                            % (lane.name, lane.error))
        if lane.compat is not None and not lane.compat.may_stage(lane):
            # A staged lane would block the framework (AFC virtual hub)
            return lane.state
        self._check_gate(lane)
        sensor = lane.staged_sensor
        if sensor is not None:
            owner = self._staged_sensor_owner(lane)
            if owner is not None:
                if lane.staged_offset >= 0.:
                    raise LaneError("lane %s: staged sensor is blocked by"
                                    " lane %s" % (lane.name, owner.name))
                # Staging point is in front of the sensor: use the distance
                sensor = None
        lane.rest_offset = 0.
        if lane.compat is not None:
            lane.rest_offset = lane.compat.rest_offset(lane)
        dist = self._staged_point(lane) - lane.rest_offset
        if sensor is None and lane.rest_offset and dist < 1.:
            # The framework already keeps it at (or behind) this point
            return lane.state
        lane.motor.acquire()
        tracker = None
        try:
            op.begin_lane(lane)
            op.set_phase("stage")
            start_pos = lane.motor.get_position()
            if lane.compat is not None:
                tracker = lane.compat.track_reference(lane)
            if sensor is None:
                self._lane_move(op, lane, dist)
            elif sensor.get_state() and self.can_pause:
                # Already there (eg after a restart with lost bookkeeping)
                logging.info("parallel_lanes: lane %s is already at its"
                             " staged sensor", lane.name)
            else:
                self._stage_to_sensor(op, lane, sensor)
            end_pos = lane.motor.get_position()
            lane.staged_travel = end_pos - start_pos
            lane.ref_travel = tracker.finish(end_pos) if tracker else None
            lane.set_state(LANE_STAGED)
            return LANE_STAGED
        finally:
            if tracker is not None:
                tracker.stop()
            lane.motor.release()
    def _stage_to_sensor(self, op, lane, sensor):
        dist = max(0., lane.staged_distance - lane.rest_offset)
        for attempt in range(lane.retries + 1):
            op.check()
            req = self._lane_seek(op, lane, dist, sensor, True,
                                  lane.staged_offset)
            if req.result == 'triggered' or not self.can_pause:
                return
            if attempt < lane.retries:
                op.set_phase("stage retry %d" % (attempt + 1,))
                dist = 0.
                if getattr(lane.motor, 'can_retract', True):
                    self._lane_move(op, lane, -lane.retry_backoff)
                    dist = lane.retry_backoff
        lane.set_state(LANE_ERROR, "staged sensor not reached")
        raise LaneError("lane %s: staged sensor not reached" % (lane.name,))
    def _proc_park(self, op, lane, from_loaded=False, pulled=0.):
        """staged/loaded -> parked (retract back to the rest position)

        pulled: how far the filament has been pulled back out of the head
        since it was pushed 'toolhead_offset' past the toolhead sensor.
        """
        if not from_loaded:
            self._check_free(lane)
            if lane.state in (LANE_PARKED, LANE_EMPTY):
                return lane.state
        if not getattr(lane.motor, 'can_retract', True):
            # Native U1 feeder: the head extruder retract already pulled the
            # filament clear of the merge; the feeder holds it there
            if from_loaded:
                lane.staged_travel = 0.
                lane.set_state(LANE_STAGED)
            return lane.state
        sensor = lane.staged_sensor
        if sensor is not None and (not sensor.get_state() or
                                   self._staged_sensor_owner(lane)):
            sensor = None
        # The framework's own rest point: behind a switch of this lane
        # (AFC virtual hub: its load switch), then clear_dist further
        clear_dist = None
        if lane.staged_sensor is None and lane.compat is not None:
            park = lane.compat.park_sensor(lane)
            if park is not None and park[0].get_state():
                sensor, clear_dist = park
        if not from_loaded and lane.state == LANE_ERROR and \
           sensor is None and self.can_pause:
            raise LaneError(
                "lane %s: filament position is unknown - move it back by"
                " hand, then PARALLEL_LANE_SET LANE=%s STATE=parked"
                % (lane.name, lane.name))
        # Remaining distance in front of the staging point
        in_head = 0.
        if from_loaded:
            in_head = max(-self._staged_point(lane), lane.load_distance
                          + lane.toolhead_offset - pulled)
        travel = lane.staged_travel
        lane.motor.acquire()
        try:
            lane.in_path = lane.in_path or from_loaded
            op.begin_lane(lane)
            if sensor is not None:
                op.set_phase("retract to staged sensor")
                if clear_dist is None:
                    expect = in_head + lane.staged_offset
                elif from_loaded:
                    expect = in_head + self._staged_point(lane) - clear_dist
                else:
                    expect = (travel if travel > 0. else
                              self._staged_point(lane)) - clear_dist
                req = self._lane_seek(op, lane, -max(1., expect), sensor,
                                      False, 0.)
                if req.result != 'triggered' and self.can_pause:
                    lane.set_state(LANE_ERROR, "staged sensor did not clear")
                    raise LaneError("lane %s: staged sensor did not clear"
                                    % (lane.name,))
                if clear_dist is not None:
                    dist = clear_dist
                else:
                    dist = self._sensor_distance(lane)
                    if not from_loaded:
                        dist = max(0., dist - lane.rest_offset)
                lane.in_path = False    # out of the merge
                self.request_save()
            elif from_loaded:
                dist = in_head + self._staged_point(lane)
            else:
                # Known travel, or the nominal one after a restart
                dist = travel if travel > 0. else \
                    max(0., self._staged_point(lane) - lane.rest_offset)
            op.set_phase("park")
            # A negative clear_dist (AFC hub: direct) moves back onto the
            # switch: park_extra would pull the filament off it again
            extra = lane.park_extra
            if clear_dist is not None and clear_dist < 0.:
                extra = 0.
            start = lane.motor.get_position()
            try:
                self._lane_move(op, lane, -(dist + extra))
            finally:
                if from_loaded and \
                   start - lane.motor.get_position() >= in_head:
                    lane.in_path = False
            lane.staged_travel = 0.
            lane.ref_travel = None
            if lane.compat is not None:
                lane.compat.note_parked(lane, from_loaded)
            if lane.gate_sensor is not None and self.can_pause and \
               not lane.gate_sensor.get_state():
                lane.set_state(LANE_EMPTY)
                self.respond("parallel: lane %s left its gate sensor while"
                             " parking - check staged_distance/park_extra"
                             % (lane.name,))
            else:
                lane.set_state(LANE_PARKED)
            return lane.state
        finally:
            lane.motor.release()
    def _proc_load_to_head(self, op, lane):
        """staged -> loaded (filament to the head sensor, then gripped)"""
        head = lane.head
        if head.loaded_lane is not None and head.loaded_lane is not lane:
            raise LaneError("toolhead %s holds lane %s"
                            % (head.name, head.loaded_lane.name))
        sensor = lane.get_sensor_for_toolhead()
        if sensor is not None and self.can_pause and sensor.get_state():
            # The seek would report success without moving anything
            raise LaneError("toolhead %s: its sensor already sees filament"
                            " - the toolhead is not empty" % (head.name,))
        self._check_path(head, lane)
        lane.motor.acquire()
        try:
            lane.in_path = True
            op.begin_lane(lane)
            op.set_phase("load to toolhead")
            if sensor is not None:
                req = self._lane_seek(op, lane, lane.load_distance, sensor,
                                      True, lane.toolhead_offset,
                                      lane.load_seek_speed)
                if req.result != 'triggered' and self.can_pause:
                    lane.set_state(LANE_ERROR, "toolhead sensor not reached")
                    raise LaneError("lane %s: toolhead sensor not reached"
                                    % (lane.name,))
            else:
                self._lane_move(op, lane, lane.load_distance
                                + lane.toolhead_offset)
            self._set_loaded(head, lane)
        finally:
            lane.motor.release()
        return LANE_LOADED
    def _set_loaded(self, head, lane):
        head.loaded_lane = lane
        head.needs_prime = head.needs_grip = True
        head.cut = False
        head.pulled = 0.
        lane.ref_travel = None
        lane.loaded_by = 'parallel'
        lane.set_state(LANE_LOADED)
        if lane.compat is not None:
            lane.compat.note_loaded(lane)
        self.notify(lane, lane.on_loaded_template)
    def _set_unloaded(self, head, lane):
        head.note_residue()
        head.loaded_lane = None
        head.needs_grip = head.cut = False
        head.pulled = 0.
        if lane.compat is not None:
            lane.compat.note_unloaded(lane)
        self.notify(lane, lane.on_unloaded_template)
    def _wait_temp(self, lane, inline):
        """Temperature of a loaded toolhead until it prints, None: the one
        it had before."""
        temp = self.materials.describe(lane)[1]
        if not temp:
            return None             # nothing would heat it up again
        if inline:
            return temp             # the print waits for this toolhead
        return self.materials.value(lane, 'standby_temp')
    def _grip(self, op, head, lane):
        """The gears of the parked extruder take the filament."""
        v = self.materials.value
        grip = self._grip_distance(head, lane)
        if grip > 0.:
            temp = v(lane, 'load_temp', head.idle_load_temp)
            if head.grip_requires_heat and temp:
                op.set_phase("heat for grip")
                head.heat_and_wait(op, temp)
            op.set_phase("grip")
            lease = head.get_lease()
            start = lease.total_moved
            try:
                self._combined_move(op, head, lane, grip,
                                    v(lane, 'grip_speed', head.grip_speed))
            except (OpCancelled, LaneError):
                if lease.total_moved - start >= .5 * grip:
                    head.needs_grip = False     # far enough, they hold it
                    self.request_save()
                raise
            self._release_lane_motor(lane)
        head.needs_grip = False
        self.request_save()
    def _proc_prepare(self, op, head, lane, inline=False):
        """Background: make parked head 'head' hold lane 'lane' in its gears.

        Never touches the toolhead planner - every motion is background
        motion on the lane motor and on the leased (parked) head extruder.
        """
        self._check_head_parked(head)
        loaded = head.loaded_lane is lane and lane.state == LANE_LOADED
        if loaded and not head.needs_grip:
            return 'ready'
        if not loaded:
            # Check the target lane before touching the head
            if lane.state == LANE_ERROR:
                raise LaneError("lane %s is in error state (%s)"
                                % (lane.name, lane.error))
            self._check_free(lane)
            self._check_gate(lane)
            self._check_path(head, lane)
        head.suppress_runout(True)
        try:
            if not loaded:
                old = head.loaded_lane
                if old is not None and old is not lane:
                    self._unload_parked_head(op, head, old)
                op.check()
                self._proc_stage(op, lane)
                op.check()
                self._check_head_parked(head)
                self._proc_load_to_head(op, lane)
            self._grip(op, head, lane)
            head.restore_heat(self._wait_temp(lane, inline))
            return 'ready'
        finally:
            head.restore_heat()
            if head.loaded_lane is not None:
                head.suppress_runout(False)
            # else: an empty head would pause the print - its runout sensor
            # stays muted until the head is loaded or activated
    def _unload_parked_head(self, op, head, old):
        op.set_phase("unload %s" % (old.name,))
        if head.pulled is None:
            raise LaneError("lane %s is in error state (%s)"
                            % (old.name, old.error))
        can_retract = getattr(old.motor, 'can_retract', True)
        gripped = not head.needs_grip
        if head.idle_unload == 'none' and gripped:
            raise LaneError("toolhead %s holds %s and idle_unload is 'none'"
                            % (head.name, old.name))
        if head.idle_unload == 'cut' and not head.cut and gripped:
            raise LaneError("toolhead %s: the filament of %s is not cut"
                            % (head.name, old.name))
        if not gripped and not can_retract:
            self._grip(op, head, old)   # only the extruder can pull it out
            gripped = True
        v = self.materials.value
        temp = v(old, 'unload_temp', head.idle_unload_temp)
        distance = v(old, 'unload_distance', head.idle_unload_distance)
        speed = v(old, 'unload_speed', head.idle_unload_speed)
        hot = head.idle_unload == 'retract' and gripped
        if hot and temp:
            op.set_phase("heat for unload")
            head.heat_and_wait(op, temp)
        # Tip shaping, not again for the rest of an aborted unload
        tip = head.idle_unload_tip_moves if hot and not head.pulled else []
        old.in_path = True
        op.begin_lane(old)
        lease = head.get_lease()
        start = lease.total_moved
        def move(dist, speed):
            if can_retract:
                # Lane and extruder move together, otherwise the holding
                # lane motor would make the filament buckle
                self._combined_move(op, head, old, dist, speed)
            else:
                self._extruder_move(op, head, dist, speed)
        try:
            for dist, tip_speed in tip:
                op.set_phase("tip shaping")
                move(dist, tip_speed)
            op.set_phase("extruder retract")
            rest = max(0., distance - head.pulled
                       - (start - lease.total_moved))
            move(-rest, speed)
        except (OpCancelled, LaneError):
            head.pulled += start - lease.total_moved
            self.request_save()
            raise
        self._set_unloaded(head, old)
        if gripped:
            distance -= self._grip_distance(head, old)
        self._proc_park(op, old, True, distance)
    def _proc_finish_unload(self, op, head, lane):
        """The rest of an unload that was aborted"""
        self._check_head_parked(head)
        head.suppress_runout(True)
        try:
            self._unload_parked_head(op, head, lane)
        finally:
            head.restore_heat()
    # Operation launchers
    def start_op(self, obj, name, func, *args):
        if obj.op is not None and not obj.op.done:
            raise self.printer.command_error(
                "%s busy with %s" % (obj.name, obj.op.name))
        op = LaneOp(self, name, func, *args)
        obj.op = op
        return op
    def start_prepare(self, head, lane, inline=False):
        op = self.start_op(head, "prepare %s<-%s%s" % (
            head.name, lane.name, " (inline)" if inline else ""),
            self._proc_prepare, head, lane, inline)
        head.begin_op()
        # The operation owns both lanes until it is finished
        for l in (lane, head.loaded_lane):
            if l is None or l.op is op:
                continue
            if l.is_busy():
                op.wait_for.append(l.op)
            l.op = op
        return op
    def stage_lane(self, lane):
        if lane.is_busy():
            return lane.op
        return self.start_op(lane, "stage %s" % (lane.name,),
                             self._proc_stage, lane)
    def _needed_first(self, head):
        """Lane that the plan needs next in this head, or None."""
        for t in self.next_tools():
            lane = self.tool_map.get(t)
            if lane is not None and lane.head is head:
                return lane
        return None
    def prepare(self, tool, defer=True, follow_plan=True):
        """Best background preparation for 'tool'."""
        lane = self.lane_for_tool(tool)
        head = lane.head
        if follow_plan and self._needed_first(head) not in (None, lane):
            # The slicer script may ask for more than one lane of a head.
            # Do not throw out the lane that is printed before this one.
            return None
        if defer and self.materials.defer(tool, lane):
            return None         # started later (preload_lead_time)
        if lane.compat is not None and not lane.is_busy():
            lane.compat.refresh(lane)
        if head.loaded_lane is lane and lane.state == LANE_LOADED and \
           not head.needs_grip:
            return None
        if lane.stage_only or not self.prepare_on_idle_heads:
            if lane.state == LANE_PARKED:
                return self.stage_lane(lane)
            return None
        if head.is_active() or head.needs_active_unload(lane):
            if self.stage_same_head and lane.state == LANE_PARKED:
                return self.stage_lane(lane)
            return None
        if head.is_busy():
            return head.op
        op = self.start_prepare(head, lane)
        eta = self.materials.seconds_to_swap(tool)
        self.respond("parallel: T%d is next for %s, preloading %s%s" % (
            tool, head.name, lane.name,
            "" if eta is None else " (swap in about %.0f s)" % (eta,)))
        op.ready_msg = "T%d is ready in %s" % (tool, head.name)
        return op
    def _wait_obj(self, obj, timeout):
        if obj.op is None or obj.op.done:
            return True
        if not self.can_pause:
            return True
        return obj.op.wait(timeout)
    def _finish_op(self, op, what):
        """Command context: wait for op, raise if it did not work."""
        if not self.can_pause:
            return
        if not op.wait(self.wait_timeout):
            op.cancel_requested = True
            raise self.printer.command_error("%s: timeout (%s, %s)" % (
                what, op.name, op.phase))
        if op.error:
            raise self.printer.command_error("%s: %s" % (what, op.error))
    # Lane motor / extruder synchronization (command context, flushes)
    def _sync_lane(self, lane, head):
        if lane.motor.can_sync() and not lane.synced:
            lane.motor.sync_to_extruder(head.extruder_name)
            lane.synced = True
    def _unsync_lane(self, lane):
        if lane.synced:
            lane.motor.sync_to_extruder(None)
            lane.synced = False
    # Tool change (G-Code command context - blocking is allowed here)
    def change_tool(self, tool, gcmd=None):
        if not self.sequence and self.saved_plan is not None:
            self._restore_plan()
        purge = None
        if gcmd is not None:
            purge = gcmd.get_float('PURGE_LENGTH', None)
        self.purge_length = None
        if purge is not None and purge >= 0.:
            self.purge_length = (tool, purge)
        try:
            return self._change_tool(tool)
        finally:
            self.purge_length = None
    def _change_tool(self, tool):
        lane = self.lane_for_tool(tool)
        head = lane.head
        if lane.stage_only:
            raise self.printer.command_error(
                "Lane %s is only staged by Klipper Parallel - its tool changes"
                " belong to %s.  Use T%d (post-processor without --replace-t)"
                " or set stage_only: False" % (lane.name, lane.driver, tool))
        self._note_tools([tool])
        self.materials.arrived(tool)
        if head.is_active() and head.loaded_lane is lane:
            self._check_usable(lane)
            # The first change of a print is never skipped: the macros of
            # the U1 already picked the toolhead up, we did not see that
            first = self.current_tool is None or \
                (bool(self.sequence) and self.seq_index < 0)
            if self.current_tool == tool and not first and \
               not (head.cut or head.needs_prime or head.needs_grip or
                    head.is_parked()):
                return 'noop'
            result = self._use_active_lane(head, lane, tool, first)
        elif head.is_active():
            if head.is_parked():
                # In its dock, but still the active extruder (U1)
                self._run_template(self.change_template, self._change_params(
                    head, lane, tool, head.loaded_lane))
            result = self._change_same_head(head, lane, tool)
        else:
            result = self._change_other_head(head, lane, tool)
        self.current_tool = tool
        self._advance_sequence(tool)
        self._force_power_loss_snapshot()
        if self.auto_prepare:
            self.prepare_next()
        return result
    def _check_usable(self, lane):
        if lane.state == LANE_ERROR:
            raise self.printer.command_error(
                "Lane %s is in error state (%s).  Park the toolhead and use"
                " PARALLEL_LANE_PARK LANE=%s, or move the filament back by"
                " hand, then PARALLEL_LANE_SET LANE=%s STATE=parked"
                % (lane.name, lane.error, lane.name, lane.name))
    def _use_active_lane(self, head, lane, tool, first):
        """The active toolhead already holds the lane."""
        if head.cut:
            # Cut, but the lane stays: push it to the nozzle again
            head.cut = False
            head.needs_prime = True
        parked = head.is_parked()
        params = self._change_params(head, lane, tool)
        if parked:
            self._run_template(self.change_template, params)
        if head.needs_grip:
            # The preload ended before the gears had taken the filament
            params['NEW_LANE'] = 1
            self._push_into_head(head, lane, params)
            self._note_primed(head)
            return 'noop'
        if parked or first or head.needs_prime:
            self._tell_framework(lane, True)
            if lane.sync_when_loaded:
                self._sync_lane(lane, head)
        if parked or head.needs_prime:
            self._run_template(self.arrival_template, params)
            self._note_primed(head)
        return 'noop'
    def _change_params(self, head, lane, tool, old=None):
        res = {'HEAD': head.name, 'HEAD_INDEX': head.index,
               'EXTRUDER': head.extruder_name, 'LANE': lane.name,
               'OLD_LANE': old.name if old is not None else "",
               'NEW_LANE': int(head.needs_prime),
               'GRIP_DISTANCE': self._grip_distance(head, lane),
               'PREEXTRUDE_INDEX': self._u1_tool_index(head, tool)}
        res.update(self.materials.template_params(head, lane, tool, old))
        if self.purge_length is not None and self.purge_length[0] == tool:
            res['PURGE_LENGTH'] = self.purge_length[1]
        return res
    def _u1_tool_index(self, head, tool):
        """Snapmaker U1: tool index that the stock commands (for example
        SM_PRINT_PREEXTRUDE_FILAMENT INDEX=) map to this toolhead, -1:
        none.  Other printers: the T number."""
        if tool is None:
            return -1
        ptc = self.printer.lookup_object('print_task_config', None)
        try:
            table = list(ptc.print_task_config['extruder_map_table'])
        except Exception:
            return tool
        if 0 <= tool < len(table) and table[tool] == head.index:
            return tool
        for i, index in enumerate(table):
            if index == head.index:
                return i
        return -1
    def _grip_distance(self, head, lane):
        return self.materials.value(lane, 'grip_distance',
                                    head.grip_distance)
    def _change_other_head(self, head, lane, tool):
        # Wait for (or run) the background preparation of the target head
        if head.is_busy():
            self.respond("parallel: waiting for %s" % (head.op.name,))
            if not self._wait_obj(head, self.wait_timeout):
                head.op.cancel_requested = True
                raise self.printer.command_error(
                    "Timeout waiting for %s" % (head.op.name,))
        if head.needs_active_unload(lane):
            # It was not cut before it was parked: pick it up, then change
            # the lane like on every active head
            self._swap_head(head, lane, tool)
            return self._change_same_head(head, lane, tool)
        if not (head.loaded_lane is lane and lane.state == LANE_LOADED) or \
           head.needs_grip:
            # Not prepared in time (or preparation failed) - run it now
            self.changes_inline += 1
            self.respond("parallel: T%d is not loaded in %s yet, the print"
                         " waits for it" % (tool, head.name))
            op = self.start_prepare(head, lane, inline=True)
            self._finish_op(op, "Unable to prepare %s" % (head.name,))
        else:
            self.changes_fast += 1
        if head.cut:
            # Cut, but the plan changed and the lane stays: purge it again
            head.cut = False
            head.needs_prime = True
        params = self._swap_head(head, lane, tool)
        if lane.sync_when_loaded:
            self._sync_lane(lane, head)
        self._run_template(self.arrival_template, params)
        self._note_primed(head)
        return 'fast'
    def _swap_head(self, head, lane, tool):
        params = self._change_params(head, lane, tool)
        prev = self.active_head()
        if prev is not None:
            self._leave_head(prev, tool)
            self._tell_framework(prev.loaded_lane, False)
        self._run_template(self.change_template, params)
        if prev is not None and prev is not head and \
           prev.loaded_lane is not None:
            # The old lane has to be free for background operations
            self._unsync_lane(prev.loaded_lane)
        self._tell_framework(head.loaded_lane, True)
        return params
    # Cut before the head is parked: a toolhead cutter needs the active head
    def _next_use(self, head, tool):
        """(tool, lane) that 'head' prints next, after the change to
        'tool'."""
        rest = self.sequence[self.seq_index + 1:]
        if tool not in rest:
            return None, None
        for t in rest[rest.index(tool) + 1:]:
            lane = self.tool_map.get(t)
            if lane is not None and lane.head is head:
                return t, lane
        return None, None
    def _leave_head(self, head, tool):
        if head.idle_unload != 'cut' or not self.prepare_on_idle_heads or \
           head.is_parked():
            return
        next_tool, lane = self._next_use(head, tool)
        if lane is None or lane.stage_only or \
           not head.needs_active_unload(lane):
            return
        self._cut_head(head, lane, next_tool)
    def _cut_head(self, head, lane, tool):
        old = head.loaded_lane
        params = self._change_params(head, lane, tool, old)
        if not self._render(self.leave_template, params).strip():
            raise self.printer.command_error(
                "idle_unload: cut needs leave_gcode in [parallel_lanes]")
        self.respond("parallel: cutting %s in %s" % (old.name, head.name))
        self._run_template(self.leave_template, params)
        head.cut = True
        self.request_save()
    def _tell_framework(self, lane, active):
        # Command context only: Happy Hare has to know which lane is in the
        # printing head, and must not watch a lane that we move
        if lane is not None and lane.compat is not None and \
           not lane.stage_only and self.sync_framework and \
           (lane.state == LANE_LOADED or not active):
            lane.compat.note_active(lane, active)
    def _release_parked_heads(self):
        for head in self.heads.values():
            if not head.is_active():
                self._tell_framework(head.loaded_lane, False)
    def _change_same_head(self, head, lane, tool):
        self.changes_inline += 1
        # Do not empty the head for a lane that can not be loaded
        self._check_usable(lane)
        try:
            self._check_path(head, lane)
        except LaneError as e:
            raise self.printer.command_error(str(e))
        old = head.loaded_lane
        if old is not None:
            self._check_usable(old)
            if head.needs_grip and not getattr(old.motor, 'can_retract',
                                               True):
                # Only the extruder can pull it out: it has to be in there
                self._push_into_head(head, old, self._change_params(
                    head, old, old.tools[0] if old.tools else -1))
                self._note_primed(head)
        params = self._change_params(head, lane, tool, old)
        params['NEW_LANE'] = 1
        if old is not None:
            if old.is_busy():
                self._finish_op(old.op, "Unload failed")
            # User tip forming / cutting / extruder retract.  The old lane
            # follows the extruder so it does not hold the filament back.
            self._sync_lane(old, head)
            # Filament that the gears do not hold moves only with its lane
            follows = not head.needs_grip or self._follows_extruder(old)
            e_pos = self._active_e_position()
            try:
                self._run_template(self.unload_template, params)
            finally:
                self._unsync_lane(old)
            pulled = 0.
            if follows:
                pulled = max(0., e_pos - self._active_e_position())
            self._tell_framework(old, False)
            self._set_unloaded(head, old)
            op = self.start_op(old, "park %s" % (old.name,), self._proc_park,
                               old, True, pulled)
            self._finish_op(op, "Unload failed")
        # The new lane is usually already staged in the background
        if not self._wait_obj(lane, self.wait_timeout):
            raise self.printer.command_error("Timeout waiting for %s"
                                             % (lane.op.name,))
        op = self.start_op(lane, "load %s" % (lane.name,),
                           self._proc_load_after_stage, lane)
        self._finish_op(op, "Load failed")
        self._push_into_head(head, lane, params)
        self._note_primed(head)
        return 'inline'
    def _active_e_position(self):
        # Commanded position (not affected by G92), does not flush anything
        return self.printer.lookup_object('toolhead').get_position()[3]
    def _follows_extruder(self, lane):
        """The lane motor turns together with the active extruder."""
        return lane.synced or (lane.compat is not None and
                               lane.compat.is_synced(lane))
    def _push_into_head(self, head, lane, params):
        self._load_active(head, lane, params)
        head.needs_grip = False
    def _load_active(self, head, lane, params):
        # load_gcode pulls the filament into the gears of the ACTIVE head -
        # the lane has to follow.  AFC / Happy Hare sync their lane as soon
        # as they know that it is loaded.
        self._tell_framework(lane, True)
        if lane.motor.can_sync():
            self._sync_lane(lane, head)
            self._run_template(self.load_template, params)
            if not lane.sync_when_loaded:
                self._unsync_lane(lane)
                self._release_lane_motor(lane)
            return
        grip = self._grip_distance(head, lane)
        if not self.can_pause or grip <= 0. or self._follows_extruder(lane):
            self._run_template(self.load_template, params)
            return
        if not getattr(lane.motor, 'can_retract', True):
            self._press_active(head, lane, grip, params)
            return
        lane.motor.acquire()
        try:
            speed = self.materials.value(lane, 'grip_speed', head.grip_speed)
            req = lane.motor.move(grip, speed, head.extruder_accel)
            self._run_template(self.load_template, params)
            self._wait_req(None, req)
        finally:
            lane.motor.release()
    def _press_active(self, head, lane, grip, params):
        # U1 feeder: it only knows "run for some time", so it starts when
        # load_gcode turns the extruder
        state = {'over': False}
        start = self._active_e_position()
        def press(op):
            op.set_phase("press into the gears")
            while self._active_e_position() <= start:
                if state['over']:
                    return
                op.check()
                self.reactor.pause(self.reactor.monotonic() + POLL_TIME)
            lane.motor.move(grip + PRESS_TIME * lane.motor.mm_per_second,
                            None, None)
        op = self.start_op(lane, "press %s" % (lane.name,), press)
        try:
            self._run_template(self.load_template, params)
        finally:
            state['over'] = True
            op.wait(STOP_TIMEOUT)
    def _note_primed(self, head):
        head.needs_prime = False
        self.request_save()
    def _proc_load_after_stage(self, op, lane):
        self._proc_stage(op, lane)
        return self._proc_load_to_head(op, lane)
    # Sequence handling
    def _note_tools(self, tools):
        for cb in self.sequence_callbacks:
            cb(tools)
    def set_sequence(self, seq):
        self.sequence = list(seq)
        self.seq_index = -1
        self.plan_file = self._print_file()
        self.saved_plan = None
        self._note_tools(self.sequence)
        self.request_save()
    def _advance_sequence(self, tool):
        if not self.sequence:
            return
        nxt = self.seq_index + 1
        if nxt < len(self.sequence) and self.sequence[nxt] == tool:
            self.seq_index = nxt
            self.request_save()
            return
        for i in range(max(self.seq_index, 0), len(self.sequence)):
            if self.sequence[i] == tool:
                self.seq_index = i
                self.request_save()
                return
    def next_tools(self, count=None):
        if not self.sequence:
            return []
        res = []
        for t in self.sequence[self.seq_index + 1:]:
            if (t != self.current_tool or self.seq_index < 0) and \
               t not in res:
                res.append(t)
            if count is not None and len(res) >= count:
                break
        return res
    def prepare_next(self):
        # Prepare the next tool of every head that will be needed next,
        # plus stage the next lane of the active head
        launched = []
        seen_heads = set()
        for t in self.next_tools():
            lane = self.tool_map.get(t)
            if lane is None:
                continue
            head = lane.head
            if head.name in seen_heads:
                continue
            seen_heads.add(head.name)
            try:
                op = self.prepare(t)
            except self.printer.command_error as e:
                logging.info("parallel_lanes: prepare T%d skipped: %s", t, e)
                op = None
            if op is not None:
                launched.append(op)
            if len(seen_heads) >= len(self.heads):
                break
        return launched
    # Status
    def get_status(self, eventtime):
        return {
            'lanes': {n: self.lanes[n].get_status(eventtime)
                      for n in self.lane_order},
            'heads': {n: h.get_status(eventtime)
                      for n, h in self.heads.items()},
            'tool_map': {str(t): l.name for t, l in self.tool_map.items()},
            'current_tool': (-1 if self.current_tool is None
                             else self.current_tool),
            'sequence': list(self.sequence),
            'sequence_index': self.seq_index,
            'next_tools': self.next_tools(4),
            'changes_fast': self.changes_fast,
            'changes_inline': self.changes_inline,
            'ops_completed': self.ops_completed,
            'ops_failed': self.ops_failed,
            'last_error': self.last_error,
            'tools': self.materials.get_status(eventtime),
        }
    # G-Code commands
    def _register_commands(self):
        cmds = [
            ('PARALLEL_TOOL_CHANGE', self.cmd_PARALLEL_TOOL_CHANGE,
             "Change to a filament, its lane was preloaded"),
            ('PARALLEL_PREPARE', self.cmd_PARALLEL_PREPARE,
             "Preload the lane of a T number in the background"),
            ('PRELOAD_TOOL', self.cmd_PARALLEL_PREPARE,
             "Alias of PARALLEL_PREPARE"),
            ('PARALLEL_WAIT', self.cmd_PARALLEL_WAIT,
             "Wait for background lane/toolhead operations"),
            ('PARALLEL_SET_SEQUENCE', self.cmd_PARALLEL_SET_SEQUENCE,
             "Set the tool change sequence of the current print"),
            ('PARALLEL_LANE_STAGE', self.cmd_PARALLEL_LANE_STAGE,
             "Stage a lane in the background"),
            ('PARALLEL_LANE_PARK', self.cmd_PARALLEL_LANE_PARK,
             "Park a lane (retract to its rest position)"),
            ('PARALLEL_LANE_SET', self.cmd_PARALLEL_LANE_SET,
             "Set lane state / toolhead loaded lane bookkeeping"),
            ('PARALLEL_HEAD_PREPARE', self.cmd_PARALLEL_HEAD_PREPARE,
             "Prepare a parked toolhead with a lane in the background"),
            ('PARALLEL_CUT', self.cmd_PARALLEL_CUT,
             "Cut the filament of the active toolhead (runs leave_gcode)"),
            ('PARALLEL_SYNC_MMU', self.cmd_PARALLEL_SYNC_MMU,
             "Tell Happy Hare what is loaded (after a print)"),
            ('PARALLEL_CANCEL', self.cmd_PARALLEL_CANCEL,
             "Cancel background lane operations"),
            ('PARALLEL_UNSTAGE_ALL', self.cmd_PARALLEL_UNSTAGE_ALL,
             "Park every staged lane"),
            ('PARALLEL_STATUS', self.cmd_PARALLEL_STATUS,
             "Report lanes, toolheads and T numbers"),
            ('PARALLEL_MAP', self.cmd_PARALLEL_MAP,
             "Map a T number to a lane (runtime, not saved)"),
        ]
        for name, func, desc in cmds:
            self.gcode.register_command(name, func, desc=desc)
    def _get_tool(self, gcmd):
        return gcmd.get_int('T', minval=0)
    def cmd_PARALLEL_TOOL_CHANGE(self, gcmd):
        tool = self._get_tool(gcmd)
        try:
            res = self.change_tool(tool, gcmd)
        except self.printer.command_error as e:
            # Snapmaker U1: pause instead of cancel.  The print file goes on
            # with this line after RESUME, so the change is tried again.
            # Other Klipper versions stop the print.
            if getattr(e, 'action', None) == 'cancel':
                e.action = 'pause'
            raise
        self.debug("T%d -> %s" % (tool, res))
    def cmd_PARALLEL_PREPARE(self, gcmd):
        tool = self._get_tool(gcmd)
        self._release_parked_heads()
        now = gcmd.get_int('NOW', 0) or gcmd.get_int('WAIT', 0)
        op = self.prepare(tool, defer=not now, follow_plan=not now)
        if op is not None and gcmd.get_int('WAIT', 0) and self.can_pause:
            op.wait(gcmd.get_float('TIMEOUT', self.wait_timeout))
    def cmd_PARALLEL_WAIT(self, gcmd):
        timeout = gcmd.get_float('TIMEOUT', self.wait_timeout, above=0.)
        objs = []
        if gcmd.get('T', None) is not None:
            lane = self.lane_for_tool(gcmd.get_int('T'))
            objs = [lane, lane.head]
        elif gcmd.get('LANE', None) is not None:
            objs = [self.lookup_lane(gcmd.get('LANE'))]
        elif gcmd.get('HEAD', None) is not None:
            objs = [self.lookup_head(gcmd.get('HEAD'))]
        else:
            objs = list(self.lanes.values()) + list(self.heads.values())
        error = gcmd.get_int('ERROR', 1)
        # One timeout for all of them
        end = self.reactor.monotonic() + timeout
        for obj in objs:
            left = max(end - self.reactor.monotonic(), 0.001)
            if not self._wait_obj(obj, left):
                msg = "Timeout waiting for %s" % (obj.op.name,)
                if error:
                    raise gcmd.error(msg)
                self.respond("parallel: %s" % (msg,))
                return
    def cmd_PARALLEL_SET_SEQUENCE(self, gcmd):
        raw = gcmd.get('SEQ', '').replace(' ', '')
        try:
            seq = [int(x) for x in raw.split(',') if x != '']
        except ValueError:
            raise gcmd.error("SEQ has to be a list of T numbers, not '%s'"
                             % (raw,))
        self.set_sequence(seq)
        self._release_parked_heads()
        if gcmd.get_int('PREPARE', 1) and self.auto_prepare:
            self.prepare_next()
        self.debug("sequence set: %d tool changes" % (len(seq),))
    def cmd_PARALLEL_LANE_STAGE(self, gcmd):
        lane = self.lookup_lane(gcmd.get('LANE'))
        op = self.stage_lane(lane)
        if gcmd.get_int('WAIT', 0) and self.can_pause and op is not None:
            op.wait(self.wait_timeout)
    def cmd_PARALLEL_LANE_PARK(self, gcmd):
        lane = self.lookup_lane(gcmd.get('LANE'))
        if lane.state == LANE_LOADED:
            raise gcmd.error("lane %s is loaded in %s - unload the toolhead"
                             " first" % (lane.name, lane.head.name))
        head = lane.head
        if head.loaded_lane is lane:
            if head.is_active():
                raise gcmd.error("toolhead %s is active, pick up another one"
                                 " first" % (head.name,))
            if lane.is_busy():
                raise gcmd.error("lane %s is busy with %s" % (lane.name,
                                                              lane.op.name))
            self._release_parked_heads()
            op = self.start_op(head, "unload %s" % (lane.name,),
                               self._proc_finish_unload, head, lane)
            head.begin_op()
            lane.op = op
        else:
            op = self.start_op(lane, "park %s" % (lane.name,),
                               self._proc_park, lane, False)
        if gcmd.get_int('WAIT', 0) and self.can_pause:
            op.wait(self.wait_timeout)
    def cmd_PARALLEL_LANE_SET(self, gcmd):
        lane = self.lookup_lane(gcmd.get('LANE'))
        state = gcmd.get('STATE').lower()
        if state not in LANE_STATES or state == LANE_BUSY:
            raise gcmd.error("Invalid state '%s'" % (state,))
        if lane.is_busy():
            raise gcmd.error("lane %s is busy with %s" % (lane.name,
                                                          lane.op.name))
        lane.staged_travel = lane.rest_offset = 0.
        lane.ref_travel = None
        if state == LANE_STAGED:
            lane.staged_travel = gcmd.get_float('TRAVEL',
                                                self._staged_point(lane))
        if state == LANE_LOADED:
            other = lane.head.loaded_lane
            if other is not None and other is not lane:
                self._forget_lane(lane.head, other)
                other.set_state(LANE_PARKED)
            lane.head.loaded_lane = lane
            lane.head.needs_grip = lane.head.cut = False
            lane.head.pulled = 0.
            lane.loaded_by = 'parallel'
            if lane.compat is not None:
                lane.compat.note_loaded(lane)
        elif lane.head.loaded_lane is lane:
            self._forget_lane(lane.head, lane)
        lane.set_state(state)
    def _forget_lane(self, head, lane):
        # The user took the filament out.  AFC / Happy Hare have to know it,
        # or they would tell us "loaded" again
        self._tell_framework(lane, False)
        self._set_unloaded(head, lane)
    def cmd_PARALLEL_HEAD_PREPARE(self, gcmd):
        head = self.lookup_head(gcmd.get('HEAD'))
        lane = self.lookup_lane(gcmd.get('LANE'))
        if lane.head is not head:
            raise gcmd.error("lane %s does not feed %s" % (lane.name,
                                                           head.name))
        if lane.stage_only:
            raise gcmd.error("lane %s is only staged by Klipper Parallel"
                             " (stage_only)" % (lane.name,))
        if head.needs_active_unload(lane):
            raise gcmd.error("toolhead %s holds %s and it is not cut: pick it"
                             " up, then PARALLEL_CUT"
                             % (head.name, head.loaded_lane.name))
        self._release_parked_heads()
        op = self.start_prepare(head, lane)
        if gcmd.get_int('WAIT', 0) and self.can_pause:
            op.wait(self.wait_timeout)
    def cmd_PARALLEL_CUT(self, gcmd):
        head = self.active_head()
        if head is None or head.loaded_lane is None:
            raise gcmd.error("No lane is loaded in the active toolhead")
        if head.is_parked():
            raise gcmd.error("toolhead %s is parked, pick it up first"
                             % (head.name,))
        self._cut_head(head, head.loaded_lane, self.current_tool)
    def cmd_PARALLEL_SYNC_MMU(self, gcmd):
        # After the print.  The active head last: Happy Hare knows only one
        # loaded gate
        for head in sorted(self.heads.values(), key=lambda h: h.is_active()):
            lane = head.loaded_lane
            if lane is not None and not lane.is_busy():
                self._tell_framework(lane, True)
    def cmd_PARALLEL_CANCEL(self, gcmd):
        # PLAN=1: forget the upcoming tool changes, but let operations that
        # already run finish
        self.sequence = []
        self.seq_index = -1
        self.saved_plan = None
        self.materials.clear()
        self.request_save()
        if gcmd.get_int('PLAN', 0):
            return
        for obj in list(self.lanes.values()) + list(self.heads.values()):
            if obj.op is not None and not obj.op.done:
                obj.op.cancel_requested = True
        for lane in self.lanes.values():
            if lane.motor is not None:
                lane.motor.stop()
    def cmd_PARALLEL_UNSTAGE_ALL(self, gcmd):
        ops = []
        for lane in self.lanes.values():
            if lane.state == LANE_STAGED and not lane.is_busy():
                ops.append(self.start_op(lane, "park %s" % (lane.name,),
                                         self._proc_park, lane, False))
        if gcmd.get_int('WAIT', 1) and self.can_pause:
            for op in ops:
                op.wait(self.wait_timeout)
    def cmd_PARALLEL_MAP(self, gcmd):
        if gcmd.get('RESET', None) is not None:
            self.tool_map = {}
            for lane in self.lanes.values():
                lane.tools = list(lane.config_tools)
                for t in lane.tools:
                    self.tool_map[t] = lane
            gcmd.respond_info("parallel: T numbers reset to config")
            return
        tool = gcmd.get_int('T', minval=0)
        lane = self.lookup_lane(gcmd.get('LANE'))
        old = self.tool_map.get(tool)
        if old is not None and tool in old.tools:
            old.tools.remove(tool)
        self.tool_map[tool] = lane
        if tool not in lane.tools:
            lane.tools.append(tool)
        self._note_tools([])
        gcmd.respond_info("parallel: T%d -> lane %s (toolhead %s)"
                          % (tool, lane.name, lane.head_name))
    def cmd_PARALLEL_STATUS(self, gcmd):
        eventtime = self.reactor.monotonic()
        lines = ["parallel lanes (current T%s, fast changes %d, inline %d)"
                 % ('-' if self.current_tool is None else
                    self.current_tool, self.changes_fast,
                    self.changes_inline)]
        for n, h in self.heads.items():
            st = h.get_status(eventtime)
            lines.append("  toolhead %s (%s): loaded=%s%s active=%s %s"
                         % (n, h.extruder_name, st['loaded_lane'] or '-',
                            " (cut)" if h.cut else
                            " (not in the gears yet)" if h.needs_grip else "",
                            st['active'],
                            st['op']))
        for n in self.lane_order:
            l = self.lanes[n]
            lines.append("  lane %s -> %s tools=%s state=%s %s%s"
                         % (n, l.head_name, l.tools, l.state,
                            l.op.name if l.is_busy() else "",
                            (" ERR: " + l.error) if l.error else ""))
        if self.sequence:
            lines.append("  sequence %d/%d next=%s" % (
                self.seq_index + 1, len(self.sequence), self.next_tools(4)))
        gcmd.respond_info("\n".join(lines))

def load_config(config):
    return ParallelLanes(config)
