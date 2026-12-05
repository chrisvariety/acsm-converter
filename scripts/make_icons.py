#!/usr/bin/env python3
"""Generate the site icons in static/: a white open book on the navy of the
page's buttons (#1a1a2e in style.css).

    pip install Pillow   # dev only; the server never runs this
    python3 scripts/make_icons.py

Writes:
  static/favicon.ico           16, 32 and 48 px (48 is the smallest size
                               Google shows next to search results), rounded
                               tile with transparent corners
  static/apple-touch-icon.png  180 px, square and opaque: iOS rounds it itself

The book is the same path as the open-book mark beside the page title
(templates/base.html), in a 32x32 box. The stroke gets heavier as the icon
gets smaller, so it still reads at 16 px.
"""

import io
import os

from PIL import Image, ImageDraw

NAVY = (0x1A, 0x1A, 0x2E, 255)
WHITE = (255, 255, 255, 255)
SS = 16  # supersampling factor


def bezier(p0, p1, p2, p3, steps=24):
    return [tuple((1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t ** 2 * c + t ** 3 * d
                  for a, b, c, d in zip(p0, p1, p2, p3))
            for t in (i / steps for i in range(steps + 1))]


# M16 10.5 C13.5 8.6 10 8 5.5 8.4 v14.4 c4.5-.4 8 .2 10.5 2.1
#          2.5-1.9 6-2.5 10.5-2.1 V8.4 C22 8 18.5 8.6 16 10.5 z  M16 10.5 v14.4
OUTLINE = (bezier((16, 10.5), (13.5, 8.6), (10, 8), (5.5, 8.4))
           + bezier((5.5, 22.8), (10, 22.4), (13.5, 23), (16, 24.9))
           + bezier((16, 24.9), (18.5, 23), (22, 22.4), (26.5, 22.8))[1:]
           + bezier((26.5, 8.4), (22, 8), (18.5, 8.6), (16, 10.5)))
SPINE = [(16, 10.5), (16, 24.9)]


def icon(size, stroke, radius, opaque=False):
    """The book drawn at SS x size, then downsampled (antialiasing)."""
    big = size * SS
    k = big / 32
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if opaque:
        d.rectangle((0, 0, big, big), fill=NAVY)
    else:
        d.rounded_rectangle((0, 0, big - 1, big - 1), radius=radius * k, fill=NAVY)
    w = stroke * k
    for path, closed in ((OUTLINE, True), (SPINE, False)):
        pts = [(x * k, y * k) for x, y in path]
        if closed:
            pts.append(pts[0])
        d.line(pts, fill=WHITE, width=round(w), joint="curve")
        for x, y in pts:  # round joins and caps
            d.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=WHITE)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    static = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    sizes = {16: 2.2, 32: 1.8, 48: 1.6}
    icons = [icon(size, stroke, radius=7) for size, stroke in sizes.items()]
    icons[-1].save(os.path.join(static, "favicon.ico"), format="ICO",
                   sizes=[(s, s) for s in sizes], append_images=icons[:-1])
    icon(180, 1.4, radius=0, opaque=True).convert("RGB").save(
        os.path.join(static, "apple-touch-icon.png"), optimize=True)
