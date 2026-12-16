#!/bin/bash
# Turn a fresh Raspberry Pi OS Lite install into a channel box.
#
#   sudo ./setup.sh CHANNEL SERVER [--readonly]
#   e.g. sudo ./setup.sh 3 10.0.10.5     -> plays http://10.0.10.5:8003/
#
# Run it from the folder holding tvchannel.sh, tvchannel.service and
# tvchannel.conf. Made for a Pi 4B or 3B+ (composite + audio on the AV jack,
# wired Ethernet). Re-running it is safe; it only changes what isn't set yet.
#
# --readonly turns on the overlay filesystem (root becomes read-only, changes
# vanish at reboot), so pulling the power can't corrupt the SD card. Do it
# last, once the box works. The boot partition stays writable, so
# tvchannel.conf can still be edited. To undo: sudo raspi-config nonint do_overlayfs 1
set -euo pipefail

die() { echo "setup: $*" >&2; exit 1; }

[ "$EUID" -eq 0 ] || die "run with sudo"
USAGE="usage: sudo $0 CHANNEL(1-254) SERVER [--readonly]"
CH="${1:-}"
SERVER="${2:-}"
[[ "$CH" =~ ^[0-9]+$ ]] && (( CH >= 1 && CH <= 254 )) || die "$USAGE"
[[ "$SERVER" =~ ^[A-Za-z0-9._-]+$ ]] || die "$USAGE"
READONLY=0
[ "${3:-}" = "--readonly" ] && READONLY=1

HERE="$(cd "$(dirname "$0")" && pwd)"
for f in tvchannel.sh tvchannel.service tvchannel.conf; do
    [ -f "$HERE/$f" ] || die "missing $f next to setup.sh"
done

BOOT=/boot/firmware
[ -d "$BOOT" ] || BOOT=/boot
CFG="$BOOT/config.txt"
CMDLINE="$BOOT/cmdline.txt"
MODEL="$(tr -d '\0' < /proc/device-tree/model)"
echo "setup: $MODEL, channel $CH from $SERVER"

# --- packages -------------------------------------------------------------
apt-get update
apt-get install -y mpv alsa-utils curl

# --- config.txt: composite output and analog audio ---------------------------
[ -f "$CFG.orig" ] || cp "$CFG" "$CFG.orig"

addline() {   # add a line to config.txt (in [all]) unless it's already there
    grep -qxF "$1" "$CFG" || printf '\n[all]\n%s\n' "$1" >> "$CFG"
}

case "$MODEL" in
    *"Pi 3"*|*"Pi 2"*|*"Pi Zero"*)
        : # composite is on by default with the KMS driver on these models
        ;;
    *)
        # Pi 4 (and 5): composite must be switched on in the KMS overlay
        if ! grep -qE '^dtoverlay=vc4-kms-v3d.*composite' "$CFG"; then
            if grep -qE '^dtoverlay=vc4-kms-v3d' "$CFG"; then
                sed -i -E 's/^(dtoverlay=vc4-kms-v3d[^[:space:]#]*)/\1,composite=1/' "$CFG"
            else
                addline "dtoverlay=vc4-kms-v3d,composite=1"
            fi
        fi
        addline "enable_tvout=1"
        case "$MODEL" in
            *"Pi 5"*) echo "setup: WARNING: a Pi 5 has no analog audio; you'll need a USB sound card and to change --audio-device in tvchannel.sh" ;;
        esac
        ;;
esac
grep -qE '^dtparam=audio=on' "$CFG" || addline "dtparam=audio=on"

# --- cmdline.txt: NTSC 480i, no cursor, no console blanking -----------------
[ -f "$CMDLINE.orig" ] || cp "$CMDLINE" "$CMDLINE.orig"
for opt in "video=Composite-1:720x480@60ie" "vc4.tv_norm=NTSC" \
           "vt.global_cursor_default=0" "consoleblank=0"; do
    key="${opt%%=*}"
    if ! grep -qE "(^| )${key}=" "$CMDLINE"; then
        # cmdline.txt must stay one line
        sed -i "1 s|\$| ${opt}|" "$CMDLINE"
    fi
done
# hardly any boot text on the TV before the channel (or its colour bars) starts
grep -qE "(^| )quiet( |$)" "$CMDLINE" || sed -i "1 s|\$| quiet|" "$CMDLINE"
grep -qE "(^| )loglevel=" "$CMDLINE" || sed -i "1 s|\$| loglevel=3|" "$CMDLINE"
grep -qE "(^| )logo.nologo( |$)" "$CMDLINE" || sed -i "1 s|\$| logo.nologo|" "$CMDLINE"

# --- service user and files -------------------------------------------------
if ! id tv >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin tv
fi
for g in video audio render; do
    getent group "$g" >/dev/null && usermod -aG "$g" tv
done

install -m 755 "$HERE/tvchannel.sh" /usr/local/bin/tvchannel.sh
install -d -m 755 /usr/local/share/tvchannel
install -m 644 "$HERE/tvchannel.lua" "$HERE/colorbars.png" /usr/local/share/tvchannel/
install -m 644 "$HERE/tvchannel.service" /etc/systemd/system/tvchannel.service
CONF="$BOOT/tvchannel.conf"
[ -f "$CONF" ] || cp "$HERE/tvchannel.conf" "$CONF"
sed -i -E "s/^CHANNEL=.*/CHANNEL=${CH}/" "$CONF"
if grep -qE '^SERVER=' "$CONF"; then
    sed -i -E "s/^SERVER=.*/SERVER=${SERVER}/" "$CONF"
else
    printf '\nSERVER=%s\n' "$SERVER" >> "$CONF"
fi

# no login prompt on the TV (SSH still works); colour bars cover the screen
# whenever the channel isn't playing
systemctl disable getty@tty1.service >/dev/null 2>&1 || true

systemctl daemon-reload
systemctl enable tvchannel.service

# --- optional read-only root ------------------------------------------------
if [ "$READONLY" -eq 1 ]; then
    raspi-config nonint do_overlayfs 0
    echo "setup: overlay filesystem enabled (takes effect after reboot)"
fi

echo "setup: done. Reboot to start channel $CH (http://$SERVER:$((8000 + CH))/):  sudo reboot"
echo "setup: logs:  journalctl -u tvchannel -f"
