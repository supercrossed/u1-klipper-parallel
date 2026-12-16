#!/bin/bash
# Generate the Klipper Parallel mod for the Snapmaker U1 Extended Firmware
#
#   scripts/u1/build_extended_mod.sh <SnapmakerU1-Extended-Firmware checkout> [mod name]
#
# Creates overlays/mods/<mod name>/ (default "supercrossed", the GitHub
# username convention of the extended firmware) containing:
#   70-klipper-parallel/root/home/lava/klipper/klippy/extras/*.py
#   70-klipper-parallel/root/home/lava/klipper/scripts/parallel_preload.py
#   70-klipper-parallel/root/home/lava/moonraker/moonraker/components/
#                                                  parallel_preload.py
#   70-klipper-parallel/root/usr/local/share/klipper-parallel/{config,docs}
#   70-klipper-parallel/scripts/01-klipper-parallel.sh   (ownership, info)
#
# The mod only ADDS files - no stock file is patched - so it keeps working
# across stock firmware updates.  Build the firmware with:
#   ./dev.sh make build PROFILE=extended-<mod name>
set -euo pipefail
EXT=${1:?usage: $0 <extended firmware dir> [mod name]}
MOD=${2:-supercrossed}
SRC=$(cd "$(dirname "$0")/../.." && pwd)
DST="$EXT/overlays/mods/$MOD/70-klipper-parallel"
rm -rf "$DST"
R="$DST/root"
install -d "$R/home/lava/klipper/klippy/extras" "$R/home/lava/klipper/scripts" \
    "$R/home/lava/moonraker/moonraker/components" \
    "$R/usr/local/share/klipper-parallel/config" \
    "$R/usr/local/share/klipper-parallel/docs" "$DST/scripts"
MODULES=$(cd "$SRC/klippy/extras" && ls parallel_*.py background_stepper.py)
for f in $MODULES; do
    install -m 644 "$SRC/klippy/extras/$f" "$R/home/lava/klipper/klippy/extras/"
done
install -m 755 "$SRC/scripts/parallel_preload.py" "$R/home/lava/klipper/scripts/"
install -m 644 "$SRC/scripts/parallel_preload.py" \
    "$R/home/lava/moonraker/moonraker/components/parallel_preload.py"
cp -r "$SRC/config/parallel" "$R/usr/local/share/klipper-parallel/config/"
install -m 644 "$SRC"/docs/Parallel_*.md "$R/usr/local/share/klipper-parallel/docs/"
# A Windows checkout may have CRLF line ends, the printer needs LF (perl:
# "sed -i" is different on macOS)
find "$R" -type f -exec perl -pi -e 's/\r$//' {} +
find "$R" -type d -exec chmod 755 {} +
find "$R/usr" -type f -exec chmod 644 {} +
GITREV=$(git -C "$SRC" describe --always --dirty 2>/dev/null || echo unknown)
echo "$GITREV" > "$R/usr/local/share/klipper-parallel/VERSION"
cat > "$DST/scripts/01-klipper-parallel.sh" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
if [[ -z "${CREATE_FIRMWARE:-}" ]]; then
  echo "Error: This script should be run within the create_firmware.sh environment."
  exit 1
fi
LAVA_UID=1000
LAVA_GID=1000
for f in "$ROOTFS_DIR"/home/lava/klipper/klippy/extras/parallel_*.py \
         "$ROOTFS_DIR"/home/lava/klipper/klippy/extras/background_stepper.py \
         "$ROOTFS_DIR"/home/lava/klipper/scripts/parallel_preload.py \
         "$ROOTFS_DIR"/home/lava/moonraker/moonraker/components/parallel_preload.py; do
  chown "$LAVA_UID:$LAVA_GID" "$f"
done
# Remove stale bytecode so the new modules are always used
find "$ROOTFS_DIR/home/lava/klipper/klippy/extras" -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
echo ">> Klipper Parallel $(cat "$ROOTFS_DIR/usr/local/share/klipper-parallel/VERSION") installed"
SH
chmod 755 "$DST/scripts/01-klipper-parallel.sh"
cat > "$EXT/overlays/mods/$MOD/README.md" <<MD
# Klipper Parallel mod ($MOD)

Generated from https://github.com/supercrossed/u1-klipper-parallel ($GITREV)
by \`scripts/u1/build_extended_mod.sh\`.  Adds no-flush background motion,
lane/toolhead preparation and the G-Code post-processor to the U1 Klipper.

Build: \`./dev.sh make build PROFILE=extended-$MOD\`

Configure: copy /usr/local/share/klipper-parallel/config/parallel into
printer_data/config/extended/klipper/, see the README.md in that folder.

Slicer plan on the printer: create
printer_data/config/extended/moonraker/parallel_preload.cfg once, see
/usr/local/share/klipper-parallel/docs/Parallel_Slicer.md,
"1. Turn on the script".
MD
echo "Klipper Parallel mod written to $EXT/overlays/mods/$MOD ($GITREV)"
