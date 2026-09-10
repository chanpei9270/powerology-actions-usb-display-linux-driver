#!/usr/bin/env python3
"""
True extended display for Actions Micro AM8268N panels.

Creates an evdi virtual monitor carrying the panel's real EDID, so the
desktop sees a genuine 1920x1080 output it can arrange in Display Settings.
Pixels are pulled from evdi, encoded to H.264, and streamed to the panel.

  ./extend.py --panel 0
  ./extend.py --panel 1
"""
import argparse, os, re, signal, subprocess, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import protocol as P
from replay import handshake
from stream import split_access_units
from evdi_display import VirtualDisplay

HERE = os.path.dirname(os.path.abspath(__file__))



def x_connected():
    """Map xrandr output name -> True if it currently has a mode assigned."""
    try:
        r = subprocess.run(["xrandr", "--query"], capture_output=True,
                           text=True, timeout=5)
    except Exception:
        return {}
    out = {}
    for line in r.stdout.splitlines():
        m = re.match(r"^(\S+)\s+connected\s*(primary\s*)?(\d+x\d+\+\d+\+\d+)?", line)
        if m:
            out[m.group(1)] = bool(m.group(3))
    return out


def x_rightmost():
    """Output whose right edge is furthest right, so panels chain sideways
    instead of stacking on the same coordinates."""
    best, best_edge = None, -1
    try:
        r = subprocess.run(["xrandr", "--query"], capture_output=True,
                           text=True, timeout=5)
    except Exception:
        return None
    for line in r.stdout.splitlines():
        m = re.match(r"^(\S+)\s+connected\s*(?:primary\s*)?(\d+)x(\d+)\+(\d+)\+(\d+)", line)
        if m:
            edge = int(m.group(4)) + int(m.group(2))
            if edge > best_edge:
                best, best_edge = m.group(1), edge
    return best


def enable_new_output(before, anchor, timeout=15.0):
    """Find the output that appeared after evdi_connect and switch it on.

    Cinnamon leaves a newly hotplugged monitor disabled, so nothing ever
    assigns evdi a mode unless we do it ourselves.
    """
    end = time.time() + timeout
    while time.time() < end:
        now = x_connected()
        new = [n for n in now if n not in before]
        for name in new:
            if now[name]:
                return name          # already has a mode
            cmd = ["xrandr", "--output", name, "--auto"]
            if anchor:
                cmd += ["--right-of", anchor]
            subprocess.run(cmd, capture_output=True, timeout=10)
            print(f"  enabled output {name}"
                  + (f" right of {anchor}" if anchor else ""))
            return name
        time.sleep(0.5)
    return None


def h264_level(w, h, fps):
    """Pick the lowest H.264 level that can carry this resolution and rate.

    Level 4.2 tops out near 1080p64 on macroblock rate, so anything above
    60 fps must move to 5.1 or the encoder refuses to initialise.
    """
    return "4.2" if fps <= 60 else "5.1"


def encoder_cmd(w, h, fps, encoder, bitrate):
    lvl = h264_level(w, h, fps)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-fflags", "nobuffer", "-flags", "low_delay",
           "-f", "rawvideo", "-pix_fmt", "bgra",
           "-s", f"{w}x{h}", "-framerate", str(fps), "-i", "-",
           "-pix_fmt", "yuv420p"]
    if encoder == "libx264":
        cmd += ["-c:v", "libx264", "-profile:v", "baseline", "-level", lvl,
                "-preset", "ultrafast", "-tune", "zerolatency",
                "-x264-params", f"repeat-headers=1:keyint={fps*2}"]
    elif encoder == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", "-profile:v", "baseline", "-level", lvl,
                "-preset", "p1", "-tune", "ll", "-g", str(fps * 2)]
    elif encoder == "h264_qsv":
        cmd += ["-c:v", "h264_qsv", "-profile:v", "baseline", "-g", str(fps * 2)]
    cmd += ["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "1M",
            "-bsf:v", "h264_metadata=aud=insert", "-f", "h264", "-"]
    return cmd


def _term(_sig, _frm):
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, _term)
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", type=int, default=0)
    ap.add_argument("--right-of", default=None,
                    help="place the new monitor right of this output")
    ap.add_argument("--mode-timeout", type=float, default=90.0)
    ap.add_argument("--node", type=int, default=None,
                    help="evdi node to use (defaults to the panel index)")
    ap.add_argument("--edid", default=os.path.join(HERE, "panel.edid"))
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--encoder", default="libx264",
                    choices=["libx264", "h264_nvenc", "h264_qsv"])
    ap.add_argument("--bitrate", default="18M")
    args = ap.parse_args()

    panels = P.find_panels()
    if not panels:
        sys.exit("No panels found. Dock must be in Win mode on the HOST port.")
    if args.panel >= len(panels):
        sys.exit(f"panel {args.panel} not attached ({len(panels)} present)")
    pinfo = panels[args.panel]
    print(f"panel {args.panel}: serial={pinfo['serial']}")

    edid = open(args.edid, "rb").read()
    before = set(x_connected())
    anchor = args.right_of or x_rightmost()
    print(f"creating virtual display with {len(edid)}-byte EDID ...")
    disp = VirtualDisplay(edid, node=args.node if args.node is not None else args.panel)
    print(f"  evdi node {disp.node} connected; waiting for the desktop "
          f"to assign a mode ...")
    # NB: never call xrandr from this process. Setting a mode on an evdi
    # output blocks in X until the evdi client services the modeset event --
    # which cannot happen while we are blocked in subprocess.run. The launcher
    # arranges outputs externally instead.
    _ = (before, anchor)
    mode = disp.wait_for_mode(timeout=args.mode_timeout)
    if not mode:
        disp.close()
        sys.exit("  no mode assigned. Enable the new display in Display Settings.")
    w, h, bpp, hz = mode
    print(f"  mode: {w}x{h} {bpp}bpp {hz}Hz")
    disp.allocate()

    ctl = P.ControlChannel(pinfo["control"])
    info = handshake(ctl)
    vid = P.VideoChannel(pinfo["video"], w, h)

    cmd = encoder_cmd(w, h, args.fps, args.encoder, args.bitrate)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, bufsize=0)

    aus, stop = [], threading.Event()
    threading.Thread(target=split_access_units,
                     args=(proc.stdout, aus, stop), daemon=True).start()

    MAX_QUEUE = 45          # ~1.5s at 30fps; beyond this we are not keeping up

    def pusher():
        sent, last_hb, t0, dropped = 0, time.time(), time.time(), 0
        while not stop.is_set():
            if not aus:
                time.sleep(0.002)
                continue
            # Never let the backlog grow without bound: a stalled or unplugged
            # panel would otherwise queue frames until memory runs out, and
            # every queued frame is latency the user feels. SPS/PPS repeat
            # each keyint, so the decoder resyncs within a couple of seconds.
            if len(aus) > MAX_QUEUE:
                drop = len(aus) - MAX_QUEUE
                del aus[:drop]
                dropped += drop
                if dropped % 200 < drop:
                    print(f"    dropped {dropped} frames (panel not keeping up)")
            try:
                vid.send_frame(aus.pop(0))
            except OSError as e:
                if e.errno in (19, 5, 6, 108):     # ENODEV/EIO/ENXIO/ESHUTDOWN
                    print("  panel disconnected; shutting down cleanly")
                else:
                    print(f"  video write failed: {e}")
                stop.set()
                return
            sent += 1
            now = time.time()
            if now - last_hb > 1.0:
                ctl.notify("heartbeat", {"session-id": info["session-id"]})
                ctl.poll(0.0)
                last_hb = now
            if sent % (args.fps * 5) == 0:
                print(f"    {sent} frames, {sent/(now-t0):.1f} fps, "
                      f"backlog {len(aus)}")

    threading.Thread(target=pusher, daemon=True).start()

    period = 1.0 / args.fps
    # evdi writes pixels in place and only on damage, so the buffer always
    # holds the newest frame; re-sending it on idle avoids the black flicker.
    view = disp.frame_view()
    print("  streaming; arrange the new monitor in Display Settings")
    try:
        while not stop.is_set():
            t = time.time()
            disp.pump(0.0)
            # Do not block waiting for damage: the buffer already holds a
            # valid frame, so a miss just means re-sending it. Waiting here
            # was costing up to 250 ms per iteration.
            disp.grab(timeout=0.004)
            try:
                proc.stdin.write(view)
            except BrokenPipeError:
                break
            dt = period - (time.time() - t)
            if dt > 0:
                time.sleep(dt)
    except KeyboardInterrupt:
        print("\n  stopping")
    finally:
        stop.set()
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        ctl.notify("notify-projection-stopped")
        vid.close()
        ctl.close()
        disp.close()
        print("  closed")


if __name__ == "__main__":
    main()
