#!/usr/bin/env python3
# Klipper Parallel - G-Code post-processor for background tool preparation
#
# Copyright (C) 2026  supercrossed <supercrossed@users.noreply.github.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# One file, three ways to run it:
#
#  1. Slicer post-processing script (OrcaSlicer / Snapmaker Orca / Prusa /
#     SuperSlicer "Post-processing scripts"):
#         /usr/bin/python3 /path/parallel_preload.py --lookahead 2;
#     The slicer appends the G-Code path; the file is edited in place.
#
#  2. Command line:
#         parallel_preload.py [options] input.gcode [-o output.gcode]
#
#  3. Moonraker component (automatic processing of every upload):
#         ln -s .../scripts/parallel_preload.py \
#               ~/moonraker/moonraker/components/parallel_preload.py
#     moonraker.conf:
#         [parallel_preload]
#         options: --lookahead 2
#     The component chains in front of the current metadata script (stock
#     metadata.py or Happy Hare's mmu_server), so both keep working.  The
#     order of the sections in moonraker.conf does not matter.
#
# What it does
#   * finds every tool change (bare "T<n>" lines, as emitted by Orca for the
#     Snapmaker U1 and most multi-tool printers)
#   * estimates the print time of every line
#   * inserts PARALLEL_SET_MATERIAL T=<tool> MATERIAL=<type> TEMP=<C> from
#     the filament settings the slicer writes into the file
#   * inserts PARALLEL_TOOL_ETA T=<tool> ETA=<s> so the printer can preheat
#     and preload in time for the upcoming swap
#   * inserts PARALLEL_SET_SEQUENCE SEQ=... before the first move so the
#     printer knows the whole tool plan
#   * inserts PARALLEL_PREPARE T=<next tool> right after each tool change
#     (or --lead-time seconds before the change it prepares for)
#   * optionally replaces "T<n>" with "PARALLEL_TOOL_CHANGE T=<n>"
#   * optionally spreads a lane staging distance across print moves as a
#     virtual G1 axis (--spread-axis), i.e. "merge it ahead of time in the
#     G-Code" - no background requests at all
#   * reports how many changes will be fast/inline for a given lane layout

import argparse, array, base64, bisect, math, os, re, shlex, shutil, sys
import tempfile, time

VERSION = "1.1"
MARKER = "; processed by parallel_preload"
# "T3", also with the parameters of AFC and Happy Hare ("T3 PURGE_LENGTH=50").
# Not "T3 A0": that is the U1's command for a physical head.
T_RE = re.compile(r"^\s*T(\d+)((?:\s+\w+=\S*)*)\s*(;.*)?$")
# Happy Hare loads the first tool with a macro
HH_SETUP_RE = re.compile(r"^\s*MMU_START_SETUP\b[^;]*?\bINITIAL_TOOL=(\d+)")
HH_LOAD_RE = re.compile(r"^\s*MMU_START_LOAD_INITIAL_TOOL\b")
# So do the print start macros in config/parallel/user/print_start.cfg
START_RE = re.compile(r"^\s*START_PRINT_(?:PARALLEL|AFC|HAPPY_HARE)\b[^;]*?"
                      r"\bTOOL=(\d+)")
G_RE = re.compile(r"^\s*([GM])(\d+)(?:\.\d+)?\b(.*)$", re.IGNORECASE)
PARAM_RE = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+)"
                      r"(?:[eE][-+]?\d+)?)")
# The only commands the time estimate looks at.  Others can have any text
# behind them ("M117 Version 1.2.3")
TIMED_CODES = {'G': (0, 1, 2, 3, 4, 90, 91, 92), 'M': (82, 83, 204)}
# How far before a tool change the printer is told when it happens (s)
ETA_STEPS = (300., 180., 120., 90., 60., 45., 30., 20., 10.)
LAYER_RE = re.compile(r"^;\s*(LAYER_CHANGE|LAYER:|CHANGE_LAYER)", re.I)
SVL_RE = re.compile(r"SET_VELOCITY_LIMIT\b.*?\bACCEL=(\d+(?:\.\d+)?)", re.I)

def open_gcode(path, mode='r'):
    # Keep every byte (any encoding, any line ending) of the slicer's file
    return open(path, mode, encoding='utf-8', errors='surrogateescape',
                newline='\n')

def log(msg):
    sys.stderr.write("parallel_preload: %s\n" % (msg,))

######################################################################
# Time estimation
######################################################################

class Estimator(object):
    """Good-enough per line time estimate (trapezoid per move)."""
    def __init__(self, accel=5000., max_velocity=500.):
        self.accel = accel
        self.max_v = max_velocity
        self.pos = [0., 0., 0., 0.]
        self.absolute = True
        self.abs_e = True
        self.feed = 50.
        self.time = 0.
    def _move_time(self, d, v):
        if d <= 0. or v <= 0.:
            return 0.
        a = self.accel
        if d >= v * v / a:
            return d / v + v / a
        return 2. * math.sqrt(d / a)
    def feed_line(self, line):
        code = line.split(';', 1)[0].strip()
        if not code:
            return 0., None
        m = G_RE.match(code)
        if m is None:
            svl = SVL_RE.search(code)
            if svl:
                self.accel = max(100., float(svl.group(1)))
            return 0., None
        letter, num, rest = m.group(1).upper(), int(m.group(2)), m.group(3)
        if num not in TIMED_CODES[letter]:
            return 0., None
        try:
            # "X10.5 Y3 E.1"
            params = dict([(p[0], float(p[1:]))
                           for p in rest.upper().split()])
        except ValueError:
            params = dict([(k.upper(), float(v))
                           for k, v in PARAM_RE.findall(rest)])
        dt = 0.
        info = None
        if letter == 'G' and num in (0, 1, 2, 3):
            if 'F' in params:
                self.feed = max(0.1, params['F'] / 60.)
            new = list(self.pos)
            for i, ax in enumerate('XYZ'):
                if ax in params:
                    new[i] = params[ax] if self.absolute else \
                        self.pos[i] + params[ax]
            de = 0.
            if 'E' in params:
                if self.absolute and self.abs_e:
                    de = params['E'] - self.pos[3]
                    new[3] = params['E']
                else:
                    de = params['E']
                    new[3] = self.pos[3] + params['E']
            dxyz = math.sqrt(sum((new[i] - self.pos[i]) ** 2
                                 for i in range(3)))
            if num in (2, 3) and ('I' in params or 'J' in params):
                r = math.hypot(params.get('I', 0.), params.get('J', 0.))
                dxyz = max(dxyz, r * math.pi / 2.)   # rough arc length
            d = dxyz if dxyz > 0. else abs(de)
            v = min(self.feed, self.max_v)
            dt = self._move_time(d, v)
            info = {'xyz': dxyz, 'e': de, 'feed': v, 'arc': num in (2, 3),
                    'kinematic': dxyz > 0.}
            self.pos = new
        elif letter == 'G' and num == 4:
            dt = params.get('P', 0.) / 1000. + params.get('S', 0.)
        elif letter == 'G' and num == 90:
            self.absolute = True
        elif letter == 'G' and num == 91:
            self.absolute = False
        elif letter == 'G' and num == 92:
            for i, ax in enumerate('XYZE'):
                if ax in params:
                    self.pos[i] = params[ax]
        elif letter == 'M' and num == 82:
            self.abs_e = True
        elif letter == 'M' and num == 83:
            self.abs_e = False
        elif letter == 'M' and num == 204:
            a = params.get('S') or min(params.get('P', 1e9),
                                       params.get('T', 1e9))
            if a and a < 1e8:
                self.accel = max(100., a)
        self.time += dt
        return dt, info

######################################################################
# Lane layout (optional - for reports and smarter preparation)
######################################################################

def read_lane_layout(cfg_path):
    """Parse [parallel_lane] sections: tool -> (lane, head)."""
    layout = {}
    if not cfg_path or not os.path.exists(cfg_path):
        return layout
    section = None
    head = None
    tools = []
    def flush():
        if section is not None and head is not None:
            for t in tools:
                layout[t] = (section, head)
    with open(cfg_path, encoding='utf-8', errors='replace') as f:
        lines = f.read().splitlines()
    for raw in lines:
        line = raw.split('#', 1)[0].rstrip()
        m = re.match(r"^\[(\w+)\s+([^\]]+)\]", line)
        if m:
            flush()
            section = m.group(2).strip() if m.group(1) == 'parallel_lane' \
                else None
            head = None
            tools = []
            continue
        if section is None:
            continue
        m = re.match(r"^\s*(\w+)\s*[:=]\s*(.*)$", line)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if k == 'head':
            head = v
        elif k == 'tools':
            tools = [int(x) for x in re.split(r"[,\s]+", v) if x.isdigit()]
    flush()
    return layout

######################################################################
# Filament settings (written by Orca / Prusa style slicers)
######################################################################

# our name -> slicer settings, the first one found is used
SETTINGS = {
    'material': ('filament_type',),
    'temp': ('nozzle_temperature', 'temperature'),
    'first_temp': ('nozzle_temperature_initial_layer',
                   'first_layer_temperature'),
    'standby': ('idle_temperature',)}
SETTING_RE = re.compile(r"^;\s*(%s)\s*=\s*(.*)$" % (
    "|".join(n for names in SETTINGS.values() for n in names),))

def parse_settings(found):
    """{setting: raw value} -> [{'material', 'temp', ...} per tool]"""
    columns = {}
    for key, names in SETTINGS.items():
        for name in names:
            if name in found:
                columns[key] = [v.strip().strip('"') for v in re.split(
                    r"[;,]", found[name])]
                break
    count = max([len(c) for c in columns.values()] or [0])
    tools = []
    for i in range(count):
        info = {}
        for key, values in columns.items():
            value = values[i] if i < len(values) else ''
            if key != 'material':
                try:
                    value = float(value)
                except ValueError:
                    continue
            if value:
                info[key] = value
        tools.append(info)
    return tools

def material_command(tool, info, temp_key):
    """PARALLEL_SET_MATERIAL line, or None if nothing is known"""
    name = re.sub(r"[^\w+.\-]", "_", info.get('material', ''))
    temp = info.get(temp_key) or info.get('temp') or info.get('first_temp')
    if not name and not temp:
        return None
    cmd = "PARALLEL_SET_MATERIAL T=%d" % (tool,)
    if name:
        cmd += " MATERIAL=%s" % (name,)
    if temp:
        cmd += " TEMP=%.0f" % (temp,)
    if info.get('standby'):
        cmd += " STANDBY=%.0f" % (info['standby'],)
    return cmd

######################################################################
# Processing
######################################################################

class ToolChange(object):
    def __init__(self, index, line_no, tool, time, params=""):
        self.index = index
        self.line_no = line_no
        self.tool = tool
        self.time = time
        self.params = params    # " PURGE_LENGTH=..." of the T line
        self.is_macro = False

def tool_change_cmd(tool, params):
    # Keeps the parameters, for example AFC's PURGE_LENGTH=
    return "PARALLEL_TOOL_CHANGE T=%d%s" % (tool, params)

def scan(path, accel, max_v, want_moves=True):
    est = Estimator(accel, max_v)
    changes = []
    repeats = []
    hh_initial = None
    first_cmd_line = None
    line_times = array.array('d')   # 8 bytes per line, files can be huge
    move_info = {}
    processed = False
    settings = {}
    layer_lines = []
    with open_gcode(path) as f:
        for n, line in enumerate(f):
            if line.startswith(MARKER):
                processed = True
                break
            if line.startswith(';'):
                m = SETTING_RE.match(line)
                if m:
                    settings[m.group(1)] = m.group(2)
                elif len(layer_lines) < 2 and LAYER_RE.match(line):
                    layer_lines.append(n)
            is_move = line[:1] == 'G'   # most lines: skip what can not match
            m = None if is_move else T_RE.match(line)
            if m:
                tool = int(m.group(1))
                params = " ".join(m.group(2).split())
                params = " " + params if params else ""
                if changes and changes[-1].tool == tool:
                    # usual in start G-codes
                    repeats.append((n, tool, params))
                else:
                    changes.append(ToolChange(len(changes), n, tool,
                                              est.time, params))
                line_times.append(est.time)
                if first_cmd_line is None:
                    first_cmd_line = n
                continue
            first = None
            if not is_move and not changes:
                m = HH_SETUP_RE.match(line)
                if m:
                    hh_initial = int(m.group(1))
                m = START_RE.match(line)
                if m:
                    first = int(m.group(1))
                elif HH_LOAD_RE.match(line):
                    first = hh_initial
            if first is not None:
                changes.append(ToolChange(0, n, first, est.time))
                changes[0].is_macro = True
            dt, info = est.feed_line(line)
            if want_moves and info is not None and info['kinematic'] \
               and not info['arc'] \
               and info['e'] > 0.:
                move_info[n] = info
            if first_cmd_line is None and line.strip() and \
               not line.lstrip().startswith(';'):
                first_cmd_line = n
            line_times.append(est.time)
    return {'changes': changes, 'repeats': repeats,
            'first_cmd': first_cmd_line or 0,
            'times': line_times, 'moves': move_info,
            'total_time': est.time, 'processed': processed,
            'materials': parse_settings(settings), 'layers': layer_lines}

def plan_insertions(scan_res, args, layout):
    """Return {line_no: [lines to insert BEFORE that line]} and
    {line_no: replacement} plus a report."""
    changes = scan_res['changes']
    times = scan_res['times']
    before = {}
    after = {}
    replace = {}
    report = []
    seq = [c.tool for c in changes]
    first = scan_res['first_cmd']
    if args.mode != 'none' and not args.no_materials:
        plan_materials(scan_res, before, report)
    if args.mode != 'none' and not args.no_eta:
        plan_eta(scan_res, before, after)
    if args.mode != 'none':
        before.setdefault(first, []).append(
            "PARALLEL_SET_SEQUENCE SEQ=%s PREPARE=0 ; %d tool changes"
            % (",".join(str(t) for t in seq), len(seq)))
    spread_tools = set()
    if args.spread_axis:
        spread_tools = set(int(x.split(':')[0])
                           for x in args.spread_axis.split(',') if x)
    for i, c in enumerate(changes):
        if args.replace_t and not c.is_macro:
            replace[c.line_no] = tool_change_cmd(c.tool, c.params)
        if args.mode != 'prepare':
            continue
        # Next distinct tools after this change
        upcoming = []
        heads_seen = set()
        cur_head = layout.get(c.tool, (None, None))[1]
        for nc in changes[i + 1:]:
            if nc.tool == c.tool or nc.tool in [u.tool for u in upcoming]:
                continue
            head = layout.get(nc.tool, (None, None))[1]
            if layout and head in heads_seen:
                continue
            upcoming.append(nc)
            if head is not None:
                heads_seen.add(head)
            if len(upcoming) >= args.lookahead:
                break
        for nc in upcoming:
            if nc.tool in spread_tools:
                continue   # staged by the virtual axis instead
            cmd = "PARALLEL_PREPARE T=%d ; for change #%d" % (nc.tool,
                                                             nc.index + 1)
            if args.lead_time <= 0.:
                after.setdefault(c.line_no, []).append(cmd)
                continue
            # Insert lead_time seconds before the change it prepares for,
            # but never before the current change
            target_t = nc.time - args.lead_time
            line = c.line_no + 1
            if target_t > c.time:
                # binary search in the per-line time table
                lo, hi = c.line_no + 1, nc.line_no
                while lo < hi:
                    mid = (lo + hi) // 2
                    if times[mid] < target_t:
                        lo = mid + 1
                    else:
                        hi = mid
                line = lo
            before.setdefault(line, []).append(cmd)
    if args.replace_t:
        for n, tool, params in scan_res['repeats']:
            replace[n] = tool_change_cmd(tool, params)
    # Spread lane staging as a virtual axis
    spread = {}
    if args.spread_axis:
        spread = plan_spread(scan_res, args, before, after)
    # Report
    if layout:
        fast = inline = unknown = 0
        head_lane = {}
        for c in changes:
            lane, head = layout.get(c.tool, (None, None))
            if lane is None:
                unknown += 1
                continue
            prev = changes[c.index - 1] if c.index else None
            prev_head = layout.get(prev.tool, (None, None))[1] if prev \
                else None
            if prev is None or head != prev_head:
                fast += 1
            elif head_lane.get(head) != lane:
                inline += 1
            head_lane[head] = lane
        report.append("tool changes: %d (fast toolhead swaps: %d, lane"
                      " changes on the same toolhead: %d, unmapped: %d)"
                      % (len(changes), fast, inline, unknown))
        if inline:
            report.append("tip: a lane change on the same toolhead stops the"
                          " print for unloading and loading; put colours"
                          " that follow each other on different toolheads")
    else:
        report.append("tool changes: %d, estimated print time %.1f min"
                      % (len(changes), scan_res['total_time'] / 60.))
    return before, after, replace, spread, report

def plan_materials(scan_res, before, report):
    """Tell the printer type and temperature of the filament of each tool."""
    materials = scan_res['materials']
    layers = scan_res['layers']
    used = sorted(set(c.tool for c in scan_res['changes']))
    names = []
    for tool in used:
        info = materials[tool] if tool < len(materials) else {}
        cmd = material_command(tool, info, 'first_temp')
        if cmd is None:
            continue
        names.append("T%d %s" % (tool, info.get('material', '?')))
        before.setdefault(scan_res['first_cmd'], []).append(cmd)
        other = material_command(tool, info, 'temp')
        if other != cmd and len(layers) > 1:
            before.setdefault(layers[1], []).append(other)
    if names:
        report.append("materials: " + ", ".join(names))

def plan_eta(scan_res, before, after):
    """Repeat the remaining time to each change, so the printer can preheat
    (preheat_time) and preload (preload_lead_time) at the right moment."""
    times = scan_res['times']
    last_use = {}
    for c in scan_res['changes']:
        prev = last_use.get(c.tool)
        last_use[c.tool] = c
        t0, line0 = (prev.time, prev.line_no + 1) if prev is not None \
            else (0., scan_res['first_cmd'])
        if c.index == 0 or c.time - t0 < 1.:
            continue
        marks = [(line0, c.time - t0)]
        for step in ETA_STEPS:
            if c.time - step <= t0:
                continue
            line = max(line0, bisect.bisect_left(times, c.time - step))
            if line0 < line < c.line_no:
                marks.append((line, c.time - times[line - 1]))
        done = set()
        for line, eta in marks:
            if line not in done:
                done.add(line)
                before.setdefault(line, []).append(
                    "PARALLEL_TOOL_ETA T=%d ETA=%.0f" % (c.tool, eta))

def plan_spread(scan_res, args, before, after):
    """Distribute a staging distance over print moves (virtual axis)."""
    axis_map = {}
    for item in args.spread_axis.split(','):
        # tool:axis:stepper:lane
        parts = item.split(':')
        if len(parts) != 4:
            raise SystemExit("--spread-axis expects tool:AXIS:stepper:lane")
        axis_map[int(parts[0])] = (parts[1].upper(), parts[2], parts[3])
    changes = scan_res['changes']
    moves = scan_res['moves']
    spread = {}
    vlim = args.lane_velocity
    alim = args.lane_accel
    for i, c in enumerate(changes[1:], 1):
        if c.tool not in axis_map:
            continue
        axis, stepper, lane = axis_map[c.tool]
        prev = changes[i - 1]
        window = [n for n in sorted(moves) if prev.line_no < n < c.line_no]
        if not window:
            continue
        remaining = args.spread_distance
        pos = 0.
        used = []
        for n in window:
            info = moves[n]
            md = info['xyz']
            # Keep the axis under its limits so it never slows the head
            r = min(vlim / max(info['feed'], 1e-6),
                    alim / max(args.printer_accel, 1e-6)) * args.safety
            d = min(remaining, r * md)
            if d <= 0.01:
                continue
            pos += d
            remaining -= d
            spread[n] = (axis, pos)
            used.append(n)
            if remaining <= 0.01:
                break
        if not used:
            continue
        before.setdefault(used[0], []).insert(0, (
            "BG_STEPPER STEPPER=%s GCODE_AXIS=%s LIMIT_VELOCITY=%.1f"
            " LIMIT_ACCEL=%.0f\nG92 %s0" % (stepper, axis, vlim, alim, axis)))
        tail = "BG_STEPPER STEPPER=%s GCODE_AXIS=" % (stepper,)
        if remaining > 0.01:
            # Window too short - move the rest as a background move (queued
            # behind the axis release barrier on the same stepper)
            tail += ("\nBG_STEPPER STEPPER=%s DISTANCE=%.3f SPEED=%.1f"
                     " ; %.1fmm not covered by the spread"
                     % (stepper, remaining, vlim, remaining))
        tail += ("\nPARALLEL_LANE_SET LANE=%s STATE=staged ; spread %.1fmm"
                 % (lane, pos))
        after.setdefault(used[-1], []).append(tail)
    return spread

def write_output(src, dst, before, after, replace, spread, report, args):
    with open_gcode(src) as fin, open_gcode(dst, 'w') as fout:
        fout.write("%s v%s %s\n" % (MARKER, VERSION,
                                    time.strftime("%Y-%m-%d %H:%M:%S")))
        for line in report:
            fout.write("; parallel_preload: %s\n" % (line,))
        for n, line in enumerate(fin):
            for ins in before.get(n, ()):
                fout.write(ins + "\n")
            if n in replace:
                comment = ""
                if ';' in line:
                    comment = " ;" + line.split(';', 1)[1].rstrip("\n")
                fout.write(replace[n] + comment + "\n")
            elif n in spread:
                axis, pos = spread[n]
                code, sep, comment = line.rstrip("\n").partition(';')
                fout.write("%s %s%.4f%s%s\n" % (code.rstrip(), axis, pos,
                                                " ;" if sep else "", comment))
            else:
                fout.write(line)
            for ins in after.get(n, ()):
                fout.write(ins + "\n")

def process(path, args, out_path=None):
    layout = read_lane_layout(args.printer_cfg)
    res = scan(path, args.accel, args.max_velocity, bool(args.spread_axis))
    unchanged = None
    if res['processed']:
        unchanged = "%s already processed - skipping" % (path,)
    elif not res['changes']:
        unchanged = "no tool changes in %s - nothing to do" % (path,)
    if unchanged is not None:
        log(unchanged)
        if out_path and os.path.abspath(out_path) != os.path.abspath(path):
            shutil.copyfile(path, out_path)
        return False
    before, after, replace, spread, report = plan_insertions(res, args,
                                                             layout)
    target = out_path or path
    d = os.path.dirname(os.path.abspath(target))
    fd, tmp = tempfile.mkstemp(prefix=".parallel_", dir=d)
    os.close(fd)
    try:
        write_output(path, tmp, before, after, replace, spread, report, args)
        shutil.copymode(path, tmp)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    for line in report:
        log(line)
    return True

def build_parser():
    p = argparse.ArgumentParser(
        description="Insert commands that preload the next lanes")
    p.add_argument('input', nargs='?', help="G-Code file (edited in place)")
    p.add_argument('-o', '--output', help="write to this file instead")
    p.add_argument('--mode', choices=('prepare', 'sequence', 'none'),
                   default='prepare',
                   help="prepare: sequence + PARALLEL_PREPARE commands;"
                   " sequence: only PARALLEL_SET_SEQUENCE (firmware"
                   " auto_prepare does the rest); none: no insertions")
    p.add_argument('--lookahead', type=int, default=1,
                   help="prepare the next N distinct lanes after each change")
    p.add_argument('--lead-time', type=float, default=0.,
                   help="insert PARALLEL_PREPARE this many seconds before"
                   " the change instead of right after the previous one")
    p.add_argument('--replace-t', action='store_true',
                   help="replace T<n> with PARALLEL_TOOL_CHANGE T=<n>")
    p.add_argument('--no-materials', action='store_true',
                   help="do not send PARALLEL_SET_MATERIAL (filament type"
                   " and temperatures found in the slicer settings)")
    p.add_argument('--no-eta', action='store_true',
                   help="do not insert PARALLEL_TOOL_ETA time hints"
                   " (needed for preheat_time and preload_lead_time)")
    p.add_argument('--printer-cfg', help="printer.cfg (or include) with"
                   " [parallel_lane] sections for the report and --lookahead")
    p.add_argument('--accel', type=float, default=5000.,
                   help="acceleration used for time estimates")
    p.add_argument('--max-velocity', type=float, default=500.)
    p.add_argument('--spread-axis', default="",
                   help="tool:AXIS:background_stepper:lane[,...] - stage"
                   " the lane of 'tool' as a virtual G1 axis spread over the"
                   " print moves before its change")
    p.add_argument('--spread-distance', type=float, default=400.)
    p.add_argument('--lane-velocity', type=float, default=30.)
    p.add_argument('--lane-accel', type=float, default=500.)
    p.add_argument('--printer-accel', type=float, default=10000.)
    p.add_argument('--safety', type=float, default=0.8)
    return p

######################################################################
# Moonraker integration
######################################################################

def _b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode()

def _unb64(s):
    return base64.urlsafe_b64decode(s.encode()).decode()

def moonraker_wrapper(argv):
    """Invoked by Moonraker's file manager in place of metadata.py."""
    # Our private options come first, the rest belongs to the chained script
    opts, chain = "", None
    rest = []
    i = 0
    while i < len(argv):
        if argv[i] == '--pp-options':
            opts = _unb64(argv[i + 1])
            i += 2
        elif argv[i] == '--pp-chain':
            chain = _unb64(argv[i + 1])
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    path = filename = None
    for j, a in enumerate(rest):
        if a == '-p' and j + 1 < len(rest):
            path = rest[j + 1]
        if a == '-f' and j + 1 < len(rest):
            filename = rest[j + 1].strip('"')
    if path and filename and filename.lower().endswith(('.gcode', '.g',
                                                        '.gco')):
        try:
            args = build_parser().parse_args(shlex.split(opts) + ['x'])
            process(os.path.join(path, filename), args)
        except SystemExit:
            pass
        except Exception as e:
            log("processing failed: %s" % (e,))
    # Hand over to the original metadata script (prints the JSON)
    if chain:
        cmd = [sys.executable] + split_command(chain) + rest
        sys.stdout.flush()
        sys.stderr.flush()
        if os.name != 'nt':
            os.execv(sys.executable, cmd)
        # Windows (tests only): exec would return to the caller too early
        import subprocess
        sys.exit(subprocess.call(cmd))
    sys.exit(0)

def split_command(cmd):
    if os.name == 'nt':
        return [p.strip('"') for p in shlex.split(cmd, posix=False)]
    return shlex.split(cmd)

def load_component(config):
    """Moonraker component entry point."""
    return MoonrakerPreload(config)

class MoonrakerPreload(object):
    def __init__(self, config):
        self.server = config.get_server()
        self.enabled = config.getboolean('enable', True)
        self.options = config.get('options', '--lookahead 1')
        # Large files take longer than Moonraker's 20 seconds
        self.timeout = config.getfloat('timeout', 900., above=0.)
        try:
            build_parser().parse_args(shlex.split(self.options) + ['x'])
        except SystemExit:
            raise config.error("[parallel_preload] unknown option in"
                               " 'options: %s'" % (self.options,))
    def component_init(self):
        # Moonraker creates the components in random order and calls this
        # when all of them exist: Happy Hare's mmu_server has replaced the
        # metadata script by now
        if not self.enabled:
            return
        import logging
        from .file_manager import file_manager
        prev = file_manager.METADATA_SCRIPT
        file_manager.METADATA_SCRIPT = "%s --pp-options %s --pp-chain %s" % (
            os.path.abspath(__file__), _b64(self.options), _b64(prev))
        logging.info("parallel_preload: chained in front of %s", prev)
        fm = self.server.lookup_component('file_manager', None)
        storage = getattr(fm, 'gcode_metadata', None)
        old = getattr(storage, 'default_metadata_parser_timeout', None)
        if old is not None:
            storage.default_metadata_parser_timeout = max(old, self.timeout)

def main():
    if '--pp-chain' in sys.argv or '--pp-options' in sys.argv:
        return moonraker_wrapper(sys.argv[1:])
    args = build_parser().parse_args()
    if not args.input:
        build_parser().error("input G-Code file required")
    ok = process(args.input, args, args.output)
    return 0

if __name__ == '__main__':
    sys.exit(main())
