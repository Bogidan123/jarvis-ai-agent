"""Нові системні інструменти J.A.R.V.I.S. (портовані з OpenUltron / OpenJarvis).

Що тут нового порівняно з базовим набором у `windows_agent.py`:

- `get_weather`       — погода без ключів (Open-Meteo);
- `set_reminder` / `list_reminders` / `cancel_reminder` — нагадування;
- `startup_apps` / `set_startup_app` — автозапуск програм (реєстр Windows);
- `clean_temp_files`  — прибирання старих temp-файлів (через підтвердження);
- `close_app`         — закриття програми (через підтвердження);
- `lock_pc`           — замикання екрана;
- `app_usage`         — яка програма відкрита зараз і скільки пам'яті їсть;
- `describe_screen`   — розпізнавання екрана ЛОКАЛЬНОЮ моделлю (Ollama);
- `morning_brief`     — зведення: погода + пошта + календар + нагадування;
- `find_existing_target` — перевірка «існуюче vs нове»: що вже відкрите у Windows.

Жодних нових залежностей: тільки стандартна бібліотека + numpy/Pillow,
які вже є в `requirements.txt`.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import datetime
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

import google_services

REMINDERS_PATH = os.getenv(
    "JARVIS_REMINDERS",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "jarvis_reminders.json"),
)

_confirm_hook: Callable[[str, bool], bool] | None = None
_rem_lock = threading.Lock()
_last_fired_check = 0.0


def set_confirm_hook(fn: Callable[[str, bool], bool] | None) -> None:
    """Підключає функцію підтвердження (зазвичай windows_agent._confirm_action)."""
    global _confirm_hook
    _confirm_hook = fn


def _confirm(description: str, force: bool = True) -> bool:
    if _confirm_hook is None:
        return False
    try:
        return bool(_confirm_hook(description, force))
    except Exception:
        return False


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


# Логгер модуля (підключається з windows_agent: jarvis_tools.set_logger(_log)).
_log_cb: Callable[[str, str], None] | None = None


def set_logger(fn: Callable[[str, str], None] | None) -> None:
    """Підключає логгер (tag, message) для повідомлень із цього модуля."""
    global _log_cb
    _log_cb = fn


def _log(tag: str, message: str) -> None:
    if _log_cb is None:
        return
    try:
        _log_cb(tag, message)
    except Exception:
        pass


# ==========================================
# ПОГОДА (Open-Meteo — без ключів)
# ==========================================

_WMO = {
    0: "ясно", 1: "майже ясно", 2: "мінлива хмарність", 3: "хмарно",
    45: "туман", 48: "паморозь", 51: "легка мряка", 53: "мряка", 55: "сильна мряка",
    61: "легкий дощ", 63: "дощ", 65: "злива", 66: "крижаний дощ",
    71: "легкий сніг", 73: "сніг", 75: "сильний сніг", 77: "снігова крупа",
    80: "дощові зливи", 81: "зливи", 82: "сильні зливи",
    95: "гроза", 96: "гроза з градом", 99: "сильна гроза з градом",
}


def _http_json(url: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "J.A.R.V.I.S/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def get_weather(location: str) -> dict[str, Any]:
    """Актуальна погода й прогноз на сьогодні/завтра для міста.

    Args:
        location: Назва міста або місця, наприклад 'Львів' або 'Lviv'.
    """
    place = (location or "").strip()[:80]
    if not place:
        return {"status": "error", "error": "Не вказано місце."}
    try:
        geo = _http_json("https://geocoding-api.open-meteo.com/v1/search", {"name": place, "count": 1, "language": "en"})
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося знайти місце: {exc}"}
    results = geo.get("results") or []
    if not results:
        return {"status": "error", "error": f"Місце не знайдено: {place}"}
    spot = results[0]
    try:
        wx = _http_json("https://api.open-meteo.com/v1/forecast", {
            "latitude": spot["latitude"],
            "longitude": spot["longitude"],
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
            "timezone": "auto",
            "forecast_days": 2,
        })
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося отримати прогноз: {exc}"}
    cur = wx.get("current") or {}
    day = wx.get("daily") or {}
    code = cur.get("weather_code")
    return {
        "status": "ok",
        "place": f"{spot.get('name')}, {spot.get('country', '')}".strip(", "),
        "now": {
            "temp_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "sky": _WMO.get(code, "невідомо"),
        },
        "today": {
            "max_c": (day.get("temperature_2m_max") or [None])[0],
            "min_c": (day.get("temperature_2m_min") or [None])[0],
            "rain_chance_pct": (day.get("precipitation_probability_max") or [None])[0],
        },
        "tomorrow": {
            "max_c": (day.get("temperature_2m_max") or [None, None])[1],
            "min_c": (day.get("temperature_2m_min") or [None, None])[1],
            "sky": _WMO.get((day.get("weather_code") or [None, None])[1], "невідомо"),
        },
    }


# ==========================================
# НАГАДУВАННЯ
# ==========================================

def _load_reminders() -> list[dict[str, Any]]:
    if not os.path.exists(REMINDERS_PATH):
        return []
    try:
        with open(REMINDERS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_reminders(items: list[dict[str, Any]]) -> None:
    tmp = REMINDERS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, REMINDERS_PATH)


def _parse_when(at: str | None, in_minutes: Any) -> datetime.datetime | None:
    """Розбирає час нагадування: 'YYYY-MM-DD HH:MM' або кількість хвилин."""
    if in_minutes not in (None, "", 0):
        try:
            return datetime.datetime.now() + datetime.timedelta(minutes=float(in_minutes))
        except (TypeError, ValueError):
            pass
    raw = (at or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M", "%H:%M", "%d.%m.%Y"):
        try:
            parsed = datetime.datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            today = datetime.datetime.now().replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
            if today <= datetime.datetime.now():
                today += datetime.timedelta(days=1)
            return today
        if fmt == "%d.%m.%Y":
            return parsed
        return parsed
    return None


def set_reminder(text: str, at: str = "", in_minutes: Any = None) -> dict[str, Any]:
    """Створює нагадування.

    Args:
        text: Що нагадати.
        at: Час у форматі 'YYYY-MM-DD HH:MM' (або 'HH:MM' — сьогодні/завтра).
        in_minutes: Через скільки хвилин (альтернатива до at).
    """
    body = (text or "").strip()
    if not body:
        return {"status": "error", "error": "Порожній текст нагадування."}
    when = _parse_when(at, in_minutes)
    if when is None:
        return {"status": "error", "error": "Не вдалося зрозуміти час. Вкажи at='YYYY-MM-DD HH:MM' або in_minutes=N."}
    with _rem_lock:
        items = _load_reminders()
        item = {
            "id": f"r{len(items) + 1}-{int(time.time()) % 100000}",
            "text": body,
            "at": when.strftime("%Y-%m-%d %H:%M"),
            "created": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        items.append(item)
        _save_reminders(items)
    return {"status": "ok", "id": item["id"], "text": body, "at": item["at"]}


def list_reminders() -> dict[str, Any]:
    """Показує всі активні нагадування."""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with _rem_lock:
        items = [i for i in _load_reminders() if str(i.get("at", "")) >= now]
    return {"status": "ok", "count": len(items), "reminders": items}


def cancel_reminder(id_or_text: str) -> dict[str, Any]:
    """Скасовує нагадування за ідентифікатором або текстом.

    Args:
        id_or_text: Ідентифікатор ('r1-12345') або частина тексту нагадування.
    """
    needle = (id_or_text or "").strip().lower()
    if not needle:
        return {"status": "error", "error": "Порожній запит."}
    with _rem_lock:
        items = _load_reminders()
        kept = [i for i in items if needle not in str(i.get("id", "")).lower() and needle not in str(i.get("text", "")).lower()]
        removed = len(items) - len(kept)
        if removed:
            _save_reminders(kept)
    return {"status": "ok", "removed": removed}


def due_reminders() -> list[dict[str, Any]]:
    """Повертає нагадування, час яких настав, і прибирає їх зі списку."""
    global _last_fired_check
    now_ts = time.time()
    if now_ts - _last_fired_check < 5:
        return []
    _last_fired_check = now_ts
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    fired: list[dict[str, Any]] = []
    with _rem_lock:
        items = _load_reminders()
        kept = []
        for item in items:
            if str(item.get("at", "")) <= now:
                fired.append(item)
            else:
                kept.append(item)
        if fired:
            _save_reminders(kept)
    return fired


# ==========================================
# АВТОЗАПУСК ПРОГРАМ (реєстр Windows)
# ==========================================

_RUN_KEYS = [
    ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run"),
]
_APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


def _startup_entries() -> list[dict[str, Any]]:
    import winreg

    out: list[dict[str, Any]] = []
    for hive_name, key in _RUN_KEYS:
        hive = winreg.HKEY_CURRENT_USER if hive_name == "HKCU" else winreg.HKEY_LOCAL_MACHINE
        try:
            with winreg.OpenKey(hive, key) as k:
                index = 0
                while True:
                    try:
                        name, _cmd, _ = winreg.EnumValue(k, index)
                    except OSError:
                        break
                    index += 1
                    enabled = True
                    try:
                        with winreg.OpenKey(hive, _APPROVED) as a:
                            enabled = winreg.QueryValueEx(a, name)[0][0] != 3
                    except OSError:
                        pass
                    out.append({"name": name, "enabled": enabled, "scope": hive_name})
        except OSError:
            continue
    return out


def startup_apps() -> dict[str, Any]:
    """Показує програми, які запускаються разом із Windows, і стан кожної."""
    try:
        entries = _startup_entries()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    return {"status": "ok", "count": len(entries), "startup_apps": entries}


def set_startup_app(name: str, enabled: bool) -> dict[str, Any]:
    """Вмикає або вимикає автозапуск програми разом із Windows.

    Args:
        name: Назва програми (частковий збіг дозволяється).
        enabled: True — увімкнути, False — вимкнути.
    """
    target = (name or "").strip().lower()
    if not target:
        return {"status": "error", "error": "Не вказано назву програми."}
    try:
        entries = _startup_entries()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    hit = next((e for e in entries if target in str(e["name"]).lower()), None)
    if hit is None:
        return {"status": "error", "error": f"Не знайдено програми автозапуску: {name}"}
    if hit["scope"] == "HKLM":
        return {"status": "error", "error": f"{hit['name']} запускається для всіх користувачів — змінити можна лише через Диспетчер завдань."}
    verb = "увімкнути" if enabled else "вимкнути"
    if not _confirm(f"Змінити автозапуск {hit['name']}: {verb}?"):
        return {"status": "cancelled", "error": "Користувач не підтвердив."}
    try:
        import winreg

        flag = (b"\x02" if enabled else b"\x03") + b"\x00" * 11
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _APPROVED) as k:
            winreg.SetValueEx(k, hit["name"], 0, winreg.REG_BINARY, flag)
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося змінити автозапуск: {exc}"}
    return {"status": "ok", "name": hit["name"], "enabled": bool(enabled)}


# ==========================================
# ПРИБИРАННЯ TEMP
# ==========================================

def _temp_dirs() -> list[str]:
    dirs = [os.environ.get("TEMP", ""), r"C:\Windows\Temp"]
    return list(dict.fromkeys(d for d in dirs if d and os.path.isdir(d)))


def clean_temp_files(older_than_days: int = 1) -> dict[str, Any]:
    """Видаляє старі тимчасові файли (%TEMP% і C:\\Windows\\Temp).

    Args:
        older_than_days: Вік старше за скільки днів вважати старим (за замовчуванням 1).
    """
    try:
        days = max(0, int(older_than_days or 1))
    except (TypeError, ValueError):
        days = 1
    cutoff = time.time() - days * 86400
    total = count = 0
    for folder in _temp_dirs():
        for root, _dirs, files in os.walk(folder):
            for name in files:
                path = os.path.join(root, name)
                try:
                    st = os.stat(path)
                    if st.st_mtime < cutoff:
                        total += st.st_size
                        count += 1
                except OSError:
                    continue
    if not count:
        return {"status": "ok", "deleted": 0, "note": "Немає старих тимчасових файлів."}
    if not _confirm(f"Видалити {count} тимчасових файлів (близько {total / 2**20:.0f} МБ)? Файли в користуванні буде пропущено."):
        return {"status": "cancelled", "error": "Користувач не підтвердив прибирання."}
    freed = deleted = 0
    for folder in _temp_dirs():
        for root, _dirs, files in os.walk(folder):
            for name in files:
                path = os.path.join(root, name)
                try:
                    st = os.stat(path)
                    if st.st_mtime < cutoff:
                        os.remove(path)
                        freed += st.st_size
                        deleted += 1
                except OSError:
                    continue
    return {"status": "ok", "deleted": deleted, "freed_mb": round(freed / 2**20, 1)}


# ==========================================
# ЗАКРИТТЯ ПРОГРАМИ / ЗАМИКАННЯ ЕКРАНА
# ==========================================

_PROTECTED_NAMES = {
    "system", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe",
    "lsass.exe", "smss.exe", "svchost.exe", "dwm.exe", "explorer.exe",
    "audiodg.exe", "runtimebroker.exe", "searchindexer.exe",
}


def close_app(name: str) -> dict[str, Any]:
    """Закриває запущену програму (через підтвердження).

    Args:
        name: Назва програми, наприклад 'chrome' або 'Discord.exe'.
    """
    target = (name or "").strip()
    if not target:
        return {"status": "error", "error": "Не вказано програму."}
    stem = target.lower().removesuffix(".exe")
    if stem in {p.removesuffix(".exe") for p in _PROTECTED_NAMES}:
        return {"status": "error", "error": "Це системна програма — її не закриваю."}
    try:
        listing = subprocess.run(
            ["tasklist", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        ).stdout
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося отримати список процесів: {exc}"}
    pids = []
    for line in listing.splitlines():
        parts = [p.strip('" ') for p in line.split('","')]
        if len(parts) < 2:
            continue
        image = parts[0].lower()
        if image == stem + ".exe" or image.startswith(stem):
            try:
                pids.append(int(parts[1]))
            except ValueError:
                continue
    if not pids:
        return {"status": "error", "error": f"{target} не запущено (або це системний процес)."}
    if not _confirm(f"Закрити {target} ({len(pids)} процесів)? Незбережені дані можуть зникнути."):
        return {"status": "cancelled", "error": "Користувач не підтвердив закриття."}
    # 1) Спроба закрити м'яко (WM_CLOSE) — програма встигає зберегти дані.
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True, timeout=10)
        except Exception:
            continue
    time.sleep(1.5)
    # 2) Хто не закрився — добиваємо примусово.
    forced = 0
    for pid in pids:
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=10
            )
            if result.returncode == 0:
                forced += 1
        except Exception:
            continue
    return {"status": "ok", "closed": len(pids), "forced": forced, "name": target}


def lock_pc() -> dict[str, Any]:
    """Замикає екран комп'ютера (LockWorkStation)."""
    try:
        ctypes.windll.user32.LockWorkStation()
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося замикнути екран: {exc}"}
    return {"status": "ok", "action": "lock"}


# ==========================================
# ВИКОРИСТАННЯ ПРОГРАМ
# ==========================================

def _foreground_app() -> dict[str, Any]:
    """Активне вікно, назва процесу й час бездіяльності."""
    info: dict[str, Any] = {}
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        pid = ctypes.wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        info["foreground_pid"] = int(pid.value)
        image = ""
        try:
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid.value))
            if handle:
                size = ctypes.wintypes.DWORD(260)
                buf = ctypes.create_unicode_buffer(260)
                if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    image = buf.value
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            image = ""
        info["foreground_app"] = os.path.basename(image) if image else "невідомо"
    except Exception as exc:
        info["foreground_app"] = "невідомо"
        info["error"] = str(exc)
    try:
        class _LastInputInfo(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.wintypes.DWORD), ("dwTime", ctypes.wintypes.DWORD)]

        lii = _LastInputInfo()
        lii.cbSize = ctypes.sizeof(_LastInputInfo)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
        idle_ms = (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
        info["idle_seconds"] = int(idle_ms / 1000)
        info["idle"] = idle_ms > 120000
    except Exception:
        pass
    return info


def app_usage(top: int = 8) -> dict[str, Any]:
    """Показує, яка програма відкрита зараз, і найбільші процеси за пам'яттю."""
    info = _foreground_app()
    heavy: dict[str, int] = {}
    try:
        listing = subprocess.run(
            ["tasklist", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        ).stdout
        for line in listing.splitlines():
            parts = [p.strip('" ') for p in line.split('","')]
            if len(parts) < 5:
                continue
            image = parts[0]
            mem_raw = parts[4].replace("K", "").strip()
            try:
                mem_kb = int(mem_raw)
            except ValueError:
                continue
            heavy[image] = heavy.get(image, 0) + mem_kb
    except Exception as exc:
        info["error"] = str(exc)
    ranked = sorted(heavy.items(), key=lambda kv: -kv[1])[: max(1, min(int(top or 8), 20))]
    info["status"] = "ok"
    info["top_apps_by_memory"] = [{"app": name, "ram_mb": round(kb / 1024)} for name, kb in ranked]
    info["disk_c_free_gb"] = round(shutil.disk_usage("C:\\").free / 2**30, 1)
    return info


# ==========================================
# ЛОКАЛЬНЕ РОЗПІЗНАВАННЯ ЕКРАНА
# ==========================================

def describe_screen(question: str = "Що зображено на екрані?") -> dict[str, Any]:
    """Описує, що на екрані, ЛОКАЛЬНОЮ моделлю (Ollama) — зображення не залишає ПК.

    Args:
        question: Питання про екран, наприклад 'Що відкрите у вікні браузера?'.
    """
    model = _env("JARVIS_VISION_MODEL")
    host = _env("OLLAMA_HOST", "http://localhost:11434")
    if not model:
        return {
            "status": "error",
            "error": "Локальна зорова модель не налаштована. Задай JARVIS_VISION_MODEL у .env (напр. qwen2.5vl:3b).",
        }
    try:
        import base64
        import io

        from PIL import ImageGrab

        img = ImageGrab.grab()
        img.thumbnail((896, 896))
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=70)
        payload = {
            "model": model,
            "stream": False,
            "think": False,
            "messages": [{
                "role": "user",
                "content": (question or "Що зображено на екрані?") + " Відповідай коротко українською.",
                "images": [base64.b64encode(buf.getvalue()).decode()],
            }],
        }
        req = urllib.request.Request(
            host.rstrip("/") + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        answer = (data.get("message") or {}).get("content") or ""
        return {"status": "ok", "answer": answer.strip(), "model": model, "private": True}
    except Exception as exc:
        return {"status": "error", "error": f"Локальний розпізнавач екрана: {exc}"}


# ==========================================
# ПЕРЕВІРКА «ІСНУЮЧЕ vs НОВЕ» (EXISTENCE-FIRST)
# ==========================================

# Синоніми для пошуку: запит користувача -> можливі підрядки в заголовках.
_ALIASES: dict[str, tuple[str, ...]] = {
    "гаррі поттер": ("harry potter", "harry potter"),
    "гарри поттер": ("harry potter",),
    "harry potter": ("harry potter",),
    "ютуб": ("youtube", "youtu.be"),
    "ютуба": ("youtube", "youtu.be"),
    "youtube": ("youtube", "youtu.be"),
    "код": ("visual studio code",),
    "vscode": ("visual studio code",),
    "vs code": ("visual studio code",),
    "visual studio code": ("visual studio code",),
    "телеграм": ("telegram",),
    "telegram": ("telegram",),
    "спотіфай": ("spotify",),
    "spotify": ("spotify",),
    "нетфлікс": ("netflix",),
    "netflix": ("netflix",),
    "браузер": ("chrome", "edge", "firefox"),
}

# Вікна самого HUD не враховуються — інакше агент «знайде» сам себе.
_SELF_TITLE_MARK = "j.a.r.v.i.s"


def _user32() -> Any:
    """Окремий handle на user32.

    Важливо: НЕ використовуємо ctypes.windll.user32 — він спільний для всього
    процесу (зокрема для pygetwindow), і задані тут argtypes зламали б чужі виклики.
    """
    return ctypes.WinDLL("user32", use_last_error=True)


def _window_titles() -> list[dict[str, Any]]:
    """Перелік видимих вікон Windows: заголовок + hwnd (через win32 API, без залежностей)."""
    out: list[dict[str, Any]] = []
    try:
        user32 = _user32()
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    except Exception:
        return out

    # Без явних argtypes ctypes передає hwnd як 32-бітний int і ламає 64-бітні хендли.
    try:
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
        user32.IsWindowVisible.restype = ctypes.c_bool
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_wchar),
            ctypes.c_int,
        ]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.EnumWindows.argtypes = [EnumWindowsProc, ctypes.c_void_p]
        user32.EnumWindows.restype = ctypes.c_bool
    except Exception:
        pass

    def _callback(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title or _SELF_TITLE_MARK in title.lower():
                return True
            out.append({"title": title, "hwnd": int(hwnd or 0)})
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(EnumWindowsProc(_callback), None)
    except Exception:
        pass
    return out


def _browser_tabs() -> list[dict[str, Any]]:
    """Вкладки браузерів через CDP (Chrome/Edge з відкритим debug-портом).

    Якщо браузер запущено без --remote-debugging-port, список буде порожній —
    тоді збіг шукається за заголовками вікон (активна вкладка входить у них).
    """
    tabs: list[dict[str, Any]] = []
    ports = [9222, 9223, 9229]
    for port in ports:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.2) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("type") != "page":
                continue
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            if not title and not url:
                continue
            tabs.append({
                "title": title or url,
                "url": url,
                "tab_id": str(item.get("id") or ""),
                "browser": "browser",
                "cdp_port": port,
            })
    return tabs


def _running_apps() -> list[str]:
    """Назви запущених процесів (напр. ['chrome.exe', 'Code.exe'])."""
    try:
        listing = subprocess.run(
            ["tasklist", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        ).stdout
    except Exception:
        return []
    names: list[str] = []
    for line in listing.splitlines():
        parts = [p.strip('" ') for p in line.split('","')]
        if parts and parts[0]:
            names.append(parts[0])
    return names


def _needles(query: str) -> list[str]:
    """Список підрядків, за якими шукаємо: сам запит + синоніми."""
    raw = (query or "").strip().lower()
    if not raw:
        return []
    out = [raw] if len(raw) >= 3 else []
    out.extend(_ALIASES.get(raw, ()))
    # Окремо перевіряємо багатослівний синонім, якщо запит має кілька слів.
    for key, values in _ALIASES.items():
        if key in raw:
            out.extend(values)
    seen: set[str] = set()
    result: list[str] = []
    for item in out:
        item = item.strip().lower()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def find_existing_target(query: str, activate: bool = False) -> dict[str, Any]:
    """Перевіряє, чи вже відкрите потрібне вікно, вкладка або програма.

    Користуйся ПЕРЕД відкриттям нової вкладки, пошуком фільму чи запуском програми:
    якщо збіг знайдено — перемикайся на існуючий об'єкт, а не відкривай дублікат.

    Args:
        query: Що шукаємо: назва фільму, сайту або програми ('Гаррі Поттер', 'YouTube', 'код').
        activate: True — перемкнути фокус на знайдене вікно/вкладку.
    """
    raw = (query or "").strip()
    if not raw:
        return {"status": "error", "error": "Порожній запит."}

    needles = _needles(raw)
    if not needles:
        return {"status": "error", "error": "Порожній запит."}

    windows = _window_titles()
    tabs = _browser_tabs()
    apps = _running_apps()

    matches: list[dict[str, Any]] = []

    # 1) Вікна Windows (у заголовку браузера є заголовок активної вкладки).
    for idx, win in enumerate(windows):
        title_low = win["title"].lower()
        for needle in needles:
            if needle and needle in title_low:
                matches.append({
                    "kind": "window",
                    "title": win["title"],
                    "index": idx,
                    "hwnd": win["hwnd"],
                    "matched_on": needle,
                })
                break

    # 2) Вкладки браузерів через CDP.
    for idx, tab in enumerate(tabs):
        haystack = f"{tab['title']} {tab['url']}".lower()
        for needle in needles:
            if needle and needle in haystack:
                matches.append({
                    "kind": "tab",
                    "title": tab["title"],
                    "index": idx,
                    "url": tab["url"],
                    "tab_id": tab["tab_id"],
                    "cdp_port": tab["cdp_port"],
                    "matched_on": needle,
                })
                break

    # 3) Уже запущені програми (напр. браузер чи плеєр відкритий, але іншої вкладки немає).
    app_matches: list[str] = []
    for name in apps:
        stem = name.lower().removesuffix(".exe")
        if len(stem) < 3:
            continue
        for needle in needles:
            for word in needle.split():
                if len(word) < 3:
                    continue
                if word in stem or stem in word:
                    app_matches.append(name)
                    break
            else:
                continue
            break

    activated: dict[str, Any] | None = None
    if activate and matches:
        activated = _activate_match(matches[0])

    return {
        "status": "ok",
        "query": raw,
        "found": bool(matches or app_matches),
        "matches": matches[:10],
        "running_apps": app_matches[:10],
        "windows_scanned": len(windows),
        "tabs_scanned": len(tabs),
        "activated": activated,
        "note": (
            "Об'єкт уже відкрито — перемкнись на нього (focus_window / activate), не відкривай новий."
            if (matches or app_matches)
            else "Нічого не знайдено — можна відкривати нове."
        ),
    }


def _activate_match(match: dict[str, Any]) -> dict[str, Any]:
    """Перемикає фокус на знайдене вікно або вкладку."""
    try:
        if match.get("kind") == "tab" and match.get("tab_id"):
            port = match.get("cdp_port")
            ok = False
            for method in ("GET", "PUT"):
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/json/activate/{match['tab_id']}", method=method
                    )
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        ok = resp.status < 400
                    if ok:
                        break
                except Exception:
                    continue
            return {
                "status": "ok" if ok else "error",
                "kind": "tab",
                "title": match.get("title"),
                "url": match.get("url"),
                "note": "" if ok else "Вкладку не вдалося перемкнути через CDP — сфокусуй вікно браузера.",
            }

        hwnd = match.get("hwnd")
        if not hwnd:
            return {"status": "error", "error": "Немає hwnd для перемикання."}
        user32 = _user32()
        try:
            user32.IsIconic.argtypes = [ctypes.c_void_p]
            user32.IsIconic.restype = ctypes.c_bool
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.SetForegroundWindow.restype = ctypes.c_bool
        except Exception:
            pass
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        ok = bool(user32.SetForegroundWindow(hwnd))
        return {
            "status": "ok" if ok else "error",
            "kind": "window",
            "title": match.get("title"),
            "note": "" if ok else "Windows не дозволила перемкнути фокус — сфокусуй вікно вручну.",
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


# ==========================================
# ПОВНОЕКРАННЕ ВІДЕО (Chrome / Edge / VLC)
# ==========================================

# Підказки в заголовках вікон, у яких може грати відео.
_VIDEO_WINDOW_HINTS = (
    "vlc media player",
    "vlc",
    "potplayer",
    "mpv",
    "kmplayer",
    "media player",
    "microsoft edge",
    "edge",
    "chrome",
    "netflix",
    "films & tv",
)


def _set_foreground(hwnd: int) -> bool:
    """Виводить вікно на передній план (SetForegroundWindow + AttachThreadInput)."""
    try:
        user32 = _user32()
        try:
            user32.GetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.GetForegroundWindow.restype = ctypes.c_void_p
            user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.ShowWindow.restype = ctypes.c_bool
            user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
            user32.BringWindowToTop.restype = ctypes.c_bool
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.SetForegroundWindow.restype = ctypes.c_bool
        except Exception:
            pass
        current = user32.GetForegroundWindow()
        cur_tid = ctypes.windll.kernel32.GetWindowThreadProcessId(current, None)
        our_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        attached = False
        if cur_tid and cur_tid != our_tid:
            attached = bool(user32.AttachThreadInput(our_tid, cur_tid, True))
        try:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
        finally:
            if attached:
                user32.AttachThreadInput(our_tid, cur_tid, False)
        return ok
    except Exception:
        return False


def _double_click(x: int, y: int) -> None:
    """Подвійний клік мишею через Win32 (не залежить від розкладки клавіатури)."""
    user32 = ctypes.windll.user32
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.08)
    for _ in range(2):
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
        time.sleep(0.04)
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
        time.sleep(0.06)


def fullscreen_video() -> dict[str, Any]:
    """Розгортає відео на весь екран: знаходить вікно браузера/плеєра, виводить його
    на передній план і подвійним кліком (65% ширини, 45% висоти екрана — правіше
    від лівого HUD) вмикає повноекранний режим.

    Незалежно від розкладки клавіатури: клік робиться мишею, без «F» чи комбінацій клавіш.
    """
    windows = _window_titles()
    if not windows:
        return {"status": "error", "error": "Не вдалося знайти жодного вікна."}

    candidates = [
        w for w in windows
        if any(hint in w["title"].lower() for hint in _VIDEO_WINDOW_HINTS)
    ]
    if not candidates:
        return {
            "status": "error",
            "error": "Не знайдено вікно браузера або плеєра (Chrome/Edge/VLC).",
        }

    # Пріоритет: те, що вже активне; інакше — перший кандидат.
    try:
        fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        fg = 0
    target = next((w for w in candidates if w["hwnd"] == fg), candidates[0])

    if not _set_foreground(target["hwnd"]):
        _log("СИСТЕМА", "Windows не дала перемкнути фокус на вікно — пробую клікнути просто.")
    time.sleep(0.5)

    try:
        screen_w = int(ctypes.windll.user32.GetSystemMetrics(0))
        screen_h = int(ctypes.windll.user32.GetSystemMetrics(1))
    except Exception:
        screen_w, screen_h = 1920, 1080
    x = int(screen_w * 0.65)
    y = int(screen_h * 0.45)

    try:
        _double_click(x, y)
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося зробити подвійний клік: {exc}"}

    time.sleep(0.6)
    return {
        "status": "ok",
        "window": target["title"],
        "clicked": {"x": x, "y": y},
        "note": "Відео розгорнуто подвійним кліком (миша — без залежності від розкладки).",
    }


# ==========================================
# РАНКОВЕ ЗВЕДЕННЯ
# ==========================================

def morning_brief(city: str = "") -> dict[str, Any]:
    """Зведення за ранок: погода, непрочитана пошта, події календаря, нагадування.

    Args:
        city: Місто для погоди (за замовчуванням — з пам'яті або Львів).
    """
    brief: dict[str, Any] = {"status": "ok", "city": city or "Львів"}

    try:
        brief["weather"] = get_weather(brief["city"])
    except Exception as exc:
        brief["weather"] = {"status": "error", "error": str(exc)}

    if google_services.gmail_configured():
        try:
            mail = google_services.gmail_check(3)
            brief["mail"] = {
                "unread_total": mail.get("unread_total"),
                "messages": mail.get("messages", [])[:3],
            } if mail.get("status") == "ok" else mail
        except Exception as exc:
            brief["mail"] = {"status": "error", "error": str(exc)}
    else:
        brief["mail"] = {"status": "skipped", "error": "Gmail не налаштовано."}

    if google_services.calendar_configured():
        try:
            brief["calendar"] = google_services.calendar_events("today", 1)
        except Exception as exc:
            brief["calendar"] = {"status": "error", "error": str(exc)}
    else:
        brief["calendar"] = {"status": "skipped", "error": "Календар не підключено."}

    try:
        brief["reminders"] = list_reminders()
    except Exception as exc:
        brief["reminders"] = {"status": "error", "error": str(exc)}

    return brief

def notify_security_alert(message):
    """Озвучує сповіщення безпеки."""
    print(f"[SECURITY ALERT] {message}")
    return f"Сповіщено: {message}"
