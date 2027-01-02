#!/bin/bash
# Play this Pi's channel on the composite output. Started by tvchannel.service.
set -u

CONF=/boot/firmware/tvchannel.conf
[ -f "$CONF" ] || CONF=/boot/tvchannel.conf
SHARE=/usr/local/share/tvchannel

SERVER=""
CHANNEL=1
STREAM=""
VOLUME_DB=0
MONO=1
AUDIO=jack
DRM_MODE=""
HWDEC="v4l2m2m-copy"
BARS="$SHARE/colorbars.png"
RETRY=5
RECONNECT="00:00"     # daily reconnect (local time, see TIMEZONE), or off
TIMEZONE=""           # e.g. America/New_York; empty: the system's
if [ -f "$CONF" ]; then
    # strip Windows line endings in case the file was edited on a PC
    # shellcheck source=/dev/null
    . <(tr -d '\r' < "$CONF")
fi

# --- audio output -------------------------------------------------------------
# AUDIO in tvchannel.conf: jack (the 3.5 mm jack, default), hdmi, usb (the
# first USB sound card; usb2 the second), an ALSA card name (see --list-audio),
# or a whole mpv device like alsa/plughw:CARD=Device,DEV=0.
cardids() {           # "index id" for each sound card
    sed -n 's/^ *\([0-9]\+\) \[\([^ ]*\) *\].*/\1 \2/p' /proc/asound/cards 2>/dev/null
}
listaudio() {
    echo "Sound cards (use the name with AUDIO=, or jack / hdmi / usb):"
    while read -r idx id; do
        kind="internal"
        [ -e "/proc/asound/card$idx/usbid" ] && kind="USB"
        case "${id,,}" in *hdmi*) kind="HDMI" ;; headphones) kind="3.5 mm jack" ;; esac
        printf '  %-14s %s\n' "$id" "$kind"
    done < <(cardids)
    echo "Now: AUDIO=${AUDIO:-jack}"
}
if [ "${1:-}" = "--list-audio" ]; then
    listaudio
    exit 0
fi
audiocard() {         # the ALSA card name for AUDIO, or nothing
    local want="${AUDIO:-jack}" n=0 idx id
    case "${want,,}" in
        jack|analog|headphones|"") echo "Headphones"; return ;;
        hdmi|hdmi0|hdmi1)
            local k=0 nth=0; [ "${want,,}" = "hdmi1" ] && nth=1
            while read -r idx id; do
                case "${id,,}" in *hdmi*) [ "$k" -eq "$nth" ] && { echo "$id"; return; }; k=$((k + 1)) ;; esac
            done < <(cardids)
            return ;;
        usb|usb[0-9])
            local nth="${want#usb}"; nth="${nth:-1}"
            while read -r idx id; do
                if [ -e "/proc/asound/card$idx/usbid" ]; then
                    n=$((n + 1)); [ "$n" -eq "$nth" ] && { echo "$id"; return; }
                fi
            done < <(cardids)
            return ;;
        *)    # a card by its name, if there is one
            while read -r idx id; do
                [ "${id,,}" = "${want,,}" ] && { echo "$id"; return; }
            done < <(cardids)
            return ;;
    esac
}
if [[ "$AUDIO" == */* ]]; then
    AUDIODEV="$AUDIO"; AUDIOCARD=""          # a whole mpv device given
else
    AUDIOCARD="$(audiocard)"
    if [ -z "$AUDIOCARD" ]; then
        echo "tvchannel: no sound card for AUDIO=$AUDIO; using the 3.5 mm jack ($(cardids | awk '{print $2}' | tr '\n' ' '))" >&2
        AUDIOCARD="Headphones"
    fi
    AUDIODEV="alsa/plughw:CARD=${AUDIOCARD},DEV=0"
fi
# the channel the remote last left it on (tvremote.py), if any
LAST=/var/lib/tvremote/channel
if [ -z "$STREAM" ] && [ -r "$LAST" ]; then
    n="$(tr -dc '0-9' < "$LAST")"
    [ -n "$n" ] && [ "$n" -ge 1 ] && [ "$n" -le 254 ] && CHANNEL="$n"
fi
MAPVAR="CH_${CHANNEL}"
if [ -z "$STREAM" ] && [ -n "${!MAPVAR:-}" ]; then
    STREAM="${!MAPVAR}"                   # this channel has an address of its own
fi
if [ -z "$STREAM" ] && [ -n "${STREAM_URL:-}" ]; then
    # through a reverse proxy: the address pattern with the number in it, plus
    # its login if one is set (tvremote.py builds the same addresses)
    STREAM="$(STREAM_URL="$STREAM_URL" STREAM_USER="${STREAM_USER:-}" STREAM_PASS="${STREAM_PASS:-}" \
        python3 -c 'import os, sys
from urllib.parse import quote
p, n = os.environ["STREAM_URL"], int(sys.argv[1])
try:
    url = p % n
except (TypeError, ValueError):
    url = p.replace("{n}", str(n))
u = os.environ["STREAM_USER"]
if u and url.startswith(("http://", "https://")) and "@" not in url.split("/")[2]:
    s, r = url.split("://", 1)
    url = s + "://" + quote(u, safe="") + ":" + quote(os.environ["STREAM_PASS"], safe="") + "@" + r
print(url)' "$CHANNEL")"
fi
if [ -z "$STREAM" ]; then
    if [ -z "$SERVER" ]; then
        echo "tvchannel: set SERVER (or STREAM_URL, or STREAM) in $CONF" >&2
        sleep 30
        exit 1
    fi
    STREAM="http://${SERVER}:$((8000 + CHANNEL))/"
fi
echo "tvchannel: channel ${CHANNEL}, $(printf '%s' "$STREAM" | sed -E 's#//[^/@]*@#//#')"   # (no password in the log)

# mpv keeps running: if nothing arrives for 10 s, or the server can't be
# reached, tvchannel.lua puts up colour bars and switches back to the channel
# as soon as the server is sending again (checked every RETRY seconds).
NETOPT=()
case "$STREAM" in
    udp://*\?*) URL="${STREAM}&timeout=10000000" ;;
    udp://*)    URL="${STREAM}?timeout=10000000" ;;
    *)          URL="$STREAM"; NETOPT=(--network-timeout=10) ;;
esac

# fixed analog level, so the RF modulator's audio deviation stays consistent
# (on whichever volume control the card has; HDMI has none)
if [ -n "$AUDIOCARD" ]; then
    for ctl in PCM Speaker Headphone Master; do
        amixer -q -c "$AUDIOCARD" sset "$ctl" "${VOLUME_DB}dB" unmute 2>/dev/null && break
    done
fi

MODEOPT=()
[ -n "$DRM_MODE" ] && MODEOPT=(--drm-mode="$DRM_MODE")

# dual mono: L+R mixed onto both sides, so either side of the jack carries
# the full audio into the modulator
AUDIOOPT=()
[ "$MONO" = "1" ] && AUDIOOPT=(--af='lavfi=[pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1]')

# the daily reconnect's time is the box's local time: TIMEZONE sets it
# without changing the system's clock settings (the SD card may be read-only)
[ -n "$TIMEZONE" ] && export TZ="$TIMEZONE"

exec mpv --no-config \
    --vo=gpu --gpu-context=drm --drm-connector=Composite-1 "${MODEOPT[@]}" \
    --hwdec="$HWDEC" \
    --gpu-shader-cache-dir="${CACHE_DIRECTORY:-/tmp}" \
    --deinterlace=no \
    --no-keepaspect \
    --video-sync=display-resample \
    --fs \
    --ao=alsa --audio-device="$AUDIODEV" --audio-channels=stereo "${AUDIOOPT[@]}" \
    --osd-level=0 --no-osc --no-input-default-bindings --input-terminal=no \
    --msg-level=all=warn "${NETOPT[@]}" \
    --idle=yes --force-window=yes --image-display-duration=inf \
    --input-ipc-server="${RUNTIME_DIRECTORY:-/tmp}/mpv.sock" \
    --script="$SHARE/tvchannel.lua" \
    --script-opts-append=tvchannel-stream="$URL" \
    --script-opts-append=tvchannel-bars="$BARS" \
    --script-opts-append=tvchannel-retry="$RETRY" \
    --script-opts-append=tvchannel-reconnect="$RECONNECT"
