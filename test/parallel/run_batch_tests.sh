#!/bin/bash
# Batch (simulated MCU output) tests proving background motion never
# changes the toolhead's step stream.
#
#   test/parallel/run_batch_tests.sh <path to atmega2560.dict>
#
# Build the dictionary with: cp test/configs/atmega2560.config .config &&
#   make olddefconfig && make && cp out/klipper.dict /tmp/atmega2560.dict
set -e
DICT=${1:-/tmp/atmega2560.dict}
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
B=$ROOT/test/parallel/batch
OUT=$(mktemp -d)
cd "$ROOT"
make -s -C klippy/chelper >/dev/null 2>&1 || true
python3 - "$B" <<'PY'
import sys
b=sys.argv[1]
lines=open(b+'/print.gcode').read().splitlines()
def w(name, extra_at3, tail=()):
    out=lines[:3]+list(extra_at3)+lines[3:]+list(tail)
    open('%s/%s.gcode'%(b,name),'w').write("\n".join(out)+"\n")
w('t_ref', [])
w('t_bg_now', ['BG_STEPPER STEPPER=lane_a DISTANCE=600 SPEED=80'])
w('t_bg_la', ['BG_STEPPER STEPPER=lane_a DISTANCE=600 SPEED=80 AT=lookahead'])
w('t_manual', ['MANUAL_STEPPER STEPPER=ms_lane MOVE=600 SPEED=80 SYNC=0'])
w('t_ext', ['BG_EXTRUDER_MOVE EXTRUDER=extruder1 DISTANCE=-40 SPEED=20 ALLOW_COLD=1'],
  ['BG_EXTRUDER_MOVE EXTRUDER=extruder1 DISTANCE=10 SPEED=20 ALLOW_COLD=1',
   'G1 X100 Y100 F3000','G1 X150 Y150','G4 P4000'])
w('t_ext_ref', [], ['G1 X100 Y100 F3000','G1 X150 Y150','G4 P4000'])
PY
for t in t_ref t_bg_now t_bg_la t_manual t_ext t_ext_ref; do
  python3 klippy/klippy.py $B/bg.cfg -i $B/$t.gcode -o $OUT/$t.serial \
      -d "$DICT" -l $OUT/$t.log >/dev/null 2>&1
  python3 klippy/parsedump.py "$DICT" $OUT/$t.serial > $OUT/$t.txt 2>/dev/null
done
python3 - "$OUT" <<'PY'
import sys, re, collections
out=sys.argv[1]
def load(t):
    oids={}; per=collections.defaultdict(list)
    for line in open('%s/%s.txt'%(out,t)):
        m=re.search(r'config_stepper oid=(\d+) step_pin=(\w+)',line)
        if m: oids[m.group(2)]=int(m.group(1))
        m=re.search(r'(queue_step|set_next_step_dir) oid=(\d+)(.*)',line)
        if m: per[int(m.group(2))].append(m.group(1)+m.group(3))
    return oids, per
def net(lines):
    d=1; n=0
    for l in lines:
        if l.startswith('set_next_step_dir'): d=1 if 'dir=1' in l else -1
        else: n+=d*int(re.search(r'count=(\d+)',l).group(1))
    return n
oids, ref = load('t_ref')
th=[oids[p] for p in ('PF0','PF6','PL3','PA4')]
fail=0
def check(name, expect_same, lane_pin=None, lane_mm=None, spmm=None, refname='t_ref'):
    global fail
    o, per = load(name)
    r = load(refname)[1]
    same = all(per[i]==r[i] for i in th)
    ok = same == expect_same
    msg = "%s: toolhead stream %s" % (name, "identical" if same else "CHANGED")
    if lane_pin:
        mm = net(per[o[lane_pin]]) / spmm
        msg += ", lane moved %.3fmm" % mm
        ok = ok and abs(mm - lane_mm) < 0.01
    print(("PASS " if ok else "FAIL ") + msg)
    fail += not ok
check('t_bg_now', True, 'PH1', 600., 3200/22.6)
check('t_bg_la', True, 'PH1', 600., 3200/22.6)
check('t_manual', False, 'PG1', 600., 3200/22.6)
check('t_ext', True, 'PC1', -30., 3200/4.95, refname='t_ext_ref')
sys.exit(1 if fail else 0)
PY
rm -rf "$OUT"
