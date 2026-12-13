#!/usr/bin/env python3
# Material aware preloading: temperatures, distances, preheat timing
#
#   python3 test/parallel/test_material.py
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging, os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_harness as sim
from extras import parallel_lanes as pl
from extras import parallel_material
from test_lanes import Gcmd, watch_phase
from test_parallel import two_heads

MATERIALS = {
    'default': {'preheat_time': '30'},
    'PLA': {'print_temp': '215', 'load_temp': '220', 'unload_temp': '200',
            'standby_temp': '150', 'aliases': 'PLA+, Silk PLA',
            'purge_length': '40'},
    'PETG': {'print_temp': '245', 'load_temp': '240', 'unload_temp': '235',
             'standby_temp': '180', 'unload_distance': '80',
             'grip_distance': '25', 'preheat_time': '20'}}

class MaterialTest(unittest.TestCase):
    def build(self, materials=MATERIALS, **kw):
        printer, mgr, path, bgs = two_heads(**kw)
        for name, opts in materials.items():
            parallel_material.ParallelMaterial(sim.FakeConfig(
                printer, 'parallel_material ' + name, opts), mgr.materials)
        # Record every temperature of the parked head
        temps = []
        heater = printer.objects['extruder1'].heater
        orig = heater.set_temp
        def set_temp(t):
            temps.append((printer.reactor.monotonic(), t))
            orig(t)
        heater.set_temp = set_temp
        return printer, mgr, path, heater, temps
    def cmd(self, mgr, name, **params):
        g = Gcmd(**params)
        getattr(mgr.materials, 'cmd_' + name)(g)
        return g
    def material(self, mgr, tool, name, temp=None):
        p = {'T': tool, 'MATERIAL': name}
        if temp is not None:
            p['TEMP'] = temp
        self.cmd(mgr, 'PARALLEL_SET_MATERIAL', **p)
    # Lookup
    def test_names(self):
        printer, mgr, path, heater, temps = self.build()
        for name, expect in (('PLA', 'PLA'), ('pla', 'PLA'),
                             ('silk  pla', 'PLA'), ('Silk_PLA', 'PLA'),
                             ('PLA_Matte', 'PLA'), ('PLA+', 'PLA'),
                             ('PLA-CF', 'PLA'), ('PETG-CF-HF', 'PETG'),
                             ('PA6-GF', 'default'), ('', 'default'),
                             (None, 'default')):
            self.assertEqual(mgr.materials.find(name).name, expect, name)
    def test_duplicate_alias(self):
        bad = dict(MATERIALS, ABS={'aliases': 'PLA+'})
        with self.assertRaises(sim.ConfigError):
            self.build(bad)
    def test_fallback_chain(self):
        # tool > lane config; material > default > head
        printer, mgr, path, heater, temps = self.build(
            lane_extra={'b1': {'material': 'PETG'}})
        m, b1 = mgr.materials, mgr.lanes['b1']
        self.assertEqual(m.describe(b1), ('PETG', 245.))
        self.assertEqual(m.value(b1, 'unload_distance'), 80.)
        self.assertEqual(m.value(b1, 'unload_speed', 15.), 15.)
        self.material(mgr, 3, 'PLA', 208)
        self.assertEqual(m.describe(b1), ('PLA', 208.))
        self.assertEqual(m.value(b1, 'preheat_time'), 30.)
        self.assertEqual(m.describe(mgr.lanes['a0']), ('', 0.))
    def test_without_materials(self):
        # No [parallel_material] at all: the head options are used
        printer, mgr, path, heater, temps = self.build({})
        def main(p):
            op = mgr.prepare(3)
            op.wait()
            return op
        self.assertIsNone(sim.run(printer, main).error)
        self.assertEqual(temps, [])
    # Preload
    def test_preload_temperatures(self):
        # PETG comes out at its temperature, PLA goes in at its own, then
        # the head waits at the PLA standby temperature
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PETG', 250)
        self.material(mgr, 3, 'PLA', 210)
        at = {}
        def main(p):
            op = mgr.prepare(3)
            for phase in ('extruder retract', 'grip'):
                watch_phase(p, op, phase)
                at[phase] = heater.get_temp(p.reactor.monotonic())[0]
            op.wait()
            return op
        self.assertIsNone(sim.run(printer, main).error)
        self.assertGreaterEqual(at['extruder retract'], 230.)
        self.assertGreaterEqual(at['grip'], 215.)
        self.assertEqual([t for e, t in temps], [235., 150.])
        self.assertEqual(mgr.heads['extruder1'].residue, ('PETG', 250.))
    def test_preload_distances(self):
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PETG')
        self.material(mgr, 3, 'PETG')
        def main(p):
            op = mgr.prepare(3)
            op.wait()
            return op
        self.assertIsNone(sim.run(printer, main).error)
        lease = mgr.heads['extruder1'].lease
        self.assertAlmostEqual(lease.total_moved, -80. + 25., delta=0.01)
        self.assertAlmostEqual(path.tip('a1'), 0., delta=1.)
        self.assertAlmostEqual(path.tip('b1'), 645., delta=1.)
    def test_slicer_standby_during_heating(self):
        # "M104 T1 S140" while the head heats up for the unload
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PETG')
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'heat for unload')
            sim.sleep(p, 0.5)
            p.objects['heaters'].set_temperature(heater, 140.)
            op.wait()
            return op
        self.assertIsNone(sim.run(printer, main).error)
        self.assertEqual([t for e, t in temps], [235., 140., 235., 140.])
    # Timing of the upcoming swap
    def run_eta(self, mgr, printer, etas, wait):
        """etas: [(time, tool, eta)]"""
        def main(p):
            t0 = p.reactor.monotonic()
            for t, tool, eta in etas:
                p.reactor.pause(t0 + t)
                self.cmd(mgr, 'PARALLEL_TOOL_ETA', T=tool, ETA=eta)
            p.reactor.pause(t0 + wait)
            return t0
        return sim.run(printer, main, timeout=5000.)
    def test_preheat_time(self):
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PLA', 212)
        t0 = self.run_eta(mgr, printer, [(0., 1, 100.)], 90.)
        self.assertEqual(len(temps), 1)
        self.assertAlmostEqual(temps[0][0] - t0, 70., delta=0.2)
        self.assertEqual(temps[0][1], 212.)
    def test_eta_corrections(self):
        # The print is slower than estimated: later hints move the preheat
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PLA', 212)
        t0 = self.run_eta(mgr, printer,
                          [(0., 1, 60.), (25., 1, 45.), (40., 1, 45.)], 80.)
        self.assertEqual(len(temps), 1)
        self.assertAlmostEqual(temps[0][0] - t0, 55., delta=0.2)
    def test_first_swap_of_a_head_counts(self):
        # T1 and T3 use the same head: do not heat for the later one
        for etas, expect in (([(0., 1, 10.), (0., 3, 18.)], [212.]),
                             ([(0., 3, 18.), (0., 1, 10.)], [250., 212.])):
            printer, mgr, path, heater, temps = self.build()
            self.material(mgr, 1, 'PLA', 212)
            self.material(mgr, 3, 'PETG', 250)
            self.run_eta(mgr, printer, etas, 5.)
            self.assertEqual([t for e, t in temps], expect)
    def test_unused_preheat_cools_down(self):
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PLA', 212)
        self.run_eta(mgr, printer, [(0., 1, 10.)], 1000.)
        self.assertEqual([t for e, t in temps], [212., 150.])
    def test_active_head_is_never_touched(self):
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PLA', 212)
        printer.objects['toolhead'].extruder = printer.objects['extruder1']
        self.run_eta(mgr, printer, [(0., 1, 10.)], 60.)
        self.assertEqual(temps, [])
    def test_preheat_during_preload(self):
        # Swap is so close that the preheat starts during the preload
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PLA')
        self.material(mgr, 3, 'PETG', 248)
        def main(p):
            op = mgr.prepare(3)
            watch_phase(p, op, 'heat for unload')
            self.cmd(mgr, 'PARALLEL_TOOL_ETA', T=3, ETA=10)
            op.wait()
            return op
        self.assertIsNone(sim.run(printer, main).error)
        self.assertEqual(temps[-1][1], 248.)
        self.assertNotIn(180., [t for e, t in temps])   # no standby dip
        self.assertEqual(heater.target, 248.)
    def test_preload_lead_time(self):
        mats = dict(MATERIALS, PETG=dict(MATERIALS['PETG'],
                                         preload_lead_time='60'))
        printer, mgr, path, heater, temps = self.build(mats)
        self.material(mgr, 3, 'PETG')
        started = []
        orig = mgr.start_prepare
        def start_prepare(*a, **k):
            started.append(printer.reactor.monotonic())
            return orig(*a, **k)
        mgr.start_prepare = start_prepare
        def main(p):
            t0 = p.reactor.monotonic()
            self.cmd(mgr, 'PARALLEL_TOOL_ETA', T=3, ETA=100)
            self.assertIsNone(mgr.prepare(3))
            sim.sleep(p, 95.)
            return t0
        t0 = sim.run(printer, main)
        self.assertEqual(len(started), 1)
        self.assertAlmostEqual(started[0] - t0, 40., delta=0.2)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
    def test_explicit_prepare_is_immediate(self):
        mats = {'default': {'preload_lead_time': '10'}}
        printer, mgr, path, heater, temps = self.build(mats)
        def main(p):
            self.cmd(mgr, 'PARALLEL_TOOL_ETA', T=3, ETA=500)
            mgr.cmd_PARALLEL_PREPARE(Gcmd(T=3, WAIT=1))
        sim.run(printer, main)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'b1')
    def test_cancel_clears_the_plan(self):
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 1, 'PLA', 212)
        def main(p):
            self.cmd(mgr, 'PARALLEL_TOOL_ETA', T=1, ETA=40)
            mgr.cmd_PARALLEL_CANCEL(Gcmd())
            sim.sleep(p, 60.)
        sim.run(printer, main)
        self.assertEqual(temps, [])
    # Macro parameters
    def test_arrival_parameters(self):
        keys = ('TOOL', 'MATERIAL', 'TEMP', 'OLD_MATERIAL', 'PURGE_TEMP',
                'PURGE_LENGTH', 'NEW_LANE')
        printer, mgr, path, heater, temps = self.build(mgr_opts={
            'arrival_gcode': 'ARRIVE ' + ' '.join(
                '{{params.%s}}' % k for k in keys)})
        self.material(mgr, 1, 'PETG', 250)
        self.material(mgr, 3, 'PLA', 210)
        sim.run(printer, lambda p: mgr.change_tool(3))
        self.assertEqual(printer.other_lines[-1],
                         'ARRIVE 3 PLA 210.0 PETG 250.0 40.0 1')
    def test_tune(self):
        printer, mgr, path, heater, temps = self.build()
        g = self.cmd(mgr, 'PARALLEL_TUNE', MATERIAL='petg', LOAD_TEMP=255)
        self.assertIn('load_temp: 255', g.responses[0])
        self.material(mgr, 3, 'PETG')
        self.assertEqual(mgr.materials.value(mgr.lanes['b1'], 'load_temp'),
                         255.)
        g = self.cmd(mgr, 'PARALLEL_TUNE', MATERIAL='PETG')
        self.assertIn('unload_distance: 80', g.responses[0])
        with self.assertRaises(sim.CommandError):
            self.cmd(mgr, 'PARALLEL_TUNE', MATERIAL='nope')
    def test_status(self):
        printer, mgr, path, heater, temps = self.build()
        self.material(mgr, 3, 'PETG', 250)
        st = mgr.get_status(0.)['tools']
        self.assertEqual(st['3'], {'material': 'PETG', 'temp': 250.,
                                   'eta': None})

if __name__ == '__main__':
    logging.basicConfig(level=logging.ERROR)
    unittest.main(verbosity=2)
