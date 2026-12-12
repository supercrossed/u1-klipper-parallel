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

import logging
from . import parallel_motion, parallel_sensor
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

class LaneError(Exception):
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
             window, accel):
        return self.bgs.seek(distance, sensor, trigger, offset, speed,
                             seek_speed, window, accel)
    def stop(self):
        self.bgs.stop()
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
             window, accel):
        req = MotionRequest('seek', target=distance, relative=True,
                            speed=speed or self.speed,
                            accel=accel or self.accel,
                            seek_speed=seek_speed, seek_window=window,
                            sensor=sensor, trigger_state=trigger,
                            trigger_offset=offset)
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
    module_locks = {}
    def __init__(self, lane, feed_obj_name, channel, mm_per_second, power):
        self.lane = lane
        self.printer = lane.printer
        self.reactor = lane.reactor
        self.feed_obj_name = feed_obj_name
        self.channel = channel
        self.mm_per_second = mm_per_second
        self.power = power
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
        return triggered
    def move(self, distance, speed, accel):
        if distance <= 0.:
            logging.info("parallel_lanes: %s native feeder can not retract"
                         " (%.1fmm ignored)", self.lane.name, distance)
            return _DoneRequest('ok')
        self._run(distance / self.mm_per_second)
        return _DoneRequest('ok')
    def seek(self, distance, sensor, trigger, offset, speed, seek_speed,
             window, accel):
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
        self.started_at = mgr.reactor.monotonic()
        mgr.reactor.register_callback(self._run)
    def _run(self, eventtime):
        try:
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
            self.done = True
            self.mgr.note_op_done(self)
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
        self.op = None
        self.lease = None
        self.lanes = []
        mgr.register_head(self)
    def get_extruder(self):
        return self.printer.lookup_object(self.extruder_name)
    def is_active(self):
        th = self.printer.lookup_object('toolhead')
        ext = th.get_extruder()
        return getattr(ext, 'name', None) == self.extruder_name
    def get_lease(self):
        if self.lease is None:
            self.lease = self.mgr.pm.get_lease(self.extruder_name)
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
    def heat_and_wait(self, op, temp):
        heater = self.get_extruder().get_heater()
        eventtime = self.reactor.monotonic()
        cur, target = heater.get_temp(eventtime)
        if target < temp:
            self.mgr.set_heater_temp(heater, temp)
        if not self.mgr.can_pause:
            return
        end = eventtime + self.heat_timeout
        while True:
            op.check()
            eventtime = self.reactor.monotonic()
            cur, target = heater.get_temp(eventtime)
            if cur >= temp - self.temp_tolerance:
                return
            if eventtime > end:
                raise LaneError("%s: heat timeout (%.1f/%.1f)"
                                % (self.name, cur, temp))
            self.reactor.pause(eventtime + 0.250)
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
            'happy_hare': 'happy_hare', 'coprocessor': 'coprocessor',
            'u1_feeder': 'u1_feeder', 'remote': 'remote'}, 'stepper')
        self.speed = config.getfloat('speed', 60., above=0.)
        self.accel = config.getfloat('accel', 600., above=0.)
        self.seek_speed = config.getfloat('seek_speed', 10., above=0.)
        self.seek_window = config.getfloat('seek_window', 40., minval=0.)
        self.gate_sensor = parallel_sensor.lookup_sensor(
            config, config.get('gate_sensor', None))
        self.staged_sensor = parallel_sensor.lookup_sensor(
            config, config.get('staged_sensor', None))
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
        self.initial_state = config.getchoice(
            'initial_state', {s: s for s in (LANE_EMPTY, LANE_PARKED,
                                             LANE_STAGED, LANE_LOADED)},
            LANE_PARKED)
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
        self.staged_travel = 0.     # distance moved from parked (bookkeeping)
        self.loaded_travel = 0.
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
        elif self.driver in ('coprocessor', 'remote'):
            from . import lane_coprocessor
            o.update(lane_coprocessor.read_lane_options(config, self.driver))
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
        elif self.driver in ('coprocessor', 'remote'):
            from . import lane_coprocessor
            self.motor = lane_coprocessor.make_lane_motor(self, o)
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
        if old != state:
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
        self.gcode = self.printer.lookup_object('gcode')
        gcode_macro = self.printer.load_object(config, 'gcode_macro')
        self.auto_prepare = config.getboolean('auto_prepare', True)
        self.prepare_on_idle_heads = config.getboolean(
            'prepare_on_idle_heads', True)
        self.stage_same_head = config.getboolean('stage_same_head', True)
        self.wait_timeout = config.getfloat('wait_timeout', 240., above=0.)
        self.verbose = config.getboolean('verbose', False)
        # Templates
        self.change_template = gcode_macro.load_template(
            config, 'change_gcode', 'T{params.HEAD_INDEX} A0')
        self.unload_template = gcode_macro.load_template(
            config, 'unload_gcode', '')
        self.load_template = gcode_macro.load_template(
            config, 'load_gcode', '')
        self.arrival_template = gcode_macro.load_template(
            config, 'arrival_gcode', '')
        self.error_template = gcode_macro.load_template(
            config, 'error_gcode', '')
        self.heads = {}
        self.lanes = {}
        self.lane_order = []
        self.tool_map = {}
        self.sequence = []
        self.seq_index = -1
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
                    "parallel_lane %s: unknown head '%s'"
                    % (lane.name, lane.head_name))
            lane.head = head
            head.lanes.append(lane)
            lane.setup_motor()
            for t in lane.tools:
                if t in self.tool_map:
                    raise self.printer.config_error(
                        "Tool %d mapped to lanes %s and %s"
                        % (t, self.tool_map[t].name, lane.name))
                self.tool_map[t] = lane
            if lane.state == LANE_LOADED:
                if head.loaded_lane is not None:
                    lane.state = LANE_PARKED
                else:
                    head.loaded_lane = lane
        from . import parallel_compat
        parallel_compat.setup(self)
    def _handle_ready(self):
        pass
    def _handle_shutdown(self):
        for obj in list(self.lanes.values()) + list(self.heads.values()):
            if obj.op is not None and not obj.op.done:
                obj.op.cancel_requested = True
    def _handle_pre_activate(self, extruder):
        # A leased extruder is being activated - make sure no lane
        # operation is still running on that head
        for head in self.heads.values():
            if head.extruder_name == getattr(extruder, 'name', None) and \
               head.is_busy():
                logging.warning("parallel_lanes: %s activated during %s",
                                head.name, head.op.name)
    # Helpers
    def debug(self, msg):
        logging.info("parallel_lanes: %s", msg)
        if self.verbose:
            self.gcode.respond_info("parallel: %s" % (msg,))
    def respond(self, msg):
        logging.info("parallel_lanes: %s", msg)
        self.gcode.respond_info(msg)
    def set_heater_temp(self, heater, temp):
        pheaters = self.printer.lookup_object('heaters')
        try:
            pheaters.set_temperature(heater, temp, False)
        except TypeError:
            heater.set_temp(temp)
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
            raise self.printer.command_error("Unknown head '%s'" % (name,))
        return head
    def lane_for_tool(self, tool):
        lane = self.tool_map.get(tool)
        if lane is None:
            raise self.printer.command_error("Tool %d is not mapped to a"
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
            self.debug("%s finished" % (op.name,))
    def _run_error_template(self, op):
        try:
            script = self.error_template.render({
                'params': {'OP': op.name, 'ERROR': op.error}})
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
            script = template.render({'params': {
                'LANE': lane.name, 'HEAD': lane.head.name,
                'EXTRUDER': lane.head.extruder_name,
                'STATE': lane.state,
                'AFC_LANE': lane.driver_opts.get('afc_lane', lane.name),
                'HH_GATE': getattr(lane, 'hh_gate', -1)}})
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
    def _run_template(self, template, params):
        script = template.render({'params': params})
        if script.strip():
            self.gcode.run_script_from_command(script)
    # Motion helpers used inside operations (greenlet context)
    def _wait_req(self, op, req, timeout=None):
        if not self.can_pause:
            return req
        eventtime = self.reactor.monotonic()
        end = None if timeout is None else eventtime + timeout
        while not req.done:
            if op is not None and op.cancel_requested:
                raise OpCancelled()
            if end is not None and eventtime > end:
                raise LaneError("motion timeout")
            eventtime = self.reactor.pause(eventtime + POLL_TIME)
        return req
    def _lane_move(self, op, lane, distance, speed=None):
        req = lane.motor.move(distance, speed or lane.speed, lane.accel)
        self._wait_req(op, req)
        return req
    def _lane_seek(self, op, lane, distance, sensor, trigger, offset):
        req = lane.motor.seek(distance, sensor, trigger, offset, lane.speed,
                              lane.seek_speed, lane.seek_window, lane.accel)
        self._wait_req(op, req)
        return req
    def _extruder_move(self, op, head, distance, speed):
        lease = head.get_lease()
        mover = lease.acquire()
        try:
            req = MotionRequest('move', target=distance, relative=True,
                                speed=speed, accel=head.extruder_accel)
            mover.submit(req)
            self._wait_req(op, req)
        finally:
            lease.release(wait=True)
    def _combined_move(self, op, head, lane, distance, speed):
        """Move the lane and the (parked) head extruder together."""
        lease = head.get_lease()
        mover = lease.acquire()
        try:
            start = max(self.pm.backend.safe_start_time(), mover.end_time,
                        getattr(lane.motor, 'mover', mover).end_time)
            r1 = MotionRequest('move', target=distance, relative=True,
                               speed=speed, accel=head.extruder_accel,
                               not_before=start)
            mover.submit(r1)
            if lane.motor.kind in ('stepper', 'lease'):
                r2 = MotionRequest('move', target=distance, relative=True,
                                   speed=speed, accel=head.extruder_accel,
                                   not_before=start)
                lane.motor.mover.submit(r2)
            else:
                r2 = lane.motor.move(distance, speed, head.extruder_accel)
            self._wait_req(op, r1)
            self._wait_req(op, r2)
        finally:
            lease.release(wait=True)
    # Lane procedures (run inside an operation greenlet)
    def _proc_stage(self, op, lane):
        """parked -> staged (filament advanced to just before the merge)"""
        if lane.state in (LANE_STAGED, LANE_LOADED):
            return lane.state
        if lane.compat is not None and not lane.compat.is_free(lane):
            raise LaneError("lane %s is in use by %s" % (
                lane.name, lane.driver))
        if lane.gate_sensor is not None and not lane.gate_sensor.get_state():
            lane.set_state(LANE_EMPTY)
            raise LaneError("lane %s: no filament at gate" % (lane.name,))
        lane.motor.acquire()
        try:
            lane.set_state(LANE_BUSY)
            op.set_phase("stage")
            if lane.staged_sensor is not None:
                if lane.staged_sensor.get_state():
                    lane.set_state(LANE_STAGED)
                    return LANE_STAGED
                dist = lane.staged_distance + lane.seek_extra
                start_pos = lane.motor.get_position()
                for attempt in range(lane.retries + 1):
                    op.check()
                    req = self._lane_seek(op, lane, dist, lane.staged_sensor,
                                          True, lane.staged_offset)
                    if req.result == 'triggered' or not self.can_pause:
                        lane.staged_travel += (lane.motor.get_position()
                                               - start_pos)
                        lane.set_state(LANE_STAGED)
                        return LANE_STAGED
                    op.set_phase("stage retry %d" % (attempt + 1,))
                    self._lane_move(op, lane, -lane.retry_backoff)
                    dist = lane.retry_backoff + lane.seek_window + \
                        lane.seek_extra
                lane.set_state(LANE_ERROR, "staged sensor not reached")
                raise LaneError("lane %s: staged sensor not reached"
                                % (lane.name,))
            self._lane_move(op, lane, lane.staged_distance)
            lane.staged_travel += lane.staged_distance
            lane.set_state(LANE_STAGED)
            return LANE_STAGED
        finally:
            lane.motor.release()
    def _proc_park(self, op, lane, from_loaded=False):
        """staged/loaded -> parked (retract back to the rest position)"""
        if not getattr(lane.motor, 'can_retract', True):
            # Native U1 feeder: the head extruder retract already pulled the
            # filament clear of the merge; the feeder holds it there
            lane.staged_travel = 0.
            lane.set_state(LANE_STAGED if from_loaded else lane.state)
            return lane.state
        lane.motor.acquire()
        try:
            lane.set_state(LANE_BUSY)
            if from_loaded:
                op.set_phase("retract from head")
                self._lane_move(op, lane, -(lane.load_distance
                                            + lane.toolhead_offset))
            op.set_phase("park")
            if lane.staged_sensor is not None and \
               lane.staged_sensor.get_state():
                req = self._lane_seek(op, lane, -(lane.staged_distance
                                                  + lane.seek_extra),
                                      lane.staged_sensor, False, 0.)
                if req.result != 'triggered' and self.can_pause:
                    lane.set_state(LANE_ERROR, "staged sensor did not clear")
                    raise LaneError("lane %s: staged sensor did not clear"
                                    % (lane.name,))
                self._lane_move(op, lane, -(lane.staged_distance
                                            + lane.staged_offset
                                            - lane.seek_window
                                            + lane.park_extra))
            else:
                self._lane_move(op, lane, -(lane.staged_distance
                                            + lane.park_extra))
            lane.staged_travel = 0.
            lane.set_state(LANE_PARKED)
            return LANE_PARKED
        finally:
            lane.motor.release()
    def _proc_load_to_head(self, op, lane):
        """staged -> loaded (filament to the head sensor, then gripped)"""
        head = lane.head
        if head.loaded_lane is not None and head.loaded_lane is not lane:
            raise LaneError("head %s holds lane %s"
                            % (head.name, head.loaded_lane.name))
        lane.motor.acquire()
        try:
            lane.set_state(LANE_BUSY)
            op.set_phase("load to head")
            sensor = lane.get_sensor_for_toolhead()
            if sensor is not None:
                req = self._lane_seek(op, lane, lane.load_distance
                                      + lane.seek_extra, sensor, True,
                                      lane.toolhead_offset)
                if req.result != 'triggered' and self.can_pause:
                    lane.set_state(LANE_ERROR, "toolhead sensor not reached")
                    raise LaneError("lane %s: toolhead sensor not reached"
                                    % (lane.name,))
            else:
                self._lane_move(op, lane, lane.load_distance
                                + lane.toolhead_offset)
            head.loaded_lane = lane
            lane.set_state(LANE_LOADED)
        finally:
            lane.motor.release()
        self.notify(lane, lane.on_loaded_template)
        return LANE_LOADED
    def _proc_prepare(self, op, head, lane):
        """Background: make parked head 'head' hold lane 'lane' in its gears.

        Never touches the toolhead planner - every motion is background
        motion on the lane motor and on the leased (parked) head extruder.
        """
        if head.is_active():
            raise LaneError("head %s is active - can not prepare in the"
                            " background" % (head.name,))
        if head.loaded_lane is lane and lane.state == LANE_LOADED:
            return 'ready'
        # Check the target lane before touching the head
        if lane.gate_sensor is not None and not lane.gate_sensor.get_state():
            lane.set_state(LANE_EMPTY)
            raise LaneError("lane %s: no filament at gate" % (lane.name,))
        if lane.state == LANE_ERROR:
            raise LaneError("lane %s is in error state (%s)"
                            % (lane.name, lane.error))
        head.suppress_runout(True)
        restore_temp = None
        try:
            old = head.loaded_lane
            if old is not None and old is not lane:
                op.set_phase("unload %s" % (old.name,))
                if old.is_busy():
                    old.op.wait()
                if head.idle_unload == 'none':
                    raise LaneError("head %s holds %s and idle_unload is"
                                    " 'none'" % (head.name, old.name))
                if head.idle_unload == 'retract' and head.idle_unload_temp:
                    cur, target = head.get_target_temp()
                    restore_temp = target
                    op.set_phase("heat for unload")
                    head.heat_and_wait(op, head.idle_unload_temp)
                op.set_phase("extruder retract")
                self._extruder_move(op, head, -head.idle_unload_distance,
                                    head.idle_unload_speed)
                head.loaded_lane = None
                self._proc_park(op, old, from_loaded=True)
                self.notify(old, old.on_unloaded_template)
            op.check()
            if lane.state != LANE_STAGED:
                if lane.is_busy() and lane.op is not op:
                    lane.op.wait()
                self._proc_stage(op, lane)
            op.check()
            self._proc_load_to_head(op, lane)
            if head.grip_distance > 0.:
                if head.grip_requires_heat and head.idle_load_temp:
                    op.set_phase("heat for grip")
                    head.heat_and_wait(op, head.idle_load_temp)
                op.set_phase("grip")
                self._combined_move(op, head, lane, head.grip_distance,
                                    head.grip_speed)
            return 'ready'
        finally:
            if restore_temp is not None:
                heater = head.get_extruder().get_heater()
                self.set_heater_temp(heater, restore_temp)
            head.suppress_runout(False)
    # Operation launchers
    def start_op(self, obj, name, func, *args):
        if obj.op is not None and not obj.op.done:
            raise self.printer.command_error(
                "%s busy with %s" % (obj.name, obj.op.name))
        op = LaneOp(self, name, func, *args)
        obj.op = op
        return op
    def stage_lane(self, lane):
        if lane.is_busy():
            return lane.op
        return self.start_op(lane, "stage %s" % (lane.name,),
                             self._proc_stage, lane)
    def prepare(self, tool):
        """Best background preparation for 'tool'."""
        lane = self.lane_for_tool(tool)
        head = lane.head
        if head.loaded_lane is lane and lane.state == LANE_LOADED:
            return None
        if head.is_active():
            if self.stage_same_head and lane.state == LANE_PARKED:
                return self.stage_lane(lane)
            return None
        if not self.prepare_on_idle_heads:
            if lane.state == LANE_PARKED:
                return self.stage_lane(lane)
            return None
        if head.is_busy():
            return head.op
        op = self.start_op(head, "prepare %s<-%s" % (head.name, lane.name),
                           self._proc_prepare, head, lane)
        lane.op = op
        return op
    def _wait_obj(self, obj, timeout):
        if obj.op is None or obj.op.done:
            return True
        if not self.can_pause:
            return True
        return obj.op.wait(timeout)
    # Tool change (G-Code command context - blocking is allowed here)
    def change_tool(self, tool, gcmd=None):
        lane = self.lane_for_tool(tool)
        head = lane.head
        if self.current_tool == tool and head.is_active() and \
           head.loaded_lane is lane:
            return 'noop'
        if head.is_active():
            result = self._change_same_head(head, lane)
        else:
            result = self._change_other_head(head, lane)
        self.current_tool = tool
        self._advance_sequence(tool)
        if self.auto_prepare:
            self.prepare_next()
        return result
    def _change_other_head(self, head, lane):
        # Wait for (or run) the background preparation of the target head
        if head.is_busy():
            self.respond("parallel: waiting for %s" % (head.op.name,))
            if not self._wait_obj(head, self.wait_timeout):
                raise self.printer.command_error(
                    "Timeout waiting for %s" % (head.op.name,))
        if not (head.loaded_lane is lane and lane.state == LANE_LOADED):
            # Not prepared in time (or preparation failed) - run it now
            self.changes_inline += 1
            op = self.start_op(head, "prepare %s<-%s (inline)"
                               % (head.name, lane.name),
                               self._proc_prepare, head, lane)
            lane.op = op
            if self.can_pause:
                op.wait(self.wait_timeout)
            if op.error:
                raise self.printer.command_error(
                    "Unable to prepare %s: %s" % (head.name, op.error))
        else:
            self.changes_fast += 1
        params = {'HEAD': head.name, 'HEAD_INDEX': head.index,
                  'EXTRUDER': head.extruder_name, 'LANE': lane.name}
        self._run_template(self.change_template, params)
        if lane.sync_when_loaded and lane.motor.can_sync():
            lane.motor.sync_to_extruder(head.extruder_name)
        self._run_template(self.arrival_template, params)
        return 'fast'
    def _change_same_head(self, head, lane):
        if head.loaded_lane is lane:
            return 'noop'
        self.changes_inline += 1
        params = {'HEAD': head.name, 'HEAD_INDEX': head.index,
                  'EXTRUDER': head.extruder_name, 'LANE': lane.name,
                  'OLD_LANE': head.loaded_lane.name if head.loaded_lane
                  else ""}
        old = head.loaded_lane
        if old is not None:
            if old.sync_when_loaded and old.motor.can_sync():
                old.motor.sync_to_extruder(None)
            # User tip forming / cutting / extruder retract
            self._run_template(self.unload_template, params)
            head.loaded_lane = None
            op = self.start_op(old, "park %s" % (old.name,), self._proc_park,
                               old, True)
            if self.can_pause:
                op.wait(self.wait_timeout)
            if op.error:
                raise self.printer.command_error("Unload failed: %s"
                                                 % (op.error,))
        # The new lane is usually already staged in the background
        if lane.is_busy():
            self._wait_obj(lane, self.wait_timeout)
        op = self.start_op(lane, "load %s" % (lane.name,),
                           self._proc_load_after_stage, lane)
        if self.can_pause:
            op.wait(self.wait_timeout)
        if op.error:
            raise self.printer.command_error("Load failed: %s" % (op.error,))
        if lane.sync_when_loaded and lane.motor.can_sync():
            lane.motor.sync_to_extruder(head.extruder_name)
        self._run_template(self.load_template, params)
        return 'inline'
    def _proc_load_after_stage(self, op, lane):
        if lane.state != LANE_STAGED:
            self._proc_stage(op, lane)
        return self._proc_load_to_head(op, lane)
    # Sequence handling
    def set_sequence(self, seq):
        self.sequence = list(seq)
        self.seq_index = -1
    def _advance_sequence(self, tool):
        if not self.sequence:
            return
        nxt = self.seq_index + 1
        if nxt < len(self.sequence) and self.sequence[nxt] == tool:
            self.seq_index = nxt
            return
        for i in range(max(self.seq_index, 0), len(self.sequence)):
            if self.sequence[i] == tool:
                self.seq_index = i
                return
    def next_tools(self, count=None):
        if not self.sequence:
            return []
        res = []
        for t in self.sequence[self.seq_index + 1:]:
            if t != self.current_tool and t not in res:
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
        }
    # G-Code commands
    def _register_commands(self):
        cmds = [
            ('PARALLEL_TOOL_CHANGE', self.cmd_PARALLEL_TOOL_CHANGE,
             "Change to a tool using background prepared lanes/heads"),
            ('PARALLEL_PREPARE', self.cmd_PARALLEL_PREPARE,
             "Prepare a tool in the background (stage lane / load idle head)"),
            ('PRELOAD_TOOL', self.cmd_PARALLEL_PREPARE,
             "Alias of PARALLEL_PREPARE"),
            ('PARALLEL_WAIT', self.cmd_PARALLEL_WAIT,
             "Wait for background lane/head operations"),
            ('PARALLEL_SET_SEQUENCE', self.cmd_PARALLEL_SET_SEQUENCE,
             "Set the tool change sequence of the current print"),
            ('PARALLEL_LANE_STAGE', self.cmd_PARALLEL_LANE_STAGE,
             "Stage a lane in the background"),
            ('PARALLEL_LANE_PARK', self.cmd_PARALLEL_LANE_PARK,
             "Park a lane (retract to its rest position)"),
            ('PARALLEL_LANE_SET', self.cmd_PARALLEL_LANE_SET,
             "Set lane state / head loaded lane bookkeeping"),
            ('PARALLEL_HEAD_PREPARE', self.cmd_PARALLEL_HEAD_PREPARE,
             "Prepare a parked head with a lane in the background"),
            ('PARALLEL_CANCEL', self.cmd_PARALLEL_CANCEL,
             "Cancel background lane operations"),
            ('PARALLEL_UNSTAGE_ALL', self.cmd_PARALLEL_UNSTAGE_ALL,
             "Park every staged lane"),
            ('PARALLEL_STATUS', self.cmd_PARALLEL_STATUS,
             "Report lanes, heads and tool mapping"),
            ('PARALLEL_MAP', self.cmd_PARALLEL_MAP,
             "Map a slicer tool to a lane (runtime, not saved)"),
        ]
        for name, func, desc in cmds:
            self.gcode.register_command(name, func, desc=desc)
    def _get_tool(self, gcmd):
        return gcmd.get_int('T', minval=0)
    def cmd_PARALLEL_TOOL_CHANGE(self, gcmd):
        tool = self._get_tool(gcmd)
        res = self.change_tool(tool, gcmd)
        self.debug("T%d -> %s" % (tool, res))
    def cmd_PARALLEL_PREPARE(self, gcmd):
        tool = self._get_tool(gcmd)
        op = self.prepare(tool)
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
        for obj in objs:
            if not self._wait_obj(obj, timeout):
                raise gcmd.error("Timeout waiting for %s" % (obj.op.name,))
    def cmd_PARALLEL_SET_SEQUENCE(self, gcmd):
        raw = gcmd.get('SEQ', '').replace(' ', '')
        seq = [int(x) for x in raw.split(',') if x != '']
        self.set_sequence(seq)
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
            raise gcmd.error("lane %s is loaded in %s - unload the head"
                             " first" % (lane.name, lane.head.name))
        op = self.start_op(lane, "park %s" % (lane.name,), self._proc_park,
                           lane, False)
        if gcmd.get_int('WAIT', 0) and self.can_pause:
            op.wait(self.wait_timeout)
    def cmd_PARALLEL_LANE_SET(self, gcmd):
        lane = self.lookup_lane(gcmd.get('LANE'))
        state = gcmd.get('STATE').lower()
        if state not in LANE_STATES:
            raise gcmd.error("Invalid state '%s'" % (state,))
        if state == LANE_LOADED:
            other = lane.head.loaded_lane
            if other is not None and other is not lane:
                other.set_state(LANE_PARKED)
            lane.head.loaded_lane = lane
        elif lane.head.loaded_lane is lane:
            lane.head.loaded_lane = None
        lane.set_state(state)
    def cmd_PARALLEL_HEAD_PREPARE(self, gcmd):
        head = self.lookup_head(gcmd.get('HEAD'))
        lane = self.lookup_lane(gcmd.get('LANE'))
        if lane.head is not head:
            raise gcmd.error("lane %s does not feed %s" % (lane.name,
                                                           head.name))
        op = self.start_op(head, "prepare %s<-%s" % (head.name, lane.name),
                           self._proc_prepare, head, lane)
        lane.op = op
        if gcmd.get_int('WAIT', 0) and self.can_pause:
            op.wait(self.wait_timeout)
    def cmd_PARALLEL_CANCEL(self, gcmd):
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
            gcmd.respond_info("parallel: tool map reset to config")
            return
        tool = gcmd.get_int('T', minval=0)
        lane = self.lookup_lane(gcmd.get('LANE'))
        old = self.tool_map.get(tool)
        if old is not None and tool in old.tools:
            old.tools.remove(tool)
        self.tool_map[tool] = lane
        if tool not in lane.tools:
            lane.tools.append(tool)
        gcmd.respond_info("parallel: T%d -> lane %s (head %s)"
                          % (tool, lane.name, lane.head_name))
    def cmd_PARALLEL_STATUS(self, gcmd):
        eventtime = self.reactor.monotonic()
        lines = ["parallel lanes (current tool %s, fast changes %d, inline %d)"
                 % (self.current_tool, self.changes_fast,
                    self.changes_inline)]
        for n, h in self.heads.items():
            st = h.get_status(eventtime)
            lines.append("  head %s (%s): loaded=%s active=%s %s"
                         % (n, h.extruder_name, st['loaded_lane'] or '-',
                            st['active'], st['op']))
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
