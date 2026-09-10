"""
Wire protocol for Actions Micro AM8268N USB display panels (1de1:f201).

Firmware identifies itself as "am_8268N_ezcast-usb_usbdisplay".

Two HID interfaces per panel, each addressed through its own hidraw node:

  if0 -> report ID 1, control : JSON-RPC 2.0, plain UTF-8
  if1 -> report ID 2, video   : H.264 Annex-B, Constrained Baseline, yuv420p

Every report is REPORT_SIZE bytes, zero padded:

    offset  size  field
    0       1     report ID (1 = control, 2 = video)
    1       4     BE32 payload length; non-zero starts a message/frame,
                  zero marks a continuation report
    5       3     reserved (always zero observed)
    8       4     BE32 width   (video only)
    12      4     BE32 height  (video only)
    16      ...   payload
"""
import json, os, select, struct

REPORT_SIZE = 4096
HEADER_SIZE = 16
PAYLOAD_SIZE = REPORT_SIZE - HEADER_SIZE      # 4080

RID_CONTROL = 1
RID_VIDEO = 2


def build_reports(rid, payload, width=0, height=0):
    """Split a payload into wire-ready fixed-size reports."""
    reports = []
    first = True
    view = memoryview(payload)
    while view or first:
        chunk = view[:PAYLOAD_SIZE]
        view = view[PAYLOAD_SIZE:]
        hdr = bytearray(HEADER_SIZE)
        hdr[0] = rid
        if first:
            struct.pack_into(">I", hdr, 1, len(payload))
            if rid == RID_VIDEO:
                struct.pack_into(">I", hdr, 8, width)
                struct.pack_into(">I", hdr, 12, height)
            first = False
        rep = bytearray(REPORT_SIZE)
        rep[:HEADER_SIZE] = hdr
        rep[HEADER_SIZE:HEADER_SIZE + len(chunk)] = chunk
        reports.append(bytes(rep))
    return reports


def parse_report(buf):
    """Return (report_id, declared_length, width, height, payload)."""
    if len(buf) < HEADER_SIZE:
        return None
    rid = buf[0]
    ln = struct.unpack_from(">I", buf, 1)[0]
    w = struct.unpack_from(">I", buf, 8)[0]
    h = struct.unpack_from(">I", buf, 12)[0]
    return rid, ln, w, h, buf[HEADER_SIZE:]


class ControlChannel:
    """JSON-RPC 2.0 over the control hidraw node."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self._rx = b""
        self._need = 0
        self._id = 0

    def close(self):
        os.close(self.fd)

    def next_id(self):
        self._id += 1
        return self._id

    def send(self, obj):
        raw = json.dumps(obj, separators=(",", ":")).encode()
        for rep in build_reports(RID_CONTROL, raw):
            os.write(self.fd, rep)
        return obj

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        return self.send(msg)

    def request(self, method, params=None):
        msg = {"jsonrpc": "2.0", "id": self.next_id(), "method": method}
        if params is not None:
            msg["params"] = params
        return self.send(msg)

    def poll(self, timeout=0.5):
        """Return a list of decoded JSON objects received from the panel."""
        out = []
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return out
        try:
            buf = os.read(self.fd, REPORT_SIZE * 4)
        except BlockingIOError:
            return out
        for off in range(0, len(buf) - HEADER_SIZE + 1, REPORT_SIZE):
            rep = buf[off:off + REPORT_SIZE]
            parsed = parse_report(rep)
            if not parsed:
                continue
            rid, ln, _, _, payload = parsed
            if rid != RID_CONTROL:
                continue
            if ln:
                self._rx = payload[:ln]
                self._need = ln - len(self._rx)
            else:
                take = min(self._need, len(payload))
                self._rx += payload[:take]
                self._need -= take
            if self._rx and self._need <= 0:
                try:
                    out.append(json.loads(self._rx.decode("utf-8").rstrip("\x00")))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                self._rx = b""
        return out


class VideoChannel:
    """H.264 Annex-B frames over the video hidraw node."""

    def __init__(self, path, width=1920, height=1080):
        self.fd = os.open(path, os.O_RDWR)
        self.width, self.height = width, height

    def close(self):
        os.close(self.fd)

    def send_frame(self, au):
        """Send one access unit (Annex-B, may contain SPS/PPS + slice)."""
        for rep in build_reports(RID_VIDEO, au, self.width, self.height):
            os.write(self.fd, rep)


def find_panels():
    """Locate attached panels. Returns [{serial, control, video}] in bus order."""
    import glob, os
    panels = []
    for dev in sorted(glob.glob("/sys/bus/usb/devices/*")):
        try:
            if open(dev + "/idVendor").read().strip() != "1de1":
                continue
            if open(dev + "/idProduct").read().strip() != "f201":
                continue
            serial = open(dev + "/serial").read().strip()
        except OSError:
            continue
        base = os.path.basename(dev)
        entry = {"serial": serial, "control": None, "video": None}
        for intf in sorted(glob.glob(f"{dev}/{base}:1.*")):
            try:
                num = int(open(intf + "/bInterfaceNumber").read().strip())
            except OSError:
                continue
            nodes = glob.glob(f"{intf}/*/hidraw/hidraw*")
            if not nodes:
                continue
            path = "/dev/" + os.path.basename(nodes[0])
            if num == 0:
                entry["control"] = path
            elif num == 1:
                entry["video"] = path
        if entry["control"] and entry["video"]:
            panels.append(entry)
    return panels
