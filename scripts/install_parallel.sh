#!/bin/bash
# Add Klipper Parallel to a normal Klipper installation (not for the U1, use
# the firmware image there).  Nothing of Klipper is changed: the new modules
# are linked into klippy/extras.
#
#   scripts/install_parallel.sh [klipper folder]           default ~/klipper
#   scripts/install_parallel.sh --remove [klipper folder]
#
# Keep this folder, the links point to it.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
set -euo pipefail
REMOVE=0
if [ "${1:-}" = "--remove" ]; then
    REMOVE=1
    shift
fi
KLIPPER=${1:-$HOME/klipper}
SRC=$(cd "$(dirname "$0")/.." && pwd)
EXTRAS=$KLIPPER/klippy/extras

if [ ! -d "$EXTRAS" ]; then
    echo "No Klipper found in $KLIPPER" >&2
    exit 1
fi
if [ "$(cd "$KLIPPER" && pwd -P)" = "$(cd "$SRC" && pwd -P)" ]; then
    echo "$KLIPPER is this repository, the modules are already there" >&2
    exit 1
fi

# Check first, so that nothing is half installed
for f in "$SRC"/klippy/extras/parallel_*.py \
         "$SRC/klippy/extras/background_stepper.py"; do
    dest=$EXTRAS/$(basename "$f")
    if [ -e "$dest" ] && [ ! -L "$dest" ]; then
        echo "$dest exists and is not a link. Remove it first." >&2
        exit 1
    fi
done

EXCLUDE=$KLIPPER/.git/info/exclude
for f in "$SRC"/klippy/extras/parallel_*.py \
         "$SRC/klippy/extras/background_stepper.py"; do
    name=$(basename "$f")
    rm -f "$EXTRAS/$name"
    line=klippy/extras/$name
    if [ "$REMOVE" = 1 ]; then
        continue
    fi
    ln -s "$f" "$EXTRAS/$name"
    # Otherwise Moonraker reports Klipper as modified
    if [ -d "$KLIPPER/.git/info" ] && \
       ! grep -qxF "$line" "$EXCLUDE" 2>/dev/null; then
        echo "$line" >> "$EXCLUDE"
    fi
done

if [ "$REMOVE" = 1 ]; then
    echo "Removed. Delete the parallel sections from your config, then restart"
    echo "Klipper: sudo systemctl restart klipper"
else
    echo "Installed. Add this to printer.cfg:"
    echo
    echo "    [parallel_motion]"
    echo
    echo "then restart Klipper: sudo systemctl restart klipper"
    echo
    echo "The G-code script $SRC/scripts/parallel_preload.py"
    echo "runs in the slicer on your PC, see docs/Parallel_Slicer.md,"
    echo "\"B) On your PC\"."
fi
