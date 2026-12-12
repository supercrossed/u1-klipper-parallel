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
USER=${2:-root}
SRC=$(cd "$(dirname "$0")/../.." && pwd)
FILES=""
for f in parallel_motion parallel_sensor parallel_lanes parallel_lane \
         parallel_head parallel_compat background_stepper lane_coprocessor; do
    FILES="$FILES $SRC/klippy/extras/$f.py"
done
ssh "$USER@$IP" 'touch /oem/.debug; mkdir -p /home/lava/printer_data/config/extended/klipper/parallel-examples'
scp $FILES "$USER@$IP:/home/lava/klipper/klippy/extras/"
scp "$SRC/scripts/parallel_preload.py" "$USER@$IP:/home/lava/klipper/scripts/"
scp "$SRC/scripts/parallel_preload.py" "$USER@$IP:/home/lava/moonraker/moonraker/components/parallel_preload.py"
scp "$SRC"/config/parallel/*.cfg "$USER@$IP:/home/lava/printer_data/config/extended/klipper/parallel-examples/"
ssh "$USER@$IP" 'chown -R 1000:1000 /home/lava/klipper/klippy/extras /home/lava/klipper/scripts/parallel_preload.py /home/lava/moonraker/moonraker/components/parallel_preload.py /home/lava/printer_data/config/extended/klipper/parallel-examples; find /home/lava/klipper/klippy/extras -name "*.pyc" -delete; /etc/init.d/S60klipper restart || true'
echo "Installed. Example configs are in extended/klipper/parallel-examples/ (not included automatically - copy what you need one level up)."
