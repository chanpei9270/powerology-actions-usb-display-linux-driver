#!/usr/bin/env python3
"""Patch the panel EDID to advertise a higher refresh rate.

The panel reports V 48-63Hz and a single 1920x1080@60 timing. Because the
link carries H.264 rather than a pixel clock, that ceiling may be a firmware
convention rather than a physical limit -- so this rewrites the range-limit
descriptor and the preferred timing to a CVT reduced-blanking mode.
"""
import struct, sys


def dtd(pclk_khz, ha, hso, hsw, ht, va, vso, vsw, vt, wmm, hmm):
    hb, vb = ht - ha, vt - va
    d = bytearray(18)
    struct.pack_into("<H", d, 0, pclk_khz // 10)
    d[2] = ha & 0xFF
    d[3] = hb & 0xFF
    d[4] = ((ha >> 8) << 4) | (hb >> 8)
    d[5] = va & 0xFF
    d[6] = vb & 0xFF
    d[7] = ((va >> 8) << 4) | (vb >> 8)
    d[8] = hso & 0xFF
    d[9] = hsw & 0xFF
    d[10] = ((vso & 0xF) << 4) | (vsw & 0xF)
    d[11] = (((hso >> 8) & 3) << 6) | (((hsw >> 8) & 3) << 4) | \
            (((vso >> 4) & 3) << 2) | ((vsw >> 4) & 3)
    d[12] = wmm & 0xFF
    d[13] = hmm & 0xFF
    d[14] = ((wmm >> 8) << 4) | (hmm >> 8)
    d[17] = 0x1E                      # digital separate, +h -v
    return bytes(d)


def range_limits(vmin, vmax, hmin, hmax, maxclk_mhz):
    d = bytearray(18)
    d[3] = 0xFD
    d[5], d[6] = vmin, vmax
    d[7], d[8] = hmin, hmax
    d[9] = maxclk_mhz // 10
    d[10] = 0x00
    d[11:18] = b"\x0a" + b"\x20" * 6
    return bytes(d)


def checksum(block):
    b = bytearray(block)
    b[127] = (256 - (sum(b[:127]) % 256)) % 256
    return bytes(b)


def main():
    src, dst, hz = sys.argv[1], sys.argv[2], int(sys.argv[3])
    e = bytearray(open(src, "rb").read())

    # CVT reduced-blanking v1 timings for 1920x1080 at the requested rate
    table = {
        75:  (221750, 1920, 48, 32, 2080, 1080, 3, 5, 1114),
        90:  (266500, 1920, 48, 32, 2080, 1080, 3, 5, 1124),
        100: (296000, 1920, 48, 32, 2080, 1080, 3, 5, 1131),
        120: (285250, 1920, 48, 32, 2080, 1080, 3, 5, 1144),
        144: (342750, 1920, 48, 32, 2080, 1080, 3, 5, 1152),
    }
    if hz not in table:
        sys.exit(f"no timing for {hz}Hz; have {sorted(table)}")
    pclk, ha, hso, hsw, ht, va, vso, vsw, vt = table[hz]

    e[54:72] = dtd(pclk, ha, hso, hsw, ht, va, vso, vsw, vt, 620, 340)
    e[72:90] = range_limits(48, hz + 5, 24, 200, ((pclk // 1000) // 10 + 1) * 10)
    e[0:128] = checksum(e[0:128])
    if len(e) >= 256:
        e[128:256] = checksum(e[128:256])
    open(dst, "wb").write(bytes(e))
    actual = pclk * 1000 / (ht * vt)
    print(f"wrote {dst}: 1920x1080 @ {actual:.1f}Hz, pixel clock {pclk/1000:.2f}MHz")
    print(f"  block0 checksum ok = {sum(e[:128]) % 256 == 0}")
    if len(e) >= 256:
        print(f"  block1 checksum ok = {sum(e[128:256]) % 256 == 0}")


if __name__ == "__main__":
    main()
