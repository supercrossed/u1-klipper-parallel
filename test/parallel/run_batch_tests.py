#!/usr/bin/env python3
# Step stream proof: background motion must not change the print
#
#   python3 test/parallel/run_batch_tests.py [--dict atmega2560.dict]
#                                            [--klipper <other checkout>]
#
# With --klipper the added modules run inside another Klipper, for example
# a current checkout of Klipper3d/klipper.
#
# Runs the real klippy in batch mode with and without background motion and
# compares every step command (time and count) of the toolhead steppers X,
# Y, Z and E.  "identical" means: not a single step moved in time.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse, collections, glob, json, os, re, shutil, sys
import tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)
import make_test_dict

TOOLHEAD = ('PF0', 'PF6', 'PL3', 'PA4')
LANE = 3200 / 22.6
EXTRUDER = 3200 / 4.95

BG = 'BG_STEPPER STEPPER=lane_a DISTANCE=600 SPEED=80'
MS = 'MANUAL_STEPPER STEPPER=ms_lane '
E1 = 'BG_EXTRUDER_MOVE EXTRUDER=extruder1 ALLOW_COLD=1 '
LONG = ['G4 P500'] * 40
TAIL = ['G1 X100 Y100 F3000', 'G1 X150 Y150', 'G4 P4000']
# The lane as a G-Code axis: a long move of its own, then moves together with
# the print head while the first one still runs
AXIS = ['M83', 'G1 X100%s F3000', 'G1 Y100', 'G1 X10', 'G1 Y10', 'G1 X100%s',
        'G1 X10']

# name: (lines in the middle of the print, lines behind it, reference,
#        toolhead stream identical?, {step pin: (mm, steps per mm)})
# "waits": the same steps, but the head may stand still for longer before
# the homing (current Klipper first finishes the moves that are queued)
CASES = collections.OrderedDict([
    ('reference', ([], [], None, None, {})),
    ('reference2', ([], TAIL, None, None, {})),
    ('reference3', ([], TAIL + LONG, None, None, {})),
    ('reference with homing', (['G28'], TAIL, None, None, {})),
    ('homing during a background move',
     ([BG, 'G28'], TAIL, 'reference with homing', 'waits',
      {'PH1': (600., LANE)})),
    ('homing while a parked head loads',
     ([E1 + 'DISTANCE=-40 SPEED=20', 'G28'], TAIL, 'reference with homing',
      'waits', {'PC1': (-40., EXTRUDER)})),
    ('BG_STEPPER', ([BG], [], 'reference', True, {'PH1': (600., LANE)})),
    ('BG_STEPPER AT=lookahead',
     ([BG + ' AT=lookahead'], [], 'reference', True, {'PH1': (600., LANE)})),
    ('MANUAL_STEPPER BG=1',
     ([MS + 'BG=1 MOVE=600 SPEED=80'], [], 'reference', True,
      {'PG1': (600., LANE)})),
    ('MANUAL_STEPPER BG=1 AT=lookahead',
     ([MS + 'BG=1 MOVE=600 SPEED=80 AT=lookahead'], [], 'reference', True,
      {'PG1': (600., LANE)})),
    ('MANUAL_STEPPER BG=1, several moves',
     ([MS + 'BG=1 SET_POSITION=5 MOVE=100', MS + 'BG=1 MOVE=20 ACCEL=0',
       MS + 'BG=1 MOVE=300 SPEED=100'], TAIL + LONG, 'reference3', True,
      {'PG1': (295., LANE)})),
    ('BG_EXTRUDER_MOVE (parked head)',
     ([E1 + 'DISTANCE=-40 SPEED=20'],
      [E1 + 'DISTANCE=10 SPEED=20'] + TAIL, 'reference2', True,
      {'PC1': (-30., EXTRUDER)})),
    ('three motors at once',
     ([BG, MS + 'BG=1 MOVE=-200 SPEED=50', E1 + 'DISTANCE=-40 SPEED=20'],
      TAIL, 'reference2', True,
      {'PH1': (600., LANE), 'PG1': (-200., LANE), 'PC1': (-40., EXTRUDER)})),
    ('reference axis',
     ([l.replace('%s', '') for l in AXIS], LONG, None, None, {})),
    ('G-Code axis, alone and with the head',
     ([AXIS[0], 'BG_STEPPER STEPPER=lane_a GCODE_AXIS=A LIMIT_VELOCITY=100'
       ' LIMIT_ACCEL=5000', 'G1 A50 F600', AXIS[1] % (' A55',)] + AXIS[2:5]
      + [AXIS[5] % (' A60',), AXIS[6], 'BG_STEPPER STEPPER=lane_a GCODE_AXIS='],
      LONG, 'reference axis', True,
      {'PH1': (60., LANE)})),
    # Control experiments: stock commands do disturb the print
    ('stock MANUAL_STEPPER SYNC=0',
     ([MS + 'MOVE=600 SPEED=80 SYNC=0'], [], 'reference', False,
      {'PG1': (600., LANE)})),
    ('stock move behind a background move',
     ([MS + 'BG=1 MOVE=100 SPEED=80', MS + 'MOVE=-50 SPEED=80'], [],
      'reference', False, {'PG1': (-50., LANE)})),
    ('background move behind a stock move',
     ([MS + 'MOVE=100 SPEED=80 SYNC=0', MS + 'BG=1 MOVE=-50 SPEED=80'], [],
      'reference', False, {'PG1': (-50., LANE)})),
    ('SET_POSITION behind a stock move',
     ([MS + 'MOVE=100 SPEED=80 SYNC=0', MS + 'BG=1 SET_POSITION=0 MOVE=50'],
      [], 'reference', False, {'PG1': (150., LANE)})),
])

class Runner(object):
    def __init__(self, python, dictfile, tmp, other=None):
        self.python = python
        self.klippy = os.path.join(ROOT, 'klippy')
        self.dict = dictfile
        self.tmp = tmp
        self.cfgdir = os.path.join(tmp, 'cfg')
        shutil.copytree(os.path.join(HERE, 'batch'), self.cfgdir)
        if other is not None:
            self._use_other_klipper(other)
        sys.path.insert(0, self.klippy)
        import msgproto
        self.parser = msgproto.MessageParser()
        with open(dictfile, 'rb') as f:
            self.parser.process_identify(f.read(), decompress=False)
    def _use_other_klipper(self, other):
        self.klippy = os.path.join(self.tmp, 'klippy')
        shutil.copytree(os.path.join(other, 'klippy'), self.klippy,
                        ignore=shutil.ignore_patterns('__pycache__'))
        extras = os.path.join(ROOT, 'klippy', 'extras')
        for f in glob.glob(os.path.join(extras, 'parallel_*.py')) + [
                os.path.join(extras, 'background_stepper.py')]:
            shutil.copy(f, os.path.join(self.klippy, 'extras'))
        # Options that only Snapmaker's Klipper knows
        for fn in glob.glob(os.path.join(self.cfgdir, '*.cfg')):
            with open(fn) as f:
                text = f.read()
            with open(fn, 'w') as f:
                f.write(re.sub(r'(?m)^max_\w+_extruder_num:.*\n', '', text))
    def run(self, cfg, lines):
        """Run klippy, return (log text, list of MCU messages)."""
        gcode = os.path.join(self.tmp, 'test.gcode')
        out = os.path.join(self.tmp, 'test.serial')
        log = os.path.join(self.tmp, 'test.log')
        for f in (out, log):
            if os.path.exists(f):
                os.unlink(f)
        with open(gcode, 'w') as f:
            f.write('\n'.join(lines) + '\n')
        cmd = self.python + [
            os.path.join(self.klippy, 'klippy.py'),
            os.path.join(self.cfgdir, cfg), '-i', gcode, '-o', out,
            '-d', self.dict, '-l', log]
        res = make_test_dict.run_klippy(cmd, log)
        text = ''
        if os.path.exists(log):
            with open(log, encoding='utf-8', errors='replace') as f:
                text = f.read()
        if res.returncode or not os.path.exists(out):
            sys.stdout.write(res.stdout.decode('utf-8', 'replace')[-2000:])
            sys.stdout.write(text[-3000:])
            raise SystemExit("klippy failed (exit code %d)"
                             % (res.returncode,))
        return text, self.parse(out)
    def parse(self, fname):
        with open(fname, 'rb') as f:
            data = bytearray(f.read())
        msgs, pos = [], 0
        while pos < len(data):
            l = self.parser.check_packet(data[pos:pos + 80])
            if l == 0:
                break
            if l < 0:
                pos += -l
                continue
            msgs.extend(self.parser.dump(data[pos:pos + l])[1:])
            pos += l
        return msgs

def step_streams(msgs):
    """{step pin: [step commands]}"""
    pins, streams = {}, collections.defaultdict(list)
    for line in msgs:
        m = re.match(r'config_stepper oid=(\d+) step_pin=(\w+)', line)
        if m:
            pins[m.group(1)] = m.group(2)
            continue
        m = re.match(r'(queue_step|set_next_step_dir|reset_step_clock)'
                     r' oid=(\d+)(.*)', line)
        if m:
            streams[pins[m.group(2)]].append(m.group(1) + m.group(3))
    return streams

def longer_waits(ref, stream):
    """Number of single steps that only come later, 999 if more differs"""
    count = 0
    wait_re = re.compile(r'queue_step interval=(\d+) count=1 add=0$')
    for a, b in zip(ref, stream):
        if a != b:
            ma, mb = wait_re.match(a), wait_re.match(b)
            if not ma or not mb or int(mb.group(1)) < int(ma.group(1)):
                return 999
            count += 1
    return count if len(ref) == len(stream) else 999

def net_steps(stream):
    direction, count = 1, 0
    for line in stream:
        if line.startswith('set_next_step_dir'):
            direction = 1 if 'dir=1' in line else -1
        elif line.startswith('queue_step'):
            count += direction * int(re.search(r'count=(\d+)',
                                               line).group(1))
    return count

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dict', help="data dictionary of a real ATmega2560"
                    " build (default: generated from the sources)")
    ap.add_argument('--python', default=sys.executable,
                    help="Python command that runs klippy")
    ap.add_argument('--klipper', help="test with this Klipper checkout")
    ap.add_argument('--only', help="run only cases containing this text")
    opts = ap.parse_args()
    tmp = tempfile.mkdtemp()
    try:
        dictfile = opts.dict
        if dictfile is None:
            dictfile = os.path.join(tmp, 'test.dict')
            with open(dictfile, 'w') as f:
                json.dump(make_test_dict.make_dict(
                    os.path.join(opts.klipper or ROOT, 'src')), f)
        runner = Runner(opts.python.split('|'), os.path.abspath(dictfile),
                        tmp, opts.klipper)
        with open(os.path.join(HERE, 'batch', 'print.gcode')) as f:
            printed = f.read().splitlines()
        results, failed = {}, 0
        for name, (mid, tail, ref, same, moves) in CASES.items():
            if opts.only and ref is not None and opts.only not in name:
                continue
            log, msgs = runner.run('bg.cfg',
                                   printed[:3] + mid + printed[3:] + tail)
            s = results[name] = step_streams(msgs)
            if ref is None:
                steps = sum(len(s[p]) for p in TOOLHEAD)
                print("     %s: %d toolhead step commands" % (name, steps))
                failed += steps < 100
                continue
            paused = re.findall(r'Pausing toolhead to calculate (.*) phase',
                                log)
            identical = all(s[p] == results[ref][p] for p in TOOLHEAD)
            ok = identical == same
            info = ["print %s" % ("identical" if identical else "CHANGED",)]
            if same == 'waits':
                waits = [longer_waits(results[ref][p], s[p])
                         for p in TOOLHEAD]
                ok = max(waits) <= 1
                if ok and not identical:
                    info = ["steps identical, waits before the homing"]
            for pin, (mm, steps_per_mm) in moves.items():
                moved = net_steps(s[pin]) / steps_per_mm
                ok = ok and abs(moved - mm) < 0.01
                info.append("moved %.3f mm" % (moved,))
            if paused:
                ok = False
                info.append("head stopped for " + ", ".join(paused))
            print("%s %s: %s" % ("PASS" if ok else "FAIL", name,
                                 ", ".join(info)))
            failed += not ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("%d failed" % (failed,) if failed else "all batch tests passed")
    sys.exit(1 if failed else 0)

if __name__ == '__main__':
    main()
