#!/usr/bin/env python3
"""Read-only interrogation of the panels. No writes to the device."""
import fcntl, os, select, struct, sys

def _ioc(d, t, nr, sz): return (d << 30) | (sz << 16) | (t << 8) | nr
HIDIOCGRAWINFO = _ioc(2, 0x48, 0x03, 8)
def HIDIOCGRAWNAME(l): return _ioc(2, 0x48, 0x04, l)
def HIDIOCGRAWPHYS(l): return _ioc(2, 0x48, 0x05, l)
def HIDIOCGFEATURE(l): return _ioc(3, 0x48, 0x07, l)

def probe(path):
    print(f"--- {path} ---")
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except OSError as e:
        print(f"    open failed: {e}"); return
    try:
        buf = bytearray(8)
        fcntl.ioctl(fd, HIDIOCGRAWINFO, buf)
        bus, ven, prod = struct.unpack("<Ihh", bytes(buf))
        print(f"    bus=0x{bus:02x} vid={ven & 0xffff:04x} pid={prod & 0xffff:04x}")

        for label, fn in (("name", HIDIOCGRAWNAME), ("phys", HIDIOCGRAWPHYS)):
            b = bytearray(256)
            try:
                fcntl.ioctl(fd, fn(256), b)
                print(f"    {label}: {bytes(b).split(bytes(1))[0].decode(errors='replace')}")
            except OSError as e:
                print(f"    {label}: error {e}")

        # Feature report 0x20 = digitizer Device Configuration (from HID descriptor)
        for rid in (0x20,):
            b = bytearray(8); b[0] = rid
            try:
                n = fcntl.ioctl(fd, HIDIOCGFEATURE(len(b)), b)
                print(f"    feature 0x{rid:02x}: {bytes(b)[:n].hex(' ')}")
            except OSError as e:
                print(f"    feature 0x{rid:02x}: not readable ({e.errno})")

        # Passive listen for unsolicited input reports
        r, _, _ = select.select([fd], [], [], 2.0)
        if r:
            data = os.read(fd, 4096)
            print(f"    INPUT REPORT ({len(data)}B): {data[:48].hex(' ')}")
        else:
            print("    no unsolicited input in 2s (device is idle//quiet)")
    finally:
        os.close(fd)

for p in sys.argv[1:] or ["/dev/hidraw5", "/dev/hidraw6", "/dev/hidraw7", "/dev/hidraw8"]:
    probe(p)
