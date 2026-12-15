"""Автономна свідомість J.A.R.V.I.S.: фоновий потік думок та ініціатива.

Ідея: агент перестає бути лише «питання-відповідь» і починає жити сам.

Як це працює:
1. Кожні SNAPSHOT_INTERVAL (90 с) збирається ЛЕГКИЙ знімок контексту — 0 токенів,
   без жодного звернення до моделі: час, активне вікно, час безперервної роботи,
   останні події з логу HUD, батарея та CPU.
2. Якщо настала «blackout»-умова (користувач неактивний, дивиться відео на весь
   екран, агент зайнятий) — повного тиші, жодного звернення до моделі.
3. Інакше — не частіше ніж раз на 12–20 хвилин — відкривається «вікно роздумів»:
   легка швидка модель через brain.py отримує контекст + уривок пам'яті
   і вирішує, чи варто заговорити першою.
4. Якщо приводу немає — модель повертає токен [SILENCE] і ми мовчимо.
   Якщо привід є — жива репліка йде в HUD і в голос.

Модуль не залежить від Tkinter: усі зовнішні ефекти — через зворотні зв'язки.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import datetime
import random
import threading
import time
from typing import Any, Callable

# ==========================================
# НАЛАШТУВАННЯ
# ==========================================

# Як часто збирається знімок контексту (сек).
SNAPSHOT_INTERVAL = float(60.0 * 1.5)  # 90 с

# Мінімальний і максимальний інтервал між спробами заговорити першою (сек).
MIN_INITIATIVE_GAP = 12 * 60
MAX_INITIATIVE_GAP = 20 * 60

# Користувач неактивний стільки секунд — повна тиша.
IDLE_SILENCE_SEC = 10 * 60

# Вікно відкритого діалогу після репліки Джарвіса (сек).
CONVERSATION_WINDOW_SEC = 15

# Токен «мовчанки» — його повертає модель, коли приводу немає.
SILENCE_TOKEN = "[SILENCE]"

# Заголовки вікон, у яких зазвичай крутиться відео на весь екран.
_VIDEO_HINTS = (
    "vlc media player", "potplayer", "mpv", "kmplayer", "media player",
    "netflix", "films & tv", "youtube",
)


def _now_text() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


def _fmt_uptime(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} год {m} хв"
    if m:
        return f"{m} хв {s} с"
    return f"{s} с"


# ==========================================
# WINDOWS API (мінімальні знімки, без зовнішніх залежностей)
# ==========================================

def _foreground_window() -> tuple[int, str, tuple[int, int, int, int]]:
    """HWND, заголовок і прямокутник активного вікна."""
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        return hwnd, title, (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        return 0, "", (0, 0, 0, 0)


def _idle_seconds() -> float:
    """Скільки секунд користувач не торкався клавіатури/миші."""
    try:
        class _LastInputInfo(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.wintypes.DWORD), ("dwTime", ctypes.wintypes.DWORD)]

        lii = _LastInputInfo()
        lii.cbSize = ctypes.sizeof(_LastInputInfo)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
        ms = (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
        return ms / 1000.0
    except Exception:
        return 0.0


def _uptime_seconds() -> float:
    """Час безперервної роботи Windows."""
    try:
        return float(ctypes.windll.kernel32.GetTickCount64()) / 1000.0
    except Exception:
        return 0.0


def _is_fullscreen_video(title: str, rect: tuple[int, int, int, int]) -> bool:
    """Чи активне вікно — це відео, розгорнуте на весь екран."""
    low = (title or "").lower()
    if not any(hint in low for hint in _VIDEO_HINTS):
        return False
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        return False
    try:
        sw = int(ctypes.windll.user32.GetSystemMetrics(0))
        sh = int(ctypes.windll.user32.GetSystemMetrics(1))
    except Exception:
        sw, sh = 1920, 1080
    width = right - left
    height = bottom - top
    return width >= sw * 0.92 and height >= sh * 0.92


def _battery_and_cpu() -> tuple[str, str]:
    """Стан батареї та завантаження CPU (короткими рядками)."""

    # --- Батарея ---
    battery = "—"

    class _PowerStatus(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_byte),
            ("BatteryFlag", ctypes.c_byte),
            ("BatteryLifePercent", ctypes.c_byte),
            ("SystemStatusFlag", ctypes.c_byte),
            ("BatteryLifeTime", ctypes.wintypes.DWORD),
            ("BatteryFullLifeTime", ctypes.wintypes.DWORD),
        ]

    try:
        ps = _PowerStatus()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps)):
            percent = int(ps.BatteryLifePercent)
            if ps.ACLineStatus == 1:
                battery = f"зарядка, {percent}%"
            elif 0 <= percent < 100:
                battery = f"{percent}%"
            else:
                battery = "зарядка"
    except Exception:
        pass

    # --- CPU (завантаження между двома знімками) ---
    cpu = "—"

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.wintypes.DWORD), ("dwHighDateTime", ctypes.wintypes.DWORD)]

    def _filetime_to_int(ft: _FileTime) -> int:
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

    try:
        idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
        if ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            total = _filetime_to_int(kernel) + _filetime_to_int(user)
            idle_total = _filetime_to_int(idle)
            now = (total, idle_total)
            prev = getattr(_battery_and_cpu, "_prev", None)
            if prev is not None:
                d_total = total - prev[0]
                d_idle = idle_total - prev[1]
                if d_total > 0:
                    load = 100.0 * (1.0 - d_idle / d_total)
                    cpu = f"{max(0, min(100, int(load)))}%"
            _battery_and_cpu._prev = now
    except Exception:
        pass

    return battery, cpu


# ==========================================
# АВТОНОМНА СВІДОМІСТЬ
# ==========================================

class AutonomousConsciousness:
    """Фоновий потік думок: знімки контексту, тиша за заборон, власна ініціатива.

    Зовнішні залежності передаються зворотними зв'язками:
        speak(text)             — озвучити репліку (TTS)
        log(tag, message)       — запис у журнал HUD
        brain_provider()        — екземпляр brain.Brain (або None, якщо ще не створено)
        log_tail()              — останні рядки журналу HUD
        memory_provider()       — уривок із jarvis_memory.json
        is_busy()               — агент зайнятий ходом
        on_spoke(text)          — підсигнал «Джарвіс заговорив» (відкриває вікно діалогу)
    """

    def __init__(
        self,
        *,
        speak: Callable[[str], None],
        log: Callable[[str, str], None],
        brain_provider: Callable[[], Any],
        log_tail: Callable[[], list[str]] | None = None,
        memory_provider: Callable[[], str] | None = None,
        is_busy: Callable[[], bool] | None = None,
        on_spoke: Callable[[str], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._speak = speak
        self._log = log
        self._brain_provider = brain_provider
        self._log_tail = log_tail or (lambda: [])
        self._memory_provider = memory_provider or (lambda: "")
        self._is_busy = is_busy or (lambda: False)
        self._on_spoke = on_spoke or (lambda _t: None)
        self._stop_event = stop_event or threading.Event()

        self._thread: threading.Thread | None = None
        self._next_attempt = time.time() + random.uniform(MIN_INITIATIVE_GAP, MAX_INITIATIVE_GAP)
        self._last_speech_ts = 0.0
        self._silence_streak = 0

    # ---------- Керування ----------

    def start(self) -> None:
        """Запускає фонову нитку (одна)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True, name="jarvis-consciousness")
        self._thread.start()
        self._log("СИСТЕМА", "🧠 Автономна свідомість запущена — фоновий потік думок працює.")

    def stop(self) -> None:
        self._stop_event.set()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ---------- Головний цикл ----------

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            # Перша перевірка — трохи пізніше, щоб агент встиг піднятися.
            if self._stop_event.wait(SNAPSHOT_INTERVAL):
                break
            try:
                self._tick()
            except Exception as exc:
                self._log("СИСТЕМА", f"Автономна свідомість: збій {type(exc).__name__}: {exc}")

    def _tick(self) -> None:
        """Один крок: знімок контексту -> перевірки тиші -> спроба заговорити."""
        snapshot = self._snapshot()
        if self._must_be_silent(snapshot):
            return
        now = time.time()
        if now < self._next_attempt:
            return

        # Інтервал ініціативи адаптивний: після серії «мовчанок» відсуваємо ще далі.
        gap = random.uniform(MIN_INITIATIVE_GAP, MAX_INITIATIVE_GAP)
        if self._silence_streak >= 2:
            gap += random.uniform(60, 300)
        self._next_attempt = now + gap

        reply = self._reflect(snapshot)
        if not reply or reply.strip().upper().startswith(SILENCE_TOKEN):
            self._silence_streak += 1
            return

        self._silence_streak = 0
        self._last_speech_ts = time.time()
        self._log("J.A.R.V.I.S.", reply)
        try:
            self._on_spoke(reply)
        except Exception:
            pass
        try:
            self._speak(reply)
        except Exception as exc:
            self._log("СИСТЕМА", f"Автономна свідомість: не вдалося озвучити репліку: {exc}")

    # ---------- Знімок контексту (0 токенів) ----------

    def _snapshot(self) -> dict[str, Any]:
        """Легкий знімок навколишнього світу — жодного звернення до моделі."""
        _hwnd, title, rect = _foreground_window()
        battery, cpu = _battery_and_cpu()
        idle = _idle_seconds()
        try:
            events = [str(line) for line in self._log_tail()][-3:]
        except Exception:
            events = []
        return {
            "time": _now_text(),
            "datetime": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "window_title": title or "невідомо",
            "uptime": _fmt_uptime(_uptime_seconds()),
            "idle_seconds": int(idle),
            "idle_minutes": round(idle / 60.0, 1),
            "fullscreen_video": _is_fullscreen_video(title, rect),
            "battery": battery,
            "cpu": cpu,
            "recent_events": events,
        }

    # ---------- Умови тиші ----------

    def _must_be_silent(self, snapshot: dict[str, Any]) -> bool:
        """Чи зараз категорично не можна заговорити."""
        if self._is_busy():
            return True  # агент уже спілкується — не перебиваємо
        if snapshot.get("fullscreen_video"):
            return True  # користувач дивиться відео на весь екран
        if int(snapshot.get("idle_seconds", 0)) > IDLE_SILENCE_SEC:
            return True  # користувач неактивний понад 10 хв
        return False

    # ---------- Вікно роздумів ----------

    def _reflect(self, snapshot: dict[str, Any]) -> str:
        """Питає легку модель: варто заговорити першою? Повертає репліку або [SILENCE]."""
        agent = None
        try:
            agent = self._brain_provider()
        except Exception:
            agent = None
        if agent is None:
            return SILENCE_TOKEN
        reflect = getattr(agent, "reflect", None)
        if reflect is None:
            return SILENCE_TOKEN

        prompt = self._build_prompt(snapshot)
        memory = ""
        try:
            memory = self._memory_provider() or ""
        except Exception:
            memory = ""
        try:
            reply = reflect(prompt, memory)
        except Exception as exc:
            self._log("СИСТЕМА", f"Автономна свідомість: рефлексія не вдалася: {exc}")
            return SILENCE_TOKEN
        return (reply or "").strip()

    def _build_prompt(self, snapshot: dict[str, Any]) -> str:
        """Текстовий опис навколишнього світу для моделі (компактний, без токенів на вхіді)."""
        events = snapshot.get("recent_events") or []
        events_text = "\n".join(f"- {e}" for e in events) if events else "- подій поки не було"
        idle_min = snapshot.get("idle_minutes", 0)
        return (
            "ЗНІМОК КОНТЕКСТУ (зараз відбувається на екрані комп'ютера):\n"
            f"- час: {snapshot.get('datetime')}\n"
            f"- активне вікно: {snapshot.get('window_title')}\n"
            f"- безперервна робота Windows: {snapshot.get('uptime')}\n"
            f"- користувач неактивний: {idle_min} хв\n"
            f"- батарея: {snapshot.get('battery')}, CPU: {snapshot.get('cpu')}\n"
            f"- останні події в журналі:\n{events_text}"
        )

    # ---------- Стан ----------

    def status(self) -> dict[str, Any]:
        """Поточний стан фонового потоку (для HUD/діагностики)."""
        return {
            "alive": self.alive,
            "next_attempt_in_sec": max(0, int(self._next_attempt - time.time())),
            "silence_streak": self._silence_streak,
            "last_speech": self._last_speech_ts,
        }
