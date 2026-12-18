"""Draw the app icon (web/icon-180.png, web/icon-512.png) with the standard library.

A rounded blue square with a white lens ring and an upward arrow: camera -> cloud.
Run: python3 tools/make_icons.py
"""
import math
import struct
import zlib
from pathlib import Path

BLUE, WHITE = (47, 109, 181), (255, 255, 255)


def pixel(x, y, n):
    u, v = (x + 0.5) / n, (y + 0.5) / n          # 0..1
    r = 0.22                                       # corner radius
    cx, cy = min(max(u, r), 1 - r), min(max(v, r), 1 - r)
    if math.hypot(u - cx, v - cy) > r:
        return None                                # transparent corner
    d = math.hypot(u - 0.5, v - 0.5)
    ring = 0.27 <= d <= 0.33
    # Arrow centred in the ring: head 0.335-0.475, shaft to 0.675 (the head is heavier,
    # so the whole arrow sits a hair below the geometric centre to look centred).
    shaft = abs(u - 0.5) <= 0.045 and 0.455 <= v <= 0.675
    head = 0.335 <= v <= 0.475 and abs(u - 0.5) <= (v - 0.335) * 0.9
    return WHITE if ring or shaft or head else BLUE


def png(n, path):
    rows = b''
    for y in range(n):
        row = b'\0'
        for x in range(n):
            # 3x3 supersampling for smooth edges
            acc, alpha = [0, 0, 0], 0
            for sy in (0.2, 0.5, 0.8):
                for sx in (0.2, 0.5, 0.8):
                    c = pixel(x + sx - 0.5, y + sy - 0.5, n)
                    if c:
                        acc = [a + b for a, b in zip(acc, c)]
                        alpha += 1
            row += bytes([a // alpha for a in acc] + [alpha * 255 // 9]) if alpha else b'\0\0\0\0'
        rows += row

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', n, n, 8, 6, 0, 0, 0))
                     + chunk(b'IDAT', zlib.compress(rows, 9)) + chunk(b'IEND', b''))


if __name__ == '__main__':
    web = Path(__file__).resolve().parent.parent / 'web'
    for n in (180, 512):
        png(n, web / f'icon-{n}.png')
