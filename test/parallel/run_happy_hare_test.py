#!/usr/bin/env python3
# Run the real Happy Hare together with Klipper Parallel (batch mode)
#
#   git clone https://github.com/moggieuk/Happy-Hare.git /tmp/hh
#   python3 test/parallel/run_happy_hare_test.py /tmp/hh
#
# Renders the configuration of an EMU with Happy Hare's own installer code
# and loads it together with config/parallel/lanes/u1-emu.cfg: an EMU on
# head 1, the other heads have one spool.  Then the same with three EMUs on
# the heads 1, 2 and 3.  Checks that head 1 is cut before
# it is parked and that Happy Hare always knows what is loaded.  Time does
# not pass in batch mode: the moves behind it are tested in test_compat.py.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse, json, os, re, shutil, sys, tempfile
import run_config_tests as rc
import make_test_dict

GATES = 5
PARK = 'xy_park_position: 20, 20\ny_idle_position: 50\n'
# virtual_sdcard.py of the U1 logs this on every computer but the printer
NO_LAVA_RE = re.compile(r'Traceback (?:(?!Traceback)[\s\S])*?'
                        r"PermissionError: .*'/home/lava.*'")

def render_config(hh, dest, units):
    """Happy Hare's templates with its 'emu' test profile"""
    relpath = os.path.relpath
    # Template names need / on Windows as well
    os.path.relpath = lambda *a: relpath(*a).replace('\\', '/')
    sys.path[:0] = [hh, os.path.join(hh, 'installer', 'lib'),
                    os.path.join(hh, 'installer', 'lib', 'kconfiglib')]
    try:
        from test.hh import cfg, profiles
        profile = profiles.get('emu')
        if units > 1:
            profile = profiles.clone_across_units(
                'emus', profile, ['unit%d' % (i,) for i in range(units)])
        files = dict(cfg.render(profile))
        files.update(cfg.macro_files())
    finally:
        os.path.relpath = relpath
    for name, text in files.items():
        fn = os.path.join(dest, *name.split('/')[1:])
        os.makedirs(os.path.dirname(fn), exist_ok=True)
        with open(fn, 'w', encoding='utf-8') as f:
            f.write(text)

def edit(fn, *subs):
    with open(fn, encoding='utf-8') as f:
        text = f.read()
    for pattern, repl in subs:
        text, count = re.subn(pattern, repl, text, flags=re.M)
        assert count, "%s: nothing found for %s" % (fn, pattern)
    with open(fn, 'w', encoding='utf-8') as f:
        f.write(text)

def lanes_of_units(units):
    """Layout: one spool on head 0, an EMU on each of the next heads"""
    out = ['[parallel_lane spool0]\nhead: extruder\ntools: 0\n'
           'driver: u1_feeder\nfeeder: left\nchannel: 1\n'
           'initial_state: loaded\n']
    for gate in range(units * GATES):
        unit, n = divmod(gate, GATES)
        out.append('[parallel_lane gate%d]\nhead: extruder%d\ntools: %d\n'
                   'driver: happy_hare\nhh_gate: %d\n'
                   'lease_stepper: mmu_stepper unit%d_gear%s\n'
                   'staged_sensor: switch:filament_switch_sensor mmu_exit_%d\n'
                   'staged_distance: 30\nstaged_offset: 50\n'
                   'load_distance: 600\n'
                   % (gate, unit + 1, gate + 1, gate, unit,
                      '_%d' % (n,) if n else '', gate))
    return '\n'.join(out)

def run_units(hh, tmp, units):
    dictfile = os.path.join(tmp, 'test.dict')
    with open(dictfile, 'w') as f:
        json.dump(make_test_dict.make_dict(), f)
    t = rc.Tester([sys.executable], dictfile, tmp)
    shutil.copytree(os.path.join(hh, 'extras'),
                    os.path.join(t.klippy, 'extras'), dirs_exist_ok=True)
    cfg = t.prepare('u1-emu', 'parallel')
    base = os.path.dirname(cfg)
    render_config(hh, os.path.join(base, 'mmu'), units)
    posix = tmp.replace('\\', '/')
    for i in range(units):
        name = 'mmu_hardware%s.cfg' % ('_unit%d' % (i,) if units > 1 else '',)
        edit(os.path.join(base, 'mmu', 'base', name),
             (r'^canbus_uuid\s*:.*', 'serial: /dev/null'),
             (r'^canbus_interface.*\n', ''),
             (r':PA15', ':PE3'),         # the test MCU has 8 pins per port
             (r'^(extruder_name\s*:\s*)extruder\b',
              r'\1extruder%d' % (i + 1,)),
             (r'^\[temperature_sensor [^\]]+\]\n(?:(?!\[).*\n)*', ''),
             (r'^environment_sensors.*\n', ''))
    edit(os.path.join(base, 'mmu', 'base', 'mmu_macro_vars.cfg'),
         (r'^filename\s*:.*', 'filename: %s/mmu_vars.cfg' % (posix,)))
    with open(os.path.join(tmp, 'mmu_vars.cfg'), 'w') as f:
        f.write('[Variables]\nmmu__revision = 0\n')
    cut = ''.join('\n[parallel_head extruder%d]\nidle_unload: cut\n'
                  % (i + 1,) for i in range(units))
    edit(os.path.join(base, 'parallel', 'user', 'variables.cfg'),
         (r'\Z', cut))
    edit(os.path.join(base, 'parallel', 'user', 'hooks.cfg'),
         (r'\s*\Z', '\n    M118 CUT {params.OLD_LANE} FOR {params.LANE}\n'))
    if units > 1:
        with open(os.path.join(base, 'parallel', 'lanes', 'u1-emu.cfg'),
                  'w') as f:
            f.write(lanes_of_units(units))
    with open(cfg) as f:
        text = re.sub(r'\[fake_sensor\]\n.*\n', '', f.read())
    # The real U1 heads: T0 to T3 and PICK_EXTRUDER... are commands of the
    # extruders, and Happy Hare defines macros with the names T0, T1, ...
    text = re.sub(r'(?m)^\[gcode_macro (?:PICK|MOVE_TO_XY)_\w+\]\n'
                  r'(?:(?!\[).*\n)*', '', text)
    text = re.sub(r'(?m)^(\[extruder\d?\]\n)', r'\1' + PARK, text)
    u1min = os.path.join(base, 'u1min.cfg')
    edit(u1min, (r'^(\[extruder\d?\]\n)', r'\1' + PARK))
    with open(cfg, 'w') as f:
        f.write(text + '\n[pause_resume]\n[display_status]\n'
                '[exclude_object]\n[virtual_sdcard]\npath: %s\n' % posix)
        for i in range(4):
            f.write('[filament_motion_sensor e%d_filament]\n'
                    'switch_pin: addon:PG%d\ndetection_length: 10\n'
                    'extruder: extruder%s\npause_on_runout: False\n'
                    % (i, i, i or ''))
        f.write('[include mmu/base/*.cfg]\n'
                '[include mmu/macros/mmu_*.cfg]\n')
    # (gate, tool) that each MMU head starts with, and the next one
    first = [(0, 1)] if units == 1 else [(i * GATES, i * GATES + 1)
                                         for i in range(units)]
    second = [5] if units == 1 else [tool + 2 for gate, tool in first]
    tools = [tool for gate, tool in first] + [0]
    lines = rc.BEGIN + ['PARALLEL_LANE_SET LANE=gate%d STATE=loaded' % (gate,)
                        for gate, tool in first]
    lines.append('PARALLEL_SET_SEQUENCE SEQ=%s PREPARE=0' % (','.join(
        str(tool) for tool in tools + second + [0]),))
    for tool in tools:
        lines += ['PARALLEL_TOOL_CHANGE T=%d' % (tool,),
                  'G1 X%d Y50 E1 F3000' % (50 + tool,)]
    lines += ['T1 A0', 'T0 A0']         # heads, not Happy Hare tools
    mcus = ['unit%d_gate%d' % (u, i) for u in range(units)
            for i in range(GATES)]
    expect = r'extruder%d\): loaded=gate%d \(cut\) active=False'
    t.run('Happy Hare with %d EMU(s)' % (units,), cfg, lines + rc.END,
          ['addon'] + mcus,
          r'(?s)' + '.*'.join(expect % (i + 1, gate)
                              for i, (gate, tool) in enumerate(first)))
    with open(os.path.join(tmp, 'test.log'), encoding='utf-8',
              errors='replace') as f:
        log = NO_LAVA_RE.sub('', f.read())
    with open(os.path.join(tmp, 'mmu.log'), encoding='utf-8',
              errors='replace') as f:
        told = re.findall(r'> (MMU_RECOVER .*)', f.read())
    # Loaded while a head prints, unloaded while it is parked
    recover = 'MMU_RECOVER GATE=%d LOADED=%d'
    want = []
    for gate, tool in first:
        want += [recover % (gate, 1), recover % (gate, 0)]
    start = told.index(want[0]) if want[0] in told else 0
    checks = [
        ("Happy Hare was told what is loaded",
         told[start:start + len(want)] == want),
        # The tool change above and "T1 A0" at the end
        ("T1 A0 picks up the head",
         len(re.findall(r'extruder -> extruder1$', log, re.M)) == 2),
        ("no error in klippy.log",
         'Traceback' not in log[log.find('start args:'):])]
    for name, ok in checks:
        print("%s %s" % ("PASS" if ok else "FAIL", name))
        t.failed += not ok
    if t.failed:
        print(told)
        pos = log.find('Traceback', log.find('start args:'))
        if pos >= 0:
            print(log[max(0, pos - 300):pos + 3000])
    return t.failed

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('happy_hare', help="Happy Hare checkout")
    ap.add_argument('--keep', help="folder for config and logs")
    opts = ap.parse_args()
    hh = os.path.abspath(opts.happy_hare)
    os.environ['PYTHONUTF8'] = '1'
    for name in ('mmu_stepper.py', 'fake_sensor.py'):
        rc.STUBS.pop(name)
    failed = 0
    for units in (1, 3):
        tmp = tempfile.mkdtemp()
        if opts.keep:
            tmp = os.path.join(os.path.abspath(opts.keep), 'units%d' % units)
            os.makedirs(tmp, exist_ok=True)
        try:
            failed += run_units(hh, tmp, units)
        finally:
            if not opts.keep:
                shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(1 if failed else 0)

if __name__ == '__main__':
    main()
