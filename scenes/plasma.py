"""Plasma — smooth flowing plasma field built from layered sine waves.

Scene-specific controls:
  o / p        cycle colour theme  (GREEN BLUE RED AMBER PURPLE CYAN WHITE RAINBOW)
  l            toggle λ mode — uses lambda-calculus characters
  0-5          character pool  (0=random 1=blocks 2=waves 3=dots 4=symbols 5=mixed)
  [ / ]        flow complexity  (SMOOTH → RIPPLE → VORTEX → RADIAL → WARP → CHAOS)
  - / =        animation speed  (×0.25 – ×4.0)
  g            toggle sparkle — bright flashes at plasma peaks
  x            toggle burst mode — ASCII starburst explosions
  { / }        burst size — arm length 3 → 5 → 7 → 10 → 14 → 20
"""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from typing import Optional

from renderer import Plane, Cell, Color, CursesRenderer, ALPHA_OPAQUE, BLACK, WHITE
from scene_base import Scene
from effects import (
    _hsv, _build_gradient, _hue_gradient,
    _THEMES, _RAINBOW_IDX, _RAINBOW_SPEED,
    _BURST_SIZES, _Burst,
)

# ── Character pools ───────────────────────────────────────────────────────────

_BLOCKS  = list("░▒▓▓▒░█▉▊▋▌▍")
_WAVES   = list("~≈∿〜∼∽⌁⋯∾")
_DOTS    = list("·•●○◦⊙◎∘⋅˙")
_SYMBOLS = list("★✦✧✺✹✸◉⊕⊗✼")
_MIXED   = _BLOCKS[:4] + _WAVES[:3] + _DOTS[:3]
_LAMBDA  = (
    ['λ'] * 12
    + list("Λαβγδεζηθικμνξπρστυφχψω")
    + list("ΑΒΓΔΕΖΗΘΙΚΜΝΞΠΡΣΤΥΦΧΨΩ")
    + list("∀∃∂∇∈∏∑∞∫∴∵≡≤≥⊢⊥")
)

_POOLS = {
    "blocks":  _BLOCKS,
    "waves":   _WAVES,
    "dots":    _DOTS,
    "symbols": _SYMBOLS,
    "mixed":   _MIXED,
    "lambda":  _LAMBDA,
}
_POOL_NAMES  = list(_POOLS.keys())
_POOL_LABELS = {
    None:      "RANDOM",
    "blocks":  "BLOCKS",
    "waves":   "WAVES",
    "dots":    "DOTS",
    "symbols": "SYMBOLS",
    "mixed":   "MIXED",
    "lambda":  "λ MODE",
}

# ── Complexity levels ─────────────────────────────────────────────────────────

_COMPLEXITY_MIN   = 1
_COMPLEXITY_MAX   = 6
_COMPLEXITY_NAMES = ["SMOOTH", "RIPPLE", "VORTEX", "RADIAL", "WARP", "CHAOS"]

# ── Speed ─────────────────────────────────────────────────────────────────────

_SPEED_STEP = 0.25
_SPEED_MIN  = 0.25
_SPEED_MAX  = 4.0


# ── Plasma field ──────────────────────────────────────────────────────────────

def _plasma_geometry(rows: int, w: int) -> dict:
    """Per-cell tables that depend only on the screen size, not on time.

    Field coordinates: x = col * 0.5 (aspect-corrected so radial terms look
    circular), y = row.  For each time-varying term of the form
    sin(g(x, y) + c·t), store sin(g) and cos(g) here; the frame then needs only
    sin(c·t) and cos(c·t):  sin(g + ct) = sin g·cos ct + cos g·sin ct.
    """
    sin, cos, sqrt = math.sin, math.cos, math.sqrt
    cx = (w - 1) * 0.5        # field centre (col)
    cy = (rows - 1) * 0.5     # field centre (row)
    geo = {"radial_s": [], "radial_c": [], "warp_s": [], "warp_c": [],
           "radial2_s": [], "radial2_c": []}
    for row in range(rows):
        y = float(row)
        rs, rc, ws, wc, r2s, r2c = [], [], [], [], [], []
        for col in range(w):
            x = col * 0.5
            dx, dy = x - cx * 0.5, y - cy                  # radial wave from centre
            d = sqrt(dx * dx + dy * dy + 1e-6) * 0.50
            rs.append(sin(d)); rc.append(cos(d))
            g = x * y * 0.012                              # nonlinear product (warp)
            ws.append(sin(g)); wc.append(cos(g))
            dx2, dy2 = x - cx * 0.25, y - cy * 1.5         # offset-centre radial
            d2 = sqrt(dx2 * dx2 + dy2 * dy2 + 1e-6) * 0.38
            r2s.append(sin(d2)); r2c.append(cos(d2))
        geo["radial_s"].append(rs);  geo["radial_c"].append(rc)
        geo["warp_s"].append(ws);    geo["warp_c"].append(wc)
        geo["radial2_s"].append(r2s); geo["radial2_c"].append(r2c)
    return geo


def _plasma_field(geo: dict, rows: int, w: int, t: float,
                  complexity: int) -> list[list[float]]:
    """Plasma field intensity in [0, 1] for every cell: field[row][col].

    Terms are layered by complexity level (1 SMOOTH … 6 CHAOS).  Each is
    either separable into column × row parts or a fixed geometry table
    (see _plasma_geometry) times per-frame scalars, so no sin/sqrt runs
    per cell.
    """
    sin, cos = math.sin, math.cos
    xs = [col * 0.5 for col in range(w)]

    # Level 1 — two orthogonal waves (always active)
    wave_x = [sin(x * 0.30 + t) for x in xs]
    max_amp = 2.0
    # Level 2 — diagonal ripple sin((x + y)·0.2 + 1.1t), split into x and y parts
    if complexity >= 2:
        diag_a = [x * 0.20 + t * 1.1 for x in xs]
        diag_s = [sin(a) for a in diag_a]
        diag_c = [cos(a) for a in diag_a]
        max_amp += 1.0
    # Level 3 — radial wave from field centre: sin(d·0.5 − 0.85t)
    if complexity >= 3:
        r_c, r_s = cos(-t * 0.85), sin(-t * 0.85)
        max_amp += 1.0
    # Level 4 — cross-amplitude modulation: column wave × row wave
    if complexity >= 4:
        mod_x = [sin(x * 0.18 + t * 0.45) for x in xs]
        max_amp += 1.0
    # Level 5 — nonlinear product (warp): 0.75·sin(x·y·0.012 + 0.6t)
    if complexity >= 5:
        w_c, w_s = cos(t * 0.60) * 0.75, sin(t * 0.60) * 0.75
        max_amp += 0.75
    # Level 6 — second radial from an offset centre (chaos)
    if complexity >= 6:
        r2_c, r2_s = cos(-t * 1.20) * 0.85, sin(-t * 1.20) * 0.85
        max_amp += 0.85

    scale = 1.0 / (2.0 * max_amp)
    field = []
    for row in range(rows):
        y = float(row)
        wave_y = sin(y * 0.45 + t * 0.75)
        v = [wx + wave_y for wx in wave_x]
        if complexity >= 2:
            yc, ys = cos(y * 0.20), sin(y * 0.20)
            v = [a + ds * yc + dc * ys for a, ds, dc in zip(v, diag_s, diag_c)]
        if complexity >= 3:
            v = [a + s * r_c + c * r_s
                 for a, s, c in zip(v, geo["radial_s"][row], geo["radial_c"][row])]
        if complexity >= 4:
            mod_y = cos(y * 0.25 - t * 0.30)
            v = [a + m * mod_y for a, m in zip(v, mod_x)]
        if complexity >= 5:
            v = [a + s * w_c + c * w_s
                 for a, s, c in zip(v, geo["warp_s"][row], geo["warp_c"][row])]
        if complexity >= 6:
            v = [a + s * r2_c + c * r2_s
                 for a, s, c in zip(v, geo["radial2_s"][row], geo["radial2_c"][row])]
        # Normalise to [0, 1]
        field.append([min(1.0, max(0.0, a * scale + 0.5)) for a in v])
    return field


# ── Scene ─────────────────────────────────────────────────────────────────────

class Plasma(Scene):
    name = "Plasma"

    _DEFAULT_THEME = 4    # PURPLE

    def __init__(self):
        self._plasma_plane: Optional[Plane] = None
        self._burst_plane:  Optional[Plane] = None
        self._bursts: list[_Burst] = []
        self._h = self._w = 0
        self._t = 0.0
        self._burst_t = 0

        # Per-cell [char, ticks_left, pool], flat row-major; None = not yet
        # assigned.  Emptied (.clear()) to force fresh characters.
        self._cell_chars: list[Optional[list]] = []
        self._geo: Optional[dict] = None
        self._geo_size = (0, 0)

        # Controls
        self._theme_idx   = self._DEFAULT_THEME
        self._pool_key: Optional[str] = None
        self._complexity  = 3           # default: VORTEX
        self._speed       = 1.0
        self._sparkle     = False
        self._burst_mode  = False
        self._burst_size_i = 2          # default arm=7
        self._rainbow_hue = 0.0

        # Derived colour state
        self._trail_gradient: list[Color] = []
        self._apply_theme_values()

    # ── Theme ─────────────────────────────────────────────────────────────────

    def _apply_theme_values(self) -> None:
        if self._theme_idx == _RAINBOW_IDX:
            self._trail_gradient = _hue_gradient(self._rainbow_hue)
        else:
            self._trail_gradient = _build_gradient(_THEMES[self._theme_idx])

    def _apply_theme(self) -> None:
        self._apply_theme_values()
        # Force full redraw of cell chars on next frame
        self._cell_chars.clear()

    # ── Controls ──────────────────────────────────────────────────────────────

    def on_key(self, key: int) -> bool:
        if key == ord('p'):
            self._theme_idx = (self._theme_idx + 1) % (_RAINBOW_IDX + 1)
            self._apply_theme()
            return True
        if key == ord('o'):
            self._theme_idx = (self._theme_idx - 1) % (_RAINBOW_IDX + 1)
            self._apply_theme()
            return True
        if key == ord('l'):
            self._pool_key = None if self._pool_key == "lambda" else "lambda"
            self._cell_chars.clear()
            return True
        if key == ord('['):
            self._complexity = max(_COMPLEXITY_MIN, self._complexity - 1)
            return True
        if key == ord(']'):
            self._complexity = min(_COMPLEXITY_MAX, self._complexity + 1)
            return True
        if key == ord('-'):
            self._speed = max(_SPEED_MIN, round(self._speed - _SPEED_STEP, 2))
            return True
        if key == ord('='):
            self._speed = min(_SPEED_MAX, round(self._speed + _SPEED_STEP, 2))
            return True
        if key == ord('g'):
            self._sparkle = not self._sparkle
            return True
        if key == ord('x'):
            self._burst_mode = not self._burst_mode
            if not self._burst_mode:
                self._bursts.clear()
                if self._burst_plane:
                    self._burst_plane.clear()
            return True
        if key == ord('{'):
            self._burst_size_i = max(0, self._burst_size_i - 1)
            return True
        if key == ord('}'):
            self._burst_size_i = min(len(_BURST_SIZES) - 1,
                                     self._burst_size_i + 1)
            return True
        pool_map = {
            ord('0'): None,      ord('1'): 'blocks',
            ord('2'): 'waves',   ord('3'): 'dots',
            ord('4'): 'symbols', ord('5'): 'mixed',
        }
        if key in pool_map:
            self._pool_key = pool_map[key]
            self._cell_chars.clear()
            return True
        return False

    @property
    def status_extras(self) -> str:
        theme    = ("RAINBOW" if self._theme_idx == _RAINBOW_IDX
                    else _THEMES[self._theme_idx]["name"])
        pool     = _POOL_LABELS[self._pool_key]
        cname    = _COMPLEXITY_NAMES[self._complexity - 1]
        speed    = f"{self._speed:.2g}"
        sparkle  = "  g SPARKLE:ON" if self._sparkle else "  g SPARKLE"
        arm      = _BURST_SIZES[self._burst_size_i]
        burst    = f"  x BURST:ON({arm})" if self._burst_mode else "  x BURST"
        return (f"  o/p {theme}  l/0-5 {pool}"
                f"  [/] {cname}  -/= ×{speed}{sparkle}{burst}")

    @property
    def status_color(self) -> Color:
        if self._theme_idx == _RAINBOW_IDX:
            return _hsv(self._rainbow_hue, 0.7, 0.65)
        c = _THEMES[self._theme_idx]["bright"][0]
        return Color(max(0, c.r // 2), max(0, c.g // 2), max(0, c.b // 2))

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def init(self, renderer: CursesRenderer, h: int, w: int) -> None:
        self._h, self._w = h, w
        self._t = 0.0
        self._burst_t = 0
        self._bursts.clear()
        self._cell_chars.clear()
        self._plasma_plane = Plane(h, w, z=0)
        self._burst_plane  = Plane(h, w, z=1)

    def on_resize(self, h: int, w: int) -> None:
        self._h, self._w = h, w
        self._cell_chars.clear()
        self._plasma_plane = Plane(h, w, z=0)
        self._burst_plane  = Plane(h, w, z=1)

    def cleanup(self) -> None:
        self._bursts.clear()
        self._cell_chars.clear()

    # ── Frame update ──────────────────────────────────────────────────────────

    def update(self, h: int, w: int) -> None:
        self._h, self._w = h, w
        base_speed = self.imap(0.008, 0.040)
        self._t   += base_speed * self._speed

        if self._theme_idx == _RAINBOW_IDX:
            self._rainbow_hue = (self._rainbow_hue + _RAINBOW_SPEED) % 1.0
            self._apply_theme_values()

        grad = self._trail_gradient
        n    = len(grad)
        pool = _POOLS.get(self._pool_key or "", None)

        rows = h - 1                        # leave last row for status bar
        if self._geo_size != (rows, w):
            self._geo, self._geo_size = _plasma_geometry(rows, w), (rows, w)
        field = _plasma_field(self._geo, rows, w, self._t, self._complexity)

        if len(self._cell_chars) != rows * w:
            self._cell_chars = [None] * (rows * w)
        cell_chars = self._cell_chars

        # Gradient index: grad_t = (sin(pv·π − π/2) + 1) / 2 = (1 − cos(pv·π)) / 2,
        # grad_i = int(grad_t · (n−1)).  That is monotonic in pv, so precompute
        # the pv at which each index starts and bisect (C) instead of sin per cell.
        steps      = [math.acos(1.0 - 2.0 * k / (n - 1)) / math.pi
                      for k in range(1, n)] if n > 1 else []
        sparkle    = self._sparkle
        choice     = random.choice
        randint    = random.randint
        rand       = random.random
        pool_names = _POOL_NAMES

        # Fully rewritten every frame, all cells in bounds: fill the plane's
        # dict directly rather than put_char per cell.
        cells = self._plasma_plane._cells
        cells.clear()
        i = 0
        for row, pvs in enumerate(field):
            for col, pv in enumerate(pvs):
                # Character selection with lazy per-cell mutation
                entry = cell_chars[i]
                if entry is None:
                    p = pool if pool is not None else _POOLS[choice(pool_names)]
                    entry = cell_chars[i] = [choice(p), randint(3, 18), p]
                i += 1

                entry[1] -= 1
                if entry[1] <= 0:
                    # Mutation rate: faster at high plasma values
                    entry[0] = choice(entry[2])
                    entry[1] = max(2, int((1.0 - pv) * 20) + randint(1, 6))

                # If pool changed globally, refresh pool reference
                if pool is not None and entry[2] is not pool:
                    entry[2] = pool
                    entry[0] = choice(pool)

                # Sparkle: rare bright flash at plasma peaks
                if sparkle and pv > 0.88 and rand() < 0.08:
                    cells[(row, col)] = Cell(entry[0], WHITE, BLACK, True)
                    continue

                cells[(row, col)] = Cell(entry[0], grad[bisect_right(steps, pv)],
                                         BLACK, pv > 0.78, pv < 0.22)

        # Bursts
        if self._burst_mode:
            self._burst_plane.clear()
            self._burst_t += 1
            interval = max(8, int(self.imap(90, 10)))
            max_live = max(2, int(self.imap(2, 10)))
            if self._burst_t >= interval and len(self._bursts) < max_live:
                self._burst_t = 0
                arm    = _BURST_SIZES[self._burst_size_i]
                margin = arm * 2 + 2
                cy_b   = random.randint(1, max(1, h - 3))
                cx_b   = random.randint(margin, max(margin, w - margin - 1))
                bpool  = _POOLS.get(self._pool_key or "mixed", _POOLS["mixed"])
                self._bursts.append(_Burst(cy_b, cx_b, arm, bpool))
            alive = []
            for burst in self._bursts:
                burst.update()
                if not burst.is_done():
                    burst.render(self._burst_plane, grad)
                    alive.append(burst)
            self._bursts = alive

    def planes(self) -> list[Plane]:
        ps = [self._plasma_plane]
        if self._burst_mode:
            ps.append(self._burst_plane)
        return ps
