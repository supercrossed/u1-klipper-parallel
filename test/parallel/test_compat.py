#!/usr/bin/env python3
# Tests of the Snapmaker U1, AFC and Happy Hare integration
#
#   python3 test/parallel/test_compat.py
#
# The fake frameworks follow the real load sequences: what they believe
# about the filament position plus the moves they make has to match where
# the (simulated) filament really is.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import logging, os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_harness as sim
from extras import parallel_compat
from extras import parallel_lanes as pl
from extras import parallel_motion as pmod
from extras import parallel_sensor
from test_lanes import Gcmd, watch_phase
from test_parallel import FAST, HEAD_FAST

REF = 300.          # position of the hub / gate sensor
TOOLHEAD = 600.
SWITCH = 5.         # load switch of a lane: AFC_EMU rests 5 mm behind it

def build_framework(driver, setup, names, lane_opts=None, mgr_opts=None):
    """Two heads.  names: [(lane, head, tools, state)], every lane leases
    the stepper object '<driver> <lane>' that setup() has created."""
    heads = [(h, dict(HEAD_FAST)) for h in sorted(
        set(['extruder', 'extruder1'] + [n[1] for n in names]))]
    lanes = []
    for i, (name, head, tools, state) in enumerate(names):
        o = dict(FAST, driver=driver, staged_distance='450',
                 load_distance='150', toolhead_offset='20')
        o['lease_stepper'] = 'drv %s' % (name,)
        if driver == 'happy_hare':
            o['hh_gate'] = str(i)
        for k, v in (lane_opts or {}).items():
            if v is None:
                o.pop(k, None)      # not set in the config
            else:
                o[k] = v
        if name == 'spool':     # a head without MMU
            o['driver'] = 'lease'
        lanes.append((name, head, tools, state, o))
    mo = {'change_gcode':
          'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}'}
    mo.update(mgr_opts or {})
    def full_setup(printer):
        fm = printer.objects['force_move'] = type('ForceMove', (), {})()
        fm.steppers = {'drv ' + n[0]: sim.FakeStepper('drv ' + n[0])
                       for n in names}
        setup(printer)
    printer, mgr, path, bgs = sim.build(
        heads, lanes, mo, staged_pos=450., toolhead_pos=TOOLHEAD,
        use_sensors=False, setup=full_setup)
    for lane in mgr.lanes.values():
        path.lanes[lane.name]['lease'] = lane.motor.lease
    return printer, mgr, path

######################################################################
# AFC
######################################################################

class AfcStatus(object):
    def __init__(self, value):
        self.value = value

class FakeHub(object):
    def __init__(self, printer, virtual=False):
        self.printer = printer
        self.lanes = {}
        self.virtual = virtual
        self.afc_bowden_length = TOOLHEAD - REF - 20.
        self.hub_clear_move_dis = 5. if virtual else 65.
    def is_virtual_pin(self):
        return self.virtual
    @property
    def state(self):
        # AFC_hub.state: a virtual hub is "any load switch of its lanes"
        if self.virtual:
            return any(o.raw_load_state for o in self.lanes.values())
        path = self.printer.path
        return any(path.tip(n) + o.framework_moved >= REF
                   for n, o in self.lanes.items())

class FakeAfcUnit(object):
    def __init__(self):
        self.name = 'unit'
        self.moves = []
    def load_then_home(self, cur_lane, distance, assist_active, endstop,
                       gcmd=None):
        self.moves.append(('load', cur_lane.name, distance))
        cur_lane.framework_moved += distance
        return True, distance, None
    def move_to_hub(self, lane, dist, dir, use_homing=True, speed_mode=None,
                    assist_active=None, *, gcmd=None):
        self.moves.append(('hub', lane.name, dist * dir))
        tip = lane.tip()
        if use_homing and tip + dist * dir > REF:
            dist = REF - tip
        lane.framework_moved += dist * dir
        return True, dist, None

class FakeAfcLane(object):
    def __init__(self, printer, name, unit, hub, direct=False):
        self.printer = printer
        self.name = name
        self.unit_obj = unit
        self.hub_obj = hub
        self.direct = direct
        self.dist_hub = TOOLHEAD - 20. if direct else REF
        # hub: direct: the filament rests on its load switch
        self.load_switch = -SWITCH if direct else SWITCH
        self.long_moves_accel = 400.
        self.moves = []
        self.tool_loaded = False
        self.loaded_to_hub = False
        self.prep_state = True
        self.status = AfcStatus('None')
        self._synced_to_extruder = None
        self.framework_moved = 0.
        self.calls = []
        hub.lanes[name] = self
    def tip(self):
        return self.printer.path.tip(self.name) + self.framework_moved
    @property
    def raw_load_state(self):
        return self.tip() >= self.load_switch
    # AFC_stepper: both read a print time before they swap the kinematics
    def do_homing_move(self, movepos, speed, accel, endstop_spec,
                       triggered=True, check_trigger=True,
                       assist_active=True):
        self.moves.append(('home', self._busy()))
        return True, 0.
    def _move(self, distance, speed, accel, assist_active=False,
              sync=True):
        self.moves.append(('move', self._busy()))
    def _busy(self):
        return self.printer.mgr.lanes[self.name].is_busy()
    def is_direct_hub(self):
        return self.direct
    def do_enable(self, enable):
        self.calls.append(('enable', enable))
    def disable_buffer(self):
        self.calls.append(('buffer', False))
    def sync_to_extruder(self, update_current=True, *, gcmd):
        self.calls.append(('sync', gcmd))
        self._synced_to_extruder = 'extruder'
    def unsync_to_extruder(self, update_current=True, *, gcmd=None):
        self.calls.append(('unsync',))
        self._synced_to_extruder = None
    def set_tool_loaded(self, normal_toolchange=False, *, gcmd):
        self.tool_loaded = True
        self.calls.append(('loaded', gcmd))
    def set_tool_unloaded(self, normal_toolchange=False, *, gcmd):
        self.tool_loaded = False
        self.calls.append(('unloaded', gcmd))

class FakeAfcFunction(object):
    """Syncs the lane that AFC thinks is in the active toolhead"""
    def __init__(self, printer):
        self.printer = printer
    def handle_activate_extruder(self, eventtime, gcmd):
        mgr = self.printer.mgr
        for obj in [l.afc_obj for l in mgr.lanes.values()
                    if l.driver == 'afc']:
            lane = mgr.lanes[obj.name]
            if obj.tool_loaded and lane.head.is_active():
                obj.sync_to_extruder(gcmd=gcmd)
            else:
                obj.unsync_to_extruder(gcmd=gcmd)

class FakeAfc(object):
    current_loading = next_lane_load = None
    def __init__(self, homing=True):
        self.homing_enabled = homing
        self.saves = 0
    def save_vars(self):
        self.saves += 1
    def load_sequence(self, cur_lane, cur_hub, cur_extruder,
                      load_to_gears=False, *, gcmd):
        # AFC.py load_sequence(), reduced to its moves
        unit = cur_lane.unit_obj
        if not cur_lane.loaded_to_hub or cur_lane.is_direct_hub():
            if cur_lane.is_direct_hub():
                unit.load_then_home(cur_lane, cur_lane.dist_hub, None, None,
                                    gcmd=gcmd)
            else:
                unit.move_to_hub(cur_lane, cur_lane.dist_hub + (
                    50. if self.homing_enabled else 0.), 1,
                    self.homing_enabled, gcmd=gcmd)
        cur_lane.loaded_to_hub = True
        if not cur_lane.is_direct_hub():
            assert cur_hub.state, "AFC: hub not reached"
            unit.load_then_home(cur_lane, cur_hub.afc_bowden_length, None,
                                None, gcmd=gcmd)
        cur_lane.set_tool_loaded(gcmd=gcmd)
        return True

AFC_LANES = [('l0', 'extruder', [0], 'parked'),
             ('l1', 'extruder', [1], 'parked')]

class AfcTest(unittest.TestCase):
    def build(self, homing=True, direct=False, virtual=False, lanes=None,
              lane_opts=None, mgr_opts=None):
        fw = {}
        def setup(printer):
            fw['afc'] = printer.objects['AFC'] = FakeAfc(homing)
            fw['unit'] = FakeAfcUnit()
            fw['hub'] = printer.objects['AFC_hub h'] = FakeHub(printer,
                                                               virtual)
            for name, h, t, s in lanes or AFC_LANES:
                obj = FakeAfcLane(printer, name, fw['unit'], fw['hub'],
                                  direct)
                fw[name] = printer.objects['AFC_stepper ' + name] = obj
        printer, mgr, path = build_framework('afc', setup,
                                             lanes or AFC_LANES, lane_opts,
                                             mgr_opts)
        printer.mgr = mgr
        fw['afc'].function = FakeAfcFunction(printer)
        return printer, mgr, path, fw
    def load(self, fw, name):
        fw['afc'].load_sequence(fw[name], fw['hub'], None, gcmd='G')
    def check_load(self, stage, **kw):
        """Final tip position, with and without staging, has to be equal"""
        printer, mgr, path, fw = self.build(**kw)
        def main(p):
            if stage:
                op = mgr.stage_lane(mgr.lanes['l0'])
                op.wait()
                self.assertIsNone(op.error)
            self.load(fw, 'l0')
            sim.sleep(p, 3.)
        sim.run(printer, main)
        self.assertEqual(mgr.lanes['l0'].state, pl.LANE_LOADED)
        return fw['l0'].tip(), fw['unit'].moves
    def test_load_position(self):
        for kw in ({}, {'homing': False}, {'direct': True}):
            for dist in ('150', '450', '299'):
                o = {'lane_opts': {'staged_distance': dist}}
                plain, m0 = self.check_load(False, **dict(kw, **o))
                staged, m1 = self.check_load(True, **dict(kw, **o))
                # Homing / the 10ms reference tracking allow small errors
                tol = 1. + 1500. * 0.015
                self.assertAlmostEqual(plain, 580., delta=1.)
                self.assertGreater(staged, 560.)
                self.assertLess(staged, 580. + tol, (kw, dist, m1))
    def test_staged_past_the_hub(self):
        # Only the travel behind the hub is deducted, no second hub move
        tip, moves = self.check_load(True, lane_opts={'speed': '100',
                                                      'accel': '1000'})
        self.assertEqual([m[0] for m in moves], ['load'])
        self.assertAlmostEqual(moves[0][2], 280. - 150., delta=2.)
        self.assertAlmostEqual(tip, 580., delta=2.)
    def test_staged_before_the_hub(self):
        # AFC homes to the hub itself, the bowden length stays untouched
        tip, moves = self.check_load(True,
                                     lane_opts={'staged_distance': '250'})
        self.assertEqual([m[0] for m in moves], ['hub', 'load'])
        self.assertEqual(moves[1][2], 280.)
        self.assertAlmostEqual(tip, 580., delta=1.)
    def test_load_while_staging(self):
        # T command during a background move of the same lane
        printer, mgr, path, fw = self.build(
            lane_opts={'speed': '100', 'accel': '1000'})
        def main(p):
            op = mgr.stage_lane(mgr.lanes['l0'])
            sim.sleep(p, 2.)
            self.assertFalse(op.done)
            self.load(fw, 'l0')
            self.assertTrue(op.done)
        sim.run(printer, main)
        self.assertAlmostEqual(fw['l0'].tip(), 580., delta=2.)
    def test_busy_lane_is_protected(self):
        # AFC disables and unsyncs all lanes on every extruder change
        printer, mgr, path, fw = self.build(
            lane_opts={'speed': '100', 'accel': '1000'})
        def main(p):
            op = mgr.stage_lane(mgr.lanes['l0'])
            sim.sleep(p, 1.)
            for name in ('l0', 'l1'):
                fw[name].do_enable(False)
                fw[name].unsync_to_extruder(gcmd='G')
            op.wait()
            fw['l0'].do_enable(False)
        sim.run(printer, main)
        self.assertEqual(fw['l0'].calls, [('enable', False)])
        self.assertEqual(fw['l1'].calls, [('enable', False), ('unsync',)])
    def test_stage_only(self):
        printer, mgr, path, fw = self.build()
        def main(p):
            with self.assertRaisesRegex(sim.CommandError, 'stage_only'):
                mgr.change_tool(0)
        sim.run(printer, main)
    def test_lane_in_use_by_afc(self):
        printer, mgr, path, fw = self.build()
        errors = []
        def main(p):
            for attr, value in (('tool_loaded', True),
                                ('status', AfcStatus('Tool Loading'))):
                old = getattr(fw['l0'], attr)
                setattr(fw['l0'], attr, value)
                op = mgr.stage_lane(mgr.lanes['l0'])
                op.wait()
                errors.append(op.error)
                setattr(fw['l0'], attr, old)
                sim.sleep(p, 2.5)
            fw['afc'].current_loading = 'l0'
            op = mgr.stage_lane(mgr.lanes['l0'])
            op.wait()
            errors.append(op.error)
        sim.run(printer, main)
        for e in errors[1:]:
            self.assertIn('in use by afc', e)
        self.assertEqual(path.tip('l0'), 0.)
    def test_mirror(self):
        printer, mgr, path, fw = self.build()
        lane = mgr.lanes['l1']
        states = []
        def main(p):
            for obj, attr, value in ((fw['l1'], 'tool_loaded', True),
                                     (fw['l1'], 'tool_loaded', False),
                                     (fw['l1'], 'prep_state', False),
                                     (fw['l1'], 'prep_state', True)):
                setattr(obj, attr, value)
                sim.sleep(p, 2.5)
                states.append(lane.state)
        sim.run(printer, main)
        self.assertEqual(states, ['loaded', 'parked', 'empty', 'parked'])
    # AFC's load_to_hub: lanes wait 65 mm in front of the hub
    HUB_SENSOR = {'staged_sensor': 'attr:AFC_hub h:state',
                  'staged_distance': '350', 'staged_offset': '-30',
                  'speed': '100', 'accel': '1000'}
    def test_waiting_at_the_hub(self):
        for other in ('loaded', 'parked'):      # blocks the hub sensor
            for rest in (235., 0.):
                printer, mgr, path, fw = self.build(
                    lanes=[('l0', 'extruder', [0], other),
                           ('l1', 'extruder', [1], 'parked')],
                    lane_opts=self.HUB_SENSOR)
                lane = mgr.lanes['l1']
                fw['l0'].tool_loaded = other == 'loaded'
                fw['l1'].loaded_to_hub = rest > 0.
                fw['l1'].dist_hub = 235.        # to the waiting place
                path.lanes['l1']['tip0'] = rest
                def main(p):
                    sim.sleep(p, 2.5)
                    op = mgr.stage_lane(lane)
                    op.wait()
                    self.assertIsNone(op.error)
                    # Never into the tube that the other lane uses
                    self.assertAlmostEqual(path.tip('l1'), 270., delta=2.)
                    op = mgr.start_op(lane, 'park', mgr._proc_park, lane)
                    op.wait()
                sim.run(printer, main)
                self.assertAlmostEqual(path.tip('l1'), rest, delta=2.)
                self.assertEqual(fw['l1'].loaded_to_hub, rest > 0.)
    def test_already_behind_the_staging_point(self):
        printer, mgr, path, fw = self.build(
            lane_opts={'staged_distance': '200'})
        fw['l0'].loaded_to_hub = True
        path.lanes['l0']['tip0'] = 235.
        def main(p):
            op = mgr.stage_lane(mgr.lanes['l0'])
            op.wait()
            self.assertIsNone(op.error)
        sim.run(printer, main)
        self.assertEqual(path.tip('l0'), 235.)
        self.assertEqual(mgr.lanes['l0'].state, pl.LANE_PARKED)
    def test_back_from_the_hub_to_its_lane(self):
        # The parked toolhead gives a lane back: AFC has to know that it does
        # not wait at the hub any more
        lanes = [('l0', 'extruder', [0], 'loaded'),
                 ('l1', 'extruder1', [1], 'parked'),
                 ('l2', 'extruder1', [2], 'parked')]
        printer, mgr, path, fw = self.build(
            lanes=lanes, lane_opts=dict(self.HUB_SENSOR, stage_only='0',
                                        load_distance='330'))
        del fw['hub'].lanes['l0']       # it has a hub of its own
        fw['l1'].loaded_to_hub = fw['l2'].loaded_to_hub = True
        for n in ('l1', 'l2'):
            path.lanes[n]['tip0'] = fw[n].dist_hub = 235.
        def main(p):
            for t, name in ((1, 'l1'), (2, 'l2')):
                op = mgr.prepare(t)
                op.wait()
                self.assertIsNone(op.error)
                self.assertTrue(fw[name].loaded_to_hub)
                sim.sleep(p, 2.)
        sim.run(printer, main)
        self.assertAlmostEqual(path.tip('l1'), 0., delta=2.)
        self.assertFalse(fw['l1'].loaded_to_hub)
    def test_switches_read_late(self):
        # After a restart AFC reads its switches some seconds later
        printer, mgr, path, fw = self.build(
            lanes=[('l0', 'extruder', [0], 'staged'),
                   ('l1', 'extruder', [1], 'parked')])
        fw['l0'].prep_state = fw['l0']._afc_prep_done = False
        mgr.lanes['l0'].staged_travel = 420.
        def main(p):
            sim.sleep(p, 2.5)
            fw['l0'].prep_state = fw['l0']._afc_prep_done = True
            sim.sleep(p, 2.5)
        sim.run(printer, main)
        self.assertEqual((mgr.lanes['l0'].state,
                          mgr.lanes['l0'].staged_travel), ('staged', 420.))
    def test_lane_change_on_the_same_toolhead(self):
        # AFC syncs on a toolhead change only: the old lane has to be let go,
        # and the new one has to follow from the first millimeter
        printer, mgr, path, fw = self.build(
            lanes=[('l0', 'extruder', [0], 'loaded'),
                   ('l1', 'extruder', [1], 'parked')],
            lane_opts={'stage_only': '0'},
            mgr_opts={'load_gcode': 'LOAD', 'unload_gcode': 'UNLOAD'})
        fw['l0'].tool_loaded = True
        fw['l0']._synced_to_extruder = 'extruder'
        synced = []
        orig = printer.run_line
        def run_line(line):
            if line in ('LOAD', 'UNLOAD'):
                synced.append([line] + [
                    n for n in ('l0', 'l1') if fw[n]._synced_to_extruder])
            orig(line)
        printer.run_line = run_line
        def main(p):
            sim.sleep(p, 2.5)
            self.assertEqual(mgr.change_tool(1), 'inline')
            sim.sleep(p, 2.5)
        sim.run(printer, main)
        self.assertEqual(synced, [['UNLOAD', 'l0'], ['LOAD', 'l1']])
        self.assertEqual((fw['l0']._synced_to_extruder,
                          fw['l1']._synced_to_extruder), (None, 'extruder'))
        self.assertEqual((fw['l0'].tool_loaded, fw['l1'].tool_loaded),
                         (False, True))
        self.assertIn(('sync', 'sub_command'), fw['l1'].calls)
    def test_error_after_a_restart(self):
        # AFC reads its file in PREP: "unloaded" before that says nothing
        printer, mgr, path, fw = self.build(
            lanes=[('l0', 'extruder', [0], 'loaded'),
                   ('l1', 'extruder1', [1], 'parked')],
            lane_opts={'stage_only': '0'})
        lane, head = mgr.lanes['l1'], mgr.heads['extruder1']
        lane.state, head.loaded_lane, head.pulled = 'error', lane, 25.
        fw['l1']._afc_prep_done = False
        def main(p):
            sim.sleep(p, 2.5)
            fw['l1'].tool_loaded = fw['l1']._afc_prep_done = True
            sim.sleep(p, 2.5)
            self.assertEqual((lane.state, head.pulled), ('error', 25.))
            # The way out that the message names
            mgr.cmd_PARALLEL_LANE_SET(Gcmd(LANE='l1', STATE='parked'))
            sim.sleep(p, 2.5)
            self.assertEqual((lane.state, head.loaded_lane, head.pulled),
                             ('parked', None, 0.))
            self.assertFalse(fw['l1'].tool_loaded)
            mgr.cmd_PARALLEL_LANE_SET(Gcmd(LANE='l1', STATE='loaded'))
            sim.sleep(p, 2.5)
            self.assertEqual((lane.state, head.loaded_lane),
                             ('loaded', lane))
            self.assertTrue(fw['l1'].tool_loaded)
        sim.run(printer, main)
    def test_aborted_unload_stays_an_error(self):
        # AFC still says "loaded", it does not know that the filament is
        # half way out of the gears.  Its own unload ends the error
        printer, mgr, path, fw = self.build(
            lanes=[('l0', 'extruder', [0], 'loaded'),
                   ('l1', 'extruder1', [1], 'loaded'),
                   ('l2', 'extruder1', [2], 'parked')],
            lane_opts={'stage_only': '0'})
        head = mgr.heads['extruder1']
        head.idle_unload_distance, head.idle_unload_speed = 60., 20.
        fw['l0'].tool_loaded = fw['l1'].tool_loaded = True
        def main(p):
            self.material(mgr, 1, 'ABS', 260)
            sim.sleep(p, 2.5)
            head.needs_prime = False
            op = mgr.prepare(2)
            watch_phase(p, op, 'extruder retract')
            sim.sleep(p, 1.)
            op.cancel_requested = True
            op.wait()
            sim.sleep(p, 3.)
            self.assertEqual(mgr.lanes['l1'].state, pl.LANE_ERROR)
            self.assertGreater(head.pulled, 5.)
            p.run_line('ACTIVATE_EXTRUDER EXTRUDER=extruder1')
            with self.assertRaisesRegex(sim.CommandError, 'error state'):
                mgr.change_tool(1)
            fw['l1'].tool_loaded = False
            sim.sleep(p, 2.5)
            self.assertIsNone(head.loaded_lane)
            self.assertEqual(mgr.lanes['l1'].state, pl.LANE_PARKED)
            self.assertEqual((head.pulled, head.residue), (0., ('ABS', 260.)))
        logging.disable(logging.CRITICAL)
        try:
            sim.run(printer, main)
        finally:
            logging.disable(logging.NOTSET)
    def material(self, mgr, tool, name, temp):
        mgr.materials.tools[tool] = {'material': name, 'temp': float(temp)}
    def test_mode_b_bookkeeping(self):
        # Klipper Parallel loads the parked head: AFC has to know
        lanes = [('l0', 'extruder', [0], 'parked'),
                 ('l1', 'extruder1', [1], 'parked'),
                 ('l2', 'extruder1', [2], 'parked')]
        printer, mgr, path, fw = self.build(
            lanes=lanes, lane_opts={'stage_only': '0'})
        def main(p):
            fw['l0'].tool_loaded = True
            sim.sleep(p, 2.5)
            for t in (1, 2):
                op = mgr.prepare(t)
                op.wait()
                self.assertIsNone(op.error)
                sim.sleep(p, 3.)
        sim.run(printer, main)
        self.assertTrue(fw['l0'].tool_loaded)       # printing lane untouched
        self.assertEqual(fw['l0'].calls, [])
        self.assertEqual([c[0] for c in fw['l1'].calls],
                         ['loaded', 'unloaded'])
        self.assertTrue(fw['l2'].tool_loaded)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'l2')
        self.assertGreater(fw['afc'].saves, 0)
        # Unloaded with AFC: no PARALLEL_LANE_SET needed
        def unload(p):
            fw['l2'].tool_loaded = False
            sim.sleep(p, 2.5)
        sim.run(printer, unload)
        self.assertEqual(mgr.lanes['l2'].state, pl.LANE_PARKED)
        self.assertIsNone(mgr.heads['extruder1'].loaded_lane)
    # Virtual hub (AFC EMU): the hub is "any load switch of the unit"
    def test_no_framework_staging_on_a_virtual_hub(self):
        # A staged lane would press its load switch: AFC's unload of the
        # other lane and its next load would stop with "hub not clear"
        printer, mgr, path, fw = self.build(
            virtual=True, lane_opts={'staged_distance': '100'})
        def main(p):
            op = mgr.stage_lane(mgr.lanes['l0'])
            op.wait()
            self.assertIsNone(op.error)
        sim.run(printer, main)
        self.assertEqual(path.tip('l0'), 0.)
        self.assertEqual(mgr.lanes['l0'].state, pl.LANE_PARKED)
        self.assertFalse(fw['hub'].state)
    def park_by_switch(self, rest, park_extra=0., **kw):
        """Stage blind, then park: it has to end where AFC parks"""
        printer, mgr, path, fw = self.build(
            lane_opts={'staged_distance': '100', 'stage_only': '0',
                       'speed': '100', 'accel': '1000',
                       'park_extra': str(park_extra)}, **kw)
        lane = mgr.lanes['l0']
        path.lanes['l0']['tip0'] = rest     # not where AFC left it
        def main(p):
            sim.sleep(p, 0.5)
            op = mgr.stage_lane(lane)
            op.wait()
            self.assertIsNone(op.error)
            self.assertAlmostEqual(path.tip('l0'), rest + 100., delta=1.)
            self.assertTrue(fw['l0'].raw_load_state)
            op = mgr.start_op(lane, 'park', mgr._proc_park, lane)
            op.wait()
            self.assertIsNone(op.error)
        sim.run(printer, main)
        self.assertEqual(lane.state, pl.LANE_PARKED)
        return path.tip('l0'), fw
    def test_park_behind_the_load_switch(self):
        for rest in (0., -20., 20.):
            tip, fw = self.park_by_switch(rest, virtual=True)
            # hub_clear_move_dis behind the switch, like AFC_EMU
            self.assertAlmostEqual(tip, SWITCH - 5., delta=1.5)
            self.assertFalse(fw['hub'].state)
            self.assertTrue(fw['l0'].loaded_to_hub)
    def test_park_on_the_load_switch_of_a_direct_hub(self):
        # AFC needs load_state: the filament has to stay on the switch
        for rest in (0., -3., 20.):
            tip, fw = self.park_by_switch(rest, direct=True)
            self.assertAlmostEqual(tip, -SWITCH + 5., delta=1.5)
            self.assertTrue(fw['l0'].raw_load_state)
    def test_park_extra_on_a_direct_hub(self):
        # park_extra would pull it off the switch: not used there
        tip, fw = self.park_by_switch(0., park_extra=10., direct=True)
        self.assertAlmostEqual(tip, -SWITCH + 5., delta=1.5)
        self.assertTrue(fw['l0'].raw_load_state)
        # Behind the switch of a virtual hub it is still added
        tip, fw = self.park_by_switch(0., park_extra=10., virtual=True)
        self.assertAlmostEqual(tip, SWITCH - 15., delta=1.5)
    def test_park_from_the_toolhead_on_a_virtual_hub(self):
        lanes = [('l0', 'extruder', [0], 'loaded'),
                 ('l1', 'extruder1', [1], 'parked'),
                 ('l2', 'extruder1', [2], 'parked')]
        printer, mgr, path, fw = self.build(
            virtual=True, lanes=lanes,
            lane_opts={'stage_only': '0', 'staged_distance': '100',
                       'load_distance': '500'})
        fw['l0'].tool_loaded = True
        fw['l0'].load_switch = -1000.   # in another unit
        path.lanes['l1']['tip0'] = -15.
        def main(p):
            sim.sleep(p, 2.5)
            for t in (1, 2):
                op = mgr.prepare(t)
                op.wait()
                self.assertIsNone(op.error)
                sim.sleep(p, 2.)
        sim.run(printer, main)
        self.assertEqual(mgr.heads['extruder1'].loaded_lane.name, 'l2')
        self.assertAlmostEqual(path.tip('l1'), SWITCH - 5., delta=1.5)
        self.assertTrue(fw['l1'].loaded_to_hub)
    def test_hub_sensor_of_a_virtual_hub(self):
        # The hub of the Box Turtle example on an EMU: every lane uses its
        # own load switch instead, and the user is told
        printer, mgr, path, fw = self.build(
            virtual=True, lane_opts=dict(self.HUB_SENSOR, stage_only='0'))
        lane = mgr.lanes['l1']
        self.assertEqual(lane.staged_sensor.name,
                         'attr:AFC_stepper l1:raw_load_state')
        self.assertEqual(lane.staged_offset, 0.)
        self.assertTrue(any('virtual hub' in m
                            for m in printer.lookup_object('gcode').responses))
        def main(p):
            sim.sleep(p, 0.5)
            op = mgr.stage_lane(lane)
            op.wait()
            self.assertIsNone(op.error)
            self.assertAlmostEqual(path.tip('l1'), SWITCH, delta=2.)
            op = mgr.start_op(lane, 'park', mgr._proc_park, lane)
            op.wait()
            self.assertIsNone(op.error)
        sim.run(printer, main)
        self.assertAlmostEqual(path.tip('l1'), SWITCH - 5., delta=1.5)
    def test_credit_from_the_load_switch(self):
        # AFC homes to the load switch, then feeds: only the travel past
        # the switch counts, wherever the lane rested
        printer, mgr, path, fw = self.build(
            virtual=True, lane_opts={'staged_distance': '100',
                                     'stage_only': '0', 'speed': '100',
                                     'accel': '1000'})
        lane = mgr.lanes['l0']
        path.lanes['l0']['tip0'] = -20.
        def main(p):
            sim.sleep(p, 0.5)
            op = mgr.stage_lane(lane)
            op.wait()
            self.assertIsNone(op.error)
        sim.run(printer, main)
        self.assertAlmostEqual(lane.ref_travel, 80. - SWITCH, delta=2.)
    def test_accel_of_the_lane(self):
        printer, mgr, path, fw = self.build(lane_opts={'accel': None})
        self.assertEqual(mgr.lanes['l0'].accel, 400.)
        self.assertEqual(mgr.lanes['l0'].motor.accel, 400.)
        printer, mgr, path, fw = self.build()
        self.assertEqual(mgr.lanes['l0'].accel, 30000.)
    def test_afc_moves_wait_for_us(self):
        # AFC_stepper.drip_move reads the print time before it swaps the
        # kinematics: its moves and homing must wait before they start
        printer, mgr, path, fw = self.build(
            lane_opts={'speed': '100', 'accel': '1000'})
        def main(p):
            op = mgr.stage_lane(mgr.lanes['l0'])
            sim.sleep(p, 1.)
            self.assertFalse(op.done)
            fw['l0'].do_homing_move(10., 50., 400., 'load')
            self.assertTrue(op.done)
            op = mgr.start_op(mgr.lanes['l0'], 'park', mgr._proc_park,
                              mgr.lanes['l0'])
            sim.sleep(p, 0.5)
            self.assertFalse(op.done)
            fw['l0']._move(-10., 50., 400.)
            self.assertTrue(op.done)
        sim.run(printer, main)
        self.assertEqual(fw['l0'].moves, [('home', False), ('move', False)])
    def test_infinite_runout_is_busy(self):
        printer, mgr, path, fw = self.build()
        lane = mgr.lanes['l0']
        self.assertTrue(lane.compat.is_free(lane))
        fw['l0'].status = AfcStatus('Infinite Runout')
        self.assertFalse(lane.compat.is_free(lane))
    def test_call_once(self):
        # A TypeError inside AFC must not call it a second time
        printer, mgr, path, fw = self.build()
        compat = mgr.lanes['l0'].compat
        calls = []
        def with_gcmd(*, gcmd):
            calls.append(gcmd)
            raise TypeError("inside AFC")
        def old(a):
            calls.append(a)
        with self.assertRaisesRegex(TypeError, 'inside AFC'):
            compat._call(with_gcmd, gcmd='G')
        compat._call(old, 1, gcmd='G')
        self.assertEqual(calls, ['G', 1])

######################################################################
# Happy Hare
######################################################################

class HHParams(object):
    def __init__(self, endstop):
        self.gate_homing_endstop = endstop
        self.gate_parking_distance = 23.

class HHUnit(object):
    def __init__(self, p):
        self.p = p

class HHSensorManager(object):
    def __init__(self, printer, shared):
        self.printer = printer
        self.shared = shared
        self.all_sensors_map = {}
        if shared:
            sm = self
            class Helper(object):
                @property
                def filament_present(self):
                    return any(sm.over(g) for g in range(2))
            s = type('S', (), {})()
            s.runout_helper = Helper()
            self.all_sensors_map['unit0_mmu_shared_exit'] = s
    def over(self, gate):
        return self.printer.hh.tip(gate) >= REF
    def check_gate_sensor(self, name, gate):
        return None if self.shared else self.over(gate)
    def get_qualified_endstop_name(self, name, unit=None):
        return 'unit0_' + name

class FakeHH(object):
    """Happy Hare v4 load sequence reduced to its moves"""
    def __init__(self, printer, endstop, shared):
        self.printer = printer
        printer.hh = self
        self.p = HHParams(endstop)
        self.sensor_manager = HHSensorManager(printer, shared)
        self.gate_maps = self
        self.gate_status = [1, 1]
        self.gate_selected = -1
        self.filament_pos = 0
        self.action = 0
        self.moved = [0., 0.]
        self.homed = []
    def tip(self, gate):
        return self.printer.path.tip('g%d' % gate) + self.moved[gate]
    def mmu_unit(self, gate=None):
        return HHUnit(self.p)
    def set_gate_status(self, gate, status):
        self.gate_status[gate] = status
    def _gate_profile(self, allow_retry=True):
        return self.p
    def _set_gate_homed_state(self, profile):
        self.filament_pos = 1
    def _load_gate(self, allow_retry=True, extra_homing=0.0,
                   mark_empty_on_failure=True):
        gate = self.gate_selected
        self.homed.append(gate)
        if self.p.gate_homing_endstop == 'encoder':
            # Fixed move, the encoder counts what passes it.  It is
            # gate_parking_distance in front of the parked filament.
            start = self.tip(gate)
            self.moved[gate] += 43.
            self.filament_pos = 2
            return self.tip(gate) - max(start, self.p.gate_parking_distance)
        if not self.sensor_manager.over(gate):
            self.moved[gate] += REF - self.tip(gate)
        self.filament_pos = 1
        return 0.
    def load(self, gate, bowden):
        self.gate_selected = gate
        overshoot = self._load_gate()
        self.moved[gate] += bowden - overshoot
        self.filament_pos = 10

HH_LANES = [('g0', 'extruder', [0], 'parked'),
            ('g1', 'extruder', [1], 'parked')]

class HappyHareTest(unittest.TestCase):
    SLOW = {'speed': '100', 'accel': '1000'}
    def build(self, endstop='mmu_exit', shared=False, lane_opts=None):
        fw = {}
        def setup(printer):
            fw['mmu'] = printer.objects['mmu'] = FakeHH(printer, endstop,
                                                        shared)
        printer, mgr, path = build_framework('happy_hare', setup, HH_LANES,
                                             lane_opts or self.SLOW)
        return printer, mgr, path, fw['mmu']
    def load(self, dist, **kw):
        printer, mgr, path, mmu = self.build(
            lane_opts=dict(self.SLOW, staged_distance=str(dist)), **kw)
        def main(p):
            if dist:
                op = mgr.stage_lane(mgr.lanes['g0'])
                op.wait()
                self.assertIsNone(op.error)
            mmu.load(0, 280.)
            sim.sleep(p, 2.5)
        sim.run(printer, main)
        self.assertEqual(mgr.lanes['g0'].state, pl.LANE_LOADED)
        return mmu
    def test_gate_sensor(self):
        for shared, name in ((False, 'mmu_exit'), (True,
                                                   'mmu_shared_exit')):
            for dist, homed in ((0, [0]), (250, [0]), (450, [])):
                mmu = self.load(dist, shared=shared, endstop=name)
                self.assertAlmostEqual(mmu.tip(0), 580., delta=2.)
                self.assertEqual(mmu.homed, homed)
    def test_encoder(self):
        plain = self.load(0, endstop='encoder')
        for dist in (100, 250):
            mmu = self.load(dist, endstop='encoder')
            self.assertAlmostEqual(mmu.tip(0), plain.tip(0), delta=2.)
    def test_shared_sensor_in_use(self):
        # Gate 1 is loaded: the shared sensor says nothing about gate 0
        printer, mgr, path, mmu = self.build('mmu_shared_exit', True)
        mmu.moved[1] = 600.
        def main(p):
            op = mgr.stage_lane(mgr.lanes['g0'])
            op.wait()
            self.assertIsNone(op.error)
            self.assertIsNone(mgr.lanes['g0'].ref_travel)
        sim.run(printer, main)
    def test_not_while_busy(self):
        printer, mgr, path, mmu = self.build()
        def main(p):
            res = []
            mmu.action = 4
            op = mgr.stage_lane(mgr.lanes['g0'])
            op.wait()
            res.append(op.error)
            mmu.action = 0
            mmu.gate_selected = 0
            op = mgr.stage_lane(mgr.lanes['g0'])
            op.wait()
            res.append(op.error)
            return res
        for e in sim.run(printer, main):
            self.assertIn('in use by happy_hare', e)
    def test_mirror(self):
        printer, mgr, path, mmu = self.build()
        lane = mgr.lanes['g1']
        states = []
        def main(p):
            mmu.gate_selected, mmu.filament_pos = 1, 10
            sim.sleep(p, 2.5)
            states.append(lane.state)
            mmu.filament_pos = 0
            sim.sleep(p, 2.5)
            states.append(lane.state)
            mmu.gate_status = [1, 0]
            sim.sleep(p, 2.5)
            states.append(lane.state)
            mmu.gate_status = [1, 2]
            sim.sleep(p, 2.5)
            states.append(lane.state)
        sim.run(printer, main)
        self.assertEqual(states, ['loaded', 'parked', 'empty', 'parked'])
    def test_unknown_version(self):
        # Missing bookkeeping methods: Happy Hare homes the normal way
        printer, mgr, path, mmu = self.build()
        mmu.gate_maps = None
        def main(p):
            op = mgr.stage_lane(mgr.lanes['g0'])
            op.wait()
            mmu.gate_selected = 0
            return mmu._load_gate()
        logging.disable(logging.CRITICAL)
        try:
            self.assertEqual(sim.run(printer, main), 0.)
        finally:
            logging.disable(logging.NOTSET)
        self.assertEqual(mmu.homed, [0])

# Head 0 prints from its own spool, head 1 has a four lane MMU (EMU) and a
# cutter that only works while the head is picked up
EMU_LANES = [('g0', 'extruder1', [1], 'loaded'),
             ('g1', 'extruder1', [2], 'parked'),
             ('g2', 'extruder1', [3], 'parked'),
             ('g3', 'extruder1', [4], 'parked'),
             ('spool', 'extruder', [0], 'loaded')]

# Three EMUs: head 0 has one spool, heads 1, 2 and 3 an MMU with 4 lanes
EMUS_LANES = [('g%d' % (i,), 'extruder%d' % (i // 4 + 1,), [i + 1],
               'parked' if i % 4 else 'loaded') for i in range(12)] + [
    ('spool', 'extruder', [0], 'loaded')]

class HappyHareParkedHeadTest(unittest.TestCase):
    def build(self, idle_unload='cut', lanes=EMU_LANES):
        fw = {}
        def setup(printer):
            fw['mmu'] = mmu = printer.objects['mmu'] = FakeHH(
                printer, 'mmu_exit', False)
            mmu.gate_status = [1] * (len(lanes) - 1)
            mmu.moved = [0.] * (len(lanes) - 1)
            mmu.gate_selected, mmu.filament_pos = 0, 10
            mmu.monitoring = True
            def monitor(on):
                mmu.monitoring = on
            mmu._enable_filament_monitoring = lambda: monitor(True)
            mmu._disable_filament_monitoring = lambda: monitor(False)
        printer, mgr, path = build_framework(
            'happy_hare', setup, lanes, {'speed': '100', 'accel': '1000'},
            {'tool_changes': 'parallel',
             'leave_gcode': 'CUT {{params.OLD_LANE}} {{params.LANE}}'})
        mmu = fw['mmu']
        for head in mgr.heads.values():
            head.idle_unload = idle_unload
        self.log = []
        orig = printer.run_line
        toolhead = printer.lookup_object('toolhead')
        def run_line(line):
            words = line.split()
            if words[0] in ('CUT', 'MMU_RECOVER', 'ACTIVATE_EXTRUDER'):
                self.log.append((line, toolhead.get_extruder().name))
            if words[0] == 'MMU_RECOVER':
                mmu.gate_selected = int(words[1].split('=')[1])
                mmu.filament_pos = 10 * int(words[2].split('=')[1])
                return
            orig(line)
        printer.run_line = run_line
        return printer, mgr, path, mmu
    def test_cut_then_load_while_the_other_head_prints(self):
        printer, mgr, path, mmu = self.build()
        head = mgr.heads['extruder1']
        def main(p):
            mgr.set_sequence([1, 0, 3, 0])
            mgr.change_tool(1)              # head 1 prints with lane g0
            self.assertTrue(mmu.monitoring)
            self.log[:] = []
            mgr.change_tool(0)              # head 1 is parked, head 0 prints
            # cut first, on head 1, then Happy Hare lets go, then the swap
            self.assertEqual(self.log, [
                ('CUT g0 g2', 'extruder1'),
                ('MMU_RECOVER GATE=0 LOADED=0', 'extruder1'),
                ('ACTIVATE_EXTRUDER EXTRUDER=extruder', 'extruder1')])
            self.assertFalse(mmu.monitoring)
            self.assertTrue(head.cut)
            op = head.op                    # runs by itself
            self.assertFalse(op.done)
            op.wait()
            self.assertIsNone(op.error)
            self.assertFalse(head.is_active())
            self.assertEqual(head.loaded_lane.name, 'g2')
            self.assertEqual(mgr.lanes['g0'].state, pl.LANE_PARKED)
            self.assertFalse(head.cut)
            self.assertEqual(p.lookup_object('mmu').filament_pos, 0)
            self.log[:] = []
            fast = mgr.changes_fast
            mgr.change_tool(3)              # only a swap
            self.assertEqual(mgr.changes_fast, fast + 1)
            self.assertEqual(self.log, [
                ('ACTIVATE_EXTRUDER EXTRUDER=extruder1', 'extruder'),
                ('MMU_RECOVER GATE=2 LOADED=1', 'extruder1')])
            self.assertTrue(mmu.monitoring)
            # Last use of head 1: nothing to cut for
            self.log[:] = []
            mgr.change_tool(0)
            self.assertNotIn('CUT', ' '.join([l for l, h in self.log]))
        sim.run(printer, main)
        self.assertEqual(mgr.ops_failed, 0, mgr.last_error)
        self.assertEqual(mgr.changes_inline, 0)
    def test_unload_and_load_with_happy_hare(self):
        # MMU_UNLOAD / MMU_LOAD between prints: no PARALLEL_LANE_SET needed
        printer, mgr, path, mmu = self.build()
        head = mgr.heads['extruder1']
        def main(p):
            mgr.set_sequence([1, 0, 3, 0])
            for tool in (1, 0):
                mgr.change_tool(tool)
            head.op.wait()
            sim.sleep(p, 5.)
            # Parked: Happy Hare was told "unloaded", the lane stays loaded
            self.assertEqual(mmu.filament_pos, 0)
            self.assertEqual(head.loaded_lane.name, 'g2')
            mgr.change_tool(3)
            sim.sleep(p, 2.5)
            self.assertEqual(head.loaded_lane.name, 'g2')
            head.cut = True
            mmu.filament_pos = 5            # unloading, or it is not sure
            sim.sleep(p, 2.5)
            self.assertEqual(head.loaded_lane.name, 'g2')
            mmu.filament_pos = 0
            sim.sleep(p, 2.5)
            self.assertIsNone(head.loaded_lane)
            self.assertEqual(mgr.lanes['g2'].state, pl.LANE_PARKED)
            mmu.gate_selected, mmu.filament_pos = 1, 10
            sim.sleep(p, 2.5)
            self.assertEqual(head.loaded_lane.name, 'g1')
            self.assertFalse(head.cut)      # the new filament is not cut
            self.assertFalse(head.needs_prime)
        sim.run(printer, main)
    def test_cube(self):
        # The test print of docs/Parallel_Test_Cube.md: bands of head 0
        # between bands of the four lanes of head 1
        printer, mgr, path, mmu = self.build()
        took = []
        console = []
        mgr.gcode.respond_info = lambda msg, log=True: console.append(msg)
        def main(p):
            mgr.set_sequence([0, 1, 0, 2, 0, 3, 0, 4])
            for tool in [0, 1, 0, 2, 0, 3, 0, 4]:
                mgr.change_tool(tool)
                start = p.get_reactor().monotonic()
                for obj in list(mgr.heads.values()) + list(
                        mgr.lanes.values()):
                    if obj.op is not None:
                        obj.op.wait()
                took.append(p.get_reactor().monotonic() - start)
                sim.sleep(p, 5.)
        sim.run(printer, main)
        self.assertEqual([l for l, h in self.log if l.startswith('CUT')],
                         ['CUT g0 g1', 'CUT g1 g2', 'CUT g2 g3'])
        self.assertEqual((mgr.ops_failed, mgr.changes_inline), (0, 0))
        self.assertEqual(mgr.changes_fast, 7)
        text = '\n'.join(console)
        for msg in ("T2 is next for extruder1, preloading g1",
                    "T2 is ready in extruder1 after", "cutting g0 in"):
            self.assertIn(msg, text)
        self.assertLess(max(took), 120.)
    def test_three_mmus(self):
        # Every head with an MMU gets its next lane while others print, up to
        # two heads at the same time
        printer, mgr, path, mmu = self.build(lanes=EMUS_LANES)
        plan = [0, 1, 5, 9, 0, 2, 6, 10, 0, 3, 7, 11, 4, 8, 12, 0]
        together = []
        def main(p):
            mgr.set_sequence(plan)
            for tool in plan:
                mgr.change_tool(tool)
                self.assertEqual(mgr.active_head().loaded_lane,
                                 mgr.lane_for_tool(tool))
                if tool:
                    self.assertEqual((mmu.gate_selected, mmu.filament_pos),
                                     (tool - 1, 10))
                elif together:
                    self.assertEqual(mmu.filament_pos, 0)
                together.append(len([h for h in mgr.heads.values()
                                     if h.is_busy()]))
                sim.sleep(p, 60.)
        sim.run(printer, main, timeout=5000.)
        self.assertEqual((mgr.ops_failed, mgr.changes_inline), (0, 0),
                         mgr.last_error)
        self.assertEqual(mgr.changes_fast, len(plan) - 1)
        self.assertGreaterEqual(max(together), 1)
        self.assertEqual(len([l for l, h in self.log
                              if l.startswith('CUT')]), 9)
    def test_sensors_of_a_moving_lane(self):
        # Happy Hare watches the sensors of all gates while one of them
        # prints: a lane that another toolhead gives back is not a runout
        class Helper(object):
            depth = 0
            def suspend_events(self, suspend):
                self.depth += 1 if suspend else -1
        class OldHelper(object):
            min_event_systime = 0.
        for cls in (Helper, OldHelper):
            printer, mgr, path, mmu = self.build()
            helpers = {}
            for name in ['mmu_exit_%d' % g for g in range(4)] + [
                    'unit0:mmu_entry_0', 'mmu_exit_10', 'unit0_mmu_gate']:
                sensor = type('S', (), {})()
                sensor.runout_helper = helpers[name] = cls()
                mmu.sensor_manager.all_sensors_map[name] = sensor
            def muted():
                now = printer.reactor.monotonic()
                return sorted([n for n, h in helpers.items()
                               if getattr(h, 'depth', 0) or
                               getattr(h, 'min_event_systime', 0.) > now])
            both = ['mmu_exit_0', 'mmu_exit_2', 'unit0:mmu_entry_0']
            def main(p):
                mgr.set_sequence([1, 0, 3])
                mgr.change_tool(1)
                mgr.change_tool(0)
                op = mgr.heads['extruder1'].op
                watch_phase(p, op, 'park')
                self.assertIn('mmu_exit_0', muted())
                op.wait()
                self.assertIsNone(op.error)
                # The last sensor change may not have been reported yet
                self.assertEqual(muted(), both)
                sim.sleep(p, 1.)
                self.assertEqual(muted(), [])
            sim.run(printer, main)
    def test_synced_before_it_loads(self):
        # Lane change on the active toolhead: Happy Hare syncs its gear
        # motor, so we do not move the lane by ourselves
        printer, mgr, path, mmu = self.build()
        mmu.drive = lambda: type('Drive', (), {
            'is_synced_to_extruder': lambda s: mmu.filament_pos == 10})()
        mgr.load_template = sim.Template('LOAD')
        tips = []
        orig = printer.run_line
        def run_line(line):
            if line == 'LOAD':
                tips.append((path.tip('g1'), mmu.filament_pos,
                             mmu.gate_selected))
            orig(line)
        printer.run_line = run_line
        def main(p):
            mgr.change_tool(1)
            self.assertEqual(mgr.change_tool(2), 'inline')
            tips.append((path.tip('g1'), mmu.filament_pos,
                         mmu.gate_selected))
        sim.run(printer, main)
        self.assertEqual(len(tips), 2)
        self.assertEqual(tips[0], tips[1])
        self.assertEqual(tips[0][1:], (10, 1))
    def test_cancelled_while_the_lane_is_pulled_out(self):
        # The next print does not use it, the one after that does
        printer, mgr, path, mmu = self.build()
        head = mgr.heads['extruder1']
        head.idle_unload_distance, head.idle_unload_speed = 60., 20.
        def main(p):
            mgr.set_sequence([1, 0, 3])
            mgr.change_tool(1)
            mgr.change_tool(0)
            op = head.op
            watch_phase(p, op, 'extruder retract')
            sim.sleep(p, 1.)
            mgr.cmd_PARALLEL_CANCEL(Gcmd())
            op.wait()
            pulled = head.pulled
            self.assertGreater(pulled, 5.)
            mgr.cmd_PARALLEL_SYNC_MMU(Gcmd())
            sim.sleep(p, 3.)
            self.assertEqual(mmu.filament_pos, 0)
            self.assertEqual((mgr.lanes['g0'].state, head.cut, head.pulled),
                             (pl.LANE_ERROR, True, pulled))
            op = mgr.prepare(3)             # pulls out the rest
            op.wait()
            self.assertIsNone(op.error)
            self.assertEqual(mgr.lanes['g0'].state, pl.LANE_PARKED)
        logging.disable(logging.CRITICAL)
        try:
            sim.run(printer, main)
        finally:
            logging.disable(logging.NOTSET)
    def test_no_cut_if_the_lane_stays(self):
        printer, mgr, path, mmu = self.build()
        def main(p):
            mgr.set_sequence([1, 0, 1])
            mgr.change_tool(1)
            mgr.change_tool(0)
            sim.sleep(p, 5.)
            mgr.change_tool(1)
        sim.run(printer, main)
        self.assertFalse([l for l, h in self.log if l.startswith('CUT')])
        self.assertEqual((mgr.changes_fast, mgr.changes_inline), (3, 0))
    def test_parked_without_a_cut(self):
        # No plan: lane g1 can only come close.  The change picks the head
        # up and changes the lane there
        printer, mgr, path, mmu = self.build()
        head = mgr.heads['extruder1']
        def main(p):
            mgr.change_tool(1)
            mgr.change_tool(0)
            self.assertFalse(head.cut)
            op = mgr.prepare(2)
            op.wait()
            self.assertIsNone(op.error)
            self.assertEqual(mgr.lanes['g1'].state, pl.LANE_STAGED)
            self.assertEqual(head.loaded_lane.name, 'g0')
            self.assertEqual(mgr.change_tool(2), 'inline')
            self.assertEqual(head.loaded_lane.name, 'g1')
            self.assertEqual((mmu.gate_selected, mmu.filament_pos), (1, 10))
        sim.run(printer, main)
        self.assertEqual(mgr.ops_failed, 0, mgr.last_error)
    def test_heat_instead_of_a_cutter(self):
        printer, mgr, path, mmu = self.build('retract')
        def main(p):
            mgr.set_sequence([1, 0, 4])
            mgr.change_tool(1)
            mgr.change_tool(0)
            mgr.heads['extruder1'].op.wait()
            mgr.change_tool(4)
        sim.run(printer, main)
        self.assertFalse([l for l, h in self.log if l.startswith('CUT')])
        self.assertEqual((mgr.ops_failed, mgr.changes_inline), (0, 0))
        self.assertEqual((mmu.gate_selected, mmu.filament_pos), (3, 10))

######################################################################
# Snapmaker U1
######################################################################

class U1Test(unittest.TestCase):
    class Runout(object):
        def __init__(self):
            self.sensor_enabled = True
    class Motion(object):
        def __init__(self, printer, head):
            self.printer = printer
            self.head = head
            self.runout_helper = U1Test.Runout()
        @property
        def runout_buttun_state(self):
            path = self.printer.path
            return any(path.tip(n) >= TOOLHEAD
                       for n, l in path.lanes.items()
                       if l['head'] == self.head)
    class TaskConfig(object):
        def __init__(self):
            self.print_task_config = {
                'extruder_map_table': [0, 1, 2, 3] + [0] * 28,
                'extruders_used': [True, False, False, False],
                'reprint_info': {'extruder_map_table': [0] * 32}}
    def build(self, **mgr_opts):
        def setup(printer):
            printer.objects['print_task_config'] = self.TaskConfig()
            for i, h in enumerate(('extruder', 'extruder1')):
                name = 'filament_motion_sensor e%d_filament' % i
                printer.objects[name] = self.Motion(printer, h)
        heads = [('extruder', dict(HEAD_FAST, index='0')),
                 ('extruder1', dict(HEAD_FAST, index='1'))]
        o = dict(FAST, staged_distance='450', load_distance='150',
                 toolhead_offset='20')
        lanes = [('a0', 'extruder', [0], 'loaded', o),
                 ('a1', 'extruder1', [1], 'loaded', o),
                 ('b0', 'extruder', [4], 'parked', o),
                 ('b1', 'extruder1', [5], 'parked', o)]
        mo = {'change_gcode':
              'ACTIVATE_EXTRUDER EXTRUDER={{params.EXTRUDER}}',
              'state_file': 'none'}
        mo.update(mgr_opts)
        return sim.build(heads, lanes, mo, staged_pos=450.,
                         toolhead_pos=TOOLHEAD, use_sensors=False,
                         setup=setup)
    def test_automatic_sensors(self):
        printer, mgr, path, bgs = self.build()
        head = mgr.heads['extruder1']
        helper = printer.objects[
            'filament_motion_sensor e1_filament'].runout_helper
        def main(p):
            op = mgr.prepare(5)
            sim.sleep(p, 0.2)
            muted = not helper.sensor_enabled
            op.wait()
            self.assertIsNone(op.error)
            return muted
        self.assertTrue(sim.run(printer, main))
        self.assertTrue(helper.sensor_enabled)
        self.assertEqual(head.loaded_lane.name, 'b1')
        # Found by the sensor, not by the nominal distance
        self.assertAlmostEqual(path.tip('b1'), 635., delta=1.)
    def test_tool_map(self):
        printer, mgr, path, bgs = self.build()
        cfg = printer.objects['print_task_config'].print_task_config
        before = cfg['extruder_map_table']
        def main(p):
            mgr.set_sequence([0, 5, 4])
        sim.run(printer, main)
        self.assertEqual(cfg['extruder_map_table'][:6], [0, 1, 2, 3, 0, 1])
        self.assertEqual(cfg['extruders_used'], [True, True, False, False])
        self.assertEqual(cfg['reprint_info']['extruder_map_table'][5], 1)
        self.assertEqual(before[5], 0)      # old list not modified
    def test_tool_map_off(self):
        printer, mgr, path, bgs = self.build(sync_u1_tool_map='0')
        cfg = printer.objects['print_task_config'].print_task_config
        sim.run(printer, lambda p: mgr.set_sequence([0, 5]))
        self.assertEqual(cfg['extruder_map_table'][5], 0)

class GCodeMacro(object):
    def __init__(self, calls):
        self.calls = calls
    def cmd(self, gcmd):
        self.calls.append('macro')

class ToolCommandTest(unittest.TestCase):
    """T1 of the U1's extruder and T1 of Happy Hare in one Klipper"""
    class GCode(object):
        def __init__(self):
            self.ready_gcode_handlers = {}
        def register_command(self, cmd, func, when_not_ready=False,
                             desc=None):
            if func is None:
                return self.ready_gcode_handlers.pop(cmd, None)
            if cmd in self.ready_gcode_handlers:
                raise ValueError("already registered")
            self.ready_gcode_handlers[cmd] = func
    def check(self, order):
        calls = []
        funcs = {'macro': GCodeMacro(calls).cmd,
                 'head': lambda gcmd: calls.append('head')}
        gcode = self.GCode()
        parallel_compat.share_tool_commands(gcode)
        for name in order:
            gcode.register_command('T1', funcs[name])
        for params in ({}, {'A': '0'}, {'A': '1'}):
            gcode.ready_gcode_handlers['T1'](params)
        self.assertEqual(calls, ['macro', 'head', 'macro'])
    def test_both_orders(self):
        self.check(['macro', 'head'])
        self.check(['head', 'macro'])
    def test_other_commands_still_collide(self):
        gcode = self.GCode()
        parallel_compat.share_tool_commands(gcode)
        for cmd, funcs in (('G28', (GCodeMacro([]).cmd, len)),
                           ('T1', (len, max))):
            gcode.register_command(cmd, funcs[0])
            with self.assertRaises(ValueError):
                gcode.register_command(cmd, funcs[1])

if __name__ == '__main__':
    logging.basicConfig(level=logging.ERROR)
    unittest.main(verbosity=2)
