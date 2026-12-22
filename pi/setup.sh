#!/bin/bash
# Turn a fresh Raspberry Pi OS Lite install into a channel box.
#
#   sudo ./setup.sh CHANNEL SERVER [--readonly] [--no-console | --console] [--ir[=GPIO]] [--display=TYPE]
#   e.g. sudo ./setup.sh 3 10.0.10.5     -> plays http://10.0.10.5:8003/
#
# Run it from the folder holding tvchannel.sh, tvchannel.service and
# tvchannel.conf. Made for a Pi 2B, 3B/3B+, 4B or Zero 2 W (composite + audio
# on the AV jack, or the Zero's TV pad; wired Ethernet or Wi-Fi). A Pi 2 runs
# the 32-bit Raspberry Pi OS; on a slower Pi, HWDEC=v4l2m2m in tvchannel.conf
# saves copying every frame. Re-running it is safe; it only changes what isn't
# set yet.
#
# --readonly turns on the overlay filesystem (root becomes read-only, changes
# vanish at reboot), so pulling the power can't corrupt the SD card. Do it
# last, once the box works. The boot partition stays writable, so
# tvchannel.conf can still be edited. To undo: sudo raspi-config nonint do_overlayfs 1
#
# --no-console keeps the Linux text console off the screen altogether: black
# from power-on until the channel (or its colour bars) starts, no rainbow
# splash. It applies to every output, HDMI too. SSH works as always.
# --console puts the console back (or delete fbcon=map:9 from cmdline.txt on
# the SD card from a PC).
#
# --ir turns on an IR receiver (e.g. a TSOP38238) wired to GPIO 17: OUT to
# pin 11, VCC to pin 1 (3.3 V), GND to pin 6. --ir=GPIO for another pin.
# Then teach it your remote once: sudo tvremote.py --learn
# Keyboards and USB receivers that act as one (FLIRC) work without --ir.
#
# --display=TYPE shows the channel number on a 7-segment display:
#   --display=tm1637          TM1637 4-digit: CLK to GPIO 23 (pin 16), DIO to GPIO 24
#                             (pin 18), VCC to 3.3 V (pin 17), GND (pin 20);
#                             --display=tm1637:CLK,DIO for other GPIOs
#   --display=ht16k33         HT16K33 backpack on I2C: SDA pin 3, SCL pin 5, VCC 3.3 V, GND
#   --display=max7219         MAX7219 8-digit on SPI: DIN pin 19, CLK pin 23, CS pin 24
#                             (CE0), VCC 5 V (pin 2), GND
#   --display=none            no display
# Brightness etc.: DISPLAY_* in tvchannel.conf.
set -euo pipefail

die() { echo "setup: $*" >&2; exit 1; }

[ "$EUID" -eq 0 ] || die "run with sudo"
USAGE="usage: sudo $0 CHANNEL(1-254) SERVER [--readonly] [--no-console | --console] [--ir[=GPIO]] [--display=TYPE]"
CH="${1:-}"
SERVER="${2:-}"
[[ "$CH" =~ ^[0-9]+$ ]] && (( CH >= 1 && CH <= 254 )) || die "$USAGE"
[[ "$SERVER" =~ ^[A-Za-z0-9._-]+$ ]] || die "$USAGE"
READONLY=0
NOCONSOLE=""          # 1: hide the console, 0: show it again, "": leave as it is
IRPIN=""              # GPIO of an IR receiver (--ir)
DISP=""               # 7-segment display (--display): tm1637, ht16k33, max7219, none
DISPPINS=""
for arg in "${@:3}"; do
    case "$arg" in
        --readonly)   READONLY=1 ;;
        --no-console) NOCONSOLE=1 ;;
        --console)    NOCONSOLE=0 ;;
        --ir)         IRPIN=17 ;;
        --display=*)  DISP="${arg#--display=}"
                      if [[ "$DISP" == tm1637:* ]]; then DISPPINS="${DISP#tm1637:}"; DISP=tm1637; fi
                      [[ "$DISP" =~ ^(tm1637|ht16k33|max7219|none)$ ]] || die "--display=tm1637, ht16k33, max7219 or none"
                      [ -z "$DISPPINS" ] || [[ "$DISPPINS" =~ ^[0-9]+,[0-9]+$ ]] || die "--display=tm1637:CLK,DIO, e.g. tm1637:23,24" ;;
        --ir=*)       IRPIN="${arg#--ir=}"
                      [[ "$IRPIN" =~ ^[0-9]+$ ]] && (( IRPIN <= 27 )) || die "--ir=GPIO: a GPIO number, 0-27" ;;
        *)            die "$USAGE" ;;
    esac
done

HERE="$(cd "$(dirname "$0")" && pwd)"
for f in tvchannel.sh tvchannel.service tvchannel.conf tvchannel.lua colorbars.png tvremote.py tvremote.service tvdisplay.py; do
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
apt-get install -y mpv alsa-utils curl python3-evdev ir-keytable python3-lgpio python3-spidev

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
            *"Pi 5"*) echo "setup: WARNING: a Pi 5 has no analog audio: plug in a USB sound card and set AUDIO=usb in tvchannel.conf" ;;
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

# --- --no-console / --console ------------------------------------------------
if [ -n "$IRPIN" ]; then
    if grep -qE '^dtoverlay=gpio-ir' "$CFG"; then
        sed -i -E "s/^dtoverlay=gpio-ir.*/dtoverlay=gpio-ir,gpio_pin=${IRPIN}/" "$CFG"
    else
        addline "dtoverlay=gpio-ir,gpio_pin=${IRPIN}"
    fi
    echo "setup: IR receiver on GPIO ${IRPIN} (from the next boot); then: sudo tvremote.py --learn"
fi

# the display's bus (its tvchannel.conf lines are written further down)
[ "$DISP" = "ht16k33" ] && { grep -qE '^dtparam=i2c_arm=on' "$CFG" || addline "dtparam=i2c_arm=on"; }
[ "$DISP" = "max7219" ] && { grep -qE '^dtparam=spi=on' "$CFG" || addline "dtparam=spi=on"; }

if [ "$NOCONSOLE" = "1" ]; then
    # kernel messages to a console that's never shown, and the text console
    # mapped to a display that doesn't exist, so it never draws on the TV
    if grep -qE "(^| )console=tty[0-9]+( |$)" "$CMDLINE"; then
        sed -i -E "1 s/(^| )console=tty[0-9]+( |$)/\1console=tty3\2/" "$CMDLINE"
    else
        sed -i "1 s|\$| console=tty3|" "$CMDLINE"
    fi
    grep -qE "(^| )fbcon=" "$CMDLINE" || sed -i "1 s|\$| fbcon=map:9|" "$CMDLINE"
    grep -qE '^disable_splash=1' "$CFG" || addline "disable_splash=1"
    echo "setup: console hidden (from the next boot)"
elif [ "$NOCONSOLE" = "0" ]; then
    sed -i -E "1 s/(^| )console=tty3( |$)/\1console=tty1\2/; 1 s/ ?fbcon=map:9//" "$CMDLINE"
    sed -i -E '/^disable_splash=1$/d' "$CFG"
    # drop an [all] heading left with nothing under it at the end of config.txt
    while [ -s "$CFG" ] && { [ "$(tail -n 1 "$CFG")" = "[all]" ] || [ -z "$(tail -n 1 "$CFG")" ]; }; do
        sed -i '$ d' "$CFG"
    done
    echo "setup: console shown again (from the next boot)"
fi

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
install -m 755 "$HERE/tvremote.py" /usr/local/bin/tvremote.py
ln -sf /usr/local/bin/tvremote.py /usr/local/bin/tvtune         # sudo tvtune 12 | up | down
install -m 644 "$HERE/tvdisplay.py" /usr/local/bin/tvdisplay.py
install -m 644 "$HERE/tvremote.service" /etc/systemd/system/tvremote.service
for g in input gpio i2c spi; do
    getent group "$g" >/dev/null && usermod -aG "$g" tv
done
install -m 644 "$HERE/tvchannel.service" /etc/systemd/system/tvchannel.service
CONF="$BOOT/tvchannel.conf"
[ -f "$CONF" ] || cp "$HERE/tvchannel.conf" "$CONF"
sed -i -E "s/^CHANNEL=.*/CHANNEL=${CH}/" "$CONF"
if grep -qE '^SERVER=' "$CONF"; then
    sed -i -E "s/^SERVER=.*/SERVER=${SERVER}/" "$CONF"
else
    printf '\nSERVER=%s\n' "$SERVER" >> "$CONF"
fi

setconf() {   # KEY=VALUE in tvchannel.conf, replacing a set or commented-out line
    if grep -qE "^#?${1}=" "$CONF"; then
        sed -i -E "s|^#?${1}=.*|${1}=${2}|" "$CONF"
    else
        printf '%s=%s\n' "$1" "$2" >> "$CONF"
    fi
}
if [ -n "$DISP" ]; then
    if [ "$DISP" = "none" ]; then
        setconf DISPLAY ""
    else
        setconf DISPLAY "$DISP"
        [ -n "$DISPPINS" ] && setconf DISPLAY_PINS "$DISPPINS"
    fi
    echo "setup: 7-segment display: $DISP (from the next boot)"
fi

# no login prompt on the TV (SSH still works); colour bars cover the screen
# whenever the channel isn't playing
systemctl disable getty@tty1.service >/dev/null 2>&1 || true

systemctl daemon-reload
systemctl enable tvchannel.service tvremote.service

# --- optional read-only root ------------------------------------------------
if [ "$READONLY" -eq 1 ]; then
    raspi-config nonint do_overlayfs 0
    echo "setup: overlay filesystem enabled (takes effect after reboot)"
fi

echo "setup: done. Reboot to start channel $CH (http://$SERVER:$((8000 + CH))/):  sudo reboot"
echo "setup: logs:  journalctl -u tvchannel -f"
