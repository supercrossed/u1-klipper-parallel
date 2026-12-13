#!/usr/bin/env python3
# Host side of the lane coprocessor, with a fake serial connection
#
#   python3 test/parallel/test_coprocessor.py
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sim_harness as sim
from extras import lane_coprocessor as lc

class FakeTransport(object):
    def __init__(self):
        self.lines = []
        self.connected = True
    def send(self, line):
        if not self.connected:
            raise lc.CoproError("not connected")
        self.lines.append(line)

def build():
    copro = lc.LaneCoprocessor.__new__(lc.LaneCoprocessor)
    copro.printer = sim.FakePrinter()
    copro.reactor = copro.printer.reactor
    copro.name, copro.kind = 'mmu', 'serial'
    copro.transport = FakeTransport()
    copro.connected, copro.version, copro.channels = True, None, 0
    copro.next_rid = 1
    copro.requests, copro.sensors = {}, {}
    copro.positions, copro.busy = {}, {}
    return copro

class CoprocessorTest(unittest.TestCase):
    def test_sensor_states_after_connect(self):
        copro = build()
        sensor = copro.get_sensor(1)
        copro.handle_line(0., "HELLO lanecopro 1 2 4")
        self.assertEqual(copro.transport.lines, ["STATUS 0", "STATUS 1"])
        self.assertFalse(sensor.get_state())
        copro.handle_line(0., "ST 0 0 0.000 2")
        self.assertTrue(sensor.get_state())
        copro.handle_line(0., "EV 1 0")
        self.assertFalse(sensor.get_state())
    def test_seek(self):
        copro = build()
        motor = lc.SerialLaneMotor(None, copro, 1)
        req = motor.seek(500., copro.get_sensor(0), True, -30., 80., 10.,
                         40., 600.)
        self.assertEqual(copro.transport.lines,
                         ["SEEK 1 1 500.0000 80.000 10.000 40.000 0 1"
                          " -30.0000 600.0"])
        self.assertTrue(motor.is_busy())
        copro.handle_line(0., "DONE 1 triggered 271.500")
        self.assertTrue(req.triggered)
        self.assertEqual(motor.get_position(), 271.5)
    def test_unplugged(self):
        copro = build()
        motor = lc.SerialLaneMotor(None, copro, 0)
        req = motor.move(100., 50., 500.)
        copro.transport.connected = False
        copro.on_disconnect()
        self.assertEqual(req.result, 'error')
        # Must not raise: PARALLEL_CANCEL stops every lane
        motor.stop()
        # Everything else is a command error, not a printer shutdown
        import gcode
        with self.assertRaises(gcode.CommandError):
            motor.move(100., 50., 500.)

if __name__ == '__main__':
    unittest.main(verbosity=2)
