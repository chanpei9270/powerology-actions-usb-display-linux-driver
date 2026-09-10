#!/usr/bin/env python3
"""
Probe for Actions Microelectronics 1de1:f201 USB_DISPLAY panels.

Read-only. Maps each panel's USB interfaces to their hidraw nodes and
reports the endpoint geometry, so we know which pipe carries video.

Descriptor analysis (from lsusb -v):
  if0  HID  EP 0x81 IN int 64B / EP 0x01 OUT int 64B      report ID 1, 4095B  -> control?
  if1  HID  EP 0x82 IN int 64B / EP 0x02 OUT int 3x256B   report ID 2, 12287B -> video?
  if2/3 Audio (speakers)   if4 Mass storage (the driver CD)
"""
import os, glob, sys

VID, PID = "1de1", "f201"
SYSUSB = "/sys/bus/usb/devices"


def rd(p, default=""):
    try:
        with open(p) as f:
            return f.read().strip()
    except OSError:
        return default


def find_panels():
    out = []
    for dev in sorted(glob.glob(f"{SYSUSB}/*")):
        if rd(f"{dev}/idVendor") == VID and rd(f"{dev}/idProduct") == PID:
            out.append(dev)
    return out


def hidraw_for(intf_path):
    nodes = glob.glob(f"{intf_path}/*/hidraw/hidraw*")
    return [os.path.basename(n) for n in nodes]


def report_desc(intf_path):
    for rd_path in glob.glob(f"{intf_path}/*/report_descriptor"):
        try:
            with open(rd_path, "rb") as f:
                return f.read()
        except OSError:
            pass
    return b""


def decode_output_size(desc):
    """Pull the vendor-defined output report size out of the HID descriptor."""
    sizes, i = [], 0
    report_count = report_size = None
    while i < len(desc):
        b = desc[i]
        tag, typ, size = b & 0xFC, (b >> 2) & 0x03, b & 0x03
        n = 4 if size == 3 else size
        data = int.from_bytes(desc[i + 1:i + 1 + n], "little") if n else 0
        if b & 0xFC == 0x94:        # Report Count
            report_count = data
        elif b & 0xFC == 0x74:      # Report Size (bits)
            report_size = data
        elif b & 0xFC == 0x90:      # Output
            if report_count and report_size:
                sizes.append(report_count * report_size // 8)
        i += 1 + n
    return sizes


def main():
    panels = find_panels()
    if not panels:
        print("No 1de1:f201 panels found.")
        print("The dock must be in Win mode with USB-C in the HOST port.")
        return 1

    print(f"Found {len(panels)} panel(s)\n")
    for dev in panels:
        print(f"=== {os.path.basename(dev)}  serial={rd(dev+'/serial')} "
              f"speed={rd(dev+'/speed')}Mb ===")
        for intf in sorted(glob.glob(f"{dev}/{os.path.basename(dev)}:1.*")):
            num = rd(f"{intf}/bInterfaceNumber")
            cls = rd(f"{intf}/bInterfaceClass")
            drv = os.path.basename(os.path.realpath(f"{intf}/driver")) \
                if os.path.exists(f"{intf}/driver") else "-"
            line = f"  if{num} class=0x{cls} driver={drv}"

            eps = []
            for ep in sorted(glob.glob(f"{intf}/ep_*")):
                addr = rd(f"{ep}/bEndpointAddress")
                mx = rd(f"{ep}/wMaxPacketSize")
                typ = rd(f"{ep}/type")
                eps.append(f"{addr}({typ[:3]},{mx})")
            if eps:
                line += "  eps=" + ",".join(eps)

            nodes = hidraw_for(intf)
            if nodes:
                line += "  hidraw=" + ",".join("/dev/" + n for n in nodes)
            print(line)

            desc = report_desc(intf)
            if desc:
                out_sizes = decode_output_size(desc)
                if out_sizes:
                    print(f"       output report payload: {out_sizes} bytes")
                for n in nodes:
                    path = "/dev/" + n
                    ok = os.access(path, os.R_OK | os.W_OK)
                    print(f"       {path}: {'accessible' if ok else 'PERMISSION DENIED (need udev rule)'}")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
