#!/usr/bin/env python3
# The engine with Klipper's real MCU_stepper and C helper
#
#   python3 test/parallel/test_real_stepper.py
#
# The other tests use stand-ins for both, and klippy's batch mode skips
# every wait.  This one has the real step generation and a virtual clock, so
# it finds an engine that waits for itself.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging, os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
KLIPPY = os.path.abspath(os.path.join(HERE, '..', '..', 'klippy'))
sys.path.insert(0, HERE)
sys.path.insert(0, KLIPPY)
import make_test_dict
try:
    make_test_dict.build_c_helper(KLIPPY)
    import chelper
    chelper.get_ffi()
except Exception as e:
    if os.name == 'posix':
        raise
    print("SKIPPED, no C helper: %s" % (e,))
    sys.exit(0)
import sim_harness as sim           # replaces chelper by a stand-in
sys.modules['chelper'] = chelper
import stepper
from extras import parallel_motion as pmod
pmod.chelper = chelper

FREQ = 16e6
STEP_DIST = .00155

class Mcu(sim.FakeMcu):
    def __init__(self, printer):
        sim.FakeMcu.__init__(self, printer.reactor)
        self.printer = printer
        self.oids = 0
    def get_printer(self):
        return self.printer
    def create_oid(self):
        self.oids += 1
        return self.oids
    def register_config_callback(self, cb):
        pass
    def register_stepqueue(self, sq):
        pass
    def print_time_to_clock(self, print_time):
        return int(print_time * FREQ)
    def seconds_to_clock(self, time):
        return int(time * FREQ)

class Toolhead(object):
    """What the engine uses of the U1's toolhead"""
    def __init__(self, printer):
        self.reactor = printer.reactor
        self.step_generators = []
        self.min_restart_time = self.last_flush_time = 0.
        self.clear_history_time = self.print_time = 0.
        self.kin_flush_delay = .001
        self.lookahead = sim.FakeLookahead()
        self.extruder = None
        self.lead = .3
        self.reactor.register_timer(self._flush, self.reactor.NOW)
    def _flush(self, eventtime):
        for sg in self.step_generators:
            sg(eventtime + self.lead)
        self.last_flush_time = eventtime + self.lead
        return eventtime + .05
    def note_mcu_movequeue_activity(self, mq_time):
        pass
    def get_extruder(self):
        return self.extruder
    def set_extruder(self, extruder, extrude_pos):
        self.extruder = extruder

class Extruder(object):
    def __init__(self, name, st):
        self.name = name
        self.extruder_stepper = sim.FakeExtruderStepper(st)
    def get_heater(self):
        return None

class Config(object):
    def __init__(self, printer):
        self.printer = printer
    def get_printer(self):
        return self.printer

class Request(pmod.MotionRequest):
    def __init__(self, kind='move', **kw):
        opts = {'relative': True, 'speed': 20., 'accel': 500.}
        opts.update(kw)
        pmod.MotionRequest.__init__(self, kind, **opts)

class RealStepperTest(unittest.TestCase):
    def setUp(self):
        stepper.MCU_stepper._query_mcu_position = lambda s: None
        self.printer = p = sim.FakePrinter()
        p.mcu = p.objects['mcu'] = Mcu(p)
        self.toolhead = p.objects['toolhead'] = Toolhead(p)
        p.load_object = lambda config, name, default=None: default
        self.pm = pmod.PrinterParallelMotion(Config(p))
        p.objects['parallel_motion'] = self.pm
        self.stepper = st = self.make_stepper(p, 'extruder1')
        self.owner_tq = st.get_trapq()
        p.objects['extruder1'] = Extruder('extruder1', st)
        self.start_pos = st.get_mcu_position()
        p.send_event('klippy:connect')
        p.send_event('klippy:ready')
        self.lease = self.pm.get_lease('extruder1')
    def make_stepper(self, p, name):
        pins = [{'chip': p.mcu, 'pin': pin, 'invert': 0}
                for pin in ('PA1', 'PA2')]
        st = stepper.MCU_stepper(name, pins[0], pins[1], STEP_DIST * 3200.,
                                 3200)
        st.setup_itersolve('cartesian_stepper_alloc', b'x')
        ffi, lib = chelper.get_ffi()
        lib.stepcompress_fill(st._stepqueue, int(25e-6 * FREQ), 1, 2)
        st.set_trapq(ffi.gc(lib.trapq_alloc(), lib.trapq_free))
        st.set_position((0., 0., 0.))
        return st
    def moved(self):
        """Real steps of the motor, in mm"""
        steps = self.stepper.get_mcu_position() - self.start_pos
        return steps * STEP_DIST
    def test_lease_and_release(self):
        # v0.1.1 waited 300 s for itself here, then failed
        def main(p):
            t0 = p.reactor.monotonic()
            self.lease.acquire().submit(Request(target=-40.))
            self.lease.release()
            return p.reactor.monotonic() - t0
        self.assertLess(sim.run(self.printer, main), 4.)
        self.assertFalse(self.lease.active)
        self.assertAlmostEqual(self.moved(), -40., delta=.01)
        self.assertEqual(self.stepper.get_trapq(), self.owner_tq)
        self.assertEqual(self.lease.owner_waits, 0)
    def test_owner_has_to_wait(self):
        # The owner stops the background move and waits only for the
        # committed motion
        def main(p):
            self.lease.acquire().submit(Request(target=40.))
            self.pm._auto_release(self.lease)
            sim.sleep(p, .5)
            t0 = p.reactor.monotonic()
            self.stepper.set_position((0., 0., 0.))
            return self.moved(), p.reactor.monotonic() - t0
        moved, waited = sim.run(self.printer, main)
        self.assertGreater(moved, 1.)
        self.assertLess(moved, 40.)
        self.assertLess(waited, 2.)
        self.assertEqual(self.lease.owner_waits, 1)
        self.assertAlmostEqual(self.lease.total_moved, moved, delta=.01)
        self.assertEqual(self.stepper.get_trapq(), self.owner_tq)
    def test_forced_take_back_blocks_the_job(self):
        # The job does not stop in time: the owner takes the stepper by
        # force, and the job can not borrow it again while it runs
        running = [True]
        self.lease.holders.append(lambda: running[0])
        reactor = self.printer.reactor
        def main(p):
            sim.sleep(p, .1)
            before = len(reactor._timers)
            self.lease.acquire().submit(Request(target=400., speed=5.))
            sim.sleep(p, .5)
            self.stepper.set_position((0., 0., 0.))
            errors = []
            try:
                self.lease.acquire()
            except sim.CommandError as e:
                errors.append(e)
            tq = self.stepper.get_trapq()
            running[0] = False
            sim.sleep(p, 1.)
            return errors, tq, before, len(reactor._timers)
        errors, tq, before, after = sim.run(self.printer, main)
        self.assertEqual(len(errors), 1)
        self.assertEqual(tq, self.owner_tq)
        self.assertEqual(self.stepper.get_trapq(), self.owner_tq)
        self.assertFalse(self.lease.active)
        self.assertIsNone(self.lease.taken_back)
        self.assertIsNone(self.lease.mover.lock_reason)
        self.assertEqual(after, before)
    def test_short_commit_horizon(self):
        # Pieces are split at the step generation time plus chunk_time
        mover = self.lease.mover
        worst = []
        def hook(sg):
            if mover.pending:
                worst.append(mover.end_time - sg)
        self.toolhead.step_generators.append(hook)
        def main(p):
            self.lease.acquire().submit(Request(target=200., speed=50.))
            self.lease.release()
        sim.run(self.printer, main)
        self.assertAlmostEqual(self.moved(), 200., delta=.01)
        self.assertLess(max(worst), .001 + pmod.CHUNK_TIME_TH
                        + pmod.MIN_PIECE_TIME + 1e-6)
    def test_unsupported_toolhead(self):
        # A Klipper whose toolhead lacks an internal we use fails at start
        del self.toolhead.min_restart_time
        with self.assertRaises(sim.ConfigError) as cm:
            self.pm.backend._connect()
        self.assertIn('min_restart_time', str(cm.exception))
    def test_auto_release_timer_is_removed(self):
        reactor = self.printer.reactor
        def main(p):
            sim.sleep(p, .1)    # the pause timer of this greenlet
            before = len(reactor._timers)
            self.lease.acquire().submit(Request(target=10.))
            self.pm._auto_release(self.lease)
            sim.sleep(p, 5.)
            return before, len(reactor._timers)
        before, after = sim.run(self.printer, main)
        self.assertFalse(self.lease.active)
        self.assertEqual(before, after)
    def test_step_generation_jumps_ahead(self):
        # G4 on the older toolhead: step generation jumps seconds ahead in
        # one go.  Every step is still generated exactly once.
        def main(p):
            self.lease.acquire().submit(Request(target=300., speed=40.))
            sim.sleep(p, 2.)
            self.toolhead.lead = 6.
            sim.sleep(p, 1.)
            self.toolhead.lead = .3
            self.lease.release()
        sim.run(self.printer, main)
        self.assertAlmostEqual(self.moved(), 300., delta=.01)
        self.assertGreater(self.lease.mover.fell_behind, 0)
    def test_activation_waits_for_a_long_move(self):
        def main(p):
            self.lease.acquire().submit(Request(target=100., speed=2.))
            self.pm._auto_release(self.lease)
            sim.sleep(p, 1.)
            self.toolhead.set_extruder(p.objects['extruder1'], 0.)
            return self.moved()
        self.assertAlmostEqual(sim.run(self.printer, main), 100., delta=.01)
    def test_stop_before_a_delayed_start(self):
        def main(p):
            mover = self.lease.acquire()
            req = Request(target=100., speed=80.)
            pmod.submit_request(self.pm, mover, req, False, 20.)
            sim.sleep(p, 1.)
            mover.stop()
            sim.sleep(p, 25.)
            return req
        self.assertEqual(sim.run(self.printer, main).result, 'stopped')
        self.assertEqual(self.moved(), 0.)
    def test_delayed_start(self):
        def main(p):
            mover = self.lease.acquire()
            req = Request(target=100., speed=80.)
            pmod.submit_request(self.pm, mover, req, False, 20.)
            sim.sleep(p, 19.)
            before = self.moved()
            req.wait(p.reactor)
            self.lease.release()
            return before
        self.assertEqual(sim.run(self.printer, main), 0.)
        self.assertAlmostEqual(self.moved(), 100., delta=.01)
    def test_shutdown_ends_every_wait(self):
        def main(p):
            mover = self.lease.acquire()
            reqs = [Request(target=400.), Request(target=10.)]
            for req in reqs:
                mover.submit(req)
            def shutdown(eventtime):
                p.shutdown_state = True
                p.send_event('klippy:shutdown')
                return p.reactor.NEVER
            p.reactor.register_timer(shutdown, p.reactor.monotonic() + 2.)
            for req in reqs:
                req.wait(p.reactor, timeout=None)
            return reqs
        reqs = sim.run(self.printer, main)
        self.assertEqual([r.result for r in reqs], ['cancelled'] * 2)
    def test_sensor_after_stop(self):
        # The sensor triggers while the motor brakes: STOP still wins
        def main(p):
            sensor = sim.SimSensor(p, 's')
            mover = self.lease.acquire()
            req = Request('seek', target=600., speed=80., accel=800.,
                          seek_speed=80., sensor=sensor, trigger_offset=100.)
            mover.submit(req)
            sim.sleep(p, 2.)
            mover.stop()
            end = mover.get_commanded_end()
            sensor._set_state(p.reactor.monotonic(), True)
            req.wait(p.reactor)
            return end, mover.end_pos
        end, real_end = sim.run(self.printer, main)
        self.assertAlmostEqual(end, real_end, places=3)

if __name__ == '__main__':
    logging.basicConfig(level=logging.ERROR)
    unittest.main(verbosity=2)
