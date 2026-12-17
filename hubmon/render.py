"""Apple-style glassmorphism dashboard renderer for a 320x170 RGB565 panel.

Design notes
------------
* The panel is physically tiny, so legibility beats density: heavy type, large
  tabular numerals and dark card bases instead of thin strokes on light glass.
* Load reads as a *pool*: each card fills with liquid up to its percentage, so
  the level is legible at a glance without reading the number.
* Static chrome (backdrop, dark glass cards) is baked once; each frame redraws
  only what moves.
* Motion is data, never decoration: what moves is the pools, the numerals and
  the load warning ring. Nothing drifts across the backdrop.
* Colour carries meaning: each card's accent shifts with its load, and the
  backdrop is a vertical gradient whose stops the user picks.
* Numbers roll into place like a slot reel when they change (the panel now runs
  at tens of frames per second, so the motion reads properly).
* The chrome comes in two faces, picked from the panel: the default rounded
  glass, and a quartz face -- square-cornered machined cases, screwed to the
  panel, with seven-bar watch numerals. Only the furniture changes; the data
  never does.
"""
from __future__ import annotations

import colorsys
import io
import math
import os
import re
import time
import zlib
from dataclasses import dataclass

import numpy as np
from PIL import (Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter,
                 ImageFont, ImageOps)

from .audio import BANDS, FMAX, FMIN
# The key monitor speaks in virtual-key tokens; the renderer only needs the
# human-readable side of that vocabulary.
from .keys import label as key_label
# The per-glyph reveal timing lives with the overlay's state machine; lyrics has
# no dependency on the renderer, so this import introduces no cycle.
from .lyrics import LYRIC_CHAR, LYRIC_GEOM_SLOW, word_u

W, H = 320, 170

# ---------------------------------------------------------------- palette ----
BG_TOP = (10, 14, 22)
BG_MID = (13, 18, 28)
BG_BOTTOM = (16, 21, 34)
TEXT = (244, 247, 252)
# RGB565 quantisation plus the tiny panel soften thin, low-contrast type, so the
# secondary greys are kept well above the backdrop instead of fading into it.
TEXT_DIM = (190, 199, 214)
TEXT_FAINT = (150, 161, 178)
# type can end up over the liquid fill, so anything in that zone carries a 1px
# dark halo: it keeps the contrast and adds the visual weight the panel needs
TEXT_SHADOW = (8, 11, 18)

ACCENT_CYAN = (56, 189, 248)
ACCENT_VIOLET = (167, 139, 250)
ACCENT_GREEN = (52, 211, 153)
ACCENT_AMBER = (251, 191, 36)
ACCENT_RED = (248, 113, 113)

FONT_DIR = "C:/Windows/Fonts"

# Load-meter motion: the target is re-read at this cadence (a deliberately low
# update rate) and a critically damped spring carries the tip across, which
# reads as one smooth non-linear glide rather than a per-sample jitter.
BAR_PERIOD = 0.35
BAR_OMEGA = 3.4

# "Pool" load meter: a card fills with liquid up to its load percentage. The
# ripple is stepped at a low rate on purpose -- every moved pixel costs USB
# bandwidth, and a slow slosh reads as water just as convincingly as a fast one.
WATER_AMP = 1.7        # px of travelling swell
WATER_BOB = 0.8        # px the whole level rises and settles on a slow beat
WATER_TILT = 2.2       # px the surface tips by at full slosh
WATER_SLOSH = 0.12     # tilt per px/s the level moves
WATER_SETTLE = 0.45    # how quickly the tilt follows the level
WATER_LAM = 74.0       # px per swell
WATER_HZ = 9.0         # ripple steps per second
WATER_STEP = 0.30      # radians advanced per step
WATER_RISE = 1.1       # bob steps per second
CARD_RADIUS = 16

# The quartz face is a machined case, so its metal tones are fixed greys rather
# than anything the user picked: the backdrop tints the dial, not the frame.
# CASE_BEZEL doubles as the inset the pool is clipped to, so the liquid sits in
# the glass and never washes over the bezel.
METAL_HI = (148, 156, 167)
METAL_LO = (28, 32, 38)
SCREW = (170, 178, 189)
DIAL_BASE = (46, 50, 57)   # gunmetal the dial plate sits on
CASE_BEZEL = 4
PLATE_BEZEL = 2
DIAL_DIM = 0.75        # dial plate brightness relative to the backdrop


def _font(names, size):
    for n in names:
        try:
            return ImageFont.truetype(f"{FONT_DIR}/{n}", size)
        except Exception:
            continue
    return ImageFont.load_default()


def F(size, weight="regular"):
    if weight == "bold":
        return _font(["segoeuib.ttf", "seguisb.ttf", "arialbd.ttf"], size)
    if weight == "semibold":
        return _font(["seguisb.ttf", "segoeuib.ttf", "arialbd.ttf"], size)
    return _font(["segoeui.ttf", "arial.ttf"], size)


# Chinese lyrics need a face the latin stack lacks; fall back to the UI font if
# none of these ship, so the overlay still draws (just in a latin face).
_CJK_NAMES = ("msyhbd.ttc", "msyh.ttc", "simhei.ttf")


def _cjk(size):
    for n in _CJK_NAMES:
        try:
            return ImageFont.truetype(f"{FONT_DIR}/{n}", size)
        except Exception:
            continue
    return F(size, "bold")


# The lyric overlay's own faces, each a fallback chain: a decorative name that
# is missing on this machine still lands on a CJK font rather than boxes.
_LYRIC_FACES = {
    "youyuan": ("simyou.ttf", "msyhbd.ttc", "msyh.ttc"),
    "xihei": ("STXIHEI.TTF", "msyhbd.ttc", "msyh.ttc"),
}
LYRIC_SIZE = 21


def _face_for(name, size=LYRIC_SIZE):
    """The lyric font for a config name, walking that face's fallback chain."""
    for n in _LYRIC_FACES.get(name) or ():
        try:
            return ImageFont.truetype(f"{FONT_DIR}/{n}", size)
        except Exception:
            continue
    return _cjk(size)


_RGB = {}           # "#rrggbb" -> (r, g, b); the panel asks for the same few


def hex_rgb(s, fallback):
    got = _RGB.get(s)
    if got is not None:
        return got
    try:
        t = s.lstrip("#")
        got = tuple(int(t[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        got = fallback
    if len(_RGB) > 64:
        _RGB.clear()
    _RGB[s] = got
    return got


def lerp(a, b, t):
    return a + (b - a) * t


def mix(c1, c2, t):
    t = max(0.0, min(1.0, t))
    return tuple(int(round(lerp(c1[i], c2[i], t))) for i in range(3))


def ramp(stops, v):
    """Piecewise-linear colour over [(value, colour), ...] sorted by value."""
    if v <= stops[0][0]:
        return stops[0][1]
    for (v0, c0), (v1, c1) in zip(stops, stops[1:]):
        if v <= v1:
            return mix(c0, c1, (v - v0) / max(1e-6, v1 - v0))
    return stops[-1][1]


TEMPERATURE_STOPS = [(0, ACCENT_GREEN), (55, ACCENT_CYAN), (72, ACCENT_AMBER),
                     (88, ACCENT_RED)]
POWER_STOPS = [(0, ACCENT_GREEN), (70, ACCENT_CYAN), (130, ACCENT_VIOLET),
               (200, ACCENT_AMBER), (270, ACCENT_RED)]


def fit(text, font, maxw):
    """Truncate with an ellipsis so a string never outgrows its column."""
    if font.getlength(text) <= maxw:
        return text
    while text and font.getlength(text + "…") > maxw:
        text = text[:-1]
    return text + "…"


def rate(bps):
    """Compact byte-rate label: 940B, 340K, 12.4M."""
    bps = max(0.0, float(bps))
    if bps >= 1048576.0:
        return f"{bps / 1048576.0:.1f}M"
    if bps >= 1024.0:
        return f"{bps / 1024.0:.0f}K"
    return f"{bps:.0f}B"


def core_label(cores, threads):
    """Compact core/thread label: 6C·12T, 12T, or a dash when unknown."""
    cores, threads = int(cores or 0), int(threads or 0)
    if cores and threads and threads != cores:
        return f"{cores}C·{threads}T"
    if threads:
        return f"{threads}T"
    return "—"


_INK_MID = {}       # (font id, text, band) -> (font, draw origin)


def ink_mid(font, text, top, bot):
    """Draw origin that centres ``text``'s ink box within the band top..bot.

    The top bar is a plate with a bevelled edge, so what matters is where the
    glyph *ink* lands, not where the em box does -- Segoe UI reserves room above
    the digits that the clock does not use, which is what pushed the readout
    onto the frame.
    """
    key = (id(font), text, top, bot)
    hit = _INK_MID.get(key)
    if hit is not None and hit[0] is font:
        return hit[1]
    b = font.getbbox(text or "0")
    y = top + (bot - top - max(1, b[3] - b[1])) / 2.0 - b[1]
    # the font is kept in the entry too, so its id cannot be recycled underneath
    if len(_INK_MID) > 256:
        _INK_MID.clear()
    _INK_MID[key] = (font, y)
    return y


class TextCache:
    """Rendered strings kept as alpha tiles.

    PIL re-renders a glyph mask on every ``text`` call -- about 0.2 ms per
    string here -- and a dashboard frame draws roughly thirty of them. Almost
    every one of those strings only changes at 1-2 Hz (readouts, clock, host,
    units), so the rendered tile is cached and blitted instead. The cache is
    bounded; a stale entry is simply re-rendered.
    """

    def __init__(self, limit=600):
        self._tiles = {}
        self._limit = limit

    def draw(self, img, xy, text, font, fill, stroke_width=0, stroke_fill=None):
        if not text:
            return
        key = (text, id(font), fill, stroke_width, stroke_fill)
        hit = self._tiles.get(key)
        if hit is None:
            pad = 2 + stroke_width
            b = font.getbbox(text, stroke_width=stroke_width)
            w = max(1, int(math.ceil(b[2] - b[0])) + 2 * pad + 2)
            h = max(1, int(math.ceil(b[3] - b[1])) + 2 * pad + 2)
            tile = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            ImageDraw.Draw(tile).text((pad - b[0], pad - b[1]), text,
                                      font=font, fill=fill,
                                      stroke_width=stroke_width,
                                      stroke_fill=stroke_fill)
            hit = (tile, pad - b[0], pad - b[1])
            if len(self._tiles) >= self._limit:
                self._tiles.clear()
            self._tiles[key] = hit
        tile, ox, oy = hit
        # PIL truncates the origin to whole pixels; rounding would shift the
        # clock and the centred rate readout by a pixel
        img.paste(tile, (int(xy[0]) - ox, int(xy[1]) - oy), tile)


# ------------------------------------------------------------ part naming ----
# The panel is 320 px wide, so a full marketing name ("12th Gen Intel(R) Core(TM)
# i5-12400F") cannot be shown; these pull the model out of it instead.
_CPU_PATTERNS = (
    re.compile(r"\bUltra\s+[3579]\s+\d{3}[A-Z]{0,2}\b", re.I),
    re.compile(r"\bRyzen\s+[3579]\s+\d{3,4}[A-Z]{0,3}\b", re.I),
    re.compile(r"\bi[3579][- ]?\d{3,5}[A-Z]{0,3}\b"),
    re.compile(r"\bM[1-4]\s*(?:Pro|Max|Ultra)?\b"),
    re.compile(r"\bXeon\s+[A-Z]?-?\d{4}[A-Z]{0,2}\b", re.I),
)
_GPU_NOISE = ("NVIDIA", "GeForce", "AMD", "Radeon", "Intel(R)", "Intel", "(R)",
              "(TM)", "Corporation", "Graphics", "GPU", "Arc")


def short_cpu(name: str) -> str:
    """Concise CPU model, e.g. '12th Gen ... i5-12400F' -> 'i5-12400F'."""
    if not name:
        return ""
    for rx in _CPU_PATTERNS:
        m = rx.search(name)
        if m:
            return re.sub(r"\s+", " ", m.group(0)).strip()
    s = re.sub(r"\((?:R|TM|C)\)", " ", name, flags=re.I)
    s = re.sub(r"\b(CPU|Processor)\b", " ", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip(" -")


def short_gpu(name: str) -> str:
    """Concise GPU model, e.g. 'NVIDIA GeForce RTX 5060' -> 'RTX 5060'."""
    if not name:
        return ""
    s = name
    for t in _GPU_NOISE:
        s = s.replace(t, " ")
    return re.sub(r"\s+", " ", s).strip(" -")


@dataclass
class Geo:
    x: int
    y: int
    w: int
    h: int

    @property
    def box(self):
        return (self.x, self.y, self.x + self.w, self.y + self.h)


# ------------------------------------------------------------ value visuals ---
class RollText:
    """Slot-reel numeral: on change every *changed* glyph rolls one slot up
    while the others stay pinned, clipped to a band so nothing bleeds onto the
    meter or labels. A brief accent tint rides along with the roll.
    """

    def __init__(self, font, color, accent, speed=3.2):
        self.font = font
        self.color = color
        self.accent = accent
        self.text = ""
        self.prev = ""
        self.t = 1.0
        self.speed = speed
        self.enabled = True
        # the dashboard hands over its tile cache; without one (standalone use)
        # the settled text falls back to a plain draw
        self.cache = None
        self._w = None              # measured once per string, see width()

    def set(self, text):
        text = str(text)
        if text == self.text:
            return
        if len(text) == len(self.text):
            self.prev = self.text
        else:                       # keep digit columns aligned from the right
            n = len(text)
            self.prev = self.text.rjust(n) if len(self.text) < n else self.text[-n:]
        self.text = text
        self._w = None
        self.t = 0.0 if self.enabled else 1.0

    def step(self, dt):
        if self.t < 1.0:
            self.t = min(1.0, self.t + dt * self.speed)

    def width(self):
        # the layout asks for this on every frame, but the string only changes
        # at the refresh rate; measuring it per frame was a text-shaping call
        w = self._w
        if w is None:
            w = self._w = self.font.getlength(self.text)
        return w

    def _ink(self):
        """(ink_top, ink_bottom) of digits, relative to the draw origin.

        Measured from the font instead of guessed from the em size: for Segoe UI
        the glyph ink sits well below the em top and runs a little past the em
        bottom, so an em-based band would shear the numerals.
        """
        m = getattr(self, "_ink_m", None)
        if m is None:
            b = self.font.getbbox("0123456789%")
            m = (b[1], b[3])
            self._ink_m = m
        return m

    def draw(self, img, x, y):
        d = ImageDraw.Draw(img)
        if self.t >= 1.0 or self.prev == self.text:
            if self.cache is not None:
                self.cache.draw(img, (x, y), self.text, self.font, self.color)
            else:
                d.text((x, y), self.text, font=self.font, fill=self.color)
            return

        p = self.t * self.t * (3 - 2 * self.t)      # smoothstep
        col = mix(self.color, self.accent, 0.7 * math.sin(math.pi * self.t))
        ink_top, ink_bot = self._ink()
        band = ink_bot - ink_top     # window == one glyph's ink height ...
        step = band                  # ... and the roll travels exactly that far,
        pad = 5                      # so outgoing and incoming glyphs tile seam-free
        tile_h = band + 2 * pad
        top = int(y + ink_top - pad)
        base = pad - ink_top         # image row -> tile row for a glyph at (x, y)

        cx = float(x)
        for i, ch in enumerate(self.text):
            old = self.prev[i] if i < len(self.prev) else ch
            cw = self.font.getlength(ch)
            if old == ch or not ch.strip() or not old.strip():
                d.text((cx, y), ch, font=self.font, fill=col)
                cx += cw
                continue
            tw = int(math.ceil(max(cw, self.font.getlength(old)))) + 6
            tile = Image.new("RGBA", (tw, tile_h), (0, 0, 0, 0))
            td = ImageDraw.Draw(tile)
            td.text((3, base - p * step), old, font=self.font, fill=col)
            td.text((3, base + (1 - p) * step), ch, font=self.font, fill=col)
            m = Image.new("L", (tw, tile_h), 0)
            ImageDraw.Draw(m).rectangle((0, pad, tw, pad + band), fill=255)
            tile.putalpha(ImageChops.multiply(tile.getchannel("A"), m))
            img.paste(tile, (int(cx) - 3, top), tile)
            cx += cw


# ------------------------------------------------------- quartz numerals -----
def _seg_bars(x, y, w, h, t):
    """The seven bars of one digit, in panel pixels.

    ``w``/``h`` are the cell, ``t`` the bar thickness. Horizontal bars span the
    full cell so they mitre into the verticals; a small gap separates bars that
    meet. The end taper is capped at 22% of a bar's own length, and modestly --
    a vertical bar is only about twice its own thickness long, so a 45-degree
    taper would eat it down to a blob and the digit would stop reading.
    """
    p = t / 2.0
    gap = t * 0.12
    ca, cg, cd = y + p, y + h / 2.0, y + h - p
    xl, xr = x + p, x + w - p
    ya0, ya1 = ca + p + gap, cg - p - gap
    yb0, yb1 = cg + p + gap, cd - p - gap

    def hseg(x0, x1, cy):
        b = min(p, (x1 - x0) * 0.22)
        return ((x0 + b, cy - p), (x1 - b, cy - p), (x1, cy),
                (x1 - b, cy + p), (x0 + b, cy + p), (x0, cy))

    def vseg(cx, y0, y1):
        b = min(p, (y1 - y0) * 0.22)
        return ((cx, y0), (cx + p, y0 + b), (cx + p, y1 - b), (cx, y1),
                (cx - p, y1 - b), (cx - p, y0 + b))

    return {"a": hseg(x, x + w, ca), "g": hseg(x, x + w, cg),
            "d": hseg(x, x + w, cd),
            "f": vseg(xl, ya0, ya1), "b": vseg(xr, ya0, ya1),
            "e": vseg(xl, yb0, yb1), "c": vseg(xr, yb0, yb1)}


class SegText:
    """Quartz-watch numerals: seven lit bars per digit.

    Drop-in for RollText (same set/step/width/draw surface) so the dashboard can
    pick a face from config. A change cross-fades the outgoing digit's bars into
    the incoming ones -- the electronic-display reading of the slot roll, and it
    still touches only the glyph that changed.

    The face is rasterised at 4x and reduced: the panel quantises to RGB565, and
    a sub-pixel 45-degree bevel drawn at 1x turns into a staircase.
    """

    SEG = {"0": "abcdef", "1": "bc", "2": "abged", "3": "abgcd", "4": "fgbc",
           "5": "afgcd", "6": "afgedc", "7": "abc", "8": "abcdefg",
           "9": "abcdfg", "-": "g", "_": "d", " ": ""}
    EXTRA = (".", "%")          # drawn, not in the seven bars
    SS = 4
    GHOST = 0.13                # alpha of the bars that are not lit

    def __init__(self, font, color, accent, speed=3.2):
        self.font = font
        self.color = color
        self.accent = accent
        self.text = ""
        self.prev = ""
        self.t = 1.0
        self.speed = speed
        self.enabled = True
        self._mcache = {}           # (text, dim) -> rasterised tile (see _tile)
        self._lcache = {}           # text -> lit+ghost composite (see _lit)
        self._w = None              # measured once per string, see width()

    def set(self, text):
        text = str(text)
        if text == self.text:
            return
        if len(text) == len(self.text):
            self.prev = self.text
        else:                       # keep digit columns aligned from the right
            n = len(text)
            self.prev = self.text.rjust(n) if len(self.text) < n else self.text[-n:]
        self.text = text
        self._w = None
        self.t = 0.0 if self.enabled else 1.0

    def step(self, dt):
        if self.t < 1.0:
            self.t = min(1.0, self.t + dt * self.speed)

    def _ink(self):
        """(ink_top, ink_height) of the vector face, so the bars land in exactly
        the band the rolled glyphs would have occupied."""
        m = getattr(self, "_ink_m", None)
        if m is None:
            b = self.font.getbbox("0123456789")
            m = (b[1], max(1, b[3] - b[1]))
            self._ink_m = m
        return m

    def _cell(self):
        """(height, width, thickness, advance gap) of one digit cell, in px.

        The cell is 3px taller than the vector face's ink, so the bars use the
        full height of the band the rolled glyphs would have filled; the advance
        comes out within a pixel of the vector face's, which is what keeps the
        layout from shifting when the style is switched. The bar runs at about
        an eighth of the cell -- thick enough to survive RGB565 quantisation on
        a 320px panel, where anything near two pixels greys out and blurs.
        """
        h = float(self._ink()[1]) + 3.0
        t = h * 0.127
        w = h * 0.55
        return h, w, t, t * 1.15

    def _adv(self, ch):
        _, w, _, gap = self._cell()
        if ch == ".":
            return w * 0.40
        if ch in self.SEG or ch == "%":
            return w + gap
        return self.font.getlength(ch)  # anything else: the vector face keeps it

    def _width(self, text):
        return sum(self._adv(c) for c in text)

    def width(self):
        w = self._w
        if w is None:
            w = self._w = self._width(self.text)
        return w

    def _mask(self, text, w, h, t, tw, th, pad):
        """Coverage mask for one string, with the tile origin at (pad, pad)."""
        s = self.SS
        m = Image.new("L", (tw * s, th * s), 0)
        md = ImageDraw.Draw(m)
        cx = float(pad)
        for ch in text:
            if ch in self.SEG:
                on = self.SEG[ch]
                bars = _seg_bars(cx * s, pad * s, w * s, h * s, t * s)
                for name, poly in bars.items():
                    if name in on:
                        md.polygon(poly, fill=255)
            elif ch == ".":
                r = t * 0.45
                cy = pad + h - r
                x0 = cx + w * 0.05
                md.ellipse(((x0 - r) * s, (cy - r) * s,
                            (x0 + r) * s, (cy + r) * s), fill=255)
            elif ch == "%":
                # a real segment display has no percent bar, so it is drawn as
                # the printed symbol would be: two dots and a slash
                r, q = t * 0.42, t * 0.30
                c0x, c1x = cx + r * 1.15, cx + w - r * 1.15
                c0y, c1y = pad + r * 1.15, pad + h - r * 1.15
                for dx, dy in ((c0x, c0y), (c1x, c1y)):
                    md.ellipse(((dx - r) * s, (dy - r) * s,
                                (dx + r) * s, (dy + r) * s), fill=255)
                md.polygon(((c0x * s, c1y * s), ((c0x + 2 * q) * s, c1y * s),
                            (c1x * s, c0y * s), ((c1x - 2 * q) * s, c0y * s)),
                           fill=255)
            cx += self._adv(ch)
        return m.resize((tw, th), Image.LANCZOS)

    def _eights(self, text):
        """``text`` with every seven-bar glyph turned into a full '8'."""
        return "".join("8" if ch in self.SEG else ch for ch in text)

    def _tile(self, text, w, h, t, tw, th, pad, dim=1.0):
        """Rasterised coverage for one string, memoised.

        The mask depends only on the string (and the dimming), so the steady
        state -- a value that is not changing -- costs one dict lookup instead
        of a fresh 4x pass, and the CPU render is already half this pipeline's
        frame budget. Different dims are different keys because a ghost tile is
        the same geometry at low alpha, not a second rasterisation.
        """
        key = (text, dim)
        got = self._mcache.get(key)
        if got is None or got[1] != (tw, th):
            m = self._mask(text, w, h, t, tw, th, pad)
            if dim < 1.0:
                m = m.point([int(v * dim) for v in range(256)])
            got = (m, (tw, th))
            if len(self._mcache) > 24:
                self._mcache.clear()
            self._mcache[key] = got
        return got[0]

    def _ghost(self, text, w, h, t, tw, th, pad):
        """The unlit bars of ``text``: every segment an '8' would use, faint.

        A real quartz display always has its dark bars visible, and drawing them
        is what makes the lit ones read as a display rather than as free-floating
        strokes -- it also gives the eye the digit's full frame, so a '1' or a
        '7' is not just a couple of bright lines in the dark.
        """
        return self._tile(self._eights(text), w, h, t, tw, th, pad, self.GHOST)

    def _lit(self, text, w, h, t, tw, th, pad):
        """A settled digit: the lit bars over the ghost of the unlit ones.

        Composite memoised, because that union is what every frame of the steady
        state wants; redoing the ``lighter`` per numeral per frame costs more
        than the whole rest of the numeral draw.
        """
        got = self._lcache.get(text)
        if got is None or got[1] != (tw, th):
            got = (ImageChops.lighter(self._ghost(text, w, h, t, tw, th, pad),
                                      self._tile(text, w, h, t, tw, th, pad)),
                   (tw, th))
            if len(self._lcache) > 24:
                self._lcache.clear()
            self._lcache[text] = got
        return got[0]

    def draw(self, img, x, y):
        h, w, t, gap = self._cell()
        pad = 3
        # the cell tops out 3px above the vector ink and lands on the same
        # baseline, so swapping styles does not move the number
        left, top = int(x) - pad, int(y + self._ink()[0] - 3.0) - pad
        col = self.color

        # anything the bars cannot express stays in the vector face; such glyphs
        # never change, so they are drawn flat and never animated
        d = ImageDraw.Draw(img)
        cx = float(x)
        for ch in self.text:
            if ch not in self.SEG and ch not in self.EXTRA:
                d.text((cx, y), ch, font=self.font, fill=col)
            cx += self._adv(ch)

        tw = int(math.ceil(max(self._width(self.text),
                               self._width(self.prev)))) + pad * 2
        th = int(math.ceil(h)) + pad * 2
        if self.t >= 1.0 or self.prev == self.text:
            mask = self._lit(self.text, w, h, t, tw, th, pad)
        else:
            # roll: fade the outgoing bars into the incoming ones, then lay the
            # ghost back over both. Doing it in that order keeps the ghost out
            # of the cross-fade, so a rolling digit repaints only its bars.
            p = self.t * self.t * (3 - 2 * self.t)      # smoothstep
            col = mix(self.color, self.accent, 0.7 * math.sin(math.pi * self.t))
            lit = Image.blend(self._tile(self.prev, w, h, t, tw, th, pad),
                              self._tile(self.text, w, h, t, tw, th, pad), p)
            mask = ImageChops.lighter(
                ImageChops.lighter(self._ghost(self.prev, w, h, t, tw, th, pad),
                                   self._ghost(self.text, w, h, t, tw, th, pad)),
                lit)

        layer = Image.new("RGBA", (tw, th), col + (255,))
        layer.putalpha(mask)
        img.paste(layer, (left, top), layer)


# ------------------------------------------------------------- dashboard -----
@dataclass
class Vals:
    cpu: float = 0.0
    gpu: float = 0.0
    mem: float = 0.0
    freq_cpu: float = 0.0
    freq_gpu: float = 0.0
    power: float = 0.0
    cpu_power: float = 0.0
    gpu_power: float = 0.0
    temp_gpu: float = 0.0
    cpu_cores: int = 0
    cpu_threads: int = 0
    net_down: float = 0.0
    net_up: float = 0.0
    mem_used: float = 0.0
    mem_total: float = 0.0
    cpu_perf: float = 0.0
    fg_fps: float = 0.0
    cpu_name: str = ""
    gpu_name: str = ""
    fg_app: str = ""
    host: str = ""
    board: str = ""


# key -> (label, accent field)
BOTTOM = (("mem", "MEM", "accent_mem"),
          ("power", "PWR · EST", "accent_pwr"),
          ("fps", "FPS", None))

TOP_BAR = Geo(8, 4, 304, 16)

# ---------------------------------------------------------------- spectrum --
# The analyser's fixed geometry. The band spans the plate width and its height is
# a whole number of dirty-rect rows (10 px each), so a bar that crosses a row
# costs only that row -- which is what keeps a live spectrum inside the USB
# budget. The decade ticks land well inside the plate, clear of the outer case's
# corner screws.
SPEC_X0, SPEC_X1 = 8, 312
SPEC_TOP, SPEC_BOT = 33, 153
SPEC_ROW, SPEC_ROWS = 10, 12
SPEC_CELL, SPEC_BAR = 5, 5
SPEC_MID = (SPEC_TOP + SPEC_BOT) // 2
SPEC_RAIL_Y = 152
SPEC_TICK_Y = 154
SPEC_TOP_STRIP = 24          # the top bar band, above the first card row
SPEC_PITCH = (SPEC_X1 - SPEC_X0) / BANDS
SPEC_TICKS = ((100.0, "100"), (1000.0, "1k"), (10000.0, "10k"))
SILENCE = [0.0] * BANDS      # a flat band, shared and never written to
PAD = 12

# The lyric overlay: one line hovering over the top of the bars. Each glyph is
# rasterised onto its own small layer (glyph + 1 px rim + optional glow), so the
# band is a little taller than the type and the padding is the glow's blur margin.
LYRIC_TOP = SPEC_TOP + 3
LYRIC_H = 24
LYRIC_PAD = 3
# A latin line too wide for the band wraps onto a second line rather than being
# elided, so a second band exists and starts this far below the first -- just past
# one band's height, with a little air between the two rows of type.
LYRIC_LINE_STEP = 25
# the entrance rise, in px, a still-hidden glyph starts below its seat
LYRIC_RISE = 3
# The geom effect's shards keep this share of their opacity while they are still
# scattered, so the flight reads: tying alpha to the reveal alone would make the
# fragments most transparent exactly when they are furthest from their seat, and
# the scatter would vanish (measured: it moved 3 px more than the plain fade).
LYRIC_GEOM_FLOOR = 0.6
# The band is where a *settled* glyph sits; the reveal (rise + seat sway) reaches
# a little past it, so the overlay is allowed a taller window than the band --
# measured, not guessed (see build/_pool/lyric_envelope.py). The window's top
# sits 1 px above SPEC_TOP because a 21 px CJK face inks 22 px tall, which in a
# 24 px band leaves too little room for the sway above the ink. It governs
# everything that *rests*: the settled lines and the fade reveal. The bottom
# clears the second band's own overhang, so a wrapped line is never trimmed to
# one row, and the geom shatter is exempt by design -- its shards cross the whole
# panel before landing.
LYRIC_WIN_TOP = SPEC_TOP - 1
LYRIC_WIN_BOT = LYRIC_TOP + LYRIC_LINE_STEP + LYRIC_H + 8

# ------------------------------------------------------------ vinyl lyrics --
# The lyric scene rearranges the spectrum mode around the current sleeve: the
# artwork sits as a rounded card on the left, three lines of lyric scroll past
# on the right, and the bars have moved into a faded backdrop behind both.
# An early draft spun the sleeve like a record; every half-degree step then
# repainted the whole disc, and that dirty area -- not the drawing itself --
# was what capped the stream. Nailed down it costs one paste per frame.
VINYL_X0, VINYL_Y0 = 13, 38
VINYL_W, VINYL_H = 92, 92
VINYL_RADIUS = 10
LYR_X0, LYR_X1 = 110, 312
LYR_CY = 86
LYR_STEP = 35
LYR_ROW_TOP, LYR_ROW_BOT = 32, 145    # where a travelling row is clipped
# One size for all three rows on purpose: the focus is carried by brightness,
# so the rows sliding past each other stay exactly registered. Two sizes would
# make a line that is mid-travel (large in the old stack, small in the new one)
# draw twice at two widths, and the ghost is far uglier than a missing size pop.
LYR_SIZE = 21
# A long line is not cut to an ellipsis: the live row holds the full sentence
# and slides sideways, ping-pong style, so the tail is readable while the line
# rests. The travel time is fixed, so short and long lines move alike.
LYR_MARQ_HOLD = 0.9          # seconds parked at each end
LYR_MARQ_TRAVEL = 2.2        # seconds to cross the overhang, one way
LYR_GLOW_ALPHA = 72          # the halo behind a glyph, as part alpha
LYR_WEIGHT_ALPHA = 110       # how much of the 1 px rim is kept as extra weight
# The meter moves into the backdrop here: whatever spectrum style is selected
# is drawn full height behind the record and faded to this alpha, so the motion
# is readable without a narrow strip and without competing with the lyrics.
VINYL_BG_ALPHA = 190
VINYL_BG_LIFT = 0.22         # white mixed into the bars before they fade in

# The spectrum's styles, as (baked chrome, live bars). Chrome runs once per bake
# and draws whatever is identical every frame; bars runs every frame. Adding a
# style is two methods and one line here -- the dispatch itself never grows, and
# an unknown value falls back to the default instead of drawing nothing.
DEFAULT_STYLE = "led"
STYLES = {
    "led": ("_chrome_led", "_spec_led"),
    "peak": ("_chrome_grid", "_spec_peak"),
    "line": ("_chrome_grid", "_spec_line"),
    "area": ("_chrome_grid", "_spec_area"),
    "sym": ("_chrome_grid", "_spec_sym"),
    "grad": ("_chrome_grid", "_spec_grad"),
    "dots": ("_chrome_grid", "_spec_dots"),
    "fine": ("_chrome_grid", "_spec_fine"),
}

# ------------------------------------------------------------ keyboard hud --
# keys mode is the panel's input HUD: a banner across the top reports the key
# held right now, the two mouse buttons live in cards under it, the keyboard is
# tucked into the bottom-left corner and the right rail streams the latest
# presses. Rows are (legend, token, width in units); the token is what
# hubmon.keys reports, and both sides share that vocabulary.
KB_X0, KB_X1 = 7, 199
KB_TOP, KB_ROW_H, KB_GAP = 110, 10, 1
KB_UNITS = 15
KB_TRAY = Geo(3, 105, 201, 62)
HUD_BANNER = Geo(4, 23, 312, 30)
HUD_L = Geo(4, 57, 94, 44)
HUD_R = Geo(102, 57, 94, 44)
HUD_STREAM = Geo(206, 57, 110, 110)
KB_FLASH = 0.18          # seconds a tap's tint lingers after the key is released
CAP_RIPPLE = 0.34        # seconds a press halo keeps expanding for
MOUSE_RIPPLE = 0.55      # seconds a click's ring and sparks live for
STREAM_ROWS = 5
STREAM_LIFE = 3.0        # seconds a press stays in the rail, draining its bar
STREAM_GAP = 15          # row pitch in the rail
APM_WINDOW = 60.0        # the rail's rate is presses within the last minute

KEY_ROWS = (
    (("Esc", "ESC", 1), ("1", "1", 1), ("2", "2", 1), ("3", "3", 1),
     ("4", "4", 1), ("5", "5", 1), ("6", "6", 1), ("7", "7", 1),
     ("8", "8", 1), ("9", "9", 1), ("0", "0", 1), ("-", "-", 1),
     ("=", "=", 1), ("Bksp", "BKSP", 2)),
    (("Tab", "TAB", 1.5), ("Q", "Q", 1), ("W", "W", 1), ("E", "E", 1),
     ("R", "R", 1), ("T", "T", 1), ("Y", "Y", 1), ("U", "U", 1),
     ("I", "I", 1), ("O", "O", 1), ("P", "P", 1), ("[", "[", 1),
     ("]", "]", 1), ("\\", "\\", 1.5)),
    (("Caps", "CAPS", 1.75), ("A", "A", 1), ("S", "S", 1), ("D", "D", 1),
     ("F", "F", 1), ("G", "G", 1), ("H", "H", 1), ("J", "J", 1),
     ("K", "K", 1), ("L", "L", 1), (";", ";", 1), ("'", "'", 1),
     ("Enter", "ENTER", 2.25)),
    (("Shift", "LSHIFT", 2.25), ("Z", "Z", 1), ("X", "X", 1), ("C", "C", 1),
     ("V", "V", 1), ("B", "B", 1), ("N", "N", 1), ("M", "M", 1),
     (",", ",", 1), (".", ".", 1), ("/", "/", 1), ("Shift", "RSHIFT", 2.75)),
    (("Ctrl", "LCTRL", 1.25), ("Win", "LWIN", 1.25), ("Alt", "LALT", 1.25),
     ("Space", "SPACE", 6.25), ("Alt", "RALT", 1.25), ("Win", "RWIN", 1.25),
     ("Menu", "MENU", 1.25), ("Ctrl", "RCTRL", 1.25)),
)


def _key_caps():
    """Bake the key rectangles once: (token, legend, (x0, y0, x1, y1))."""
    unit = (KB_X1 - KB_X0 + KB_GAP) / float(KB_UNITS)
    caps = []
    for row, keys in enumerate(KEY_ROWS):
        y0 = KB_TOP + row * (KB_ROW_H + KB_GAP)
        x = float(KB_X0)
        for legend, token, width in keys:
            w = width * unit - KB_GAP
            caps.append((token, legend, (int(round(x)), y0,
                                         int(round(x + w)), y0 + KB_ROW_H - 1)))
            x += width * unit
    return tuple(caps)


KEY_CAPS = _key_caps()


def spec_ramp(accent):
    """A bar's vertical colour, indexed by distance above the baseline.

    The colour at a pixel depends only on *where* it is, never on how tall the
    band happens to be this frame. That is what keeps a gradient bar cheap: when
    a band grows it only exposes new rows, and every row that was already lit is
    redrawn in exactly the colour it had before, so the dirty-rect pass reports
    the growth and nothing else. The deleted mirror style scaled its gradient to
    the bar height, so every row changed whenever the level moved.
    """
    span = SPEC_BOT - SPEC_TOP
    lo = mix(accent, (10, 14, 22), 0.55)
    hi = mix(accent, (255, 255, 255), 0.30)
    return [mix(lo, hi, j / span) for j in range(span + 1)]


def spec_x(i):
    """Left edge of band ``i``'s column, for the styles that fill a full pitch."""
    return int(SPEC_X0 + i * SPEC_PITCH)


_LUTS = {}          # a -> the 256-entry alpha table it scales by


def _alpha_lut(a):
    """Scale a layer's alpha by ``a``/255: the overlay's opacity, and during a
    transition the share of it a line carries this frame.

    Memoised because ``Image.point`` converts the table again internally (256
    ``round`` calls) and the same few opacities are used for frame after frame.
    """
    a = max(0, min(255, int(a)))
    lut = _LUTS.get(a)
    if lut is None:
        lut = _LUTS[a] = [v * a // 255 for v in range(256)]
    return lut


def _shatter(txt, ci, bi, x, y):
    """Where shard ``bi`` of glyph ``ci`` starts, as an offset from its seat.

    The start is a hash-picked point anywhere on the panel, so a line's shards
    fly in from across the whole screen instead of nudging a few pixels in place
    -- expressed as an offset from the shard's resting place ``(x, y)``, which
    keeps every fragment beginning on screen rather than half of them clipped
    away off the edge. Deterministic on purpose: the seed is a crc32, never the
    builtin hash, which is salted per process -- the shards would then land
    somewhere different on every launch and would not line up between two runs
    of the same line.
    """
    s = zlib.crc32(f"{txt}|{ci}|{bi}".encode())
    return (s % W) - x, ((s >> 9) % H) - y


def _paste_overlay(img, lay, px, py):
    """Paste a finished lyric layer, clipped to the overlay's vertical window.

    The window is the settled band plus the room the reveal and the scatter need;
    a layer that would reach past it (an unusually tall glyph, a wide glow) is
    trimmed to it, so the overlay can never touch the chrome above or wash deep
    into the bars. Horizontal overhang is left to PIL's own edge clipping.
    """
    y0, y1 = 0, lay.height
    if py < LYRIC_WIN_TOP:
        y0, py = LYRIC_WIN_TOP - py, LYRIC_WIN_TOP
    if py + y1 > LYRIC_WIN_BOT + 1:
        y1 = LYRIC_WIN_BOT + 1 - py
    if y1 <= y0:
        return
    if y0 or y1 != lay.height:
        lay = lay.crop((0, y0, lay.width, y1))
    img.paste(lay, (px, py), lay)


def _seat(txt, k):
    """The fixed vertical offset (px) glyph ``k`` of ``txt`` sits at.

    Hash-derived on purpose so a line reads as deliberately uneven rather than
    machine-straight, while staying identical on every frame and every launch --
    a random draw per frame would make the whole sentence shimmer.
    """
    return (zlib.crc32(f"{txt}|{k}".encode()) % 7) - 3


def _seat_units(txt):
    """Per-glyph seat group: a latin word shares one seat, everything else its own.

    Seating each *letter* of an English lyric made the word itself wobble -- every
    glyph took its own hash offset, so 'Lovers' rippled letter by letter. Letters
    inside a latin word now share the word's unit, so the word keeps one seat,
    while CJK glyphs and stray punctuation still take one unit each -- which is
    the per-glyph 错落 the Chinese lines want.
    """
    units, u, in_word = [], -1, False
    for ch in txt:
        wordy = (ch.isascii() and ch.isalnum()) or ch in "'-’"
        if wordy:
            if not in_word:
                u += 1
            in_word = True
        else:
            in_word = False
            u += 1
        units.append(u)
    return units


def _wrap(txt, font, span):
    """Lay ``txt`` out on one or two lines, each within ``span`` px.

    An English lyric routinely outruns the 304 px band, and eliding it ("…") cut
    the line off. It now breaks at a word boundary instead -- choosing the break
    that balances the two rows -- and only falls back to a mid-word split (or, if
    even two rows cannot hold it, to the old ellipsis) when no space break fits.
    CJK lines, which have no spaces, simply wrap by glyph. Returns at least one
    line; a line that fits comes back untouched.
    """
    if font.getlength(txt) <= span:
        return [txt]
    words = txt.split(" ")
    best = None
    if len(words) > 1:
        for i in range(1, len(words)):
            a, b = " ".join(words[:i]), " ".join(words[i:])
            if font.getlength(a) <= span and font.getlength(b) <= span:
                gap = abs(font.getlength(a) - font.getlength(b))
                if best is None or gap < best[0]:
                    best = (gap, [a, b])
    if best is not None:
        return best[1]
    half, acc, cut = font.getlength(txt) / 2.0, 0.0, len(txt) // 2
    for i, ch in enumerate(txt):
        if acc >= half:
            cut = i
            break
        acc += font.getlength(ch)
    a, b = txt[:cut], txt[cut:]
    if a and b and font.getlength(a) <= span and font.getlength(b) <= span:
        return [a, b]
    return [fit(a, font, span), fit(b, font, span)] if b else [fit(txt, font, span)]


def _decode_cover(blob):
    """The sleeve as a small RGB image, or None when there is nothing usable."""
    if not blob:
        return None
    try:
        im = Image.open(io.BytesIO(blob))
        im.load()
        return ImageOps.fit(im.convert("RGB"), (128, 128), Image.LANCZOS)
    except Exception:
        return None


def _cover_theme(im):
    """The sleeve's accent colour: its most chromatic, reasonably bright tone.

    Averaging every pixel is the naive approach and it always returns grey-brown
    -- album art is mostly one photograph, so its mean sits near the middle.
    Picking the most *chromatic* patch instead keeps the colour the sleeve
    actually reads as; the HSV clamp then keeps it dark enough for white type.
    """
    if im is None:
        return None
    try:
        small = im.resize((16, 16), Image.BILINEAR)
        cols = list(small.getdata())
        best = max(cols, key=lambda c: (max(c) - min(c)) * 2 + max(c))
        h, s, v = colorsys.rgb_to_hsv(*[c / 255.0 for c in best])
        s, v = max(0.45, min(1.0, s * 1.25)), max(0.42, min(0.62, v))
        return tuple(int(round(c * 255))
                     for c in colorsys.hsv_to_rgb(h, s, v))
    except Exception:
        return None


def _hue_theme(name):
    """A stable colour for a track with no sleeve, so the scene still tints."""
    h = (zlib.crc32((name or "hubmon").encode("utf-8")) % 360) / 360.0
    return tuple(int(round(c * 255)) for c in colorsys.hsv_to_rgb(h, 0.55, 0.52))


def _label_art(im, theme):
    """The sleeve itself: the artwork on a rounded card, with one rim.

    The card is cut at four times the panel size and scaled down, so the corner
    curve is smooth at panel resolution; the rim is drawn over it per frame, so
    the art needs no baked border of its own.
    """
    nw, nh = VINYL_W, VINYL_H
    if im is not None:
        art = ImageOps.fit(im, (nw, nh), Image.LANCZOS).convert("RGBA")
    else:
        art = Image.new("RGB", (nw, nh), mix(theme, (10, 12, 16), 0.28))
        ad = ImageDraw.Draw(art)
        ink = mix(theme, (255, 255, 255), 0.40)
        try:
            ad.text((nw // 2, nh // 2), "♪", font=F(26, "bold"), fill=ink,
                    anchor="mm")
        except Exception:
            pass
        art = art.convert("RGBA")
    mask = Image.new("L", (nw * 4, nh * 4), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, nw * 4 - 1, nh * 4 - 1), radius=VINYL_RADIUS * 4, fill=255)
    art.putalpha(mask.resize((nw, nh), Image.LANCZOS))
    # a fixed card is a solid object on the scene: the backdrop meter must not
    # read through it, so only a whisker of the wash is let through
    art.putalpha(art.getchannel("A").point(_alpha_lut(246)))
    return art


class Dashboard:
    def __init__(self, cfg=None):
        from .config import Config
        self.cfg = cfg or Config()
        self.v = Vals()
        self.tgt = Vals()
        self.time = 0.0
        self._text_acc = self.cfg.text_period
        self._fps_acc = self.cfg.fps_period
        # last good numeric strings: a value is never replaced by a placeholder
        # once it exists, so the digits stay put and never flash empty
        self._hold_fc = "--"
        self._hold_fg = "--"
        self._hold_fps = "--"
        # eased load-meter state (position / velocity / slow target)
        self.bar = {"cpu": 0.0, "gpu": 0.0}
        self._bar_v = {"cpu": 0.0, "gpu": 0.0}
        self._bar_tgt = {"cpu": 0.0, "gpu": 0.0}
        self._bar_acc = BAR_PERIOD
        self._static = None
        self._work = None      # persistent frame buffer, see render()
        self._sig = None
        self._masks = {}
        self._tc = TextCache()
        self._cpu_short = ""
        self._gpu_short = ""
        # liquid flow: last level seen per card, and the tilt it left behind
        self._lvl = {}
        self._tilt = {}
        self._tick = -1
        # the pool picture only changes when its waterline, tilt or ripple step
        # changes -- roughly nine times a second, not sixty -- so the last
        # composited patch is kept and pasted back on the frames in between
        self._water_img = {}
        self._water_turn = 0
        self._water_allow = set()
        self._labels_img = None
        self._cores = "—"
        self._board = ""
        self._bg_key = None
        self._bg_img = None
        # what the analyser hands over each frame; silence until it is wired up
        self.spectrum_bands = list(SILENCE)
        self.spectrum_peaks = list(SILENCE)
        self.spec_state = ""       # capture health, shown as a hint in the bar
        # the keys HUD: tokens held right now (in press order) plus the press /
        # release stamps every animation is built on, so a cap can spring back
        # after its token is long gone
        self.keys_down = ()
        self.mouse_down = ()
        self._key_seen = set()
        self._key_press = {}       # token -> time it went down
        self._key_up = {}          # token -> time it came back up
        self._key_radius = 3
        self._mouse_press = {}     # 'L'/'R' -> time the button went down
        self._mouse_up = {}
        self._mouse_clicks = {"L": 0, "R": 0}
        self._stream = []          # recent (token, time) for the rail, newest last
        self._ban_key = ""         # the key the banner lingers on after release
        self._press_log = []       # press stamps inside APM_WINDOW
        self._plain = False     # True while a user backdrop replaces the chrome
        self._num_style = None  # face the numerals were built for
        self._face = None       # cached lyric face, rebuilt when the name changes
        self._face_key = None

        # RGB565 softens thin strokes, so nothing is drawn in a regular weight
        self._f_lbl = F(11, "bold")
        self._f_host = F(11, "semibold")
        self._f_big = F(30, "bold")
        self._f_mid = F(24, "bold")
        self._f_freq = F(17, "semibold")
        self._f_sub = F(11, "bold")
        self._f_unit = F(10, "semibold")
        self._f_app = F(10, "semibold")
        self._f_clock = F(13, "bold")
        self._f_net = F(11, "semibold")
        self._f_spec = F(11, "semibold")
        self._f_tick = F(9, "semibold")      # the spectrum's decade ticks
        # keys HUD: cap legends (one size for a glyph, a smaller one for the
        # worded caps, and a last-resort face for the 1.25-unit keys that cannot
        # hold a word), the banner's chips and captions, the rail and the two
        # click counters
        self._f_key = F(8, "bold")
        self._f_key_sm = F(7, "semibold")
        self._f_key_xs = F(6, "semibold")
        self._f_cap = F(9, "bold")
        self._f_stat = F(8, "semibold")
        self._f_cnt = F(15, "bold")
        # the overlay line is a CJK face, and it retracks when the panel switches
        # the lyric font: per-glyph layers, so nothing is rasterised line-wide
        self._f_lyric = self._lyric_face()

        # lyric overlay: drawing-time fields, deliberately outside _look_sig, so
        # a new line never re-bakes the chrome
        self.lyric_text = ""
        self.lyric_prev = ""
        self.lyric_t = 1.0
        self.lyric_effect = "fade"
        self.lyric_visible = False
        self.lyric_dur = 0.22                # the line's reveal length, seconds
        self._lyr_cache = {}                 # (txt, face, colour, glow) -> cells
        self._glyphs = {}     # (id(layer), alpha) -> opacity-scaled glyph layer

        # vinyl lyric scene: the sleeve, its tinted plate, and the three-row
        # carousel. The cover is decoded once per track, never per frame.
        self.lyric_next = ""
        self.lyric_scroll = 1.0
        self._car = ["", "", ""]             # the stack on stage
        self._car_old = ["", "", ""]         # the stack sliding out, if any
        self._cover_bytes = None
        self._cover_song = None
        self._cover_img = None
        self._theme_rgb = None
        self._label = None
        self._faces = {}                     # (face name, size) -> font
        self._rows = {}                      # cached lyric row tiles
        self._vinyl_bg_layer = None          # scratch layer for the backdrop meter
        self._row_txt = ""                   # the line the marquee clock belongs to
        self._row_t0 = 0.0
        self._row_txt_old = ""
        self._row_t0_old = 0.0
        self._vinyl_on = False               # the baked plate is the record one
        self._vinyl_sig = None

        self._layout()
        self.apply_config(self.cfg, force=True)

    def _lyric_face(self):
        """The lyric face for the current setting, rebuilt only when it changes."""
        key = getattr(self.cfg, "lyrics_font", "youyuan")
        if self._face is None or key != self._face_key:
            self._face = _face_for(key)
            self._face_key = key
        return self._face

    # ------------------------------------------------------------------ config
    def _use_image(self):
        """Whether the chosen backdrop image replaces the gradient.

        "auto" keeps the old meaning -- a chosen image wins -- so existing
        configs are unaffected; the explicit modes let the image stay selected
        while the gradient is what is actually shown.
        """
        if self._bg_img is None:
            return False
        return (self.cfg.bg_mode or "auto").lower() != "gradient"

    def _look_sig(self):
        c = self.cfg
        return (c.mode,
                c.spectrum_style,
                c.style,
                getattr(c, "lyrics_style", "vinyl"),
                c.accent_cpu, c.accent_gpu, c.accent_mem, c.accent_pwr,
                round(c.brightness, 3), round(c.bg_brightness, 3),
                round(c.saturation, 3), round(c.glass, 3),
                c.bg_mode,
                c.bg_color_top, c.bg_color_mid, c.bg_color_bot,
                c.bg_image, round(c.bg_image_blur, 2),
                round(c.bg_image_brightness, 2), round(c.bg_image_zoom, 3),
                round(c.bg_image_offset_x, 3), round(c.bg_image_offset_y, 3),
                c.show_mem, c.show_power, c.show_fps)

    def apply_config(self, cfg, force=False):
        self.cfg = cfg
        sig = self._look_sig()
        if force or sig != self._sig:
            self._sig = sig
            self._layout()                 # may rebuild the numeral face
            self._static = None            # chrome must be re-baked
        for r, key in self._accent_rolls.items():
            r.accent = hex_rgb(getattr(cfg, key), r.accent)
        for r in self._nums:
            r.speed = cfg.roll_speed
            r.enabled = cfg.roll

    def _build_nums(self):
        """The numeral face: rolled vector glyphs, or quartz bars."""
        cls = SegText if self.cfg.style == "quartz" else RollText
        self.num_cpu = cls(self._f_big, TEXT, ACCENT_CYAN)
        self.num_gpu = cls(self._f_big, TEXT, ACCENT_VIOLET)
        self.num_fc = cls(self._f_freq, TEXT, ACCENT_CYAN)
        self.num_fg = cls(self._f_freq, TEXT, ACCENT_VIOLET)
        self.num_mem = cls(self._f_mid, TEXT, ACCENT_CYAN)
        self.num_pwr = cls(self._f_mid, TEXT, ACCENT_AMBER)
        self.num_fps = cls(self._f_mid, TEXT, ACCENT_GREEN)
        # the mouse cards count in the same face as the readouts, so a click
        # rolls into place instead of popping to a new number
        self.num_click_l = cls(self._f_cnt, TEXT, ACCENT_CYAN)
        self.num_click_r = cls(self._f_cnt, TEXT, ACCENT_VIOLET)
        self._nums = (self.num_cpu, self.num_gpu, self.num_fc, self.num_fg,
                      self.num_mem, self.num_pwr, self.num_fps,
                      self.num_click_l, self.num_click_r)
        for r in self._nums:
            r.cache = self._tc
        self._accent_rolls = {self.num_cpu: "accent_cpu", self.num_gpu: "accent_gpu",
                              self.num_fc: "accent_cpu", self.num_fg: "accent_gpu",
                              self.num_mem: "accent_mem", self.num_pwr: "accent_pwr",
                              self.num_click_l: "accent_cpu",
                              self.num_click_r: "accent_gpu"}
        self._num_style = self.cfg.style
        self._refresh_text()           # a fresh face starts blank; fill it now

    def _layout(self):
        self._radius = 0 if self.cfg.style == "quartz" else CARD_RADIUS
        # how far the live area sits inside the card outline. The glass face has
        # no frame, so its pool runs to the edge; the quartz case has a bezel.
        self._inset = CASE_BEZEL if self.cfg.style == "quartz" else 0
        if self._num_style != self.cfg.style:
            self._build_nums()
        keys = [k for k, _, _ in BOTTOM
                if getattr(self.cfg, "show_" + k, True)]
        self.cards = {}
        if self.cfg.mode in ("spectrum", "keys"):
            # no cards at all: the spectrum owns the plate, and an empty map is
            # what makes the pool, label and card passes fall away on their own
            self.big_h = 140
            self.bottom_order = []
            self._masks = {}
            return
        self.big_h = 78 if keys else 140
        self.cards["cpu"] = Geo(8, 24, 150, self.big_h)
        self.cards["gpu"] = Geo(162, 24, 150, self.big_h)
        self.bottom_order = keys
        if keys:
            n = len(keys)
            cw = (304 - 5 * (n - 1)) // n
            for i, k in enumerate(keys):
                self.cards[k] = Geo(8 + i * (cw + 5), 106, cw, 58)
        self._masks = {}          # geometry changed -> card masks must be rebuilt

    # -- target values come from the sensor layer --------------------------
    def update(self, stats):
        t = self.tgt
        t.cpu = stats.get("cpu_util", 0.0)
        t.gpu = stats.get("gpu_util", 0.0)
        t.mem = stats.get("mem_percent", 0.0)
        t.freq_cpu = stats.get("cpu_freq_mhz", 0.0)
        t.freq_gpu = stats.get("gpu_freq_mhz", 0.0)
        t.power = stats.get("total_power_w", 0.0)
        t.cpu_power = stats.get("cpu_power_w", 0.0)
        t.gpu_power = stats.get("gpu_power_w", 0.0)
        t.temp_gpu = stats.get("gpu_temp_c", 0.0)
        t.cpu_cores = stats.get("cpu_cores", 0)
        t.cpu_threads = stats.get("cpu_threads", 0)
        t.net_down = stats.get("net_down_bps", 0.0)
        t.net_up = stats.get("net_up_bps", 0.0)
        t.mem_used = stats.get("mem_used_gb", 0.0)
        t.mem_total = stats.get("mem_total_gb", 0.0)
        t.cpu_perf = stats.get("cpu_perf", 0.0)
        t.fg_fps = stats.get("fg_fps", 0.0)
        t.cpu_name = stats.get("cpu_name", "")
        t.gpu_name = stats.get("gpu_name", "")
        t.fg_app = stats.get("fg_app", "")
        t.host = stats.get("host", "")
        t.board = stats.get("board_name", "")
        self.spectrum_bands = list(stats.get("spectrum_bands") or SILENCE)
        self.spectrum_peaks = list(stats.get("spectrum_peaks") or SILENCE)
        self.spec_state = stats.get("spec_state", "")
        self.lyric_text = stats.get("lyric_text") or ""
        self.lyric_prev = stats.get("lyric_prev") or ""
        self.lyric_next = stats.get("lyric_next") or ""
        self.lyric_t = float(stats.get("lyric_t", 1.0))
        self.lyric_scroll = float(stats.get("lyric_scroll", 1.0))
        self.lyric_effect = stats.get("lyric_effect") or "fade"
        self.lyric_visible = bool(stats.get("lyric_visible", False))
        # the sleeve is handed over as encoded bytes that the watcher reuses
        # between polls, so identity is the cheap "is this a new track" test;
        # the decode and the palette pick then run once, not once per frame
        cover = stats.get("cover") or b""
        song = stats.get("lyric_song") or ""
        if cover is not self._cover_bytes or song != self._cover_song:
            self._cover_bytes = cover
            self._cover_song = song
            self._cover_img = _decode_cover(cover)
            self._theme_rgb = (_cover_theme(self._cover_img)
                               or _hue_theme(song))
            self._label = _label_art(self._cover_img, self._theme_rgb)
        # the reveal length travels with the line (LyricState computes it from the
        # glyph count); the non-lyric paths simply carry no key, so the default
        # stands in. The face is re-picked every frame -- cached, so it is free.
        self.lyric_dur = float(stats.get("lyric_dur", LYRIC_CHAR))
        self._f_lyric = self._lyric_face()

        # held keys, in the order they went down. The stamps are what every
        # animation is built on: a fresh press starts a cap's dip, its halo and
        # a rail entry; a release starts the spring back, while the token stays
        # in the map a moment longer so the cap can finish its motion.
        down = tuple(stats.get("keys_down") or ())
        for token in down:
            if token not in self._key_seen:
                self._key_press[token] = self.time
                self._key_up.pop(token, None)
                self._ban_key = token
                self._stream.append((token, self.time))
                self._press_log.append(self.time)
        for token in self._key_seen.difference(down):
            self._key_up[token] = self.time
        self._key_seen = set(down)
        self.keys_down = down
        if len(self._key_press) > 24:      # a long hold keeps its stamp
            old = self.time - 0.8
            self._key_press = {k: t for k, t in self._key_press.items()
                               if k in self._key_seen or t > old}
            self._key_up = {k: t for k, t in self._key_up.items() if t > old}
        if len(self._stream) > 2 * STREAM_ROWS:
            del self._stream[:-STREAM_ROWS]
        self._press_log = [t for t in self._press_log
                           if self.time - t < APM_WINDOW]

        # mouse buttons: the same press/release bookkeeping, plus a click tally
        # per card. A chord (both buttons) simply shows both cards lit.
        md = tuple(stats.get("mouse_down") or ())
        for btn in md:
            if btn not in self.mouse_down:
                self._mouse_press[btn] = self.time
                self._mouse_clicks[btn] = self._mouse_clicks.get(btn, 0) + 1
        for btn in self.mouse_down:
            if btn not in md:
                self._mouse_up[btn] = self.time
        self.mouse_down = md
        self.num_click_l.set(str(self._mouse_clicks.get("L", 0)))
        self.num_click_r.set(str(self._mouse_clicks.get("R", 0)))

    # ---------------------------------------------------------------- static
    def _load_bg_image(self, path):
        """Frame a user image onto the panel and bake in blur + brightness.

        The zoom/offset pair is the panel's crop control: cover-fit first, then
        zoom about the centre and slide the 320x170 window across the result.
        """
        path = (path or "").strip().strip('"')
        if not path or not os.path.exists(path):
            return None
        try:
            src = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
            iw, ih = src.size
            zoom = min(4.0, max(1.0, float(self.cfg.bg_image_zoom)))
            scale = max(W / iw, H / ih) * zoom
            src = src.resize((max(W, round(iw * scale)),
                              max(H, round(ih * scale))), Image.LANCZOS)
            sw, sh = src.size
            ox = min(1.0, max(-1.0, float(self.cfg.bg_image_offset_x)))
            oy = min(1.0, max(-1.0, float(self.cfg.bg_image_offset_y)))
            left = max(0, min(sw - W, round((sw - W) * (1 + ox) / 2)))
            top = max(0, min(sh - H, round((sh - H) * (1 + oy) / 2)))
            out = src.crop((left, top, left + W, top + H))
            blur = max(0.0, float(self.cfg.bg_image_blur))
            if blur:
                out = out.filter(ImageFilter.GaussianBlur(blur))
            return ImageEnhance.Brightness(out).enhance(
                max(0.0, float(self.cfg.bg_image_brightness)))
        except Exception:
            return None

    def _background(self):
        key = (self.cfg.bg_image, round(self.cfg.bg_image_blur, 2),
               round(self.cfg.bg_image_brightness, 2),
               round(self.cfg.bg_image_zoom, 3),
               round(self.cfg.bg_image_offset_x, 3),
               round(self.cfg.bg_image_offset_y, 3))
        if key != self._bg_key:
            self._bg_key = key
            self._bg_img = self._load_bg_image(self.cfg.bg_image)

        yy, xx = np.mgrid[0:H, 0:W]
        r = np.sqrt(((xx - W / 2) / (W / 2)) ** 2 + ((yy - H / 2) / (H / 2)) ** 2)
        if self._use_image():
            # a user photo replaces the procedural gradient; a light vignette is
            # kept so the cards still read against a bright image
            px = np.asarray(self._bg_img, np.float32)
            px *= np.clip(1.06 - 0.18 * r, 0, 1.2)[:, :, None]
            return Image.fromarray(np.clip(px, 0, 255).astype(np.uint8), "RGB")

        # no photo: a plain vertical ramp through the three user-picked stops.
        # The dither earns its keep -- RGB565 has 32 red / 64 green / 32 blue
        # levels, and an un-dithered dark ramp bands badly on this panel.
        stops = np.array((hex_rgb(self.cfg.bg_color_top, BG_TOP),
                          hex_rgb(self.cfg.bg_color_mid, BG_MID),
                          hex_rgb(self.cfg.bg_color_bot, BG_BOTTOM)), np.float32)
        at = np.linspace(0.0, 2.0, H, dtype=np.float32)
        lo = np.clip(np.floor(at).astype(np.intp), 0, 1)
        frac = (at - lo)[:, None]
        px = stops[lo] * (1.0 - frac) + stops[lo + 1] * frac
        px = np.repeat(px[:, None, :], W, axis=1)
        px *= np.clip(1.03 - 0.10 * r, 0, 1.2)[:, :, None]
        px += np.random.default_rng(7).normal(0.0, 2.5, (H, W, 1)).astype(np.float32)
        return Image.fromarray(np.clip(px, 0, 255).astype(np.uint8), "RGB")

    def _vgrad(self, top_a, bot_a):
        col = np.linspace(top_a, bot_a, H).astype(np.uint8)[:, None]
        return Image.fromarray(np.repeat(col, W, axis=1), "L")

    # the panel rounds nothing off -- a 1-px rounded rectangle drawn natively
    # lands on a hard staircase. Both card shapes are drawn at 4x and reduced,
    # which buys the edge a fraction-of-a-pixel falloff for free.
    MASK_SS = 4

    def _round_mask(self, g: Geo, radius, inset=0):
        s = self.MASK_SS
        m = Image.new("L", (W * s, H * s), 0)
        ImageDraw.Draw(m).rounded_rectangle(
            ((g.x + inset) * s, (g.y + inset) * s,
             (g.x + g.w - inset) * s, (g.y + g.h - inset) * s),
            max(0, radius - inset) * s, fill=255)
        return m.resize((W, H), Image.LANCZOS)

    def _edge_layer(self, g: Geo, radius, inset, top_a, bot_a):
        s = self.MASK_SS
        ring = Image.new("L", (W * s, H * s), 0)
        ImageDraw.Draw(ring).rounded_rectangle(
            ((g.x + inset) * s, (g.y + inset) * s,
             (g.x + g.w - inset) * s, (g.y + g.h - inset) * s),
            max(0, radius - inset) * s, outline=255, width=s)
        ring = ring.resize((W, H), Image.LANCZOS)
        layer = Image.new("RGBA", (W, H), (255, 255, 255, 0))
        layer.putalpha(ImageChops.multiply(ring, self._vgrad(top_a, bot_a)))
        return layer

    def _sheen(self, img, g: Geo, radius, strength):
        xs = (np.arange(W)[None, :] - g.x) / max(1, g.w)
        ys = (np.arange(H)[:, None] - g.y) / max(1, g.h)
        t = np.clip(xs * 0.45 + ys * 1.8, 0, 1)
        layer = np.zeros((H, W, 4), np.uint8)
        layer[..., 0:3] = 255
        layer[..., 3] = np.clip((1 - t) ** 3 * strength, 0, 255).astype(np.uint8)
        img.paste(Image.alpha_composite(img.convert("RGBA"),
                                        Image.fromarray(layer, "RGBA")).convert("RGB"),
                  (0, 0), self._round_mask(g, radius))

    def _build_static(self):
        c = self.cfg
        back = ImageEnhance.Brightness(self._background()).enhance(
            max(0.0, c.bg_brightness))
        # a loaded user backdrop is the frame: the cards then carry no glass, no
        # edge and no base, so the picture reads as one continuous sheet
        self._plain = self._use_image()
        ins = CASE_BEZEL if (c.style == "quartz" and not self._plain) else 0
        if ins != self._inset:
            self._inset = ins
            self._masks = {}
        img = ImageEnhance.Brightness(back).enhance(c.brightness)
        if c.mode == "spectrum":
            if self._vinyl_on:
                self._vinyl_static(img, back, c)
            else:
                self._spectrum_chrome(img, back, c)
        elif c.mode == "keys":
            self._hud_static(img, back, c)
        elif c.style == "quartz":
            self._plate(img, back, TOP_BAR, PLATE_BEZEL)
            for g in self.cards.values():
                self._case(img, back, g, self._radius)
        else:
            enh = ImageEnhance.Color(back.filter(ImageFilter.GaussianBlur(10))
                                     ).enhance(1.30 * c.saturation)
            blur = ImageEnhance.Brightness(enh).enhance(c.brightness)
            for g in self.cards.values():
                self._card(blur, img, g, self._radius)

        # card captions sit above the liquid fill, so they cannot be baked into
        # the chrome itself; they are cached as a separate layer (see _labels)
        self._static = img
        self._work = None         # the reusable frame buffer must follow the new base
        self._water_img = {}      # the pool patches were composited on the old base
        self._labels_img = None   # captions may follow the new palette/geometry

    # ------------------------------------------------------------- spectrum --
    def _spec_tick_x(self, f):
        """Left edge of the band carrying ``f``, for the decade ticks."""
        t = (math.log10(f) - math.log10(FMIN)) / (math.log10(FMAX) - math.log10(FMIN))
        return int(SPEC_X0 + t * BANDS * SPEC_PITCH)

    def _panel_case(self, img):
        """The instrument's outer case: four rails and their corner screws.

        The quartz face fastens every card down with a case of its own; in
        spectrum mode there are no cards, so the plate carries the case instead,
        which is what keeps the machined reading when the cards step aside.
        """
        b = CASE_BEZEL
        d = ImageDraw.Draw(img)
        d.rectangle((0, 0, W - 1, H - 1), outline=METAL_LO)
        d.line((0, 0, W - 1, 0), fill=METAL_HI)
        d.line((0, 1, W - 1, 1), fill=mix(METAL_HI, METAL_LO, 0.45))
        d.rectangle((b, b, W - 1 - b, H - 1 - b), outline=(15, 17, 21))
        m = b / 2.0
        for cx, cy in ((m, m), (W - m, m), (m, H - m), (W - m, H - m)):
            self._screw(img, cx, cy, 1.9)

    def _spectrum_chrome(self, img, back, c):
        """Bake everything about the spectrum that does not move.

        The ghost cells, the rails, the decade ticks and the dB grid are the same
        pixels every frame, so they belong in the static layer: the dirty-rect
        pass then only ever sees the bars that actually moved, which is what
        keeps a live spectrum inside the link budget. In the quartz face the bars
        sit on the dial, the way they sit behind the glass of a real instrument.
        """
        if c.style == "quartz" and not self._plain:
            mask = Image.new("L", (W, H), 0)
            ImageDraw.Draw(mask).rectangle(
                (CASE_BEZEL, SPEC_TOP_STRIP, W - 1 - CASE_BEZEL, H - 1 - CASE_BEZEL),
                fill=255)
            img.paste(self._dial(back), (0, 0), mask)
            self._panel_case(img)
            self._plate(img, back, TOP_BAR, PLATE_BEZEL)

        d = ImageDraw.Draw(img, "RGBA")
        chrome = STYLES.get((c.spectrum_style or DEFAULT_STYLE).lower(),
                            STYLES[DEFAULT_STYLE])[0]
        getattr(self, chrome)(img, d)
        # the rail and the decade ticks are shared: the instrument's own scale
        d.line((SPEC_X0, SPEC_RAIL_Y, SPEC_X1, SPEC_RAIL_Y),
               fill=(255, 255, 255, 26))
        for f, label in SPEC_TICKS:
            x = self._spec_tick_x(f)
            d.line((x, SPEC_RAIL_Y + 1, x, SPEC_RAIL_Y + 4),
                   fill=(255, 255, 255, 34))
            d.text((x + 2, SPEC_TICK_Y), label, font=self._f_tick, fill=TEXT_DIM)

    # -------------------------------------------------------------- keys hud --
    def _key_font(self, text, w=0):
        """Legend face for a cap: the word face when it fits, else the small one.

        A 1.25-unit cap is only 15 px wide, which holds "Ctrl" but not "Menu",
        so the fit is measured instead of guessed from the string length.
        """
        if len(text) == 1:
            return self._f_key
        if not w or self._f_key_sm.getlength(text) <= w:
            return self._f_key_sm
        return self._f_key_xs

    def _hud_static(self, img, back, c):
        """Bake the HUD's furniture: four panels and every resting cap.

        Banner, mouse cards, tray and rail are chrome -- nothing in them moves
        on its own. The caps are drawn at rest here, and a frame repaints only
        the caps whose state changed, which is what keeps a burst of typing
        inside the same dirty-rect budget the spectrum works to.
        """
        quartz = c.style == "quartz" and not self._plain
        self._key_radius = 2 if quartz else 3
        panels = (HUD_BANNER, HUD_L, HUD_R, KB_TRAY, HUD_STREAM)
        d = ImageDraw.Draw(img, "RGBA")
        if quartz:
            mask = Image.new("L", (W, H), 0)
            ImageDraw.Draw(mask).rectangle(
                (CASE_BEZEL, HUD_BANNER.y,
                 W - 1 - CASE_BEZEL, H - 1 - CASE_BEZEL), fill=255)
            img.paste(self._dial(back), (0, 0), mask)
            self._panel_case(img)
            self._plate(img, back, TOP_BAR, PLATE_BEZEL)
            for g in panels:
                self._case(img, back, g, 0)
        elif self._plain:
            # a user backdrop replaces the chrome everywhere else, but the HUD's
            # captions are too small to carry on their own: they get a scrim
            for g in panels:
                d.rounded_rectangle(g.box, 14, fill=(7, 10, 16, 132),
                                    outline=(255, 255, 255, 26), width=1)
        else:
            enh = ImageEnhance.Color(back.filter(ImageFilter.GaussianBlur(10))
                                     ).enhance(1.30 * c.saturation)
            blur = ImageEnhance.Brightness(enh).enhance(c.brightness)
            for g in panels:
                self._card(blur, img, g, 14)

        fill = (25, 30, 39, 220) if quartz else (12, 17, 26, 205)
        rim = (255, 255, 255, 30 if quartz else 20)
        for token, text, (x0, y0, x1, y1) in KEY_CAPS:
            d.rounded_rectangle((x0, y0, x1, y1), self._key_radius,
                                fill=fill, outline=rim, width=1)
            # one lit edge at the top is the whole relief a 10 px key carries;
            # a gradient at this size only bands
            d.line((x0 + 2, y0 + 1, x1 - 2, y0 + 1), fill=(255, 255, 255, 26))
            f = self._key_font(text, x1 - x0 - 2)
            self._tc.draw(img,
                          ((x0 + x1) / 2.0 - f.getlength(text) / 2.0,
                           ink_mid(f, text, y0, y1 + 1)),
                          text, f, TEXT_DIM)

        # banner: the caption block on the left, the divider, the hairline the
        # live highlight travels along, and the track the hold bar fills
        b = HUD_BANNER
        self._tc.draw(img, (b.x + 9, ink_mid(self._f_stat, "NOW",
                                             b.y + 4, b.y + 15)),
                      "NOW", self._f_stat, TEXT_DIM)
        self._tc.draw(img, (b.x + 9, ink_mid(self._f_stat, "KEY",
                                             b.y + 15, b.y + 26)),
                      "KEY", self._f_stat, TEXT_DIM)
        d.line((b.x + 50, b.y + 5, b.x + 50, b.y + b.h - 5),
               fill=(255, 255, 255, 26))
        d.line((b.x + 6, b.y + b.h - 4, b.x + b.w - 6, b.y + b.h - 4),
               fill=(255, 255, 255, 14))
        d.rounded_rectangle((b.x + b.w - 58, b.y + 19, b.x + b.w - 10, b.y + 22),
                            1, fill=(255, 255, 255, 18))

        # mouse cards: the seat the button disc sits in, and its two captions
        for g, cap in ((HUD_L, "LMB"), (HUD_R, "RMB")):
            cx, cy = g.x + 24, g.y + 22
            d.ellipse((cx - 14, cy - 14, cx + 14, cy + 14),
                      fill=(255, 255, 255, 10), outline=(255, 255, 255, 26), width=1)
            self._tc.draw(img, (g.x + 45, g.y + 5), cap, self._f_stat, TEXT_DIM)
            self._tc.draw(img, (g.x + 45, g.y + 33), "CLICKS",
                          self._f_stat, TEXT_DIM)

        # rail: its caption, the rule under it, and the APM footer's track
        s = HUD_STREAM
        self._tc.draw(img, (s.x + 8, s.y + 5), "KEY STREAM",
                      self._f_stat, TEXT_DIM)
        d.line((s.x + 8, s.y + 17, s.x + s.w - 8, s.y + 17),
               fill=(255, 255, 255, 20))
        self._tc.draw(img, (s.x + 8, s.y + 97), "APM", self._f_stat, TEXT_DIM)
        d.rounded_rectangle((s.x + 8, s.y + 106, s.x + s.w - 8, s.y + 108),
                            1, fill=(255, 255, 255, 18))

    def _hud_live(self, img, d):
        """Everything in the keys HUD that moves, in one pass."""
        self._banner_live(img, d)
        self._mouse_live(img, d)
        self._keys_live(img, d)
        self._stream_live(img, d)

    def _banner_live(self, img, d):
        """The current key, big enough to read across a desk.

        The newest key gets a filled chip, keys held with it get outlined ones,
        and both slide in from the right when pressed. A press also flashes the
        banner and starts the highlight travelling along its bottom edge, so
        the banner answers every keystroke even when the cap itself is hidden
        by a bigger key.
        """
        g = HUD_BANNER
        accent = hex_rgb(self.cfg.accent_cpu, ACCENT_CYAN)
        now = self.time
        glow = mix(accent, (255, 255, 255), 0.35)

        # travelling highlight: three short segments of one row
        hx = g.x + 6 + (now * 70.0) % (g.w + 46) - 35
        for off, a in ((-12, 16), (0, 72), (12, 16)):
            lo = max(g.x + 6, int(hx + off))
            hi = min(g.x + g.w - 6, int(hx + off) + 24)
            if hi > lo:
                d.line((lo, g.y + g.h - 4, hi, g.y + g.h - 4), fill=glow + (a,))

        held = self.keys_down[-3:]
        newest = held[-1] if held else ""
        if newest:
            t = now - self._key_press.get(newest, now)
            if t < 0.32:                       # the press flash, under the text
                a = int(42 * (1.0 - t / 0.32))
                d.rounded_rectangle((g.x, g.y, g.x + g.w - 1, g.y + g.h - 1),
                                    14, fill=glow + (a,))

        if held:
            cx = g.x + 58
            for i, token in enumerate(held):
                text = fit(key_label(token), self._f_cap, 44)
                t = now - self._key_press.get(token, now)
                grow = min(1.0, t * 11.0)
                w = int(self._f_cap.getlength(text)) + 12
                bx = int(cx + 10 * (1.0 - grow))
                a = int(255 * grow)
                if i == len(held) - 1:
                    d.rounded_rectangle((bx, g.y + 6, bx + w, g.y + g.h - 10), 6,
                                        fill=mix(accent, (255, 255, 255), 0.06)
                                        + (a,))
                    ink = (9, 12, 19)
                else:
                    d.rounded_rectangle((bx, g.y + 6, bx + w, g.y + g.h - 10), 6,
                                        outline=glow + (a,), width=1)
                    ink = TEXT
                self._tc.draw(img, (bx + 6, ink_mid(self._f_cap, text, g.y + 6,
                                                    g.y + g.h - 9)),
                              text, self._f_cap, ink)
                cx += w + 5
                if cx > g.x + 244:
                    break
            # hold bar: fills once and stays, so a long hold reads as held
            hold = now - self._key_press.get(newest, now)
            x0, y0 = g.x + 254, g.y + 19
            d.rounded_rectangle((x0, y0, x0 + max(3, int(48 * min(1.0, hold / 1.2))),
                                 y0 + 3), 1, fill=glow + (235,))
            count, count_col = f"{len(held)} HELD", TEXT_DIM
            d.line((g.x + 50, g.y + 5, g.x + 50, g.y + g.h - 5),
                   fill=accent + (110,))
        else:
            # a released key lingers a moment, its underline draining away, so
            # the banner never blanks between two taps
            up = self._key_up.get(self._ban_key) if self._ban_key else None
            if up is not None and now - up < 0.8:
                text = fit(key_label(self._ban_key), self._f_cap, 60)
                self._tc.draw(img, (g.x + 58, ink_mid(self._f_cap, text, g.y + 6,
                                                      g.y + g.h - 9)),
                              text, self._f_cap, TEXT_FAINT)
                frac = 1.0 - (now - up) / 0.8
                d.rounded_rectangle((g.x + 58, g.y + g.h - 10,
                                     g.x + 58 + max(2, int(46 * frac)),
                                     g.y + g.h - 7), 1, fill=accent + (120,))
            else:
                self._tc.draw(img, (g.x + 58, ink_mid(self._f_cap, "PRESS ANY KEY",
                                                      g.y + 4, g.y + g.h - 2)),
                              "PRESS ANY KEY", self._f_cap, TEXT_FAINT)
                # a caret blinks after the hint, so an idle banner still breathes
                blink = 0.5 + 0.5 * math.sin(now * 5.0)
                bx = g.x + 58 + int(self._f_cap.getlength("PRESS ANY KEY")) + 6
                d.rectangle((bx, g.y + 10, bx + 2, g.y + 18),
                            fill=accent + (int(40 + 150 * blink),))
            count, count_col = "IDLE", TEXT_FAINT
        self._tc.draw(img, (g.x + g.w - 10 - self._f_stat.getlength(count),
                            ink_mid(self._f_stat, count, g.y + 4, g.y + 16)),
                      count, self._f_stat, count_col)

    def _mouse_live(self, img, d):
        """The two mouse buttons: disc, click ring, sparks and the tally.

        A press fills the disc and lets a ring and five sparks travel outwards;
        a hold keeps the disc pulsing so a button that is still down is obvious
        at a glance. Both cards are clamped inside their own panel, so nothing
        spills onto the backdrop.
        """
        now = self.time
        for btn, g, acc in (("L", HUD_L, "accent_cpu"),
                            ("R", HUD_R, "accent_gpu")):
            accent = hex_rgb(getattr(self.cfg, acc), ACCENT_CYAN)
            cx, cy = g.x + 24, g.y + 22
            down = btn in self.mouse_down
            t0 = self._mouse_press.get(btn)
            if t0 is not None:
                t = now - t0
                if t < MOUSE_RIPPLE:
                    p = t / MOUSE_RIPPLE
                    r = 13 + 7 * (1 - (1 - p) ** 2)
                    d.ellipse((cx - r, cy - r, cx + r, cy + r),
                              outline=mix(accent, (255, 255, 255), 0.2)
                              + (int(160 * (1 - p) ** 1.5),), width=1)
                    # sparks ride the ring outwards, then die with it
                    a = int(170 * max(0.0, 1.0 - t / 0.45))
                    if a > 0:
                        rr = 13 + 18 * t
                        for i in range(5):
                            ang = 0.55 + i * 1.2566
                            sx = cx + math.cos(ang) * rr
                            sy = cy + math.sin(ang) * rr
                            d.ellipse((sx - 1, sy - 1, sx + 1, sy + 1),
                                      fill=mix(accent, (255, 255, 255), 0.4)
                                      + (a,))
            if down:
                pulse = 0.5 + 0.5 * math.sin(now * 7.0)
                d.ellipse((cx - 13, cy - 13, cx + 13, cy + 13),
                          fill=mix(accent, (255, 255, 255), 0.10) + (240,))
                r = 15 + 2 * pulse
                d.ellipse((cx - r, cy - r, cx + r, cy + r),
                          outline=accent + (int(60 + 120 * pulse),), width=1)
                ink = (9, 12, 19)
            else:
                # a released button pulls one ring back into the disc: the
                # click has a tail instead of stopping dead
                up = self._mouse_up.get(btn)
                if up is not None:
                    t = now - up
                    if t < 0.26:
                        r = 13 + 6 * max(0.0, 1.0 - t / 0.26)
                        d.ellipse((cx - r, cy - r, cx + r, cy + r),
                                  outline=accent + (int(120 * (1 - t / 0.26)),),
                                  width=1)
                ink = mix(accent, (255, 255, 255), 0.25)
            f = self._f_clock
            self._tc.draw(img, (cx - f.getlength(btn) / 2.0,
                                ink_mid(f, btn, cy - 13, cy + 13)), btn, f, ink)
            roll = self.num_click_l if btn == "L" else self.num_click_r
            roll.draw(img, g.x + g.w - 8 - roll.width(), g.y + 13)

    def _keys_live(self, img, d):
        """The caps that are down, their halos and the tray's scanner line.

        Halos are painted first so the neighbouring caps cover whatever spills
        over their edges; a press then reads as one cap lighting while the rest
        of the field stays put.
        """
        accent = hex_rgb(self.cfg.accent_cpu, ACCENT_CYAN)
        lit = mix(accent, (255, 255, 255), 0.10)
        # a dark accent still has to read as "pressed": flip the legend to white
        ink = (8, 11, 18) if sum(lit) >= 330 else TEXT
        now = self.time

        # one faint row travelling down the field: the panel is idle far more
        # often than not, and this is the one pixel of motion that says so
        tray = KB_TRAY
        sy = tray.y + 5 + (now * 26.0) % (tray.h - 10)
        d.line((tray.x + 4, sy, tray.x + tray.w - 4, sy), fill=accent + (16,))

        for token, text, (x0, y0, x1, y1) in KEY_CAPS:
            t0 = self._key_press.get(token)
            if t0 is None:
                continue
            t = now - t0
            if t < CAP_RIPPLE:
                p = t / CAP_RIPPLE
                e = 1 + int(round(3 * (1 - (1 - p) ** 2)))
                d.rounded_rectangle((x0 - e, y0 - e, x1 + e, y1 + e),
                                    self._key_radius + e,
                                    outline=lit + (int(130 * (1 - p)),), width=1)
            if token in self.keys_down:
                pulse = 0.5 + 0.5 * math.sin(now * 6.0)
                d.rounded_rectangle((x0 - 1, y0 - 1, x1 + 1, y1 + 1),
                                    self._key_radius + 1,
                                    outline=lit + (int(40 + 60 * pulse),), width=1)

        for token, text, (x0, y0, x1, y1) in KEY_CAPS:
            held = token in self.keys_down
            t0 = self._key_press.get(token)
            up = self._key_up.get(token)
            since = None if t0 is None else now - t0
            fade = 0.0 if up is None else 1.0 - (now - up) / KB_FLASH
            if not held and fade <= 0.0:
                continue
            # press depth 0..1: the cap sinks quickly, then springs back out
            # with one small overshoot once the key comes up
            if held:
                depth = min(1.0, 1.0 - math.exp(-(since or 0.0) * 26.0))
            else:
                r = now - up
                depth = max(-0.4, math.exp(-r * 16.0) * math.cos(r * 34.0))
            ins = 1 if depth > 0.45 else 0
            alpha = 255 if held else int(170 * fade)
            d.rounded_rectangle((x0 + ins, y0 + ins, x1 - ins, y1 - ins),
                                self._key_radius,
                                fill=mix(lit, (255, 255, 255),
                                         max(0.0, depth) * 0.16) + (alpha,))
            if held:
                d.rounded_rectangle((x0, y0, x1, y1), self._key_radius,
                                    outline=mix(lit, (255, 255, 255), 0.55)
                                    + (255,), width=1)
                # a light sweep crossing the cap: the key is still down
                if x1 - x0 > 6 and since is not None:
                    sx = int(x0 + 2 + ((since * 0.9) % 1.0) * (x1 - x0 - 4))
                    d.line((sx, y0 + 2, sx, y1 - 2), fill=(255, 255, 255, 46))
                f = self._key_font(text, x1 - x0 - 2)
                self._tc.draw(img,
                              ((x0 + x1) / 2.0 - f.getlength(text) / 2.0,
                               ink_mid(f, text, y0, y1 + 1)),
                              text, f, ink)

    def _stream_live(self, img, d):
        """The rail: the last few presses, newest on top, plus the APM rate.

        Each entry slides in from the right and drains a bar over its lifetime,
        so the rail reads as a short history rather than a decorative list.
        """
        g = HUD_STREAM
        accent = hex_rgb(self.cfg.accent_cpu, ACCENT_CYAN)
        now = self.time
        rows = [(tok, t) for tok, t in self._stream if now - t < STREAM_LIFE]
        rows = rows[-STREAM_ROWS:]
        x0, x1 = g.x + 7, g.x + g.w - 7
        for i, (token, t) in enumerate(reversed(rows)):
            age = now - t
            fade = max(0.0, 1.0 - age / STREAM_LIFE)
            appear = min(1.0, age * 10.0)
            y = g.y + 21 + i * STREAM_GAP
            bx = int(x0 + 6 * (1.0 - appear))
            if i == 0:
                d.rounded_rectangle((bx, y + 1, x1, y + 13), 5,
                                    fill=(255, 255, 255, int(18 * fade)),
                                    outline=mix(accent, (255, 255, 255), 0.25)
                                    + (int(200 * fade),), width=1)
                ink = TEXT
            else:
                d.rounded_rectangle((bx, y + 1, x1, y + 13), 5,
                                    outline=(255, 255, 255, int(26 * fade)),
                                    width=1)
                ink = TEXT_DIM if fade > 0.55 else TEXT_FAINT
            f = self._f_key
            text = fit(key_label(token), f, 62)
            self._tc.draw(img, (bx + 6, ink_mid(f, text, y + 1, y + 13)),
                          text, f, ink)
            # the drain bar: a press fades out of the rail over STREAM_LIFE
            d.rectangle((bx + 6, y + 11, bx + 6 + int((x1 - bx - 12) * fade),
                         y + 12), fill=accent + (int(120 * fade),))

        apm = str(len(self._press_log))
        f = self._f_clock
        self._tc.draw(img, (g.x + g.w - 8 - f.getlength(apm), g.y + 91), apm, f,
                      mix(accent, (255, 255, 255), 0.2))
        frac = min(1.0, len(self._press_log) / 240.0)
        d.rounded_rectangle((g.x + 8, g.y + 106,
                             g.x + 8 + max(2, int((g.w - 16) * frac)), g.y + 108),
                            1, fill=mix(accent, (255, 255, 255), 0.2) + (220,))

    def _vinyl_static(self, img, back, c):
        """Bake the scene's resting parts: sleeve tint, card seat and shadow.

        The card itself is only a dark seat and a drop shadow now -- the sleeve
        covers it, and the single rim that frames it is drawn with the sleeve so
        it always sits on top of the art.
        """
        theme = self._theme_rgb or (74, 96, 132)
        base = ImageEnhance.Brightness(back).enhance(
            max(0.0, 0.82 * c.brightness))
        # the sleeve colour, as a wash that gathers towards the bottom so the
        # header stays quiet while the art and the meter sit in colour
        wash = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        wd = ImageDraw.Draw(wash)
        for y in range(H):
            t = y / float(H - 1)
            wd.line((0, y, W, y), fill=theme + (int(24 + 104 * (t ** 1.5)),))
        img.paste(Image.alpha_composite(base.convert("RGBA"), wash)
                  .convert("RGB"), (0, 0))

        d = ImageDraw.Draw(img, "RGBA")
        x0, y0 = VINYL_X0, VINYL_Y0
        x1, y1 = x0 + VINYL_W - 1, y0 + VINYL_H - 1
        # a soft drop shadow, so the card sits on the scene, not on top of it
        for k in (8, 5, 2):
            d.rounded_rectangle((x0 - k, y0 - k + 3, x1 + k, y1 + k + 3),
                                radius=VINYL_RADIUS + k,
                                outline=(0, 0, 0, 26))
        d.rounded_rectangle((x0 - 2, y0 - 2, x1 + 2, y1 + 2),
                            radius=VINYL_RADIUS + 2, fill=(9, 10, 13, 168))

    def _chrome_led(self, img, d):
        """The unlit cells, which are the LED face's texture; baked, they are free."""
        for i in range(BANDS):
            x = int(SPEC_X0 + i * SPEC_PITCH + (SPEC_PITCH - SPEC_CELL) / 2)
            for r in range(SPEC_ROWS):
                y = SPEC_BOT - (r + 1) * SPEC_ROW + 1
                d.rectangle((x, y, x + SPEC_CELL - 1, y + SPEC_ROW - 2),
                            fill=(255, 255, 255, 13))

    def _chrome_grid(self, img, d):
        """Baked dB lines, so a style that draws no cells still carries a scale."""
        for frac in (0.2, 0.4, 0.6, 0.8):
            y = SPEC_BOT - int(frac * (SPEC_BOT - SPEC_TOP))
            d.line((SPEC_X0, y, SPEC_X1, y), fill=(255, 255, 255, 12))

    def _spectrum_bars(self, img, d):
        """The bars: the one part of a spectrum frame that is not baked.

        Every height is quantised to 2 px, and the LED face is already aligned to
        the 10 px row grid, so a band that does not cross a step this frame costs
        no bandwidth at all -- which is what keeps the mode inside the link.
        """
        _, bars = STYLES.get((self.cfg.spectrum_style or DEFAULT_STYLE).lower(),
                             STYLES[DEFAULT_STYLE])
        accent = hex_rgb(self.cfg.accent_cpu, ACCENT_CYAN)
        getattr(self, bars)(img, d, self.spectrum_bands, self.spectrum_peaks, accent)

    def _spec_led(self, img, d, bands, peaks, accent):
        """One square per row: solid when lit, and the top cell whitened."""
        hot = mix(accent, (255, 255, 255), 0.42)
        for i, level in enumerate(bands):
            x = int(SPEC_X0 + i * SPEC_PITCH + (SPEC_PITCH - SPEC_CELL) / 2)
            lit = max(0, min(SPEC_ROWS, int(round(level * SPEC_ROWS))))
            for r in range(lit):
                y = SPEC_BOT - (r + 1) * SPEC_ROW + 1
                d.rectangle((x, y, x + SPEC_CELL - 1, y + SPEC_ROW - 2),
                            fill=(hot if r == lit - 1 else accent) + (255,))

    def _spec_peak(self, img, d, bands, peaks, accent):
        """Flat bars with a cap on the recent maximum; amber near full scale."""
        bar = mix(accent, (12, 16, 24), 0.34)
        span = SPEC_BOT - SPEC_TOP
        for i, level in enumerate(bands):
            x = int(SPEC_X0 + i * SPEC_PITCH + (SPEC_PITCH - SPEC_BAR) / 2)
            h = (int(level * span) // 2) * 2
            if h:
                d.rectangle((x, SPEC_BOT - h, x + SPEC_BAR - 1, SPEC_BOT),
                            fill=bar + (255,))
            ph = (int(peaks[i] * span) // 2) * 2
            if ph > h + 2:
                cap = ACCENT_AMBER if peaks[i] > 0.88 else accent
                d.rectangle((x, SPEC_BOT - ph, x + SPEC_BAR - 1, SPEC_BOT - ph + 2),
                            fill=cap + (255,))

    def _spec_sym(self, img, d, bands, peaks, accent):
        """A flat bar mirrored about the centre line, capped at both outer ends.

        The plain colour is the point: keeping the same tone everywhere means a
        band that grows only paints the two rows it just exposed, so the mirrored
        shape costs little more than the one-sided peak bars.
        """
        body = mix(accent, (12, 16, 24), 0.34)
        cap = mix(accent, (255, 255, 255), 0.42)
        span = SPEC_BOT - SPEC_TOP
        for i, level in enumerate(bands):
            h = (int(level * span) // 2) * 2              # both halves together
            if not h:
                continue
            r = h // 2
            x = int(SPEC_X0 + i * SPEC_PITCH + (SPEC_PITCH - SPEC_BAR) / 2)
            d.rectangle((x, SPEC_MID - r, x + SPEC_BAR - 1, SPEC_MID - 1),
                        fill=body + (255,))
            d.rectangle((x, SPEC_MID, x + SPEC_BAR - 1, SPEC_MID + r - 1),
                        fill=body + (255,))
            d.rectangle((x, SPEC_MID - r, x + SPEC_BAR - 1, SPEC_MID - r + 1),
                        fill=cap + (255,))
            d.rectangle((x, SPEC_MID + r - 2, x + SPEC_BAR - 1, SPEC_MID + r - 1),
                        fill=cap + (255,))

    def _spec_grad(self, img, d, bands, peaks, accent):
        """A one-sided bar whose colour is a gradient measured from the baseline."""
        ramp = spec_ramp(accent)
        span = SPEC_BOT - SPEC_TOP
        for i, level in enumerate(bands):
            h = (int(level * span) // 2) * 2
            if not h:
                continue
            x = int(SPEC_X0 + i * SPEC_PITCH + (SPEC_PITCH - SPEC_BAR) / 2)
            x1 = x + SPEC_BAR - 1
            for y in range(SPEC_BOT - h + 1, SPEC_BOT + 1):
                d.line((x, y, x1, y), fill=ramp[SPEC_BOT - y] + (255,))

    def _spec_line(self, img, d, bands, peaks, accent):
        """A thin polyline through the band centres, with no fill beneath it."""
        col = mix(accent, (255, 255, 255), 0.25)
        span = SPEC_BOT - SPEC_TOP
        pts = [(int(SPEC_X0 + (i + 0.5) * SPEC_PITCH),
                max(SPEC_TOP + 1, SPEC_BOT - int(level * span)))
               for i, level in enumerate(bands)]
        d.line(pts, fill=col + (255,), width=2)

    def _spec_area(self, img, d, bands, peaks, accent):
        """The polyline silhouette, filled down to the rail with the height ramp.

        Filling each band's own column means the pixels under the line are the
        same colour two frames running; only the top edge moves, so a curve that
        shifts paints a couple of rows and not the mountain under it.
        """
        ramp = spec_ramp(accent)
        edge = mix(accent, (255, 255, 255), 0.55)
        span = SPEC_BOT - SPEC_TOP
        for i, level in enumerate(bands):
            top = SPEC_BOT - int(level * span)
            x0, x1 = spec_x(i), spec_x(i + 1) - 1
            for y in range(top, SPEC_BOT + 1):
                d.line((x0, y, x1, y), fill=ramp[SPEC_BOT - y] + (255,))
        pts = [(int(SPEC_X0 + (i + 0.5) * SPEC_PITCH),
                max(SPEC_TOP + 1, SPEC_BOT - int(level * span)))
               for i, level in enumerate(bands)]
        d.line(pts, fill=edge + (255,), width=2)

    def _spec_dots(self, img, d, bands, peaks, accent):
        """A column of round dots per band; a louder band lights more of them."""
        dot, gap = 3, 6
        span = SPEC_BOT - SPEC_TOP
        rows = span // gap
        hot = mix(accent, (255, 255, 255), 0.42)
        r = dot // 2
        for i, level in enumerate(bands):
            cx = int(SPEC_X0 + (i + 0.5) * SPEC_PITCH)
            lit = int(round(level * rows))
            for k in range(lit):
                cy = SPEC_BOT - r - k * gap
                d.ellipse((cx - r, cy - r, cx + r, cy + r),
                          fill=(hot if k == lit - 1 else accent) + (255,))

    def _spec_fine(self, img, d, bands, peaks, accent):
        """Narrow columns with wide gaps and a 1 px bright head."""
        w = 3
        body = mix(accent, (12, 16, 24), 0.30)
        head = mix(accent, (255, 255, 255), 0.50)
        span = SPEC_BOT - SPEC_TOP
        for i, level in enumerate(bands):
            h = (int(level * span) // 2) * 2
            if not h:
                continue
            x = int(SPEC_X0 + i * SPEC_PITCH + (SPEC_PITCH - w) / 2)
            x1 = x + w - 1
            d.rectangle((x, SPEC_BOT - h + 1, x1, SPEC_BOT), fill=body + (255,))
            d.rectangle((x, SPEC_BOT - h + 1, x1, SPEC_BOT - h + 1),
                        fill=head + (255,))

    # ----------------------------------------------------------- vinyl lyric --
    def _vinyl_live(self, img, d):
        """Draw the record scene's moving parts, back to front."""
        self._vinyl_bg(img, d)
        self._vinyl_label(img, d)
        self._vinyl_rows(img)

    def _vinyl_bg(self, img, d):
        """The selected spectrum style, full height and faded into the backdrop.

        The panel's own bar painter is reused on its own layer and the whole
        layer is then faded, so every switchable style reads here without a
        second set of painters -- and the motion spans the panel instead of a
        strip too thin to see. Drawn first, it sits under the sleeve and type.
        """
        style = (self.cfg.spectrum_style or DEFAULT_STYLE).lower()
        _, bars = STYLES.get(style, STYLES[DEFAULT_STYLE])
        lay = self._vinyl_bg_layer
        if lay is None:
            lay = self._vinyl_bg_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        else:
            lay.paste((0, 0, 0, 0), (0, 0, W, H))
        accent = hex_rgb(self.cfg.accent_cpu, ACCENT_CYAN)
        # the backdrop copy is faded on its way in, so it starts lighter than
        # the strip version: the lift brightens the bars without making the
        # whole layer more opaque and dulling the scene behind them
        accent = mix(accent, (255, 255, 255), VINYL_BG_LIFT)
        getattr(self, bars)(lay, ImageDraw.Draw(lay, "RGBA"),
                            self.spectrum_bands, self.spectrum_peaks, accent)
        lay.putalpha(lay.getchannel("A").point(_alpha_lut(VINYL_BG_ALPHA)))
        img.paste(lay, (0, 0), lay)

    def _vinyl_label(self, img, d):
        """The sleeve, fixed on the left: one paste, no rotation."""
        if self._label is None:
            return
        img.paste(self._label, (VINYL_X0, VINYL_Y0), self._label)
        # the card's only decoration: one black rim, drawn after the art so it
        # stays crisp over the corners
        d.rounded_rectangle((VINYL_X0 - 2, VINYL_Y0 - 2,
                             VINYL_X0 + VINYL_W + 1, VINYL_Y0 + VINYL_H + 1),
                            radius=VINYL_RADIUS + 2,
                            outline=(6, 7, 10, 235), width=2)

    def _vinyl_face(self, size):
        """The lyric face at ``size``, cached per face name and size."""
        key = (self._face_key, size)
        f = self._faces.get(key)
        if f is None:
            if len(self._faces) > 8:
                self._faces.clear()
            f = self._faces[key] = _face_for(self._face_key, size)
        return f

    def _vinyl_row(self, txt, alpha, full=False):
        """One lyric row as a cached RGBA tile, plus where its ink starts.

        ``full`` keeps the whole sentence rather than fitting it to the column;
        the live row uses it so a line too long for the panel can slide sideways
        and show its tail instead of dying in an ellipsis.
        """
        color = hex_rgb(getattr(self.cfg, "lyrics_color", "#eef3fb"),
                        (238, 243, 251))
        glow = bool(getattr(self.cfg, "lyrics_glow", True))
        # alpha is bucketed: during the slide it varies every frame, and one
        # cache entry per 12/255 step is plenty for the eye on this panel
        a = max(0, min(255, (int(alpha) // 12) * 12))
        key = (txt, self._face_key, a, color, glow, full)
        got = self._rows.get(key)
        if got is not None:
            return got
        f = self._vinyl_face(LYR_SIZE)
        if not full:
            txt = fit(txt, f, LYR_X1 - LYR_X0)
        pad = LYRIC_PAD + (3 if glow else 0)
        b = f.getbbox(txt, stroke_width=1)
        w = max(1, int(math.ceil(f.getlength(txt))) + 2 * pad)
        h = max(1, b[3] - b[1] + 2 * pad)
        o = (pad - b[0], pad - b[1])
        ink = Image.new("L", (w, h), 0)
        ImageDraw.Draw(ink).text(o, txt, font=f, fill=255)
        # the face is a thin rounded one, so a little weight is added by carrying
        # its 1 px rim in the glyph's own colour at part alpha: strokes thicken
        # by well under a pixel and the letterform still keeps its own contours,
        # which is the middle ground between the bare face and faux bold
        bold = Image.new("L", (w, h), 0)
        ImageDraw.Draw(bold).text(o, txt, font=f, fill=255,
                                  stroke_width=1, stroke_fill=255)
        edge = ImageChops.subtract(bold, ink).point(_alpha_lut(LYR_WEIGHT_ALPHA))
        ink = ImageChops.lighter(ink, edge)
        lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        if glow:
            # a halo, not a bloom: at full strength the blur alone matches the
            # glyph's own brightness, and without the old dark rim to sit on it
            # the row read as soft-edged instead of bold
            g = Image.new("RGBA", (w, h), color + (0,))
            g.putalpha(ink.filter(ImageFilter.GaussianBlur(1.4))
                       .point(_alpha_lut(LYR_GLOW_ALPHA)))
            lay = Image.alpha_composite(lay, g)
        face = Image.new("RGBA", (w, h), color + (0,))
        face.putalpha(ink)
        lay = Image.alpha_composite(lay, face)
        lay.putalpha(lay.getchannel("A").point(_alpha_lut(a)))
        got = (lay, o[1], b[3] - b[1])
        if len(self._rows) > 64:
            self._rows.clear()
        self._rows[key] = got
        return got

    def _vinyl_row_at(self, img, txt, alpha, cy, full=False, t0=0.0):
        """Paste one row centred on ``cy``, clipped to the lyric window.

        A settled row that is wider than the column is not fitted: it ping-pongs
        across the overhang, holding at each end, which is what lets the whole
        line be read without leaving the three-row layout.
        """
        if not txt or alpha <= 6:
            return
        tile, dy, ink_h = self._vinyl_row(txt, alpha, full)
        col = LYR_X1 - LYR_X0
        x = int(round((LYR_X0 + LYR_X1) / 2.0 - tile.width / 2.0))
        if full and tile.width > col:
            over = tile.width - col
            cycle = 2.0 * (LYR_MARQ_HOLD + LYR_MARQ_TRAVEL)
            t = (self.time - t0) % cycle
            if t < LYR_MARQ_HOLD:
                off = 0.0
            elif t < LYR_MARQ_HOLD + LYR_MARQ_TRAVEL:
                off = over * (t - LYR_MARQ_HOLD) / LYR_MARQ_TRAVEL
            elif t < 2.0 * LYR_MARQ_HOLD + LYR_MARQ_TRAVEL:
                off = over
            else:
                off = over * (1.0 - (t - 2.0 * LYR_MARQ_HOLD
                                     - LYR_MARQ_TRAVEL) / LYR_MARQ_TRAVEL)
            x = int(round(LYR_X0 - off))
        y = int(round(cy - ink_h / 2.0 - dy))
        # the crop is measured against where the tile would land before it is
        # clamped to the column: a marquee tile starts left of the window, and
        # using the clamped x for the right edge would collapse the slice
        px = x
        x0, x1 = 0, tile.width
        y0, y1 = 0, tile.height
        if px < LYR_X0:
            x0, x = LYR_X0 - px, LYR_X0
        if px + tile.width > LYR_X1:
            x1 = LYR_X1 - px
        if y < LYR_ROW_TOP:
            y0, y = LYR_ROW_TOP - y, LYR_ROW_TOP
        if y + tile.height > LYR_ROW_BOT:
            y1 = LYR_ROW_BOT - y
        if y1 <= y0 or x1 <= x0:
            return
        if x0 or y0 or x1 != tile.width or y1 != tile.height:
            tile = tile.crop((x0, y0, x1, y1))
        img.paste(tile, (x, y), tile)

    def _vinyl_rows(self, img):
        """Keep three lines on stage: the live one centred, its neighbours dim.

        When the live line changes the outgoing stack is kept and both stacks
        travel one row together -- the old one up, the new one into place -- so
        the pair reads as a reel rather than a cross-fade. ``lyric_scroll`` is
        LyricState's fixed-length travel clock, which is what keeps short and
        long lines moving at the same pace.
        """
        stack = [self.lyric_prev, self.lyric_text, self.lyric_next]
        if stack != self._car:
            if stack[1] and stack[1] != self._car[1]:
                self._car_old = list(self._car)
                # the marquee clock belongs to the line, not the panel: the new
                # line starts its hold when it swaps in, and the outgoing one
                # keeps sliding from where it was for the half-second it fades
                self._row_t0_old, self._row_txt_old = self._row_t0, self._row_txt
                self._row_t0, self._row_txt = self.time, stack[1]
            self._car = stack
        p = max(0.0, min(1.0, float(self.lyric_scroll)))
        e = 1.0 - (1.0 - p) ** 3
        op = max(0.3, min(1.0, float(self.cfg.lyrics_opacity)))
        cur_a = 255 * min(1.0, 0.55 + 0.75 * op)
        adj_a = 255 * min(0.60, 0.85 * op)
        # the outgoing stack only makes sense while its rows still match the
        # incoming one; a jump (track change, skipped lines) drops it whole
        joined = (self._car_old[1] == self._car[0]
                  and self._car_old[2] == self._car[1])
        if p < 1.0 and joined:
            for slot, txt in enumerate(self._car_old):
                cy = LYR_CY + (slot - 1) * LYR_STEP - e * LYR_STEP
                # the row leaving the top of the reel fades faster than the
                # two that are still on stage, so the transient fourth line is
                # gone by the time it would crowd the header
                fade = (1.0 - e) if slot else (1.0 - e) ** 4
                self._vinyl_row_at(img, txt,
                                   (cur_a if slot == 1 else adj_a) * fade, cy,
                                   full=(slot == 1), t0=self._row_t0_old)
        for slot, txt in enumerate(self._car):
            cy = LYR_CY + (slot - 1) * LYR_STEP + (1.0 - e) * LYR_STEP
            fade = 1.0 if p >= 1.0 else (e ** 3 if slot == 2 else e)
            self._vinyl_row_at(img, txt,
                               (cur_a if slot == 1 else adj_a) * fade, cy,
                               full=(slot == 1), t0=self._row_t0)

    # ------------------------------------------------------------------ lyric
    def _lyric(self, img, d):
        """The current line over the top of the bars, at the panel's opacity.

        Drawing-time only: nothing here reaches the bake, so a new line costs no
        re-bake. The transparency has to come from a layer of its own -- an alpha
        in a *text* fill is ignored by ImageDraw's RGBA blend (measured: the
        glyph lands opaque), so each glyph is rasterised onto its own RGBA layer
        and pasted through that layer's alpha instead.
        """
        if not self.lyric_visible or not self.lyric_text:
            return
        base = int(round(255 * max(0.3, min(1.0, float(self.cfg.lyrics_opacity)))))
        t = max(0.0, min(1.0, float(self.lyric_t)))
        dur = max(1e-6, float(self.lyric_dur))
        eff = self.lyric_effect or "fade"
        # A cross-fade hands the outgoing line's opacity to the incoming one in
        # place; geom has no outgoing line at all, because its fragments fly in
        # from all over the panel and a whole sentence sitting behind them would
        # only muddy the shatter.
        if self.lyric_prev and t < 1.0 and eff != "geom":
            self._lyric_text(img, self.lyric_prev, None, int(base * (1.0 - t)), 0.0, dur)
        self._lyric_text(img, self.lyric_text, eff, base, t, dur)

    def _lyric_text(self, img, text, eff, base, t, dur):
        """Lay ``text`` out as one or two centred rows and draw its glyphs.

        A row wider than the band wraps onto a second band rather than being
        elided, so a full-length latin lyric is shown whole. Both rows share one
        reveal clock -- the glyph index runs on across the wrap -- so the
        sentence types itself out left to right, first row then second.
        """
        f = self._f_lyric
        lines = _wrap(text, f, SPEC_X1 - SPEC_X0)
        k = 0
        for i, txt in enumerate(lines):
            self._lyric_line(img, txt, eff, base, t, dur, k,
                             LYRIC_TOP + i * LYRIC_LINE_STEP)
            k += len(txt)

    def _lyric_cells(self, txt, band_top=LYRIC_TOP):
        """The row broken into one small RGBA layer per glyph.

        Returns ``(line_x, line_y, cells)``: the origin a plain
        ``draw.text((line_x, line_y), txt)`` would use, and, per glyph, its layer,
        the ``(dx, dy)`` offset of that layer's top-left from the origin, and the
        seat its group sits at. Every layer carries glow (optional), then its
        1 px dark rim, then the glyph on top, and its size follows the glyph's own
        ink box, so no face or size can clip. Memoised on text + face + colour +
        glow + band -- the key must carry all of those, or a switch (or the same
        text on the second row) would keep showing the old look.
        """
        f = self._f_lyric
        color = hex_rgb(getattr(self.cfg, "lyrics_color", "#eef3fb"), (238, 243, 251))
        glow = bool(getattr(self.cfg, "lyrics_glow", True))
        key = (txt, self._face_key, color, glow, band_top)
        got = self._lyr_cache.get(key)
        if got is not None:
            return got
        # the pad clears the 1 px rim; the glow needs its blur tail on top of it
        m = LYRIC_PAD + (3 if glow else 0)
        dark = tuple(int(c * 0.35) for c in color)
        cells = []
        adv = 0.0
        units = _seat_units(txt)
        for k, ch in enumerate(txt):
            bbox = f.getbbox(ch)
            if ch.isspace() or not bbox or (bbox[2] - bbox[0] <= 0
                                            and bbox[3] - bbox[1] <= 0):
                # blank: a fully transparent 1x1 placeholder keeps the index
                # aligned with the glyph without rasterising an empty layer
                lay, dx, dy = Image.new("RGBA", (1, 1), (0, 0, 0, 0)), adv, 0
            else:
                w = bbox[2] - bbox[0] + 2 * m
                h = bbox[3] - bbox[1] + 2 * m
                o = (m - bbox[0], m - bbox[1])
                ink = Image.new("L", (w, h), 0)
                ImageDraw.Draw(ink).text(o, ch, font=f, fill=255)
                full = Image.new("L", (w, h), 0)
                ImageDraw.Draw(full).text(o, ch, font=f, fill=255,
                                          stroke_width=1, stroke_fill=255)
                ring = ImageChops.subtract(full, ink)
                lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                if glow:
                    g = Image.new("RGBA", (w, h), color + (0,))
                    g.putalpha(ink.filter(ImageFilter.GaussianBlur(1.2)))
                    lay = Image.alpha_composite(lay, g)
                r = Image.new("RGBA", (w, h), dark + (0,))
                r.putalpha(ring)
                lay = Image.alpha_composite(lay, r)
                face = Image.new("RGBA", (w, h), color + (0,))
                face.putalpha(ink)
                lay = Image.alpha_composite(lay, face)
                # the glyph's ink lands at (line_x + bbox[0], line_y + bbox[1])
                # were it drawn line-wide, so the layer sits m above/left of that
                dx, dy = adv + bbox[0] - m, bbox[1] - m
            cells.append((lay, dx, dy, _seat(txt, units[k])))
            adv += f.getlength(ch)
        line_x = int(SPEC_X0 + ((SPEC_X1 - SPEC_X0) - f.getlength(txt)) / 2)
        line_y = ink_mid(f, txt, band_top, band_top + LYRIC_H)
        got = (line_x, line_y, cells)
        if len(self._lyr_cache) > 16:
            self._lyr_cache.clear()
        self._lyr_cache[key] = got
        return got

    def _lyric_line(self, img, txt, eff, base, t, dur=0.0,
                    k_base=0, band_top=LYRIC_TOP):
        """One row typed in glyph by glyph, each glyph off its group's seat.

        ``eff`` None marks the outgoing row: it is already settled, so every
        glyph takes ``u = 1``. Otherwise ``u`` is the glyph's reveal progress and
        carries its opacity (``base * u``) and its 3 px rise; ``k_base`` is the
        glyph index this row starts at, so a wrapped pair reveals as one run.
        ``geom`` also cuts each still-moving glyph into three vertical shards that
        fly home from points scattered across the whole panel.
        """
        if not txt or base <= 0:
            return
        line_x, line_y, cells = self._lyric_cells(txt, band_top)
        settled = eff is None
        for i, (lay, dx, dy, seat) in enumerate(cells):
            k = k_base + i
            u = (1.0 if settled else
                 word_u(t, dur, k, LYRIC_GEOM_SLOW if eff == "geom" else 1.0))
            px = int(line_x + dx)
            py = int(line_y + dy + seat + int(round((1.0 - u) * LYRIC_RISE)))
            if eff == "geom" and u < 1.0:
                # The glyph breaks into three vertical shards; each starts from its
                # own hash-picked point on the panel and eases onto its seat. The
                # alpha floor keeps the fragments legible while they are furthest
                # out, and the paste is deliberately *not* clipped to the overlay
                # window -- the flight is a full-panel move, so it is allowed to
                # cross the bars and the top bar on its way home.
                #
                # The path runs on a smoothstep rather than the reveal's own decay:
                # it leaves the gate unhurried, hangs a beat in mid-panel and then
                # glides into place, which is what makes the flight read as a slow
                # non-linear drift instead of a snap. The opacity rides the same
                # curve, so the shard blooms exactly as it slows down.
                p = u * u * (3.0 - 2.0 * u)
                a = int(base * (LYRIC_GEOM_FLOOR + (1.0 - LYRIC_GEOM_FLOOR) * p))
                if a <= 0:
                    continue
                ease = 1.0 - p
                w = lay.width
                for bi in range(3):
                    s0 = int(round(w * bi / 3.0))
                    s1 = max(s0 + 1, int(round(w * (bi + 1) / 3.0)))
                    strip = lay.crop((s0, 0, s1, lay.height))
                    strip.putalpha(strip.getchannel("A").point(_alpha_lut(a)))
                    jx, jy = _shatter(txt, k, bi, px + s0, py)
                    img.paste(strip, (px + s0 + int(round(jx * ease)),
                                      py + int(round(jy * ease))), strip)
                continue
            a = int(base * u)
            if a <= 0:
                continue
            _paste_overlay(img, self._tinted_glyph(lay, a), px, py)

    def _tinted_glyph(self, lay, a):
        """A glyph layer carrying ``a``/255 opacity, cached per layer and alpha.

        A settled line repeats the same composites every frame at a constant
        opacity, and copying + ``point()``-scaling an RGBA layer per glyph per
        frame was the single largest cost in a 300 fps frame. The layer itself
        is kept in the entry as well, so its ``id`` cannot be recycled while the
        entry is alive.
        """
        key = (id(lay), a)
        hit = self._glyphs.get(key)
        if hit is not None and hit[0] is lay:
            return hit[1]
        one = lay.copy()
        one.putalpha(one.getchannel("A").point(_alpha_lut(a)))
        if len(self._glyphs) > 400:
            self._glyphs.clear()
        self._glyphs[key] = (lay, one)
        return one

    def _labels_layer(self):
        """The captions as one transparent layer, baked once.

        They have to sit above the pools, so they cannot live in the static
        chrome; but their text and colours never move either, so drawing them
        on every frame spent a fifth of the frame budget on six strings. A
        single masked paste replaces that, and the cache is dropped whenever
        the chrome is re-baked (config or layout change).
        """
        if self._labels_img is None:
            lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            self._labels(ImageDraw.Draw(lay))
            self._labels_img = lay
        return self._labels_img

    def _labels(self, d):
        """Card captions, baked into a layer so the pool never tints them."""
        items = (("cpu", "CPU", "accent_cpu", ACCENT_CYAN),
                 ("gpu", "GPU", "accent_gpu", ACCENT_VIOLET)) + tuple(
                     (k, lbl, acc, TEXT_DIM) for k, lbl, acc in BOTTOM)
        for key, label, accent, fallback in items:
            g = self.cards.get(key)
            if g is None:
                continue
            col = hex_rgb(getattr(self.cfg, accent), fallback) if accent else fallback
            d.text((g.x + PAD, g.y + 5), label, font=self._f_lbl, fill=col,
                   stroke_width=1, stroke_fill=TEXT_SHADOW)

    def _card(self, blur, img, g: Geo, radius):
        if self._plain:               # borderless: the picture is the frame
            return
        sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle(
            (g.x + 1, g.y + 4, g.x + g.w + 1, g.y + g.h + 4), radius, fill=(0, 0, 0, 120))
        sh = sh.filter(ImageFilter.GaussianBlur(6))
        img.paste(Image.alpha_composite(img.convert("RGBA"), sh).convert("RGB"), (0, 0))

        mask = self._round_mask(g, radius)
        img.paste(blur, (0, 0), mask)

        glass = max(0.0, self.cfg.glass)
        ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(ov).rounded_rectangle(g.box, radius,
                                             fill=(255, 255, 255, int(7 * glass)))
        ov.paste((255, 255, 255, 255), (0, 0),
                 ImageChops.multiply(mask, self._vgrad(int(7 * glass), 0)))
        # the card interior is pulled well down so the (light) type and the
        # coloured pools both sit on a dark base instead of fighting the bloom
        ov.paste((0, 0, 0, 255), (0, 0),
                 ImageChops.multiply(mask, self._vgrad(int(84 * glass),
                                                       int(118 * glass))))
        img.paste(Image.alpha_composite(img.convert("RGBA"), ov).convert("RGB"), (0, 0))

        self._sheen(img, g, radius, 9 * glass)
        for inset, top_a, bot_a in ((0, 150, 34), (1, 64, 16)):
            img.paste(Image.alpha_composite(
                img.convert("RGBA"),
                self._edge_layer(g, radius, inset, top_a, bot_a)).convert("RGB"), (0, 0))

    def _dial(self, back):
        """The plate behind the glass: the backdrop smoked down and drained of
        colour, over a gunmetal base. A case holds a dial, not a hole -- and
        because the base is neutral, the dial reads as the same instrument
        whatever gradient the user picked."""
        plate = Image.blend(ImageEnhance.Color(back).enhance(0.34),
                            Image.new("RGB", (W, H), DIAL_BASE), 0.5)
        return ImageEnhance.Brightness(plate).enhance(DIAL_DIM)

    def _case_ramp(self, g: Geo):
        """Vertical chrome ramp across a card, so the bezel catches the light at
        its own top edge and falls into shadow at its own bottom."""
        t = (np.arange(g.h, dtype=np.float32) / max(1.0, g.h - 1.0)) ** 1.5
        hi, lo = np.array(METAL_HI, np.float32), np.array(METAL_LO, np.float32)
        col = hi + (lo - hi) * t[:, None]
        return Image.fromarray(
            np.clip(np.repeat(col[:, None, :], g.w, axis=1), 0, 255).astype(np.uint8),
            "RGB")

    def _screw(self, img, cx, cy, r):
        """One slot-head screw, rasterised at 4x so a 5 px head still reads as a
        screw rather than a smudge."""
        s = self.MASK_SS
        n = int(2 * r) + 3
        tile = Image.new("RGBA", (n * s, n * s), (0, 0, 0, 0))
        td = ImageDraw.Draw(tile)
        c, rr = n * s / 2.0, r * s
        td.ellipse((c - rr, c - rr, c + rr, c + rr), fill=SCREW + (255,))
        td.ellipse((c - rr, c - rr, c + rr, c + rr),
                   outline=TEXT_SHADOW + (225,), width=max(1, s // 2))
        sl = rr * 0.62
        td.line((c - sl, c + sl, c + sl, c - sl),
                fill=TEXT_SHADOW + (235,), width=max(1, int(s * 1.1)))
        td.arc((c - rr * 0.68, c - rr * 0.68, c + rr * 0.68, c + rr * 0.68),
               166, 302, fill=(255, 255, 255, 165), width=s)
        tile = tile.resize((n, n), Image.LANCZOS)
        img.paste(tile, (int(round(cx - n / 2.0)), int(round(cy - n / 2.0))), tile)

    def _plate(self, img, back, g: Geo, b):
        """The instrument's nameplate: the same machined chrome as the cards.

        The status dot that pulses in the top bar then reads as the panel's
        power LED in a recessed window, which is what a bench instrument's
        plate looks like.
        """
        outer = self._round_mask(g, 0, 0)
        inner = self._round_mask(g, 0, b)
        img.paste(self._case_ramp(g), (g.x, g.y),
                  ImageChops.subtract(outer, inner).crop(g.box))
        img.paste(self._dial(back), (0, 0), inner)
        for inset, top_a, bot_a in ((0, 190, 18), (b - 1, 10, 118)):
            img.paste(Image.alpha_composite(
                img.convert("RGBA"),
                self._edge_layer(g, 0, inset, top_a, bot_a)).convert("RGB"), (0, 0))

    def _case(self, img, back, g: Geo, radius):
        """A case for a bench instrument, not a sheet of glass.

        Everything separating this face from the glass one is structural: the
        corners are square, the depth is built from a light-catching chrome
        bezel plus a chamfer instead of a blur, and the thing is visibly
        fastened -- four screws, one at each corner of the bezel. The dial
        behind the glass is the backdrop smoked down and drained of colour, so
        the frame stays metal whatever gradient the user picks.
        """
        if self._plain:               # borderless: the picture is the frame
            return
        b = CASE_BEZEL
        outer = self._round_mask(g, radius, 0)
        inner = self._round_mask(g, radius, b)

        sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(sh).rectangle(
            (g.x + 2, g.y + 4, g.x + g.w + 2, g.y + g.h + 4), fill=(0, 0, 0, 195))
        sh = sh.filter(ImageFilter.GaussianBlur(4))
        img.paste(Image.alpha_composite(img.convert("RGBA"), sh).convert("RGB"), (0, 0))

        dial = self._dial(back)
        img.paste(dial, (0, 0), inner)

        img.paste(self._case_ramp(g), (g.x, g.y),
                  ImageChops.subtract(outer, inner).crop(g.box))
        # the case edge, then the chamfer where the bezel drops into the glass;
        # both are one-sided, and that asymmetry is what reads as a machined bevel
        for inset, top_a, bot_a in ((0, 210, 14), (b - 1, 6, 155)):
            img.paste(Image.alpha_composite(
                img.convert("RGBA"),
                self._edge_layer(g, radius, inset, top_a, bot_a)).convert("RGB"), (0, 0))

        m = b / 2.0
        for cx, cy in ((g.x + m, g.y + m), (g.x + g.w - m, g.y + m),
                       (g.x + m, g.y + g.h - m), (g.x + g.w - m, g.y + g.h - m)):
            self._screw(img, cx, cy, 1.9)

    # ------------------------------------------------------------------ pool
    def _live_box(self, g: Geo):
        """The area the pool owns: the whole card for glass, the glass inside
        the bezel for quartz."""
        i = self._inset
        return (g.x + i, g.y + i, g.x + g.w - i, g.y + g.h - i)

    def _card_mask_np(self, key, g: Geo):
        """Card outline as a float 0..1 mask, cropped to the live box."""
        m = self._masks.get(key)
        if m is None:
            m = np.asarray(self._round_mask(g, self._radius, self._inset)
                           .crop(self._live_box(g)), np.float32) / 255.0
            self._masks[key] = m
        return m

    def _water(self, img, key, g: Geo, pct, theme):
        """Fill the glass of card ``g`` with liquid up to ``pct``%.

        The waterline is anti-aliased: a pixel's water coverage is the fraction
        of its square that falls below the surface, so the wave reads as a
        smooth curve instead of the staircase a hard threshold produces on a
        320 px panel. The crest is a separate soft highlight laid over the top
        of the body, which keeps the surface readable at a glance.

        Three motions say "liquid" rather than "filled rectangle": a swell that
        travels along the card, a slow beat the whole level rides, and a tilt
        that lags the level so the pool tips while it fills and settles after.

        Every term is a function of the *card* row or a stepped clock, never of
        the depth below the surface. If the shading moved with the surface, one
        level step would repaint the whole pool instead of the band at its edge.
        """
        pct = max(0.0, min(100.0, pct))
        if pct <= 0.35:
            return
        box = self._live_box(g)
        h, w = box[3] - box[1], box[2] - box[0]
        span = max(1.0, (h - 1.0) - 1.0)
        # Quantise the level: an unchanged pool must produce identical pixels,
        # otherwise every sub-pixel wobble dirties the entire liquid area and
        # the USB cost explodes.
        sy = float(round((h - 1.0) - span * pct / 100.0))
        # everything the pool reads is either the quantised waterline, the
        # stepped ripple clock or the stepped tilt, so a signature of those
        # pins the exact picture. Reuse it when nothing has advanced.
        ph = (int(self.time * WATER_HZ) % 4000) * WATER_STEP
        bob_tick = int(self.time * WATER_RISE)
        tilt_lvl = round(self._tilt.get(key, 0.0), 3)
        sig = (sy, ph, bob_tick, tilt_lvl, theme, box)
        hit = self._water_img.get(key)
        if hit is not None and hit[0] == sig:
            img.paste(hit[1], (box[0], box[1]))
            return
        if hit is not None and key not in self._water_allow:
            # over budget this frame: keep the previous pool picture and take
            # the new signature next time, so nothing is dropped permanently
            img.paste(hit[1], (box[0], box[1]))
            return
        yy = np.arange(h, dtype=np.float32)[:, None]
        xx = np.arange(w, dtype=np.float32)[None, :]
        lam2 = WATER_LAM * 0.52
        # one swell with a shorter one riding it: both travel the same way, so
        # the surface reads as flowing, at different speeds so it does not slide
        # along as a rigid shape
        ripple = (0.72 * np.sin(xx / WATER_LAM * 6.283 + ph)
                  + 0.28 * np.sin(xx / lam2 * 6.283 + ph * 1.55))
        bob = WATER_BOB * math.sin(bob_tick * 0.75)
        tilt = self._tilt.get(key, 0.0) * (xx / max(1.0, w - 1.0) * 2.0 - 1.0)
        surf = sy + bob + tilt + WATER_AMP * ripple
        depth = yy - surf                      # >= 0 below the waterline

        # coverage of row yy by water, ramped over one pixel -> edge AA
        cov = np.clip(depth + 0.5, 0.0, 1.0)
        grad = yy / float(h - 1)               # 0 at glass top, 1 at glass bottom
        a_body = (232.0 - 96.0 * grad) * cov / 255.0
        # the crest hugs the waterline and fades into the body, so it needs no
        # hard band of its own; brightening it over the short swell reads as
        # light catching moving water
        glint = 0.80 + 0.14 * np.sin(xx / lam2 * 6.283 + ph * 1.55 + 0.9)
        a_rim = glint * cov * np.clip(1.0 - depth / 1.7, 0.0, 1.0)

        a = a_rim + a_body * (1.0 - a_rim)
        # the body stays darker than the accent and deepens downwards: a light
        # fill would fight the white readouts that sit on top of it
        lip = np.array(mix(theme, (255, 255, 255), 0.80), np.float32)[None, None, :]
        deep = (np.array(mix(theme, (0, 0, 0), 0.46), np.float32)
                * (1.0 - grad[..., None])
                + np.array(mix(theme, (0, 0, 0), 0.66), np.float32)
                * grad[..., None])
        num = (lip * a_rim[..., None] + deep * (a_body * (1.0 - a_rim))[..., None])
        col = num / np.maximum(a, 1e-6)[..., None]
        a = (a * self._card_mask_np(key, g))[..., None]

        sub = np.asarray(img.crop(box), np.float32)
        patch = Image.fromarray(
            np.clip(sub * (1.0 - a) + col * a, 0, 255).astype(np.uint8), "RGB")
        img.paste(patch, (box[0], box[1]))
        self._water_img[key] = (sig, patch)

    # ------------------------------------------------------------- animation
    def step(self, dt):
        c = self.cfg
        self.time += dt
        k = 1 - math.exp(-dt * 4.0)
        for f in ("cpu", "gpu", "mem", "freq_cpu", "freq_gpu", "power", "cpu_power",
                  "gpu_power", "temp_gpu", "mem_used", "mem_total", "cpu_perf"):
            setattr(self.v, f, lerp(getattr(self.v, f), getattr(self.tgt, f), k))
        # byte rates: the sampler refreshes them once a second, so copy straight
        # through -- the top bar then updates on that same 1 Hz cadence
        self.v.net_down = self.tgt.net_down
        self.v.net_up = self.tgt.net_up
        self.v.fg_fps = self.tgt.fg_fps
        self.v.cpu_name = self.tgt.cpu_name
        self.v.gpu_name = self.tgt.gpu_name
        self.v.fg_app = self.tgt.fg_app
        self.v.host = self.tgt.host
        self.v.board = self.tgt.board
        self.v.cpu_cores = self.tgt.cpu_cores
        self.v.cpu_threads = self.tgt.cpu_threads

        # load meters: re-read the target on a slow cadence, then let a
        # critically damped spring glide the tip there (critically damped =
        # smooth and non-linear, with no overshoot or bounce)
        self._bar_acc += dt
        if self._bar_acc >= BAR_PERIOD:
            self._bar_acc = 0.0
            self._bar_tgt["cpu"] = self.v.cpu
            self._bar_tgt["gpu"] = self.v.gpu
        h = min(dt, 0.1)
        for key in ("cpu", "gpu"):
            pos = self.bar[key]
            vel = self._bar_v[key]
            vel += (BAR_OMEGA ** 2 * (self._bar_tgt[key] - pos)
                    - 2 * BAR_OMEGA * vel) * h
            pos += vel * h
            self._bar_v[key] = vel
            self.bar[key] = max(0.0, min(100.0, pos))

        # water has inertia: while a level is moving the surface tips towards the
        # far side, and once it stops the tilt decays away instead of snapping.
        # Sampled on the ripple's own clock, so the pool only changes WATER_HZ
        # times a second: one moved band per step is affordable, a shift on
        # every frame would re-send a band of tiles on every frame.
        tick = int(self.time * WATER_HZ)
        if tick != self._tick:
            self._tick = tick
            for key, pct in (("cpu", self.bar["cpu"]), ("gpu", self.bar["gpu"]),
                             ("mem", self.v.mem)):
                prev = self._lvl.get(key, pct)
                self._lvl[key] = pct
                want = (pct - prev) * WATER_HZ * WATER_SLOSH
                self._tilt[key] = lerp(self._tilt.get(key, 0.0),
                                       max(-WATER_TILT, min(WATER_TILT, want)),
                                       WATER_SETTLE)

        self._text_acc += dt
        if self._text_acc >= c.text_period:
            self._text_acc = 0.0
            self._refresh_text()
        self._fps_acc += dt
        if self._fps_acc >= c.fps_period:
            self._fps_acc = 0.0
            if self.v.fg_fps >= 1:
                self._hold_fps = f"{self.v.fg_fps:.0f}"
            self.num_fps.set(self._hold_fps)
        for n in self._nums:
            n.step(dt)

    def _refresh_text(self):
        v = self.v
        self.num_cpu.set(f"{v.cpu:.0f}")
        self.num_gpu.set(f"{v.gpu:.0f}")
        if v.freq_cpu:
            self._hold_fc = f"{v.freq_cpu / 1000:.2f}"
        if v.freq_gpu:
            self._hold_fg = f"{v.freq_gpu:.0f}"
        self.num_fc.set(self._hold_fc)
        self.num_fg.set(self._hold_fg)
        self.num_mem.set(f"{v.mem:.0f}%")
        self.num_pwr.set(f"{v.power:.0f}")
        self._cpu_short = short_cpu(v.cpu_name)
        self._gpu_short = short_gpu(v.gpu_name)
        self._board = v.board
        self._cores = core_label(v.cpu_cores, v.cpu_threads)

    # ---------------------------------------------------------------- render
    def render(self, dt):
        c = self.cfg
        # The record scene replaces the whole spectrum plate, so switching it on
        # or off (and starting a new track, whose sleeve retints the plate) is a
        # re-bake -- once per song, never per frame.
        want_vinyl = (c.mode == "spectrum" and bool(c.lyrics_enable)
                      and self.lyric_visible
                      and (getattr(c, "lyrics_style", "vinyl") or "vinyl")
                      == "vinyl")
        sig = (want_vinyl, self._theme_rgb) if want_vinyl else None
        if sig != self._vinyl_sig:
            self._vinyl_sig = sig
            self._vinyl_on = want_vinyl
            self._static = None
        if self._static is None:
            self._build_static()
        self.step(dt)
        # The frame is drawn into one buffer that is reused every time: at an
        # uncapped frame rate a fresh 320x170 RGBA copy per frame was hundreds of
        # allocations a second, and pasting the base into a warm buffer is a
        # plain blit with no allocator or GC work.
        img = self._work
        if img is None or img.size != self._static.size:
            img = self._work = self._static.copy()
        else:
            img.paste(self._static)
        c = self.cfg
        cpu_col = hex_rgb(c.accent_cpu, ACCENT_CYAN)
        gpu_col = hex_rgb(c.accent_gpu, ACCENT_VIOLET)
        mem_col = hex_rgb(c.accent_mem, ACCENT_CYAN)
        pwr_col = ramp(POWER_STOPS, self.v.power)

        d = ImageDraw.Draw(img, "RGBA")

        if c.mode == "spectrum":
            if self._vinyl_on:
                self._vinyl_live(img, d)
            else:
                # the bars are the only thing in this mode that is not baked
                self._spectrum_bars(img, d)
                # the lyric rides on top of them, and only when it is on
                if c.lyrics_enable and self.lyric_visible:
                    self._lyric(img, d)
        elif c.mode == "keys":
            # the banner, the mouse cards, the caps and the rail all move
            self._hud_live(img, d)

        # The pools fill next; every readout is then drawn on top of them.
        # A pool repaint costs a couple of milliseconds, and all three would
        # land on the same ripple tick, so the budget lets two of them through
        # per frame and rotates which two: each pool still refreshes at 4-6 Hz
        # (well above the eye's read of a slow slosh) but the frame cost never
        # carries three repaints plus a numeral roll at once.
        water_keys = ("cpu", "gpu", "mem")
        turn = self._water_turn % len(water_keys)
        self._water_allow = {water_keys[(turn + i) % len(water_keys)]
                             for i in range(2)}
        self._water_turn += 1
        for key, pct, theme in (("cpu", self.bar["cpu"], cpu_col),
                                ("gpu", self.bar["gpu"], gpu_col),
                                ("mem", self.v.mem, mem_col)):
            g = self.cards.get(key)
            if g is not None:
                self._water(img, key, g, pct, theme)

        for key, pct in (("cpu", self.v.cpu), ("gpu", self.v.gpu)):
            if pct > 80 and key in self.cards:
                pulse = 0.5 + 0.5 * math.sin(self.time * 3.0)
                col = ACCENT_RED if pct > 92 else ACCENT_AMBER
                a = int((pct - 80) / 20 * 55 * (0.6 + 0.4 * pulse))
                g, ins = self.cards[key], self._inset
                d.rounded_rectangle(
                    (g.x + ins, g.y + ins, g.x + g.w - ins, g.y + g.h - ins),
                    max(0, self._radius - ins),
                    outline=col + (min(a, 60),), width=2)

        labels = self._labels_layer()
        if labels is not None:
            img.paste(labels, (0, 0), labels)
        cpu_g, gpu_g = self.cards.get("cpu"), self.cards.get("gpu")
        if cpu_g is not None:
            self._big_card(d, img, cpu_g, self.num_cpu, self.num_fc, "GHz",
                           f"~{self.v.cpu_power:.0f} W" if c.show_watt else "",
                           TEXT_DIM, self._cpu_short)
            self._chip(d, img, cpu_g, "CPU", self._cores, TEXT_DIM)
        if gpu_g is not None:
            self._big_card(d, img, gpu_g, self.num_gpu, self.num_fg, "MHz",
                           f"~{self.v.gpu_power:.0f} W" if c.show_watt else "",
                           TEXT_DIM, self._gpu_short)
            self._chip(d, img, gpu_g, "GPU",
                       f"{self.v.temp_gpu:.0f}°C", ramp(TEMPERATURE_STOPS, self.v.temp_gpu))

        if "mem" in self.cards:
            g = self.cards["mem"]
            self.num_mem.draw(img, g.x + PAD, g.y + 17)
            sub = f"{self.v.mem_used:.0f}/{self.v.mem_total:.0f}G"
            self._tc.draw(img,
                          (g.x + g.w - PAD - self._f_unit.getlength(sub), g.y + 6),
                          sub, self._f_unit, TEXT_DIM, 1, TEXT_SHADOW)

        if "power" in self.cards:
            g = self.cards["power"]
            self.num_pwr.draw(img, g.x + PAD, g.y + 17)
            self._tc.draw(img, (g.x + PAD + self.num_pwr.width() + 3, g.y + 32),
                          "W", self._f_unit, pwr_col, 1, TEXT_SHADOW)

        if "fps" in self.cards:
            g = self.cards["fps"]
            self.num_fps.draw(img, g.x + PAD, g.y + 17)
            app = fit(self.v.fg_app or "—", self._f_app, g.w - PAD * 2)
            self._tc.draw(img, (g.x + PAD, g.y + 41), app, self._f_app,
                          TEXT_DIM, 1, TEXT_SHADOW)

        # the top bar is a plate in the quartz face and bare backdrop in glass,
        # so the band the text must stay inside is inset by the plate's bezel
        bo = PLATE_BEZEL if c.style == "quartz" else 0
        wtop, wbot = TOP_BAR.y + bo, TOP_BAR.y + TOP_BAR.h - bo
        # %I and %H are the same width, so dropping to 12-hour cannot squeeze the
        # rate readout in the middle (that one is ellipsised once it runs out of
        # room, so the clock must never grow)
        fmt = ("%H" if c.clock_24h else "%I") + (":%M:%S" if c.clock_seconds else ":%M")
        self.clock = time.strftime(fmt)
        cw = self._f_clock.getlength(self.clock)
        self._tc.draw(img, (TOP_BAR.x + TOP_BAR.w - cw - 14,
                            ink_mid(self._f_clock, self.clock, wtop, wbot)),
                      self.clock, self._f_clock, TEXT)

        # left corner carries the board model as the firmware reports it, e.g.
        # 'Z690M Snow Dream' -- the whole string, not just the chipset. Long ones
        # are ellipsised so the rate readout keeps a floor of room in the middle
        # instead of being squeezed away by the name.
        if (c.top_left or "board").lower() == "host":
            left_txt = self.v.host or "PC"
        else:
            left_txt = self._board or self.v.host or "PC"
        room = TOP_BAR.w - 24 - cw - (64 if c.show_net else 0)
        left_txt = fit(left_txt, self._f_host, room)
        self._tc.draw(img, (TOP_BAR.x + 2,
                            ink_mid(self._f_host, left_txt, wtop, wbot)),
                      left_txt, self._f_host, TEXT)

        if c.show_net:
            hw = self._f_host.getlength(left_txt)
            left = TOP_BAR.x + 6 + hw
            right = TOP_BAR.x + TOP_BAR.w - cw - 18
            net = fit(f"↓{rate(self.v.net_down)}/s ↑{rate(self.v.net_up)}/s",
                      self._f_net, right - left)
            self._tc.draw(img, ((left + right - self._f_net.getlength(net)) / 2.0,
                                ink_mid(self._f_net, net, wtop, wbot)),
                          net, self._f_net, TEXT_DIM)
        # the power lamp: green while all is well, amber when the spectrum is up
        # but the capture is not. The top bar is already full -- plate name, rate
        # readout, clock -- and the lamp is the only free indicator there, so the
        # fault rides on it instead of a second dot crowding the corner.
        spec_down = (c.mode == "spectrum"
                     and self.spec_state not in ("", "ok", "idle"))
        cx, cy = TOP_BAR.x + TOP_BAR.w - 8, TOP_BAR.y + 8
        a = int(120 + 135 * (0.5 + 0.5 * math.sin(self.time * 2.4)))
        d.ellipse((cx - 3, cy - 3, cx + 3, cy + 3),
                  fill=(ACCENT_AMBER if spec_down else ACCENT_GREEN) + (a,))

        return img

    def _chip(self, d, img, g: Geo, label, text, col):
        """Small readout sitting just right of the card's label."""
        x = g.x + PAD + self._f_lbl.getlength(label) + 5
        self._tc.draw(img, (x, g.y + 5), text, self._f_lbl, col, 1, TEXT_SHADOW)

    def _big_card(self, d, img, g: Geo, num_pct, freq_num, unit, rhs, rhs_col, spec):
        uw = self._f_unit.getlength(unit)
        vw = freq_num.width()
        fx = g.x + g.w - PAD - (vw + 3 + uw)
        freq_num.draw(img, fx, g.y + 4)
        self._tc.draw(img, (fx + vw + 3, g.y + 9), unit, self._f_unit,
                      TEXT_FAINT, 1, TEXT_SHADOW)

        num_pct.draw(img, g.x + PAD, g.y + 18)
        self._tc.draw(img, (g.x + PAD + num_pct.width() + 3, g.y + 34), "%",
                      self._f_sub, TEXT_DIM, 1, TEXT_SHADOW)
        # the right-hand readout is optional: an empty string means the panel
        # asked for the card without it, so nothing is drawn at all
        if rhs:
            self._tc.draw(img, (g.x + g.w - PAD - self._f_sub.getlength(rhs),
                                g.y + 34),
                          rhs, self._f_sub, rhs_col, 1, TEXT_SHADOW)
        # part name, tucked in directly under the readout and above the pool
        self._tc.draw(img, (g.x + PAD, g.y + 50),
                      fit(spec or "—", self._f_spec, g.w - PAD * 2),
                      self._f_spec, TEXT_DIM, 1, TEXT_SHADOW)

