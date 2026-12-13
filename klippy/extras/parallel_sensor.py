# Sensors usable by background (parallel) motion
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# A parallel sensor reports a boolean "filament present / triggered" state
# and notifies listeners (eventtime, state) on every change.  Listeners are
# used by background seek moves: the move is re-planned when the sensor
# changes, with no homing/drip mode and no toolhead flush.
#
# Sources:
#   [parallel_sensor NAME]
#   pin: ^PA1                      # direct MCU pin (buttons module)
#   switch_sensor: filament_switch_sensor foo
#                                  # wrap an existing Klipper filament sensor
#                                  # (also works for Happy Hare's mmu_* sensors)
#   object_attr: AFC_stepper lane1:prep_state
#                                  # poll an attribute of any printer object
#                                  # (AFC lane sensors, multiACE, ...)
#   invert: False
#   poll_interval: 0.010           # for object_attr only
#
# Lanes can also reference sensors inline without a section:
#   switch:filament_switch_sensor foo
#   attr:AFC_stepper lane1:prep_state
#   pin:^PA1   (not supported inline - use a section)

import logging

IDLE_POLL_TIME = 0.500      # attribute sensors nobody is waiting for

class ParallelSensorBase(object):
    def __init__(self, printer, name):
        self.printer = printer
        self.reactor = printer.get_reactor()
        self.name = name
        self.state = False
        self.last_change = 0.
        self.listeners = []
        self.change_count = 0
    def get_state(self):
        return self.state
    def add_listener(self, cb):
        if cb not in self.listeners:
            self.listeners.append(cb)
    def remove_listener(self, cb):
        if cb in self.listeners:
            self.listeners.remove(cb)
    def _set_state(self, eventtime, state):
        state = bool(state)
        if state == self.state:
            return
        self.state = state
        self.last_change = eventtime
        self.change_count += 1
        for cb in list(self.listeners):
            try:
                cb(eventtime, state)
            except Exception:
                logging.exception("parallel_sensor %s: listener error",
                                  self.name)
    def get_status(self, eventtime):
        return {'triggered': self.state, 'changes': self.change_count}

class PinSensor(ParallelSensorBase):
    def __init__(self, config, name, pin):
        ParallelSensorBase.__init__(self, config.get_printer(), name)
        buttons = self.printer.load_object(config, 'buttons')
        buttons.register_buttons([pin], self._button_handler)
    def _button_handler(self, eventtime, state):
        self._set_state(eventtime, state)

class SwitchSensorWrapper(ParallelSensorBase):
    """Wrap an existing filament_switch_sensor / filament_motion_sensor /
    Happy Hare sensor by intercepting its runout helper."""
    def __init__(self, printer, name, obj_name, invert=False):
        ParallelSensorBase.__init__(self, printer, name)
        self.obj_name = obj_name
        self.invert = invert
        self.helper = None
        printer.register_event_handler("klippy:connect", self._connect)
    def _connect(self):
        if self.helper is not None:
            return
        obj = self.printer.lookup_object(self.obj_name, None)
        if obj is None:
            raise self.printer.config_error(
                "parallel_sensor %s: unknown object '%s'"
                % (self.name, self.obj_name))
        helper = getattr(obj, 'runout_helper', obj)
        if not hasattr(helper, 'note_filament_present'):
            raise self.printer.config_error(
                "parallel_sensor %s: '%s' is not a filament sensor"
                % (self.name, self.obj_name))
        self.helper = helper
        orig = helper.note_filament_present
        wrapper = self
        def note_filament_present(*args, **kwargs):
            res = orig(*args, **kwargs)
            wrapper._poll(wrapper.reactor.monotonic())
            return res
        helper.note_filament_present = note_filament_present
        self.state = self._read()
    def _read(self):
        val = bool(getattr(self.helper, 'filament_present', False))
        return val != self.invert
    def _poll(self, eventtime):
        if self.helper is not None:
            self._set_state(eventtime, self._read())
    def get_state(self):
        # Never update self.state here: a status query between a change and
        # the notification would hide the change from the listeners
        if self.helper is not None:
            return self._read()
        return self.state

class AttrSensor(ParallelSensorBase):
    """Poll obj.attr (dotted attribute path allowed)."""
    def __init__(self, printer, name, obj_name, attr, invert=False,
                 poll_interval=0.010):
        ParallelSensorBase.__init__(self, printer, name)
        self.obj_name = obj_name
        self.attr = attr
        self.invert = invert
        self.poll_interval = poll_interval
        self.obj = None
        self.timer = None
        printer.register_event_handler("klippy:ready", self._ready)
    def _ready(self):
        self.obj = self.printer.lookup_object(self.obj_name, None)
        if self.obj is None:
            logging.error("parallel_sensor %s: unknown object '%s'",
                          self.name, self.obj_name)
            return
        self.state = self._read()
        self.timer = self.reactor.register_timer(self._poll_timer,
                                                 self.reactor.NOW)
    def _read(self):
        val = self.obj
        for part in self.attr.split('.'):
            if val is None:
                break
            val = getattr(val, part, None)
            if callable(val):
                val = val()
        return bool(val) != self.invert
    def _poll_timer(self, eventtime):
        try:
            self._set_state(eventtime, self._read())
        except Exception:
            logging.exception("parallel_sensor %s: poll error", self.name)
            return self.reactor.NEVER
        if not self.listeners:
            return eventtime + max(IDLE_POLL_TIME, self.poll_interval)
        return eventtime + self.poll_interval
    def add_listener(self, cb):
        ParallelSensorBase.add_listener(self, cb)
        if self.timer is not None:
            self.reactor.update_timer(self.timer, self.reactor.NOW)
    def get_state(self):
        # Live value - must not update self.state (see above)
        if self.obj is not None:
            return self._read()
        return self.state

class InvertedSensor(ParallelSensorBase):
    """'!name': a [parallel_sensor] the other way round."""
    def __init__(self, printer, name, source):
        ParallelSensorBase.__init__(self, printer, name)
        self.source = source
    def add_listener(self, cb):
        if not self.listeners:
            self.state = self.get_state()
            self.source.add_listener(self._event)
        ParallelSensorBase.add_listener(self, cb)
    def remove_listener(self, cb):
        ParallelSensorBase.remove_listener(self, cb)
        if not self.listeners:
            self.source.remove_listener(self._event)
    def _event(self, eventtime, state):
        self._set_state(eventtime, not state)
    def get_state(self):
        return not self.source.get_state()

class ParallelSensorSection(object):
    def __init__(self, config):
        self.printer = config.get_printer()
        self.name = config.get_name().split(None, 1)[1]
        pin = config.get('pin', None)
        switch = config.get('switch_sensor', None)
        attr = config.get('object_attr', None)
        invert = config.getboolean('invert', False)
        poll = config.getfloat('poll_interval', 0.010, above=0.001)
        count = sum([1 for x in (pin, switch, attr) if x])
        if count != 1:
            raise config.error("parallel_sensor %s: specify exactly one of"
                               " pin, switch_sensor, object_attr"
                               % (self.name,))
        if pin:
            self.sensor = PinSensor(config, self.name, pin)
        elif switch:
            self.sensor = SwitchSensorWrapper(self.printer, self.name,
                                              switch, invert)
        else:
            obj_name, a = _split_attr(config, attr)
            self.sensor = AttrSensor(self.printer, self.name, obj_name, a,
                                     invert, poll)
        gcode = self.printer.lookup_object('gcode')
        gcode.register_mux_command("QUERY_PARALLEL_SENSOR", "SENSOR",
                                   self.name, self.cmd_QUERY,
                                   desc="Report a parallel sensor state")
    # Delegate the sensor API
    def get_state(self):
        return self.sensor.get_state()
    def add_listener(self, cb):
        self.sensor.add_listener(cb)
    def remove_listener(self, cb):
        self.sensor.remove_listener(cb)
    def get_status(self, eventtime):
        return self.sensor.get_status(eventtime)
    def cmd_QUERY(self, gcmd):
        gcmd.respond_info("parallel_sensor %s: %s" % (
            self.name, "TRIGGERED" if self.get_state() else "open"))

def _split_attr(config, spec):
    if ':' not in spec:
        raise config.error("object_attr must be '<object name>:<attribute>'")
    obj_name, attr = spec.rsplit(':', 1)
    return obj_name.strip(), attr.strip()

def lookup_sensor(config, ref):
    """Resolve a sensor reference from a config option value."""
    if not ref:
        return None
    printer = config.get_printer()
    ref = key = ref.strip()
    # Stored on the printer object: a RESTART creates a new one and must not
    # see the sensors of the old one
    cache = getattr(printer, '_parallel_sensors', None)
    if cache is None:
        cache = printer._parallel_sensors = {}
    if key in cache:
        return cache[key]
    invert = False
    if ref.startswith('!'):
        invert = True
        ref = ref[1:].strip()
    if ref.startswith('switch:'):
        s = SwitchSensorWrapper(printer, ref, ref[7:].strip(), invert)
    elif ref.startswith('attr:'):
        obj_name, attr = _split_attr(config, ref[5:])
        s = AttrSensor(printer, ref, obj_name, attr, invert)
    else:
        s = printer.load_object(config, 'parallel_sensor %s' % (ref,))
        if invert:
            s = InvertedSensor(printer, key, s)
    cache[key] = s
    return s

def load_config_prefix(config):
    return ParallelSensorSection(config)
