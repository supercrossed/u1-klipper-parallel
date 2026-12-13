#!/bin/bash
# Quick install of Klipper Parallel onto a U1 running the extended firmware
# (SSH enabled) WITHOUT reflashing - for development and testing.
#
#   scripts/u1/install_over_ssh.sh <printer ip> [user]
#
# Files are copied into /home/lava/klipper and /home/lava/moonraker.  The U1
# root filesystem is an overlay that is reset on reboot unless /oem/.debug
# exists; this script creates it (persistence mode, see the extended
# firmware "Data Persistence" docs).  A firmware upgrade removes both the
# files and /oem/.debug again - use the firmware image for permanent installs.
set -euo pipefail
IP=${1:?usage: $0 <printer ip> [user]}
LOGIN=${2:-root}
SRC=$(cd "$(dirname "$0")/../.." && pwd)
SHARE=/usr/local/share/klipper-parallel
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/extras" "$TMP/config" "$TMP/docs"
cp "$SRC"/klippy/extras/parallel_*.py "$SRC/klippy/extras/background_stepper.py" \
    "$SRC/klippy/extras/lane_coprocessor.py" "$TMP/extras/"
cp "$SRC/scripts/parallel_preload.py" "$TMP/"
cp -r "$SRC/config/parallel" "$TMP/config/"
cp "$SRC"/docs/Parallel_*.md "$TMP/docs/"
# A Windows checkout may have CRLF line ends, the printer needs LF
find "$TMP" -type f -exec sed -i 's/\r$//' {} +

ssh "$LOGIN@$IP" "touch /oem/.debug; mkdir -p $SHARE"
scp -r "$TMP"/extras/*.py "$LOGIN@$IP:/home/lava/klipper/klippy/extras/"
scp "$TMP/parallel_preload.py" "$LOGIN@$IP:/home/lava/klipper/scripts/"
scp "$TMP/parallel_preload.py" "$LOGIN@$IP:/home/lava/moonraker/moonraker/components/parallel_preload.py"
scp -r "$TMP/config" "$TMP/docs" "$LOGIN@$IP:$SHARE/"
ssh "$LOGIN@$IP" "chown -R 1000:1000 /home/lava/klipper/klippy/extras /home/lava/klipper/scripts/parallel_preload.py /home/lava/moonraker/moonraker/components/parallel_preload.py; chmod 755 /home/lava/klipper/scripts/parallel_preload.py; find /home/lava/klipper/klippy/extras -name '*.pyc' -delete; /etc/init.d/S60klipper restart || true"
echo "Installed. Your own configuration was not touched."
echo "Next: copy $SHARE/config/parallel into extended/klipper/, see its README.md."
