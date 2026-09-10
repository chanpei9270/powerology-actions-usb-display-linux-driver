#!/usr/bin/env python3
"""Extract H.264 access units (with original frame boundaries) from a capture.

Output container: repeated [BE32 length][payload].
"""
import pcapng, struct, sys

def extract(pcap, dev, out):
    pk = pcapng.parse(pcap)
    reports = [p for p in pk
               if p.dev == dev and p.epnum == 2 and not p.dir_in and p.dlen == 4096]
    frames, cur, need = [], None, 0
    for p in reports:
        d = p.data
        ln = struct.unpack_from(">I", d, 1)[0]
        if ln:
            if cur is not None:
                frames.append(bytes(cur))
            cur, need = bytearray(), ln
        if cur is None:
            continue
        take = min(need, 4080)
        cur += d[16:16 + take]
        need -= take
    if cur:
        frames.append(bytes(cur))
    with open(out, "wb") as f:
        for fr in frames:
            f.write(struct.pack(">I", len(fr)) + fr)
    return frames

def load(path):
    out = []
    with open(path, "rb") as f:
        while True:
            hdr = f.read(4)
            if len(hdr) < 4:
                break
            n = struct.unpack(">I", hdr)[0]
            out.append(f.read(n))
    return out

if __name__ == "__main__":
    pcap, dev, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    fr = extract(pcap, dev, out)
    sizes = [len(x) for x in fr]
    print(f"{len(fr)} frames -> {out}")
    print(f"  min={min(sizes)} max={max(sizes)} mean={sum(sizes)//len(sizes)}")
