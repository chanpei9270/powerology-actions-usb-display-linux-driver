#!/usr/bin/env python3
"""Use a 1de1:f201 USB display dock as an extended monitor on GNOME Wayland.

Mutter creates a virtual monitor, cursor_capture reads its pixels and draws the
pointer, GStreamer encodes H.264 and the dock gets it over HID. No kernel module, no root.
The monitor disappears when this program exits. Stop it with Ctrl-C.
"""
import argparse, os, signal, subprocess, sys, threading, time

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
gi.require_version("GLibUnix", "2.0")
from gi.repository import Gio, GLib, GLibUnix, Gst, GstApp  # noqa: F401

HERE = os.path.dirname(os.path.abspath(__file__))
CAPTURE = os.path.join(HERE, "cursor_capture")
sys.path.insert(0, os.path.join(HERE, "driver"))
import protocol as P

BUS = "org.gnome.Mutter.ScreenCast"
PATH = "/org/gnome/Mutter/ScreenCast"
DISPLAY = "org.gnome.Mutter.DisplayConfig"
CURSOR_METADATA = 2     # pointer position arrives separately from the picture
SILENCE_LIMIT = 10      # seconds; the dock normally answers every heartbeat


def connect(path, attempts=8):
    """Open the control channel and wait for the dock's first message.

    After sitting idle the dock ignores the first connection completely, and
    answers once the device node has been closed and opened again.
    """
    for _ in range(attempts):
        ctl = P.ControlChannel(path)
        try:
            for _ in range(2):
                ctl.notify("heartbeat", {"session-id": "100000"})
                end = time.time() + 1
                while time.time() < end:
                    msgs = ctl.poll(0.1)
                    if msgs:
                        return ctl, msgs
        except BaseException:
            ctl.close()
            raise
        ctl.close()
        time.sleep(0.3)
    raise RuntimeError("the dock did not answer; try replugging it")


def handshake(ctl, first_msgs, size):
    """Tell the dock an app is connected and start projection."""
    state = {"session": "100000", "w": size[0], "h": size[1]}
    allowed = False

    def handle(msgs):
        nonlocal allowed
        for msg in msgs:
            p = msg.get("params")
            p = p if isinstance(p, dict) else {}
            if msg.get("method") == "heartbeat":
                state["session"] = p.get("session-id") or state["session"]
            elif isinstance(msg.get("result"), dict):
                print("dock accepted:", msg["result"])
            elif msg.get("result") == "isAllowed":
                allowed = True

    handle(first_msgs)
    handle(ctl.poll(0.3))
    ctl.request("app-launched", {
        "platform": "windows", "platform-machine-name": "PC",
        "product-type": "QuattroTx CT10",
        "res-width": state["w"], "res-height": state["h"]})
    handle(ctl.poll(0.5))
    ctl.notify("common.data_passthrough", {"id": 103, "size": 1, "data": "AQ=="})
    for _ in range(2):
        ctl.request("notify-projection-started")
        end = time.time() + 1
        while not allowed and time.time() < end:
            handle(ctl.poll(0.1))
        if allowed:
            break
        ctl.notify("heartbeat", {"session-id": state["session"]})
    if not allowed:
        return None
    print(f"sending {state['w']}x{state['h']}")
    return state


def open_session(path, size):
    """Connect and handshake, starting over if the dock goes quiet midway."""
    for _ in range(4):
        ctl, first = connect(path)
        try:
            state = handshake(ctl, first, size)
        except BaseException:
            ctl.close()
            raise
        if state:
            return ctl, state
        print("dock went quiet, reconnecting")
        ctl.close()
        time.sleep(0.3)
    raise RuntimeError("the dock did not accept projection; try replugging it")


def display_call(bus, method, params=None):
    return bus.call_sync(DISPLAY, "/" + DISPLAY.replace(".", "/"), DISPLAY, method, params,
                         None, Gio.DBusCallFlags.NONE, 10000, None).unpack()


def connectors(bus):
    return {m[0][0] for m in display_call(bus, "GetCurrentState")[1]}


def place_left(bus, known):
    """Move the newly added virtual monitor left of all others.

    Returns False while GNOME has not enabled it yet. The change is temporary
    (method 1), so the user's saved display settings stay as they are.
    """
    serial, monitors, logical, props = display_call(bus, "GetCurrentState")
    info = {m[0][0]: m for m in monitors}
    ours = [l for l in logical if any(spec[0] not in known and spec[0].startswith("Meta-")
                                      for spec in l[5])]
    others = [l for l in logical if l not in ours]
    if len(ours) != 1:
        return False
    if not others:
        return True

    def current_mode(connector):
        return next(m for m in info[connector][1] if m[6].get("is-current"))

    _, _, scale, transform, _, specs, _ = ours[0]
    mode = current_mode(specs[0][0])
    width = mode[2] if transform % 2 else mode[1]
    if props.get("layout-mode", 1) == 1:        # logical, not physical, pixels
        width = round(width / scale)
    leftmost = min(others, key=lambda l: l[0])
    pos = [(l, l[0] - leftmost[0] + width, l[1]) for l in others]
    pos.append((ours[0], 0, leftmost[1]))
    config = []
    for (_, _, scale, transform, primary, specs, _), x, y in pos:
        mons = []
        for spec in specs:
            extra = {k: GLib.Variant("u", info[spec[0]][2][k])
                     for k in ("color-mode", "rgb-range") if k in info[spec[0]][2]}
            mons.append((spec[0], current_mode(spec[0])[0], extra))
        config.append((x, y, scale, transform, primary, mons))
    options = {}
    if props.get("supports-changing-layout-mode") and "layout-mode" in props:
        options["layout-mode"] = GLib.Variant("u", props["layout-mode"])
    display_call(bus, "ApplyMonitorsConfig", GLib.Variant(
        "(uua(iiduba(ssa{sv}))a{sv})", (serial, 1, config, options)))
    return True


def pipeline_text(fd, w, h, args):
    if args.encoder == "va":
        enc = ("vapostproc ! video/x-raw(memory:VAMemory),format=NV12 ! "
               f"vah264enc name=enc bitrate={args.bitrate} rate-control=cbr aud=true "
               f"b-frames=0 ref-frames=1 key-int-max={args.fps * 2} target-usage=6")
    else:
        enc = ("videoconvert ! video/x-raw,format=I420 ! "
               f"x264enc name=enc bitrate={args.bitrate} speed-preset=ultrafast "
               f"tune=zerolatency aud=true bframes=0 key-int-max={args.fps * 2}")
    # Raw frames may be dropped when USB falls behind; encoded ones may not.
    return (f"fdsrc fd={fd} do-timestamp=true blocksize=1048576 ! "
            f"rawvideoparse format=bgrx width={w} height={h} framerate={args.fps}/1 ! "
            "queue leaky=downstream max-size-buffers=1 max-size-bytes=0 max-size-time=0 ! "
            f"{enc} ! video/x-h264,profile=constrained-baseline ! "
            "h264parse config-interval=-1 ! "
            "video/x-h264,stream-format=byte-stream,alignment=au ! "
            "appsink name=out sync=false max-buffers=2 drop=false")


class Extender:
    def __init__(self, panel, args):
        self.args, self.panel = args, panel
        self.loop = GLib.MainLoop()
        self.stop = threading.Event()
        self.error = None
        self.frames = self.bytes = 0
        self.ctl = self.vid = self.pipe = self.session = self.writer = None
        self.bus = self.capture = None

    def quit(self, error=None):
        self.error = self.error or error
        self.stop.set()
        GLib.idle_add(self.loop.quit)

    def call(self, path, iface, method, params, reply=None):
        return self.bus.call_sync(BUS, path, iface, method, params,
                                  GLib.VariantType(reply) if reply else None,
                                  Gio.DBusCallFlags.NONE, 10000, None)

    def create_monitor(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        if self.args.left:
            self.known, self.place_tries = connectors(self.bus), 0
            GLib.timeout_add(500, self.place)
        self.session = self.call(PATH, BUS, "CreateSession",
                                 GLib.Variant("(a{sv})", ({},)), "(o)").unpack()[0]
        stream = self.call(self.session, BUS + ".Session", "RecordVirtual",
                           GLib.Variant("(a{sv})", ({
                               "cursor-mode": GLib.Variant("u", CURSOR_METADATA),
                               "is-platform": GLib.Variant("b", True)},)),
                           "(o)").unpack()[0]
        self.bus.signal_subscribe(BUS, BUS + ".Stream", "PipeWireStreamAdded", stream,
                                  None, Gio.DBusSignalFlags.NONE, self.on_stream)
        self.bus.signal_subscribe(BUS, BUS + ".Session", "Closed", self.session, None,
                                  Gio.DBusSignalFlags.NONE,
                                  lambda *_: self.quit("GNOME closed the virtual monitor"))
        self.call(self.session, BUS + ".Session", "Start", None)

    def on_stream(self, _c, _s, _p, _i, _n, params):
        try:
            w, h = self.state["w"], self.state["h"]
            self.capture = subprocess.Popen(
                [CAPTURE, str(params.unpack()[0]), str(w), str(h), str(self.args.fps)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
            text = pipeline_text(self.capture.stdout.fileno(), w, h, self.args)
            self.pipe = Gst.parse_launch(text)
            gbus = self.pipe.get_bus()
            gbus.add_signal_watch()
            gbus.connect("message::error", self.on_gst_error)
            gbus.connect("message::eos", lambda *_: self.quit("video stream ended"))
            self.writer = threading.Thread(target=self.write_video, daemon=True)
            self.writer.start()
            self.pipe.set_state(Gst.State.PLAYING)
        except Exception as e:
            self.quit(str(e))

    def place(self):
        """Retry until the monitor is up; a wrong position is not worth stopping for."""
        self.place_tries += 1
        try:
            if place_left(self.bus, self.known):
                print("placed on the left", flush=True)
                return False
        except (GLib.Error, StopIteration) as e:
            if self.place_tries >= 20:
                print(f"could not move the monitor: {e}", flush=True)
        return self.place_tries < 20

    def on_gst_error(self, _bus, msg):
        err, debug = msg.parse_error()
        self.quit(f"{err.message} ({debug})")

    def write_video(self):
        sink = self.pipe.get_by_name("out")
        dump = open(self.args.dump, "wb") if self.args.dump else None
        try:
            while not self.stop.is_set():
                sample = sink.emit("try-pull-sample", Gst.SECOND // 5)
                if sample is None:
                    continue
                buf = sample.get_buffer()
                au = buf.extract_dup(0, buf.get_size())
                self.vid.send_frame(au)
                if dump:
                    dump.write(au)
                self.frames += 1
                self.bytes += len(au)
        except OSError as e:
            self.quit(f"dock disconnected or USB error: {e}")
        finally:
            if dump:
                dump.close()

    def heartbeat(self):
        """Keep the session alive and notice when the dock stops answering."""
        try:
            while msgs := self.ctl.poll(0):
                self.last_reply = time.monotonic()
                for msg in msgs:
                    if msg.get("method") == "heartbeat":
                        self.state["session"] = ((msg.get("params") or {}).get("session-id")
                                                 or self.state["session"])
            if time.monotonic() - self.last_reply > SILENCE_LIMIT:
                self.quit("the dock stopped answering")
                return False
            self.ctl.notify("heartbeat", {"session-id": self.state["session"]})
        except OSError as e:
            self.quit(f"dock disconnected or USB error: {e}")
            return False
        return True

    def stats(self):
        print(f"  {self.frames / 5:.1f} fps, {self.bytes * 8 / 5e6:.1f} Mbit/s", flush=True)
        self.frames = self.bytes = 0
        return True

    def run(self):
        projecting = False
        try:
            self.ctl, self.state = open_session(self.panel["control"], self.args.size)
            projecting = True
            self.last_reply = time.monotonic()
            self.vid = P.VideoChannel(self.panel["video"], self.state["w"], self.state["h"])
            for sig in (signal.SIGINT, signal.SIGTERM):
                GLibUnix.signal_add(GLib.PRIORITY_HIGH, sig, lambda: self.quit() or True)
            GLib.timeout_add(1000, self.heartbeat)
            if self.args.verbose:
                GLib.timeout_add(5000, self.stats)
            if self.args.seconds:
                GLib.timeout_add(int(self.args.seconds * 1000), self.quit)
            self.create_monitor()
            print("extended monitor on; arrange it in Settings > Displays", flush=True)
            self.loop.run()
        except (OSError, RuntimeError, GLib.Error) as e:
            self.error = self.error or str(e)
        finally:
            self.stop.set()
            if self.pipe:
                self.pipe.set_state(Gst.State.NULL)
            if self.writer:
                self.writer.join(6)
            if self.capture:
                self.capture.kill()
                self.capture.wait()
            if self.session:
                try:
                    self.call(self.session, BUS + ".Session", "Stop", None)
                except GLib.Error:
                    pass
            if projecting:
                try:
                    self.ctl.notify("notify-projection-stopped")
                except OSError:
                    pass
            for ch in (self.vid, self.ctl):
                if ch:
                    ch.close()
        if self.error:
            print(f"stopped: {self.error}", file=sys.stderr)
            return 1
        print("stopped")
        return 0


def parse_size(text):
    try:
        w, h = map(int, text.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError("use WIDTHxHEIGHT, e.g. 1280x720")
    if not (640 <= w <= 1920 and 360 <= h <= 1080) or w % 2 or h % 2:
        raise argparse.ArgumentTypeError("use even sizes from 640x360 to 1920x1080")
    return w, h


def wait_for_panel(index):
    """Block until the dock is attached and its device nodes are accessible."""
    print("waiting for the dock", flush=True)
    while True:
        panels = P.find_panels()
        if index < len(panels) and all(os.access(panels[index][k], os.R_OK | os.W_OK)
                                       for k in ("control", "video")):
            return
        time.sleep(2)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--panel", type=int, default=0)
    ap.add_argument("--size", type=parse_size, default="1280x720",
                    help="monitor resolution (default 1280x720, max 1920x1080)")
    ap.add_argument("--fps", type=int, default=60, choices=range(10, 61), metavar="10-60")
    ap.add_argument("--bitrate", type=int, default=18000, help="kbit/s")
    ap.add_argument("--encoder", choices=["va", "x264"], default="va")
    ap.add_argument("--seconds", type=float, help="stop after this long")
    ap.add_argument("--dump", help="also save the H.264 stream here")
    ap.add_argument("-v", "--verbose", action="store_true", help="print fps every 5 s")
    ap.add_argument("--left", action="store_true",
                    help="place it left of the other monitors (GNOME's default is right)")
    ap.add_argument("--wait", action="store_true", help="wait until the dock is attached")
    args = ap.parse_args()
    if not os.access(CAPTURE, os.X_OK):
        sys.exit("cursor_capture is not built; run: make")
    if args.wait:
        wait_for_panel(args.panel)
    panels = P.find_panels()
    if not 0 <= args.panel < len(panels):
        sys.exit(f"panel {args.panel} not found ({len(panels)} attached)")
    Gst.init(None)
    return Extender(panels[args.panel], args).run()


if __name__ == "__main__":
    sys.exit(main())
