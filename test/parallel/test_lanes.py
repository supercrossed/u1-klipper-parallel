#!/usr/bin/env python3
# Regression tests for the lane manager: interlocks, positions, recovery
#
#   python3 test/parallel/test_lanes.py
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json, logging, os, shutil, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_harness as sim
from extras import parallel_lanes as pl
from extras import parallel_motion as pmod
from extras import parallel_sensor
from test_parallel import two_heads, FAST, HEAD_FAST

class Gcmd(object):
    """Minimal GCodeCommand"""
    error = sim.CommandError
    def __init__(self, **params):
        self.params = params
        self.responses = []
    def get(self, name, default=None):
        return self.params.get(name, default)
    def get_int(self, name, default=None, **kw):
        v = self.params.get(name, default)
        return None if v is None else int(v)
    def get_float(self, name, default=None, **kw):
        v = self.params.get(name, default)
        return None if v is None else float(v)
    def respond_info(self, msg):
        self.responses.append(msg)

def watch_phase(printer, op, text, timeout=60.):
    """Wait until an operation reaches a phase."""
    r = printer.reactor
    end = r.monotonic() + timeout
    while text not in op.phase:
        assert not op.done and r.monotonic() < end, (op.phase, op.error)
        r.pause(r.monotonic() + 0.01)

class InterlockTest(unittest.TestCase):
    def test_activation_waits_in_every_phase(self):
        # Something outside the lane manager (a plain T1, a macro)
        # activates the head that is being prepared
        for phase in ('extruder retract', 'retract to staged', 'park',
                      'stage', 'load to toolhead', 'grip'):
            printer, mgr, path, bgs = two_heads()
            def main(p):
                op = mgr.prepare(3)
                watch_phase(p, op, phase)
                p.run_line("ACTIVATE_EXTRUDER EXTRUDER=extruder1")
                return op, op.done
            op, done = sim.run(printer, main)
            self.assertTrue(done, phase)
            self.assertIsNone(op.error, phase)
            self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
            st = printer.objects['extruder1'].extruder_stepper.stepper
            self.assertEqual((st.sk, st.tq), ('owner_sk', 'owner_tq'))
    def test_activation_timeout_stops_the_job(self):
        # set_extruder never raises: the U1 calls it after the physical
        # pick.  The background job is stopped and fails instead.
        printer, mgr, path, bgs = two_heads(
            mgr_opts={'wait_timeout': '1'}, lane_extra={'b1': {'speed': '5'}})
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'stage')
            t0 = p.reactor.monotonic()
            p.run_line("ACTIVATE_EXTRUDER EXTRUDER=extruder1")
            waited = p.reactor.monotonic() - t0
            op.wait(30.)
            return op, waited
        op, waited = sim.run(printer, main)
        self.assertTrue(op.cancel_requested)
        self.assertLess(waited, 15.)
        self.assertEqual(printer.activations, ['extruder1'])
        self.assertIsNotNone(op.error)
        for lane in op.lanes:
            self.assertNotEqual(lane.state, pl.LANE_BUSY)
        st = printer.objects['extruder1'].extruder_stepper.stepper
        self.assertEqual((st.sk, st.tq), ('owner_sk', 'owner_tq'))
    def test_pick_waits_before_the_toolhead_moves(self):
        # U1: T<n> A0 / PICK_EXTRUDER<n> pick the toolhead and only then
        # call set_extruder.  The wait (and its timeout) comes first.
        printer, mgr, path, bgs = two_heads(
            mgr_opts={'wait_timeout': '1'}, lane_extra={'b1': {'speed': '5'}})
        ext = printer.objects['extruder1']
        picks = []
        def cmd_SWITCH_EXTRUDER(gcmd):
            action = gcmd.get_command_parameters().get('ACTION')
            picks.append(action)
            if action != 'PARK':
                printer.objects['toolhead'].set_extruder(ext, 0.)
        ext.cmd_SWITCH_EXTRUDER = cmd_SWITCH_EXTRUDER
        printer.objects['toolhead'].set_extruder = \
            sim.FakeToolhead.set_extruder.__get__(printer.objects['toolhead'])
        mgr.pm._orig_set_extruder = None
        mgr.pm._handle_connect()
        class Cmd(object):
            def __init__(self, action=None):
                self.params = {} if action is None else {'ACTION': action}
            def get_command_parameters(self):
                return self.params
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'stage')
            ext.cmd_SWITCH_EXTRUDER(Cmd('PARK'))    # parking never waits
            with self.assertRaises(sim.CommandError):
                ext.cmd_SWITCH_EXTRUDER(Cmd('PICK'))
            op.wait(30.)
            ext.cmd_SWITCH_EXTRUDER(Cmd('PICK'))
            return op
        op = sim.run(printer, main)
        self.assertTrue(op.cancel_requested)
        self.assertEqual(picks, ['PARK', 'PICK'])
    def test_owner_guard(self):
        # The owner of a leased stepper swaps its motion queue: the
        # background move is stopped, the owner waits only for the motion
        # that is already committed
        printer, mgr, path, bgs = two_heads()
        pm = mgr.pm
        def main(p):
            st = p.objects['extruder1'].extruder_stepper.stepper
            lease = pm.get_lease('extruder1')
            mover = lease.acquire()
            req = pmod.MotionRequest('move', target=-50., relative=True,
                                     speed=25., accel=500.)
            mover.submit(req)
            pm._auto_release(lease)
            t0 = p.reactor.monotonic()
            old = st.set_trapq('my_tq')
            return req, p.reactor.monotonic() - t0, old, st, lease
        req, waited, old, st, lease = sim.run(printer, main)
        self.assertEqual(req.result, 'stopped')
        self.assertLess(waited, 2.)
        self.assertEqual(old, 'owner_tq')
        self.assertEqual(st.tq, 'my_tq')
        self.assertFalse(lease.active)
        self.assertLess(lease.total_moved, 0.)
        self.assertGreater(lease.total_moved, -50.)
        self.assertEqual(lease.owner_waits, 1)
    def test_owner_guard_never_raises(self):
        # A job that does not stop: the owner takes the stepper by force
        printer, mgr, path, bgs = two_heads()
        pm = mgr.pm
        def main(p):
            st = p.objects['extruder1'].extruder_stepper.stepper
            lease = pm.get_lease('extruder1')
            lease.holders.append(lambda: True)
            lease.acquire()
            t0 = p.reactor.monotonic()
            st.set_trapq('my_tq')
            return p.reactor.monotonic() - t0, st, lease
        waited, st, lease = sim.run(printer, main)
        self.assertLess(waited, pmod.OWNER_WAIT_TIMEOUT + 1.)
        self.assertFalse(lease.active)
        self.assertEqual(st.tq, 'my_tq')
    def test_taken_back_stepper_stays_blocked(self):
        # After a forced take-back the job that still runs (its holder is
        # True) must not borrow the stepper again until it has ended
        printer, mgr, path, bgs = two_heads()
        pm = mgr.pm
        running = [True]
        def main(p):
            st = p.objects['extruder1'].extruder_stepper.stepper
            lease = pm.get_lease('extruder1')
            lease.holders.append(lambda: running[0])
            st.set_trapq('owner_tq2')
            refused = []
            try:
                lease.acquire()
            except sim.CommandError as e:
                refused.append(str(e))
            mover = lease.mover
            req = pmod.MotionRequest('move', target=-5., relative=True,
                                     speed=10., accel=500.)
            try:
                mover.submit(req)
            except sim.CommandError as e:
                refused.append(str(e))
            tq_blocked = st.tq
            # The job ends: the stepper can be leased again
            running[0] = False
            p.reactor.pause(p.reactor.monotonic() + 1.)
            free = (lease.taken_back, mover.lock_reason)
            lease.acquire()
            tq_again = st.tq
            lease.release(wait=False)
            return refused, tq_blocked, free, tq_again, mover
        refused, tq_blocked, free, tq_again, mover = sim.run(printer, main)
        self.assertEqual(len(refused), 2)
        self.assertEqual(tq_blocked, 'owner_tq2')
        self.assertEqual(free, (None, None))
        self.assertIs(tq_again, mover.trapq)
    def test_picked_toolhead_stops_the_job(self):
        # U1: an operation that runs when set_extruder is called after the
        # physical pick is stopped at once, not waited for
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b1': {'speed': '5'}})
        ext = printer.objects['extruder1']
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'stage')
            t0 = p.reactor.monotonic()
            mgr.pm._picking = ext
            try:
                p.objects['toolhead'].set_extruder(ext, 0.)
            finally:
                mgr.pm._picking = None
            waited = p.reactor.monotonic() - t0
            op.wait(30.)
            lease = mgr.heads['extruder1'].get_lease()
            return op, waited, lease
        op, waited, lease = sim.run(printer, main)
        self.assertTrue(op.cancel_requested)
        self.assertLess(waited, pmod.STOP_WAIT_TIME + 1.)
        self.assertIsNotNone(op.error)
        self.assertFalse(lease.active)
        st = ext.extruder_stepper.stepper
        self.assertEqual((st.sk, st.tq), ('owner_sk', 'owner_tq'))
    def test_owner_guard_cancels_the_operation(self):
        # The owner needs a stepper while a lane operation holds it: the
        # operation fails and its lane is in the error state
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b1': {'speed': '20'}})
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'load to toolhead')
            st = p.objects['extruder1'].extruder_stepper.stepper
            t0 = p.reactor.monotonic()
            st.set_trapq('my_tq')
            waited = p.reactor.monotonic() - t0
            op.wait(30.)
            return op, waited, st
        op, waited, st = sim.run(printer, main)
        self.assertLess(waited, pmod.OWNER_WAIT_TIMEOUT)
        self.assertTrue(op.cancel_requested)
        self.assertIsNotNone(op.error)
        self.assertEqual(st.tq, 'my_tq')
    def test_prepare_right_after_stage(self):
        # Both operations want the same lane
        printer, mgr, path, bgs = two_heads()
        lane = mgr.lanes['b1']
        def main(p):
            op1 = mgr.stage_lane(lane)
            op2 = mgr.prepare(3)
            overlap = []
            while not op2.done:
                if not op1.done and op2.phase != 'queued':
                    overlap.append(op2.phase)
                p.reactor.pause(p.reactor.monotonic() + 0.01)
            return op1, op2, overlap
        op1, op2, overlap = sim.run(printer, main)
        self.assertIsNone(op1.error)
        self.assertIsNone(op2.error)
        self.assertEqual(overlap, [])
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
    def test_motors_off_waits(self):
        # PRINT_START macros contain M84
        printer, mgr, path, bgs = two_heads()
        se = printer.objects['stepper_enable'] = type('SE', (), {})()
        moving = []
        se.motor_off = lambda: moving.append(
            [m.name for m in mgr.pm.movers if m.is_moving()])
        mgr.pm._guard_motor_off()
        def main(p):
            bgs['b1'].move(200., speed=50.)
            t0 = p.reactor.monotonic()
            se.motor_off()
            return p.reactor.monotonic() - t0
        self.assertGreater(sim.run(printer, main), 4.)
        self.assertEqual(moving, [[]])
    def test_motors_off_timeout_stops_the_lanes(self):
        # Background motion longer than the M84 wait: stop it, wait for the
        # committed steps, mark the lane as unknown, then switch off
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b1': {'speed': '5'}})
        se = printer.objects['stepper_enable'] = type('SE', (), {})()
        moving = []
        se.motor_off = lambda: moving.append(
            [m.name for m in mgr.pm.movers if m.is_moving()])
        mgr.pm._guard_motor_off()
        saved = pmod.MOTOR_OFF_TIMEOUT
        pmod.MOTOR_OFF_TIMEOUT = 2.
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'stage')
            sim.sleep(p, 1.)
            t0 = p.reactor.monotonic()
            se.motor_off()
            waited = p.reactor.monotonic() - t0
            op.wait(30.)
            return op, waited
        try:
            op, waited = sim.run(printer, main)
        finally:
            pmod.MOTOR_OFF_TIMEOUT = saved
        self.assertLess(waited, 2. + pmod.STOP_WAIT_TIME)
        self.assertEqual(moving, [[]])
        self.assertIsNotNone(op.error)
        self.assertEqual(mgr.lanes['b1'].state, pl.LANE_ERROR)
        self.assertIn('motors switched off', mgr.lanes['b1'].error)
    def test_idle_timeout_sees_background_motion(self):
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b1': {'speed': '5'}})
        th = printer.objects['toolhead']
        th.check_busy = lambda eventtime: (0., eventtime, True)
        mgr.pm._guard_check_busy(th)
        def idle(p):
            pt, est, empty = th.check_busy(p.reactor.monotonic())
            return est - pt >= 1.
        def main(p):
            res = [idle(p)]
            op = mgr.prepare(3)
            watch_phase(p, op, 'stage')
            res.append(idle(p))
            op.cancel_requested = True
            op.wait(30.)
            sim.sleep(p, 2.)
            res.append(idle(p))
            return res
        self.assertEqual(sim.run(printer, main), [True, False, True])
    def test_failed_preparation_stops_the_change(self):
        printer, mgr, path, bgs = two_heads(
            mgr_opts={'wait_timeout': '1'}, lane_extra={'b1': {'speed': '5'}})
        def main(p):
            with self.assertRaises(sim.CommandError):
                mgr.change_tool(3)
        sim.run(printer, main)
        self.assertEqual(printer.activations, [])
        self.assertIsNone(mgr.current_tool)

class ScriptPrepareTest(unittest.TestCase):
    # The slicer script with --lookahead 2 sends PARALLEL_PREPARE for the
    # next two T numbers, also if both use the same parked toolhead
    def build(self):
        heads = [(h, {}) for h in ('extruder', 'extruder1', 'extruder2')]
        lanes = [('a0', 'extruder', [0], 'loaded', {}),
                 ('a1', 'extruder1', [1], 'loaded', {}),
                 ('b1', 'extruder1', [5], 'parked', {}),
                 ('a2', 'extruder2', [2], 'loaded', {})]
        return sim.build(heads, lanes, {
            'change_gcode': 'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}'})
    def test_needed_lane_stays_loaded(self):
        printer, mgr, path, bgs = self.build()
        head = mgr.heads['extruder1']
        def main(p):
            mgr.cmd_PARALLEL_SET_SEQUENCE(Gcmd(SEQ='0,2,1,0,5', PREPARE=0))
            for tool, following in ((0, (2, 1)), (2, (1, 5))):
                mgr.change_tool(tool)
                for t in following:
                    mgr.cmd_PARALLEL_PREPARE(Gcmd(T=t))
                sim.sleep(p, 200.)
            self.assertEqual(head.loaded_lane.name, 'a1')
            mgr.change_tool(1)
            mgr.change_tool(0)
            mgr.cmd_PARALLEL_PREPARE(Gcmd(T=5))
            sim.sleep(p, 200.)
            self.assertEqual(head.loaded_lane.name, 'b1')
            mgr.change_tool(5)
        sim.run(printer, main, timeout=3000.)
        self.assertEqual((mgr.ops_failed, mgr.changes_inline), (0, 0))
    def test_by_hand(self):
        # WAIT=1 / NOW=1: the user wants exactly this lane
        printer, mgr, path, bgs = self.build()
        def main(p):
            mgr.cmd_PARALLEL_SET_SEQUENCE(Gcmd(SEQ='0,1', PREPARE=0))
            mgr.change_tool(0)
            mgr.cmd_PARALLEL_PREPARE(Gcmd(T=5, WAIT=1))
            self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
        sim.run(printer, main)

class FirstChangeTest(unittest.TestCase):
    # The U1 picks up every toolhead of the print in its start macro, before
    # the first PARALLEL_TOOL_CHANGE
    def build(self):
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'change_gcode': 'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}'
                            '\nSWAP {{params.TOOL}}',
            'arrival_gcode': 'ARRIVE {{params.TOOL}}'})
        self.state = [['extruder', 0]]
        for name in ('extruder', 'extruder1'):
            printer.objects[name].get_extruder_activate_status = \
                lambda: self.state
        self.told = []
        mgr._tell_framework = lambda lane, loaded: self.told.append(
            (lane.name, loaded))
        return printer, mgr, path, bgs
    def test_nothing_to_do(self):
        printer, mgr, path, bgs = self.build()
        def main(p):
            mgr.set_sequence([0, 1, 0])
            return [mgr.change_tool(0), mgr.change_tool(0)]
        self.assertEqual(sim.run(printer, main), ['noop', 'noop'])
        self.assertEqual(printer.other_lines, [])
        self.assertEqual(self.told, [('a0', True)])     # once
    def test_unpurged_or_cut(self):
        for attr in ('needs_prime', 'cut'):
            printer, mgr, path, bgs = self.build()
            head = mgr.heads['extruder']
            setattr(head, attr, True)
            sim.run(printer, lambda p: mgr.change_tool(0))
            self.assertEqual(printer.other_lines, ['ARRIVE 0'], attr)
            self.assertFalse(head.cut or head.needs_prime, attr)
    def test_parked(self):
        # The active extruder, but in its dock (PARK_EXTRUDER)
        printer, mgr, path, bgs = self.build()
        self.state[0][1] = 1
        sim.run(printer, lambda p: mgr.change_tool(0))
        self.assertEqual(printer.other_lines, ['SWAP 0', 'ARRIVE 0'])
    def test_parked_with_another_lane(self):
        # It is picked up before its lane is changed
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'change_gcode': 'SWAP {{params.TOOL}}', 'unload_gcode': 'UNLOAD',
            'load_gcode': 'LOAD'})
        for name in ('extruder', 'extruder1'):
            printer.objects[name].get_extruder_activate_status = \
                lambda: [['extruder', 1]]
        sim.run(printer, lambda p: mgr.change_tool(2))
        self.assertEqual(printer.other_lines, ['SWAP 2', 'UNLOAD', 'LOAD'])
        self.assertEqual(mgr.heads['extruder'].loaded_lane.name, 'b0')
    def test_preload_ended_before_the_grip(self):
        # The gears never took the filament: load it like a new one
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'load_gcode': 'LOAD {{params.NEW_LANE}}',
            'arrival_gcode': 'ARRIVE'})
        head = mgr.heads['extruder']
        head.needs_grip = head.needs_prime = True
        sim.run(printer, lambda p: mgr.change_tool(0))
        self.assertEqual(printer.other_lines, ['LOAD 1'])
        self.assertFalse(head.needs_grip or head.needs_prime)
    def test_cut_needs_the_toolhead(self):
        printer, mgr, path, bgs = self.build()
        self.state[0][1] = 1
        def main(p):
            with self.assertRaises(sim.CommandError):
                mgr.cmd_PARALLEL_CUT(Gcmd())
        sim.run(printer, main)
        self.assertFalse(mgr.heads['extruder'].cut)
    def test_plan_before_the_first_change(self):
        # An old T number must not hide the first one of the new print
        printer, mgr, path, bgs = self.build()
        def main(p):
            mgr.change_tool(1)
            mgr.set_sequence([1, 0])
            return mgr.next_tools()
        self.assertEqual(sim.run(printer, main)[0], 1)
    def test_bad_plan(self):
        printer, mgr, path, bgs = self.build()
        def main(p):
            with self.assertRaises(sim.CommandError):
                mgr.cmd_PARALLEL_SET_SEQUENCE(Gcmd(SEQ='0,x'))
        sim.run(printer, main)

class AbortedUnloadTest(unittest.TestCase):
    # CANCEL_PRINT while a1 is pulled out of the parked toolhead for b1
    def abort(self, then):
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'arrival_gcode': 'ARRIVE', 'unload_gcode': 'UNLOAD'})
        mgr.lanes['a1'].staged_sensor = None
        head = mgr.heads['extruder1']
        path.lanes['a1']['tip0'] += head.grip_distance
        head.idle_unload_distance, head.idle_unload_speed = 60., 20.
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'extruder retract')
            sim.sleep(p, 1.)
            op.cancel_requested = True
            op.wait()
            self.assertEqual(mgr.lanes['a1'].state, pl.LANE_ERROR)
            self.assertGreater(head.pulled, 5.)
            self.assertLess(head.pulled, 60.)
            return then(p, mgr, head)
        logging.disable(logging.CRITICAL)
        try:
            sim.run(printer, main)
        finally:
            logging.disable(logging.NOTSET)
        return printer, mgr, path
    def test_active_toolhead(self):
        # The start macro of the next print picks the toolhead up
        def then(p, mgr, head):
            p.run_line("ACTIVATE_EXTRUDER EXTRUDER=extruder1")
            for tool in (1, 3):
                with self.assertRaisesRegex(sim.CommandError, 'error state'):
                    mgr.change_tool(tool)
        printer, mgr, path = self.abort(then)
        self.assertEqual(printer.other_lines, [])
    def test_finished_by_hand(self):
        # PARALLEL_LANE_PARK: the toolhead is empty after that
        def then(p, mgr, head):
            mgr.cmd_PARALLEL_LANE_PARK(Gcmd(LANE='a1', WAIT=1))
            self.assertEqual(mgr.lanes['a1'].state, pl.LANE_PARKED)
            self.assertIsNone(head.loaded_lane)
            op = mgr.prepare(3)
            op.wait()
            self.assertIsNone(op.error)
        printer, mgr, path = self.abort(then)
        self.assertAlmostEqual(path.tip('a1'), 0., delta=1.)
        self.assertEqual(mgr.lanes['a1'].state, pl.LANE_PARKED)
    def test_cancelled_on_the_way_back(self):
        # a1 has left the merge already: the toolhead can be used
        for sensor in (True, False):
            printer, mgr, path, bgs = two_heads(
                lane_extra={'a1': {'speed': '50'}})
            if not sensor:
                mgr.lanes['a1'].staged_sensor = None
            def main(p):
                op = mgr.prepare(3)
                watch_phase(p, op, 'park')
                sim.sleep(p, 5.)
                op.cancel_requested = True
                op.wait()
                self.assertEqual(mgr.lanes['a1'].state, pl.LANE_ERROR)
                self.assertLess(path.tip('a1'), 500.)
                op = mgr.prepare(3)
                op.wait()
                self.assertIsNone(op.error)
            logging.disable(logging.CRITICAL)
            try:
                sim.run(printer, main)
            finally:
                logging.disable(logging.NOTSET)
    def test_only_the_rest(self):
        def then(p, mgr, head):
            op = mgr.prepare(3)
            op.wait()
            self.assertIsNone(op.error)
        printer, mgr, path = self.abort(then)
        self.assertAlmostEqual(path.tip('a1'), 0., delta=1.)
        self.assertEqual(mgr.heads['extruder1'].pulled, 0.)

class FeederTest(unittest.TestCase):
    """The feeder of the U1 can only push: its filament moves with the
    extruder as soon as the gears, 10 mm behind the sensor, have it"""
    GEARS = 610.
    class Feed(object):
        def __init__(self, printer, lane):
            self.printer, self.lane = printer, lane
            self.motor, self.on = self, False
        def run(self, direction, power):
            self.on = bool(direction)
            if self.on:
                self.printer.reactor.register_callback(self._push)
        def _push(self, eventtime):
            while self.on:
                now = self.printer.reactor.pause(eventtime + 0.005)
                self.printer.path.lanes[self.lane]['tip0'] += \
                    30. * (now - eventtime)
                eventtime = now
        def _hang_neutral(self, channel):
            pass
    def build(self, idle_unload):
        heads = [(n, dict(HEAD_FAST, idle_unload=idle_unload,
                          idle_load_temp='210', grip_requires_heat='1'))
                 for n in ('extruder', 'extruder1')]
        stepper = dict(FAST, staged_distance='500', staged_offset='5',
                       load_distance='100', toolhead_offset='20')
        feeder = dict(FAST, driver='u1_feeder', feeder='left', channel='0',
                      staged_distance='0', load_distance='610')
        def setup(printer):
            printer.objects['filament_feed left'] = self.Feed(printer, 'b1')
        printer, mgr, path, bgs = sim.build(
            heads, [('a0', 'extruder', [0], 'loaded', stepper),
                    ('a1', 'extruder1', [1], 'parked', stepper),
                    ('b1', 'extruder1', [3], 'parked', feeder)],
            {'change_gcode': 'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}',
             'unload_gcode': 'E -80', 'load_gcode': 'E 25'}, setup=setup)
        mgr.lanes['b1'].staged_sensor = None
        toolhead = printer.objects['toolhead']
        feed = path.lanes['b1']
        def extrude(distance):
            if path.tip('b1') >= self.GEARS:
                feed['tip0'] += distance
        head = mgr.heads['extruder1']
        move = mgr._extruder_move
        def extruder_move(op, h, distance, speed):
            move(op, h, distance, speed)
            extrude(distance)
        mgr._extruder_move = extruder_move
        orig = printer.run_line
        def run_line(line):
            words = line.split()
            if words[0] == 'E':
                pos = toolhead.get_position()
                pos[3] += float(words[1])
                toolhead.get_position = lambda: list(pos)
                sim.sleep(printer, 2.)
                if toolhead.get_extruder().name == 'extruder1':
                    extrude(float(words[1]))
                return
            orig(line)
        printer.run_line = run_line
        return printer, mgr, path, head
    def check(self, idle_unload, active, tool):
        printer, mgr, path, head = self.build(idle_unload)
        loads = []
        load = mgr._load_active
        def load_active(h, lane, params):
            loads.append((lane.name, params['TEMP'], params['PURGE_TEMP']))
            load(h, lane, params)
        mgr._load_active = load_active
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'heat for grip')
            op.cancel_requested = True
            op.wait()
            self.assertTrue(head.needs_grip)
            self.assertLess(path.tip('b1'), self.GEARS)
            if active:
                p.run_line('ACTIVATE_EXTRUDER EXTRUDER=extruder1')
            mgr.materials.tools.update({
                1: {'material': 'PLA', 'temp': 210.},
                3: {'material': 'ABS', 'temp': 260.}})
            mgr.change_tool(tool)
            if active and tool == 1:
                # The feeder lane at its own temperature, then the new one
                # through a nozzle that is full of it
                self.assertEqual(loads, [('b1', 260., 260.),
                                         ('a1', 210., 260.)])
        logging.disable(logging.CRITICAL)
        try:
            sim.run(printer, main)
        finally:
            logging.disable(logging.NOTSET)
        lane = mgr.lane_for_tool(tool)
        self.assertIs(head.loaded_lane, lane)
        self.assertFalse(head.needs_grip)
        self.assertGreater(path.tip(lane.name), self.GEARS)
        if tool == 1:
            self.assertLess(path.tip('b1'), 600.)
    def test_other_lane(self):
        for unload in ('retract', 'cut', 'none'):
            for active in (False, True):
                self.check(unload, active, 1)
    def test_same_lane(self):
        self.check('retract', True, 3)

class InvertedSensorTest(unittest.TestCase):
    def test_section(self):
        printer = sim.FakePrinter()
        source = sim.SimSensor(printer, 's')
        printer.objects['parallel_sensor s'] = source
        config = sim.FakeConfig(printer, 'x', {})
        s = parallel_sensor.lookup_sensor(config, '!s')
        self.assertIs(parallel_sensor.lookup_sensor(config, '!s'), s)
        self.assertTrue(s.get_state())
        seen = []
        cb = lambda eventtime, state: seen.append(state)
        s.add_listener(cb)
        source._set_state(1., True)
        source._set_state(2., False)
        s.remove_listener(cb)
        source._set_state(3., True)
        self.assertEqual(seen, [False, True])
        self.assertFalse(s.get_state())

class SeekTest(unittest.TestCase):
    def test_sensor_is_reached_slowly(self):
        # Also with a seek_extra larger than seek_window (the default)
        printer, mgr, path, bgs = two_heads(lane_extra={'b0': {
            'speed': '100', 'accel': '1000', 'seek_speed': '10',
            'seek_window': '40', 'seek_extra': '60', 'staged_offset': '0'}})
        speeds = []
        def main(p):
            st = mgr.lanes['b0'].staged_sensor
            st.add_listener(lambda t, s: speeds.append(
                bgs['b0'].mover.get_velocity(t)))
            op = mgr.stage_lane(mgr.lanes['b0'])
            op.wait(60.)
            return op
        op = sim.run(printer, main)
        self.assertIsNone(op.error)
        self.assertLessEqual(speeds[0], 10.01)
        self.assertAlmostEqual(path.tip('b0'), 500., delta=0.2)
    def test_status_query_does_not_hide_a_trigger(self):
        class Obj(object):
            present = False
        printer, mgr, path, bgs = two_heads()
        obj = printer.objects['thing'] = Obj()
        events = []
        def main(p):
            s = parallel_sensor.AttrSensor(p, 's', 'thing', 'present')
            s._ready()
            s.add_listener(lambda t, st: events.append(st))
            sim.sleep(p, 0.1)
            obj.present = True
            self.assertTrue(s.get_state())      # status query
            sim.sleep(p, 0.1)
        sim.run(printer, main)
        self.assertEqual(events, [True])
    def test_idle_attribute_sensor_polls_slowly(self):
        reads = []
        class Obj(object):
            @property
            def present(self):
                reads.append(1)
                return False
        printer, mgr, path, bgs = two_heads()
        printer.objects['thing'] = Obj()
        def main(p):
            s = parallel_sensor.AttrSensor(p, 's', 'thing', 'present')
            s._ready()
            sim.sleep(p, 10.)
        sim.run(printer, main)
        self.assertLess(len(reads), 30)

class PositionTest(unittest.TestCase):
    """Filament must end up exactly where the bookkeeping says"""
    def roundtrip(self, lane_opts, tool=3, name='b1', **kw):
        printer, mgr, path, bgs = two_heads(lane_extra={name: lane_opts},
                                            **kw)
        lane = mgr.lanes[name]
        tips = {}
        def main(p):
            op = mgr.stage_lane(lane)
            op.wait()
            self.assertIsNone(op.error)
            tips['staged'] = path.tip(name)
            mgr.cmd_PARALLEL_LANE_PARK(Gcmd(LANE=name, WAIT=1))
            tips['parked'] = path.tip(name)
            mgr.cmd_PARALLEL_LANE_PARK(Gcmd(LANE=name, WAIT=1))
            tips['parked2'] = path.tip(name)
        sim.run(printer, main)
        self.assertEqual(lane.state, pl.LANE_PARKED)
        return tips
    def test_positive_offset(self):
        tips = self.roundtrip({'staged_offset': '5'})
        self.assertAlmostEqual(tips['staged'], 505., delta=1.)
        self.assertAlmostEqual(tips['parked'], 0., delta=1.)
        self.assertEqual(tips['parked'], tips['parked2'])
    def test_negative_offset(self):
        tips = self.roundtrip({'staged_offset': '-30'})
        self.assertAlmostEqual(tips['staged'], 470., delta=1.)
        self.assertAlmostEqual(tips['parked'], 0., delta=1.)
    def test_park_extra(self):
        tips = self.roundtrip({'park_extra': '12'})
        self.assertAlmostEqual(tips['parked'], -12., delta=1.)
    def test_unload_parked_head(self):
        # b1 replaces a1 in the parked head: a1 ends at its rest position
        printer, mgr, path, bgs = two_heads()
        ext = printer.objects['extruder1'].extruder_stepper.stepper
        def main(p):
            t0 = path.tip('a1')
            op = mgr.prepare(3)
            watch_phase(p, op, 'retract to staged')
            moved = t0 - path.tip('a1')
            op.wait()
            return op, moved
        op, moved = sim.run(printer, main)
        self.assertIsNone(op.error)
        # Lane and extruder retracted idle_unload_distance (60) together
        self.assertGreaterEqual(moved, 59.9)
        self.assertAlmostEqual(path.tip('a1'), 0., delta=1.)
        self.assertAlmostEqual(path.tip('b1'), 600. + 20. + 15., delta=1.)
        lease = mgr.heads['extruder1'].lease
        self.assertAlmostEqual(lease.total_moved, -60. + 15., delta=0.01)
    def test_distance_only_lane(self):
        heads = [('extruder', dict(HEAD_FAST)), ('extruder1',
                                                 dict(HEAD_FAST))]
        opts = dict(FAST, staged_distance='500', load_distance='100',
                    toolhead_offset='20')
        lanes = [('a', 'extruder', [0], 'loaded', opts),
                 ('b', 'extruder1', [1], 'parked', opts)]
        printer, mgr, path, bgs = sim.build(
            heads, lanes, {'change_gcode':
                           'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}'},
            use_sensors=False)
        def main(p):
            op = mgr.prepare(1)
            op.wait()
            return op
        self.assertIsNone(sim.run(printer, main).error)
        self.assertAlmostEqual(path.tip('b'), 635., places=3)
    def test_distance_only_cycle(self):
        # Load, unload and park add up without any sensor
        heads = [('extruder', dict(HEAD_FAST)), ('extruder1',
                                                 dict(HEAD_FAST))]
        opts = dict(FAST, staged_distance='500', load_distance='100',
                    toolhead_offset='20')
        lanes = [('a', 'extruder', [0], 'loaded', opts),
                 ('b', 'extruder1', [1], 'parked', opts),
                 ('c', 'extruder1', [2], 'parked', opts)]
        printer, mgr, path, bgs = sim.build(
            heads, lanes, {'change_gcode':
                           'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}'},
            use_sensors=False)
        def main(p):
            for t in (1, 2):
                op = mgr.prepare(t)
                op.wait()
                self.assertIsNone(op.error)
        sim.run(printer, main)
        self.assertAlmostEqual(path.tip('b'), 0., places=3)
        self.assertAlmostEqual(path.tip('c'), 635., places=3)
    def test_same_head_unload_macro(self):
        # The distance pulled by unload_gcode counts, whatever it is
        for dist in (10., 80., 150.):
            printer, mgr, path, bgs = two_heads(mgr_opts={
                'unload_gcode': 'E -%.1f' % (dist,), 'load_gcode': 'E 15'},
                lane_extra={'a0': {'load_distance': '95'}})
            def main(p):
                mgr.current_tool = 0
                mgr.change_tool(2)
            sim.run(printer, main)
            self.assertAlmostEqual(path.tip('a0'), 0., delta=1.)
            self.assertAlmostEqual(path.tip('b0'), 635., delta=1.)
    def test_retry_then_success(self):
        # The filament slips 70mm on the first try
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b0': {'seek_extra': '60', 'retries': '3'}})
        path.lanes['b0']['tip0'] = -45.
        path.staged_pos = 530.
        lane = mgr.lanes['b0']
        def main(p):
            op = mgr.stage_lane(lane)
            op.wait()
            return op
        op = sim.run(printer, main)
        self.assertIsNone(op.error)
        self.assertAlmostEqual(path.tip('b0'), 535., delta=1.)
        self.assertAlmostEqual(lane.staged_travel, 580., delta=1.)
    def test_load_into_occupied_head(self):
        # The bookkeeping says "empty" but there is filament in the head
        printer, mgr, path, bgs = two_heads(states={'a1': 'parked'})
        path.lanes['a1']['tip0'] = 620.
        def main(p):
            op = mgr.prepare(3)
            op.wait()
            return op
        op = sim.run(printer, main)
        self.assertIn('already sees filament', op.error)
        self.assertIsNone(mgr.heads['extruder1'].loaded_lane)
        self.assertEqual(mgr.lanes['b1'].state, pl.LANE_STAGED)
    def test_shared_staged_sensor(self):
        # a1 and b1 share one hub sensor, a1 is loaded through it
        for offset, ok in (('-30', True), ('5', False)):
            printer, mgr, path, bgs = two_heads(
                lane_extra={'b1': {'staged_sensor': 'a1_staged',
                                   'staged_offset': offset}})
            def main(p):
                op = mgr.stage_lane(mgr.lanes['b1'])
                op.wait()
                return op
            op = sim.run(printer, main)
            if ok:
                self.assertIsNone(op.error)
                self.assertAlmostEqual(path.tip('b1'), 470., delta=0.1)
            else:
                self.assertIn('blocked by lane a1', op.error)
                self.assertEqual(path.tip('b1'), 0.)

class CancelTest(unittest.TestCase):
    def test_cancel(self):
        for phase in ('extruder retract', 'stage', 'load to toolhead'):
            printer, mgr, path, bgs = two_heads()
            def main(p):
                op = mgr.prepare(3)
                watch_phase(p, op, phase)
                mgr.cmd_PARALLEL_CANCEL(Gcmd())
                op.wait()
                tips = [path.tip(n) for n in ('a1', 'b1')]
                sim.sleep(p, 5.)
                self.assertEqual(tips, [path.tip(n) for n in ('a1', 'b1')])
                return op
            op = sim.run(printer, main)
            self.assertEqual(op.error, 'cancelled')
            self.assertNotIn(pl.LANE_BUSY,
                             [l.state for l in mgr.lanes.values()])
            self.assertIn(pl.LANE_ERROR,
                          [l.state for l in mgr.lanes.values()])
            self.assertFalse(mgr.heads['extruder1'].lease.active)
    def test_cancel_plan_only(self):
        # End of a print: running operations finish, nothing new starts
        printer, mgr, path, bgs = two_heads()
        def main(p):
            mgr.set_sequence([0, 3, 0])
            op = mgr.prepare(3)
            watch_phase(p, op, 'stage')
            mgr.cmd_PARALLEL_CANCEL(Gcmd(PLAN=1))
            self.assertEqual(mgr.next_tools(), [])
            op.wait()
            return op
        op = sim.run(printer, main)
        self.assertIsNone(op.error)
        self.assertEqual(mgr.lanes['b1'].state, pl.LANE_LOADED)
    def test_parameters_for_macros(self):
        printer, mgr, path, bgs = two_heads()
        script = mgr._render(sim.Template('M {{rawparams}}'), {
            'TOOL': 1, 'MATERIAL': 'Silk "PLA";#1', 'OLD_LANE': ''})
        self.assertEqual(script, 'M TOOL="1" MATERIAL="Silk PLA1" OLD_LANE=""')
    def test_error_lane_recovery(self):
        printer, mgr, path, bgs = two_heads()
        lane = mgr.lanes['b1']
        def main(p):
            op = mgr.stage_lane(lane)
            watch_phase(p, op, 'stage')
            sim.sleep(p, 0.2)
            mgr.cmd_PARALLEL_CANCEL(Gcmd())
            op.wait()
            # Refuses to move a lane whose position is unknown
            op = mgr.stage_lane(lane)
            op.wait()
            self.assertIn('error state', op.error)
            mgr.cmd_PARALLEL_LANE_PARK(Gcmd(LANE='b1', WAIT=1))
            self.assertEqual(lane.state, pl.LANE_ERROR)
            mgr.cmd_PARALLEL_LANE_SET(Gcmd(LANE='b1', STATE='parked'))
        sim.run(printer, main)
        self.assertEqual(lane.state, pl.LANE_PARKED)

class HeaterTest(unittest.TestCase):
    def setup_heads(self):
        printer, mgr, path, bgs = two_heads()
        head = mgr.heads['extruder1']
        head.idle_unload_temp = 220.
        return printer, mgr, head, printer.objects['extruder1'].heater
    def test_target_restored(self):
        printer, mgr, head, heater = self.setup_heads()
        heater.target = 140.
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'extruder retract')
            hot = heater.target
            op.wait()
            return op, hot
        op, hot = sim.run(printer, main)
        self.assertIsNone(op.error)
        self.assertEqual(hot, 220.)
        self.assertEqual(heater.target, 140.)
    def test_slicer_preheat_wins(self):
        # The slicer preheats the next head - even to the same temperature
        for temp in (220., 250.):
            printer, mgr, head, heater = self.setup_heads()
            def main(p):
                op = mgr.prepare(3)
                watch_phase(p, op, 'extruder retract')
                p.objects['heaters'].set_temperature(heater, temp)
                op.wait()
                return op
            op = sim.run(printer, main)
            self.assertIsNone(op.error)
            self.assertEqual(heater.target, temp)

class SyncTest(unittest.TestCase):
    def test_synced_lane_is_released(self):
        # sync_when_loaded locks the lane motor to the extruder; it has to
        # be free again when the head is parked
        extra = {n: {'sync_when_loaded': '1'} for n in ('a0', 'b0', 'a1',
                                                        'b1')}
        printer, mgr, path, bgs = two_heads(lane_extra=extra)
        def main(p):
            mgr.set_sequence([0, 1, 2, 3])
            for t in (1, 2, 3):
                mgr.change_tool(t)
                sim.sleep(p, 20.)
        sim.run(printer, main)
        self.assertEqual(mgr.ops_failed, 0, mgr.last_error)
        self.assertEqual(bgs['b1'].synced, 'extruder1')
        self.assertIsNone(bgs['a1'].synced)
        self.assertIsNone(bgs['b0'].synced)
    def test_motor_released_after_load(self):
        printer, mgr, path, bgs = two_heads()
        def main(p):
            op = mgr.prepare(3)
            op.wait()
        sim.run(printer, main)
        self.assertFalse(bgs['b1'].enabled)
    def test_same_head_change(self):
        # The lanes follow the extruder while the user macros run
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'unload_gcode': 'UNLOAD OLD={{params.OLD_LANE}}',
            'load_gcode': 'LOAD NEW={{params.NEW_LANE}}'})
        synced = {}
        orig = printer.run_line
        def run_line(line):
            if line.split()[0] in ('UNLOAD', 'LOAD'):
                synced[line] = [n for n in bgs if bgs[n].synced]
            orig(line)
        printer.run_line = run_line
        def main(p):
            mgr.current_tool = 0
            return mgr.change_tool(2)
        self.assertEqual(sim.run(printer, main), 'inline')
        self.assertEqual(synced, {'UNLOAD OLD=a0': ['a0'],
                                  'LOAD NEW=1': ['b0']})
        self.assertFalse(bgs['b0'].enabled)
        self.assertEqual(mgr.heads['extruder'].loaded_lane.name, 'b0')

class TemplateTest(unittest.TestCase):
    def test_context_and_new_lane(self):
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'arrival_gcode': "ARRIVE NEW={{params.NEW_LANE}}"
            " SIM={{printer.simulation}}"})
        def main(p):
            mgr.change_tool(3)      # new lane in extruder1
            mgr.change_tool(0)
            mgr.change_tool(3)      # still loaded, already purged
        sim.run(printer, main)
        arrive = [l for l in printer.other_lines if l.startswith('ARRIVE')]
        self.assertEqual(arrive, ['ARRIVE NEW=1 SIM=True',
                                  'ARRIVE NEW=0 SIM=True',
                                  'ARRIVE NEW=0 SIM=True'])

class RunoutTest(unittest.TestCase):
    class Helper(object):
        sensor_enabled = True
    class Sensor(object):
        pass
    def build(self, **kw):
        printer, mgr, path, bgs = two_heads(**kw)
        s = printer.objects['runout1'] = self.Sensor()
        s.runout_helper = self.Helper()
        mgr.heads['extruder1'].runout_sensor_name = 'runout1'
        return printer, mgr, s.runout_helper
    def test_unmuted_after_success(self):
        printer, mgr, helper = self.build()
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'stage')
            muted = helper.sensor_enabled
            op.wait()
            return muted
        self.assertFalse(sim.run(printer, main))
        self.assertTrue(helper.sensor_enabled)
    def test_empty_parked_head_stays_muted(self):
        printer, mgr, helper = self.build(lane_extra={'b1': {
            'staged_distance': '100', 'seek_extra': '10', 'retries': '0'}})
        def main(p):
            op = mgr.prepare(3)
            op.wait()
            self.assertIsNotNone(op.error)
            muted = not helper.sensor_enabled
            p.run_line("ACTIVATE_EXTRUDER EXTRUDER=extruder1")
            return muted
        self.assertTrue(sim.run(printer, main))
        self.assertTrue(helper.sensor_enabled)

class StateFileTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, 'lanes.json')
    def tearDown(self):
        shutil.rmtree(self.dir)
    def test_restart(self):
        opts = {'state_file': self.path}
        printer, mgr, path, bgs = two_heads(mgr_opts=opts)
        def main(p):
            op = mgr.prepare(3)
            op.wait()
            op = mgr.stage_lane(mgr.lanes['b0'])
            op.wait()
            mgr.heads['extruder1'].needs_grip = True
            mgr.request_save()
            sim.sleep(p, 2.)
        sim.run(printer, main)
        printer, mgr2, path, bgs = two_heads(mgr_opts=opts)
        self.assertEqual({n: l.state for n, l in mgr2.lanes.items()},
                         {'a0': 'loaded', 'b0': 'staged', 'a1': 'parked',
                          'b1': 'loaded'})
        self.assertEqual(mgr2.heads['extruder1'].loaded_lane.name, 'b1')
        self.assertTrue(mgr2.heads['extruder1'].needs_prime)
        self.assertTrue(mgr2.heads['extruder1'].needs_grip)
        self.assertFalse(mgr2.heads['extruder1'].cut)
        self.assertAlmostEqual(mgr2.lanes['b0'].staged_travel, 505., delta=1.)
    def stop(self, phase, opts):
        printer, mgr, path, bgs = two_heads(
            mgr_opts=opts, lane_extra={'b1': {'speed': '50'}})
        head = mgr.heads['extruder1']
        head.idle_unload_distance, head.idle_unload_speed = 60., 20.
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, phase)
            sim.sleep(p, 1.)
            op.cancel_requested = True
            op.wait()
            sim.sleep(p, 2.)
            return op.error
        logging.disable(logging.CRITICAL)
        try:
            self.assertEqual(sim.run(printer, main), 'cancelled')
        finally:
            logging.disable(logging.NOTSET)
        return head
    def test_aborted_unload(self):
        # Still known after a restart: only the rest is pulled
        opts = {'state_file': self.path}
        head = self.stop('extruder retract', opts)
        printer, mgr2, path, bgs = two_heads(mgr_opts=opts)
        head2 = mgr2.heads['extruder1']
        self.assertEqual(head2.loaded_lane.name, 'a1')
        self.assertEqual(mgr2.lanes['a1'].state, pl.LANE_ERROR)
        self.assertGreater(head.pulled, 5.)
        self.assertAlmostEqual(head2.pulled, head.pulled)
        # Switched off while it moved: nobody knows how far
        with open(self.path) as f:
            saved = json.load(f)
        saved['lanes']['a1']['state'] = 'busy'
        with open(self.path, 'w') as f:
            json.dump(saved, f)
        printer, mgr3, path, bgs = two_heads(mgr_opts=opts)
        def main(p):
            op = mgr3.prepare(3)
            op.wait()
            return op.error
        logging.disable(logging.CRITICAL)
        try:
            self.assertIn('lane a1 is in error state', sim.run(printer, main))
        finally:
            logging.disable(logging.NOTSET)
    def test_lane_stuck_behind_the_merge(self):
        # b1 stopped between merge and toolhead: nothing else may go there
        opts = {'state_file': self.path}
        head = self.stop('load to toolhead', opts)
        self.assertIsNone(head.loaded_lane)
        printer, mgr2, path, bgs = two_heads(mgr_opts=opts)
        path.lanes['a1']['tip0'] = 0.
        def main(p):
            op = mgr2.prepare(1)
            op.wait()
            self.assertIn('blocks the way', op.error)
            p.run_line('ACTIVATE_EXTRUDER EXTRUDER=extruder1')
            with self.assertRaisesRegex(sim.CommandError, 'blocks the way'):
                mgr2.change_tool(1)
            p.run_line('ACTIVATE_EXTRUDER EXTRUDER=extruder')
            # Moved back by hand
            mgr2.cmd_PARALLEL_LANE_SET(Gcmd(LANE='b1', STATE='parked'))
            op = mgr2.prepare(1)
            op.wait()
            self.assertIsNone(op.error)
        logging.disable(logging.CRITICAL)
        try:
            sim.run(printer, main)
        finally:
            logging.disable(logging.NOTSET)
    def test_grip_aborted_late(self):
        # Most of it is done: not again after a restart
        opts = {'state_file': self.path}
        printer, mgr, path, bgs = two_heads(mgr_opts=opts)
        head = mgr.heads['extruder1']
        head.grip_distance, head.grip_speed = 20., 5.
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'grip')
            sim.sleep(p, 3.)
            op.cancel_requested = True
            op.wait()
            sim.sleep(p, 2.)
        sim.run(printer, main)
        self.assertFalse(head.needs_grip)
        with open(self.path) as f:
            saved = json.load(f)['heads']['extruder1']
        self.assertEqual((saved['needs_grip'], saved['needs_prime']),
                         (False, True))
    def test_restart_while_moving(self):
        opts = {'state_file': self.path}
        printer, mgr, path, bgs = two_heads(
            mgr_opts=opts, lane_extra={'b0': {'speed': '20'}})
        def main(p):
            mgr.stage_lane(mgr.lanes['b0'])
            sim.sleep(p, 3.)
        sim.run(printer, main)
        with open(self.path) as f:
            saved = json.load(f)
        self.assertEqual(saved['lanes']['b0']['state'], 'busy')
        printer, mgr2, path, bgs = two_heads(mgr_opts=opts)
        self.assertEqual(mgr2.lanes['b0'].state, pl.LANE_ERROR)
    def test_broken_file(self):
        with open(self.path, 'w') as f:
            f.write("{ nope")
        logging.disable(logging.CRITICAL)
        try:
            printer, mgr, path, bgs = two_heads(
                mgr_opts={'state_file': self.path})
        finally:
            logging.disable(logging.NOTSET)
        self.assertEqual(mgr.lanes['b0'].state, pl.LANE_PARKED)

class MotorErrorTest(unittest.TestCase):
    def test_controller_error_fails_the_operation(self):
        # A motor that reports the result 'error'
        printer, mgr, path, bgs = two_heads()
        lane = mgr.lanes['b1']
        lane.motor.seek = lambda *a, **k: pl._DoneRequest('error')
        def main(p):
            op = mgr.stage_lane(lane)
            op.wait()
            return op
        op = sim.run(printer, main)
        self.assertIn('controller', op.error)
        self.assertEqual(lane.state, pl.LANE_ERROR)

if __name__ == '__main__':
    logging.basicConfig(level=logging.ERROR)
    unittest.main(verbosity=2)
