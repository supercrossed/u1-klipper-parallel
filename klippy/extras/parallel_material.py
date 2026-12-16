# Material aware tool preloading: temperatures, distances and timing
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
#   [parallel_material PETG]
#   aliases: PCTG               # other names that use these values
#   print_temp: 245             # used if the slicer does not send a value
#   load_temp: 240              # head temperature to push filament in
#   unload_temp: 235            # head temperature to pull filament out
#   standby_temp: 180           # a preloaded head waits at this temperature
#   preheat_time: 45            # heat to print_temp this long before a swap
#   preload_lead_time: 0        # start the preload at most this long before
#                               # the swap (0 = as early as possible)
#   unload_distance / unload_speed / grip_distance / grip_speed
#   purge_length / purge_speed  # handed to the macros
#
# Every option is optional.  Values that are not set come from the section
# [parallel_material default], then from the [parallel_head].
#
# Where the information comes from
# --------------------------------
#   PARALLEL_SET_MATERIAL T=<tool> MATERIAL=<name> TEMP=<C>  (slicer start
#       G-Code or scripts/parallel_preload.py), else AFC / Happy Hare / the
#       U1's filament settings, else "material:" of the [parallel_lane]
#   PARALLEL_TOOL_ETA T=<tool> ETA=<seconds>  (parallel_preload.py): "tool T
#       is needed in about ETA seconds".  Repeated several times before
#       each change, a timer interpolates in between.

import logging

# option -> (minimum, maximum)
OPTIONS = {
    'print_temp': (0., 500.), 'load_temp': (0., 500.),
    'unload_temp': (0., 500.), 'standby_temp': (0., 500.),
    'preheat_time': (0., 3600.), 'preload_lead_time': (0., 7200.),
    'unload_distance': (0., 2000.), 'unload_speed': (0.1, 200.),
    'grip_distance': (0., 500.), 'grip_speed': (0.1, 200.),
    'purge_length': (0., 1000.), 'purge_speed': (0.1, 100.)}

POLL_TIME = 1.      # while a swap is announced: is the print paused?
# An announced swap that is this late on the active head is already over
LATE_TIME = 5.
# A tool that was preheated but not used is cooled down again
PREHEAT_TIMEOUT = 900.

def normalize(name):
    # "PLA Silk", "pla_silk" and "PLA  SILK" are the same
    return '_'.join(str(name or '').replace('_', ' ').split()).upper()

class ParallelMaterial(object):
    def __init__(self, config, planner):
        self.name = config.get_name().split(None, 1)[1].strip()
        self.aliases = list(config.getlist('aliases', ()))
        self.values = {}
        for opt, (minval, maxval) in OPTIONS.items():
            self.values[opt] = config.getfloat(opt, None, minval=minval,
                                               maxval=maxval)
        planner.add_material(self)

class MaterialPlanner(object):
    """What is printed with which tool, and when it is needed."""
    def __init__(self, mgr):
        self.mgr = mgr
        self.printer = mgr.printer
        self.reactor = mgr.reactor
        self.materials = {}     # normalized name / alias -> material
        self.tools = {}         # tool -> {'material', 'temp', 'standby'}
        self.eta = {}           # tool -> estimated time of its swap
        self.deferred = set()   # tools whose preload waits for its time
        self.preheated = {}     # head name -> (tool, expiry time)
        self.after_pause = set()    # heads that RESUME heats for nobody
        self.warned = set()         # tools without a print temperature
        self.last_tick = None
        self.timer = self.reactor.register_timer(self._tick)
        gcode = self.printer.lookup_object('gcode')
        for cmd in ('PARALLEL_SET_MATERIAL', 'PARALLEL_TOOL_ETA',
                    'PARALLEL_PREHEAT', 'PARALLEL_TUNE'):
            gcode.register_command(cmd, getattr(self, 'cmd_' + cmd),
                                   desc=getattr(self, 'cmd_%s_help' % cmd))
    def add_material(self, material):
        for name in [material.name] + material.aliases:
            key = normalize(name)
            other = self.materials.get(key)
            if other is not None:
                raise self.printer.config_error(
                    "parallel_material: '%s' is used by '%s' and '%s'"
                    % (name, other.name, material.name))
            self.materials[key] = material
    # Lookup
    def find(self, name):
        """Best match: exact name, base name (PLA-CF -> PLA), default."""
        key = normalize(name)
        while key:
            if key in self.materials:
                return self.materials[key]
            cut = max([key.rfind(c) for c in '-+_/.'])
            if cut <= 0:
                break
            key = key[:cut]
        return self.materials.get('DEFAULT')
    def _lane_tools(self, lane):
        return [t for t, l in self.mgr.tool_map.items() if l is lane]
    def describe(self, lane, tool=None):
        """(material name, print temperature) of the filament in a lane."""
        name = temp = None
        for t in ([tool] if tool is not None else self._lane_tools(lane)):
            info = self.tools.get(t, {})
            name = name or info.get('material')
            temp = temp or info.get('temp')
        if lane.compat is not None and not (name and temp):
            try:
                c_name, c_temp = lane.compat.get_material(lane)
                name, temp = name or c_name, temp or c_temp
            except Exception:
                logging.exception("parallel_material: framework lookup")
        if lane.material_source is not None:
            name = name or lane.material_source()
        name = name or lane.material
        if not temp:
            temp = self._value(name, 'print_temp')
        return name or "", temp or 0.
    def _value(self, name, option):
        for m in (self.find(name), self.materials.get('DEFAULT')):
            if m is not None and m.values[option] is not None:
                return m.values[option]
        return None
    def value(self, lane, option, default=None):
        """Effective value of a tuning option for the filament in a lane."""
        if option == 'standby_temp':
            for t in self._lane_tools(lane):
                standby = self.tools.get(t, {}).get('standby')
                if standby is not None:
                    return standby
        res = self._value(self.describe(lane)[0], option)
        return default if res is None else res
    # Timing
    def seconds_to_swap(self, tool):
        eta = self.eta.get(tool)
        if eta is None:
            return None
        return max(0., eta - self.reactor.monotonic())
    def note_eta(self, tool, seconds):
        self.eta[tool] = self.reactor.monotonic() + seconds
        self.reactor.update_timer(self.timer, self.reactor.NOW)
    def arrived(self, tool):
        self.eta.pop(tool, None)
        self.deferred.discard(tool)
    def head_activated(self, head):
        """Any tool change path (also T commands of AFC / Happy Hare)."""
        self.preheated.pop(head.name, None)
        now = self.reactor.monotonic()
        for lane in head.lanes:
            for t in self._lane_tools(lane):
                if t in self.eta and self.eta[t] <= now + LATE_TIME:
                    self.arrived(t)
    def note_heaters_off(self):
        self.eta.clear()
        self.deferred.clear()
        self.preheated.clear()
        self.after_pause.clear()
    def note_paused_heat(self, head):
        self.after_pause.add(head.name)
        self.reactor.update_timer(self.timer, self.reactor.NOW)
    def _resumed(self):
        """Cool down what PAUSE had stored while a preload was heating."""
        names, self.after_pause = self.after_pause, set()
        for name in names:
            head = self.mgr.heads[name]
            if head.is_active() or name in self.preheated:
                continue
            lane, standby = head.loaded_lane, None
            if lane is not None and self.describe(lane)[1]:
                standby = self.value(lane, 'standby_temp')
            head.resumed(standby)
    def clear(self):
        self.eta.clear()
        self.deferred.clear()
        self.warned.clear()
        for name in list(self.preheated):
            self._cool_down(name)
    def defer(self, tool, lane):
        """True: it is too early to preload 'tool', done later by _tick()."""
        lead = self.value(lane, 'preload_lead_time', 0.)
        if not lead or tool not in self.eta:
            return False
        if self.eta[tool] - self.reactor.monotonic() <= lead:
            self.deferred.discard(tool)
            return False
        self.deferred.add(tool)
        return True
    def _next_on_head(self, tool, lane):
        # With several lanes per head only the first swap counts
        for t, eta in self.eta.items():
            other = self.mgr.tool_map.get(t)
            if t != tool and other is not None and \
               other.head is lane.head and eta < self.eta[tool]:
                return False
        return True
    def _hold_while_paused(self, eventtime):
        """The print is paused: every announced swap moves back."""
        last, self.last_tick = self.last_tick, eventtime
        if not self.mgr.is_paused():
            return False
        # Not more than one poll: the timer may have slept before that
        passed = min(eventtime - (eventtime if last is None else last),
                     POLL_TIME)
        for tool in self.eta:
            self.eta[tool] += passed
        for name, (tool, expiry) in self.preheated.items():
            self.preheated[name] = (tool, expiry + passed)
        return True
    def _tick(self, eventtime):
        # Timer: must not pause
        if self._hold_while_paused(eventtime):
            return eventtime + POLL_TIME
        self._resumed()
        wake = eventtime + (POLL_TIME if self.eta or self.preheated
                            else 3600.)
        for tool in list(self.eta):
            lane = self.mgr.tool_map.get(tool)
            if lane is None or lane.head is None:
                continue
            eta = self.eta[tool]
            if eventtime > eta + LATE_TIME and lane.head.is_active():
                # AFC / Happy Hare changed the lane on the active head
                self.arrived(tool)
                continue
            if tool in self.deferred:
                start = eta - self.value(lane, 'preload_lead_time', 0.)
                if eventtime >= start:
                    self.deferred.discard(tool)
                    try:
                        self.mgr.prepare(tool, defer=False)
                    except self.printer.command_error as e:
                        logging.info("parallel_material: T%d: %s", tool, e)
                else:
                    wake = min(wake, start)
            preheat = self.value(lane, 'preheat_time', 0.)
            done = self.preheated.get(lane.head.name)
            if not preheat or (done is not None and done[0] == tool):
                continue
            start = eta - preheat
            if eventtime < start:
                wake = min(wake, start)
            elif not lane.head.is_active() and \
                 self._next_on_head(tool, lane):
                self.preheat(tool, lane)
        for name, (tool, expiry) in list(self.preheated.items()):
            if eventtime >= expiry:
                logging.info("parallel_material: T%d was not used, cooling"
                             " down %s", tool, name)
                self.eta.pop(tool, None)
                self._cool_down(name)
            else:
                wake = min(wake, expiry)
        return max(wake, eventtime + 0.100)
    def preheat(self, tool, lane, temp=None):
        temp = temp or self.describe(lane, tool)[1]
        if not temp:
            return
        head = lane.head
        # Already preheated for a later swap: that one can wait
        replace = head.name in self.preheated
        self.preheated[head.name] = (tool, self.reactor.monotonic()
                                     + PREHEAT_TIMEOUT)
        self.mgr.debug("preheat %s to %.0f for T%d" % (head.name, temp,
                                                       tool))
        head.request_temp(temp, lower=replace)
    def _cool_down(self, head_name):
        tool, expiry = self.preheated.pop(head_name)
        head = self.mgr.heads[head_name]
        lane = self.mgr.tool_map.get(tool)
        if head.is_active() or lane is None:
            return
        # Not if it was turned off or cooled down in the meantime
        head.cool_to(self.value(lane, 'standby_temp', 0.))
    # Parameters for change_gcode, arrival_gcode, load_gcode, unload_gcode
    def template_params(self, head, lane, tool, old):
        name, temp = self.describe(lane, tool)
        v = self.value
        load_temp = v(lane, 'load_temp', head.idle_load_temp)
        if not temp:
            # Nothing would heat the toolhead: better the load temperature
            temp = load_temp or v(lane, 'unload_temp', head.idle_unload_temp)
            if tool is not None and tool not in self.warned:
                self.warned.add(tool)
                self.mgr.respond(
                    "parallel: T%d (%s): no print temperature known, using"
                    " %.0f. Set print_temp in [parallel_material %s] or send"
                    " PARALLEL_SET_MATERIAL T=%d TEMP=..." % (
                        tool, name or "no material", temp,
                        name or "default", tool))
        unload_temp = self.describe(old or lane)[1]
        if old is not None and not head.needs_prime:
            o_name, o_temp = self.describe(old)
        else:
            # Empty, or the filament in it was never purged
            o_name, o_temp = head.residue
        return {
            'TOOL': tool, 'MATERIAL': name, 'TEMP': temp,
            'OLD_MATERIAL': o_name, 'OLD_TEMP': o_temp,
            # The rest of the old material has to melt as well
            'PURGE_TEMP': max(temp, o_temp),
            'LOAD_TEMP': load_temp or temp,
            'UNLOAD_TEMP': v(old or lane, 'unload_temp',
                             head.idle_unload_temp) or unload_temp,
            'UNLOAD_DISTANCE': v(old or lane, 'unload_distance',
                                 head.idle_unload_distance),
            # -1: not set for this material, the macro uses its own default
            'PURGE_LENGTH': v(lane, 'purge_length', -1.),
            'PURGE_SPEED': v(lane, 'purge_speed', -1.)}
    def get_status(self, eventtime):
        res = {}
        for tool, lane in self.mgr.tool_map.items():
            name, temp = self.describe(lane, tool)
            eta = self.eta.get(tool)
            res[str(tool)] = {
                'material': name, 'temp': temp,
                'eta': (None if eta is None
                        else round(max(0., eta - eventtime), 1))}
        return res
    # Commands
    cmd_PARALLEL_SET_MATERIAL_help = (
        "Material of a tool: T=<tool> [MATERIAL=<name>] [TEMP=<C>]"
        " [STANDBY=<C>]")
    def cmd_PARALLEL_SET_MATERIAL(self, gcmd):
        tool = gcmd.get_int('T', minval=0)
        info = self.tools.setdefault(tool, {})
        name = gcmd.get('MATERIAL', None)
        if name is not None:
            info['material'] = name.strip().strip('"')
        for key, param in (('temp', 'TEMP'), ('standby', 'STANDBY')):
            value = gcmd.get_float(param, None, minval=0., maxval=500.)
            if value is not None:
                info[key] = value
        self.warned.discard(tool)
        # Part of the tool plan that survives a power loss
        self.mgr.request_save()
    cmd_PARALLEL_TOOL_ETA_help = (
        "Tell when a tool is needed: T=<tool> ETA=<seconds>")
    def cmd_PARALLEL_TOOL_ETA(self, gcmd):
        tool = gcmd.get_int('T', minval=0)
        eta = gcmd.get_float('ETA', minval=0.)
        if tool in self.mgr.tool_map:
            self.note_eta(tool, eta)
    cmd_PARALLEL_PREHEAT_help = (
        "Heat the parked head of a tool: T=<tool> [TEMP=<C>]")
    def cmd_PARALLEL_PREHEAT(self, gcmd):
        tool = gcmd.get_int('T', minval=0)
        lane = self.mgr.lane_for_tool(tool)
        temp = gcmd.get_float('TEMP', None, above=0., maxval=500.)
        if lane.head.is_active():
            return
        self.preheat(tool, lane, temp)
        self.reactor.update_timer(self.timer, self.reactor.NOW)
    cmd_PARALLEL_TUNE_help = (
        "Show or change a [parallel_material] until the next restart:"
        " MATERIAL=<name> [<option>=<value> ...]")
    def cmd_PARALLEL_TUNE(self, gcmd):
        name = gcmd.get('MATERIAL')
        material = self.materials.get(normalize(name))
        if material is None:
            known = sorted(set([m.name for m in self.materials.values()]))
            raise gcmd.error("Unknown parallel_material '%s' (known: %s)"
                             % (name, ", ".join(known)))
        changed = []
        for opt, (minval, maxval) in OPTIONS.items():
            value = gcmd.get_float(opt.upper(), None, minval=minval,
                                   maxval=maxval)
            if value is not None:
                material.values[opt] = value
                changed.append("%s: %g" % (opt, value))
        if changed:
            gcmd.respond_info("[parallel_material %s] changed until the next"
                              " restart, copy to your config to keep it:\n%s"
                              % (material.name, "\n".join(changed)))
            return
        gcmd.respond_info("[parallel_material %s]\n%s" % (
            material.name, "\n".join(
                ["%s: %g" % (o, v) for o, v in material.values.items()
                 if v is not None])))

def load_config_prefix(config):
    mgr = config.get_printer().load_object(config, 'parallel_lanes')
    return ParallelMaterial(config, mgr.materials)
