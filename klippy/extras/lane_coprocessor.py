# Lane coprocessor: run lane motors outside Klipper's timeline
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Preloading a lane does not need to be synchronized with the print head,
# so the lane motors can live on a completely independent controller:
#
#   transport: serial      ESP32 / RP2040 running firmware/lane_coprocessor
#                          (simple line protocol, see docs)
#   transport: klippy_uds  a second Klipper instance (running this fork)
#                          driven through its API unix socket; its lanes are
#                          [background_stepper] sections on its own MCU(s)
#
#   [lane_coprocessor mmu]
#   transport: serial
#   serial: /dev/serial/by-id/usb-Espressif_...
#   baud: 115200
#
#   [lane_coprocessor mmu2]
#   transport: klippy_uds
#   uds: /home/lava/printer_data/comms/klippy_mmu.sock
#
# Lanes:
#   [parallel_lane a0]
#   driver: coprocessor
#   coprocessor: mmu
#   channel: 0                 # serial: firmware channel
#   remote_stepper: lane_a0    # klippy_uds: background_stepper on remote
#   staged_sensor: copro:mmu:1 # coprocessor sensor index 1 (serial) or
#                              # remote parallel_sensor name (klippy_uds)
#
# Sensors on the coprocessor make seeks exact (the firmware stops the motor
# itself).  Host sensors also work: the host sends XTRIG when its sensor
# triggers and the firmware re-plans from that moment.

import logging, os, json, socket, errno
import gcode
from . import parallel_sensor

PROTO_VERSION = 1
POLL_TIME = 0.050

# A command error: an unplugged board must not shut down the printer
class CoproError(gcode.CommandError):
    pass

######################################################################
# Requests
######################################################################

class CoproRequest(object):
    def __init__(self, rid, kind, channel=None):
        self.rid = rid
        self.kind = kind
        self.channel = channel
        self.done = False
        self.result = None
        self.end_pos = None
        self.start_pos = None
        self.triggered = False
        self.trigger_pos = None
        self.callbacks = []
    def finish(self, result, pos=None):
        if self.done:
            return
        self.done = True
        self.result = result
        self.end_pos = pos
        self.triggered = (result == 'triggered')
        for cb in self.callbacks:
            try:
                cb(self)
            except Exception:
                logging.exception("lane_coprocessor: callback error")
    def wait(self, reactor, timeout=None, can_pause=True):
        eventtime = reactor.monotonic()
        end = None if timeout is None else eventtime + timeout
        while not self.done:
            if end is not None and eventtime > end:
                return False
            eventtime = reactor.pause(eventtime + POLL_TIME)
        return True

class CoproSensor(parallel_sensor.ParallelSensorBase):
    def __init__(self, printer, copro, index):
        parallel_sensor.ParallelSensorBase.__init__(
            self, printer, "copro:%s:%s" % (copro.name, index))
        self.copro = copro
        self.index = index

######################################################################
# Serial transport (ESP32 / RP2040 firmware)
######################################################################

class SerialTransport(object):
    def __init__(self, copro, config):
        self.copro = copro
        self.printer = copro.printer
        self.reactor = copro.reactor
        self.port = config.get('serial')
        self.baud = config.getint('baud', 115200)
        self.ser = None
        self.fd_handle = None
        self.buf = b""
        self.reconnect_timer = self.reactor.register_timer(self._connect)
    def start(self):
        self.reactor.update_timer(self.reconnect_timer, self.reactor.NOW)
    def _connect(self, eventtime):
        try:
            import serial
        except ImportError:
            logging.error("lane_coprocessor: pyserial missing")
            return self.reactor.NEVER
        try:
            self.ser = serial.Serial(self.port, self.baud, timeout=0,
                                     write_timeout=0.2)
        except Exception as e:
            logging.info("lane_coprocessor %s: connect failed (%s)",
                         self.copro.name, e)
            return eventtime + 5.
        self.fd_handle = self.reactor.register_fd(self.ser.fileno(),
                                                  self._read_ready)
        self.copro.on_connect()
        self.send("HELLO")
        return self.reactor.NEVER
    def _disconnect(self):
        if self.fd_handle is not None:
            self.reactor.unregister_fd(self.fd_handle)
            self.fd_handle = None
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
        self.copro.on_disconnect()
        self.reactor.update_timer(self.reconnect_timer,
                                  self.reactor.monotonic() + 2.)
    def _read_ready(self, eventtime):
        try:
            data = os.read(self.ser.fileno(), 4096)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            logging.warning("lane_coprocessor %s: read error %s",
                            self.copro.name, e)
            self._disconnect()
            return
        if not data:
            self._disconnect()
            return
        self.buf += data
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            line = line.strip().decode('ascii', 'replace')
            if line:
                self.copro.handle_line(eventtime, line)
    def send(self, line):
        if self.ser is None:
            raise CoproError("coprocessor %s not connected"
                             % (self.copro.name,))
        try:
            self.ser.write((line + "\n").encode('ascii'))
        except Exception as e:
            self._disconnect()
            raise CoproError("coprocessor %s write failed: %s"
                             % (self.copro.name, e))

######################################################################
# Klippy API socket transport (second Klipper instance)
######################################################################

class KlippyUdsTransport(object):
    def __init__(self, copro, config):
        self.copro = copro
        self.printer = copro.printer
        self.reactor = copro.reactor
        self.path = config.get('uds')
        self.sock = None
        self.fd_handle = None
        self.buf = b""
        self.next_id = 1
        self.pending = {}
        self.reconnect_timer = self.reactor.register_timer(self._connect)
    def start(self):
        self.reactor.update_timer(self.reconnect_timer, self.reactor.NOW)
    def _connect(self, eventtime):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(self.path)
            s.setblocking(False)
        except Exception as e:
            logging.info("lane_coprocessor %s: uds connect failed (%s)",
                         self.copro.name, e)
            return eventtime + 5.
        self.sock = s
        self.fd_handle = self.reactor.register_fd(s.fileno(),
                                                  self._read_ready)
        self.copro.on_connect()
        return self.reactor.NEVER
    def _disconnect(self):
        if self.fd_handle is not None:
            self.reactor.unregister_fd(self.fd_handle)
            self.fd_handle = None
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        for cb in self.pending.values():
            cb({'error': {'message': 'disconnected'}})
        self.pending = {}
        self.copro.on_disconnect()
        self.reactor.update_timer(self.reconnect_timer,
                                  self.reactor.monotonic() + 2.)
    def _read_ready(self, eventtime):
        try:
            data = self.sock.recv(65536)
        except socket.error as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return
            self._disconnect()
            return
        if not data:
            self._disconnect()
            return
        self.buf += data
        while b"\x03" in self.buf:
            msg, self.buf = self.buf.split(b"\x03", 1)
            try:
                obj = json.loads(msg.decode())
            except ValueError:
                continue
            cb = self.pending.pop(obj.get('id'), None)
            if cb is not None:
                cb(obj)
    def call(self, method, params, callback=None):
        if self.sock is None:
            raise CoproError("coprocessor %s not connected"
                             % (self.copro.name,))
        rid = self.next_id
        self.next_id += 1
        if callback is not None:
            self.pending[rid] = callback
        data = json.dumps({'id': rid, 'method': method,
                           'params': params}).encode() + b"\x03"
        try:
            self.sock.sendall(data)
        except socket.error as e:
            self._disconnect()
            raise CoproError("uds send failed: %s" % (e,))
        return rid
    def script(self, script, callback=None):
        return self.call('gcode/script', {'script': script}, callback)
    def query(self, objects, callback):
        return self.call('objects/query', {'objects': objects}, callback)

######################################################################
# Coprocessor object
######################################################################

class LaneCoprocessor(object):
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.name = config.get_name().split(None, 1)[1]
        self.kind = config.getchoice('transport', {
            'serial': 'serial', 'klippy_uds': 'klippy_uds'}, 'serial')
        if self.kind == 'serial':
            self.transport = SerialTransport(self, config)
        else:
            self.transport = KlippyUdsTransport(self, config)
        self.connected = False
        self.version = None
        self.channels = 0
        self.next_rid = 1
        self.requests = {}
        self.sensors = {}
        self.positions = {}
        self.busy = {}
        self.printer.register_event_handler("klippy:ready", self._ready)
        gcode = self.printer.lookup_object('gcode')
        gcode.register_mux_command("LANE_COPRO", "NAME", self.name,
                                   self.cmd_LANE_COPRO,
                                   desc="Send a raw line to a coprocessor")
    def _ready(self):
        self.transport.start()
    def on_connect(self):
        self.connected = True
        logging.info("lane_coprocessor %s connected", self.name)
    def on_disconnect(self):
        self.connected = False
        for req in list(self.requests.values()):
            req.finish('error')
        self.requests = {}
    def get_sensor(self, index):
        s = self.sensors.get(index)
        if s is None:
            s = self.sensors[index] = CoproSensor(self.printer, self, index)
        return s
    # Serial protocol
    def handle_line(self, eventtime, line):
        parts = line.split()
        cmd = parts[0].upper()
        try:
            if cmd == 'HELLO':
                self.version = parts[2] if len(parts) > 2 else '?'
                self.channels = int(parts[3]) if len(parts) > 3 else 0
                logging.info("lane_coprocessor %s: %s", self.name, line)
                # EV lines only report changes: ask for the current states
                for ch in range(self.channels):
                    self.transport.send("STATUS %d" % (ch,))
            elif cmd == 'DONE':
                rid = int(parts[1])
                req = self.requests.pop(rid, None)
                pos = float(parts[3]) if len(parts) > 3 else None
                if req is not None:
                    if pos is not None and req.channel is not None:
                        self.positions[req.channel] = pos
                    req.finish(parts[2], pos)
            elif cmd == 'ERR':
                rid = int(parts[1])
                req = self.requests.pop(rid, None)
                logging.warning("lane_coprocessor %s: %s", self.name, line)
                if req is not None:
                    req.finish('error')
            elif cmd == 'EV':
                ch_sensor = int(parts[1])
                state = parts[2] == '1'
                self.get_sensor(ch_sensor)._set_state(eventtime, state)
            elif cmd == 'ST':
                ch = int(parts[1])
                self.busy[ch] = parts[2] == '1'
                self.positions[ch] = float(parts[3])
                bits = int(parts[4]) if len(parts) > 4 else 0
                for i in range(16):
                    if i in self.sensors:
                        self.sensors[i]._set_state(eventtime,
                                                   bool(bits & (1 << i)))
            elif cmd == 'OK':
                pass
            else:
                logging.info("lane_coprocessor %s: %s", self.name, line)
        except (ValueError, IndexError):
            logging.warning("lane_coprocessor %s: bad line '%s'",
                            self.name, line)
        except CoproError as e:
            # The connection broke while answering
            logging.warning("lane_coprocessor: %s", e)
    def _new_request(self, kind, channel):
        rid = self.next_rid
        self.next_rid = (self.next_rid % 1000000) + 1
        req = CoproRequest(rid, kind, channel)
        self.requests[rid] = req
        return req
    def serial_move(self, ch, dist, speed, accel):
        req = self._new_request('move', ch)
        self.transport.send("MOVE %d %d %.4f %.3f %.1f"
                            % (req.rid, ch, dist, speed, accel))
        return req
    def serial_seek(self, ch, dist, speed, seek_speed, window, sensor,
                    trigger, offset, accel):
        req = self._new_request('seek', ch)
        idx = -1
        if isinstance(sensor, CoproSensor) and sensor.copro is self:
            idx = sensor.index
        elif sensor is not None:
            # Host sensor: forward the trigger to the firmware
            def listener(eventtime, state, ch=ch, req=req, trig=trigger):
                if state == trig and not req.done:
                    try:
                        self.transport.send("XTRIG %d" % (ch,))
                    except CoproError:
                        pass
            sensor.add_listener(listener)
            req.callbacks.append(lambda r: sensor.remove_listener(listener))
            if sensor.get_state() == trigger:
                req.finish('triggered', None)
                return req
        self.transport.send("SEEK %d %d %.4f %.3f %.3f %.3f %d %d %.4f %.1f"
                            % (req.rid, ch, dist, speed, seek_speed, window,
                               idx, 1 if trigger else 0, offset, accel))
        return req
    def serial_stop(self, ch):
        self.transport.send("STOP %d" % (ch,))
    cmd_LANE_COPRO_help = "Send a raw line to a lane coprocessor"
    def cmd_LANE_COPRO(self, gcmd):
        line = gcmd.get('LINE')
        if self.kind == 'serial':
            self.transport.send(line)
        else:
            self.transport.script(line)
    def get_status(self, eventtime):
        return {'connected': self.connected, 'version': self.version or "",
                'channels': self.channels, 'transport': self.kind,
                'positions': dict((str(k), v)
                                  for k, v in self.positions.items())}

######################################################################
# Lane motor adapters
######################################################################

class SerialLaneMotor(object):
    kind = 'coprocessor'
    def __init__(self, lane, copro, channel):
        self.lane = lane
        self.copro = copro
        self.channel = channel
        self.last_req = None
    def acquire(self):
        return True
    def release(self):
        return True
    def move(self, distance, speed, accel):
        self.last_req = self.copro.serial_move(self.channel, distance, speed,
                                               accel)
        return self.last_req
    def seek(self, distance, sensor, trigger, offset, speed, seek_speed,
             window, accel):
        self.last_req = self.copro.serial_seek(
            self.channel, distance, speed, seek_speed, window, sensor,
            trigger, offset, accel)
        return self.last_req
    def stop(self):
        try:
            self.copro.serial_stop(self.channel)
        except CoproError as e:
            # Nothing to stop without a connection
            logging.warning("lane_coprocessor: %s", e)
    def is_busy(self):
        return self.last_req is not None and not self.last_req.done
    def can_sync(self):
        return False
    def sync_to_extruder(self, name):
        raise CoproError("coprocessor lanes can not be synced")
    def get_position(self):
        return self.copro.positions.get(self.channel, 0.)

class RemoteLaneMotor(object):
    """A background_stepper on a second Klipper instance."""
    kind = 'remote'
    def __init__(self, lane, copro, remote_stepper):
        self.lane = lane
        self.copro = copro
        self.remote = remote_stepper
        self.reactor = copro.reactor
        self.last_req = None
        self.position = 0.
    def acquire(self):
        return True
    def release(self):
        return True
    def _start(self, script, kind):
        req = CoproRequest(0, kind)
        tr = self.copro.transport
        obj = "background_stepper %s" % (self.remote,)
        state = {'seen_busy': False, 'polls': 0}
        def on_query(resp):
            st = resp.get('result', {}).get('status', {}).get(obj)
            if st is None:
                req.finish('error')
                return
            self.position = st.get('position', self.position)
            busy = st.get('busy', False)
            state['polls'] += 1
            if busy:
                state['seen_busy'] = True
            if not busy and (state['seen_busy'] or state['polls'] > 3):
                req.finish(st.get('last_result') or 'ok',
                           st.get('position'))
                return
            self.reactor.register_callback(poll,
                                           self.reactor.monotonic() + 0.1)
        def poll(eventtime):
            try:
                tr.query({obj: ['busy', 'last_result', 'position']},
                         on_query)
            except CoproError:
                req.finish('error')
        def on_script(resp):
            if 'error' in resp:
                logging.warning("lane_coprocessor remote: %s",
                                resp['error'])
                req.finish('error')
                return
            poll(self.reactor.monotonic())
        tr.script(script, on_script)
        self.last_req = req
        return req
    def move(self, distance, speed, accel):
        return self._start("BG_STEPPER STEPPER=%s DISTANCE=%.4f SPEED=%.3f"
                           " ACCEL=%.1f" % (self.remote, distance, speed,
                                            accel), 'move')
    def seek(self, distance, sensor, trigger, offset, speed, seek_speed,
             window, accel):
        sname = getattr(sensor, 'remote_name', None) or \
            getattr(sensor, 'index', None)
        if sname is None:
            raise CoproError("remote seeks need a remote sensor"
                             " (copro:<name>:<remote parallel_sensor>)")
        return self._start(
            "BG_STEPPER STEPPER=%s SEEK=%.4f SENSOR=%s TRIGGER=%d"
            " OFFSET=%.4f SPEED=%.3f SEEK_SPEED=%.3f WINDOW=%.3f ACCEL=%.1f"
            % (self.remote, distance, sname, 1 if trigger else 0, offset,
               speed, seek_speed, window, accel), 'seek')
    def stop(self):
        try:
            self.copro.transport.script("BG_STEPPER STEPPER=%s STOP=1"
                                        % (self.remote,))
        except CoproError as e:
            logging.warning("lane_coprocessor: %s", e)
    def is_busy(self):
        return self.last_req is not None and not self.last_req.done
    def can_sync(self):
        return False
    def sync_to_extruder(self, name):
        raise CoproError("remote lanes can not be synced")
    def get_position(self):
        return self.position

######################################################################
# Hooks used by parallel_lanes / parallel_sensor
######################################################################

def read_lane_options(config, driver):
    o = {'coprocessor': config.get('coprocessor')}
    if driver == 'coprocessor':
        o['channel'] = config.getint('channel', 0, minval=0)
    else:
        o['remote_stepper'] = config.get('remote_stepper')
    printer = config.get_printer()
    printer.load_object(config, 'lane_coprocessor %s' % (o['coprocessor'],))
    return o

def make_lane_motor(lane, opts):
    copro = lane.printer.lookup_object('lane_coprocessor %s'
                                       % (opts['coprocessor'],))
    if 'remote_stepper' in opts:
        return RemoteLaneMotor(lane, copro, opts['remote_stepper'])
    return SerialLaneMotor(lane, copro, opts['channel'])

def lookup_copro_sensor(config, spec):
    # spec: "<coprocessor name>:<sensor index or remote sensor name>"
    name, idx = spec.split(':', 1)
    printer = config.get_printer()
    copro = printer.load_object(config, 'lane_coprocessor %s' % (name,))
    if copro.kind == 'serial':
        return copro.get_sensor(int(idx))
    s = copro.get_sensor(idx)
    s.remote_name = idx
    return s

def load_config_prefix(config):
    return LaneCoprocessor(config)
