#!/usr/bin/env python3
# Run the real Happy Hare together with Klipper Parallel (batch mode)
#
#   git clone https://github.com/moggieuk/Happy-Hare.git /tmp/hh
#   python3 test/parallel/run_happy_hare_test.py /tmp/hh
#
# Renders the configuration of an EMU with Happy Hare's own installer code
# and loads it together with config/parallel/lanes/u1-emu.cfg: an EMU on
# head 1, the other heads have one spool.  Checks that head 1 is cut before
# it is parked and that Happy Hare always knows what is loaded.  Time does
# not pass in batch mode: the moves behind it are tested in test_compat.py.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse, json, os, re, shutil, sys, tempfile
import run_config_tests as rc
import make_test_dict

GATES = 5

def render_config(hh, dest):
    """Happy Hare's templates with its 'emu' test profile"""
    relpath = os.path.relpath
    # Template names need / on Windows as well
    os.path.relpath = lambda *a: relpath(*a).replace('\\', '/')
    sys.path[:0] = [hh, os.path.join(hh, 'installer', 'lib'),
                    os.path.join(hh, 'installer', 'lib', 'kconfiglib')]
    try:
        from test.hh import cfg, profiles
        files = dict(cfg.render(profiles.get('emu')))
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

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('happy_hare', help="Happy Hare checkout")
    ap.add_argument('--keep', help="folder for config and logs")
    opts = ap.parse_args()
    hh = os.path.abspath(opts.happy_hare)
    tmp = os.path.abspath(opts.keep) if opts.keep else tempfile.mkdtemp()
    os.environ['PYTHONUTF8'] = '1'
    try:
        os.makedirs(tmp, exist_ok=True)
        dictfile = os.path.join(tmp, 'test.dict')
        with open(dictfile, 'w') as f:
            json.dump(make_test_dict.make_dict(), f)
        for name in ('mmu_stepper.py', 'fake_sensor.py'):
            rc.STUBS.pop(name)
        t = rc.Tester([sys.executable], dictfile, tmp)
        shutil.copytree(os.path.join(hh, 'extras'),
                        os.path.join(t.klippy, 'extras'), dirs_exist_ok=True)
        cfg = t.prepare('u1-emu', 'parallel')
        base = os.path.dirname(cfg)
        render_config(hh, os.path.join(base, 'mmu'))
        posix = tmp.replace('\\', '/')
        edit(os.path.join(base, 'mmu', 'base', 'mmu_hardware.cfg'),
             (r'^canbus_uuid\s*:.*', 'serial: /dev/null'),
             (r'^canbus_interface.*\n', ''),
             (r':PA15', ':PE3'),         # the test MCU has 8 pins per port
             (r'^(extruder_name\s*:\s*)extruder\b', r'\1extruder1'),
             (r'^\[temperature_sensor [^\]]+\]\n(?:(?!\[).*\n)*', ''),
             (r'^environment_sensors.*\n', ''))
        edit(os.path.join(base, 'mmu', 'base', 'mmu_macro_vars.cfg'),
             (r'^filename\s*:.*', 'filename: %s/mmu_vars.cfg' % (posix,)))
        with open(os.path.join(tmp, 'mmu_vars.cfg'), 'w') as f:
            f.write('[Variables]\nmmu__revision = 0\n')
        edit(os.path.join(base, 'parallel', 'user', 'variables.cfg'),
             (r'\Z', '\n[parallel_head extruder1]\nidle_unload: cut\n'))
        edit(os.path.join(base, 'parallel', 'user', 'hooks.cfg'),
             (r'\s*\Z', '\n    M118 CUT {params.OLD_LANE} FOR'
                        ' {params.LANE}\n'))
        with open(cfg) as f:
            text = re.sub(r'\[fake_sensor\]\n.*\n', '', f.read())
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
        t.run('Happy Hare with an EMU on one head', cfg, rc.BEGIN + [
            'PARALLEL_LANE_SET LANE=gate0 STATE=loaded',
            'PARALLEL_SET_SEQUENCE SEQ=1,0,5,0 PREPARE=0',
            'PARALLEL_TOOL_CHANGE T=1', 'G1 X70 Y70 E1 F3000',
            'PARALLEL_TOOL_CHANGE T=0', 'G1 X50 Y50 E1 F3000'] + rc.END,
            ['addon'] + ['unit0_gate%d' % (i,) for i in range(GATES)],
            r'extruder1\): loaded=gate0 \(cut\) active=False')
        with open(os.path.join(tmp, 'test.log'), encoding='utf-8',
                  errors='replace') as f:
            log = f.read()
        with open(os.path.join(tmp, 'mmu.log'), encoding='utf-8',
                  errors='replace') as f:
            told = re.findall(r'> (MMU_RECOVER .*)', f.read())
        # Loaded while head 1 prints, unloaded while it is parked, loaded
        # again after the print
        load, unload = ['MMU_RECOVER GATE=0 LOADED=%d' % (i,)
                        for i in (1, 0)]
        checks = [
            ("Happy Hare was told what is loaded",
             told[:3] == [unload, load, unload]),
            ("no error in klippy.log",
             'Traceback' not in log[log.find('start args:'):])]
        for name, ok in checks:
            print("%s %s" % ("PASS" if ok else "FAIL", name))
            t.failed += not ok
        if t.failed:
            print(told)
    finally:
        if not opts.keep:
            shutil.rmtree(tmp, ignore_errors=True)
    sys.exit(1 if t.failed else 0)

if __name__ == '__main__':
    main()
