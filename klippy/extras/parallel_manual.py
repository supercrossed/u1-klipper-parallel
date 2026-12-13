# Background (no stall) moves of ordinary [manual_stepper] objects
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Loaded by [parallel_motion].  Every [manual_stepper] gets an additional
# BG=1 parameter, the stock code and its config stay untouched:
#
#   MANUAL_STEPPER STEPPER=<name> BG=1 MOVE=<pos> [SPEED=] [ACCEL=]
#                  [AT=now|lookahead] [DELAY=<s>] [WAIT=0|1]
#   MANUAL_STEPPER STEPPER=<name> BG=1 STOP=1
#   MANUAL_STEPPER STEPPER=<name> BG=1 SET_POSITION=<pos>
#   MANUAL_STEPPER STEPPER=<name> BG=1 ENABLE=0|1
#
# Without BG=1 the command behaves exactly like stock Klipper (it empties
# the lookahead queue, the print head stops).  It first waits for a running
# background move of the same stepper.

import logging
from . import parallel_motion
from .parallel_motion import MotionRequest, DONE_CHECK_TIME

# [manual_stepper] accel 0 means "no acceleration": reach the speed in 5ms
NO_ACCEL_TIME = 0.005

class ManualStepperBG(object):
    def __init__(self, pm, name, ms):
        self.pm = pm
        self.printer = pm.printer
        self.reactor = pm.reactor
        self.name = name
        self.ms = ms
        self.active = False
        self.mover = parallel_motion.BackgroundMotion(
            pm, "manual_stepper %s" % (name,))
        # Current Klipper generates the steps of every trapq itself and the
        # steps of a stock move can still be due: use the same trapq.  On
        # older versions the stock code empties its trapq after every move.
        self.shared_trapq = pm.backend.is_mainline
        if self.shared_trapq:
            self.mover.trapq = ms.trapq
        for s in ms.steppers:
            pm.avoid_enable_stall(s)
        gcode = self.printer.lookup_object('gcode')
        values = gcode.mux_commands['MANUAL_STEPPER'][1]
        self.orig_cmd = values[name]
        values[name] = self.cmd_MANUAL_STEPPER
    def get_steppers(self):
        return self.ms.steppers
    # Position of the stock code (current Klipper: its own variable)
    def _get_position(self):
        pos = getattr(self.ms, 'commanded_pos', None)
        if pos is None:
            pos = self.ms.rail.get_commanded_position()
        return pos
    def _set_position(self, pos):
        self.ms.rail.set_position([pos, 0., 0.])
        if hasattr(self.ms, 'commanded_pos'):
            self.ms.commanded_pos = pos
    def stock_steps_due(self):
        """Are there steps of a stock SYNC=0 move to be generated?"""
        b = self.pm.backend
        return (self.shared_trapq and not self.active and
                b.last_step_gen_time()
                < self.ms.next_cmd_time + b.kin_flush_delay())
    # Ownership of the motor
    def _acquire(self):
        if self.active:
            return
        if getattr(self.ms, 'axis_gcode_id', None):
            raise self.printer.command_error(
                "manual_stepper %s is in use as G-Code axis" % (self.name,))
        for s in self.ms.steppers:
            lease = self.pm.find_lease(s)
            if lease is not None and lease.is_held():
                raise self.printer.command_error(
                    "manual_stepper %s is in use by a background lane"
                    " operation" % (self.name,))
        m = self.mover
        # A stock SYNC=0 move may still be running
        m.end_time = max(m.end_time, self.ms.next_cmd_time)
        m.end_pos = self._get_position()
        m.end_v = 0.
        m.history.clear()
        if not self.shared_trapq:
            self.ms.rail.set_trapq(m.trapq)
        m.steppers = list(self.ms.steppers)
        self.active = True
        self.reactor.register_timer(self._check_release, self.reactor.NOW)
    def _check_release(self, eventtime):
        if not self.active:
            return self.reactor.NEVER
        m = self.mover
        if m.all_steps_generated():
            self._release()
            return self.reactor.NEVER
        if not m.is_busy():
            self.pm.backend.note_activity(
                m.end_time + self.pm.backend.kin_flush_delay())
        return eventtime + DONE_CHECK_TIME
    def _release(self):
        m = self.mover
        if not self.shared_trapq:
            self.ms.rail.set_trapq(self.ms.trapq)
        # Same coordinates in both queues, only drop the rounding error
        self._set_position(m.end_pos)
        self.ms.next_cmd_time = max(self.ms.next_cmd_time, m.end_time)
        m.steppers = []
        self.active = False
    def wait_release(self, timeout=300.):
        """Wait until the motor is back in the hands of the stock code
        and has got all of its steps."""
        m = self.mover
        if self.stock_steps_due():
            self._acquire()
        if not m.can_pause:
            # Batch mode: time only advances with the toolhead
            toolhead = self.printer.lookup_object('toolhead')
            while self.active and not m.all_steps_generated():
                toolhead.dwell(0.100)
                toolhead.flush_step_generation()
                m._done_check(self.reactor.monotonic())
            if self.active:
                self._release()
            return
        eventtime = self.reactor.monotonic()
        end = eventtime + timeout
        while self.active:
            if self.printer.is_shutdown() or eventtime > end:
                raise self.printer.command_error(
                    "manual_stepper %s: timeout waiting for background motion"
                    % (self.name,))
            eventtime = self.reactor.pause(eventtime + DONE_CHECK_TIME)
    # Commands
    def cmd_MANUAL_STEPPER(self, gcmd):
        if not gcmd.get_int('BG', 0):
            if self.active:
                self.wait_release()
            return self.orig_cmd(gcmd)
        if gcmd.get_int('STOP_ON_ENDSTOP', 0):
            raise gcmd.error("STOP_ON_ENDSTOP is not possible with BG=1 (use"
                             " a [background_stepper] with SEEK)")
        if gcmd.get_int('STOP', 0):
            if self.active:
                self.mover.stop()
            return
        at = gcmd.get('AT', 'now').lower()
        if at not in ('now', 'lookahead'):
            raise gcmd.error("AT must be 'now' or 'lookahead'")
        speed = gcmd.get_float('SPEED', self.ms.velocity, above=0.)
        accel = gcmd.get_float('ACCEL', self.ms.accel, minval=0.)
        accel = accel or speed / NO_ACCEL_TIME
        delay = gcmd.get_float('DELAY', 0., minval=0.)
        enable = gcmd.get_int('ENABLE', None)
        if enable is not None:
            self._set_enable(gcmd, enable)
        setpos = gcmd.get_float('SET_POSITION', None)
        if setpos is not None:
            self.wait_release()
            self._set_position(setpos)
        movepos = gcmd.get_float('MOVE', None)
        if movepos is None:
            return
        self._acquire()
        req = MotionRequest('move', target=movepos, speed=speed, accel=accel)
        parallel_motion.submit_request(self.pm, self.mover, req,
                                       at == 'lookahead', delay)
        if gcmd.get_int('WAIT', 0):
            req.wait(self.reactor, can_pause=self.mover.can_pause)
    def _set_enable(self, gcmd, enable):
        if not enable and self.mover.is_busy():
            raise gcmd.error("manual_stepper %s: can not disable while moving"
                             % (self.name,))
        t = max(self.pm.backend.safe_start_time(), self.mover.end_time,
                self.ms.next_cmd_time)
        stepper_enable = self.printer.lookup_object('stepper_enable')
        for s in self.ms.steppers:
            el = stepper_enable.lookup_enable(s.get_name())
            if enable:
                el.motor_enable(t)
            else:
                el.motor_disable(t)

def setup(pm):
    """Called at klippy:connect."""
    gcode = pm.printer.lookup_object('gcode')
    muxes = getattr(gcode, 'mux_commands', {})
    if 'MANUAL_STEPPER' not in muxes:
        return
    for full_name, obj in pm.printer.lookup_objects('manual_stepper'):
        name = full_name.split()[-1]
        if name not in muxes['MANUAL_STEPPER'][1]:
            continue
        if not all(hasattr(obj, a) for a in ('rail', 'trapq', 'steppers',
                                             'next_cmd_time')):
            logging.warning("parallel_motion: no background moves for %s"
                            " (unknown Klipper version)", full_name)
            continue
        pm.manual_steppers[name] = ManualStepperBG(pm, name, obj)
