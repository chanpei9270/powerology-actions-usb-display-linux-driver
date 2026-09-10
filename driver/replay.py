#!/usr/bin/env python3
"""
Replay captured H.264 frames to a physical panel.

First end-to-end test of the decoded protocol: performs the JSON-RPC
handshake, then streams previously captured frames. If the panel lights up
showing the Windows desktop from the capture, protocol and framing are
both correct and only the encoder is left to build.

Usage:
  ./replay.py --control /dev/hidraw5 --video /dev/hidraw6 \
              --frames ~/usbdisplay-analysis/captures/panel9.frames
"""
import argparse, os, socket, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import protocol as P
from extract_frames import load


def handshake(ctl, timeout=8.0):
    """Mirror the sequence the Windows app performs."""
    info = {"session-id": None, "width": 1920, "height": 1080, "device-id": None}
    deadline = time.time() + timeout

    print("  waiting for panel announcement ...")
    while time.time() < deadline:
        for msg in ctl.poll(0.3):
            m = msg.get("method")
            p = msg.get("params") or {}
            if m == "notify-app-accessories-are-ready":
                info["width"] = p.get("res-width", 1920)
                info["height"] = p.get("res-height", 1080)
                info["device-id"] = p.get("fw-device-id")
                print(f"    panel ready: {info['width']}x{info['height']} "
                      f"fw={p.get('fw-version')} id={info['device-id']}")
            elif m == "heartbeat":
                info["session-id"] = p.get("session-id")
                print(f"    heartbeat, session-id={info['session-id']}")
        if info["session-id"] and info["device-id"]:
            break

    if not info["session-id"]:
        print("    no session-id seen; proceeding with a synthetic one")
        info["session-id"] = "100000"

    sid = info["session-id"]
    ctl.notify("heartbeat", {"session-id": sid})
    ctl.request("app-launched", {
        "platform": "windows",
        "platform-machine-name": socket.gethostname()[:15].upper(),
        "product-type": "QuattroTx CT10",
        "res-width": info["width"],
        "res-height": info["height"],
    })
    for msg in ctl.poll(1.0):
        if "result" in msg:
            print(f"    app-launched accepted: {msg['result']}")

    ctl.notify("app_tx_mouse_icon_change", {"cursor_base64_data": ""})
    ctl.notify("common.data_passthrough", {"id": 103, "size": 1, "data": "AQ=="})
    ctl.request("notify-projection-started")
    print("    projection started")
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--control")
    ap.add_argument("--video")
    ap.add_argument("--panel", type=int, default=0,
                    help="which panel when both are attached (0 or 1)")
    ap.add_argument("--frames", required=True)
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--loop", action="store_true")
    args = ap.parse_args()

    if not (args.control and args.video):
        panels = P.find_panels()
        if not panels:
            sys.exit("No 1de1:f201 panels found. "
                     "Connect the dock in Win mode with USB-C in the HOST port.")
        for i, pa in enumerate(panels):
            mark = "*" if i == args.panel else " "
            print(f"  {mark} panel {i}: serial={pa['serial']} "
                  f"control={pa['control']} video={pa['video']}")
        if args.panel >= len(panels):
            sys.exit(f"panel {args.panel} not present")
        args.control = args.control or panels[args.panel]["control"]
        args.video = args.video or panels[args.panel]["video"]

    frames = load(os.path.expanduser(args.frames))
    print(f"loaded {len(frames)} frames")

    ctl = P.ControlChannel(args.control)
    info = handshake(ctl)
    vid = P.VideoChannel(args.video, info["width"], info["height"])

    period = 1.0 / args.fps
    last_hb = time.time()
    sent = 0
    try:
        while True:
            for fr in frames:
                t0 = time.time()
                vid.send_frame(fr)
                sent += 1
                if t0 - last_hb > 1.0:
                    ctl.notify("heartbeat", {"session-id": info["session-id"]})
                    ctl.poll(0.0)
                    last_hb = t0
                if sent % 60 == 0:
                    print(f"    sent {sent} frames")
                dt = period - (time.time() - t0)
                if dt > 0:
                    time.sleep(dt)
            if not args.loop:
                break
    except KeyboardInterrupt:
        print("\n  interrupted")
    finally:
        ctl.notify("notify-projection-stopped")
        vid.close()
        ctl.close()
    print(f"done, {sent} frames sent")


if __name__ == "__main__":
    main()
