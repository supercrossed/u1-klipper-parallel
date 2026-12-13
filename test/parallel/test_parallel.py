#!/usr/bin/env python3
# Tests for the parallel motion engine and the lane manager
#
#   python3 test/parallel/test_parallel.py
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import os, sys, random, logging, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_harness as sim
from extras import parallel_motion as pmod
from extras import parallel_lanes as pl

FAST = {'speed': '1500', 'accel': '30000', 'seek_speed': '60',
        'seek_window': '40', 'seek_extra': '80'}
HEAD_FAST = {'idle_unload_temp': '0', 'idle_load_temp': '0',
             'idle_unload_speed': '200', 'grip_distance': '15',
             'grip_speed': '100', 'extruder_accel': '5000'}

######################################################################
# Planner
######################################################################

def integrate(pieces):
    p = pieces[0].p0 if pieces else 0.
    for pc in pieces:
        assert abs(pc.p0 - p) < 1e-6, "discontinuity"
        p = pc.end_p()
    return p

class PlannerTest(unittest.TestCase):
    def check(self, p0, v0, p1, vmax, accel, v_end=0.):
        pieces = pmod.plan_move(p0, v0, p1, vmax, accel, v_end)
        v = v0
        for pc in pieces:
            self.assertAlmostEqual(pc.v0, v, places=6)
            self.assertLessEqual(abs(pc.a), accel + 1e-6)
            self.assertLessEqual(abs(pc.v0), max(vmax, abs(v0)) + 1e-6)
            self.assertLessEqual(abs(pc.end_v()), max(vmax, abs(v0)) + 1e-6)
            # A piece never crosses zero velocity
            self.assertGreaterEqual(pc.v0 * pc.end_v(), -1e-9)
            v = pc.end_v()
        end = integrate(pieces) if pieces else p0
        self.assertAlmostEqual(end, p1, places=5)
        return pieces
    def test_basic(self):
        self.check(0., 0., 100., 50., 500.)
        self.check(0., 0., -100., 50., 500.)
        self.check(0., 0., 1., 50., 500.)          # triangle
    def test_moving_starts(self):
        self.check(0., 30., 100., 50., 500.)      # moving towards
        self.check(0., -30., 100., 50., 500.)     # moving away
        self.check(0., 50., 1., 50., 500.)        # overshoot then reverse
        self.check(0., 80., 200., 50., 500.)      # faster than vmax
    def test_fuzz(self):
        rnd = random.Random(1234)
        for i in range(3000):
            p0 = rnd.uniform(-500, 500)
            v0 = rnd.uniform(-80, 80)
            p1 = rnd.uniform(-500, 500)
            vmax = rnd.uniform(1, 100)
            accel = rnd.uniform(10, 5000)
            self.check(p0, v0, p1, vmax, accel)
    def test_unreachable_end_speed(self):
        # The last piece is too short to speed up to seek_speed
        for a, b in (((1., 50.), (31., 30.)), ((1., 80.), (41., 60.))):
            pieces = pmod.plan_profile(0., 0., [a, b], 600.)
            self.assertAlmostEqual(integrate(pieces), b[0], places=5)
            for pc in pieces:
                self.assertLessEqual(abs(pc.a), 600. + 1e-6)
    def test_profile(self):
        pieces = pmod.plan_profile(0., 0., [(400., 100.), (450., 10.)], 1000.)
        self.assertAlmostEqual(integrate(pieces), 450., places=5)
        # never stops at the intermediate point
        t = 0.
        for pc in pieces[:-1]:
            self.assertGreater(abs(pc.end_v()), 1e-6)

######################################################################
# Engine + lane manager in the reactor simulation
######################################################################

def two_heads(states=None, mgr_opts=None, lane_extra=None, staged_pos=500.):
    states = states or {}
    lane_extra = lane_extra or {}
    heads = [('extruder', dict(HEAD_FAST)), ('extruder1', dict(HEAD_FAST))]
    lanes = []
    for name, head, tools, default in (('a0', 'extruder', [0], 'loaded'),
                                       ('b0', 'extruder', [2], 'parked'),
                                       ('a1', 'extruder1', [1], 'loaded'),
                                       ('b1', 'extruder1', [3], 'parked')):
        opts = dict(FAST)
        opts.update({'staged_distance': '500', 'load_distance': '100',
                     'toolhead_offset': '20', 'staged_offset': '5'})
        opts.update(lane_extra.get(name, {}))
        lanes.append((name, head, tools, states.get(name, default), opts))
    mo = {'change_gcode':
          'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}'}
    mo.update(mgr_opts or {})
    return sim.build(heads, lanes, mo, staged_pos=staged_pos)

class EngineSimTest(unittest.TestCase):
    def test_seek_retarget_accuracy(self):
        printer, mgr, path, bgs = two_heads()
        lane = mgr.lanes['b0']
        def main(p):
            op = mgr.stage_lane(lane)
            op.wait(30.)
            return op
        op = sim.run(printer, main)
        self.assertIsNone(op.error)
        self.assertEqual(lane.state, pl.LANE_STAGED)
        tip = path.tip('b0')
        # staged sensor at 500 + staged_offset 5.  The simulated sensor is
        # sampled every 5ms, so allow seek_speed (60mm/s) * 10ms
        self.assertAlmostEqual(tip, 505., delta=0.7)
        self.assertGreaterEqual(bgs['b0'].mover.stats_retargets, 1)
    def test_lookahead_and_chunking(self):
        printer, mgr, path, bgs = two_heads()
        mover = bgs['b1'].mover
        def main(p):
            req = bgs['b1'].move(3000., speed=500., accel=5000.)
            sim.sleep(p, 1.0)
            pend = len(mover.pending)
            req.wait(p.reactor, 30.)
            return pend
        pend = sim.run(printer, main)
        self.assertGreater(pend, 0, "long move should be committed in chunks")
        self.assertAlmostEqual(mover.end_pos, 3000., places=4)
    def test_stop(self):
        printer, mgr, path, bgs = two_heads()
        mover = bgs['b1'].mover
        def main(p):
            req = bgs['b1'].move(3000., speed=300., accel=3000.)
            sim.sleep(p, 1.0)
            mover.stop()
            req.wait(p.reactor, 30.)
            return req
        req = sim.run(printer, main)
        self.assertEqual(req.result, 'stopped')
        self.assertLess(mover.end_pos, 3000.)
        self.assertEqual(mover.end_v, 0.)

class LaneManagerSimTest(unittest.TestCase):
    def test_toolchanger_sequence(self):
        printer, mgr, path, bgs = two_heads()
        log = []
        def main(p):
            mgr.set_sequence([0, 3, 0, 2, 1])
            mgr.current_tool = 0
            mgr.prepare_next()          # what PARALLEL_SET_SEQUENCE does
            sim.sleep(p, 4.0)           # "printing" with T0 on extruder
            for t in (3, 0, 2, 1):
                res = mgr.change_tool(t)
                log.append((t, res, p.objects['toolhead'].extruder.name))
                sim.sleep(p, 4.0)       # print with that tool
            return log
        log = sim.run(printer, main, timeout=200.)
        self.assertEqual(log, [(3, 'fast', 'extruder1'),
                               (0, 'fast', 'extruder'),
                               (2, 'inline', 'extruder'),
                               (1, 'fast', 'extruder1')])
        self.assertEqual(mgr.changes_fast, 3)
        self.assertEqual(mgr.ops_failed, 0, mgr.last_error)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'a1')
        self.assertEqual(mgr.heads['extruder'].loaded_lane.name, 'b0')
        self.assertEqual(mgr.lanes['b1'].state, pl.LANE_PARKED)
        self.assertEqual(mgr.lanes['a0'].state, pl.LANE_PARKED)
        # Filament tips where they should be
        self.assertGreaterEqual(path.tip('a1'), 600.)
        self.assertGreaterEqual(path.tip('b0'), 600.)
        self.assertLess(path.tip('b1'), 500.)
        self.assertLess(path.tip('a0'), 500.)
        # Leased extruder steppers were returned to their owners
        for h in ('extruder', 'extruder1'):
            st = printer.objects[h].extruder_stepper.stepper
            self.assertEqual(st.sk, 'owner_sk')
            self.assertEqual(st.tq, 'owner_tq')
    def test_change_waits_for_preparation(self):
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b1': {'speed': '150'}})
        def main(p):
            mgr.current_tool = 0
            op = mgr.prepare(3)
            self.assertIsNotNone(op)
            res = mgr.change_tool(3)    # immediately - must wait
            return res, op.done
        res, done = sim.run(printer, main)
        self.assertEqual(res, 'fast')
        self.assertTrue(done)
        self.assertEqual(printer.activations, ['extruder1'])
    def test_inline_when_not_prepared(self):
        printer, mgr, path, bgs = two_heads(mgr_opts={'auto_prepare': '0'})
        def main(p):
            mgr.current_tool = 0
            return mgr.change_tool(3)
        res = sim.run(printer, main)
        self.assertEqual(res, 'fast')
        self.assertEqual(mgr.changes_inline, 1)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
    def test_stage_failure_reports_error(self):
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b0': {'staged_distance': '100', 'seek_extra': '10',
                               'retries': '1', 'retry_backoff': '5'}})
        lane = mgr.lanes['b0']
        def main(p):
            op = mgr.stage_lane(lane)
            op.wait(30.)
            return op
        op = sim.run(printer, main)
        self.assertIsNotNone(op.error)
        self.assertEqual(lane.state, pl.LANE_ERROR)
        self.assertTrue(any('failed' in r for r in printer.gcode.responses))
    def test_empty_gate(self):
        printer, mgr, path, bgs = two_heads(states={'b1': 'empty'})
        def main(p):
            mgr.current_tool = 0
            op = mgr.prepare(3)
            op.wait(30.)
            return op
        op = sim.run(printer, main)
        self.assertIn('no filament', op.error)
        self.assertEqual(mgr.lanes['b1'].state, pl.LANE_EMPTY)
        # The target lane is checked before the head is emptied
        self.assertEqual(mgr.lanes['a1'].state, pl.LANE_LOADED)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'a1')

if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING)
    unittest.main(verbosity=2)
