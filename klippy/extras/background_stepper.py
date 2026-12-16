# Auxiliary stepper that moves in parallel with printing (no toolhead flush)
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
#   [background_stepper lane_a0]
#   step_pin: ...
#   dir_pin: ...
#   enable_pin: ...
#   microsteps: 16
#   rotation_distance: 22.6
#   velocity: 60            # default move speed (mm/s)
#   accel: 600              # default acceleration (mm/s^2)
#   seek_velocity: 10       # default final approach speed of seek moves
#   seek_window: 40         # default length of the slow final approach
#   seek_max_overshoot: 10  # how far a seek may run past the sensor (mm)
#   gcode_axis:             # optional letter to register as virtual G1 axis
#   axis_velocity_limit: 30 # virtual axis speed limit (mm/s)
#   axis_accel_limit: 500   # virtual axis accel limit (mm/s^2)
#
# Commands (see docs/Parallel_Operations.md for the full reference):
#   BG_STEPPER STEPPER=<name> MOVE=<pos> | DISTANCE=<mm> [SPEED=] [ACCEL=]
#              [AT=now|lookahead] [DELAY=<s>] [WAIT=0|1]
#   BG_STEPPER STEPPER=<name> SEEK=<max mm> SENSOR=<ref> [TRIGGER=1|0]
#              [OFFSET=<mm>] [SEEK_SPEED=] [WINDOW=] [MAX_OVERSHOOT=]
#              [AT=] [WAIT=]
#   BG_STEPPER STEPPER=<name> STOP=1
#   BG_STEPPER STEPPER=<name> SET_POSITION=<pos>
#   BG_STEPPER STEPPER=<name> ENABLE=0|1
#   BG_STEPPER STEPPER=<name> GCODE_AXIS=<letter>|"" [LIMIT_VELOCITY=]
#              [LIMIT_ACCEL=]
#   BG_STEPPER STEPPER=<name> SYNC_EXTRUDER=<extruder>|""
#   BG_STEPPER_WAIT STEPPER=<name> [TIMEOUT=<s>]

import logging
import stepper, chelper
from . import parallel_motion
from .parallel_motion import MotionRequest, lookahead_schedule

######################################################################
# Virtual G-Code axes (approach "merge in G-Code" without toolhead edits)
######################################################################

class VirtualAxes(object):
    """Lets G1 carry extra axis letters (eg G1 X10 Y20 A3.5) that move a
    background stepper in lock step with the toolhead move.

    Instead of adding an axis to the toolhead planner (which requires
    invasive changes on older Klipper such as the Snapmaker U1 build), each
    toolhead move that carries an axis component gets a lookahead timing
    callback.  When the planner has fixed that move's velocity profile the
    callback copies the profile, scaled by (axis distance / move distance),
    into the background stepper's trapq.  The toolhead is never flushed.

    The axis never slows the toolhead.  If a move asks the axis for more
    than its velocity/accel limit allows, the axis moves at the limit and
    the remainder is carried into the following axis moves (and finally
    into a background move when the axis is unregistered).
    """
    def __init__(self, printer):
        self.printer = printer
        self.axes = {}
        self.wrapped = False
        self.orig_g1 = None
        self.orig_g0 = None
        self.orig_g92 = None
    def register(self, letter, bgs):
        letter = letter.upper()
        if len(letter) != 1 or not letter.isalpha() or letter in "XYZEFGMNT":
            raise self.printer.command_error("Invalid axis letter '%s'"
                                             % (letter,))
        if letter in self.axes and self.axes[letter] is not bgs:
            raise self.printer.command_error("Axis %s already registered"
                                             % (letter,))
        self._wrap()
        self.axes[letter] = bgs
    def unregister(self, bgs):
        for k, v in list(self.axes.items()):
            if v is bgs:
                del self.axes[k]
    def _wrap(self):
        if self.wrapped:
            return
        gcode = self.printer.lookup_object('gcode')
        self.orig_g1 = gcode.register_command('G1', None)
        self.orig_g0 = gcode.register_command('G0', None)
        self.orig_g92 = gcode.register_command('G92', None)
        gcode.register_command('G1', self.cmd_G1)
        gcode.register_command('G0', self.cmd_G0)
        gcode.register_command('G92', self.cmd_G92)
        self.wrapped = True
    def cmd_G0(self, gcmd):
        self._move(gcmd, self.orig_g0)
    def cmd_G1(self, gcmd):
        self._move(gcmd, self.orig_g1)
    def _move(self, gcmd, orig):
        params = gcmd.get_command_parameters()
        mine = [l for l in self.axes if l in params]
        if not mine:
            return orig(gcmd)
        gm = self.printer.lookup_object('gcode_move')
        toolhead = self.printer.lookup_object('toolhead')
        deltas = {}
        try:
            for l in mine:
                bgs = self.axes[l]
                v = float(params.pop(l))
                if gm.absolute_coord:
                    target = v + bgs.axis_offset
                else:
                    target = bgs.axis_gpos + v
                deltas[l] = target - bgs.axis_gpos
                bgs.axis_gpos = target
        except ValueError:
            raise gcmd.error("Unable to parse move '%s'"
                             % (gcmd.get_commandline(),))
        lookahead = toolhead.lookahead
        last = lookahead.get_last()
        has_other = any(k in params for k in 'XYZE')
        if has_other or 'F' in params:
            orig(gcmd)
        q = lookahead.queue
        new_moves = list(q)
        if last is not None:
            for i, m in enumerate(q):
                if m is last:
                    new_moves = q[i + 1:]
                    break
        speed = gm.speed if hasattr(gm, 'speed') else 25.
        for l, delta in deltas.items():
            if abs(delta) < 1e-9:
                continue
            bgs = self.axes[l]
            if not new_moves:
                # Pure axis move - background move at this stream point
                bgs.axis_standalone_move(delta, speed)
            else:
                total = sum(m.move_d for m in new_moves) or 1.
                for m in new_moves:
                    share = delta * m.move_d / total
                    bgs.axis_attach_move(m, share)
    def cmd_G92(self, gcmd):
        params = gcmd.get_command_parameters()
        mine = [l for l in self.axes if l in params]
        for l in mine:
            bgs = self.axes[l]
            v = float(params.pop(l))
            bgs.axis_offset = bgs.axis_gpos - v
        if mine and not any(k in params for k in 'XYZE'):
            return  # only virtual axes were set - never reset XYZE
        self.orig_g92(gcmd)

def get_virtual_axes(printer):
    # Stored on the printer object: a RESTART creates a new one
    va = getattr(printer, '_parallel_virtual_axes', None)
    if va is None:
        va = printer._parallel_virtual_axes = VirtualAxes(printer)
    return va

######################################################################
# Background stepper
######################################################################

class BackgroundStepper(object):
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.name = config.get_name().split()[1]
        self.full_name = config.get_name()
        self.pm = self.printer.load_object(config, 'parallel_motion')
        self.stepper = stepper.PrinterStepper(config)
        backend = self.pm.backend
        if backend.cartesian_new_api:
            self.stepper.setup_itersolve('cartesian_stepper_alloc',
                                         1., 0., 0.)
        else:
            self.stepper.setup_itersolve('cartesian_stepper_alloc', b'x')
        self.cart_sk = self.stepper.get_stepper_kinematics()
        self.mover = parallel_motion.BackgroundMotion(self.pm, self.name)
        self.mover.attach_stepper(self.stepper)
        self.pm.avoid_enable_stall(self.stepper)
        self.velocity = config.getfloat('velocity', 50., above=0.)
        self.accel = config.getfloat('accel', 500., above=0.)
        self.seek_velocity = config.getfloat('seek_velocity', 10., above=0.)
        self.seek_window = config.getfloat('seek_window', 30., minval=0.)
        self.seek_max_overshoot = config.getfloat('seek_max_overshoot', 10.,
                                                  minval=0.)
        self.cfg_axis = config.get('gcode_axis', None)
        self.axis_vlimit = config.getfloat('axis_velocity_limit', 30.,
                                           above=0.)
        self.axis_alimit = config.getfloat('axis_accel_limit', 500., above=0.)
        # Virtual axis state
        self.axis_letter = None
        self.axis_gpos = 0.
        self.axis_offset = 0.
        self.axis_carry = 0.
        self.axis_extern_moves = 0
        # Extruder sync state
        self.synced_extruder = None
        self.sync_start_e = 0.
        self.ext_sk = None
        gcode = self.printer.lookup_object('gcode')
        gcode.register_mux_command('BG_STEPPER', 'STEPPER', self.name,
                                   self.cmd_BG_STEPPER,
                                   desc=self.cmd_BG_STEPPER_help)
        gcode.register_mux_command('BG_STEPPER_WAIT', 'STEPPER', self.name,
                                   self.cmd_BG_STEPPER_WAIT,
                                   desc=self.cmd_BG_STEPPER_WAIT_help)
        self.printer.register_event_handler("klippy:ready", self._ready)
    def _ready(self):
        if self.cfg_axis:
            self.register_axis(self.cfg_axis, self.axis_vlimit,
                               self.axis_alimit)
    def get_name(self):
        return self.name
    # Python API (used by parallel lanes)
    def get_mover(self):
        return self.mover
    def get_position(self):
        return self.mover.get_position()
    def move(self, distance, speed=None, accel=None, at_lookahead=False,
             delay=0., label=None):
        req = MotionRequest('move', target=distance, relative=True,
                            speed=speed or self.velocity,
                            accel=accel or self.accel, label=label)
        return self._submit(req, at_lookahead, delay)
    def move_to(self, pos, speed=None, accel=None, at_lookahead=False,
                delay=0.):
        req = MotionRequest('move', target=pos, speed=speed or self.velocity,
                            accel=accel or self.accel)
        return self._submit(req, at_lookahead, delay)
    def seek(self, distance, sensor, trigger_state=True, offset=0.,
             speed=None, seek_speed=None, window=None, accel=None,
             at_lookahead=False, delay=0., label=None, max_overshoot=None):
        if max_overshoot is None:
            max_overshoot = self.seek_max_overshoot
        req = MotionRequest('seek', target=distance, relative=True,
                            speed=speed or self.velocity,
                            accel=accel or self.accel,
                            seek_speed=seek_speed or self.seek_velocity,
                            seek_window=(self.seek_window if window is None
                                         else window),
                            sensor=sensor, trigger_state=trigger_state,
                            trigger_offset=offset, label=label,
                            max_overshoot=max_overshoot)
        return self._submit(req, at_lookahead, delay)
    def _submit(self, req, at_lookahead, delay):
        return parallel_motion.submit_request(self.pm, self.mover, req,
                                              at_lookahead, delay)
    def stop(self):
        self.mover.stop()
    def wait(self, timeout=None):
        return self.mover.wait_idle(timeout)
    # Enable control without flushing
    def set_enable(self, enable):
        se = self.printer.lookup_object('stepper_enable')
        el = se.lookup_enable(self.stepper.get_name())
        t = max(self.pm.backend.safe_start_time(), self.mover.end_time)
        if enable:
            el.motor_enable(t)
        else:
            if self.mover.is_busy():
                raise self.printer.command_error(
                    "%s: can not disable while moving" % (self.name,))
            el.motor_disable(t)
    # Virtual gcode axis
    def register_axis(self, letter, vlimit, alimit):
        if self.mover.is_busy():
            raise self.printer.command_error(
                "%s: wait for background motion before registering axis"
                % (self.name,))
        if self.synced_extruder:
            raise self.printer.command_error(
                "%s: unsync from extruder first" % (self.name,))
        va = get_virtual_axes(self.printer)
        va.register(letter, self)
        self.axis_letter = letter.upper()
        self.axis_vlimit = vlimit
        self.axis_alimit = alimit
        self.axis_gpos = self.mover.get_commanded_end()
        self.axis_offset = self.axis_gpos
        self.axis_carry = 0.
        self.mover.set_lock("gcode axis %s" % (self.axis_letter,))
    def unregister_axis(self):
        if self.axis_letter is None:
            return
        get_virtual_axes(self.printer).unregister(self)
        self.axis_letter = None
        self.mover.set_lock(None)
        # Barrier at this stream point.  Moves queued before the unregister
        # may still emit axis motion (and carry) when the planner reaches
        # them, so the carried distance is read when the barrier releases.
        # Later background requests queue behind the barrier and therefore
        # always start after the last axis motion.
        req = MotionRequest('move', target=0., relative=True,
                            speed=self.axis_vlimit, accel=self.axis_alimit,
                            label='axis-carry', wait_lookahead=True)
        self.mover.submit(req)
        def cb(print_time, req=req):
            req.target = self.axis_carry
            self.axis_carry = 0.
            self.mover.release_lookahead(req, print_time)
        lookahead_schedule(self.printer, cb)
    def axis_standalone_move(self, delta, speed):
        # A G1 that only moves the virtual axis
        self.mover.set_lock(None)
        req = MotionRequest('move', target=delta, relative=True,
                            speed=min(speed, self.axis_vlimit),
                            accel=self.axis_alimit, label='axis')
        try:
            self._submit(req, True, 0.)
        finally:
            self.mover.set_lock("gcode axis %s" % (self.axis_letter,))
    def axis_attach_move(self, move, share):
        def cb(end_time, move=move, share=share):
            self._axis_emit(move, share, end_time)
        move.timing_callbacks.append(cb)
    def _axis_emit(self, move, share, end_time):
        # Runs inside the toolhead lookahead processing - must not pause
        share += self.axis_carry
        self.axis_carry = 0.
        md = move.move_d
        mt = move.accel_t + move.cruise_t + move.decel_t
        if md <= 0. or mt <= 0. or abs(share) < 1e-9:
            self.axis_carry += share
            return
        r = abs(share) / md
        rmax = min(self.axis_vlimit / max(move.cruise_v, 1e-9),
                   self.axis_alimit / max(move.accel, 1e-9))
        if r > rmax:
            r = rmax
        moved = r * md * (1. if share > 0. else -1.)
        self.axis_carry += share - moved
        if abs(moved) < 1e-9:
            return
        sgn = 1. if moved > 0. else -1.
        t = end_time - mt
        m = self.mover
        start = max(t, m.end_time)
        if start > t + 1e-6 or m.pending:
            # A move of this axis alone is still running: the distance is
            # added to the next moves
            self.axis_carry += moved
            return
        b = self.pm.backend
        for dt, v0, a in ((move.accel_t, move.start_v, move.accel),
                          (move.cruise_t, move.cruise_v, 0.),
                          (move.decel_t, move.cruise_v, -move.accel)):
            if dt <= 0.:
                continue
            v0r = v0 * r
            ar = a * r
            if v0r <= 0. and ar <= 0.:
                t += dt
                continue
            b.trapq_append(m.trapq, t, dt, 0., 0., m.end_pos, 0., 0.,
                           sgn, 0., 0., v0r, 0., ar)
            pc = parallel_motion.Piece(dt, m.end_pos, sgn * v0r, sgn * ar,
                                       t=t)
            m.history.append(pc)
            m.end_pos = pc.end_p()
            t += dt
        m.end_time = max(m.end_time, end_time)
        m.end_v = 0.
        m.expire_history()
        self.axis_extern_moves += 1
    # Synchronize with an extruder (final load assist)
    def sync_to_extruder(self, extruder_name):
        toolhead = self.printer.lookup_object('toolhead')
        if not extruder_name:
            if self.synced_extruder is None:
                return
            toolhead.flush_step_generation()
            delta = self.stepper.get_commanded_position() - self.sync_start_e
            self.stepper.set_stepper_kinematics(self.cart_sk)
            self.stepper.set_trapq(self.mover.trapq)
            self.mover.end_pos += delta
            self.stepper.set_position((self.mover.end_pos, 0., 0.))
            self.synced_extruder = None
            self.mover.set_lock(None)
            self._scan_windows()
            return
        if self.axis_letter is not None:
            raise self.printer.command_error(
                "%s: unregister gcode axis first" % (self.name,))
        extruder = self.printer.lookup_object(extruder_name, None)
        if extruder is None or not hasattr(extruder, 'get_trapq'):
            raise self.printer.command_error("'%s' is not a valid extruder"
                                             % (extruder_name,))
        if self.synced_extruder is not None:
            self.sync_to_extruder(None)
        if not self.mover.wait_idle(timeout=60., steps_generated=True):
            raise self.printer.command_error(
                "%s: timeout waiting for background motion" % (self.name,))
        toolhead.flush_step_generation()
        ffi_main, ffi_lib = chelper.get_ffi()
        if self.ext_sk is None:
            self.ext_sk = ffi_main.gc(ffi_lib.extruder_stepper_alloc(),
                                      ffi_lib.free)
        self.stepper.set_stepper_kinematics(self.ext_sk)
        start_e = getattr(extruder, 'last_position', 0.)
        self.stepper.set_position((start_e, 0., 0.))
        self.stepper.set_trapq(extruder.get_trapq())
        self.sync_start_e = start_e
        self.synced_extruder = extruder_name
        self.mover.set_lock("synced to %s" % (extruder_name,))
        self._scan_windows()
    def _scan_windows(self):
        mq = self.printer.lookup_object('motion_queuing', None)
        if mq is not None:
            mq.check_step_generation_scan_windows()
    # G-Code commands
    cmd_BG_STEPPER_help = "Move an auxiliary stepper without stalling prints"
    def cmd_BG_STEPPER(self, gcmd):
        if gcmd.get('GCODE_AXIS', None) is not None:
            letter = gcmd.get('GCODE_AXIS').strip()
            if letter:
                self.register_axis(
                    letter, gcmd.get_float('LIMIT_VELOCITY', self.axis_vlimit,
                                           above=0.),
                    gcmd.get_float('LIMIT_ACCEL', self.axis_alimit, above=0.))
                gcmd.respond_info("%s registered as G-Code axis %s"
                                  % (self.name, self.axis_letter))
            else:
                self.unregister_axis()
            return
        if gcmd.get('SYNC_EXTRUDER', None) is not None:
            self.sync_to_extruder(gcmd.get('SYNC_EXTRUDER').strip())
            return
        if gcmd.get_int('STOP', 0):
            self.stop()
            return
        enable = gcmd.get_int('ENABLE', None)
        if enable is not None:
            self.set_enable(enable)
        setpos = gcmd.get_float('SET_POSITION', None)
        if setpos is not None:
            # Synced or a G-Code axis: the position belongs to someone else
            self.mover.check_available()
            if not self.mover.wait_idle(timeout=60., steps_generated=True):
                raise gcmd.error("%s: still moving" % (self.name,))
            self.mover.set_position(setpos)
        at = gcmd.get('AT', 'now').lower()
        if at not in ('now', 'lookahead'):
            raise gcmd.error("AT must be 'now' or 'lookahead'")
        at_lookahead = (at == 'lookahead')
        delay = gcmd.get_float('DELAY', 0., minval=0.)
        speed = gcmd.get_float('SPEED', self.velocity, above=0.)
        accel = gcmd.get_float('ACCEL', self.accel, above=0.)
        req = None
        if gcmd.get('SEEK', None) is not None:
            sref = gcmd.get('SENSOR')
            sensor = self._lookup_sensor_runtime(sref)
            req = self.seek(gcmd.get_float('SEEK'), sensor,
                            trigger_state=bool(gcmd.get_int('TRIGGER', 1)),
                            offset=gcmd.get_float('OFFSET', 0.),
                            speed=speed,
                            seek_speed=gcmd.get_float('SEEK_SPEED',
                                                      self.seek_velocity,
                                                      above=0.),
                            window=gcmd.get_float('WINDOW', self.seek_window,
                                                  minval=0.),
                            max_overshoot=gcmd.get_float(
                                'MAX_OVERSHOOT', self.seek_max_overshoot,
                                minval=0.),
                            accel=accel, at_lookahead=at_lookahead,
                            delay=delay)
        elif gcmd.get('DISTANCE', None) is not None:
            req = self.move(gcmd.get_float('DISTANCE'), speed, accel,
                            at_lookahead, delay)
        elif gcmd.get('MOVE', None) is not None:
            req = self.move_to(gcmd.get_float('MOVE'), speed, accel,
                               at_lookahead, delay)
        if req is not None and gcmd.get_int('WAIT', 0):
            req.wait(self.reactor, can_pause=self.mover.can_pause)
            gcmd.respond_info("%s: %s at %.3f" % (self.name, req.result,
                                                  self.mover.end_pos))
    def _lookup_sensor_runtime(self, ref):
        ref = ref.strip()
        obj = self.printer.lookup_object('parallel_sensor %s' % (ref,), None)
        if obj is None:
            raise self.printer.command_error("Unknown parallel_sensor '%s'"
                                             % (ref,))
        return obj
    cmd_BG_STEPPER_WAIT_help = "Wait for background stepper motion"
    def cmd_BG_STEPPER_WAIT(self, gcmd):
        timeout = gcmd.get_float('TIMEOUT', None, above=0.)
        if not self.mover.wait_idle(timeout):
            raise gcmd.error("%s: timeout waiting for motion" % (self.name,))
    def get_status(self, eventtime):
        st = self.mover.get_status(eventtime)
        st.update({'gcode_axis': self.axis_letter or "",
                   'axis_carry': round(self.axis_carry, 4),
                   'synced_extruder': self.synced_extruder or ""})
        return st

def load_config_prefix(config):
    return BackgroundStepper(config)
