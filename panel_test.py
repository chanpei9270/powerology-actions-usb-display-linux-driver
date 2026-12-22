#!/usr/bin/env python3
"""Send a moving test pattern to a 1de1:f201 USB display. Needs no evdi.

  ./panel_test.py --selftest   check encoding and packet framing, no device access
  ./panel_test.py --listen     only read what the dock says, send nothing
  ./panel_test.py              handshake, then show the pattern for 15 seconds
"""
import argparse, io, os, select, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "driver"))
import protocol as P
from stream import split_access_units

CLIP_SECONDS = 4


def encode_clip(w, h, fps, bitrate):
    """Encode a looping test clip; returns a list of H.264 access units."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
           "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate={fps}",
           "-t", str(CLIP_SECONDS), "-pix_fmt", "yuv420p",
           "-c:v", "libx264", "-profile:v", "baseline", "-level", "4.2",
           "-preset", "veryfast", "-tune", "zerolatency",
           "-x264-params", f"repeat-headers=1:keyint={fps}",
           "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "1M",
           "-bsf:v", "h264_metadata=aud=insert", "-f", "h264", "-"]
    data = subprocess.run(cmd, stdout=subprocess.PIPE, check=True).stdout
    aus = []
    split_access_units(io.BytesIO(data), aus, threading.Event())
    if b"".join(aus) != data:
        raise RuntimeError("access unit splitting lost data")
    return aus


def selftest(fps, bitrate):
    w, h = 1920, 1080
    aus = encode_clip(w, h, fps, bitrate)
    assert len(aus) == fps * CLIP_SECONDS, f"got {len(aus)} access units"
    rebuilt = []
    for au in aus:
        reports = P.build_reports(P.RID_VIDEO, au, w, h)
        assert all(len(r) == P.REPORT_SIZE for r in reports)
        rid, length, rw, rh, _ = P.parse_report(reports[0])
        assert (rid, length, rw, rh) == (P.RID_VIDEO, len(au), w, h)
        assert all(P.parse_report(r)[1] == 0 for r in reports[1:])
        rebuilt.append(b"".join(P.parse_report(r)[4] for r in reports)[:length])
    assert rebuilt == aus, "packet round trip changed the video"
    raw = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "h264", "-i", "-",
         "-f", "framemd5", "-"], input=b"".join(rebuilt),
        stdout=subprocess.PIPE, check=True).stdout.decode()
    n = sum(1 for l in raw.splitlines() if l and not l.startswith("#"))
    assert n == len(aus), f"decoded {n} of {len(aus)} frames"
    print(f"selftest OK: {n} frames, largest {max(map(len, aus))} bytes, "
          f"mean {sum(map(len, aus)) // n} bytes")


def show(msg):
    text = str(msg)
    print("  <-", text if len(text) < 600 else text[:600] + "...")


def listen(path, seconds):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    got, end = 0, time.time() + seconds
    try:
        while time.time() < end:
            if select.select([fd], [], [], 0.5)[0]:
                buf = os.read(fd, 16384)
                got += 1
                print(f"  <- {len(buf)} bytes, header {buf[:16].hex(' ')}")
                print("    ", buf[16:].rstrip(b"\0")[:500])
    finally:
        os.close(fd)
    print(f"received {got} report(s)")


def run(panel, args):
    ctl = P.ControlChannel(panel["control"])
    vid = None
    session, w, h, replies = "100000", 1920, 1080, 0

    def drain(timeout):
        nonlocal session, w, h, replies
        for msg in ctl.poll(timeout):
            replies += 1
            p = msg.get("params")
            p = p if isinstance(p, dict) else {}
            if msg.get("method") == "heartbeat":
                if p.get("session-id") not in (None, session):
                    session = p["session-id"]
                    show(msg)
                continue
            show(msg)
            if msg.get("method") == "notify-app-accessories-are-ready":
                w, h = p.get("res-width") or w, p.get("res-height") or h

    started = False
    sent = 0
    try:
        print("waiting for the dock to announce itself ...")
        end = time.time() + 5
        while time.time() < end:
            drain(0.3)
        print(f"{replies} message(s) so far; using {w}x{h}, session {session}")
        aus = encode_clip(w, h, args.fps, args.bitrate)

        ctl.notify("heartbeat", {"session-id": session})
        ctl.request("app-launched", {
            "platform": "windows", "platform-machine-name": "PC",
            "product-type": "QuattroTx CT10", "res-width": w, "res-height": h})
        drain(1.0)
        ctl.notify("common.data_passthrough", {"id": 103, "size": 1, "data": "AQ=="})
        ctl.request("notify-projection-started")
        started = True
        drain(0.3)

        vid = P.VideoChannel(panel["video"], w, h)
        print(f"sending test pattern for {args.seconds}s, look at the screen ...")
        t0 = last_hb = time.time()
        while time.time() - t0 < args.seconds:
            vid.send_frame(aus[sent % len(aus)])
            sent += 1
            drain(0)
            now = time.time()
            if now - last_hb >= 1:
                ctl.notify("heartbeat", {"session-id": session})
                last_hb = now
            time.sleep(max(0, t0 + sent / args.fps - now))
        print(f"done: {sent} frames, {sent / (time.time() - t0):.1f} fps, "
              f"{replies} message(s) from the dock")
    except KeyboardInterrupt:
        print("\nstopped")
    except OSError as e:
        sys.exit(f"USB error after {sent} frames: {e}")
    finally:
        if started:
            try:
                ctl.notify("notify-projection-stopped")
            except OSError:
                pass
        if vid:
            vid.close()
        ctl.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--listen", action="store_true")
    ap.add_argument("--panel", type=int, default=0)
    ap.add_argument("--seconds", type=float, default=15)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--bitrate", default="12M")
    args = ap.parse_args()

    if args.selftest:
        return selftest(args.fps, args.bitrate)
    panels = P.find_panels()
    if not 0 <= args.panel < len(panels):
        sys.exit(f"panel {args.panel} not found ({len(panels)} attached)")
    panel = panels[args.panel]
    print(f"panel {args.panel}: control={panel['control']} video={panel['video']}")
    for path in (panel["control"], panel["video"]):
        if not os.access(path, os.R_OK | os.W_OK):
            sys.exit(f"no permission for {path}; install 70-actions-usbdisplay.rules")
    if args.listen:
        return listen(panel["control"], args.seconds)
    run(panel, args)


if __name__ == "__main__":
    main()
