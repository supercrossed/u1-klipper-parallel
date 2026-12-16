#!/usr/bin/env python3
# Load every file of config/parallel in the real klippy (batch mode)
#
#   python3 test/parallel/run_config_tests.py [--dict atmega2560.dict]
#
# Every lane layout has to load, its macros have to run, and tool changes
# with loaded heads have to go through.  Board specific pins are replaced by
# pins of the test MCU, AFC / Happy Hare sections by small stand-ins.
#
# --klipper <checkout> loads the examples in another Klipper, for example a
# current checkout of Klipper3d/klipper (the U1 layouts need a U1).
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse, glob, json, os, re, shutil, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
CONFIG = os.path.join(ROOT, 'config', 'parallel')
sys.path.insert(0, HERE)
import make_test_dict

# Stand-ins for the add-ons: just enough for sensors and motors
STUBS = {
    'AFC_hub.py': """
class Hub:
    def __init__(self, config):
        self.switch_pin = config.get('switch_pin')
        # As in AFC: an EMU hub is only "any load switch is pressed"
        self.hub_clear_move_dis = 5. if self.is_virtual_pin() else 65.
        self.state = False
    def is_virtual_pin(self):
        return self.switch_pin == 'virtual'
    def get_status(self, eventtime):
        return {'state': self.state}
def load_config_prefix(config):
    return Hub(config)
""",
    'AFC_stepper.py': """
import stepper
def load_config_prefix(config):
    res = stepper.PrinterStepper(config)
    config.get_printer().load_object(config, 'force_move')
    def set_loaded(loaded):
        res.tool_loaded = loaded
    res.set_tool_loaded = lambda gcmd: set_loaded(True)
    res.set_tool_unloaded = lambda gcmd: set_loaded(False)
    res.prep_state = True           # filament in the lane
    res.raw_load_state = False      # behind its load switch
    res.long_moves_accel = 120.     # AFC's default on the EMU
    res.is_direct_hub = lambda: False
    hub = config.get('hub', None)
    res.hub_obj = None
    def connect():
        if hub is not None:
            res.hub_obj = printer.lookup_object('AFC_hub ' + hub)
    printer = config.get_printer()
    printer.register_event_handler('klippy:connect', connect)
    return res
""",
    'fake_sensor.py': """
class Helper:
    filament_present = False
    sensor_enabled = True
    def note_filament_present(self, eventtime, state):
        self.filament_present = state
class Sensor:
    def __init__(self, config):
        self.runout_helper = Helper()
        for name in config.getlist('names'):
            config.get_printer().add_object(name, self)
    def get_status(self, eventtime):
        return {'filament_detected': False, 'enabled': True}
    def get_extruder_map_index(self, index):    # U1: print_task_config
        return index
def load_config(config):
    return Sensor(config)
"""}
# What Klipper Parallel made of the AFC lanes after klippy:ready
STUBS['afc_check.py'] = """
def load_config(config):
    printer = config.get_printer()
    def cmd(gcmd):
        mgr = printer.lookup_object('parallel_lanes')
        for name in mgr.lane_order:
            lane = mgr.lanes[name]
            gcmd.respond_info('CHECK %s %.0f %.0f %.0f %.0f' % (
                name, mgr._staged_point(lane), mgr._sensor_distance(lane),
                lane.accel, lane.motor.accel))
    printer.lookup_object('gcode').register_command('AFC_CHECK', cmd)
"""
# In batch mode every extruder counts as hot enough
STUBS['cold_heater.py'] = """
def load_config(config):
    printer = config.get_printer()
    def ready():
        printer.lookup_object('extruder').get_heater().can_extrude = False
    printer.register_event_handler('klippy:ready', ready)
"""
STUBS['mmu_stepper.py'] = STUBS['AFC_stepper.py']
STUBS['filament_feed.py'] = """
def load_config_prefix(config):
    return object()
"""

STEPPER = """
[%s]
step_pin: addon:PA%d
dir_pin: addon:PB%d
enable_pin: addon:PC%d
microsteps: 16
rotation_distance: 22.6
"""

HEADS = """
[extruder%d]
step_pin: addon:PK%d
dir_pin: addon:PJ%d
enable_pin: addon:PH%d
microsteps: 16
rotation_distance: 4.95
nozzle_diameter: 0.400
filament_diameter: 1.750
heater_pin: addon:PL%d
sensor_type: EPCOS 100K B57560G104F
sensor_pin: addon:PF%d
control: watermark
min_temp: 0
max_temp: 300
max_extrude_only_distance: 200
max_extrude_only_velocity: 100
"""

# The U1's own macros and commands that core/*.cfg uses
U1 = """
[respond]
[force_move]
[gcode_macro MOVE_TO_DISCARD_FILAMENT_POSITION]
gcode:
    G90
    G1 X200 Y200 F12000
[gcode_macro MOVE_TO_XY_IDLE_POSITION_EXTRUDER]
gcode:
    G90
    G1 X190 Y150 F12000
[gcode_macro INNER_CUTOFF_BASE_DISCARD]
gcode:
[gcode_macro INNER_ROUGHLY_CLEAN_NOZZLE_BASE_DISCARD]
gcode:
[gcode_macro INNER_DISCARD_FILAMENT_BASE_DISCARD]
gcode:
"""
PICK = """
[gcode_macro %s]
gcode:
    ACTIVATE_EXTRUDER EXTRUDER=extruder%s
"""

BEGIN = ['G28', 'G90', 'M83', 'G1 X50 Y50 Z5 F6000',
         '_PRINT_START_PARALLEL']
MATERIALS = ['PARALLEL_SET_MATERIAL T=%d MATERIAL="%s" TEMP=%d' % m
             for m in ((0, 'PLA', 220), (1, 'PETG', 245), (4, 'Silk PLA', 225),
                       (2, 'ABS', 260))]
END = ['G1 X60 Y60 F6000', '_PRINT_END_PARALLEL', '_CANCEL_PRINT_PARALLEL',
       'PARALLEL_STATUS']

def loaded(lane):
    return 'PARALLEL_LANE_SET LANE=%s STATE=loaded' % (lane,)

# With both heads loaded a change is a swap plus purge.  The macros of the
# lane change on the active head are called directly, time does not pass in
# batch mode so background operations can not finish here.
CHANGE = ['PARALLEL_SET_SEQUENCE SEQ=0,1,0 PREPARE=0',
          'PARALLEL_TOOL_CHANGE T=1', 'G1 X70 Y70 E1 F3000',
          'PARALLEL_TOOL_CHANGE T=0', 'G1 X50 Y50 E1 F3000',
          '_PARALLEL_ACTIVE_UNLOAD UNLOAD_TEMP=210 UNLOAD_DISTANCE=60'
          ' MATERIAL="Silk PLA"',
          '_PARALLEL_ACTIVE_LOAD LOAD_TEMP=215 TEMP=220 PURGE_TEMP=245'
          ' GRIP_DISTANCE=20 PURGE_LENGTH=75 NEW_LANE=1',
          '_PARALLEL_ARRIVAL NEW_LANE=1 TEMP=220']

LAYOUTS = {
    'u1-steppers': [loaded('a0'), loaded('a1')] + CHANGE,
    'u1-native-plus-stepper': [loaded('a0'), loaded('a1')] + CHANGE,
    # 8 lanes on two heads: T4 is the first tool of the second head
    'u1-afc': [loaded('lane1'), loaded('lane5')]
              + [l.replace('T=1', 'T=4') for l in CHANGE],
    # EMU: lane1 and lane2 on toolhead 0, T2 is lane3 on toolhead 1
    'u1-afc-emu': [loaded('lane1'), loaded('lane3')]
                  + [l.replace('T=1', 'T=2') for l in CHANGE],
    'u1-happy-hare': [],
    # One MMU on head 1: T1 and T5 are two of its gates
    'u1-emu': [loaded('gate0')] + CHANGE,
}

# "The MMU is on another toolhead" in docs/Parallel_AFC_HappyHare.md: the EMU
# on toolhead 2, single spools on the others
SPOOL1 = """[parallel_lane spool1]
head: extruder1
tools: 1
driver: u1_feeder
feeder: left
channel: 0
initial_state: loaded
"""

def emu_on_toolhead_2(cfgdir):
    fn = os.path.join(cfgdir, 'parallel', 'lanes', 'u1-emu.cfg')
    with open(fn) as f:
        text = f.read()
    text = text.replace('head: extruder1\ntools: 1\n',
                        'head: extruder2\ntools: 2\n')
    text = text.replace('head: extruder1\n', 'head: extruder2\n')
    text = re.sub(r'\[parallel_lane spool2\]\n(?:(?!\[).*\n)*',
                  lambda m: SPOOL1 + '\n', text)
    with open(fn, 'w') as f:
        f.write(text)
    with open(os.path.join(ROOT, 'docs', 'Parallel_AFC_HappyHare.md'),
              encoding='utf-8') as f:
        assert SPOOL1 in f.read(), "the guide has another spool1"

COLD_CUT = """
[cold_heater]
[gcode_macro _PARALLEL_USER_TIP]
gcode:
    {action_respond_info("CUT AT %s" % printer.extruder.target)}
[gcode_macro SHOW_TARGET]
gcode:
    {action_respond_info("HEATER BACK AT %s" % printer.extruder.target)}
"""

# "One AFC unit, single spools on the others" in the same guide
def afc_one_unit(cfgdir):
    with open(os.path.join(ROOT, 'docs', 'Parallel_AFC_HappyHare.md'),
              encoding='utf-8') as f:
        guide = f.read()
    guide = guide[guide.index('### One AFC unit, single spools'):]
    fn = os.path.join(cfgdir, 'parallel', 'lanes', 'u1-afc.cfg')
    with open(fn) as f:
        text = f.read()
    text = text[:text.index('[parallel_lane lane5]')]
    with open(fn, 'w') as f:
        f.write(text + re.search(r'(?s)```ini\n(.*?)```', guide).group(1))

######################################################################
# Machine G-code for OrcaSlicer (config/parallel/orcaslicer)
######################################################################

# What the slicer would fill in
SLICER = {
    'initial_extruder': 1, 'initial_tool': 1, 'total_layer_count': 50,
    'nozzle_temperature': [220] * 7, 'curr_bed_type': 'Textured PEI Plate',
    'nozzle_temperature_initial_layer': [225] * 7,
    'bed_temperature_initial_layer_single': 60, 'bed_mesh_algo': 'bicubic',
    'min_vitrification_temperature': 60, 'bed_mesh_probe_count': [5, 5],
    'adaptive_bed_mesh_min': [10, 10], 'adaptive_bed_mesh_max': [99, 99],
    'next_extruder': 4, 'flush_length': 83.5, 'old_retract_length': 0.8,
    'use_firmware_retraction': 0}
# The test printer knows these, all others of the U1 become empty macros
KNOWN = ['SET_VELOCITY_LIMIT', 'MOVE_TO_XY_IDLE_POSITION_EXTRUDER',
         'MOVE_TO_DISCARD_FILAMENT_POSITION', 'PICK_EXTRUDER',
         'M140', 'M190']
# PICK_EXTRUDER: put together from the name of the extruder.  The other two
# are lines of the standard profile that Klipper 2.1.0 answers with
# "Unknown command" and goes on
NOT_IN_SOURCES = ['PICK_EXTRUDER', 'SET_PRINT_AUTO_BED_LEVELING',
                  'SET_TIME_LAPSE_CAMERA']

def slicer_gcode(name, enable=(), **changes):
    """One of the files with its placeholders filled in"""
    values = dict(SLICER, **changes)
    with open(os.path.join(CONFIG, 'orcaslicer', name)) as f:
        text = f.read()
    # Lines a user activates
    for line in enable:
        assert '\n;' + line + '\n' in text, line
        text = text.replace('\n;' + line + '\n', '\n' + line + '\n')
    lines, use, done = [], True, False
    for line in text.splitlines():
        m = re.match(r'\{(if|elsif|else|endif)\s*(.*)\}$', line)
        if m:
            word, cond = m.groups()
            if word in ('if', 'endif'):
                done = False
            use = word == 'endif' or (not done and (
                word == 'else' or bool(eval(cond, {}, values))))
            done = done or use
            continue
        if use:
            line = re.sub(r'\{([^}]+)\}',
                          lambda m: str(eval(m.group(1), {}, values)), line)
            lines.append(re.sub(r'\[(\w+)\]',
                                lambda m: str(values[m.group(1)]), line))
    return lines

def u1_commands(lines):
    """Commands in these lines.  Stops if the U1 does not have one."""
    sources = ''
    for path in ('lava/*.cfg', 'klippy/*.py', 'klippy/*/*.py'):
        for fn in glob.glob(os.path.join(ROOT, *path.split('/'))):
            with open(fn, encoding='utf-8') as f:
                sources += f.read()
    found = []
    for line in lines:
        m = re.match(r'([A-Z]\w{4,}|M140|M190|M10[67])\b', line)
        if m is None or m.group(1) in found or \
           m.group(1).startswith('MMU_'):
            continue
        cmd = m.group(1)
        if cmd not in NOT_IN_SOURCES and not re.match(r'M\d', cmd) and \
           not re.search(r'gcode_macro %s\]|[\'"]%s[\'"]|def cmd_%s\('
                         % (cmd, cmd, cmd), sources):
            raise SystemExit("FAIL the U1 has no command " + cmd)
        found.append(cmd)
    return found

class Tester(object):
    def __init__(self, python, dictfile, tmp, other=None):
        self.python, self.dict, self.tmp = python, dictfile, tmp
        self.klippy = os.path.join(tmp, 'klippy')
        self.other = other
        shutil.copytree(os.path.join(other or ROOT, 'klippy'), self.klippy,
                        ignore=shutil.ignore_patterns('__pycache__'))
        if other is not None:
            extras = os.path.join(ROOT, 'klippy', 'extras')
            for f in glob.glob(os.path.join(extras, 'parallel_*.py')) + [
                    os.path.join(extras, 'background_stepper.py')]:
                shutil.copy(f, os.path.join(self.klippy, 'extras'))
        for name, text in STUBS.items():
            with open(os.path.join(self.klippy, 'extras', name), 'w') as f:
                f.write(text)
        self.failed = 0
    def _fix_pins(self, text):
        # gpio<n> of the example board -> a pin of the test MCU
        def pin(m):
            n = int(m.group(1))
            return 'P%s%d' % ('ACLFGHJK'[n // 8], n % 8)
        return re.sub(r'gpio(\d+)', pin, text)
    def prepare(self, layout, tool_changes=None, custom=''):
        cfgdir = os.path.join(self.tmp, 'cfg')
        shutil.rmtree(cfgdir, ignore_errors=True)
        shutil.copytree(os.path.join(HERE, 'batch'), cfgdir)
        shutil.copytree(CONFIG, os.path.join(cfgdir, 'parallel'))
        # The same steps as in the README
        with open(os.path.join(CONFIG, 'parallel.cfg')) as f:
            main = f.read()
        line = '#[include parallel/lanes/%s.cfg]' % (layout,)
        assert line in main, "parallel.cfg does not list " + layout
        with open(os.path.join(cfgdir, 'parallel.cfg'), 'w') as f:
            f.write(main.replace(line, line[1:]))
        if self.other is not None:
            # Options that only Snapmaker's Klipper knows
            fn = os.path.join(cfgdir, 'u1min.cfg')
            with open(fn) as f:
                text = f.read()
            with open(fn, 'w') as f:
                f.write(re.sub(r'(?m)^max_\w+_extruder_num:.*\n', '', text))
        for fn in glob.glob(os.path.join(cfgdir, 'parallel', '*', '*.cfg')):
            with open(fn) as f:
                text = f.read()
            if tool_changes is not None:
                text = text.replace('tool_changes: framework',
                                    'tool_changes: ' + tool_changes)
            with open(fn, 'w') as f:
                f.write(self._fix_pins(text))
        cfg = ['[include u1min.cfg]', '[include parallel.cfg]',
               '[mcu addon]\nserial: /dev/null', U1]
        for i in range(2, 4):
            cfg.append(HEADS % ((i,) + (i,) * 5))
        for i in range(4):
            cfg.append(PICK % ('PICK_EXTRUDER%s' % (i or '',), i or ''))
        if layout == 'u1-afc-emu':
            # The EMU's hub is virtual
            cfg.append('[AFC_hub emu]\nswitch_pin: virtual\n[afc_check]')
            cfg += [STEPPER % ('AFC_stepper lane%d' % (i + 1,), i, i, i)
                    + 'hub: emu\n' for i in range(5)]
        if layout == 'u1-afc':
            cfg += ['[AFC_hub Turtle_%d]\nswitch_pin: PA0' % (i,) for i in (1, 2)]
            cfg += [STEPPER % ('AFC_stepper lane%d' % (i + 1,), i, i, i)
                    for i in range(8)]
        elif layout == 'u1-happy-hare':
            cfg.append("[fake_sensor]\nnames:"
                       " filament_switch_sensor mmu_shared_exit")
            cfg += self._gear_steppers()
        elif layout == 'u1-emu':
            cfg.append("[filament_feed left]\n[filament_feed right]\n"
                       "[fake_sensor]\nnames: " + ", ".join(
                           ['filament_switch_sensor mmu_exit_%d' % (i,)
                            for i in range(4)]))
            if os.path.exists(os.path.join(self.klippy, 'extras',
                                           'fake_sensor.py')):
                cfg += self._gear_steppers()
        fn = os.path.join(cfgdir, 'test.cfg')
        with open(fn, 'w') as f:
            f.write('\n'.join(cfg + [custom]) + '\n')
        return fn
    def _gear_steppers(self):
        return [STEPPER % ('mmu_stepper unit0_gear' + ('_%d' % (i,) if i
                                                       else ''), i, i, i)
                for i in range(4)]
    def run(self, name, cfg, lines, mcus=(), error=None):
        gcode = os.path.join(self.tmp, 'test.gcode')
        log = os.path.join(self.tmp, 'test.log')
        if os.path.exists(log):
            os.unlink(log)
        with open(gcode, 'w') as f:
            f.write('\n'.join(lines) + '\n')
        cmd = self.python + [
            os.path.join(self.klippy, 'klippy.py'), cfg, '-i', gcode,
            '-o', os.path.join(self.tmp, 'test.serial'), '-l', log,
            '-d', self.dict]
        for mcu in mcus:
            cmd += ['-d', '%s=%s' % (mcu, self.dict)]
        res = make_test_dict.run_klippy(cmd, log)
        text = ''
        if os.path.exists(log):
            with open(log, encoding='utf-8', errors='replace') as f:
                text = f.read()
        # Only the part after the start, not eg the memory locking attempt
        text = text[max(0, text.find('start args:')):]
        bad = res.returncode or re.search(r'Traceback|Unknown command', text)
        if error is not None:
            ok = bool(re.search(error, text))
        else:
            ok = not bad
        print("%s %s" % ("PASS" if ok else "FAIL", name))
        if not ok:
            self.failed += 1
            tail = text[text.find('=======================\n', 50):]
            print(res.stdout.decode('utf-8', 'replace')[-1500:])
            for m in re.finditer(r'Traceback|Unknown command', text):
                print(text[max(0, m.start() - 300):m.start() + 1200])
            print(tail[-3000:])
        return text

def macro_commands(lines, printer, sections):
    """The commands of these lines, with the START_PRINT macros unrolled"""
    import jinja2, shlex
    env = jinja2.Environment('{%', '%}', '{', '}')
    res = []
    for line in lines:
        line = line.split(';')[0].strip()
        if not line:
            continue
        name, _, raw = line.partition(' ')
        if name not in sections:
            res.append(' '.join(line.split()))
            continue
        params = dict(p.split('=', 1) for p in shlex.split(raw))
        # Parameters reach the macro in upper case
        params = {k.upper(): v for k, v in params.items()}
        text = env.from_string(sections[name]).render(
            params=params, rawparams=raw, printer=printer)
        res += macro_commands(text.splitlines(), printer, sections)
    return res

def test_simple_start():
    """The short start G-code does the same as the long one"""
    with open(os.path.join(CONFIG, 'user', 'print_start.cfg')) as f:
        text = re.sub(r'(?m)^\s*#.*\n', '', f.read())
    sections = {}
    for m in re.finditer(
            r'(?ms)^\[gcode_macro (\w+)\]\n(.*?)(?=^\[|\Z)', text):
        sections[m.group(1)] = m.group(2).split('gcode:', 1)[1]
    settings = {'spool_toolheads': [], 'wait_before_mesh': False,
                'mmu_pick': 'PICK_EXTRUDER'}
    # Everything turned on, and the same lines in the long file
    settings_on = dict(settings, spool_toolheads=[0, 1, 3],
                       wait_before_mesh=True)
    lines_on = ['SM_PRINT_%s EXTRUDER=%d' % (cmd, i) for i in (0, 1, 3)
                for cmd in ('AUTO_FEED', 'FLOW_CALIBRATE')] + ['PARALLEL_WAIT']
    failed = 0
    for name, settings, enable in (
            ('parallel', settings, []), ('parallel', settings_on, lines_on),
            ('afc', settings, []), ('happy-hare', settings, [])):
        printer = {'gcode_macro _START_PRINT_VARS': settings}
        for plate in ('Textured PEI Plate', 'High Temp Plate'):
            for temp in (40, 60, 90):
                lists = []
                for end in ('', '-simple'):
                    cmds = macro_commands(slicer_gcode(
                        'u1-%s-start%s.gcode' % (name, end),
                        enable if not end else (), curr_bed_type=plate,
                        min_vitrification_temperature=temp), printer, sections)
                    cmds = [re.sub(r'^T(\d+)$', r'PARALLEL_TOOL_CHANGE T=\1', c)
                            for c in cmds]
                    home = [c.split()[0] for c in cmds].index('G28')
                    # Before the homing the order does not matter.  M104 S0
                    # only tells OrcaSlicer not to heat
                    lists.append((sorted(c for c in cmds[:home]
                                         if c != 'M104 S0'), cmds[home:]))
                a, b = lists
                # The modes are set again in the file, see there
                ok = a[0] == b[0] and a[1] + ['G90', 'M83'] == b[1] \
                    and len(a[1]) > 40
                if not ok:
                    failed += 1
                    print("FAIL simple start %s (%s, %d)" % (name, plate, temp))
                    import difflib
                    print('\n'.join(difflib.unified_diff(
                        a[0] + a[1], b[0] + b[1], lineterm='', n=1)))
    if not failed:
        print("PASS simple print start is the same as the standard one")
    return failed

def test_slicer_gcode(t):
    """The start G-code and two changes through the slicer script into
    Klipper.  The first tool is picked up before Z is homed."""
    start = {}
    for name in ('parallel', 'afc', 'happy-hare'):
        for plate in ('Textured PEI Plate', 'High Temp Plate'):
            start[name] = slicer_gcode('u1-%s-start.gcode' % (name,),
                                       curr_bed_type=plate)
            u1_commands(start[name])
    # SM_PRINT_PREEXTRUDE_FILAMENT: called by _PARALLEL_PRIME_FIRST
    commands = u1_commands(start['parallel']) + [
        'SM_PRINT_AUTO_FEED', 'SM_PRINT_PREEXTRUDE_FILAMENT']
    cfg = t.prepare('u1-emu', 'parallel', ''.join(
        '[gcode_macro %s]\ngcode:\n' % (cmd,) +
        ('    {action_respond_info("PREEXTRUDE " + params.INDEX)}\n' if 'PREEXT' in cmd else '')
        for cmd in commands if cmd not in KNOWN))
    with open(cfg) as f:
        text = f.read()
    with open(cfg, 'w') as f:
        f.write(text.replace('[fake_sensor]\nnames: ',
                             '[fake_sensor]\nnames: print_task_config, '))
    for name, gcode in (
            ('orcaslicer', start['parallel']),
            ('orcaslicer, simple print start',
             slicer_gcode('u1-parallel-start-simple.gcode'))):
        run_slicer_gcode(t, name, cfg, gcode)

def run_slicer_gcode(t, name, cfg, start):
    lines = start + ['G1 X50 Y50 E1 F3000', 'T0',
                     'G1 X60 Y50 E1', 'T1', 'G1 X50 Y50 E1']
    fn = os.path.join(t.tmp, 'slicer.gcode')
    with open(fn, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    subprocess.check_call(
        [sys.executable, os.path.join(ROOT, 'scripts',
                                      'parallel_preload.py'),
         '--replace-t', fn], stderr=subprocess.DEVNULL)
    with open(fn) as f:
        lines = f.read().splitlines()
    assert any('SEQ=1,0,1 ' in l for l in lines), "wrong tool order"
    # Head 1 and then head 0 are primed once, by the U1's own command.  The
    # start G-code does not prime head 1 again (_PARALLEL_PRIME_FIRST)
    t.run(name, cfg, ['_PRINT_START_PARALLEL', loaded('gate0')]
          + lines + END, ['addon'],
          r'(?s)^(?!.*Unknown command|.*Traceback).*PREEXTRUDE 1\b'
          r'(?!.*PREEXTRUDE 1\b).*PREEXTRUDE 0\b(?!.*PREEXTRUDE)')

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dict', help="data dictionary of a real ATmega2560"
                    " build (default: generated from the sources)")
    ap.add_argument('--python', default=sys.executable,
                    help="Python command that runs klippy")
    ap.add_argument('--klipper', help="test with this Klipper checkout")
    ap.add_argument('--only', default='', help="only tests with this text")
    opts = ap.parse_args()
    tmp = tempfile.mkdtemp()
    try:
        dictfile = opts.dict
        if dictfile is None:
            dictfile = os.path.join(tmp, 'test.dict')
            with open(dictfile, 'w') as f:
                json.dump(make_test_dict.make_dict(
                    os.path.join(opts.klipper or ROOT, 'src')), f)
        t = Tester(opts.python.split('|'), os.path.abspath(dictfile), tmp,
                   opts.klipper)
        for layout, lines in LAYOUTS.items():
            if opts.only not in layout or opts.klipper:
                continue
            mcus = ['addon']
            if layout in ('u1-steppers', 'u1-native-plus-stepper'):
                mcus.append('mmu')
            mode = 'parallel' if layout in ('u1-afc', 'u1-afc-emu',
                                            'u1-emu') else None
            t.run(layout, t.prepare(layout, mode),
                  BEGIN + MATERIALS + lines + END, mcus)
            if layout == 'u1-emu':
                cfg = t.prepare(layout, mode)
                emu_on_toolhead_2(os.path.dirname(cfg))
                t.run(layout + ' (EMU on toolhead 2)', cfg,
                      BEGIN + MATERIALS
                      + [l.replace('T=1', 'T=2').replace('0,1,0', '0,2,1')
                         for l in lines]
                      + ['PARALLEL_TOOL_CHANGE T=1'] + END, mcus)
                # A cut before the first print move heats and cools down again
                t.run(layout + ' (cut while cold)',
                      t.prepare(layout, mode, COLD_CUT),
                      ['G28', 'PARALLEL_CUT', 'SHOW_TARGET'], mcus,
                      r'(?s)^(?!.*Traceback|.*Unknown command)'
                      r'.*CUT AT [12]\d\d\..*HEATER BACK AT 0\.')
            if layout == 'u1-afc-emu':
                # Each lane stages from its own load switch: 5 mm
                # (hub_clear_move_dis) + staged_offset 100, AFC's accel
                t.run(layout + ' (virtual hub)', t.prepare(layout, mode),
                      ['AFC_CHECK'], mcus,
                      r'(?s)^(?!.*Traceback|.*Unknown command)'
                      + ''.join(r'.*CHECK lane%d 105 5 120 120' % (i,)
                                for i in range(1, 6)))
            if layout == 'u1-afc':
                t.run(layout + ' (AFC changes the tools)', t.prepare(layout),
                      BEGIN + ['PARALLEL_TOOL_CHANGE T=0'], mcus,
                      "only staged by Klipper Parallel")
                cfg = t.prepare(layout, mode, '[filament_feed left]\n'
                                '[filament_feed right]\n[fake_sensor]\nnames:')
                afc_one_unit(os.path.dirname(cfg))
                t.run(layout + ' (one unit, single spools)', cfg,
                      BEGIN + MATERIALS + [loaded('lane1')]
                      + ['PARALLEL_TOOL_CHANGE T=%d' % (i,)
                         for i in (4, 0, 5, 6, 0)] + END, mcus,
                      r'(?s)^(?!.*Traceback|.*Unknown command)'
                      r'.*current T0, fast changes [45], inline 0\)')
        if opts.only in 'orcaslicer' and not opts.klipper:
            t.failed += test_simple_start()
            test_slicer_gcode(t)
        if opts.only in 'examples':
            cfg = t.prepare('u1-steppers')
            for name, lines in (
                    ('manual-stepper', ['SWEEP', 'G1 X80 Y80 F3000',
                                        'BG_STEPPER STEPPER=my_motor'
                                        ' DISTANCE=30']),
                    ('mainline-toolchanger', [loaded('a0'),
                                              '_PARALLEL_ARRIVAL NEW_LANE=1'
                                              ' TEMP=220'])):
                text = ['[include u1min.cfg]',
                        '[include parallel/examples/%s.cfg]' % (name,)]
                if name == 'mainline-toolchanger':
                    text += ['[include parallel/core/macros.cfg]',
                             '[include parallel/user/variables.cfg]',
                             '[include parallel/user/materials.cfg]',
                             '[include parallel/user/hooks.cfg]',
                             '[respond]',
                             '[fake_sensor]\nnames: filament_switch_sensor'
                             ' t0_sensor, filament_switch_sensor t1_sensor']
                with open(cfg, 'w') as f:
                    f.write('\n'.join(text) + '\n')
                # Pins that this example shares with the test printer
                fn = os.path.join(os.path.dirname(cfg), 'parallel',
                                  'examples', name + '.cfg')
                with open(fn) as f:
                    ex = f.read()
                for a, b in (('PE5', 'PH3'), ('PD4', 'PH4'), ('PC13', 'PH6')):
                    ex = ex.replace(a, b)
                with open(fn, 'w') as f:
                    f.write(ex)
                t.run('examples/' + name, cfg, BEGIN[:4] + lines)
        failed = t.failed
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % (failed,) if failed else "all config tests passed")
    sys.exit(1 if failed else 0)

if __name__ == '__main__':
    main()
