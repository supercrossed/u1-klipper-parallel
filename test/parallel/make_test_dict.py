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
import glob, json, os, re, sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
PORTS = 'ABCDEFGH JKL'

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
