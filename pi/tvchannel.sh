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
DRM_MODE=""
HWDEC="v4l2m2m-copy"
BARS="$SHARE/colorbars.png"
RETRY=5
if [ -f "$CONF" ]; then
    # strip Windows line endings in case the file was edited on a PC
    # shellcheck source=/dev/null
    . <(tr -d '\r' < "$CONF")
fi
# the channel the remote last left it on (tvremote.py), if any
LAST=/var/lib/tvremote/channel
if [ -z "$STREAM" ] && [ -r "$LAST" ]; then
    n="$(tr -dc '0-9' < "$LAST")"
    [ -n "$n" ] && [ "$n" -ge 1 ] && [ "$n" -le 254 ] && CHANNEL="$n"
fi
if [ -z "$STREAM" ]; then
    if [ -z "$SERVER" ]; then
        echo "tvchannel: set SERVER (or STREAM) in $CONF" >&2
        sleep 30
        exit 1
    fi
    STREAM="http://${SERVER}:$((8000 + CHANNEL))/"
fi
echo "tvchannel: channel ${CHANNEL}, ${STREAM}"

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
amixer -q -c Headphones sset PCM "${VOLUME_DB}dB" unmute 2>/dev/null || true

MODEOPT=()
[ -n "$DRM_MODE" ] && MODEOPT=(--drm-mode="$DRM_MODE")

# dual mono: L+R mixed onto both sides, so either side of the jack carries
# the full audio into the modulator
AUDIOOPT=()
[ "$MONO" = "1" ] && AUDIOOPT=(--af='lavfi=[pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1]')

exec mpv --no-config \
    --vo=gpu --gpu-context=drm --drm-connector=Composite-1 "${MODEOPT[@]}" \
    --hwdec="$HWDEC" \
    --gpu-shader-cache-dir="${CACHE_DIRECTORY:-/tmp}" \
    --deinterlace=no \
    --no-keepaspect \
    --video-sync=display-resample \
    --fs \
    --ao=alsa --audio-device=alsa/plughw:CARD=Headphones,DEV=0 --audio-channels=stereo "${AUDIOOPT[@]}" \
    --osd-level=0 --no-osc --no-input-default-bindings --input-terminal=no \
    --msg-level=all=warn "${NETOPT[@]}" \
    --idle=yes --image-display-duration=inf \
    --input-ipc-server="${RUNTIME_DIRECTORY:-/tmp}/mpv.sock" \
    --script="$SHARE/tvchannel.lua" \
    --script-opts-append=tvchannel-stream="$URL" \
    --script-opts-append=tvchannel-bars="$BARS" \
    --script-opts-append=tvchannel-retry="$RETRY"
