#!/usr/bin/env python3
# Tool change details: errors, print end, slicer parameters, the U1 heater
# queue, tip shaping, the plan after a restart, temperatures
#
#   python3 test/parallel/test_change.py
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import json, logging, os, shutil, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_harness as sim
from extras import parallel_lanes as pl
from test_lanes import Gcmd, watch_phase
from test_parallel import two_heads, FAST, HEAD_FAST

class CodedError(sim.CommandError):
    """gcode.CommandError of the U1 (a CodedException)"""
    def __init__(self, message, action='cancel'):
        sim.CommandError.__init__(self, message)
        self.action = action

def quiet(func, *args):
    logging.disable(logging.CRITICAL)
    try:
        return func(*args)
    finally:
        logging.disable(logging.NOTSET)

class FailedChangeTest(unittest.TestCase):
    def failed_change(self):
        printer, mgr, path, bgs = two_heads(
            mgr_opts={'wait_timeout': '1'}, lane_extra={'b1': {'speed': '5'}})
        return printer, mgr
    def test_u1_pauses(self):
        printer, mgr = self.failed_change()
        printer.command_error = CodedError
        def main(p):
            try:
                mgr.cmd_PARALLEL_TOOL_CHANGE(Gcmd(T=3))
            except CodedError as e:
                return e
        e = quiet(sim.run, printer, main)
        self.assertEqual(e.action, 'pause')
        self.assertEqual(printer.activations, [])
    def test_other_errors_keep_their_action(self):
        printer, mgr = self.failed_change()
        def change_tool(tool, gcmd=None):
            raise CodedError("pick failed", action='none')
        mgr.change_tool = change_tool
        def main(p):
            try:
                mgr.cmd_PARALLEL_TOOL_CHANGE(Gcmd(T=3))
            except CodedError as e:
                return e
        self.assertEqual(sim.run(printer, main).action, 'none')
    def test_current_klipper(self):
        # No action: the print stops
        printer, mgr = self.failed_change()
        def main(p):
            with self.assertRaises(sim.CommandError) as cm:
                mgr.cmd_PARALLEL_TOOL_CHANGE(Gcmd(T=3))
            return cm.exception
        e = quiet(sim.run, printer, main)
        self.assertFalse(hasattr(e, 'action'))

class WaitTest(unittest.TestCase):
    def test_timeout_without_error(self):
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b0': {'speed': '5'}})
        def main(p):
            mgr.stage_lane(mgr.lanes['b0'])
            mgr.cmd_PARALLEL_WAIT(Gcmd(TIMEOUT=1, ERROR=0))
            with self.assertRaises(sim.CommandError):
                mgr.cmd_PARALLEL_WAIT(Gcmd(TIMEOUT=1))
        sim.run(printer, main)
        self.assertTrue(any('Timeout waiting for stage b0' in r
                            for r in printer.gcode.responses))
    def test_one_timeout_for_all(self):
        # b0 needs about 7 s, b1 much longer: TIMEOUT is not applied to
        # each of them
        printer, mgr, path, bgs = two_heads(
            lane_extra={'b0': {'speed': '100'}, 'b1': {'speed': '5'}})
        def main(p):
            mgr.stage_lane(mgr.lanes['b0'])
            mgr.stage_lane(mgr.lanes['b1'])
            start = printer.reactor.monotonic()
            mgr.cmd_PARALLEL_WAIT(Gcmd(TIMEOUT=10, ERROR=0))
            return printer.reactor.monotonic() - start
        elapsed = sim.run(printer, main)
        self.assertAlmostEqual(elapsed, 10., delta=0.5)
        self.assertTrue(any('Timeout waiting for stage b1' in r
                            for r in printer.gcode.responses))

class PrintEndMacroTest(unittest.TestCase):
    """_PRINT_END_PARALLEL runs before the end G-code of the printer"""
    def render(self, busy, homed="xyz"):
        import configparser, jinja2
        cfg = configparser.RawConfigParser(strict=False)
        cfg.read(os.path.join(HERE, '..', '..', 'config', 'parallel', 'core',
                              'macros.cfg'))
        env = jinja2.Environment('{%', '%}', '{', '}')
        template = env.from_string(
            cfg.get('gcode_macro _PRINT_END_PARALLEL', 'gcode'))
        class Coord(object):
            def __init__(self, z):
                self.z = z
        printer = {
            'parallel_lanes': {
                'heads': {'extruder1': {'busy': busy}},
                'lanes': {'a1': {'busy': False}}},
            'toolhead': {'extruder': 'extruder', 'homed_axes': homed,
                         'position': Coord(10.), 'axis_maximum': Coord(270.)},
            'extruder': {'can_extrude': True},
            'gcode_macro _PARALLEL_VARS': {'park_at_end': True}}
        out = template.render(printer=printer)
        return [l.strip() for l in out.splitlines()
                if l.strip() and not l.strip().startswith('#')]
    def test_idle(self):
        self.assertEqual(self.render(False), [
            'PARALLEL_CANCEL PLAN=1', 'PARALLEL_UNSTAGE_ALL WAIT=0',
            'PARALLEL_SYNC_MMU'])
    def test_busy(self):
        lines = self.render(True)
        self.assertEqual(lines[:6], [
            'PARALLEL_CANCEL PLAN=1', 'SAVE_GCODE_STATE NAME=parallel_end',
            'G91', 'G1 E-2 F1800', 'G1 Z5 F900',
            'RESTORE_GCODE_STATE NAME=parallel_end'])
        self.assertIn('PARALLEL_WAIT TIMEOUT=120 ERROR=0', lines)
        self.assertNotIn('G1 Z5 F900', self.render(True, homed="xy"))

class PurgeLengthTest(unittest.TestCase):
    def test_slicer_value_wins(self):
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'arrival_gcode': 'ARRIVE {{params.TOOL}} {{params.PURGE_LENGTH}}'})
        def main(p):
            mgr.cmd_PARALLEL_TOOL_CHANGE(Gcmd(T=3, PURGE_LENGTH='83.5'))
            mgr.cmd_PARALLEL_TOOL_CHANGE(Gcmd(T=0))
            self.assertIsNone(mgr.purge_length)
        sim.run(printer, main)
        arrive = [l for l in printer.other_lines if l.startswith('ARRIVE')]
        self.assertEqual(arrive, ['ARRIVE 3 83.5', 'ARRIVE 0 -1.0'])

class U1HeaterQueueTest(unittest.TestCase):
    """The U1 heats two nozzles at the same time.  Background heat must
    never keep the printing toolhead waiting."""
    def build(self):
        names = ('extruder', 'extruder1', 'extruder2')
        heads = []
        for n in names:
            h = dict(HEAD_FAST)
            h['idle_unload_temp'] = '220'
            heads.append((n, h))
        lanes = []
        for i, n in enumerate(names):
            opts = dict(FAST)
            opts.update({'staged_distance': '500', 'load_distance': '100',
                         'toolhead_offset': '20', 'staged_offset': '5'})
            lanes.append(('a%d' % i, n, [i], 'loaded', dict(opts)))
            lanes.append(('b%d' % i, n, [i + 3], 'parked', dict(opts)))
        def setup(printer):
            printer.objects['heaters'] = sim.FakeU1Heaters(printer)
        printer, mgr, path, bgs = sim.build(heads, lanes, {
            'change_gcode': 'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}'},
            setup=setup)
        return printer, mgr
    def test_printing_toolhead_never_waits(self):
        printer, mgr = self.build()
        pheaters = printer.objects['heaters']
        printing = printer.objects['extruder'].heater
        def main(p):
            ops = [mgr.prepare(4), mgr.prepare(5)]
            watch_phase(p, ops[0], 'heat for unload')
            watch_phase(p, ops[1], 'heat for unload')
            sim.sleep(p, 0.5)
            # Only one background heater: a slot stays free
            self.assertEqual(len(pheaters.active_heating_extruders), 1)
            pheaters.set_temperature(printing, 250.)
            self.assertEqual(printing.target, 250.)
            for op in ops:
                op.wait()
            return ops
        ops = sim.run(printer, main, timeout=3000.)
        for op in ops:
            self.assertIsNone(op.error)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
        self.assertEqual(mgr.heads['extruder2'].loaded_lane.name, 'b2')
        self.assertEqual(mgr.deferred_heat, {})
    def test_background_heater_gives_its_slot_back(self):
        # The slicer preheats a parked toolhead, a preload heats another
        printer, mgr = self.build()
        pheaters = printer.objects['heaters']
        printing = printer.objects['extruder'].heater
        other = printer.objects['extruder2'].heater
        bg = printer.objects['extruder1'].heater
        def main(p):
            op = mgr.prepare(4)
            watch_phase(p, op, 'heat for unload')
            pheaters.set_temperature(other, 200.)
            self.assertEqual(sorted(pheaters.active_heating_extruders),
                             ['extruder1', 'extruder2'])
            pheaters.set_temperature(printing, 250.)
            self.assertEqual(printing.target, 250.)
            self.assertIn(bg, mgr.deferred_heat)
            op.wait()
            return op
        op = sim.run(printer, main, timeout=3000.)
        self.assertIsNone(op.error)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
    def test_slot_given_back_during_m109(self):
        # The U1 waits for the temperature inside set_temperature(): the
        # background heater holds its temperature during that time and
        # its heat waits (and so does the timeout of the operation)
        printer, mgr = self.build()
        pheaters = printer.objects['heaters']
        printing = printer.objects['extruder'].heater
        other = printer.objects['extruder2'].heater
        bg = printer.objects['extruder1'].heater
        targets = []
        def sample(eventtime):
            targets.append((bg.target, bg in mgr.deferred_heat))
            return eventtime + 0.25
        def main(p):
            op = mgr.prepare(4)
            watch_phase(p, op, 'heat for unload')
            sim.sleep(p, 1.)
            pheaters.set_temperature(other, 200.)
            timer = p.reactor.register_timer(sample, p.reactor.NOW)
            pheaters.set_temperature(printing, 250., True)
            p.reactor.unregister_timer(timer)
            self.assertAlmostEqual(printing.get_temp(
                p.reactor.monotonic())[0], 250., delta=2.)
            op.wait()
            return op
        op = sim.run(printer, main, timeout=3000.)
        self.assertIsNone(op.error)
        self.assertTrue(targets)
        held = [t for t, deferred in targets if deferred]
        self.assertTrue(held)
        self.assertGreater(min(held), 25.)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
        self.assertEqual(mgr.deferred_heat, {})
    def test_cool_down_cancels_deferred_heat(self):
        # A preheat that still waits for a slot is dropped: it must not
        # heat the toolhead later
        printer, mgr = self.build()
        pheaters = printer.objects['heaters']
        other = printer.objects['extruder2'].heater
        bg = printer.objects['extruder1'].heater
        def main(p):
            pheaters.set_temperature(other, 200.)
            mgr.heads['extruder1'].request_temp(230.)
            self.assertEqual(mgr.deferred_heat.get(bg), 230.)
            # A lower request does not lower the waiting one
            mgr.heads['extruder1'].request_temp(200.)
            self.assertEqual(mgr.deferred_heat.get(bg), 230.)
            mgr.heads['extruder1'].cool_to(0.)
            self.assertNotIn(bg, mgr.deferred_heat)
            sim.sleep(p, 30.)
        sim.run(printer, main, timeout=3000.)
        self.assertEqual(bg.target, 0.)
    def test_current_klipper_unchanged(self):
        printer, mgr, path, bgs = two_heads()
        self.assertIsNone(mgr._heater_slots())
        self.assertFalse(mgr._must_defer_heat(
            printer.objects['extruder1'].heater, 250.))

class TipShapingTest(unittest.TestCase):
    def unload(self, head_opts=None, stop=None):
        printer, mgr, path, bgs = two_heads()
        head = mgr.heads['extruder1']
        for k, v in (head_opts or {}).items():
            setattr(head, k, v)
        phases = []
        def main(p):
            t0 = path.tip('a1')
            op = mgr.prepare(3)
            while not op.done:
                if op.phase not in phases:
                    phases.append(op.phase)
                if stop is not None and stop in op.phase:
                    sim.sleep(p, 0.02)
                    op.cancel_requested = True
                p.reactor.pause(p.reactor.monotonic() + 0.005)
            return op, t0 - path.tip('a1')
        op, moved = quiet(sim.run, printer, main)
        return op, head, phases
    def test_tip_before_the_pull(self):
        op, head, phases = self.unload()
        self.assertIsNone(op.error)
        self.assertLess(phases.index('tip shaping'),
                        phases.index('extruder retract'))
        # Counted in the unload distance: 60 in all, then the grip of b1
        self.assertAlmostEqual(head.lease.total_moved, -60. + 15., delta=0.01)
    def test_off(self):
        op, head, phases = self.unload({'idle_unload_tip_moves': []})
        self.assertNotIn('tip shaping', phases)
        self.assertAlmostEqual(head.lease.total_moved, -60. + 15., delta=0.01)
    def test_not_for_a_cut(self):
        op, head, phases = self.unload({'idle_unload': 'cut', 'cut': True})
        self.assertNotIn('tip shaping', phases)
    def test_aborted_tip_is_counted(self):
        head_opts = {'idle_unload_tip_moves': [(-10., 5.)]}
        op, head, phases = self.unload(head_opts, stop='tip shaping')
        self.assertEqual(op.error, 'cancelled')
        self.assertGreater(head.pulled, 0.)
        self.assertLess(head.pulled, 10.01)
    def test_option(self):
        printer, mgr, path, bgs = two_heads()
        cfg = sim.FakeConfig(printer, 'parallel_head x', {})
        self.assertEqual(pl.parse_tip_moves(cfg, '-2:30, 1:10,'),
                         [(-2., 30.), (1., 10.)])
        self.assertEqual(pl.parse_tip_moves(cfg, ''), [])
        for bad in ('-2', '-2:0', 'a:b'):
            with self.assertRaises(sim.ConfigError):
                pl.parse_tip_moves(cfg, bad)

class FakeVirtualSD(object):
    """The power loss part of the U1's virtual_sdcard"""
    def __init__(self):
        self.lines = 120
        self.pl_next_save_line = 500

class FakePrintStats(object):
    def __init__(self, filename):
        self.filename = filename

class PlanTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, 'lanes.json')
    def tearDown(self):
        shutil.rmtree(self.dir)
    def build(self, filename):
        printer, mgr, path, bgs = two_heads(
            mgr_opts={'state_file': self.path})
        printer.objects['print_stats'] = FakePrintStats(filename)
        return printer, mgr
    def first_print(self):
        printer, mgr = self.build('cube.gcode')
        vsd = printer.objects['virtual_sdcard'] = FakeVirtualSD()
        def main(p):
            mgr.cmd_PARALLEL_SET_SEQUENCE(Gcmd(SEQ='0,3,0,1', PREPARE=0))
            mgr.materials.cmd_PARALLEL_SET_MATERIAL(Gcmd(
                T=3, MATERIAL='PETG', TEMP=245))
            mgr.change_tool(0)
            mgr.change_tool(3)
            sim.sleep(p, 2.)
        sim.run(printer, main)
        return vsd
    def test_power_loss_snapshot(self):
        vsd = self.first_print()
        self.assertEqual(vsd.pl_next_save_line, 120)
    def test_restored_for_the_same_file(self):
        self.first_print()
        printer, mgr = self.build('cube.gcode')
        self.assertEqual(mgr.sequence, [])
        def main(p):
            mgr.change_tool(0)
        sim.run(printer, main)
        self.assertEqual((mgr.sequence, mgr.seq_index), ([0, 3, 0, 1], 2))
        self.assertEqual(mgr.next_tools(), [1])
        self.assertEqual(mgr.materials.describe(mgr.lanes['b1'], 3),
                         ('PETG', 245.))
    def test_not_for_another_file(self):
        self.first_print()
        printer, mgr = self.build('other.gcode')
        sim.run(printer, lambda p: mgr.change_tool(0))
        self.assertEqual(mgr.sequence, [])
        self.assertIsNone(mgr.saved_plan)
    def test_not_after_the_end(self):
        self.first_print()
        printer, mgr = self.build('cube.gcode')
        def main(p):
            mgr.cmd_PARALLEL_CANCEL(Gcmd(PLAN=1))
            sim.sleep(p, 2.)
        sim.run(printer, main)
        with open(self.path) as f:
            self.assertIsNone(json.load(f)['plan'])
        printer, mgr = self.build('cube.gcode')
        sim.run(printer, lambda p: mgr.change_tool(0))
        self.assertEqual(mgr.sequence, [])

class TemperatureTest(unittest.TestCase):
    def test_never_zero(self):
        printer, mgr, path, bgs = two_heads(mgr_opts={
            'arrival_gcode': 'ARRIVE {{params.TEMP}} {{params.PURGE_TEMP}}'})
        mgr.heads['extruder1'].idle_load_temp = 230.
        sim.run(printer, lambda p: mgr.change_tool(3))
        arrive = [l for l in printer.other_lines if l.startswith('ARRIVE')]
        self.assertEqual(arrive, ['ARRIVE 230.0 230.0'])
        warnings = [r for r in printer.gcode.responses
                    if 'no print temperature' in r]
        self.assertEqual(len(warnings), 1)

class U1ToolIndexTest(unittest.TestCase):
    """SM_PRINT_PREEXTRUDE_FILAMENT INDEX= goes through the tool map of the
    U1"""
    class TaskConfig(object):
        def __init__(self, table):
            self.print_task_config = {'extruder_map_table': table}
    def index(self, table, tool, head='extruder1'):
        printer, mgr, path, bgs = two_heads()
        if table is not None:
            printer.objects['print_task_config'] = self.TaskConfig(table)
        return mgr._u1_tool_index(mgr.heads[head], tool)
    def test_index(self):
        self.assertEqual(self.index(None, 5), 5)
        self.assertEqual(self.index([0, 1, 2, 3, 1, 1], 5), 5)
        # Not synced: T5 would pick up toolhead 0
        self.assertEqual(self.index([0, 1, 2, 3, 0, 0], 5), 1)
        self.assertEqual(self.index([0, 0, 0, 0], 5), -1)

if __name__ == '__main__':
    logging.basicConfig(level=logging.ERROR)
    unittest.main(verbosity=2)
