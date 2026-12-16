# Simulation harness for the parallel lane manager
#
# Runs the REAL klippy reactor, the REAL parallel_motion engine (planner,
# chunked commit, sensor re-targeting, leases) and the REAL parallel_lanes
# manager against a simulated printer:
#   * time is virtual: the reactor's clock jumps to the next timer, so the
#     tests are deterministic, fast and need no compiled C helper
#   * print time == reactor monotonic time
#   * a timer emulates the step generation hook (step gen lead ~0.3s)
#   * a filament path model moves each lane's filament tip with its motor
#     and toggles gate / staged / toolhead sensors when tips cross them
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import os, sys, logging, collections, types
HERE = os.path.dirname(os.path.abspath(__file__))
KLIPPY = os.path.join(HERE, '..', '..', 'klippy')
sys.path.insert(0, os.path.abspath(KLIPPY))

def _stub(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod

class VirtualClock(object):
    now = 100.
    def monotonic(self):
        return self.now

class _StubLib(object):
    get_monotonic = staticmethod(lambda: VirtualClock.now)

# The simulation replaces MotionBackend, so the C helper is not needed
_stub('chelper', get_ffi=lambda: (None, _StubLib()))
if os.name == 'nt':
    for _name in ('fcntl', 'termios', 'pty'):
        _stub(_name)
import reactor as klippy_reactor
import jinja2
from extras import parallel_motion, parallel_sensor, parallel_lanes

class VirtualReactor(klippy_reactor.SelectReactor):
    """The real klippy reactor (timers, greenlets, callbacks, mutexes) with
    a virtual clock instead of the select() loop."""
    def __init__(self):
        klippy_reactor.SelectReactor.__init__(self)
        self.clock = VirtualClock()
        self.monotonic = self.clock.monotonic
    def _setup_async_callbacks(self):
        pass
    def _dispatch_loop(self):
        self._g_dispatch = klippy_reactor.greenlet.getcurrent()
        eventtime = self.monotonic()
        while self._process:
            timeout = self._check_timers(eventtime, False)
            self.clock.now += timeout
            eventtime = self.monotonic()
        self._g_dispatch = None

class CommandError(Exception):
    pass

class ConfigError(Exception):
    pass

######################################################################
# Fake config
######################################################################

_sentinel = object()

class FakeConfig(object):
    def __init__(self, printer, name, opts):
        self.printer = printer
        self.name = name
        self.opts = dict(opts)
        self.error = ConfigError
    def get_printer(self):
        return self.printer
    def get_name(self):
        return self.name
    def _get(self, option, default, conv):
        if option in self.opts:
            return conv(self.opts[option])
        if default is _sentinel:
            raise ConfigError("Option '%s' in section '%s' must be specified"
                              % (option, self.name))
        return default
    def get(self, option, default=_sentinel, **kw):
        return self._get(option, default, str)
    def getint(self, option, default=_sentinel, minval=None, maxval=None,
               **kw):
        return self._get(option, default, int)
    def getfloat(self, option, default=_sentinel, minval=None, maxval=None,
                 above=None, below=None, **kw):
        return self._get(option, default, float)
    def getboolean(self, option, default=_sentinel, **kw):
        return self._get(option, default,
                         lambda v: str(v).lower() in ('1', 'true', 'yes'))
    def getlist(self, option, default=_sentinel, sep=',', **kw):
        def conv(v):
            return [x.strip() for x in str(v).split(sep) if x.strip()]
        return self._get(option, default, conv)
    def getchoice(self, option, choices, default=_sentinel, **kw):
        v = self._get(option, default, str)
        if v not in choices:
            raise ConfigError("bad choice %s" % (v,))
        return choices[v]

######################################################################
# Fake Klipper objects
######################################################################

class Template(object):
    def __init__(self, text):
        self.t = jinja2.Template(text)
    def create_template_context(self):
        return {'printer': {'simulation': True}}
    def render(self, ctx=None):
        return self.t.render(**(ctx or self.create_template_context()))

class FakeGcodeMacro(object):
    def load_template(self, config, option, default=None):
        return Template(config.get(option, default or ''))

class FakeGcode(object):
    def __init__(self, printer):
        self.printer = printer
        self.commands = {}
        self.responses = []
        self.scripts = []
    def register_command(self, name, func, desc=None, **kw):
        if func is None:
            return self.commands.pop(name, None)
        self.commands[name] = func
    def register_mux_command(self, *args, **kw):
        pass
    def respond_info(self, msg, log=True):
        self.responses.append(msg)
        logging.info("RESPOND: %s", msg)
    def run_script_from_command(self, script):
        self.scripts.append(script)
        for line in script.strip().splitlines():
            self.printer.run_line(line.strip())
    run_script = run_script_from_command

class FakeMcu(object):
    def __init__(self, reactor):
        self.reactor = reactor
    def is_fileoutput(self):
        return False
    def estimated_print_time(self, eventtime):
        return eventtime

class FakeHeater(object):
    def __init__(self, reactor, name='extruder'):
        self.reactor = reactor
        self.name = name
        self.target = 0.
        self.temp = 25.
        self.can_extrude = True
        self.last = reactor.monotonic()
    def get_name(self):
        return self.name
    def set_temp(self, t):
        self.target = t
    def get_temp(self, eventtime):
        # Heat at 50C/s (fast sim)
        dt = eventtime - self.last
        self.last = eventtime
        if self.temp < self.target:
            self.temp = min(self.target, self.temp + 50. * dt)
        elif self.temp > self.target:
            self.temp = max(self.target, self.temp - 50. * dt)
        return self.temp, self.target

class FakeHeaters(object):
    def __init__(self, printer):
        self.printer = printer
    def set_temperature(self, heater, temp, wait=False):
        heater.set_temp(temp)
    def turn_off_all_heaters(self, print_time=0.):
        for obj in self.printer.objects.values():
            if isinstance(obj, FakeExtruder):
                obj.heater.set_temp(0.)

class FakeU1Heaters(FakeHeaters):
    """Snapmaker U1 heaters.py: only max_heating_extruders nozzles heat
    at the same time, the others wait in pending_extruders.  Same rules as
    PrinterHeaters.set_temperature() and _check_heater_queue()."""
    DELTA = 2.0     # INACTIVE_EXTRUDER_TEMP_DELTA
    def __init__(self, printer):
        FakeHeaters.__init__(self, printer)
        self.reactor = printer.reactor
        self.max_heating_extruders = 2
        self.active_heating_extruders = []
        self.pending_extruders = []
        self.heaters = {}
        self.reactor.register_timer(self._check_heater_queue,
                                    self.reactor.NOW)
    def _heater(self, name):
        return self.printer.objects[name].heater
    def _check_heater_queue(self, eventtime):
        active = []
        for h in self.active_heating_extruders:
            cur, target = self._heater(h).get_temp(eventtime)
            if cur < target - self.DELTA:
                active.append(h)
        self.active_heating_extruders = active
        while self.pending_extruders and \
              len(self.active_heating_extruders) < self.max_heating_extruders:
            name, temp = self.pending_extruders.pop(0)
            self.active_heating_extruders.append(name)
            self._heater(name).set_temp(temp)
        return eventtime + 1.
    def _remove_pending(self, name):
        self.pending_extruders = [(n, t) for n, t in self.pending_extruders
                                  if n != name]
    def _wait_for_temperature(self, heater):
        # M109: like PrinterHeaters._wait_for_temperature(), check_busy()
        eventtime = self.reactor.monotonic()
        while not self.printer.is_shutdown():
            cur, target = heater.get_temp(eventtime)
            if abs(target - cur) <= self.DELTA:
                break
            eventtime = self.reactor.pause(eventtime + 1.)
    def set_temperature(self, heater, temp, wait=False):
        name = heater.get_name()
        if temp > 0:
            if name in self.active_heating_extruders:
                heater.set_temp(temp)
                if wait:
                    self._wait_for_temperature(heater)
            elif len(self.active_heating_extruders) < \
                    self.max_heating_extruders:
                self.active_heating_extruders.append(name)
                heater.set_temp(temp)
                if wait:
                    self._wait_for_temperature(heater)
            else:
                cur = heater.get_temp(self.reactor.monotonic())[0]
                if cur + self.DELTA >= temp:
                    self._remove_pending(name)
                    heater.set_temp(temp)
                    if wait:
                        self._wait_for_temperature(heater)
                    return
                for i, (n, t) in enumerate(self.pending_extruders):
                    if n == name:
                        self.pending_extruders[i] = (name, temp)
                        break
                else:
                    self.pending_extruders.append((name, temp))
                if wait:
                    while (name, temp) in self.pending_extruders:
                        self.reactor.pause(self.reactor.monotonic() + 0.2)
                    while name in self.active_heating_extruders:
                        self._wait_for_temperature(heater)
                        self.reactor.pause(self.reactor.monotonic() + 0.2)
        else:
            if name in self.active_heating_extruders:
                self.active_heating_extruders.remove(name)
            self._remove_pending(name)
            heater.set_temp(temp)
    def turn_off_all_heaters(self, print_time=0.):
        self.active_heating_extruders = []
        self.pending_extruders = []
        FakeHeaters.turn_off_all_heaters(self, print_time)

class FakeStepper(object):
    """MCU_stepper stand-in: position follows the trapq it is attached to."""
    def __init__(self, name):
        self.name = name
        self.sk = 'owner_sk'
        self.tq = 'owner_tq'
        self.pos = 0.
        self.movers = {}            # trapq -> BackgroundMotion
        self.owner_calls = []
        self.reactor = None
    def get_name(self):
        return self.name
    def set_stepper_kinematics(self, sk):
        old, self.sk = self.sk, sk
        self.set_trapq(self.tq)     # like MCU_stepper
        return old
    def set_trapq(self, tq):
        self.pos = self.get_commanded_position()
        old, self.tq = self.tq, tq
        return old
    def set_position(self, coord):
        self.pos = coord[0]
    def get_commanded_position(self):
        mover = self.movers.get(id(self.tq))
        return self.pos if mover is None else mover.end_pos
    def generate_steps(self, t):
        pass

class FakeExtruderStepper(object):
    def __init__(self, stepper):
        self.stepper = stepper

class FakeExtruder(object):
    def __init__(self, reactor, name):
        self.name = name
        self.heater = FakeHeater(reactor, name)
        self.extruder_stepper = FakeExtruderStepper(FakeStepper(name))
        self.last_position = 0.
    def get_heater(self):
        return self.heater
    def get_name(self):
        return self.name

class FakeLookahead(object):
    def __init__(self):
        self.queue = []
    def get_last(self):
        return self.queue[-1] if self.queue else None

class FakeToolhead(object):
    def __init__(self, printer):
        self.printer = printer
        self.extruder = None
        self.lookahead = FakeLookahead()
        self.print_time = 0.
        self.e_pos = 0.
    def get_position(self):
        return [0., 0., 0., self.e_pos]
    def get_extruder(self):
        return self.extruder
    def set_extruder(self, extruder, pos):
        self.extruder = extruder

class SimBackend(object):
    """Replacement for parallel_motion.MotionBackend."""
    def __init__(self, printer):
        self.printer = printer
        self.reactor = printer.reactor
        self.mcu = printer.mcu
        self.is_mainline = True
        self.chunk_time = parallel_motion.CHUNK_TIME_MQ
        self.cartesian_new_api = True
        self.hooks = []
        self.last_sg = 0.
        self.appended = collections.defaultdict(list)
        self.lead = 0.3
        self.timer = self.reactor.register_timer(self._sg_timer,
                                                 self.reactor.NOW)
    @property
    def toolhead(self):
        return self.printer.lookup_object('toolhead')
    def allocate_trapq(self):
        return object()
    def trapq_append(self, tq, t, accel_t, cruise_t, decel_t, *a):
        self.appended[id(tq)].append((t, accel_t))
        if t < self.last_sg - 1e-6:
            raise AssertionError("append in the past %.4f < %.4f"
                                 % (t, self.last_sg))
    def finalize_trapq(self, tq, t):
        pass
    def alloc_cartesian_sk(self):
        return 'lease_sk'
    def kin_flush_delay(self):
        return 0.001
    def last_step_gen_time(self):
        return self.last_sg
    def est_print_time(self, eventtime=None):
        if eventtime is None:
            eventtime = self.reactor.monotonic()
        return eventtime
    def safe_start_time(self):
        return max(self.est_print_time() + 0.15, self.last_sg + 0.051)
    def note_activity(self, t):
        pass
    def register_hook(self, cb):
        self.hooks.append(cb)
    def _sg_timer(self, eventtime):
        sg = eventtime + self.lead
        for cb in self.hooks:
            cb(sg)
        self.last_sg = max(self.last_sg, sg)
        return eventtime + 0.05

_RealLease = parallel_motion.StepperLease

class SimLease(_RealLease):
    """The real lease; tells the fake stepper which mover drives it."""
    def __init__(self, pm, stepper, name=None):
        _RealLease.__init__(self, pm, stepper, name)
        stepper.movers[id(self.mover.trapq)] = self.mover

class FakePrinter(object):
    command_error = CommandError
    config_error = ConfigError
    def __init__(self):
        self.reactor = VirtualReactor()
        self.shutdown_state = False
        self.objects = {}
        self.handlers = collections.defaultdict(list)
        self.mcu = FakeMcu(self.reactor)
        self.objects['mcu'] = self.mcu
        self.gcode = FakeGcode(self)
        self.objects['gcode'] = self.gcode
        self.objects['gcode_macro'] = FakeGcodeMacro()
        self.objects['heaters'] = FakeHeaters(self)
        self.objects['toolhead'] = FakeToolhead(self)
        self.sections = {}
    def get_reactor(self):
        return self.reactor
    def is_shutdown(self):
        return self.shutdown_state
    def lookup_object(self, name, default=_sentinel):
        if name in self.objects:
            return self.objects[name]
        if default is _sentinel:
            raise ConfigError("Unknown object %s" % (name,))
        return default
    def lookup_objects(self, module=None):
        return [(n, o) for n, o in self.objects.items()
                if module is None or n.split()[0] == module]
    def load_object(self, config, name, default=_sentinel):
        if name in self.objects:
            return self.objects[name]
        if name == 'parallel_motion':
            parallel_motion.StepperLease = SimLease
            pm = parallel_motion.PrinterParallelMotion.__new__(
                parallel_motion.PrinterParallelMotion)
            pm.printer = self
            pm.reactor = self.reactor
            pm.backend = SimBackend(self)
            pm.movers = []
            pm.leases = {}
            pm.lease_by_stepper = {}
            pm.manual_steppers = {}
            pm.is_ready = False
            pm.quiet_steppers = []
            pm._orig_set_extruder = None
            pm._picking = None
            pm.busy_checks = []
            pm.backend.register_hook(pm._step_gen_hook)
            self.objects[name] = pm
            self.register_event_handler("klippy:connect", pm._handle_connect)
            return pm
        if name == 'parallel_lanes':
            obj = parallel_lanes.ParallelLanes(FakeConfig(
                self, name, self.sections.get(name, {})))
            self.objects[name] = obj
            return obj
        if name.startswith('parallel_sensor '):
            return self.objects[name]
        if default is not _sentinel:
            return default
        raise ConfigError("cannot load %s" % (name,))
    def register_event_handler(self, event, cb):
        self.handlers[event].append(cb)
    def send_event(self, event, *args):
        return [cb(*args) for cb in self.handlers.get(event, [])]
    def run_line(self, line):
        parts = line.split()
        cmd = parts[0].upper()
        if cmd == 'ACTIVATE_EXTRUDER':
            params = dict(p.split('=', 1) for p in parts[1:])
            ext = self.objects[params['EXTRUDER']]
            self.objects['toolhead'].set_extruder(ext, ext.last_position)
            self.activations.append(ext.name)
        elif cmd == 'E':
            # "E <mm>": move the active extruder and every lane synced to it
            dist = float(parts[1])
            th = self.objects['toolhead']
            th.e_pos += dist
            for name, l in self.path.lanes.items():
                bgs = self.sim_bgs.get(name)
                if bgs is not None and bgs.synced == th.extruder.name:
                    l['tip0'] += dist
            self.reactor.pause(self.reactor.monotonic() + abs(dist) / 50.)
        else:
            self.other_lines.append(line)

######################################################################
# Filament path model
######################################################################

class SimSensor(parallel_sensor.ParallelSensorBase):
    pass

class SimBGS(object):
    """Minimal background_stepper stand-in (same API as BackgroundStepper)."""
    def __init__(self, pm, name, velocity=60., accel=600.):
        self.name = name
        self.mover = parallel_motion.BackgroundMotion(pm, name)
        self.velocity = velocity
        self.accel = accel
        self.synced = None
        self.sync_log = []
        self.enabled = True
    def get_mover(self):
        return self.mover
    def move(self, distance, speed=None, accel=None, at_lookahead=False,
             delay=0., label=None):
        req = parallel_motion.MotionRequest(
            'move', target=distance, relative=True,
            speed=speed or self.velocity, accel=accel or self.accel)
        return self.mover.submit(req)
    def seek(self, distance, sensor, trigger_state=True, offset=0.,
             speed=None, seek_speed=None, window=None, accel=None,
             max_overshoot=10., **kw):
        req = parallel_motion.MotionRequest(
            'seek', target=distance, relative=True,
            speed=speed or self.velocity, accel=accel or self.accel,
            seek_speed=seek_speed or 10., seek_window=window or 0.,
            sensor=sensor, trigger_state=trigger_state,
            trigger_offset=offset, max_overshoot=max_overshoot)
        return self.mover.submit(req)
    def stop(self):
        self.mover.stop()
    def set_enable(self, enable):
        if self.mover.is_busy():
            raise CommandError("%s: can not disable while moving" % self.name)
        self.enabled = enable
    def sync_to_extruder(self, name):
        # Same rules as BackgroundStepper.sync_to_extruder()
        if name and not self.mover.wait_idle(timeout=60.,
                                             steps_generated=True):
            raise CommandError("timeout")
        self.synced = name
        self.sync_log.append(name)
        self.mover.set_lock("synced to %s" % (name,) if name else None)

class FilamentPath(object):
    """Lane tip position = tip0 + motor displacement (+ extruder grip).

    Positions are measured from the lane gate along the path to the head:
      gate sensor:     tip > -50 (filament present at the gate)
      staged sensor:   tip >= staged_pos
      toolhead sensor: tip >= toolhead_pos (shared by the head's lanes)
    """
    def __init__(self, printer, staged_pos=500., toolhead_pos=600.):
        self.printer = printer
        self.reactor = printer.reactor
        self.lanes = {}
        self.staged_pos = staged_pos
        self.toolhead_pos = toolhead_pos
        self.head_sensors = {}
        self.timer = self.reactor.register_timer(self._update,
                                                 self.reactor.NOW)
    def add_lane(self, name, head, mover, tip0):
        st = SimSensor(self.printer, name + '_staged')
        gate = SimSensor(self.printer, name + '_gate')
        gate.state = tip0 > -50.
        st.state = tip0 >= self.staged_pos
        self.lanes[name] = {'mover': mover, 'tip0': tip0, 'base': 0.,
                            'head': head, 'staged': st, 'gate': gate}
        if head not in self.head_sensors:
            self.head_sensors[head] = SimSensor(self.printer, head + '_th')
        return gate, st, self.head_sensors[head]
    def tip(self, name, t=None):
        l = self.lanes[name]
        lease = l.get('lease')
        if lease is None:
            return l['tip0'] + l['mover'].get_position(t)
        return l['tip0'] + lease.total_moved + (
            lease.mover.get_position(t) if lease.active else 0.)
    def _update(self, eventtime):
        heads = collections.defaultdict(bool)
        for name, l in self.lanes.items():
            tip = self.tip(name, eventtime)
            l['staged']._set_state(eventtime, tip >= self.staged_pos)
            l['gate']._set_state(eventtime, tip > -50.)
            heads[l['head']] |= tip >= self.toolhead_pos
        for head, s in self.head_sensors.items():
            s._set_state(eventtime, heads[head])
        return eventtime + 0.005

######################################################################
# Build a simulated multi-head printer
######################################################################

def build(heads, lanes, mgr_opts=None, staged_pos=500., toolhead_pos=600.,
          use_sensors=True, setup=None):
    """heads: list of (head_name, head_opts)
    lanes: list of (lane_name, head_name, tools, initial_state, opts)"""
    printer = FakePrinter()
    printer.activations = []
    printer.other_lines = []
    printer.sections['parallel_lanes'] = mgr_opts or {}
    pm = printer.load_object(None, 'parallel_motion')
    mgr = printer.load_object(None, 'parallel_lanes')
    path = printer.path = FilamentPath(printer, staged_pos, toolhead_pos)
    if setup is not None:
        setup(printer)
    for hname, hopts in heads:
        ext = FakeExtruder(printer.reactor, hname)
        printer.objects[hname] = ext
        parallel_lanes.ParallelHead(FakeConfig(printer, 'parallel_head %s'
                                               % hname, hopts), mgr)
    printer.objects['toolhead'].extruder = printer.objects[heads[0][0]]
    bgs_map = printer.sim_bgs = {}
    for lname, hname, tools, state, opts in lanes:
        bgs = SimBGS(pm, 'bg_' + lname)
        bgs_map[lname] = bgs
        printer.objects['background_stepper bg_' + lname] = bgs
        tip0 = {'empty': -100., 'parked': 0.,
                'staged': staged_pos + float(opts.get('staged_offset', 0.)),
                'loaded': toolhead_pos + 20.}[state]
        gate, st, th = path.add_lane(lname, hname, bgs.mover, tip0)
        sensors = {}
        if use_sensors:
            printer.objects['parallel_sensor %s_gate' % lname] = gate
            printer.objects['parallel_sensor %s_staged' % lname] = st
            printer.objects['parallel_sensor %s_th' % hname] = th
            sensors = {'gate_sensor': '%s_gate' % lname,
                       'staged_sensor': '%s_staged' % lname,
                       'toolhead_sensor': '%s_th' % hname}
        o = {'head': hname, 'tools': ','.join(str(t) for t in tools),
             'driver': 'stepper', 'stepper': 'bg_' + lname,
             'initial_state': state}
        o.update(sensors)
        o.update(opts)
        parallel_lanes.ParallelLane(FakeConfig(printer, 'parallel_lane %s'
                                               % lname, o), mgr)
    printer.send_event("klippy:connect")
    printer.send_event("klippy:ready")
    return printer, mgr, path, bgs_map

def run(printer, main, timeout=600.):
    """Run main(printer) inside a reactor greenlet (acts as the G-Code
    command context) and stop the reactor when it returns."""
    reactor = printer.reactor
    result = {}
    def runner(eventtime):
        try:
            result['value'] = main(printer)
        except Exception as e:
            logging.exception("sim main failed")
            result['error'] = e
        finally:
            reactor.end()
    reactor.register_callback(runner)
    def watchdog(eventtime):
        result['error'] = AssertionError("simulation timeout")
        reactor.end()
        return reactor.NEVER
    reactor.register_timer(watchdog, reactor.monotonic() + timeout)
    reactor.run()
    if 'error' in result:
        raise result['error']
    return result.get('value')

def sleep(printer, seconds):
    r = printer.reactor
    end = r.monotonic() + seconds
    while r.monotonic() < end:
        r.pause(min(end, r.monotonic() + 0.05))
