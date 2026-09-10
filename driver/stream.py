#!/usr/bin/env python3
"""
Live H.264 streamer for Actions Micro AM8268N panels (1de1:f201).

Captures a region of the X display, encodes to Constrained Baseline H.264,
and streams it to a panel over the HID video channel.

Extended desktop on X11 without evdi: enlarge the root framebuffer beyond
the physical screen, then point each panel at an off-screen region.

    xrandr --fb 5760x1080
    ./stream.py --panel 0 --region 1920x1080+1920+0 &
    ./stream.py --panel 1 --region 1920x1080+3840+0 &

Mirror the built-in screen instead:

    ./stream.py --panel 0 --region 1920x1080+0+0
"""
import argparse, os, re, signal, subprocess, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import protocol as P
from replay import handshake

START = b"\x00\x00\x00\x01"


def split_access_units(stream, out_queue, stop):
    """Split an Annex-B byte stream into access units, delimited by AUD (NAL 9)."""
    buf = b""
    pending = b""
    while not stop.is_set():
        chunk = stream.read(65536)
        if not chunk:
            break
        buf += chunk
        while True:
            # find the next AUD start code after position 0
            idx = buf.find(START + b"\x09", 4)
            if idx < 0:
                break
            au, buf = buf[:idx], buf[idx:]
            if au:
                out_queue.append(pending + au)
                pending = b""
        if len(buf) > 8 << 20:          # runaway guard
            pending, buf = b"", buf[-4:]
    if buf:
        out_queue.append(buf)


def build_ffmpeg(region, fps, encoder, bitrate, display):
    m = re.fullmatch(r"(\d+)x(\d+)\+(\d+)\+(\d+)", region)
    if not m:
        sys.exit(f"bad --region {region!r}; expected WxH+X+Y")
    w, h, x, y = map(int, m.groups())
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "x11grab", "-framerate", str(fps),
        "-video_size", f"{w}x{h}", "-i", f"{display}+{x},{y}",
        "-pix_fmt", "yuv420p",
    ]
    if encoder == "libx264":
        cmd += ["-c:v", "libx264", "-profile:v", "baseline", "-level", "4.2",
                "-preset", "veryfast", "-tune", "zerolatency",
                "-x264-params", "repeat-headers=1:keyint=%d" % (fps * 2)]
    elif encoder == "h264_nvenc":
        cmd += ["-c:v", "h264_nvenc", "-profile:v", "baseline", "-level", "4.2",
                "-preset", "p1", "-tune", "ll", "-g", str(fps * 2)]
    elif encoder == "h264_qsv":
        cmd += ["-c:v", "h264_qsv", "-profile:v", "baseline", "-g", str(fps * 2)]
    cmd += ["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "4M",
            "-bsf:v", "h264_metadata=aud=insert",
            "-f", "h264", "-"]
    return cmd, w, h


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", type=int, default=0)
    ap.add_argument("--control")
    ap.add_argument("--video")
    ap.add_argument("--region", default="1920x1080+0+0")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--encoder", default="libx264",
                    choices=["libx264", "h264_nvenc", "h264_qsv"])
    ap.add_argument("--bitrate", default="30M")
    ap.add_argument("--display", default=os.environ.get("DISPLAY", ":0"))
    args = ap.parse_args()

    if not (args.control and args.video):
        panels = P.find_panels()
        if not panels:
            sys.exit("No panels found. Dock must be in Win mode on the HOST port.")
        if args.panel >= len(panels):
            sys.exit(f"panel {args.panel} not attached ({len(panels)} present)")
        p = panels[args.panel]
        args.control, args.video = p["control"], p["video"]
        print(f"panel {args.panel}: serial={p['serial']} "
              f"control={args.control} video={args.video}")

    ctl = P.ControlChannel(args.control)
    info = handshake(ctl)
    vid = P.VideoChannel(args.video, info["width"], info["height"])

    cmd, w, h = build_ffmpeg(args.region, args.fps, args.encoder,
                             args.bitrate, args.display)
    print("  " + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, bufsize=0)

    queue, stop = [], threading.Event()
    threading.Thread(target=split_access_units,
                     args=(proc.stdout, queue, stop), daemon=True).start()

    sent, t0, last_hb = 0, time.time(), time.time()
    try:
        while True:
            if not queue:
                if proc.poll() is not None:
                    break
                time.sleep(0.002)
                continue
            au = queue.pop(0)
            vid.send_frame(au)
            sent += 1
            now = time.time()
            if now - last_hb > 1.0:
                ctl.notify("heartbeat", {"session-id": info["session-id"]})
                ctl.poll(0.0)
                last_hb = now
            if sent % (args.fps * 5) == 0:
                el = now - t0
                print(f"    {sent} AUs, {sent/el:.1f} fps, backlog {len(queue)}")
    except KeyboardInterrupt:
        print("\n  stopping")
    finally:
        stop.set()
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        ctl.notify("notify-projection-stopped")
        vid.close()
        ctl.close()


if __name__ == "__main__":
    main()
