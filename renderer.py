"""
Renderer abstraction inspired by notcurses.

Core concepts borrowed:
  - Cell: per-cell 24-bit RGB fg + bg color, independent of any global pair table
  - Plane: a sparse 2D framebuffer with (y, x, z) position; planes composite
  - Renderer: composites planes back-to-front and outputs to the terminal

On 256-color terminals the CursesRenderer maps RGB → xterm-256 cube and
caches color pairs dynamically.  On truecolor terminals it can optionally emit
ANSI SGR 38;2 / 48;2 sequences directly through a thin escape-sequence layer
that sits beneath curses (curses handles input/cursor; we own foreground output
via sys.stdout when in "direct" mode).

This file deliberately has no scene logic — only the rendering primitive layer.
"""

from __future__ import annotations

import curses
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, NamedTuple, Optional, Tuple


# ── Color ────────────────────────────────────────────────────────────────────

class Color(NamedTuple):
    """Immutable 24-bit RGB colour.

    A NamedTuple rather than a frozen dataclass: construction, hashing and
    equality run in C, which matters because the compositor looks up every
    cell's colour every frame and scenes create millions of Colors via lerp().
    """
    r: int
    g: int
    b: int

    def lerp(self, other: "Color", t: float) -> "Color":
        """Linear interpolate towards other by t ∈ [0, 1]."""
        return Color(
            int(self.r + (other.r - self.r) * t),
            int(self.g + (other.g - self.g) * t),
            int(self.b + (other.b - self.b) * t),
        )

    def to_256(self) -> int:
        return _to_256(self.r, self.g, self.b)

    def __repr__(self) -> str:
        return f"Color(#{self.r:02x}{self.g:02x}{self.b:02x})"


@lru_cache(maxsize=65536)
def _to_256(r: int, g: int, b: int) -> int:
    """Map to nearest xterm-256 colour index.

    Uses the 6×6×6 colour cube (indices 16-231).
    For near-grey colours the 24-step greyscale ramp (232-255) is used
    when it produces a closer match.
    """
    r6 = round(r / 255 * 5)
    g6 = round(g / 255 * 5)
    b6 = round(b / 255 * 5)
    cube = 16 + 36 * r6 + 6 * g6 + b6

    # Greyscale ramp check: use it when r≈g≈b and not at pure extremes
    rng = max(r, g, b) - min(r, g, b)
    if rng < 20 and 0 < r6 < 5:
        gray_idx = round(r / 255 * 23)
        return 232 + gray_idx

    return cube


# Sentinel colours ─────────────────────────────────────────────────────────
BLACK   = Color(0,   0,   0)
WHITE   = Color(255, 255, 255)
GREEN   = Color(0,   255, 0)
DGGREEN = Color(0,   30,  0)   # deep ghost green


def gradient(start: Color, end: Color, steps: int) -> list[Color]:
    """Return a list of 'steps' colours linearly interpolated start→end."""
    if steps <= 1:
        return [start]
    return [start.lerp(end, i / (steps - 1)) for i in range(steps)]


# ── Cell ─────────────────────────────────────────────────────────────────────

ALPHA_OPAQUE      = 0   # cell fully covers planes below (notcurses: NCALPHA_OPAQUE)
ALPHA_TRANSPARENT = 1   # cell is invisible; lower planes show through
ALPHA_BLEND       = 2   # fg/bg blended with cell below (approximated)


@dataclass
class Cell:
    """A single terminal cell — character + per-cell 24-bit colours + attrs.

    Mirrors the notcurses nccell model:
      gcluster  → char
      channels  → fg / bg  (full 24-bit RGB, not a pair index)
      stylemask → bold, dim, blink
      alpha     → ALPHA_* constant
    """
    char:  str   = " "
    fg:    Color = field(default_factory=lambda: WHITE)
    bg:    Color = field(default_factory=lambda: BLACK)
    bold:  bool  = False
    dim:   bool  = False
    blink: bool  = False
    alpha: int   = ALPHA_OPAQUE

    @classmethod
    def transparent(cls) -> "Cell":
        c = cls()
        c.alpha = ALPHA_TRANSPARENT
        return c


# ── Plane ─────────────────────────────────────────────────────────────────────

class Plane:
    """A Z-ordered 2D framebuffer — sparse dict of (row, col) → Cell.

    Inspired by the notcurses ncplane:
      - Planes live at (y, x) on screen and at z in the pile order.
      - Transparent cells let lower planes show through (ALPHA_TRANSPARENT).
      - fill_gradient() implements ncplane_gradient() bilinear interpolation.
      - Planes are composited by the Renderer, not rendered directly.
    """

    def __init__(self, h: int, w: int, y: int = 0, x: int = 0, z: int = 0):
        self.h = h
        self.w = w
        self.y = y
        self.x = x
        self.z = z
        self._cells: Dict[Tuple[int, int], Cell] = {}

    # ── Primitive put/get ────────────────────────────────────────────────────

    def put(self, row: int, col: int, cell: Cell) -> None:
        if 0 <= row < self.h and 0 <= col < self.w:
            self._cells[(row, col)] = cell

    def put_char(self, row: int, col: int, char: str,
                 fg: Color = WHITE, bg: Color = BLACK,
                 bold: bool = False, dim: bool = False,
                 alpha: int = ALPHA_OPAQUE) -> None:
        # Bounds check inlined (rather than calling put()): this is the
        # hottest call in most scenes — once per drawn cell per frame.
        if 0 <= row < self.h and 0 <= col < self.w:
            self._cells[(row, col)] = Cell(char, fg, bg, bold, dim, False, alpha)

    def get(self, row: int, col: int) -> Optional[Cell]:
        return self._cells.get((row, col))

    def clear(self) -> None:
        self._cells.clear()

    # ── High-level fills ─────────────────────────────────────────────────────

    def fill_gradient(self,
                      tl: Color, tr: Color, bl: Color, br: Color,
                      char: str = " ",
                      row0: int = 0, col0: int = 0,
                      row1: Optional[int] = None, col1: Optional[int] = None,
                      alpha: int = ALPHA_OPAQUE) -> None:
        """Bilinear gradient fill — mirrors ncplane_gradient().

        Each cell's colour is bilinearly interpolated between the four
        corner colours (top-left, top-right, bottom-left, bottom-right).
        """
        row1 = row1 if row1 is not None else self.h
        col1 = col1 if col1 is not None else self.w
        rows = max(1, row1 - row0)
        cols = max(1, col1 - col0)
        for r in range(row0, row1):
            ty = (r - row0) / (rows - 1) if rows > 1 else 0.0
            for c in range(col0, col1):
                tx = (c - col0) / (cols - 1) if cols > 1 else 0.0
                top   = tl.lerp(tr, tx)
                bot   = bl.lerp(br, tx)
                color = top.lerp(bot, ty)
                self.put(r, c, Cell(char=char, fg=color, bg=BLACK, alpha=alpha))

    def fill_column_gradient(self, col: int,
                              colors: list[Color], chars: list[str],
                              row0: int = 0) -> None:
        """Fill a single column with a per-row colour list (trail gradient)."""
        for i, (color, char) in enumerate(zip(colors, chars)):
            r = row0 + i
            bold = (i <= 2)
            dim  = (i >= len(colors) - 3)
            self.put(r, col, Cell(char=char, fg=color, bg=BLACK,
                                  bold=bold, dim=dim))

    # ── Fade (step-based, mirrors ncplane_fadeout_iteration) ─────────────────

    def fade_out_step(self, step: int, total_steps: int) -> None:
        """Darken every cell's fg by one step towards black (simulates ncplane_fadeout)."""
        t = step / total_steps
        for key, cell in self._cells.items():
            if cell.alpha == ALPHA_TRANSPARENT:
                continue
            new_fg = cell.fg.lerp(BLACK, t)
            self._cells[key] = Cell(char=cell.char, fg=new_fg, bg=cell.bg,
                                    bold=cell.bold, dim=cell.dim, alpha=cell.alpha)


# ── Renderer ─────────────────────────────────────────────────────────────────

def _xterm_rgb(idx: int) -> Tuple[int, int, int]:
    """Approximate RGB of an xterm-256 palette index (16-255)."""
    if idx >= 232:
        v = 8 + (idx - 232) * 10
        return v, v, v
    idx -= 16
    steps = (0, 95, 135, 175, 215, 255)
    return steps[idx // 36], steps[idx // 6 % 6], steps[idx % 6]


class CursesRenderer:
    """Composite planes and output to curses screen.

    Rendering model:
      1. Sort planes by z (lowest = back).
      2. For each plane cell, if ALPHA_TRANSPARENT skip; else write to the
         screen framebuffer (overwriting whatever lower plane wrote).
      3. Map RGB → 256-colour index → curses colour pair (cached).

    Background: scenes are designed on black, so BLACK maps to xterm colour 16
    (true black; terminal themes don't remap 16-255, unlike ANSI colour 0) and
    the screen's background is set to it too.  It is not drawn as the
    terminal's default background, which on a non-black theme would show
    through wherever a scene used BLACK next to a near-black colour.

    Colour pairs: the usable count is what color_pair() can encode in a cell
    attribute (A_COLOR), not COLOR_PAIRS.  macOS's ncurses reports 32767 pairs
    but A_COLOR has 8 bits, so pair 300 would render as pair 44 with
    A_STANDOUT (reverse video) set.  Pairs are allocated on demand; when few
    are left, the cache is reset at the START of a frame.  That is safe
    because every on-screen cell is redrawn during the frame and ncurses
    repaints cells whose pair is redefined.  Redefining mid-frame would
    recolour cells already drawn that frame, so a frame that runs out instead
    reuses the nearest existing pair.
    """

    _BG_PAIR   = 1      # screen background: default fg on true black
    _PAIR_BASE = 2      # first pair handed out by the cache
    _HEADROOM  = 64     # reset at frame start when fewer pairs than this remain
    _BLACK_IDX = 16     # xterm-256 true black

    def __init__(self):
        self._pair_cache: Dict[Tuple[int, int], int] = {}
        # (fg, bg, bold, dim, blink) → full curses attr.  Skips the RGB→256
        # quantisation and pair lookup for colours already seen; cleared
        # together with _pair_cache.
        self._attr_cache: Dict[tuple, int] = {}
        self._next_pair  = self._PAIR_BASE
        self._pair_max   = 0        # highest usable pair number
        self._can_256    = False
        self._stdscr     = None

    def setup(self, stdscr) -> None:
        self._stdscr = stdscr
        curses.start_color()
        curses.use_default_colors()
        self._can_256 = curses.COLORS >= 256
        # Pairs color_pair() can represent: A_COLOR is the pair-number field.
        encodable = (curses.A_COLOR >> 8) + 1
        self._pair_max = min(curses.COLOR_PAIRS, encodable) - 1
        if self._can_256:
            curses.init_pair(self._BG_PAIR, -1, self._BLACK_IDX)
            stdscr.bkgd(" ", curses.color_pair(self._BG_PAIR))

    def _reset_pairs(self) -> None:
        self._pair_cache.clear()
        self._attr_cache.clear()
        self._next_pair = self._PAIR_BASE

    def _nearest_pair(self, fg_idx: int, bg_idx: int) -> int:
        """Closest already-defined pair (no pairs left this frame)."""
        fr, fg_, fb = _xterm_rgb(fg_idx)
        br, bg_, bb = _xterm_rgb(bg_idx)
        best, best_d = 0, None
        for (f, b), pair in self._pair_cache.items():
            r1, g1, b1 = _xterm_rgb(f)
            r2, g2, b2 = _xterm_rgb(b)
            # Weight background mismatches heavily: they show as blocks
            d = ((r1 - fr) ** 2 + (g1 - fg_) ** 2 + (b1 - fb) ** 2
                 + 4 * ((r2 - br) ** 2 + (g2 - bg_) ** 2 + (b2 - bb) ** 2))
            if best_d is None or d < best_d:
                best, best_d = pair, d
        return best

    def _get_pair(self, fg: Color, bg: Color) -> int:
        """Return a curses pair number for this fg/bg combination."""
        if not self._can_256:
            return 0
        key = (fg.to_256(), bg.to_256())
        pair = self._pair_cache.get(key)
        if pair is not None:
            return pair
        if self._next_pair > self._pair_max:
            # Out of pairs mid-frame: approximate rather than redefine a pair
            # that cells drawn earlier this frame may be using.
            pair = self._nearest_pair(*key)
        else:
            pair = self._next_pair
            self._next_pair += 1
            curses.init_pair(pair, *key)
        self._pair_cache[key] = pair
        return pair

    def _attr_for(self, cell: Cell) -> int:
        """Compute (and cache) the curses attribute for a cell's colours/style."""
        attr = curses.color_pair(self._get_pair(cell.fg, cell.bg))
        if cell.bold:
            attr |= curses.A_BOLD
        if cell.dim:
            attr |= curses.A_DIM
        if cell.blink:
            attr |= curses.A_BLINK
        self._attr_cache[(cell.fg, cell.bg, cell.bold, cell.dim, cell.blink)] = attr
        return attr

    def composite(self, planes: list[Plane], h: int, w: int) -> None:
        """Composite all planes z-back-to-front onto the curses screen.

        Call once per frame, after erasing the screen.
        """
        if self._next_pair > self._pair_max - self._HEADROOM:
            self._reset_pairs()     # frame start: safe to redefine pairs
        addstr     = self._stdscr.addstr
        attr_cache = self._attr_cache
        attr_for   = self._attr_for
        transparent = ALPHA_TRANSPARENT
        error      = curses.error
        max_y      = h - 1
        for plane in sorted(planes, key=lambda p: p.z):
            py, px = plane.y, plane.x
            for (row, col), cell in plane._cells.items():
                sy = py + row
                sx = px + col
                if sy < 0 or sy >= max_y or sx < 0 or sx >= w:
                    continue
                if cell.alpha == transparent:
                    continue
                attr = attr_cache.get(
                    (cell.fg, cell.bg, cell.bold, cell.dim, cell.blink))
                if attr is None:
                    attr = attr_for(cell)
                try:
                    addstr(sy, sx, cell.char, attr)
                except error:
                    pass

    def status(self, stdscr, h: int, w: int, text: str,
               fg: Color = Color(0, 180, 0)) -> None:
        """Write a status bar at the bottom of the screen."""
        pair = self._get_pair(fg, BLACK)
        attr = curses.color_pair(pair) | curses.A_DIM
        try:
            stdscr.addstr(h - 1, 0, text[:w - 1].ljust(w - 1), attr)
        except curses.error:
            pass
