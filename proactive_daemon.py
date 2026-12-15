"""
proactive_daemon.py — проактивна свідомість і внутрішній планувальник J.A.R.V.I.S.

Модуль ізольований: не імпортує жодного іншого файлу проєкту, працює у фоновому
daemon-потоці і не відкриває жодних консольних вікон.

Використання:

    from proactive_daemon import ProactiveDaemon

    daemon = ProactiveDaemon(on_proactive_message=lambda text, priority="normal": ...)
    daemon.start()
    ...
    daemon.stop()

Нагадування зберігаються у jarvis_reminders.json поруч із цим модулем, щоб не
губилися під час перезапуску.
"""

from __future__ import annotations

import ctypes
import json
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Callable, Dict, List, Optional

__all__ = ["ProactiveDaemon"]


# --------------------------------------------------------------------------- #
# Константи
# --------------------------------------------------------------------------- #

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jarvis_reminders.json")

CHECK_INTERVAL = 30          # секунд між перевірками стану

COOLDOWN_SECONDS = 15 * 60   # антиспам: 15 хвилин на однотипне сповіщення

BATTERY_LOW_PERCENT = 20     # низький заряд
RAM_CRITICAL_PERCENT = 90   # критичне завантаження RAM
CPU_CRITICAL_PERCENT = 92   # критичне завантаження CPU
OVERLOAD_DURATION = 120     # протягом 2+ хвилин (сек)

NIGHT_START_HOUR = 2        # нічний контекстний статус
NIGHT_END_HOUR = 4
NIGHT_END_MINUTE = 30

NIGHT_HUMOR = [
    "Осінь — це коли комп'ютер думає, що він пінгвін, а не робітник.",
    "Година 3 ночі — це коли навіть шрифти виглядають підозріло.",
    "Ви не спите. Нічого, я теж не спав. Ми з вогоньковою дружбою.",
    "Нічний режим активовано. Режим «я ще не здав жодного дедлайну» — теж.",
]

# Повідомлення, які не мають повторюватися (одноразові попередження)
_ONE_SHOT_TYPES = {"battery_low"}


# --------------------------------------------------------------------------- #
# Допоміжні функції доступу до системи
# --------------------------------------------------------------------------- #

def _load_psutil():
    """Імпортує psutil, якщо встановлено; інакше повертає None."""
    try:
        import psutil  # type: ignore
        return psutil
    except Exception:
        return None


def _windows_battery() -> Optional[tuple]:
    """
    Заряд батареї через ctypes (Windows GetSystemPowerStatus).
    Повертає (percent, is_plugged) або None.
    """
    if os.name != "nt":
        return None
    try:
        class _POWER_STATUS(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_byte),
                ("BatteryFlag", ctypes.c_byte),
                ("BatteryLifePercent", ctypes.c_byte),
                ("Reserved1", ctypes.c_byte),
                ("BatteryLifeTime", ctypes.c_ulong),
                ("BatteryFullLifeTime", ctypes.c_ulong),
            ]

        status = _POWER_STATUS()
        # 0 = unknown battery
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            return None
        if status.BatteryFlag == 255 or status.ACLineStatus == 255:
            return None
        plugged = status.ACLineStatus == 1
        percent = int(status.BatteryLifePercent)
        if percent < 0 or percent > 100:
            return None
        if status.BatteryFlag == 128:  # no battery
            return None
        return (percent, plugged)
    except Exception:
        return None


def _battery_info(psutil_mod) -> Optional[tuple]:
    """Заряд батареї: спершу psutil, потім ctypes. -> (percent, plugged) | None"""
    if psutil_mod is not None:
        try:
            bat = psutil_mod.sensors_battery()
            if bat is not None:
                return (int(bat.percent), bool(bat.power_plugged))
        except Exception:
            pass
    return _windows_battery()


def _ram_percent(psutil_mod) -> Optional[float]:
    if psutil_mod is None:
        return None
    try:
        return float(psutil_mod.virtual_memory().percent)
    except Exception:
        return None


def _cpu_percent(psutil_mod) -> Optional[float]:
    if psutil_mod is None:
        return None
    try:
        # перший вимір завжди 0.0, тому робимо короткий синхронний інтервал
        psutil_mod.cpu_percent(interval=None)
        time.sleep(0.25)
        return float(psutil_mod.cpu_percent(interval=None))
    except Exception:
        return None


def _user_is_active(idle_threshold: int = 300) -> bool:
    """Чи працює користувач зараз (idle менше N секунд). Windows GetLastInputInfo."""
    if os.name != "nt":
        return True
    try:
        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_ulong)]

        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return True
        millis = ctypes.windll.kernel32.GetTickCount() - info.dwTime
        return (millis / 1000.0) < idle_threshold
    except Exception:
        return True


# --------------------------------------------------------------------------- #
# Клас
# --------------------------------------------------------------------------- #

class ProactiveDaemon:
    """
    Фоновий демон проактивної поведінки J.A.R.V.I.S.

    Відповідає за:
      * внутрішній планувальник нагадувань (з персистентністю у JSON);
      * моніторинг батареї / RAM / CPU;
      * нічний контекстний статус;
      * антиспам-cooldown для системних сповіщень.
    """

    def __init__(
        self,
        on_proactive_message: Optional[Callable[[str, str], None]] = None,
        state_file: str = STATE_FILE,
        check_interval: int = CHECK_INTERVAL,
    ) -> None:
        if on_proactive_message is not None and not callable(on_proactive_message):
            raise TypeError("on_proactive_message має бути викликаємим об'єктом")

        self.on_proactive_message = on_proactive_message
        self.state_file = state_file
        self.check_interval = max(5, int(check_interval))

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

        self._reminders: Dict[str, dict] = {}
        self._last_fired: Dict[str, float] = {}      # тип повідомлення -> unixtime
        self._one_shot_done: Dict[str, bool] = {}     # одноразові попередження
        self._overload_since: Optional[float] = None  # з коли перевантаження
        self._night_fired_for: Optional[str] = None    # ключ ночі (YYYY-MM-DD)
        self._psutil = _load_psutil()

        self._load_reminders()

    # ----------------------------------------------------------------- #
    # Життєвий цикл
    # ----------------------------------------------------------------- #

    def start(self) -> None:
        """Запускає фоновий потік (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, name="jarvis-proactive-daemon", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Коректно зупиняє фоновий потік."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ----------------------------------------------------------------- #
    # Внутрішній цикл
    # ----------------------------------------------------------------- #

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._check_reminders()
                self._check_system()
            except Exception:
                # демон ніколи не має падати
                pass

            # коротка реакція на зупинку, але повний інтервал для перевірок
            self._stop_event.wait(self.check_interval)

    # ----------------------------------------------------------------- #
    # Планувальник нагадувань
    # ----------------------------------------------------------------- #

    def add_reminder(self, seconds: int, message: str) -> dict:
        """
        Додає нагадування через `seconds` секунд.
        Повертає dict нагадування (з полем "id").
        """
        delay = max(1, int(seconds))
        rid = uuid.uuid4().hex[:12]
        now = time.time()
        reminder = {
            "id": rid,
            "message": str(message),
            "seconds": delay,
            "created_at": now,
            "due_at": now + delay,
        }
        with self._lock:
            self._reminders[rid] = reminder
            self._save_reminders()
        return dict(reminder)

    def list_reminders(self) -> List[dict]:
        """Повертає список активних нагадувань (копія)."""
        with self._lock:
            return [dict(r) for r in self._reminders.values()]

    def cancel_reminder(self, reminder_id: str) -> dict:
        """
        Скасовує нагадування за id.
        Повертає скасоване нагадування або {} (якщо не знайдено).
        """
        with self._lock:
            removed = self._reminders.pop(str(reminder_id), None)
            if removed is not None:
                self._save_reminders()
        return dict(removed) if removed else {}

    def _check_reminders(self) -> None:
        now = time.time()
        due: List[dict] = []
        with self._lock:
            for rid, rem in list(self._reminders.items()):
                if rem.get("due_at", 0) <= now:
                    due.append(rem)
                    self._reminders.pop(rid, None)
            if due:
                self._save_reminders()

        for rem in due:
            if self.on_proactive_message is None:
                continue
            try:
                self.on_proactive_message(rem.get("message", ""), "normal")
            except Exception:
                pass

    # ----------------------------------------------------------------- #
    # Персистентність
    # ----------------------------------------------------------------- #

    def _load_reminders(self) -> None:
        try:
            if not os.path.exists(self.state_file):
                return
            with open(self.state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return
            reminders = data.get("reminders", {})
            if not isinstance(reminders, dict):
                return
            with self._lock:
                for rid, rem in reminders.items():
                    if isinstance(rem, dict) and "due_at" in rem:
                        self._reminders[str(rid)] = dict(rem)
        except Exception:
            # пошкоджений/недоступний файл не повинен ламати демон
            self._reminders = {}

    def _save_reminders(self) -> None:
        try:
            tmp = self.state_file + ".tmp"
            payload = {
                "version": 1,
                "saved_at": time.time(),
                "reminders": self._reminders,
            }
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_file)
        except Exception:
            pass

    # ----------------------------------------------------------------- #
    # Антиспам
    # ----------------------------------------------------------------- #

    def _cooldown_ok(self, kind: str) -> bool:
        """True, якщо для цього типу повідомлення минув cooldown."""
        with self._lock:
            if kind in _ONE_SHOT_TYPES and self._one_shot_done.get(kind):
                return False
            last = self._last_fired.get(kind)
            if last is not None and (time.time() - last) < COOLDOWN_SECONDS:
                return False
            self._last_fired[kind] = time.time()
            if kind in _ONE_SHOT_TYPES:
                self._one_shot_done[kind] = True
            return True

    def _emit(self, kind: str, text: str, priority: str = "normal") -> bool:
        """Відправляє повідомлення, якщо дозволяє антиспам."""
        if self.on_proactive_message is None:
            return False
        if not self._cooldown_ok(kind):
            return False
        try:
            self.on_proactive_message(text, priority)
            return True
        except Exception:
            return False

    # ----------------------------------------------------------------- #
    # Системний моніторинг
    # ----------------------------------------------------------------- #

    def _check_system(self) -> None:
        self._check_battery()
        self._check_overload()
        self._check_night_context()

    def _check_battery(self) -> None:
        info = _battery_info(self._psutil)
        if info is None:
            return
        percent, plugged = info
        if plugged:
            # зарядка підключена — попередження більше не актуальне
            with self._lock:
                self._one_shot_done.pop("battery_low", None)
            return
        if percent < BATTERY_LOW_PERCENT:
            self._emit(
                "battery_low",
                f"⚡ Заряд акумулятора — {percent}%. Рекомендую підключити живлення, "
                "а то я почну заздалегідь ховати важливі файли.",
                "high",
            )

    def _check_overload(self) -> None:
        ram = _ram_percent(self._psutil)
        cpu = _cpu_percent(self._psutil)
        overloaded = False
        reasons: List[str] = []

        if ram is not None and ram > RAM_CRITICAL_PERCENT:
            overloaded = True
            reasons.append(f"RAM {ram:.0f}%")
        if cpu is not None and cpu > CPU_CRITICAL_PERCENT:
            overloaded = True
            reasons.append(f"CPU {cpu:.0f}%")

        if not overloaded:
            self._overload_since = None
            return

        now = time.time()
        with self._lock:
            if self._overload_since is None:
                self._overload_since = now
                return
            duration = now - self._overload_since

        if duration >= OVERLOAD_DURATION:
            detail = ", ".join(reasons)
            self._emit(
                "overload",
                f"🔥 Система перевантажена вже {int(duration // 60)} хв ({detail}). "
                "Можливо, варто закрити кілька важких процесів.",
                "high",
            )

    def _check_night_context(self) -> None:
        now = datetime.now()
        hour = now.hour
        in_window = (
            hour == NIGHT_START_HOUR
            or (hour == NIGHT_END_HOUR and now.minute < NIGHT_END_MINUTE)
            or (NIGHT_START_HOUR < hour < NIGHT_END_HOUR)
        )
        if not in_window:
            return
        if not _user_is_active():
            return

        night_key = now.strftime("%Y-%m-%d")
        with self._lock:
            if self._night_fired_for == night_key:
                return
            self._night_fired_for = night_key

        humor = NIGHT_HUMOR[now.minute % len(NIGHT_HUMOR)]
        self._emit(
            "night_context",
            f"🌙 {now.strftime('%H:%M')} — нічний статус: ви ще в роботі. {humor}",
            "low",
        )
