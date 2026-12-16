# Parallel ("background") motion engine for auxiliary steppers
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# Concepts derived from klippy/extras/manual_stepper.py, force_move.py,
# toolhead.py and motion_queuing.py by Kevin O'Connor.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Why this exists
# ===============
#
# Klipper moves auxiliary steppers (manual_stepper, force_move, MMU gear
# motors, AFC lane steppers, Happy Hare gear steppers) by first calling
# toolhead.get_last_move_time() or toolhead.flush_step_generation().  Both
# empty the toolhead lookahead queue, which forces the print head to slow to
# a stop.  That is the "single motion queue" limitation: nothing can move
# while the printer keeps printing.
#
# The low level step generator does not have that limitation.  Every stepper
# reads its own trapezoid queue (trapq) and every MCU runs its own timed step
# queue.  The only real rule is: motion must be added to a stepper's trapq
# before the global step generation time reaches it.
#
# This module adds a BackgroundMotion object that:
#
#   * plans 1D trapezoid moves, including re-planning while already moving
#     (a filament sensor triggers in the middle of a "seek"),
#   * adds the plan to its own trapq in short time chunks from a hook that
#     runs right before every step generation pass (no matter who asked for
#     that pass), so a toolhead flush never has to wait for a long
#     background move,
#   * never calls toolhead.get_last_move_time(), dwell(), wait_moves() or
#     flush_step_generation(),
#   * can start "as soon as safe" or at an exact point of the G-Code stream
#     (toolhead lookahead timing callback - still no flush),
#   * can temporarily take over ("lease") any existing stepper: a parked
#     toolchanger extruder, an AFC lane stepper, a Happy Hare gear stepper.
#
# Two Klipper generations are supported with the same code:
#   * mainline (2025+): klippy/extras/motion_queuing.py exists
#   * older (Snapmaker U1 Klipper, Klipper <= v0.12): the toolhead owns step
#     generation through toolhead.step_generators

import math, logging, collections
import chelper

# The hook runs right before every step generation pass and gets the new
# step generation time, so motion only has to be committed a little past
# it.  Committed motion can not be taken back: a short horizon makes sensor
# stops fast.
CHUNK_TIME_MQ = 0.100    # commit horizon past step gen time (mainline)
CHUNK_TIME_TH = 0.100    # commit horizon past step gen time (older toolhead)
MIN_PIECE_TIME = 0.010   # pieces are not split shorter than this
START_MARGIN = 0.050     # margin past the last generated step time
MIN_START_DELAY = 0.150  # minimum lead time from "now" for a fresh start
HISTORY_TIME = 30.       # how long to remember committed pieces
MOTOR_OFF_TIMEOUT = 120.    # M84 waits this long for background motion
STOP_WAIT_TIME = 10.     # a stopped move has ended after this time
OWNER_WAIT_TIMEOUT = 20.    # longest wait of an owner for a leased stepper
DONE_CHECK_TIME = 0.050  # completion polling interval
# Toolhead internals used with Klipper without motion_queuing (U1)
OLD_TOOLHEAD_ATTRS = ('step_generators', 'last_flush_time',
                      'min_restart_time', 'kin_flush_delay',
                      'clear_history_time', 'note_mcu_movequeue_activity')
TOOLHEAD_ATTRS = ('lookahead', 'print_time')
EPS_T = 0.000000001
EPS_D = 0.000001

class error(Exception):
    pass

######################################################################
# 1D trapezoid planner
######################################################################

# A piece is motion with constant acceleration that does not cross zero
# velocity.  Velocities and accelerations are signed.
class Piece(object):
    __slots__ = ['t', 'dt', 'p0', 'v0', 'a']
    def __init__(self, dt, p0, v0, a, t=None):
        self.t = t
        self.dt = dt
        self.p0 = p0
        self.v0 = v0
        self.a = a
    def end_v(self):
        return self.v0 + self.a * self.dt
    def end_p(self):
        return self.p0 + (self.v0 + .5 * self.a * self.dt) * self.dt
    def pos_at(self, rel_t):
        rel_t = min(max(rel_t, 0.), self.dt)
        return self.p0 + (self.v0 + .5 * self.a * rel_t) * rel_t
    def vel_at(self, rel_t):
        rel_t = min(max(rel_t, 0.), self.dt)
        return self.v0 + self.a * rel_t
    def split(self, rel_t):
        rest = Piece(self.dt - rel_t, self.pos_at(rel_t), self.vel_at(rel_t),
                     self.a)
        self.dt = rel_t
        return rest
    def __repr__(self):
        return "Piece(t=%s dt=%.6f p0=%.4f v0=%.4f a=%.2f)" % (
            self.t, self.dt, self.p0, self.v0, self.a)

def _sign(v):
    if v > 0.:
        return 1.
    if v < 0.:
        return -1.
    return 0.

def plan_move(p0, v0, p1, vmax, accel, v_end=0.):
    """Plan motion from p0 (signed velocity v0) to p1.

    Arrives at p1 with speed v_end (>= 0, in the arrival direction).
    Handles starting while moving away from the target and overshoot (the
    target is closer than the stopping distance).  Returns Piece objects
    (start times unset).
    """
    if vmax <= 0. or accel <= 0.:
        raise error("Invalid velocity/acceleration for planning")
    pieces = []
    p, v = float(p0), float(v0)
    for _ in range(8):
        d = p1 - p
        if abs(d) < EPS_D and (abs(v) < EPS_D or v_end > 0.):
            break
        s = _sign(d)
        if s == 0.:
            s = -_sign(v)
        if v * s < 0.:
            # Moving away from the target - stop first
            t = abs(v) / accel
            pc = Piece(t, p, v, -_sign(v) * accel)
            pieces.append(pc)
            p, v = pc.end_p(), 0.
            continue
        u0 = abs(v)
        D = abs(d)
        ue = min(max(v_end, 0.), vmax)
        dstop = 0.
        if u0 > ue:
            dstop = (u0 * u0 - ue * ue) / (2. * accel)
        if dstop > D + EPS_D:
            if ue > 0.:
                # Can not slow to v_end in time - slow as much as possible
                uf = math.sqrt(max(0., u0 * u0 - 2. * accel * D))
                t = (u0 - uf) / accel
                pieces.append(Piece(t, p, s * u0, -s * accel))
                p, v = p1, s * uf
                break
            # Overshoot - stop and then reverse
            t = u0 / accel
            pc = Piece(t, p, s * u0, -s * accel)
            pieces.append(pc)
            p, v = pc.end_p(), 0.
            continue
        # Too short to get up to v_end: arrive as fast as possible
        ue = min(ue, math.sqrt(u0 * u0 + 2. * accel * D))
        # Trapezoid u0 -> up -> ue
        up2 = (2. * accel * D + u0 * u0 + ue * ue) * .5
        up = min(math.sqrt(max(up2, 0.)), vmax)
        if up >= u0:
            t1, a1 = (up - u0) / accel, accel
        else:
            t1, a1 = (u0 - up) / accel, -accel
        d1 = (u0 + up) * .5 * t1
        t3 = max(0., (up - ue) / accel)
        d3 = (up + ue) * .5 * t3
        d2 = max(0., D - d1 - d3)
        t2 = d2 / up if up > 0. else 0.
        cp = p
        for dt, v_s, a_s in ((t1, u0, a1), (t2, up, 0.), (t3, up, -accel)):
            if dt > EPS_T:
                pc = Piece(dt, cp, s * v_s, s * a_s)
                pieces.append(pc)
                cp = pc.end_p()
        p, v = p1, s * ue
        break
    return pieces

def plan_profile(p0, v0, segments, accel):
    """Plan a multi speed profile.

    segments: list of (target_pos, vmax).  Intermediate targets are passed
    through at the next segment's speed so a "fast then slow" seek never
    stops in the middle.
    """
    pieces = []
    p, v = p0, v0
    for i, (target, vmax) in enumerate(segments):
        v_end = 0.
        if i + 1 < len(segments):
            nxt_target, nxt_v = segments[i + 1]
            if _sign(nxt_target - target) == _sign(target - p):
                v_end = min(nxt_v, vmax)
        for pc in plan_move(p, v, target, vmax, accel, v_end):
            pc.p0 = p
            pieces.append(pc)
            p = pc.end_p()
            v = pc.end_v()
        p = target
    return pieces

######################################################################
# Klipper generation adapter
######################################################################

class MotionBackend(object):
    def __init__(self, config):
        self.printer = printer = config.get_printer()
        self.reactor = printer.get_reactor()
        self._toolhead = None
        # Mainline Klipper has a motion_queuing module; older builds (such
        # as the Snapmaker U1) do not, and load_object returns None
        self.mq = printer.load_object(config, 'motion_queuing', None)
        self.mcu = printer.lookup_object('mcu')
        ffi_main, ffi_lib = chelper.get_ffi()
        self.ffi_main = ffi_main
        self.ffi_lib = ffi_lib
        self._trapq_append = ffi_lib.trapq_append
        nargs = len(ffi_main.typeof(ffi_lib.trapq_append).args)
        self.trapq_has_line = (nargs >= 15)
        self._finalize = ffi_lib.trapq_finalize_moves
        cart_args = ffi_main.typeof(ffi_lib.cartesian_stepper_alloc).args
        self.cartesian_new_api = (len(cart_args) >= 3)
        self.is_mainline = self.mq is not None
        self.chunk_time = CHUNK_TIME_MQ if self.is_mainline else CHUNK_TIME_TH
        self.pending_hooks = []
        printer.register_event_handler("klippy:connect", self._connect)
    @property
    def toolhead(self):
        if self._toolhead is None:
            self._toolhead = self.printer.lookup_object('toolhead')
        return self._toolhead
    def _connect(self):
        # Fail at startup, not with a step error in the middle of a print
        want = TOOLHEAD_ATTRS
        if not self.is_mainline:
            want = OLD_TOOLHEAD_ATTRS + want
        missing = [n for n in want if not hasattr(self.toolhead, n)]
        if missing:
            raise self.printer.config_error(
                "parallel_motion: this Klipper version is not supported,"
                " the toolhead has no %s" % (", ".join(missing),))
        for cb in self.pending_hooks:
            # Must run before any other step generator in the same pass
            self.toolhead.step_generators.insert(0, cb)
        self.pending_hooks = []
    # Trapq helpers
    def allocate_trapq(self):
        if self.is_mainline:
            return self.mq.allocate_trapq()
        return self.ffi_main.gc(self.ffi_lib.trapq_alloc(),
                                self.ffi_lib.trapq_free)
    def trapq_append(self, tq, t, accel_t, cruise_t, decel_t, px, py, pz,
                     rx, ry, rz, start_v, cruise_v, accel):
        if self.trapq_has_line:
            self._trapq_append(tq, t, accel_t, cruise_t, decel_t, px, py, pz,
                               rx, ry, rz, start_v, cruise_v, accel,
                               0xFFFFFFFF)
        else:
            self._trapq_append(tq, t, accel_t, cruise_t, decel_t, px, py, pz,
                               rx, ry, rz, start_v, cruise_v, accel)
    def finalize_trapq(self, tq, free_time):
        if self.is_mainline:
            return # motion_queuing finalizes every trapq it allocated
        clear = self.toolhead.clear_history_time
        if self.mcu.is_fileoutput():
            clear = free_time - HISTORY_TIME
        self._finalize(tq, free_time, clear)
    def alloc_cartesian_sk(self):
        if self.cartesian_new_api:
            sk = self.ffi_lib.cartesian_stepper_alloc(1., 0., 0.)
        else:
            sk = self.ffi_lib.cartesian_stepper_alloc(b'x')
        return self.ffi_main.gc(sk, self.ffi_lib.free)
    # Timing
    def kin_flush_delay(self):
        if self.is_mainline:
            return self.mq.get_kin_flush_delay()
        return self.toolhead.kin_flush_delay
    def last_step_gen_time(self):
        if self.is_mainline:
            return self.mq.last_step_gen_time
        th = self.toolhead
        return max(th.min_restart_time, th.last_flush_time)
    def est_print_time(self, eventtime=None):
        if eventtime is None:
            eventtime = self.reactor.monotonic()
        return self.mcu.estimated_print_time(eventtime)
    def safe_start_time(self):
        return max(self.est_print_time() + MIN_START_DELAY,
                   self.last_step_gen_time() + self.kin_flush_delay()
                   + START_MARGIN)
    def note_activity(self, mq_time):
        if self.is_mainline:
            self.mq.note_mcu_movequeue_activity(mq_time)
        else:
            self.toolhead.note_mcu_movequeue_activity(mq_time)
    def register_hook(self, callback):
        # callback(step_gen_time) runs before every step generation pass
        if self.is_mainline:
            def flush_cb(flush_time, step_gen_time):
                callback(step_gen_time)
            self.mq.register_flush_callback(flush_cb, can_add_trapq=True)
        else:
            # The toolhead does not exist yet - install at klippy:connect
            self.pending_hooks.append(callback)

######################################################################
# Motion requests
######################################################################

class MotionRequest(object):
    def __init__(self, kind, target=None, speed=None, accel=None,
                 seek_speed=None, seek_window=0., sensor=None,
                 trigger_state=True, trigger_offset=0., not_before=0.,
                 wait_lookahead=False, relative=False, label=None,
                 max_overshoot=0.):
        self.kind = kind                # 'move' or 'seek'
        self.target = target
        self.speed = speed
        self.accel = accel
        self.seek_speed = seek_speed
        self.seek_window = seek_window
        self.sensor = sensor
        self.trigger_state = trigger_state
        self.trigger_offset = trigger_offset
        self.not_before = not_before
        self.wait_lookahead = wait_lookahead
        self.relative = relative
        self.label = label
        # Seek: how far the motor may run past the sensor in the slow
        # window, also while step generation runs far ahead (0 = no limit)
        self.max_overshoot = max_overshoot or 0.
        self.window_start = None
        self.seek_dir = 1.
        self.holds = 0
        self.early = None       # sensor reached before the slow window (mm)
        self.started = False
        self.start_time = None
        self.start_pos = None
        self.triggered = False
        self.trigger_time = None
        self.trigger_pos = None
        self.result_override = None
        self.done = False
        self.result = None
        self.end_pos = None
        self.callbacks = []
    def add_callback(self, cb):
        if self.done:
            cb(self)
        else:
            self.callbacks.append(cb)
    def finish(self, result, end_pos):
        if self.done:
            return
        self.done = True
        self.result = result
        self.end_pos = end_pos
        cbs, self.callbacks = self.callbacks, []
        for cb in cbs:
            try:
                cb(self)
            except Exception:
                logging.exception("parallel_motion: request callback error")
    def wait(self, reactor, timeout=None, can_pause=True):
        if not can_pause:
            return self.done
        eventtime = reactor.monotonic()
        end = None if timeout is None else eventtime + timeout
        while not self.done:
            if end is not None and eventtime > end:
                return False
            eventtime = reactor.pause(eventtime + DONE_CHECK_TIME)
        return True

######################################################################
# Background motion object
######################################################################

class BackgroundMotion(object):
    """No-flush 1D motion generator that owns one trapq."""
    def __init__(self, pm, name, start_pos=0.):
        self.pm = pm
        self.printer = pm.printer
        self.reactor = pm.reactor
        self.backend = pm.backend
        self.name = name
        self.trapq = self.backend.allocate_trapq()
        self.can_pause = not self.backend.mcu.is_fileoutput()
        # Steppers that read our trapq (old toolhead generation only)
        self.steppers = []
        # Committed state (end of what is in the trapq)
        self.end_time = 0.
        self.end_pos = float(start_pos)
        self.end_v = 0.
        # Planned but not yet committed
        self.pending = collections.deque()
        self.next_piece_time = None
        self.history = collections.deque()
        # Requests
        self.queue = collections.deque()
        self.active = None
        self.last_result = None
        self.enabled = True
        self.lock_reason = None
        self.stats_moves = 0
        self.stats_retargets = 0
        self.stats_holds = 0
        self.fell_behind = 0
        # A seek stopped and waits until the motor has caught up with the
        # step generation (see _limit_seek)
        self.seek_hold = False
        self.position_callbacks = []
        self.done_timer = self.reactor.register_timer(self._done_check)
        pm.register_mover(self)
    # Stepper attachment
    def attach_stepper(self, stepper):
        stepper.set_trapq(self.trapq)
        if stepper not in self.steppers:
            self.steppers.append(stepper)
    def detach_stepper(self, stepper):
        if stepper in self.steppers:
            self.steppers.remove(stepper)
    # Status helpers
    def is_busy(self):
        return (self.active is not None or bool(self.queue)
                or bool(self.pending))
    def is_moving(self, eventtime=None):
        return (self.is_busy()
                or self.backend.est_print_time(eventtime) < self.end_time)
    def all_steps_generated(self):
        return (not self.is_busy() and self.backend.last_step_gen_time()
                >= self.end_time + self.backend.kin_flush_delay())
    def set_lock(self, reason):
        self.lock_reason = reason
    def check_available(self):
        if self.lock_reason:
            raise self.printer.command_error(
                "%s: background motion unavailable (%s)"
                % (self.name, self.lock_reason))
    # Position tracking
    def get_commanded_end(self):
        if self.pending:
            return self.pending[-1].end_p()
        return self.end_pos
    def get_position(self, print_time=None):
        if print_time is None:
            print_time = self.backend.est_print_time()
        if print_time >= self.end_time:
            return self.end_pos
        for pc in reversed(self.history):
            if pc.t <= print_time:
                return pc.pos_at(print_time - pc.t)
        if self.history:
            return self.history[0].p0
        return self.end_pos
    def get_velocity(self, print_time=None):
        if print_time is None:
            print_time = self.backend.est_print_time()
        if print_time >= self.end_time:
            return 0.
        for pc in reversed(self.history):
            if pc.t <= print_time:
                return pc.vel_at(print_time - pc.t)
        return 0.
    def set_position(self, pos):
        if self.is_busy():
            raise self.printer.command_error(
                "%s: can not set position while moving" % (self.name,))
        self.end_pos = float(pos)
        self.end_v = 0.
        self.history.clear()
        for s in self.steppers:
            s.set_position((self.end_pos, 0., 0.))
    def note_external_motion(self, end_time, end_pos):
        # Motion added to our trapq by someone else (virtual gcode axis)
        self.end_time = max(self.end_time, end_time)
        self.end_pos = end_pos
        self.end_v = 0.
        self.expire_history()
    def expire_history(self):
        expire = self.end_time - HISTORY_TIME
        while len(self.history) > 2 and \
              self.history[0].t + self.history[0].dt < expire:
            self.history.popleft()
    # Request submission
    def submit(self, req):
        if not self.enabled:
            raise self.printer.command_error("%s: disabled" % (self.name,))
        self.check_available()
        self.queue.append(req)
        if not req.wait_lookahead:
            self._try_start_next()
        return req
    def release_lookahead(self, req, print_time):
        # Called from a toolhead lookahead timing callback - must not pause
        req.not_before = max(req.not_before, print_time)
        req.wait_lookahead = False
        self._try_start_next()
        self.reactor.update_timer(self.done_timer, self.reactor.NOW)
    def _try_start_next(self):
        while self.active is None and self.queue:
            req = self.queue[0]
            if req.wait_lookahead:
                return
            self.queue.popleft()
            self._start_request(req)
    def _start_request(self, req):
        self.active = req
        req.started = True
        p0 = self.get_commanded_end()
        target = req.target
        if req.relative:
            target = p0 + req.target
            req.target = target
        req.start_pos = p0
        s = _sign(target - p0) or 1.
        seek_speed = req.seek_speed or req.speed
        if req.kind == 'move':
            segments = [(target, req.speed)]
        elif req.kind == 'seek':
            window = min(abs(req.seek_window), abs(target - p0))
            mid = target - s * window
            req.seek_dir = s
            if window > EPS_D and abs(mid - p0) > EPS_D:
                segments = [(mid, req.speed), (target, seek_speed)]
                req.window_start = mid
            else:
                segments = [(target, seek_speed)]
                req.window_start = p0
            if req.sensor is not None and \
               req.sensor.get_state() == req.trigger_state:
                # Already in the trigger state before moving
                req.triggered = True
                req.trigger_time = self.backend.est_print_time()
                req.trigger_pos = p0
                segments = []
                if abs(req.trigger_offset) > EPS_D:
                    segments = [(p0 + s * req.trigger_offset, seek_speed)]
            elif req.sensor is not None:
                req.sensor.add_listener(self._sensor_event)
        else:
            raise error("Unknown request kind %s" % (req.kind,))
        pieces = plan_profile(p0, 0., segments, req.accel) if segments else []
        if not pieces:
            self.active = None
            self._finish_req(req, 'triggered' if req.triggered else 'ok')
            self._try_start_next()
            return
        self.pending.extend(pieces)
        safe = self.backend.safe_start_time()
        start = max(self.end_time, req.not_before, safe)
        self.next_piece_time = start
        req.start_time = start
        self.stats_moves += 1
        if start <= safe + self.backend.chunk_time or \
           start <= self.end_time:
            self._commit_until(start + self.backend.chunk_time)
        # else: a delayed start, on_step_gen() commits it in time
        self.backend.note_activity(max(self.end_time, start))
        self.reactor.update_timer(self.done_timer, self.reactor.NOW)
    def _finish_req(self, req, result):
        if req.sensor is not None:
            req.sensor.remove_listener(self._sensor_event)
        self.last_result = result
        req.finish(result, self.end_pos)
    # Commit pending pieces to the trapq
    def _commit_until(self, t_limit):
        appended = False
        while self.pending and self.end_time < t_limit:
            pc = self.pending[0]
            start = self.next_piece_time
            if start is None:
                start = self.end_time
            if start >= t_limit:
                break   # delayed start: can still be stopped until then
            left = t_limit - start
            if pc.dt > left + MIN_PIECE_TIME:
                # Split at the limit: never commit further than needed
                rest = pc.split(max(left, MIN_PIECE_TIME))
                self.pending[0] = rest
            else:
                self.pending.popleft()
            pc.p0 = self.end_pos     # exact continuity
            pc.t = start
            direction = _sign(pc.v0) or _sign(pc.a)
            if direction == 0.:
                self.end_time = start + pc.dt
                self.next_piece_time = self.end_time
                continue
            self.backend.trapq_append(self.trapq, start, pc.dt, 0., 0.,
                                      pc.p0, 0., 0., direction, 0., 0.,
                                      abs(pc.v0), 0., pc.a * direction)
            self.history.append(pc)
            self.end_time = start + pc.dt
            self.end_pos = pc.end_p()
            self.end_v = pc.end_v()
            self.next_piece_time = self.end_time
            appended = True
        if not self.pending:
            self.next_piece_time = None
            if abs(self.end_v) < 0.0001:
                self.end_v = 0.
        self.expire_history()
        if appended:
            for cb in self.position_callbacks:
                cb(self.end_pos)
        return appended
    def on_step_gen(self, step_gen_time):
        # Called right before every step generation pass (must not pause).
        # It runs before every pass, whoever asked for it, and gets the new
        # step generation time.  So committing up to step_gen_time plus
        # kin_flush_delay before the steps are generated is always in time.
        if self.pending:
            kfd = self.backend.kin_flush_delay()
            if self.end_time < step_gen_time and abs(self.end_v) > EPS_D:
                # Step generation jumped further than the commit horizon
                # since the last pass.  Nothing was generated past
                # end_time yet, so the motion goes on from there.
                self.fell_behind += 1
                logging.debug("%s: step generation jumped past committed"
                              " motion (end=%.6f sg=%.6f)", self.name,
                              self.end_time, step_gen_time)
            elif self.end_time < step_gen_time and \
                 (self.next_piece_time or 0.) < step_gen_time + kfd:
                # Stopped and about to resume - re-base to a safe time
                self.next_piece_time = step_gen_time + kfd + START_MARGIN
            need = step_gen_time + kfd + self.backend.chunk_time
            if self.end_time < need:
                self._limit_seek(need)
                if self._commit_until(need):
                    self.backend.note_activity(self.end_time)
        elif not self.can_pause and self.active is not None:
            # Batch mode: timers do not follow the print time, start the
            # next queued request from here
            if self.queue:
                req = self.queue[0]
                req.not_before = max(
                    req.not_before, step_gen_time + START_MARGIN
                    + self.backend.kin_flush_delay())
            self._done_check(self.reactor.monotonic())
    # Seeks with a lead: step generation can run seconds ahead of the motor
    # (older toolhead while printing, G4 dwells, long moves).  Everything
    # committed until then can not be stopped by the sensor any more.  In
    # the slow window of a seek, motion is only committed while it ends
    # less than max_overshoot ahead of the real motor position.  Otherwise
    # the motor stops and waits until it has caught up.
    def _planned_pos_at(self, t):
        p = self.end_pos
        pt = self.next_piece_time
        if pt is None:
            pt = self.end_time
        for pc in self.pending:
            if t <= pt:
                return p
            if t < pt + pc.dt:
                return p + pc.pos_at(t - pt) - pc.p0
            p += pc.end_p() - pc.p0
            pt += pc.dt
        return p
    def _seek_limit(self):
        req = self.active
        if req is None or req.kind != 'seek' or not req.max_overshoot or \
           req.triggered or req.result_override is not None or \
           req.window_start is None or not self.can_pause:
            return None
        return req
    def _limit_seek(self, need):
        req = self._seek_limit()
        if req is None or self.seek_hold:
            return
        s = req.seek_dir
        p_need = self._planned_pos_at(need)
        if s * (p_need - req.window_start) <= 0.:
            return      # still before the slow window
        # The sensor is expected in the window: measure from its start
        # while the motor has not reached it yet
        real = self.get_position(self.backend.est_print_time())
        base = max(s * real, s * req.window_start)
        if s * p_need - base <= req.max_overshoot:
            return
        # Stop now, continue when the motor has caught up (_try_resume)
        self.pending.clear()
        v0 = self.end_v
        if abs(v0) > EPS_D:
            self.pending.append(Piece(abs(v0) / req.accel, self.end_pos, v0,
                                      -_sign(v0) * req.accel))
            self.next_piece_time = self.end_time
        else:
            self.next_piece_time = None
        self.seek_hold = True
        self.stats_holds += 1
        req.holds += 1
    def _try_resume(self, eventtime):
        req = self._seek_limit()
        if req is None:
            self.seek_hold = False
            return
        if self.pending:
            return      # still braking
        est = self.backend.est_print_time(eventtime)
        s = req.seek_dir
        base = max(s * self.get_position(est), s * req.window_start)
        if s * self.end_pos - base > .5 * req.max_overshoot:
            return
        self.seek_hold = False
        pieces = plan_move(self.end_pos, 0., req.target,
                           req.seek_speed or req.speed, req.accel)
        if not pieces:
            return      # at the end of the seek: _done_check finishes it
        p = self.end_pos
        for pc in pieces:
            pc.p0 = p
            p = pc.end_p()
        self.pending.extend(pieces)
        start = max(self.end_time, self.backend.safe_start_time())
        self.next_piece_time = start
        self._commit_until(start + self.backend.chunk_time)
        self.backend.note_activity(max(self.end_time, start))
    def generate_steps(self, step_gen_time):
        # Older toolhead generation: generate steps for attached steppers
        for s in self.steppers:
            s.generate_steps(step_gen_time)
        self.backend.finalize_trapq(
            self.trapq, step_gen_time - self.backend.kin_flush_delay())
    # Sensor handling
    def _sensor_event(self, eventtime, state):
        req = self.active
        if req is None or req.kind != 'seek' or req.triggered or \
           req.result_override is not None:
            return
        if state != req.trigger_state:
            return
        trig_time = self.backend.est_print_time(eventtime)
        if req.start_time is not None:
            trig_time = max(trig_time, req.start_time)
        trig_time = min(trig_time, max(self.end_time, req.start_time or 0.))
        req.triggered = True
        req.trigger_time = trig_time
        req.trigger_pos = self.get_position(trig_time)
        s = _sign(req.target - req.start_pos) or 1.
        if req.window_start is not None:
            early = s * (req.window_start - req.trigger_pos)
            if early > 1.:
                self._warn_early(req, early, trig_time)
        new_target = req.trigger_pos + s * req.trigger_offset
        self.retarget(new_target, req.seek_speed or req.speed, req.accel)
        if req.sensor is not None:
            req.sensor.remove_listener(self._sensor_event)
    def _warn_early(self, req, early, trig_time):
        # The sensor was reached at full speed: the committed motion runs on
        speed = abs(self.get_velocity(trig_time))
        run_on = req.seek_dir * (self.end_pos - req.trigger_pos)
        if req.accel:
            run_on += self.end_v * self.end_v / (2. * req.accel)
        req.early = early
        msg = ("%s: sensor reached %.1f mm before the slow seek window, at"
               " %.0f mm/s. The motor runs on for up to %.0f mm. Check the"
               " distance to the sensor or use a longer seek_window."
               % (self.name, early, speed, max(run_on, 0.)))
        logging.warning("parallel_motion: %s", msg)
        gcode = self.printer.lookup_object('gcode', None)
        if gcode is not None:
            gcode.respond_info(msg)
    def retarget(self, new_target, speed, accel):
        # Drop uncommitted motion and re-plan from the committed end state
        self.stats_retargets += 1
        self.seek_hold = False
        self.pending.clear()
        p0, v0 = self.end_pos, self.end_v
        pieces = plan_move(p0, v0, new_target, speed, accel)
        if not pieces:
            self.next_piece_time = None
            self.reactor.update_timer(self.done_timer, self.reactor.NOW)
            return
        if abs(v0) > EPS_D:
            self.next_piece_time = self.end_time
        else:
            self.next_piece_time = max(self.end_time,
                                       self.backend.safe_start_time())
        p = p0
        for pc in pieces:
            pc.p0 = p
            p = pc.end_p()
        self.pending.extend(pieces)
        if abs(v0) <= EPS_D:
            self._commit_until(self.next_piece_time + self.backend.chunk_time)
        self.backend.note_activity(max(self.end_time,
                                       self.next_piece_time or 0.))
        self.reactor.update_timer(self.done_timer, self.reactor.NOW)
    def stop(self, accel=None, clear_queue=True):
        if clear_queue:
            q = list(self.queue)
            self.queue.clear()
            for req in q:
                req.finish('cancelled', self.get_commanded_end())
        if not self.pending and self.active is None:
            return
        if accel is None:
            accel = 1000.
            if self.active is not None and self.active.accel:
                accel = self.active.accel
        self.pending.clear()
        self.seek_hold = False
        v0 = self.end_v
        if abs(v0) > EPS_D:
            pc = Piece(abs(v0) / accel, self.end_pos, v0, -_sign(v0) * accel)
            self.pending.append(pc)
            self.next_piece_time = self.end_time
        else:
            self.next_piece_time = None
        if self.active is not None:
            self.active.result_override = 'stopped'
        self.reactor.update_timer(self.done_timer, self.reactor.NOW)
    # Completion detection
    def _done_check(self, eventtime):
        req = self.active
        if req is None:
            if self.queue and not self.queue[0].wait_lookahead:
                self._try_start_next()
                return eventtime + DONE_CHECK_TIME
            return self.reactor.NEVER
        if self.seek_hold:
            self._try_resume(eventtime)
            if self.seek_hold and not self.pending:
                return eventtime + DONE_CHECK_TIME
        if self.pending:
            # Keep motion flowing even if nothing else requests flushes
            self.backend.note_activity(max(self.end_time,
                                           self.next_piece_time or 0.))
            return eventtime + DONE_CHECK_TIME
        est = self.backend.est_print_time(eventtime)
        if est < self.end_time and self.can_pause:
            return eventtime + min(DONE_CHECK_TIME,
                                   max(0.005, self.end_time - est))
        self.active = None
        result = req.result_override
        if result is None:
            if req.kind == 'seek':
                result = 'triggered' if req.triggered else 'not_triggered'
            else:
                result = 'ok'
        self._finish_req(req, result)
        self._try_start_next()
        if self.active is not None or self.queue:
            return eventtime + DONE_CHECK_TIME
        return self.reactor.NEVER
    def wait_idle(self, timeout=None, steps_generated=False):
        if not self.can_pause:
            # Batch/file output mode: let the flush logic run the motion
            if self.is_busy():
                self.backend.note_activity(self.end_time)
            return True
        eventtime = self.reactor.monotonic()
        end = None if timeout is None else eventtime + timeout
        while self.is_moving(eventtime) or (
                steps_generated and not self.all_steps_generated()):
            if end is not None and eventtime > end:
                return False
            if steps_generated and not self.is_moving(eventtime):
                # Nudge the flush timer so remaining steps get generated
                self.backend.note_activity(self.end_time
                                           + self.backend.kin_flush_delay())
            eventtime = self.reactor.pause(eventtime + DONE_CHECK_TIME)
        return True
    def shutdown(self):
        self.pending.clear()
        self.seek_hold = False
        reqs = list(self.queue)
        if self.active is not None:
            reqs.insert(0, self.active)
        self.queue.clear()
        self.active = None
        self.enabled = False
        for req in reqs:
            # Nobody may wait for a move that never ends
            self._finish_req(req, 'cancelled')
    def get_status(self, eventtime):
        est = self.backend.est_print_time(eventtime)
        return {
            'position': round(self.get_position(est), 4),
            'velocity': round(self.get_velocity(est), 4),
            'target': round(self.get_commanded_end(), 4),
            'busy': self.is_busy() or est < self.end_time,
            'queued': len(self.queue),
            'last_result': self.last_result,
            'locked': self.lock_reason or "",
            'moves': self.stats_moves,
            'retargets': self.stats_retargets,
            'seek_holds': self.stats_holds,
        }

######################################################################
# Stepper lease (temporarily drive an existing stepper)
######################################################################

# MCU_stepper methods that move a stepper to another queue or coordinate
# system.  They must not run while the stepper is leased.
GUARDED_METHODS = ('set_stepper_kinematics', 'set_trapq', 'set_position',
                   'set_rotation_distance', 'set_dir_inverted')

class StepperLease(object):
    """Borrow an existing stepper (parked extruder, AFC/HH lane stepper).

    While leased the stepper reads a private trapq through a private
    cartesian kinematic, so any motion we add can never collide with its
    owner's motion queue.  On release the owner's kinematic, trapq and
    coordinate system are restored; the physical motor position (MCU step
    count) is kept, exactly like force_move/multiACE do.

    The owner does not know about the lease.  If it starts using the
    stepper (AFC loads a lane that is being staged, an extruder is synced to
    another motion queue, ...) its first call to one of GUARDED_METHODS
    stops the background operation and waits only for the motion that is
    already committed (OWNER_WAIT_TIMEOUT at most).  The operation fails
    and its lane ends in the error state.  Until it has ended (no holder
    left) acquire() refuses the stepper, also after a forced take-back, so
    a cancelled operation never moves it again.  This is a safety net: the
    framework hooks in parallel_compat wait for us before the framework
    starts.  Not every owner swaps the kinematics before it reads a print
    time (AFC's drip_move reads it first), so the wait has to be short.
    For AFC, parallel_compat also makes do_homing_move and _move wait.
    """
    def __init__(self, pm, stepper, name=None):
        self.pm = pm
        self.printer = pm.printer
        self.stepper = stepper
        self.name = name or stepper.get_name()
        self.mover = BackgroundMotion(pm, "lease %s" % (self.name,))
        self.sk = pm.backend.alloc_cartesian_sk()
        self.active = False
        self.saved_sk = None
        self.saved_tq = None
        self.saved_pos = 0.
        self.total_moved = 0.
        self.owner_waits = 0
        self.guard_timeout = 300.
        # Callables that return True while a multi step background
        # operation still needs the stepper (even between two leases)
        self.holders = []
        self.in_call = False
        # Set while the owner has taken the stepper back and the operation
        # that used it still runs: acquire() refuses then
        self.taken_back = None
        self.free_timer = None
        self._orig = {}
        self._install_guard()
        pm.avoid_enable_stall(stepper)
    # Owner guard
    def _install_guard(self):
        st = self.stepper
        for name in GUARDED_METHODS:
            orig = getattr(st, name, None)
            if orig is None:
                continue
            self._orig[name] = orig
            setattr(st, name, self._make_guard(name, orig))
    def _make_guard(self, name, orig):
        def guarded(*args, **kwargs):
            if not self.in_call and self.is_held():
                self._wait_for_owner(name)
            return orig(*args, **kwargs)
        return guarded
    def _call(self, name, *args):
        # MCU_stepper.set_stepper_kinematics() calls self.set_trapq(): our
        # own calls must not end up in the guard, they would wait for
        # themselves.  None of these methods pauses.
        self.in_call = True
        try:
            return self._orig[name](*args)
        finally:
            self.in_call = False
    def is_held(self):
        if self.active:
            return True
        for cb in self.holders:
            if cb():
                return True
        return False
    def _wait_for_owner(self, name):
        if not self.mover.can_pause or self.printer.is_shutdown():
            return
        self.owner_waits += 1
        logging.warning("parallel_motion: %s of %s: stopping its background"
                        " motion", name, self.name)
        # Stop the job: no new motion, the lane manager cancels the
        # operation that holds the stepper
        self.block_until_free("%s needs the stepper" % (name,))
        self.printer.send_event("parallel_motion:owner_takeover", self)
        self.mover.stop()
        reactor = self.pm.reactor
        eventtime = reactor.monotonic()
        end = eventtime + OWNER_WAIT_TIMEOUT
        while self.is_held():
            if self.printer.is_shutdown():
                return
            if eventtime > end:
                # Never raise: the owner may be in the middle of a tool
                # change.  Take the stepper back by force.  The block stays
                # until the operation has ended.
                logging.error("parallel_motion: %s: background job did"
                              " not stop, %s takes the stepper",
                              self.name, name)
                self.release(force=True)
                return
            if self.active and not self.mover.is_busy() and \
               self.mover.all_steps_generated() and \
               not any([cb() for cb in self.holders]):
                self.release(wait=False)
            eventtime = reactor.pause(eventtime + DONE_CHECK_TIME)
        self._check_free(reactor.monotonic())
    def block_until_free(self, reason):
        """No new motion and no acquire() until every holder is False."""
        self.taken_back = reason
        self.mover.set_lock(reason)
        if self.free_timer is None:
            reactor = self.pm.reactor
            self.free_timer = reactor.register_timer(
                self._check_free, reactor.monotonic() + DONE_CHECK_TIME)
    def _check_free(self, eventtime):
        reactor = self.pm.reactor
        if self.taken_back is not None and \
           any([cb() for cb in self.holders]):
            return eventtime + DONE_CHECK_TIME
        if self.taken_back is not None and \
           self.mover.lock_reason == self.taken_back:
            self.mover.set_lock(None)
        self.taken_back = None
        if self.free_timer is not None:
            reactor.unregister_timer(self.free_timer)
            self.free_timer = None
        return reactor.NEVER
    def acquire(self):
        if self.taken_back is not None:
            # The owner took the stepper back from a job that still runs
            raise self.printer.command_error(
                "%s: taken back by its owner (%s)"
                % (self.name, self.taken_back))
        if self.active:
            return self.mover
        st = self.stepper
        for ms in self.pm.manual_steppers.values():
            # MANUAL_STEPPER is moving this motor right now
            if st in ms.get_steppers():
                ms.wait_release()
        self.saved_pos = st.get_commanded_position()
        self.saved_sk = self._call('set_stepper_kinematics', self.sk)
        self.saved_tq = self._call('set_trapq', self.mover.trapq)
        self.mover.end_pos = 0.
        self.mover.end_v = 0.
        self.mover.history.clear()
        self._call('set_position', (0., 0., 0.))
        self.mover.steppers = [st]
        self.active = True
        self.pm.note_lease(self, True)
        return self.mover
    def release(self, wait=True, stop=False, timeout=30., force=False):
        if not self.active:
            return True
        if (stop or force) and self.mover.is_busy():
            self.mover.stop()
        if force:
            # Give the stepper back even if motion is still committed: its
            # steps are not generated any more, the position is lost
            if not self.mover.all_steps_generated():
                logging.error("parallel_motion: %s taken back with"
                              " background motion left", self.name)
            self.mover.pending.clear()
            self.mover.seek_hold = False
        elif wait:
            if not self.mover.wait_idle(timeout, steps_generated=True):
                raise self.printer.command_error(
                    "%s: timeout waiting for background motion" % self.name)
            if not self.active:
                return True     # released by someone else while we waited
        elif not self.mover.all_steps_generated():
            return False
        st = self.stepper
        moved = st.get_commanded_position()
        self.total_moved += moved
        self._call('set_trapq', self.saved_tq)
        self._call('set_stepper_kinematics', self.saved_sk)
        self._call('set_position', (self.saved_pos, 0., 0.))
        self.mover.steppers = []
        self.active = False
        self.pm.note_lease(self, False)
        return True

######################################################################
# Lookahead scheduling helpers
######################################################################

def lookahead_schedule(printer, callback):
    """Call callback(print_time) when the toolhead's G-Code stream reaches
    the current point, WITHOUT flushing the lookahead queue."""
    toolhead = printer.lookup_object('toolhead')
    last_move = toolhead.lookahead.get_last()
    if last_move is not None:
        last_move.timing_callbacks.append(callback)
        return
    # Lookahead empty - everything is already in the trapq
    callback(toolhead.print_time)

def submit_request(pm, mover, req, at_lookahead=False, delay=0.):
    """Queue a request now or at the current point of the G-Code stream."""
    if delay:
        req.not_before = pm.backend.safe_start_time() + delay
    if not at_lookahead:
        return mover.submit(req)
    req.wait_lookahead = True
    mover.submit(req)
    def cb(print_time):
        mover.release_lookahead(req, print_time + delay)
    lookahead_schedule(pm.printer, cb)
    return req

######################################################################
# Global object
######################################################################

class PrinterParallelMotion(object):
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.backend = MotionBackend(config)
        self.movers = []
        self.leases = {}
        self.lease_by_stepper = {}
        self.manual_steppers = {}   # name -> ManualStepperBG
        self.is_ready = False
        self.quiet_steppers = []    # see avoid_enable_stall()
        self.printer.register_event_handler("klippy:ready",
                                            self._handle_ready)
        self.backend.register_hook(self._step_gen_hook)
        self.printer.register_event_handler("klippy:shutdown",
                                            self._handle_shutdown)
        self.printer.register_event_handler("klippy:connect",
                                            self._handle_connect)
        gcode = self.printer.lookup_object('gcode')
        gcode.register_command("BG_EXTRUDER_MOVE",
                               self.cmd_BG_EXTRUDER_MOVE,
                               desc=self.cmd_BG_EXTRUDER_MOVE_help)
        gcode.register_command("PARALLEL_MOTION_STATUS",
                               self.cmd_PARALLEL_MOTION_STATUS,
                               desc=self.cmd_PARALLEL_MOTION_STATUS_help)
        self._orig_set_extruder = None
        self._picking = None    # extruder that cmd_SWITCH_EXTRUDER picks
        self.busy_checks = []
    def register_mover(self, mover):
        self.movers.append(mover)
    # The TMC driver code of Klipper stops the print head when a motor is
    # switched on for the first time (toolhead.wait_moves()), to measure
    # the phase of the driver.  Only endstop_phase and angle sensors use that
    # value, so motors that move in the background do without it.
    def avoid_enable_stall(self, stepper):
        if self.is_ready:
            self._skip_phase_query(stepper)
        else:
            self.quiet_steppers.append(stepper)
    def _handle_ready(self):
        self.is_ready = True
        steppers, self.quiet_steppers = self.quiet_steppers, []
        for s in steppers:
            self._skip_phase_query(s)
    def _skip_phase_query(self, stepper):
        se = self.printer.lookup_object('stepper_enable', None)
        line = getattr(se, 'enable_lines', {}).get(stepper.get_name())
        for cb in getattr(line, 'callbacks', ()):
            # TMCCommandHelper registers one of its methods there
            tmc = getattr(cb, '__self__', None)
            checks = getattr(tmc, 'echeck_helper', None)
            if checks is None or not hasattr(tmc, 'mcu_phase_offset') or \
               getattr(checks, 'parallel_quiet', False):
                continue
            checks.parallel_quiet = True
            checks.start_checks = self._quiet_start_checks(
                tmc, checks.start_checks)
    def _quiet_start_checks(self, tmc, orig):
        def start_checks():
            orig()
            if tmc.mcu_phase_offset is None:
                tmc.mcu_phase_offset = 0
            return False    # True (driver was reset) asks for a new query
        return start_checks
    def _step_gen_hook(self, step_gen_time):
        for m in self.movers:
            m.on_step_gen(step_gen_time)
        if not self.backend.is_mainline:
            for m in self.movers:
                m.generate_steps(step_gen_time)
    def _handle_shutdown(self):
        for m in self.movers:
            m.shutdown()
    # Stepper lookup and leasing
    def lookup_stepper(self, name):
        fm = self.printer.lookup_object('force_move', None)
        if fm is not None and name in getattr(fm, 'steppers', {}):
            return fm.steppers[name]
        # Extruders are registered under their section name
        obj = self.printer.lookup_object(name, None)
        es = getattr(obj, 'extruder_stepper', None)
        if es is not None and hasattr(es, 'stepper'):
            return es.stepper
        raise self.printer.config_error("Unknown stepper '%s'" % (name,))
    def get_lease(self, stepper_name):
        lease = self.leases.get(stepper_name)
        if lease is None:
            stepper = self.lookup_stepper(stepper_name)
            lease = self.lease_for_stepper(stepper, stepper_name)
            self.leases[stepper_name] = lease
        return lease
    def find_lease(self, stepper):
        for lease in self.leases.values():
            if lease.stepper is stepper:
                return lease
        return None
    def lease_for_stepper(self, stepper, name):
        # One lease per physical stepper, whatever name it was asked by
        return self.find_lease(stepper) or StepperLease(self, stepper, name)
    def note_lease(self, lease, active):
        if active:
            self.lease_by_stepper[id(lease.stepper)] = lease
        else:
            self.lease_by_stepper.pop(id(lease.stepper), None)
    def find_active_lease(self, stepper):
        return self.lease_by_stepper.get(id(stepper))
    def register_busy_check(self, cb):
        # cb() returns True while a background job runs (also between two
        # moves): idle_timeout must not switch the printer off then
        self.busy_checks.append(cb)
    # Toolchange interlock: never activate an extruder whose stepper is
    # leased for background motion.  Wraps toolhead.set_extruder so every
    # toolchange path (ACTIVATE_EXTRUDER, U1 SWITCH_EXTRUDER, T<n> macros,
    # toolchanger plugins) is covered.
    def _handle_connect(self):
        toolhead = self.printer.lookup_object('toolhead')
        if self._orig_set_extruder is not None:
            return
        from . import parallel_manual
        parallel_manual.setup(self)
        self._guard_motor_off()
        self._guard_check_busy(toolhead)
        orig = toolhead.set_extruder
        self._orig_set_extruder = orig
        pm = self
        def set_extruder(extruder, extrude_pos, *args, **kwargs):
            # Never raise here: the U1 calls this after the physical pick
            try:
                pm._before_activate(extruder,
                                    picked=pm._picking is extruder)
            except Exception as e:
                pm._abort_activation(extruder, e)
            return orig(extruder, extrude_pos, *args, **kwargs)
        toolhead.set_extruder = set_extruder
        for name, obj in self.printer.lookup_objects():
            if hasattr(obj, 'cmd_SWITCH_EXTRUDER') and \
               getattr(obj, 'extruder_stepper', None) is not None:
                self._wrap_switch_extruder(obj)
    def _wrap_switch_extruder(self, extruder):
        # U1: T<n> A0, PICK_EXTRUDER<n> and RESUME pick a toolhead through
        # cmd_SWITCH_EXTRUDER and only then call set_extruder.  Wait for the
        # background job here, before anything moves: a failure can still
        # stop the command.
        orig = extruder.cmd_SWITCH_EXTRUDER
        def cmd_SWITCH_EXTRUDER(gcmd, *args, **kwargs):
            action = gcmd.get_command_parameters().get('ACTION')
            if action == 'PARK' or kwargs.get('forced_park'):
                return orig(gcmd, *args, **kwargs)
            self._before_activate(extruder, "parallel_motion:pre_pick")
            # set_extruder runs after the physical pick: no long wait there
            self._picking = extruder
            try:
                return orig(gcmd, *args, **kwargs)
            finally:
                self._picking = None
        extruder.cmd_SWITCH_EXTRUDER = cmd_SWITCH_EXTRUDER
    def _guard_motor_off(self):
        # M84 (also part of PRINT_START / PRINT_END macros, idle_timeout)
        # would switch off a motor in the middle of a background move
        se = self.printer.lookup_object('stepper_enable', None)
        orig = getattr(se, 'motor_off', None)
        if orig is None:
            return
        def motor_off(*args, **kwargs):
            if not self.wait_idle(MOTOR_OFF_TIMEOUT):
                self.stop_all("motors switched off")
            return orig(*args, **kwargs)
        se.motor_off = motor_off
    def _guard_check_busy(self, toolhead):
        # idle_timeout asks the toolhead only: report background motion too
        orig = getattr(toolhead, 'check_busy', None)
        if orig is None:
            return
        def check_busy(eventtime):
            print_time, est_print_time, lookahead_empty = orig(eventtime)
            for m in self.movers:
                if m.is_busy():
                    print_time = max(print_time, est_print_time)
                print_time = max(print_time, m.end_time)
            if any([cb() for cb in self.busy_checks]):
                print_time = max(print_time, est_print_time)
            return print_time, est_print_time, lookahead_empty
        toolhead.check_busy = check_busy
    def stop_all(self, reason):
        """Stop all background motion (command context, may pause)."""
        moving = [m for m in self.movers if m.is_moving()]
        logging.warning("parallel_motion: %s, stopping background motion of"
                        " %s", reason, ", ".join([m.name for m in moving]))
        # The lane manager marks the lanes that moved as unknown
        self.printer.send_event("parallel_motion:stopped", reason)
        for m in self.movers:
            m.stop()
        if not self.backend.mcu.is_fileoutput():
            eventtime = self.reactor.monotonic()
            end = eventtime + STOP_WAIT_TIME
            while any([not m.all_steps_generated() for m in moving]):
                if self.printer.is_shutdown() or eventtime > end:
                    break
                for m in moving:
                    self.backend.note_activity(
                        m.end_time + self.backend.kin_flush_delay())
                eventtime = self.reactor.pause(eventtime + DONE_CHECK_TIME)
    def wait_idle(self, timeout):
        """Wait until no background motion is running."""
        if self.backend.mcu.is_fileoutput():
            return True
        eventtime = self.reactor.monotonic()
        end = eventtime + timeout
        while any([m.is_moving(eventtime) for m in self.movers]):
            if self.printer.is_shutdown() or eventtime > end:
                return False
            eventtime = self.reactor.pause(eventtime + DONE_CHECK_TIME)
        return True
    def _before_activate(self, extruder,
                         event="parallel_motion:pre_activate", picked=False):
        # picked: the toolhead is already picked up (U1 set_extruder after
        # cmd_SWITCH_EXTRUDER), stop the job instead of waiting for it
        es = getattr(extruder, 'extruder_stepper', None)
        st = getattr(es, 'stepper', None)
        if st is None:
            return
        if picked:
            # The job must not borrow the stepper again
            self._block_lease(extruder, st)
        # The lane manager finishes (or cancels) a background operation on
        # this head first.  Sent even when nothing is leased right now: an
        # operation can be between two moves.
        self.printer.send_event(event, extruder, picked)
        lease = self.find_active_lease(st)
        if lease is None:
            return
        logging.info("parallel_motion: releasing %s before activation",
                     lease.name)
        # Let a running background move finish, then hand the stepper back
        # before the toolhead uses it
        if picked:
            lease.release(wait=True, stop=True, timeout=STOP_WAIT_TIME)
        else:
            lease.release(wait=True, stop=False, timeout=lease.guard_timeout)
    def _block_lease(self, extruder, stepper):
        lease = self.find_lease(stepper) if stepper is not None else None
        if lease is not None and lease.is_held():
            lease.block_until_free("%s activated"
                                   % (getattr(extruder, 'name', '?'),))
    def _abort_activation(self, extruder, err):
        # The toolhead is already picked: stop the background job and give
        # the stepper back, its operation fails
        msg = "parallel: %s activated, background job stopped (%s)" % (
            getattr(extruder, 'name', '?'), err)
        logging.warning(msg)
        gcode = self.printer.lookup_object('gcode', None)
        if gcode is not None:
            gcode.respond_info(msg)
        st = getattr(getattr(extruder, 'extruder_stepper', None), 'stepper',
                     None)
        # The job may still run: it must not borrow the stepper again
        self._block_lease(extruder, st)
        lease = self.find_active_lease(st)
        if lease is None:
            return
        try:
            self.printer.send_event("parallel_motion:owner_takeover", lease)
            lease.release(wait=True, stop=True, timeout=STOP_WAIT_TIME)
        except Exception:
            logging.exception("parallel_motion: %s does not stop", lease.name)
            lease.release(force=True)
    # Stall free move of a parked (inactive) extruder
    cmd_BG_EXTRUDER_MOVE_help = ("Move a parked extruder without stalling the"
                                 " print: BG_EXTRUDER_MOVE EXTRUDER=<name>"
                                 " DISTANCE=<mm> [SPEED=5] [ACCEL=500]"
                                 " [ALLOW_COLD=0] [WAIT=0]")
    def cmd_BG_EXTRUDER_MOVE(self, gcmd):
        name = gcmd.get('EXTRUDER')
        extruder = self.printer.lookup_object(name, None)
        if extruder is None or not hasattr(extruder, 'get_heater'):
            raise gcmd.error("Unknown extruder '%s'" % (name,))
        toolhead = self.printer.lookup_object('toolhead')
        if toolhead.get_extruder() is extruder:
            raise gcmd.error("%s is the active extruder - use G1 E" % (name,))
        heater = extruder.get_heater()
        if not gcmd.get_int('ALLOW_COLD', 0) and \
           not getattr(heater, 'can_extrude', True):
            raise gcmd.error("%s is below min_extrude_temp (ALLOW_COLD=1 to"
                             " override, eg after a filament cut)" % (name,))
        dist = gcmd.get_float('DISTANCE')
        speed = gcmd.get_float('SPEED', 5., above=0.)
        accel = gcmd.get_float('ACCEL', 500., above=0.)
        lease = self.get_lease(name)
        if any([cb() for cb in lease.holders]):
            raise gcmd.error("%s is in use by a background lane operation"
                             % (name,))
        mover = lease.acquire()
        req = MotionRequest('move', target=dist, relative=True, speed=speed,
                            accel=accel, label='bg_extruder')
        mover.submit(req)
        self._auto_release(lease)
        if gcmd.get_int('WAIT', 0):
            req.wait(self.reactor, can_pause=mover.can_pause)
    def _auto_release(self, lease):
        # Release the lease once every step of its motion was generated
        timer = []
        def done():
            self.reactor.unregister_timer(timer[0])
            return self.reactor.NEVER
        def check(eventtime):
            if not lease.active:
                return done()
            m = lease.mover
            if m.all_steps_generated():
                lease.release(wait=False)
                return done()
            if not m.is_busy():
                self.backend.note_activity(m.end_time
                                           + self.backend.kin_flush_delay())
            return eventtime + DONE_CHECK_TIME
        timer.append(self.reactor.register_timer(check, self.reactor.NOW))
    cmd_PARALLEL_MOTION_STATUS_help = "Report background motion state"
    def cmd_PARALLEL_MOTION_STATUS(self, gcmd):
        eventtime = self.reactor.monotonic()
        b = self.backend
        lines = ["parallel_motion: backend=%s chunk=%.3fs sg=%.3f est=%.3f"
                 % ("motion_queuing" if b.is_mainline else "toolhead",
                    b.chunk_time, b.last_step_gen_time(),
                    b.est_print_time(eventtime))]
        for m in self.movers:
            st = m.get_status(eventtime)
            lines.append("  %s: pos=%.3f target=%.3f busy=%s last=%s"
                         " moves=%d retargets=%d holds=%d jumps=%d"
                         % (m.name, st['position'], st['target'], st['busy'],
                            st['last_result'], st['moves'], st['retargets'],
                            m.stats_holds, m.fell_behind))
        gcmd.respond_info("\n".join(lines))

def load_config(config):
    return PrinterParallelMotion(config)
