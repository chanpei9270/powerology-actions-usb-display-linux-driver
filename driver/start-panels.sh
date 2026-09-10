#!/bin/bash
# Drive both USB panels as real extended monitors via evdi.
#
#   ./start-panels.sh            extend (each panel = its own monitor)
#   ./start-panels.sh mirror     screen-scrape mirror, no evdi
#   ./start-panels.sh stop       stop everything
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
export DISPLAY="${DISPLAY:-:0}"
MODE="${1:-extend}"
# Defaults tuned by measurement: NVENC holds ~55 fps on both panels for about
# half the CPU of libx264. For battery, use: ENC=libx264 FPS=30 ./start-panels.sh
ENC="${ENC:-h264_nvenc}"
FPS="${FPS:-60}"


arrange_outputs() {
    # Enable every connected output that has no geometry yet, chaining each
    # to the right of the previous one. Cinnamon leaves hotplugged monitors
    # switched off, so without this evdi never gets a mode.
    local anchor out
    anchor=$(xrandr --query 2>/dev/null | awk '/ connected primary .*[0-9]+x[0-9]+\+/ {print $1; exit}')
    [ -z "$anchor" ] && anchor=$(xrandr --query 2>/dev/null | awk '/ connected .*[0-9]+x[0-9]+\+/ {print $1; exit}')
    mapfile -t pending < <(xrandr --query 2>/dev/null \
        | awk '/ connected/ && $0 !~ /[0-9]+x[0-9]+\+[0-9]+\+[0-9]+/ {print $1}')
    for out in "${pending[@]}"; do
        [ -z "$out" ] && continue
        if xrandr --output "$out" --auto ${anchor:+--right-of "$anchor"} 2>/dev/null; then
            echo "  enabled $out${anchor:+ right of $anchor}"
            anchor="$out"
            sleep 1
        else
            echo "  could not enable $out"
        fi
    done
}

attach_providers() {
    # evdi cards come up as unattached "Sink Output" providers; bind each to
    # the render GPU (the provider advertising Source Offload) or X will never
    # route a CRTC to them.
    local src
    src=$(xrandr --listproviders 2>/dev/null \
          | awk '/Source Offload/ {for(i=1;i<=NF;i++) if($i=="id:") print $(i+1)}' | head -1)
    [ -z "$src" ] && { echo "  no offload-capable provider found"; return 1; }
    xrandr --listproviders 2>/dev/null | grep 'cap: 0x2' | \
    awk '{for(i=1;i<=NF;i++) if($i=="id:") print $(i+1)}' | while read -r sink; do
        xrandr --setprovideroutputsource "$sink" "$src" 2>/dev/null \
            && echo "  attached provider $sink -> $src"
    done
}

case "$MODE" in
  stop)
    pkill -TERM -f 'driver/exten[d].py' 2>/dev/null; sleep 1; pkill -9 -f 'driver/exten[d].py' 2>/dev/null
    pkill -9 -f 'driver/strea[m].py' 2>/dev/null
    sleep 1
    echo "stopped"
    ;;
  mirror)
    pkill -TERM -f 'driver/exten[d].py' 2>/dev/null; sleep 1; pkill -9 -f 'driver/exten[d].py' 2>/dev/null
    pkill -9 -f 'driver/strea[m].py' 2>/dev/null; sleep 2
    for p in 0 1; do
      python3 -u "$DIR/stream.py" --panel "$p" --region 1920x1080+0+0 \
        --fps "$FPS" --encoder "$ENC" >"/tmp/panel$p.log" 2>&1 &
    done
    echo "mirroring built-in screen to both panels"
    ;;
  extend)
    pkill -TERM -f 'driver/exten[d].py' 2>/dev/null; sleep 1; pkill -9 -f 'driver/exten[d].py' 2>/dev/null
    pkill -9 -f 'driver/strea[m].py' 2>/dev/null
    if ! lsmod | grep -q '^evdi'; then
        echo "evdi not loaded; run: sudo modprobe evdi initial_device_count=2"
        exit 1
    fi

    # Drive however many panels are actually attached -- a dock can come up
    # with one panel if the other has failed.
    npanels=$(python3 -c "
import sys; sys.path.insert(0,'$DIR')
import protocol as P; print(len(P.find_panels()))" 2>/dev/null || echo 0)
    if [ "${npanels:-0}" -eq 0 ]; then
        echo "no panels detected"; exit 1
    fi
    echo "detected $npanels panel(s)"
    for p in $(seq 0 $((npanels - 1))); do
      python3 -u "$DIR/extend.py" --panel "$p" --node "$p" \
        --fps "$FPS" --encoder "$ENC" >"/tmp/panel$p.log" 2>&1 &
    done

    # Wait for the evdi connectors to report themselves, polling rather than
    # sleeping a fixed amount.
    for _ in $(seq 1 60); do
        conn=$(for d in /sys/devices/platform/evdi.*/drm/card*/card*/status; do
                 [ -f "$d" ] && cat "$d"; done 2>/dev/null | grep -c '^connected$')
        [ "${conn:-0}" -ge "$npanels" ] && break
        sleep 0.25
    done

    # Attach evdi sinks only if X cannot already see them. Re-attaching forces
    # a full screen reconfiguration, which blanks the desktop for a second.
    if ! xrandr --query 2>/dev/null | grep -qE '^DVI-I-.* connected'; then
        src=$(xrandr --listproviders 2>/dev/null \
              | awk '/Source Offload/{for(i=1;i<=NF;i++) if($i=="id:") print $(i+1)}' | head -1)
        if [ -n "$src" ]; then
            args=()
            while read -r sink; do
                [ -n "$sink" ] && args+=(--setprovideroutputsource "$sink" "$src")
            done < <(xrandr --listproviders 2>/dev/null | grep 'cap: 0x2' \
                     | awk '{for(i=1;i<=NF;i++) if($i=="id:") print $(i+1)}')
            [ ${#args[@]} -gt 0 ] && xrandr "${args[@]}" 2>/dev/null
        fi
        for _ in $(seq 1 20); do
            xrandr --query 2>/dev/null | grep -qE '^DVI-I-.* connected' && break
            sleep 0.25
        done
    fi

    # Position only the outputs that lack geometry. X usually restores the
    # previous layout by itself, in which case this is a no-op and we skip
    # the modeset entirely.
    mapfile -t pending < <(xrandr --query 2>/dev/null \
        | awk '/ connected/ && $0 !~ /[0-9]+x[0-9]+\+[0-9]+\+[0-9]+/ {print $1}')
    if [ "${#pending[@]}" -gt 0 ]; then
        anchor=$(xrandr --query 2>/dev/null \
            | awk '/ connected primary .*[0-9]+x[0-9]+\+/ {print $1; exit}')
        [ -z "$anchor" ] && anchor=$(xrandr --query 2>/dev/null \
            | awk '/ connected .*[0-9]+x[0-9]+\+/ {print $1; exit}')
        args=(); prev="$anchor"
        for out in "${pending[@]}"; do
            args+=(--output "$out" --auto)
            [ -n "$prev" ] && args+=(--right-of "$prev")
            prev="$out"
        done
        xrandr "${args[@]}" 2>/dev/null && echo "  positioned: ${pending[*]}"
    fi

    echo
    xrandr --query 2>/dev/null | grep -E ' connected' | sed 's/^/  /'
    echo "logs: /tmp/panel0.log /tmp/panel1.log"
    ;;
  watch)
    # Supervise: start streams when the dock appears, stop when it goes away.
    echo "watching for panels (Ctrl-C to stop)"
    running=0
    trap '"$0" stop >/dev/null 2>&1; exit 0' INT TERM
    while true; do
        n=$(ls /sys/bus/usb/devices/*/idVendor 2>/dev/null \
            | xargs -r grep -l '^1de1$' 2>/dev/null | wc -l)
        alive=$(pgrep -f 'driver/exten[d].py' | wc -l)
        if [ "$n" -ge 1 ] && [ "$alive" -eq 0 ]; then
            echo "$(date '+%H:%M:%S') panels present, starting"
            "$0" extend >/dev/null 2>&1 || true
            running=1
        elif [ "$n" -eq 0 ] && [ "$running" -eq 1 ]; then
            echo "$(date '+%H:%M:%S') panels gone, stopping"
            "$0" stop >/dev/null 2>&1 || true
            running=0
        fi
        sleep 3
    done
    ;;
  *) echo "usage: $0 [extend|mirror|stop|watch]"; exit 1 ;;
esac
