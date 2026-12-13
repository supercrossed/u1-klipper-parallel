#!/usr/bin/env python3
# MANUAL_STEPPER ... BG=1: background moves of stock [manual_stepper]s
#
#   python3 test/parallel/test_manual.py
#
# run_batch_tests.py proves with the real klippy that the print is not
# disturbed.  Here: who owns the motor, positions, waiting, refusals.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging, os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_harness as sim
from extras import parallel_manual
from extras import parallel_motion as pmod
from test_lanes import Gcmd
from test_parallel import two_heads

class Rail(object):
    def __init__(self, steppers):
        self.steppers = steppers
    def set_trapq(self, tq):
        for s in self.steppers:
            s.set_trapq(tq)
    def set_position(self, pos):
        for s in self.steppers:
            s.set_position(pos)
    def get_commanded_position(self):
        return self.steppers[0].get_commanded_position()

class FakeManual(object):
    """The parts of manual_stepper.py that matter"""
    def __init__(self, names):
        self.steppers = [sim.FakeStepper(n) for n in names]
        self.rail = Rail(self.steppers)
        self.velocity = 50.
        self.accel = 500.
        self.next_cmd_time = 0.
        self.trapq = 'owner_tq'
        self.stock = []
    def cmd(self, gcmd):
        self.stock.append((gcmd.params, self.steppers[0].tq,
                           self.rail.get_commanded_position()))

class ManualTest(unittest.TestCase):
    MAINLINE = False    # older Klipper (U1): the trapq is swapped
    def build(self, names=('ms',)):
        printer, mgr, path, bgs = two_heads()
        ms = FakeManual(names)
        printer.gcode.mux_commands = {
            'MANUAL_STEPPER': ('STEPPER', {'ms': ms.cmd})}
        printer.objects['manual_stepper ms'] = ms
        fm = printer.objects['force_move'] = type('F', (), {})()
        fm.steppers = {'ms': ms.steppers[0]}
        if self.MAINLINE:
            ms.trapq = object()
            ms.commanded_pos = 0.
            for s in ms.steppers:
                s.tq = ms.trapq
        mgr.pm.backend.is_mainline = self.MAINLINE
        parallel_manual.setup(mgr.pm)
        mgr.pm.backend.is_mainline = True
        bg = mgr.pm.manual_steppers['ms']
        for s in ms.steppers:
            s.movers[id(bg.mover.trapq)] = bg.mover
        return printer, mgr.pm, ms, bg
    def send(self, printer, **params):
        g = Gcmd(STEPPER='ms', **params)
        printer.gcode.mux_commands['MANUAL_STEPPER'][1]['ms'](g)
        return g
    def test_absolute_moves(self):
        printer, pm, ms, bg = self.build()
        def main(p):
            self.send(p, BG=1, SET_POSITION=10)
            t0 = p.reactor.monotonic()
            self.send(p, BG=1, MOVE=60)
            self.send(p, BG=1, MOVE=20)
            self.assertEqual(p.reactor.monotonic(), t0)     # never blocks
            self.assertEqual(ms.steppers[0].tq, bg.mover.trapq)
            self.assertTrue(bg.active)
            sim.sleep(p, 5.)
        sim.run(printer, main)
        self.assertEqual(ms.steppers[0].tq, ms.trapq)
        self.assertAlmostEqual(ms.rail.get_commanded_position(), 20.)
        self.assertEqual(ms.stock, [])
        self.assertFalse(bg.active)
    def test_all_steppers_of_a_rail(self):
        printer, pm, ms, bg = self.build(('ms', 'ms1'))
        def main(p):
            self.send(p, BG=1, MOVE=30, WAIT=1)
            sim.sleep(p, 1.)
        sim.run(printer, main)
        for s in ms.steppers:
            self.assertAlmostEqual(s.get_commanded_position(), 30.)
            self.assertEqual(s.tq, ms.trapq)
    def test_stock_command_waits(self):
        printer, pm, ms, bg = self.build()
        def main(p):
            self.send(p, BG=1, MOVE=100)
            self.send(p, MOVE=0)
        sim.run(printer, main)
        params, tq, pos = ms.stock[0]
        self.assertEqual(tq, ms.trapq)
        self.assertAlmostEqual(pos, 100.)
        self.assertGreater(ms.next_cmd_time, 2.)
    def test_waits_for_a_running_stock_move(self):
        # MANUAL_STEPPER SYNC=0 returns while the motor is still moving
        printer, pm, ms, bg = self.build()
        starts = []
        def main(p):
            busy = ms.next_cmd_time = p.reactor.monotonic() + 8.
            self.send(p, BG=1, MOVE=10)
            starts.append(bg.mover.active.start_time - busy)
            sim.sleep(p, 12.)
        sim.run(printer, main)
        self.assertGreaterEqual(starts[0], 0.)
    def test_stop(self):
        printer, pm, ms, bg = self.build()
        def main(p):
            self.send(p, BG=1, MOVE=1000)
            sim.sleep(p, 2.)
            self.send(p, BG=1, STOP=1)
            sim.sleep(p, 3.)
            return ms.rail.get_commanded_position()
        pos = sim.run(printer, main)
        self.assertGreater(pos, 50.)
        self.assertLess(pos, 200.)
        self.assertFalse(bg.active)
    def test_lease_waits(self):
        # The same motor is also a 'lease' lane
        printer, pm, ms, bg = self.build()
        lease = pm.get_lease('ms')
        def main(p):
            self.send(p, BG=1, MOVE=50)
            lease.acquire()
            self.assertAlmostEqual(lease.saved_pos, 50.)
            with self.assertRaisesRegex(sim.CommandError, 'in use'):
                self.send(p, BG=1, MOVE=0)
            lease.release()
            self.send(p, BG=1, MOVE=0, WAIT=1)
            sim.sleep(p, 1.)
        sim.run(printer, main)
        self.assertAlmostEqual(ms.rail.get_commanded_position(), 0.)
    def test_refusals(self):
        printer, pm, ms, bg = self.build()
        def main(p):
            for params in ({'STOP_ON_ENDSTOP': 1, 'MOVE': 5}, {'AT': 'x'}):
                with self.assertRaises(sim.CommandError):
                    self.send(p, BG=1, **params)
            ms.axis_gcode_id = 'A'
            with self.assertRaisesRegex(sim.CommandError, 'G-Code axis'):
                self.send(p, BG=1, MOVE=5)
        sim.run(printer, main)

class ManualTestMainline(ManualTest):
    MAINLINE = True     # current Klipper: shared trapq, commanded_pos
    def test_position_of_the_stock_code(self):
        printer, pm, ms, bg = self.build()
        def main(p):
            self.send(p, BG=1, MOVE=100, WAIT=1)
            self.send(p, MOVE=0)
            self.assertAlmostEqual(ms.commanded_pos, 100.)
            self.send(p, BG=1, SET_POSITION=7)
            self.assertAlmostEqual(ms.commanded_pos, 7.)
            self.send(p, BG=1, MOVE=9, WAIT=1)
            sim.sleep(p, 1.)
            self.assertAlmostEqual(ms.commanded_pos, 9.)
        sim.run(printer, main)
    def test_start_behind_unsent_stock_steps(self):
        # The stepper itself is still at 0, the stock move ends at 40
        printer, pm, ms, bg = self.build()
        def main(p):
            busy = ms.next_cmd_time = p.reactor.monotonic() + 8.
            ms.commanded_pos = 40.
            self.assertTrue(bg.stock_steps_due())
            self.send(p, BG=1, MOVE=50)
            self.assertAlmostEqual(bg.mover.active.start_pos, 40.)
            self.assertGreaterEqual(bg.mover.active.start_time, busy)
            sim.sleep(p, 12.)
        sim.run(printer, main)
        self.assertAlmostEqual(ms.commanded_pos, 50.)

if __name__ == '__main__':
    logging.basicConfig(level=logging.ERROR)
    unittest.main(verbosity=2)
