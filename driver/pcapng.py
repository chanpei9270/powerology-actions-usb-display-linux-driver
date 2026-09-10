"""Minimal pcapng + USBPcap reader. No external deps."""
import struct

SHB, IDB, EPB, SPB = 0x0A0D0D0A, 1, 6, 3
XFER = {0: "isoc", 1: "intr", 2: "ctrl", 3: "bulk"}


class Pkt:
    __slots__ = ("ts", "irp", "status", "func", "info", "bus", "dev",
                 "ep", "xfer", "dlen", "data", "stage")

    @property
    def dir_in(self):          # endpoint bit7, or PDO->FDO info bit
        return bool(self.ep & 0x80) or bool(self.info & 1)

    @property
    def epnum(self):
        return self.ep & 0x7F

    def __repr__(self):
        d = "IN " if self.dir_in else "OUT"
        return (f"[{self.ts:.6f}] dev={self.dev} ep=0x{self.ep:02x} {d} "
                f"{XFER.get(self.xfer,'?')} len={self.dlen}")


def _blocks(buf):
    off, endian = 0, "<"
    n = len(buf)
    while off + 12 <= n:
        btype = struct.unpack_from(endian + "I", buf, off)[0]
        blen = struct.unpack_from(endian + "I", buf, off + 4)[0]
        if btype == SHB:
            magic = struct.unpack_from("<I", buf, off + 8)[0]
            endian = "<" if magic == 0x1A2B3C4D else ">"
            blen = struct.unpack_from(endian + "I", buf, off + 4)[0]
        if blen < 12 or off + blen > n:
            break
        yield btype, buf[off + 8: off + blen - 4], endian
        off += blen


def parse(path, limit=None):
    with open(path, "rb") as f:
        buf = f.read()
    tsres = 6
    out = []
    for btype, body, en in _blocks(buf):
        if btype == IDB:
            # link type + snaplen + options; look for if_tsresol (code 9)
            o = 8
            while o + 4 <= len(body):
                code, olen = struct.unpack_from(en + "HH", body, o)
                if code == 0:
                    break
                if code == 9 and olen >= 1:
                    tsres = body[o + 4]
                o += 4 + ((olen + 3) & ~3)
        elif btype == EPB:
            iface, tsh, tsl, cap, orig = struct.unpack_from(en + "IIIII", body, 0)
            raw = body[20:20 + cap]
            ts = ((tsh << 32) | tsl) / (10 ** tsres)
            p = _usbpcap(raw, ts)
            if p:
                out.append(p)
                if limit and len(out) >= limit:
                    return out
    return out


def _usbpcap(raw, ts):
    if len(raw) < 27:
        return None
    hlen = struct.unpack_from("<H", raw, 0)[0]
    if hlen < 27 or hlen > len(raw):
        return None
    p = Pkt()
    p.ts = ts
    (p.irp, p.status, p.func, p.info, p.bus, p.dev,
     p.ep, p.xfer, p.dlen) = struct.unpack_from("<QIHBHHBBI", raw, 2)
    p.stage = raw[27] if hlen >= 28 else None
    p.data = raw[hlen:hlen + p.dlen]
    return p
