#!/usr/bin/env python3
"""Generate the site's pixel art in static/ from the glyphs below.

    python3 scripts/make_pixel_art.py

One look throughout: green (#3f3) blocky glyphs with a dim glow, on a flat
near-black panel with rounded corners. Standard library only, so it runs
anywhere; the output is committed and the server just serves the files.

Writes:
  static/favicon.ico           16x16 and 32x32 (PNG-in-ICO): an "A" on a
                               rounded tile, transparent corners
  static/apple-touch-icon.png  180x180, for iOS home screens: the same, square
                               (iOS rounds the corners itself)
  static/title.svg             the page title on one rounded panel
  static/digit-0.svg ...       the hit counter's digits, glow included but no
  static/digit-9.svg           panel: .odometer in style.css draws that, sized
                               to match the title (see UNITS there)
"""

import os
import struct
import zlib

GREEN = (0x33, 0xFF, 0x33)
GLOW = (0x14, 0x55, 0x14)
PANEL = (0x11, 0x11, 0x11)

TITLE = "ACSM CONVERTER"

# All 8x10, strokes 2 pixels wide.
GLYPHS = {
    "A": """
...##...
..####..
.##..##.
.##..##.
##....##
##....##
########
##....##
##....##
##....##
""",
    "C": """
..####..
.######.
##....##
##......
##......
##......
##......
##....##
.######.
..####..
""",
    "S": """
..####..
.######.
##....##
##......
.#####..
..#####.
......##
##....##
.######.
..####..
""",
    "M": """
##....##
###..###
########
##.##.##
##.##.##
##....##
##....##
##....##
##....##
##....##
""",
    "O": """
..####..
.######.
##....##
##....##
##....##
##....##
##....##
##....##
.######.
..####..
""",
    "N": """
##....##
###...##
####..##
##.##.##
##.##.##
##..####
##...###
##....##
##....##
##....##
""",
    "V": """
##....##
##....##
##....##
##....##
##....##
##....##
.##..##.
.##..##.
..####..
...##...
""",
    "E": """
########
########
##......
##......
######..
######..
##......
##......
########
########
""",
    "R": """
######..
#######.
##....##
##....##
#######.
######..
##..##..
##...##.
##....##
##....##
""",
    "T": """
########
########
...##...
...##...
...##...
...##...
...##...
...##...
...##...
...##...
""",
    "0": """
..####..
.######.
##....##
##....##
##....##
##....##
##....##
##....##
.######.
..####..
""",
    "1": """
...##...
..###...
.####...
...##...
...##...
...##...
...##...
...##...
.######.
.######.
""",
    "2": """
..####..
.######.
##....##
......##
....###.
..###...
.##.....
##......
########
########
""",
    "3": """
..####..
.######.
##....##
......##
...####.
...####.
......##
##....##
.######.
..####..
""",
    "4": """
....###.
...####.
..##.##.
.##..##.
##...##.
########
########
.....##.
.....##.
.....##.
""",
    "5": """
########
########
##......
######..
#######.
......##
......##
##....##
.######.
..####..
""",
    "6": """
..####..
.######.
##....##
##......
######..
#######.
##....##
##....##
.######.
..####..
""",
    "7": """
########
########
......##
.....##.
....##..
...##...
...##...
...##...
...##...
...##...
""",
    "8": """
..####..
.######.
##....##
##....##
.######.
.######.
##....##
##....##
.######.
..####..
""",
    "9": """
..####..
.######.
##....##
##....##
.#######
..######
......##
##....##
.######.
..####..
""",
}
GLYPH_W, GLYPH_H = 8, 10


def glyph_pixels(ch, x=0, y=0, n=1):
    """Lit pixels of a glyph with its top-left at (x, y), at n x n per pixel."""
    rows = GLYPHS[ch].strip("\n").split("\n")
    return {(x + gx * n + dx, y + gy * n + dy)
            for gy, row in enumerate(rows) for gx, c in enumerate(row) if c == "#"
            for dx in range(n) for dy in range(n)}


def glow_ring(lit):
    """Unlit pixels next to a lit one (4-neighbours): the glow, which is one
    pixel wide wherever glyphs are drawn at 2x, i.e. half a glyph pixel."""
    return {(nx, ny) for x, y in lit
            for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1))
            if (nx, ny) not in lit}


# --- Raster icons ----------------------------------------------------------

def rounded_tile(size, radius, lit, glow, opaque=False):
    """size x size RGBA rows: PANEL with rounded corners (antialiased by 4x4
    supersampling; transparent outside), glow and lit pixels on top."""
    def coverage(px, py):
        hits = 0
        for sy in range(4):
            for sx in range(4):
                x, y = px + (sx + 0.5) / 4, py + (sy + 0.5) / 4
                cx = min(max(x, radius), size - radius)
                cy = min(max(y, radius), size - radius)
                hits += (x - cx) ** 2 + (y - cy) ** 2 <= radius ** 2
        return hits / 16

    img = []
    for y in range(size):
        row = []
        for x in range(size):
            color = GREEN if (x, y) in lit else GLOW if (x, y) in glow else PANEL
            alpha = 255 if opaque else round(255 * coverage(x, y))
            row.append(color + (alpha,))
        img.append(row)
    return img


def icon16():
    # No room for a glow at 16px.
    return rounded_tile(16, 3, glyph_pixels("A", 4, 3), set())


def icon32():
    lit = glyph_pixels("A", 8, 6, 2)
    return rounded_tile(32, 6, lit, glow_ring(lit))


def apple_touch_icon():
    """180x180, opaque and square: iOS applies its own rounded mask. The glyph
    at 2x on a 24x24 grid (glow half a glyph pixel wide), scaled 7x."""
    lit = glyph_pixels("A", 4, 2, 2)
    small = rounded_tile(24, 0, lit, glow_ring(lit), opaque=True)
    big = [[px for px in row for _ in range(7)] for row in small for _ in range(7)]
    pad = (180 - len(big)) // 2
    img = [[PANEL + (255,)] * 180 for _ in range(180)]
    for y, row in enumerate(big):
        img[pad + y][pad:pad + len(row)] = row
    return img


def png(img):
    """RGBA rows to a PNG."""
    h, w = len(img), len(img[0])
    raw = b"".join(b"\x00" + bytes(c for px in row for c in px) for row in img)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def ico(images):
    """ICO with PNG entries (supported by every browser that asks for one)."""
    pngs = [png(img) for img in images]
    out = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    for img, data in zip(images, pngs):
        size = len(img)
        out += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32,
                           len(data), offset)
        offset += len(data)
    return out + b"".join(pngs)


# --- SVG -------------------------------------------------------------------
# Units are half glyph pixels, so the glow can be half a pixel wide as on the
# icons: a glyph is 16x20 units.

GAP, SPACE, PAD, RADIUS = 4, 12, 6, 6   # shared with .odometer in style.css


def hexc(c):
    return "#%02x%02x%02x" % c


def path(pixels):
    """Pixels as an SVG path: horizontal runs, one subpath each."""
    out = []
    for y in sorted({y for _, y in pixels}):
        xs = sorted(x for x, yy in pixels if yy == y)
        start = prev = xs[0]
        for x in xs[1:] + [None]:
            if x != prev + 1:
                out.append(f"M{start} {y}h{prev - start + 1}v1h-{prev - start + 1}z")
                start = x
            prev = x
    return "".join(out)


def svg(width, height, lit, panel=""):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
            f'shape-rendering="crispEdges">{panel}'
            f'<path fill="{hexc(GLOW)}" d="{path(glow_ring(lit))}"/>'
            f'<path fill="{hexc(GREEN)}" d="{path(lit)}"/>'
            f'</svg>\n')


def title_svg():
    """TITLE on one flat rounded panel."""
    lit = set()
    x = PAD
    for ch in TITLE:
        if ch == " ":
            x += SPACE - GAP
            continue
        lit |= glyph_pixels(ch, x, PAD, 2)
        x += 2 * GLYPH_W + GAP
    width, height = x - GAP + PAD, 2 * GLYPH_H + 2 * PAD
    panel = (f'<rect fill="{hexc(PANEL)}" width="{width}" height="{height}" '
             f'rx="{RADIUS}" shape-rendering="geometricPrecision"/>')
    return svg(width, height, lit, panel)


def digit_svg(d):
    """One digit, transparent, with a unit of margin all round for the glow:
    18x22 units. Laid side by side GAP - 2 apart, they space like the title."""
    return svg(2 * GLYPH_W + 2, 2 * GLYPH_H + 2, glyph_pixels(d, 1, 1, 2))


if __name__ == "__main__":
    static = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

    def write(name, data):
        with open(os.path.join(static, name), "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())

    write("favicon.ico", ico([icon16(), icon32()]))
    write("apple-touch-icon.png", png(apple_touch_icon()))
    write("title.svg", title_svg())
    for d in "0123456789":
        write(f"digit-{d}.svg", digit_svg(d))
