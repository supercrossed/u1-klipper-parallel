#!/usr/bin/env python3
# Create an ATmega2560 data dictionary without compiling the firmware
#
#   python3 test/parallel/make_test_dict.py <output file>
#
# Klipper's batch mode only needs the list of MCU commands and the pin
# names.  Both are taken from the DECL_ macros of the firmware sources, so
# the batch tests run on any computer without an AVR toolchain.  The
# numbering differs from a real build - use the result for tests only.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import glob, json, os, re, runpy, signal, subprocess, sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
PORTS = 'ABCDEFGH JKL'

def build_c_helper(klippy):
    """Snapmaker's Klipper does not compile its C helper, the firmware of the
    U1 contains it."""
    folder = os.path.join(klippy, 'chelper')
    if os.name != 'posix' or \
       os.path.exists(os.path.join(folder, 'c_helper.so')):
        return
    m = runpy.run_path(os.path.join(folder, '__init__.py'))
    args = (m['COMPILE_ARGS'] % (m['DEST_LIB'], ' '.join(m['SOURCE_FILES'])))
    subprocess.check_call('%s %s' % (m['GCC_CMD'], args), shell=True,
                          cwd=folder)

def run_klippy(cmd, log, timeout=120):
    """Run klippy to its end.  If it hangs: show the stack of every thread
    and the log."""
    for arg in cmd:
        if os.path.basename(arg) == 'klippy.py':
            build_c_helper(os.path.dirname(arg))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            env=dict(os.environ, PYTHONFAULTHANDLER='1'))
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == 'posix':
            proc.send_signal(signal.SIGABRT)
        else:
            proc.kill()
        out, _ = proc.communicate()
        sys.stdout.write(out.decode('utf-8', 'replace')[-6000:])
        if os.path.exists(log):
            with open(log, encoding='utf-8', errors='replace') as f:
                sys.stdout.write("\n== %s\n%s\n" % (log, f.read()[-6000:]))
        raise SystemExit("klippy did not end after %d seconds" % (timeout,))
    return subprocess.CompletedProcess(cmd, proc.returncode, out)

def strings(text):
    return ''.join(re.findall(r'"([^"]*)"', text))

def scan_sources(src):
    commands, responses, names = [], [], set(('identify',
                                              'identify_response'))
    files = []
    for pattern in ('*.c', 'avr/*.c', 'generic/*.c'):
        files.extend(sorted(glob.glob(os.path.join(src, pattern))))
    def add(out, fmt):
        name = fmt.split()[0] if fmt else 'identify'
        if name not in names:
            names.add(name)
            out.append(fmt)
    for fname in files:
        with open(fname, encoding='utf-8', errors='replace') as f:
            text = f.read()
        for m in re.finditer(r'DECL_COMMAND(?:_FLAGS)?\(\s*\w+\s*,(.*?)\);',
                             text, re.S):
            add(commands, strings(m.group(1)))
        for m in re.finditer(r'\bsendf\(\s*((?:"[^"]*"\s*)+)', text):
            add(responses, strings(m.group(1)))
    return commands, responses

def make_dict(src=os.path.join(ROOT, 'src')):
    commands, responses = scan_sources(src)
    cmd_ids = {'identify offset=%u count=%c': 1}
    resp_ids = {'identify_response offset=%u data=%.*s': 0}
    cmd_ids.update({c: i + 2 for i, c in enumerate(commands)})
    resp_ids.update({r: i + 2 + len(commands)
                     for i, r in enumerate(responses)})
    return {
        'app': 'Klipper', 'license': 'GNU GPLv3', 'version': 'batch-test',
        'build_versions': 'none',
        'commands': cmd_ids, 'responses': resp_ids,
        'enumerations': {
            'pin': {'P%s0' % (p,): [i * 8, 8] for i, p in enumerate(PORTS)
                    if p != ' '},
            'spi_bus': {'spi': 0}, 'i2c_bus': {'twi': 0}},
        'config': {
            'MCU': 'atmega2560', 'CLOCK_FREQ': 16000000,
            'SERIAL_BAUD': 250000, 'STATS_SUMSQ_BASE': 256, 'ADC_MAX': 1023,
            'PWM_MAX': 255, 'RECEIVE_WINDOW': 192,
            'RESERVE_PINS_serial': 'PE0,PE1'}}

if __name__ == '__main__':
    with open(sys.argv[1], 'w') as f:
        json.dump(make_dict(), f)
