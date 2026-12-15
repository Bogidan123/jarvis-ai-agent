"""Нейронна сфера J.A.R.V.I.S. — порт візуала OpenUltron на PIL/Tkinter.

Джерело: `src/ultron/ultron_desktop.py` (функції `_mesh` та `orb_frames`) з
OpenUltron (OpenJarvis) — те саме «живе» переплетення вузлів із синапсами,
що біжать по нитках, біле-гаряче ядро йbloom-ефект.

Що змінено порівняно з оригіналом:
- палітра J.A.R.V.I.S. (бірюзовий / зелений / бурштиновий / червоний) замість
  червоного вогню Ultron;
- кадри компонуються на колір фону HUD, тому PNG не потрібен (Tk на Windows
  ігнорує альфа-канал у PhotoImage);
- рендер іде у фоновому потоці й кешується на стан — HUD ніколи не «підвисає»;
- додано таблицю станів `ORB_PARAMS` (порт `orbStates.ts`) зі згладжуванням
  параметрів, щоб переходи між станами не були стрибками.

Модуль не залежить від Tkinter: він малює кадри PIL, а HUD показує їх.
"""

from __future__ import annotations

import math
import threading
from typing import Any

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter

# ==========================================
# ПАЛІТРА ТА СТАНИ
# ==========================================

HUD_BG = (5, 10, 20)  # колір фону HUD — на нього компонується сфера

STATE_COLORS: dict[str, tuple[int, int, int]] = {
    "idle": (0, 92, 115),
    "listening": (255, 59, 92),
    "thinking": (255, 176, 0),
    "tool": (0, 240, 255),
    "speaking": (0, 230, 118),
    "confirm": (255, 176, 0),
    "error": (255, 59, 92),
    "paused": (70, 90, 105),
}

ACTIVE_STATES = {"listening", "thinking", "tool", "speaking", "confirm"}

# Порт ORB_PARAMS з OpenUltron (frontend/src/lib/orbStates.ts).
# Порядок: morph, ring, spin, flow, fire, pulse, heat, ember, ripple, glitch,
#          bright, core, effort, energy, flush, scatter
ORB_PARAMS: dict[str, tuple[float, ...]] = {
    "idle":      (0.00, 0.0, 0.35, 0.10, 0.10, 0.5, 0.00, 0.00, 0.0, 0, 0.85, 0.15, 0, 0.05, 0.00, 0.00),
    "wake":      (0.04, 0.0, 0.70, 0.20, 0.35, 1.0, 0.15, 0.00, 0.3, 0, 1.15, 0.45, 0, 0.60, 1.00, 0.00),
    "listening": (0.08, 0.0, 0.45, 0.20, 0.20, 0.8, 0.05, 0.00, 1.0, 0, 1.00, 0.30, 0, 0.20, 0.00, 0.12),
    "easy":      (0.40, 0.0, 0.60, 0.35, 0.25, 1.0, 0.12, 0.00, 0.0, 0, 1.00, 0.35, 1, 0.30, 0.00, 0.00),
    "normal":    (0.70, 0.0, 1.00, 0.60, 0.50, 1.6, 0.35, 0.15, 0.0, 0, 1.10, 0.50, 2, 0.55, 0.00, 0.00),
    "hard":      (1.00, 0.0, 2.00, 1.10, 0.97, 2.8, 0.95, 1.00, 0.0, 0, 1.30, 1.00, 3, 0.80, 0.00, 0.00),
    "tool":      (0.35, 0.9, 1.20, 0.80, 0.45, 2.0, 0.35, 0.00, 0.0, 0, 1.10, 0.55, 0, 0.45, 0.00, 0.00),
    "speaking":  (0.62, 0.0, 0.80, 0.50, 0.60, 1.6, 0.30, 0.10, 0.0, 0, 1.15, 0.60, 0, 0.60, 0.00, 0.00),
    "success":   (0.04, 0.0, 0.60, 0.30, 0.30, 1.0, 0.20, 0.00, 0.0, 0, 1.30, 0.70, 0, 0.80, 0.60, 0.00),
    "error":     (0.20, 0.0, 0.20, 0.10, 0.05, 0.3, 0.00, 0.00, 0.0, 1, 0.70, 0.10, 0, 0.00, 0.00, 1.00),
}

PARAM_NAMES = (
    "morph", "ring", "spin", "flow", "fire", "pulse", "heat", "ember",
    "ripple", "glitch", "bright", "core", "effort", "energy", "flush", "scatter",
)


class OrbParams:
    """Плавно згладжує параметри сфери між станами (порт OrbParams з orbStates.ts)."""

    def __init__(self, tau: float = 0.32) -> None:
        self.tau = tau
        self.v = list(ORB_PARAMS["idle"])

    def step(self, state: str, dt: float) -> list[float]:
        target = ORB_PARAMS.get(state, ORB_PARAMS["idle"])
        k = 1.0 - math.exp(-max(0.0, min(dt, 0.25)) / self.tau)
        for j in range(len(self.v)):
            self.v[j] += (target[j] - self.v[j]) * k
        return self.v

    def get(self, name: str) -> float:
        try:
            return self.v[PARAM_NAMES.index(name)]
        except ValueError:
            return 0.0


# ==========================================
# МЕШ (вузли та ребра)
# ==========================================

_mesh_cache: dict[str, Any] = {}


def build_mesh(shell: int = 200, inner: int = 60, links: int = 3) -> dict[str, Any]:
    """Вузли на сфері й усередині її, кожен зв'язаний із найближчими сусідами.

    Фіксоване зерно (7), тому візуально сфера однакова від запуску до запуску.
    """
    if _mesh_cache:
        return _mesh_cache
    rng = np.random.default_rng(7)
    i = np.arange(shell)
    y = 1 - i / (shell - 1) * 2
    ring = np.sqrt(np.maximum(0.0, 1 - y * y))
    a = np.pi * (3 - np.sqrt(5)) * i
    shell_pts = np.stack([np.cos(a) * ring, y, np.sin(a) * ring], 1) * rng.uniform(0.72, 1.04, (shell, 1))
    d = rng.normal(size=(inner, 3))
    inner_pts = d / np.linalg.norm(d, axis=1, keepdims=True) * (0.08 + rng.random((inner, 1)) ** 0.7 * 0.6)
    pts = np.concatenate([shell_pts, inner_pts]).astype(np.float32)
    dist = ((pts[:, None] - pts[None]) ** 2).sum(-1)
    np.fill_diagonal(dist, 9)
    near = np.argsort(dist, 1)[:, :links]
    edges = np.array(sorted({(min(a, b), max(a, b)) for a, row in enumerate(near) for b in row}))
    _mesh_cache.update(
        pts=pts,
        edges=edges,
        seed=rng.random(len(pts)).astype(np.float32) * 6.283,
        sparks=np.stack([rng.integers(0, len(edges), 40), rng.random(40)], 1),
    )
    return _mesh_cache


# ==========================================
# РЕНДЕР КАДРІВ
# ==========================================

def render_frames(
    rgb: tuple[int, int, int],
    size: int = 150,
    n: int = 20,
    active: bool = False,
    bg: tuple[int, int, int] = HUD_BG,
) -> list[Image.Image]:
    """Малює n кадрів «живої» сфери і повертає їх як RGB-зображення на тлі `bg`.

    Args:
        rgb: Колір ниток сфери.
        size: Розмір кадру у пікселях.
        n: Кількість кадрів у безшовному циклі.
        active: Активний стан — більша амплітуда, більше синапсів, швидший рух.
        bg: Колір тла, на який компонується сфера.
    """
    mesh = build_mesh()
    pts, edges, seed, sparks = mesh["pts"], mesh["edges"], mesh["seed"], mesh["sparks"]
    big = max(64, int(size * 2))
    c = big / 2
    col = np.array(rgb, np.float32)
    hot = np.array([255, 240, 225], np.float32)
    frames: list[Image.Image] = []

    for idx in range(n):
        th = 2 * np.pi * idx / n  # усі рухи — ціле число циклів, тому цикл безшовний
        radius = big * 0.30 * (1 + 0.10 * np.sin(th) + (0.06 if active else 0))
        px, py, pz = pts[:, 0], pts[:, 1], pts[:, 2]
        k = (
            1
            + 0.2 * np.sin(px * 5.2 + th) * np.cos(py * 4.1 - th)
            + 0.13 * np.sin(pz * 6.3 + py * 2 + 2 * th)
            + (0.08 * np.sin(4 * th + seed * 3) if active else 0)
        )
        sw = th + 0.7 * np.sin(th + py * 2.4)
        x0, y0, z0 = px * k, py * k, pz * k
        x1 = x0 * np.cos(sw) + z0 * np.sin(sw)
        z1 = -x0 * np.sin(sw) + z0 * np.cos(sw)
        y2 = y0 * np.cos(0.35) - z1 * np.sin(0.35)
        z2 = y0 * np.sin(0.35) + z1 * np.cos(0.35)
        p = 3.2 / (3.2 - z2)
        X, Y = c + x1 * radius * p, c + y2 * radius * p

        img = Image.new("RGB", (big, big), (0, 0, 0))
        draw = ImageDraw.Draw(img)
        order = np.argsort(z2[edges].mean(1))
        for a, b in edges[order]:
            depth = (z2[a] + z2[b]) / 4 + 0.5
            bend = 0.3 * np.sin(seed[a] * 5 + seed[b] + th)
            mx = (X[a] + X[b]) / 2 - (Y[b] - Y[a]) * bend
            my = (Y[a] + Y[b]) / 2 + (X[b] - X[a]) * bend
            u = np.linspace(0, 1, 5)
            cx = (1 - u) ** 2 * X[a] + 2 * (1 - u) * u * mx + u**2 * X[b]
            cy = (1 - u) ** 2 * Y[a] + 2 * (1 - u) * u * my + u**2 * Y[b]
            shade = col * (0.25 + 0.6 * depth) + hot * 0.25 * depth**3
            draw.line(list(zip(cx, cy)), fill=tuple(np.clip(shade, 0, 255).astype(int)), width=1)

        count = 40 if active else 14
        for e, off in sparks[:count]:
            a, b = edges[int(e)]
            u = (off + idx / n * (3 if active else 1)) % 1
            t0 = max(0.0, u - 0.6)
            draw.line(
                [
                    (X[a] + (X[b] - X[a]) * t0, Y[a] + (Y[b] - Y[a]) * t0),
                    (X[a] + (X[b] - X[a]) * u, Y[a] + (Y[b] - Y[a]) * u),
                ],
                fill=(255, 240, 230),
                width=2,
            )
            hx, hy = X[a] + (X[b] - X[a]) * u, Y[a] + (Y[b] - Y[a]) * u
            draw.ellipse((hx - 2.5, hy - 2.5, hx + 2.5, hy + 2.5), fill=(255, 255, 255))

        glow = img.filter(ImageFilter.GaussianBlur(big * 0.02))
        img = ImageChops.add(ImageChops.add(img, glow), glow)

        core = Image.new("RGB", (big, big), (0, 0, 0))
        r = float(big * (0.07 + 0.015 * np.sin(2 * th) + (0.03 if active else 0)))
        ImageDraw.Draw(core).ellipse((c - r, c - r, c + r, c + r), fill=(255, 245, 235))
        img = ImageChops.add(img, core.filter(ImageFilter.GaussianBlur(r * 0.8)))

        haze = Image.new("RGB", (big, big), (0, 0, 0))
        hr = big * 0.4
        ImageDraw.Draw(haze).ellipse(
            (c - hr, c - hr, c + hr, c + hr), fill=tuple(int(v * 0.35) for v in rgb)
        )
        img = ImageChops.add(img, haze.filter(ImageFilter.GaussianBlur(big * 0.12)))

        small = img.resize((size, size), Image.LANCZOS)
        # Компонуємо на колір фону HUD: Tk на Windows не підтримує альфу в PhotoImage.
        base = Image.new("RGB", (size, size), bg)
        base = ImageChops.add(base, small)
        frames.append(base)

    return frames


# ==========================================
# КЕШ ЗА МЕНЕРАМИРОВАННЯМ
# ==========================================

class NeuralOrb:
    """Керує кадрами сфери: рендерить у фоні, кешує, віддає готовий кадр.

    Використання:
        orb = NeuralOrb(size=150)
        frame = orb.frame("listening", tick)   # None, якщо кадри ще не готові
    """

    def __init__(self, size: int = 150, frames: int = 20, bg: Any = HUD_BG) -> None:
        self.size = size
        self.frames_per_state = frames
        # Колір фону приходить як кортеж RGB або як рядок "#RRGGBB" (як у HUD).
        if isinstance(bg, str):
            raw = bg.lstrip("#")
            bg = tuple(int(raw[i:i + 2], 16) for i in (0, 2, 4))
        self.bg = bg
        self._cache: dict[str, list[Image.Image]] = {}
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # ---------- рендер ----------

    def _render_state(self, state: str) -> None:
        rgb = STATE_COLORS.get(state, STATE_COLORS["idle"])
        try:
            frames = render_frames(
                rgb, size=self.size, n=self.frames_per_state,
                active=state in ACTIVE_STATES, bg=self.bg,
            )
        except Exception:
            frames = []
        with self._lock:
            if frames:
                self._cache[state] = frames
            self._pending.discard(state)

    def _ensure_rendered(self, state: str) -> None:
        with self._lock:
            if state in self._cache or state in self._pending:
                return
            self._pending.add(state)
        thread = threading.Thread(target=self._render_state, args=(state,), daemon=True, name=f"orb-{state}")
        thread.start()

    def warm(self, states: tuple[str, ...] = ("idle", "listening", "thinking", "speaking")) -> None:
        """Заздалегідь рендерить кадри для основних станів (у фоні)."""
        for state in states:
            self._ensure_rendered(state)

    # ---------- доступ ----------

    def frame(self, state: str, tick: int) -> Image.Image | None:
        """Повертає готовий кадр для стану (або None, якщо рендер ще не завершився)."""
        self._ensure_rendered(state)
        with self._lock:
            frames = self._cache.get(state)
        if not frames:
            return None
        # Активні стани крутяться швидше за спокійні (як в оригіналі OpenUltron).
        idx = tick if state in ACTIVE_STATES else tick // 2
        return frames[idx % len(frames)]

    def ready(self, state: str) -> bool:
        """Чи готові кадри для стану."""
        with self._lock:
            return state in self._cache
