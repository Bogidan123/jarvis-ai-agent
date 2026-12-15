import ast
import ctypes
from ctypes import wintypes
import datetime
import importlib
import io
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from tkinter import messagebox, scrolledtext
from typing import Any
import urllib.parse
import webbrowser
# DPI-awareness потрібен ДО створення вікон: інакше координати кліків, скріншотів і док-панелі «пливуть».
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
import pyautogui  # noqa: E402
import pygetwindow as gw  # noqa: E402
import pyperclip  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from google.genai import types  # noqa: E402
from PIL import Image  # noqa: E402
from playwright.sync_api import Browser, Page, Playwright, sync_playwright  # noqa: E402
import audio_engine  # noqa: E402  — весь звук (мікрофон, VAD, TTS) живе тут
import brain  # noqa: E402  — Gemini API, системний промпт, історія діалогу, довготривала пам'ять
import browser_pilot  # noqa: E402  — медіа-ключі, повний екран, перемотка YouTube, вкладки браузера
import consciousness_loop  # noqa: E402  — автономний потік думок: ініціатива, тиша, рефлексія
import device_hub  # noqa: E402  — пристрої, екран, Bluetooth, звук, проєкторний HUD
import google_services  # noqa: E402  — Gmail (App Password) і Google Calendar (.ics)
import jarvis_tools  # noqa: E402  — нові системні інструменти (погода, нагадування, автозапуск тощо)
import mobile_bridge  # noqa: E402  — HTTP/PWA-місток «телефон ↔ Джарвіс» (порт 8765)
import orb  # noqa: E402  — нейронна сфера HUD (порт OpenUltron)
import proactive_daemon  # noqa: E402  — проактивний демон: нагадування, батарея, RAM/CPU
import skill_forge  # noqa: E402  — Forge власних навичок (create/list/delete + динамічні інструменти)
import task_manager  # noqa: E402  — неблокуючі фонові задачі (ThreadPoolExecutor)
from brain import add_note, forget, list_memory, remember, update_profile  # noqa: E402  — інструменти пам'яті
from google_services import (  # noqa: E402  — інструменти пошти й календаря
    calendar_events,
    gmail_cancel_draft,
    gmail_check,
    gmail_draft,
    gmail_send_pending,
)
from jarvis_tools import (  # noqa: E402  — нові системні інструменти
    app_usage,
    clean_temp_files,
    close_app,
    describe_screen,
    find_existing_target,
    get_weather,
    lock_pc,
    morning_brief,
    set_reminder,
    set_startup_app,
    startup_apps,
)

# Комп'ютерний зір (камера + Air Canvas). Модуль тягне opencv/mediapipe,
# тому підключається м'яко: без цих пакетів решта агента працює як завжди.
try:
    import vision_hand  # noqa: E402
except Exception:  # pragma: no cover
    vision_hand = None  # type: ignore[assignment]

# Корінь проєкту в sys.path — щоб коректно імпортувати захищене ядро _protected_core.guard.
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)
from _protected_core import guard as core_guard  # noqa: E402  — охоронець ядра (read-only)

load_dotenv()
pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.03  # було 0.12 — кожна дія миші/клавіатури тепер у 4 рази швидша
MODEL_NAME = brain.MODEL_NAME
ADDRESS = brain.ADDRESS  # як Джарвіс звертається до вас
# Налаштування звука (SAMPLE_RATE, VAD_THRESHOLD, TTS_*, ELEVENLABS_* тощо)
# живуть у модулі audio_engine — тут дублювати їх не потрібно.
SHOT_W = int(os.getenv("JARVIS_SHOT_W", "1280"))  # максимальна ширина скріншота, що йде в модель
SCREEN_CONTEXT = os.getenv("JARVIS_SCREEN_CONTEXT", "0") != "0"  # 1 = надсилати екран з кожним запитом (повільніше)
CONFIRM_TIMEOUT = float(os.getenv("JARVIS_CONFIRM_TIMEOUT", "120"))  # скільки чекати на підтвердження (сек)
BROWSER_IDLE_CLOSE = float(os.getenv("JARVIS_BROWSER_IDLE", "150"))  # секунд простою — закриваємо Chromium, щоб не тримати RAM
AUTO_SLEEP_SEC = float(os.getenv("JARVIS_AUTO_SLEEP", "900"))  # 15 хв тиші — Джарвіс тихо засинає
# Модулі, які перезавантажуються на льоту (гаряче reload без перезапуску програми).
RELOADABLE_MODULES = (
    "brain",
    "model_router",
    "browser_pilot",
    "device_hub",
    "proactive_daemon",
    "skill_forge",
    "task_manager",
    "memory_engine",
    "consciousness_loop",
    "mobile_bridge",
    "vision_hand",
)
_pw: Playwright | None = None
_browser: Browser | None = None
_page: Page | None = None
_pending_screenshot: tuple[bytes, str] | None = None
_auto_approve_session = False
_shot_scale = 1.0  # реальні пікселі / пікселі скріншота, який бачить модель
_app: "JarvisHUD | None" = None
_brain_ref: Any = None  # живий екземпляр brain.Brain (для автономної рефлексії)
_consciousness: "consciousness_loop.AutonomousConsciousness | None" = None
CONVERSATION_WINDOW_SEC = consciousness_loop.CONVERSATION_WINDOW_SEC  # 15 с відкритого діалогу
APP_ALIASES = {
    "блокнот": "notepad.exe",
    "notepad": "notepad.exe",
    "калькулятор": "calc.exe",
    "calculator": "calc.exe",
    "провідник": "explorer.exe",
    "explorer": "explorer.exe",
    "термінал": "wt.exe",
    "terminal": "wt.exe",
    "powershell": "powershell.exe",
    "cmd": "cmd.exe",
    "командний рядок": "cmd.exe",
    "диспетчер завдань": "taskmgr.exe",
    "task manager": "taskmgr.exe",
    "paint": "mspaint.exe",
    "налаштування": "ms-settings:",
    "settings": "ms-settings:",
    "spotify": "spotify:",
    "steam": "steam://open/main",
}
_PROTECTED_PROCESSES = {
    "system", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe",
    "lsass.exe", "smss.exe", "svchost.exe", "dwm.exe",
}

# ==========================================
# ГОЛОС (озвучення) — реалізація в модулі audio_engine

# ==========================================

def _speak(text: str) -> None:
    """Озвучує текст через audio_engine (з повагою до перемикача «ГОЛОС» у HUD)."""
    if _app is not None and not _app.tts_enabled:
        return
    # Стан заглушення дублюємо тут: команду «замовкни» може дати сам агент,
    # і відповідь після неї не повинна озвучуватися.
    if not brain.agent_state().get("voice", True):
        return
    if _app is not None:
        _app.speaking = True
    try:
        audio_engine.speak(text)
    finally:
        if _app is not None:
            _app.speaking = False

def _log(tag: str, message: str) -> None:
    if _app is not None:
        _app.enqueue_ui(lambda: _app.append_log(tag, message))

def _set_status(state: str, text: str) -> None:
    if _app is not None:
        _app.enqueue_ui(lambda: _app.set_state(state, text))

# Аудіо-двигун пише в той самий лог і показує той самий статус у HUD.
audio_engine.set_logger(_log)
audio_engine.set_status_callback(_set_status)
# Мозок (Gemini API, системний промпт, історія, пам'ять) теж пише в цей лог.
brain.set_logger(_log)
brain.set_status_callback(_set_status)
# Системні інструменти jarvis_tools — теж у цей лог.
jarvis_tools.set_logger(_log)

# ==========================================
# ГЛОБАЛЬНІ ОБ'ЄКТИ: ФОНОВІ ЗАДАЧІ ТА КАМЕРА

# ==========================================

_task_manager: task_manager.TaskManager | None = None  # керує фоновими задачами
_vision_ctrl: Any = None  # HandVisionController (камера + Air Canvas)
_vision_lock = threading.Lock()


def _get_task_manager() -> task_manager.TaskManager:
    """Створює (один раз) менеджер фонових задач із мапою інструментів."""
    global _task_manager
    if _task_manager is None:
        _task_manager = task_manager.TaskManager(
            max_workers=6,
            tool_map=TOOLS_MAP,
            exec_tool=_exec_tool,
            post_ui=lambda fn: _app.enqueue_ui(fn) if _app is not None else None,
            on_task_done=_on_task_done,
            on_task_error=_on_task_error,
        )
    return _task_manager


def _on_task_done(task: task_manager.BackgroundTask) -> None:
    _log("СИСТЕМА", f"✅ Фонова задача {task.task_id} завершена: {task.name}")


def _on_task_error(task: task_manager.BackgroundTask, error: str) -> None:
    _log("СИСТЕМА", f"❌ Фонова задача {task.task_id} впала: {error[:300]}")


def _exec_tool(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Виконує інструмент агента за назвою (спільний для мозку й TaskManager)."""
    fn = TOOLS_MAP.get(name)
    if fn is None:
        return {"status": "error", "error": f"Невідомий інструмент: {name}"}
    try:
        result = fn(**(params or {}))
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    status = result.get("status") if isinstance(result, dict) else "ok"
    if status not in ("ok", None):
        reason = result.get("error") or result.get("message") or status
        _log("СИСТЕМА", f"{name}: {reason}")
    return result

# ==========================================
# ЕКРАН

# ==========================================

def _grab_screen(quality: int = 50) -> tuple[bytes, int, int]:
    """Робить легкий (зменшений) JPEG-скріншот. Оновлює _shot_scale для перерахунку координат."""
    global _shot_scale
    img: Image.Image = pyautogui.screenshot()
    real_w, real_h = img.size
    if real_w > SHOT_W:
        img = img.resize((SHOT_W, int(real_h * SHOT_W / real_w)), Image.BILINEAR)
    _shot_scale = real_w / img.size[0]
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue(), img.size[0], img.size[1]

def _to_real(value: int) -> int:
    return int(round(value * _shot_scale))

def _to_shot(value: int) -> int:
    return int(round(value / _shot_scale))

def _capture_screen_context_jpeg() -> tuple[bytes | None, str]:
    """Швидкий скріншот екрана + назва активного вікна."""
    try:
        active = gw.getActiveWindow()
        active_title = active.title.strip() if active and active.title else "Невідомо"
    except Exception:
        active_title = "Невідомо"
    if not SCREEN_CONTEXT:
        return None, f"Зараз активне вікно: '{active_title}'. (Скріншот не надсилається автоматично — якщо треба бачити екран, виклич desktop_screenshot.)"
    try:
        data, w, h = _grab_screen(quality=50)
        info = (
            f"Скріншот екрана: {w}x{h} пікселів (координати для mouse_click бери саме з цього зображення). "
            f"Зараз активне вікно: '{active_title}'."
        )
        return data, info
    except Exception:
        return None, f"Зараз активне вікно: '{active_title}'."

def _confirm_action(description: str, force: bool = False) -> bool:
    """Запитує підтвердження. force=True — завжди питати (небезпечні дії), навіть у режимі без підтверджень."""
    if not force and ((_app is not None and _app.hands_free_actions) or _auto_approve_session):
        return True
    if _app is None:
        return False
    short_desc = description.splitlines()[0]
    _speak(f"Потрібне підтвердження, {ADDRESS}: {short_desc}")
    result_event = threading.Event()
    expired = threading.Event()
    decision = {"ok": False}

    def ask_in_ui() -> None:
        global _auto_approve_session
        _app.set_state("confirm", "ОЧІКУЮ ПІДТВЕРДЖЕННЯ")
        if force:
            ans = messagebox.askyesno(
                "J.A.R.V.I.S. — Небезпечна дія",
                f"{description}\n\nДозволити?",
                parent=_app.root,
            )
            decision["ok"] = bool(ans) and not expired.is_set()
        else:
            ans = messagebox.askyesnocancel(
                "J.A.R.V.I.S. — Підтвердження дії",
                f"{description}\n\n"
                "• Так (Yes) — виконати цю дію\n"
                "• Ні (No) — дозволити ВСІ дії для поточної задачі\n"
                "• Скасувати (Cancel) — заборонити дію",
                parent=_app.root,
            )
            if expired.is_set():
                pass  # відповідь запізнилась, дію вже скасовано
            elif ans is True:
                decision["ok"] = True
            elif ans is False:
                _auto_approve_session = True
                decision["ok"] = True
                _app.append_log("СИСТЕМА", "Увімкнено авто-підтвердження до кінця поточної задачі.")
            else:
                decision["ok"] = False
        _app.set_state("thinking", "ВИКОНУЮ ЗАВДАННЯ...")
        result_event.set()
    _app.enqueue_ui(ask_in_ui)
    if not result_event.wait(CONFIRM_TIMEOUT):
        expired.set()
        _log("СИСТЕМА", "Час на підтвердження вийшов — дію скасовано.")
        return False
    return decision["ok"]

# Небезпечні дії з jarvis_tools (прибирання temp, закриття програми, автозапуск)
# проходять через той самий механізм підтвердження, що й решта системних дій.
jarvis_tools.set_confirm_hook(_confirm_action)

def _ensure_browser() -> Page:
    global _pw, _browser, _page
    if _page is not None and not _page.is_closed():
        return _page
    _close_browser()  # прибрати попередній сеанс, інакше новий Playwright не стартує
    _pw = sync_playwright().start()
    _browser = _pw.chromium.launch(headless=False)
    context = _browser.new_context(viewport={"width": 1280, "height": 800})
    _page = context.new_page()
    return _page

def _close_browser() -> None:
    global _pw, _browser, _page
    for close in (getattr(_browser, "close", None), getattr(_pw, "stop", None)):
        try:
            if close:
                close()
        except Exception:
            pass
    _page = None
    _browser = None
    _pw = None

def _find_windows(title_part: str) -> list[Any]:
    """Вікна за частиною заголовка (власне вікно Джарвіса виключено)."""
    needle = title_part.lower()
    return [
        w for w in gw.getAllWindows()
        if w.title and needle in w.title.lower() and "j.a.r.v.i.s." not in w.title.lower()
    ]

# ==========================================
# ІНСТРУМЕНТИ БРАУЗЕРА

# ==========================================

def open_in_default_browser(url: str) -> dict[str, Any]:
    """Відкриває сайт у основному браузері користувача (Chrome/Edge з його акаунтами).
    Args:
        url: Адреса сайту, наприклад https://youtube.com
    """
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    webbrowser.open(url)
    return {"status": "ok", "opened_in_default_browser": url}

def web_search(query: str) -> dict[str, Any]:
    """Шукає в Google в основному браузері користувача.
    Args:
        query: Пошуковий запит.
    """
    url = "https://www.google.com/search?q=" + urllib.parse.quote_plus(query)
    webbrowser.open(url)
    return {"status": "ok", "searched": query}

def browser_open(url: str) -> dict[str, Any]:
    """Відкриває URL у керованому браузері Chromium (Playwright) для автоматизації кліків та читання сторінок.
    Args:
        url: Повна адреса сайту.
    """
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    page = _ensure_browser()
    page.goto(url, wait_until="domcontentloaded", timeout=30000)
    return {"status": "ok", "url": page.url, "title": page.title()}

def browser_click(selector_or_text: str) -> dict[str, Any]:
    """Натискає елемент на вебсторінці в керованому браузері за CSS-селектором або видимим текстом.
    Args:
        selector_or_text: CSS-селектор або видимий текст кнопки/посилання.
    """
    page = _ensure_browser()
    try:
        page.locator(selector_or_text).first.click(timeout=5000)
        return {"status": "ok", "clicked": selector_or_text, "url": page.url}
    except Exception:
        try:
            page.get_by_text(selector_or_text, exact=False).first.click(timeout=5000)
            return {"status": "ok", "clicked_text": selector_or_text, "url": page.url}
        except Exception as exc:
            return {"status": "error", "error": str(exc)}

def browser_type(selector: str, text: str, press_enter: bool = False) -> dict[str, Any]:
    """Вводить текст у поле на вебсторінці в керованому браузері.
    Args:
        selector: CSS-селектор поля вводу.
        text: Текст для введення.
        press_enter: Чи натискати Enter після введення.
    """
    page = _ensure_browser()
    try:
        locator = page.locator(selector).first
        locator.click(timeout=5000)
        locator.fill(text)
        if press_enter:
            locator.press("Enter")
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        return {"status": "ok", "typed": text, "url": page.url}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def browser_get_text() -> dict[str, Any]:
    """Повертає адресу, заголовок і текстовий вміст сторінки в керованому браузері."""
    page = _ensure_browser()
    text = page.inner_text("body")
    if len(text) > 5000:
        text = text[:5000] + "\n... [текст обрізано]"
    return {"status": "ok", "url": page.url, "title": page.title(), "text": text}

def browser_screenshot() -> dict[str, Any]:
    """Робить скріншот сторінки в керованому браузері для візуального аналізу."""
    global _pending_screenshot
    page = _ensure_browser()
    _pending_screenshot = (page.screenshot(type="jpeg", quality=70), "image/jpeg")
    return {"status": "ok", "message": "Скріншот браузера зроблено і передано на перегляд."}

# ==========================================
# ІНСТРУМЕНТИ WINDOWS: ПРОГРАМИ, ВІКНА, ФАЙЛИ, СИСТЕМА

# ==========================================

def _start_menu_search(name: str) -> None:
    pyautogui.press("win")
    time.sleep(0.4)
    pyperclip.copy(name)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.5)
    pyautogui.press("enter")

def open_app(command_or_path: str) -> dict[str, Any]:
    """Відкриває ВСЕ: програму за назвою ('Chrome', 'Telegram', 'блокнот'), файл, папку, URI ('ms-settings:display') або команду.
    Args:
        command_or_path: Назва програми, шлях до файлу/папки, URI або команда.
    """
    raw = command_or_path.strip()
    target = APP_ALIASES.get(raw.lower(), raw)
    if not _confirm_action(f"Відкрити:\n{raw}"):
        return {"status": "cancelled", "message": "Користувач скасував запуск."}
    try:
        expanded = os.path.expanduser(target)
        if os.path.exists(expanded):
            os.startfile(expanded)
            method = "path"
        elif re.match(r"^[a-zA-Z][\w+.-]+:", target):
            os.startfile(target)
            method = "uri"
        elif shutil.which(target.split()[0]):
            # Команда з аргументами виконується через shell, тому питаємо завжди.
            if len(target.split()) > 1 and not _confirm_action(f"Виконати команду:\n{target}", force=True):
                return {"status": "cancelled", "message": "Користувач скасував запуск."}
            subprocess.Popen(target, shell=True)
            method = "command"
        else:
            _start_menu_search(target)
            method = "start_menu_search"
        time.sleep(0.4)
        return {"status": "ok", "started": raw, "method": method}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def set_brightness(percent: int) -> dict[str, Any]:
    """Встановлює яскравість екрана ноутбука.
    Args:
        percent: Яскравість від 0 до 100.
    """
    level = max(0, min(100, int(percent)))
    cmd = (
        "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods)"
        f".WmiSetBrightness(1,{level})"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, timeout=15)
        return {"status": "ok" if r.returncode == 0 else "error", "brightness": level}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def set_dark_mode(enabled: bool) -> dict[str, Any]:
    """Вмикає темну або світлу тему Windows (для системи і програм).
    Args:
        enabled: True — темна тема, False — світла.
    """
    import winreg
    value = 0 if enabled else 1
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            0,
            winreg.KEY_SET_VALUE,
        )
        for name in ("AppsUseLightTheme", "SystemUsesLightTheme"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)
        winreg.CloseKey(key)
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "ImmersiveColorSet", 2, 200, None)
        return {"status": "ok", "dark_mode": enabled}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def set_wallpaper(image_path: str) -> dict[str, Any]:
    """Змінює шпалери робочого столу.
    Args:
        image_path: Шлях до зображення (jpg/png/bmp).
    """
    resolved = os.path.abspath(os.path.expanduser(image_path))
    if not os.path.exists(resolved):
        return {"status": "error", "error": f"Файл не знайдено: {resolved}"}
    ok = ctypes.windll.user32.SystemParametersInfoW(20, 0, resolved, 3)
    return {"status": "ok" if ok else "error", "wallpaper": resolved}

def open_settings(page: str = "") -> dict[str, Any]:
    """Відкриває налаштування Windows.
    Args:
        page: Розділ: 'display', 'sound', 'bluetooth', 'network-wifi', 'batterysaver', 'personalization', 'apps-volume', 'windowsupdate', 'privacy'. Порожньо — головна.
    """
    try:
        os.startfile(f"ms-settings:{page}")
        return {"status": "ok", "page": page or "home"}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def power_action(action: str) -> dict[str, Any]:
    """Керування живленням ПК.
    Args:
        action: 'lock', 'sleep', 'shutdown', 'restart', 'logoff', 'cancel' (скасувати вимкнення).
    """
    action = action.lower()
    if action in {"shutdown", "restart", "logoff"}:
        if not _confirm_action(f"Дія живлення: {action}", force=True):
            return {"status": "cancelled", "message": "Користувач скасував."}
    try:
        if action == "lock":
            ctypes.windll.user32.LockWorkStation()
        elif action == "sleep":
            subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
        elif action == "shutdown":
            subprocess.Popen(["shutdown", "/s", "/t", "5"])
        elif action == "restart":
            subprocess.Popen(["shutdown", "/r", "/t", "5"])
        elif action == "logoff":
            subprocess.Popen(["shutdown", "/l"])
        elif action == "cancel":
            subprocess.Popen(["shutdown", "/a"])
        else:
            return {"status": "error", "error": f"Невідома дія: {action}"}
        return {"status": "ok", "action": action}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def system_status() -> dict[str, Any]:
    """Повертає стан системи: батарея, оперативна пам'ять, вільне місце на диску C:, поточний час."""
    class _PowerStatus(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
            ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
            ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD),
        ]
    class _MemStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]
    info: dict[str, Any] = {"status": "ok", "time": datetime.datetime.now().strftime("%H:%M, %d.%m.%Y")}
    try:
        ps = _PowerStatus()
        ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps))
        info["battery_percent"] = None if ps.BatteryLifePercent == 255 else int(ps.BatteryLifePercent)
        info["charging_or_plugged_in"] = ps.ACLineStatus == 1
        ms = _MemStatus()
        ms.dwLength = ctypes.sizeof(_MemStatus)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
        info["ram_used_percent"] = int(ms.dwMemoryLoad)
        info["ram_total_gb"] = round(ms.ullTotalPhys / 1024 ** 3, 1)
        usage = shutil.disk_usage("C:\\")
        info["disk_c_free_gb"] = round(usage.free / 1024 ** 3, 1)
    except Exception as exc:
        info["warning"] = str(exc)
    return info

def save_screenshot(path: str = "") -> dict[str, Any]:
    """Зберігає скріншот усього екрана у файл PNG (за замовчуванням — у Зображення/Screenshots).
    Args:
        path: Шлях до файлу або папки. Порожньо — стандартна папка зі скріншотами.
    """
    stamp = datetime.datetime.now().strftime("screenshot_%Y%m%d_%H%M%S.png")
    try:
        if not path:
            target = os.path.join(os.path.expanduser("~"), "Pictures", "Screenshots", stamp)
        else:
            target = os.path.abspath(os.path.expanduser(path))
            if os.path.isdir(target):
                target = os.path.join(target, stamp)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        pyautogui.screenshot().save(target)
        return {"status": "ok", "saved_to": target}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def set_volume(percent: int) -> dict[str, Any]:
    """Встановлює точну гучність Windows.
    Args:
        percent: Гучність від 0 до 100.
    """
    level = max(0, min(100, int(percent)))
    pyautogui.press("volumedown", presses=50, interval=0.005)
    if level:
        pyautogui.press("volumeup", presses=round(level / 2), interval=0.005)
    return {"status": "ok", "volume": level}

def clipboard(action: str, text: str = "") -> dict[str, Any]:
    """Читає або змінює буфер обміну.
    Args:
        action: 'get' — прочитати, 'set' — записати text.
        text: Текст для запису (для 'set').
    """
    if action == "get":
        return {"status": "ok", "text": pyperclip.paste()[:4000]}
    if action == "set":
        pyperclip.copy(text)
        return {"status": "ok", "length": len(text)}
    return {"status": "error", "error": "action має бути 'get' або 'set'"}

def list_directory(path: str = ".") -> dict[str, Any]:
    """Показує файли та папки за вказаним шляхом у Windows.
    Args:
        path: Шлях до папки, наприклад 'C:\\Users\\dell\\Desktop' або '~/Downloads'.
    """
    resolved = os.path.expanduser(path)
    if not os.path.exists(resolved):
        return {"status": "error", "error": f"Шлях не існує: {resolved}"}
    items = []
    for name in sorted(os.listdir(resolved))[:80]:
        full = os.path.join(resolved, name)
        items.append({"name": name, "is_dir": os.path.isdir(full)})
    return {"status": "ok", "path": os.path.abspath(resolved), "items": items}

def find_files(query: str, root: str = "~", max_results: int = 20) -> dict[str, Any]:
    """Шукає файли та папки за частиною назви (до 5 секунд).
    Args:
        query: Частина назви файлу або папки.
        root: Де шукати, за замовчуванням домашня папка.
        max_results: Максимум результатів.
    """
    needle = query.lower()
    start = os.path.expanduser(root)
    skip = {"appdata", "node_modules", ".git", "windows", "$recycle.bin", "program files",
            "program files (x86)", "__pycache__", ".venv", "venv"}
    deadline = time.time() + 5
    results: list[str] = []
    for dirpath, dirnames, filenames in os.walk(start):
        dirnames[:] = [d for d in dirnames if d.lower() not in skip]
        for name in dirnames + filenames:
            if needle in name.lower():
                results.append(os.path.join(dirpath, name))
                if len(results) >= max_results:
                    return {"status": "ok", "results": results}
        if time.time() > deadline:
            break
    return {"status": "ok", "results": results, "note": "пошук обмежено 5 секундами"}

def read_text_file(path: str) -> dict[str, Any]:
    """Читає вміст текстового файлу на комп'ютері.
    Args:
        path: Шлях до файлу.
    """
    resolved = os.path.expanduser(path)
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(8000)
        return {"status": "ok", "path": resolved, "content": content}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def write_text_file(path: str, content: str) -> dict[str, Any]:
    """Створює або перезаписує текстовий файл на комп'ютері.
    Args:
        path: Шлях до файлу.
        content: Текст для запису.
    """
    resolved = os.path.abspath(os.path.expanduser(path))
    # Захищене ядро (_protected_core, .env, CLAUDE.md) недоступне і для звичайних інструментів.
    blocked_reason = core_guard.path_block_reason(resolved)
    if blocked_reason:
        return {"status": "error", "error": f"Запис заблоковано: {blocked_reason}"}
    if not _confirm_action(f"Записати файл:\n{resolved}"):
        return {"status": "cancelled", "message": "Користувач скасував запис файлу."}
    try:
        parent = os.path.dirname(os.path.abspath(resolved))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(resolved, "w", encoding="utf-8") as f:
            f.write(content)
        return {"status": "ok", "path": resolved, "bytes": len(content.encode("utf-8"))}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def file_operation(action: str, source: str, destination: str = "") -> dict[str, Any]:
    """Операції з файлами і папками.
    Args:
        action: 'copy', 'move', 'rename', 'delete' (у Кошик), 'mkdir'.
        source: Шлях до файлу/папки (для mkdir — шлях нової папки).
        destination: Куди копіювати/переміщати або нова назва/шлях (для rename).
    """
    src = os.path.abspath(os.path.expanduser(source))
    dst = os.path.abspath(os.path.expanduser(destination)) if destination else ""
    # Захищене ядро не можна видаляти, перейменовувати, копіювати чи переміщати.
    for candidate in (src, dst):
        if not candidate:
            continue
        blocked_reason = core_guard.path_block_reason(candidate)
        if blocked_reason:
            return {"status": "error", "error": f"Операцію заблоковано: {blocked_reason}"}
    try:
        if action == "mkdir":
            os.makedirs(src, exist_ok=True)
            return {"status": "ok", "created": src}
        if not os.path.exists(src):
            return {"status": "error", "error": f"Не існує: {src}"}
        if action == "delete":
            if not _confirm_action(f"Видалити у Кошик:\n{src}", force=True):
                return {"status": "cancelled", "message": "Користувач скасував видалення."}
            method = "DeleteDirectory" if os.path.isdir(src) else "DeleteFile"
            safe = src.replace("'", "''")
            ps = (
                "Add-Type -AssemblyName Microsoft.VisualBasic; "
                f"[Microsoft.VisualBasic.FileIO.FileSystem]::{method}('{safe}','OnlyErrorDialogs','SendToRecycleBin')"
            )
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=30)
            return {"status": "ok" if r.returncode == 0 else "error", "deleted": src}
        if action in {"copy", "move", "rename"}:
            if not dst:
                return {"status": "error", "error": "Потрібен destination."}
            if action == "rename" and os.path.dirname(destination) == "":
                dst = os.path.join(os.path.dirname(src), destination)
            if not _confirm_action(f"{action}:\n{src}\n→ {dst}"):
                return {"status": "cancelled", "message": "Користувач скасував."}
            if action == "copy":
                if os.path.isdir(src):
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dst)
            else:
                shutil.move(src, dst)
            return {"status": "ok", "action": action, "from": src, "to": dst}
        return {"status": "error", "error": f"Невідома дія: {action}"}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def list_windows() -> dict[str, Any]:
    """Повертає список відкритих вікон з заголовками та координатами (у системі координат скріншота)."""
    windows = []
    for win in gw.getAllWindows():
        if win.title and win.title.strip():
            windows.append({
                "title": win.title,
                "left": _to_shot(win.left),
                "top": _to_shot(win.top),
                "width": _to_shot(win.width),
                "height": _to_shot(win.height),
                "is_active": win.isActive,
            })
    return {"status": "ok", "windows": windows[:40]}

def focus_window(title_part: str) -> dict[str, Any]:
    """Знаходить вікно за частиною заголовка та виводить його на передній план.
    Args:
        title_part: Частина назви вікна, наприклад 'Notepad', 'Chrome', 'Telegram'.
    """
    matches = _find_windows(title_part)
    if not matches:
        return {"status": "error", "error": f"Вікно з '{title_part}' не знайдено."}
    win = matches[0]
    try:
        if win.isMinimized:
            win.restore()
        try:
            win.activate()
        except Exception:
            pyautogui.press("alt")  # обхід блокування фокуса Windows
            win.activate()
        time.sleep(0.15)
        return {"status": "ok", "title": win.title}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def window_control(
    title_part: str,
    action: str,
    x: int = -1,
    y: int = -1,
    width: int = -1,
    height: int = -1,
) -> dict[str, Any]:
    """Керує вікном: закрити, згорнути, розгорнути, відновити, перемістити/змінити розмір.
    Args:
        title_part: Частина заголовка вікна.
        action: 'close', 'minimize', 'maximize', 'restore', 'move_resize'.
        x: Нова позиція зліва (координати скріншота, -1 = не міняти).
        y: Нова позиція зверху (-1 = не міняти).
        width: Нова ширина (-1 = не міняти).
        height: Нова висота (-1 = не міняти).
    """
    matches = _find_windows(title_part)
    if not matches:
        return {"status": "error", "error": f"Вікно з '{title_part}' не знайдено."}
    win = matches[0]
    title = win.title
    try:
        if action == "close":
            win.close()
        elif action == "minimize":
            win.minimize()
        elif action == "maximize":
            win.maximize()
        elif action == "restore":
            win.restore()
        elif action == "move_resize":
            if win.isMaximized:
                win.restore()
            if width >= 0 and height >= 0:
                win.resizeTo(_to_real(width), _to_real(height))
            if x >= 0 and y >= 0:
                win.moveTo(_to_real(x), _to_real(y))
        else:
            return {"status": "error", "error": f"Невідома дія: {action}"}
        return {"status": "ok", "window": title, "action": action}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def kill_process(name: str) -> dict[str, Any]:
    """Примусово завершує процес за назвою (наприклад 'chrome', 'notepad.exe').
    Args:
        name: Назва процесу.
    """
    exe = name if name.lower().endswith(".exe") else name + ".exe"
    if exe.lower() in _PROTECTED_PROCESSES or exe.lower().removesuffix(".exe") in _PROTECTED_PROCESSES:
        return {"status": "error", "error": f"Процес {exe} системний — завершувати його заборонено."}
    if not _confirm_action(f"Завершити процес: {exe}", force=True):
        return {"status": "cancelled", "message": "Користувач скасував."}
    try:
        r = subprocess.run(["taskkill", "/IM", exe, "/F"], capture_output=True, timeout=10)
        return {"status": "ok" if r.returncode == 0 else "error", "process": exe, "returncode": r.returncode}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def desktop_screenshot() -> dict[str, Any]:
    """Робить свіжий скріншот усього екрана Windows (вищої якості), щоб агент бачив вікна, кнопки та координати."""
    global _pending_screenshot
    data, w, h = _grab_screen(quality=75)
    _pending_screenshot = (data, "image/jpeg")
    return {"status": "ok", "screenshot_width": w, "screenshot_height": h,
            "message": f"Скріншот ({w}x{h}) передано на перегляд. Координати для mouse_click — з нього."}

def mouse_click(x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
    """Натискає мишею за координатами зі скріншота (x, y).
    Args:
        x: Координата X на скріншоті.
        y: Координата Y на скріншоті.
        button: 'left', 'right' або 'middle'.
        clicks: Кількість кліків.
    """
    if not _confirm_action(f"Клік мишею ({button}, x={x}, y={y}, clicks={clicks})"):
        return {"status": "cancelled", "message": "Користувач скасував клік."}
    try:
        pyautogui.click(x=_to_real(x), y=_to_real(y), clicks=clicks, button=button)
        return {"status": "ok", "x": x, "y": y, "button": button, "clicks": clicks}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def mouse_scroll(amount: int) -> dict[str, Any]:
    """Прокручує колесо миші вгору (додатне число) або вниз (від'ємне).
    Args:
        amount: Величина прокрутки.
    """
    pyautogui.scroll(amount)
    return {"status": "ok", "scrolled": amount}

def keyboard_type(text: str, press_enter: bool = False) -> dict[str, Any]:
    """Вводить текст в активне вікно Windows (підтримує українську/кирилицю).
    Args:
        text: Текст для введення.
        press_enter: Чи натиснути Enter після введення.
    """
    preview = text if len(text) <= 60 else text[:57] + "..."
    if not _confirm_action(f"Ввести текст з клавіатури:\n'{preview}'"):
        return {"status": "cancelled", "message": "Користувач скасував введення тексту."}
    try:
        pyperclip.copy(text)
        time.sleep(0.05)
        pyautogui.hotkey("ctrl", "v")
        if press_enter:
            time.sleep(0.05)
            pyautogui.press("enter")
        return {"status": "ok", "typed_length": len(text)}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def press_key(key: str, times: int = 1) -> dict[str, Any]:
    """Натискає одну клавішу (enter, esc, tab, f5, up, down, left, right, space, delete, backspace тощо).
    Args:
        key: Назва клавіші у форматі PyAutoGUI.
        times: Кількість натискань.
    """
    try:
        pyautogui.press(key, presses=max(1, min(times, 50)), interval=0.02)
        return {"status": "ok", "key": key, "times": times}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def keyboard_hotkey(keys: list[str]) -> dict[str, Any]:
    """Натискає комбінацію клавіш у Windows (наприклад ['ctrl', 's'], ['alt', 'tab'], ['win', 'd']).
    Args:
        keys: Список клавіш у форматі PyAutoGUI.
    """
    if not _confirm_action(f"Натиснути комбінацію клавіш:\n{' + '.join(keys)}"):
        return {"status": "cancelled", "message": "Користувач скасував натискання клавіш."}
    try:
        pyautogui.hotkey(*keys)
        return {"status": "ok", "keys": keys}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

def wait(seconds: float) -> dict[str, Any]:
    """Чекає вказану кількість секунд (до 10), наприклад поки програма завантажиться.
    Args:
        seconds: Кількість секунд.
    """
    time.sleep(max(0.0, min(float(seconds), 10.0)))
    return {"status": "ok", "waited": seconds}

def run_powershell(command: str) -> dict[str, Any]:
    """Виконує команду PowerShell. Універсальний інструмент для будь-яких системних змін: реєстр, служби, мережа, Wi-Fi, процеси, встановлення програм (winget) тощо.
    Args:
        command: Команда PowerShell.
    """
    if not _confirm_action(f"Виконати команду PowerShell:\n{command}", force=True):
        return {"status": "cancelled", "message": "Користувач скасував виконання команди."}
    try:
        ps_cmd = f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; {command}"
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            timeout=40,
        )
        stdout = result.stdout.decode("utf-8", errors="replace")
        stderr = result.stderr.decode("utf-8", errors="replace")
        return {
            "status": "ok" if result.returncode == 0 else "error",
            "returncode": result.returncode,
            "stdout": stdout[:3000],
            "stderr": stderr[:1500],
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

# ==========================================
# КЕРУВАННЯ ВЛАСНИМ СТАНОМ: ВИМКНЕННЯ ТА ЗАГЛУШЕННЯ
# ==========================================

def shutdown_jarvis() -> dict[str, Any]:
    """Коректно завершує роботу Джарвіса: коротко прощається й закриває HUD."""
    _log("СИСТЕМА", "Завершую роботу за командою користувача.")
    _speak(f"Вимикаюсь, {ADDRESS}. До зустрічі.")
    if _app is None:
        return {"status": "error", "error": "HUD не запущено."}
    # Закриття відкладаємо, щоб встигнути попрощатися голосом.
    _app.enqueue_ui(lambda: _app.root.after(800, _app._quit))
    return {"status": "ok", "message": "Джарвіс вимикається."}


def mute_jarvis(mode: str = "all") -> dict[str, Any]:
    """Заглушає агента за командою користувача («замовкни», «тихо», «не слухай»).

    Args:
        mode: 'voice' — вимкнути озвучення (TTS), 'mic' — вимкнути автономне прослуховування,
              'all' — обидва (лишається лише текстовий ввід у HUD), 'on' — увімкнути назад.
    """
    raw = (mode or "all").strip().lower()
    if raw not in {"voice", "mic", "all", "on"}:
        return {"status": "error", "error": f"Невідомий режим: {mode}. Дозволено: voice, mic, all, on."}
    if _app is None:
        return {"status": "error", "error": "HUD не запущено."}

    if raw == "voice":
        want_voice, want_mic = False, None
    elif raw == "mic":
        want_voice, want_mic = None, False
    elif raw == "on":
        want_voice, want_mic = True, True
    else:
        want_voice, want_mic = False, False

    # Перемикачі кнопок живуть у Tk-потці — змінюємо їх через черту інтерфейсу.
    def _apply() -> None:
        if want_voice is not None:
            _app.set_tts_enabled(want_voice)
        if want_mic is not None:
            _app.set_auto_listen_enabled(want_mic)

    _app.enqueue_ui(_apply)
    brain.set_agent_state(voice=want_voice, mic=want_mic)

    state = brain.agent_state()
    parts = []
    if not state.get("voice", True):
        parts.append("голос вимкнено")
    if not state.get("mic", True):
        parts.append("мікрофон вимкнено")
    return {
        "status": "ok",
        "mode": raw,
        "voice_enabled": state.get("voice", True),
        "mic_enabled": state.get("mic", True),
        "message": ("Заглушено: " + ", ".join(parts)) if parts else "Усе увімкнено.",
    }


# ==========================================
# ГАРЯЧЕ ПЕРЕЗАВАНТАЖЕННЯ МОДУЛІВ (без перезапуску програми)
# ==========================================

def _refresh_tools_map() -> list[str]:
    """Поновлює посилання на функції інструментів після reload модулів.

    Після importlib.reload() старі об'єкти функцій лишаються «мертвими»,
    тож усі інструменти з перезавантажених модулів беремо знову.
    """
    updated: list[str] = []
    for index, fn in enumerate(list(TOOLS_LIST)):
        module_name = getattr(fn, "__module__", "") or ""
        if module_name not in RELOADABLE_MODULES:
            continue
        module = sys.modules.get(module_name)
        fresh = getattr(module, getattr(fn, "__name__", ""), None) if module else None
        if callable(fresh):
            TOOLS_LIST[index] = fresh
            TOOLS_MAP[fresh.__name__] = fresh
            updated.append(fresh.__name__)
    return updated


def reload_system() -> dict[str, Any]:
    """Перезавантажує робочі модулі на льоту: код оновлюється без перезапуску програми.

    Використовуй після того, як користувач попросив «перезавантаж систему»,
    «перезапусти модулі», «онови себе» або щойно зберегів зміни у VS Code.
    """
    if _app is None:
        return {"status": "error", "error": "HUD не запущено."}
    return _app.hot_reload_modules()


# ==========================================
# САМОВДОСКОНАЛЕННЯ (self-modification) — під суворим контролем _protected_core/guard.py
# ==========================================

BACKUP_DIR = os.path.join(_PROJECT_ROOT, "_backups")


def _resolve_code_path(file_path: str) -> str:
    """Шлях до модуля: відносний — відносно кореня проєкту, абсолютний — як є."""
    raw = str(file_path or "").strip().replace("/", os.sep)
    if not raw:
        return ""
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        expanded = os.path.join(_PROJECT_ROOT, expanded)
    return os.path.abspath(expanded)


def _is_project_module(path: str) -> bool:
    """Чи належить файл власним модулям проєкту (*.py у корені проєкту)."""
    if not path.lower().endswith(".py"):
        return False
    root = os.path.normcase(os.path.abspath(_PROJECT_ROOT))
    target = os.path.normcase(os.path.abspath(path))
    return target.startswith(root + os.sep)


def _append_security_log(line: str) -> None:
    """Пише примітку про спробу самомодифікації у постійний журнал."""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(os.path.join(BACKUP_DIR, "self_modify.log"), "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {line}\n")
    except Exception:
        pass


def self_read_code(file_path: str, start_line: int = 1, end_line: int = 200) -> dict[str, Any]:
    """Читає власний код Джарвіса (модулі проєкту) для аналізу та покращення.
    Args:
        file_path: Модуль проєкту, наприклад 'brain.py', 'audio_engine.py', 'jarvis_tools.py'.
        start_line: Перша зчитувана лінія (з 1).
        end_line: Остання зчитувана лінія.
    """
    resolved = _resolve_code_path(file_path)
    if not resolved:
        return {"status": "error", "error": "Не вказано file_path."}
    allowed, reason = core_guard.check_path_access(resolved)
    if not allowed:
        _log("СИСТЕМА", f"self_read_code: доступ заблоковано — {reason}")
        return {"status": "error", "error": f"Доступ заблоковано: {reason}"}
    if not _is_project_module(resolved):
        return {"status": "error", "error": "Читати можна лише власні модулі проєкту (*.py у корені проєкту)."}
    if not os.path.isfile(resolved):
        return {"status": "error", "error": f"Файл не знайдено: {resolved}"}
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    start = max(1, int(start_line or 1))
    end = max(start, int(end_line or start))
    chunk = lines[start - 1:end]
    body = "".join(f"{start + i:>4}| {line}" for i, line in enumerate(chunk))
    return {
        "status": "ok",
        "path": resolved,
        "start_line": start,
        "end_line": end,
        "total_lines": len(lines),
        "content": body[:8000],
    }


def self_evolve_code(file_path: str, target_block: str, replacement_code: str, reason: str) -> dict[str, Any]:
    """Змінює власний код Джарвіса: додає функції, виправляє баги, створює плагін-модулі.
    Args:
        file_path: Модуль, який треба змінити ('brain.py', 'plugins/my_plugin.py').
        target_block: Точний фрагмент коду, який замінюєш. Порожній рядок — створення нового файлу.
        replacement_code: Новий код, який вставляється замість target_block.
        reason: Коротке пояснення, навіщо потрібна ця зміна.
    """
    resolved = _resolve_code_path(file_path)
    if not resolved:
        return {"status": "error", "error": "Не вказано file_path."}
    if not _is_project_module(resolved):
        return {"status": "error", "error": "Змінювати можна лише власні модулі проєкту (*.py у корені проєкту)."}

    allowed, access_reason = core_guard.check_path_access(resolved)
    if not allowed:
        _log("СИСТЕМА", f"self_evolve_code: зміну захищеного шляху заблоковано — {access_reason}")
        _append_security_log(f"BLOCKED path | {resolved} | {access_reason}")
        return {"status": "error", "error": f"Зміну заблоковано: {access_reason}", "blocked": True}

    # Головна перевірка: охоронець ядра (шлях + заборонені функції/виклики + синтаксис).
    ok, guard_reason = core_guard.validate_code_modification(resolved, target_block, replacement_code)
    if not ok:
        _log("СИСТЕМА", f"self_evolve_code: зміну заблоковано ядром — {guard_reason}")
        _append_security_log(f"BLOCKED guard | {resolved} | {guard_reason}")
        return {"status": "error", "error": f"Зміну заблоковано: {guard_reason}", "blocked": True}

    if not _confirm_action(
        f"Самовдосконалення: змінити {os.path.basename(resolved)}\n"
        f"Причина: {reason}",
        force=True,
    ):
        _append_security_log(f"CANCELLED | {resolved} | {reason}")
        return {"status": "cancelled", "message": "Користувач скасував самостійну зміну коду."}

    existed = os.path.isfile(resolved)
    original = ""
    if existed:
        try:
            with open(resolved, "r", encoding="utf-8") as f:
                original = f.read()
        except Exception as exc:
            return {"status": "error", "error": f"Не вдалося прочитати файл: {exc}"}

    # 1) Бекап із таймстемпом у папку _backups/
    backup_path = ""
    if existed:
        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = os.path.join(BACKUP_DIR, f"{os.path.basename(resolved)}.{stamp}.bak")
            shutil.copy2(resolved, backup_path)
        except Exception as exc:
            return {"status": "error", "error": f"Не вдалося створити бекап: {exc}"}

    # 2) Формуємо новий вміст файлу
    old_block = str(target_block or "")
    new_code = str(replacement_code or "")
    if not existed:
        if old_block.strip():
            return {"status": "error", "error": "Файл не існує — замінювати фрагмент немає чого. Для створення модуля передай порожній target_block."}
        new_text = new_code
    elif not old_block.strip():
        # Додавання нового блоку в кінець файлу.
        new_text = original + ("" if original.endswith("\n") or not original else "\n") + new_code
    elif old_block not in original:
        return {"status": "error", "error": "Фрагмент target_block не знайдено у файлі — зміну не застосовано."}
    else:
        new_text = original.replace(old_block, new_code, 1)

    # 3) Перевірка синтаксису ВСЬОГО файлу через ast.parse до запису
    try:
        ast.parse(new_text)
    except SyntaxError as exc:
        if backup_path and os.path.exists(backup_path):
            shutil.copy2(backup_path, resolved)
        _log("СИСТЕМА", f"self_evolve_code: синтаксична помилка, зміну відкочено — {exc.msg}")
        _append_security_log(f"ROLLBACK syntax | {resolved} | {exc.msg}")
        return {"status": "error", "error": f"Синтаксична помилка (рядок {exc.lineno}): {exc.msg}. Зміну не застосовано.", "rolled_back": True}
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося перевірити синтаксис: {exc}"}

    # 4) Запис
    try:
        parent = os.path.dirname(resolved)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(resolved, "w", encoding="utf-8") as f:
            f.write(new_text)
    except Exception as exc:
        if backup_path and os.path.exists(backup_path):
            shutil.copy2(backup_path, resolved)
        return {"status": "error", "error": f"Не вдалося записати файл: {exc}", "rolled_back": bool(backup_path)}

    # 5) Фінальна перевірка синтаксису записаного файлу; при помилці — відкат із бекапу
    try:
        with open(resolved, "r", encoding="utf-8") as f:
            written = f.read()
        ast.parse(written)
    except Exception as exc:
        if backup_path and os.path.exists(backup_path):
            shutil.copy2(backup_path, resolved)
        elif not existed and os.path.exists(resolved):
            os.remove(resolved)
        _log("СИСТЕМА", f"self_evolve_code: файл відкочено з бекапу — {exc}")
        _append_security_log(f"ROLLBACK verify | {resolved} | {exc}")
        return {"status": "error", "error": f"Синтаксис зламався після запису, файл відкочено: {exc}", "rolled_back": True}

    _log("СИСТЕМА", f"self_evolve_code: змінено {os.path.basename(resolved)} (бекап: {os.path.basename(backup_path) if backup_path else '—'}).")
    _append_security_log(f"OK | {resolved} | {reason}")
    return {
        "status": "ok",
        "path": resolved,
        "created": not existed,
        "backup": backup_path,
        "reason": reason,
        "bytes": len(new_text.encode("utf-8")),
    }


# ==========================================
# КАМЕРА ТА AIR CANVAS (комп'ютерний зір)

# ==========================================

def _vision() -> Any:
    """Повертає контролер камери (створює його за потреби) або None."""
    global _vision_ctrl
    if vision_hand is None:
        return None
    with _vision_lock:
        if _vision_ctrl is None:
            _vision_ctrl = vision_hand.HandVisionController(
                logger=lambda m: _log("КАМЕРА", str(m)),
                status_callback=lambda _state, text: _set_status("vision", str(text)),
            )
        return _vision_ctrl


def open_camera() -> dict[str, Any]:
    """Вмикає камеру й трекінг кистей (малювання в повітрі, OpenCV + MediaPipe).

    Вікно камери відкривається справа — лівий HUD J.A.R.V.I.S. не перекривається.
    """
    ctrl = _vision()
    if ctrl is None:
        return {
            "status": "error",
            "error": "Модуль комп'ютерного зору недоступний (не встановлено opencv/mediapipe).",
        }
    try:
        if ctrl.is_running:
            return {"status": "ok", "message": "Камера вже увімкнена."}
        ok = ctrl.start()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    if not ok:
        return {"status": "error", "error": ctrl.last_error or "Не вдалося відкрити камеру."}
    _set_status("vision", "КАМЕРА: ВКЛ")
    return {"status": "ok", "message": "Камера увімкнена — малюйте вказівним пальцем у повітрі."}


def close_camera() -> dict[str, Any]:
    """Вимикає камеру й закриває вікно комп'ютерного зору."""
    ctrl = _vision_ctrl
    if ctrl is None or not ctrl.is_running:
        return {"status": "ok", "message": "Камера вже вимкнена."}
    try:
        ctrl.stop()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    _set_status("idle", "СИСТЕМА ГОТОВА")
    return {"status": "ok", "message": "Камеру вимкнено."}


def clear_canvas() -> dict[str, Any]:
    """Очищає полотно Air Canvas — намальоване зникає."""
    ctrl = _vision_ctrl
    if ctrl is None:
        return {"status": "error", "error": "Камера не запущена."}
    try:
        ok = ctrl.clear_canvas()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    if not ok:
        return {"status": "error", "error": "Немає полотна: камера ще не запущена."}
    return {"status": "ok", "message": "Полотно очищено."}


def save_canvas(path: str = "") -> dict[str, Any]:
    """Зберігає малюнок із Air Canvas у PNG-файл.
    Args:
        path: Шлях до файлу або папки. Порожньо — Pictures/AirCanvas.
    """
    ctrl = _vision_ctrl
    if ctrl is None:
        return {"status": "error", "error": "Камера не запущена."}
    try:
        return ctrl.save_canvas(path)
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


# ==========================================
# ФОНОВІ ЗАДАЧІ (TaskManager)

# ==========================================

def run_in_background(task_description: str, action_name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Виконує важку дію у фоні й ОДРАЗУ повертає коротке підтвердження (не чекає завершення).

    Використовуй для тривалих речей: пошук файлів, великий аналіз, довга PowerShell-команда.

    Args:
        task_description: Короткий опис задачи українською (показується в HUD).
        action_name: Назва інструмента з TOOLS_MAP, наприклад 'find_files'.
        args: Аргументи інструмента (словник), наприклад {"query": "звіт", "root": "~/Desktop"}.
    """
    try:
        tm = _get_task_manager()
        return tm.run_in_background(task_description, action_name, dict(args or {}))
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def list_active_tasks(include_finished: bool = False) -> dict[str, Any]:
    """Показує фонові задачі: що зараз виконується (і, за потреби, завершені).
    Args:
        include_finished: True — додати й завершені задачі.
    """
    try:
        tm = _get_task_manager()
        return tm.list_active_tasks(bool(include_finished))
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def cancel_task(task_id: str = "all") -> dict[str, Any]:
    """Скасовує фонову задачу за ідентифікатором ('task-1') або всі активні ('all').
    Args:
        task_id: Ідентифікатор задачі або 'all'.
    """
    try:
        tm = _get_task_manager()
        return tm.cancel_task(task_id)
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


# ==========================================
# BROWSER PILOT (медіа, повний екран, вкладки)

# ==========================================

def _pilot(fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Викликає функцію browser_pilot і приводить результат до спільного формату.

    browser_pilot повертає {"ok": True/False}, решта інструментів агента —
    {"status": "ok"/"error"}. Агент розуміє лише друге, тож перекладаємо.
    """
    try:
        res = fn(*args, **kwargs)
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    if not isinstance(res, dict):
        return {"status": "ok", "result": res}
    out = dict(res)
    ok = bool(out.pop("ok", True))
    out["status"] = "ok" if ok else "error"
    if not ok and "error" not in out:
        out["error"] = "Дію не виконано."
    return out


def media_control(action: str, times: int = 1) -> dict[str, Any]:
    """Керує медіа відтворенням (пауза, наступний, попередній, гучність, mute).

    Працює через апаратні мультимедіа-клавіші — надійно навіть коли браузер у фоні.

    Args:
        action: 'play_pause', 'next', 'prev', 'mute', 'vol_up', 'vol_down' (також 'playpause', 'volumeup' тощо).
        times: Скільки разів повторити (гучність: 1 крок ≈ 2%).
    """
    return _pilot(browser_pilot.media_control, action, times)


def fullscreen_video() -> dict[str, Any]:
    """Розгортає відео на весь екран: знаходить вікно браузера/плеєра, виводить на
    передній план і подвійним кліком (правіше від лівого HUD) вмикає повний екран."""
    return _pilot(browser_pilot.fullscreen_video)


def youtube_seek(seconds_offset: int) -> dict[str, Any]:
    """Перемотує відео вперед/назад на seconds_offset секунд (крок 5–10 с).

    Args:
        seconds_offset: Позитивне — вперед, від'ємне — назад.
    """
    return _pilot(browser_pilot.youtube_seek, seconds_offset)


def get_open_tabs() -> dict[str, Any]:
    """Показує відкриті вкладки браузера: заголовок + URL (через CDP, є запасний варіант)."""
    return _pilot(browser_pilot.get_open_tabs)


def switch_browser_tab(query_or_index: str) -> dict[str, Any]:
    """Перемикає на вкладку браузера: номером ('1'..'9') або назвою/заголовком.

    Args:
        query_or_index: Номер вкладки або текст для пошуку ('YouTube', 'Гаррі Поттер').
    """
    return _pilot(browser_pilot.switch_browser_tab, query_or_index)


def close_browser_tab() -> dict[str, Any]:
    """Закриває поточну вкладку браузера."""
    return _pilot(browser_pilot.close_browser_tab)


def restore_closed_tab() -> dict[str, Any]:
    """Відновлює останню закриту вкладку браузера."""
    return _pilot(browser_pilot.restore_closed_tab)


def next_browser_tab() -> dict[str, Any]:
    """Перемикає на наступну вкладку браузера (Ctrl+Tab)."""
    return _pilot(browser_pilot.next_browser_tab)


# ==========================================
# PROACTIVE DAEMON (проактивні нагадування + моніторинг)

# ==========================================

_proactive_daemon: proactive_daemon.ProactiveDaemon | None = None


def _get_proactive_daemon() -> proactive_daemon.ProactiveDaemon:
    """Створює (один раз) проактивний демон і запускає його у фоні."""
    global _proactive_daemon
    if _proactive_daemon is None:
        _proactive_daemon = proactive_daemon.ProactiveDaemon(
            on_proactive_message=_on_proactive_message,
        )
        try:
            _proactive_daemon.start()
        except Exception as exc:
            _log("СИСТЕМА", f"Проактивний демон не запустився: {exc}")
    return _proactive_daemon


def _on_proactive_message(text: str, priority: str = "normal") -> None:
    """Демон просить щось сказати: озвучуємо й показуємо в HUD."""
    msg = str(text or "").strip()
    if not msg:
        return
    _log("СИСТЕМА", f"💡 {msg}")
    try:
        if _app is not None:
            _app.enqueue_ui(lambda t=msg: _app.append_log("СИСТЕМА", t))
    except Exception:
        pass
    if _mobile_bridge is not None:
        try:
            _mobile_bridge.push_log(msg)
        except Exception:
            pass
    # У сонному режимі не будимо користувача голосом — лише пишемо в журнал.
    if _app is not None and getattr(_app, "_is_sleeping", False):
        return
    _speak(msg)


def add_reminder(seconds: int, message: str) -> dict[str, Any]:
    """Проактивне нагадування через N секунд: фоновий демон сам нагадає його,
    навіть якщо ти мовчиш.

    Args:
        seconds: Через скільки секунд нагадати.
        message: Що сказати.
    """
    try:
        daemon = _get_proactive_daemon()
        item = daemon.add_reminder(int(seconds), str(message))
        return {"status": "ok", "id": item.get("id"), "message": item.get("message"),
                "due_at": item.get("due_at"), "seconds": item.get("seconds")}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def list_reminders() -> dict[str, Any]:
    """Показує всі активні нагадування: і за розписом, і проактивні (через N секунд).

    Джерела:
      * розпис — `set_reminder` (за конкретною датою/часом);
      * проактивні — `add_reminder` (через N секунд, фоновий демон).
    """
    items: list[dict[str, Any]] = []
    try:
        scheduled = jarvis_tools.list_reminders()
        for rem in scheduled.get("reminders") or []:
            entry = dict(rem)
            entry["kind"] = "scheduled"
            items.append(entry)
    except Exception:
        pass
    try:
        daemon = _get_proactive_daemon()
        for rem in daemon.list_reminders():
            entry = dict(rem)
            entry["kind"] = "proactive"
            entry["text"] = rem.get("message", "")
            items.append(entry)
    except Exception:
        pass
    return {"status": "ok", "count": len(items), "reminders": items}


def cancel_reminder(id_or_text: str) -> dict[str, Any]:
    """Скасовує нагадування за ідентифікатором або текстом.

    Args:
        id_or_text: Ідентифікатор ('r1-12345' або id проактивного) або частина тексту.
    """
    needle = (id_or_text or "").strip()
    if not needle:
        return {"status": "error", "error": "Порожній запит."}
    removed = 0
    # 1) Проактивні (фоновий демон) — за точним id або за текстом повідомлення.
    try:
        daemon = _get_proactive_daemon()
        for rem in daemon.list_reminders():
            rid = str(rem.get("id", ""))
            text = str(rem.get("message", ""))
            if rid == needle or (text and needle.lower() in text.lower()):
                if daemon.cancel_reminder(rid):
                    removed += 1
    except Exception:
        pass
    # 2) Нагадування за розписом.
    try:
        res = jarvis_tools.cancel_reminder(needle)
        removed += int(res.get("removed") or 0)
    except Exception:
        pass
    if not removed:
        return {"status": "error", "error": f"Нагадування '{needle}' не знайдено."}
    return {"status": "ok", "removed": removed}


# ==========================================
# SKILL FORGE (власні навички як інструменти)

# ==========================================

_skill_forge: skill_forge.SkillForge | None = None


def _get_skill_forge() -> skill_forge.SkillForge:
    """Створює (один раз) Forge навичок."""
    global _skill_forge
    if _skill_forge is None:
        _skill_forge = skill_forge.SkillForge()
    return _skill_forge


def create_skill(name: str, description: str, python_code: str) -> dict[str, Any]:
    """Створює нову навичку: код перевіряється, тестується в ізоляції і
    підключається як інструмент одразу.

    Args:
        name: Ім'я навички (латиницею, без пробілів), наприклад 'convert_currency'.
        description: Одне речення: що навичка робить.
        python_code: Код функції з аргументом того самого імені.
    """
    try:
        forge = _get_skill_forge()
        res = forge.create_skill(name, description, python_code)
    except skill_forge.SkillForgeError as exc:
        return {"status": "error", "error": str(exc)}
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    _register_dynamic_skills()
    return {"status": "ok", **res}


def list_custom_skills() -> dict[str, Any]:
    """Показує всі створені навички (з описом і статусом завантаження)."""
    try:
        forge = _get_skill_forge()
        items = forge.list_custom_skills()
        return {"status": "ok", "count": len(items), "skills": items}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def delete_skill(name: str) -> dict[str, Any]:
    """Видаляє навичку за іменем.

    Args:
        name: Ім'я навички (див. list_custom_skills).
    """
    try:
        forge = _get_skill_forge()
        res = forge.delete_skill(name)
    except skill_forge.SkillForgeError as exc:
        return {"status": "error", "error": str(exc)}
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    # Прибираємо інструмент із мапи, щоб модель більше не викликала його.
    TOOLS_MAP.pop(str(name), None)
    return {"status": "ok", **res}


def _register_dynamic_skills() -> dict[str, Any]:
    """Додає створені навички в TOOLS_MAP (як інструменти для моделі)."""
    try:
        forge = _get_skill_forge()
        tools = forge.get_dynamic_tools()
    except Exception:
        return {}
    for tool_name, fn in tools.items():
        TOOLS_MAP[tool_name] = fn
    return tools


# ==========================================
# MOBILE BRIDGE (пульт із телефона)

# ==========================================

_mobile_bridge: mobile_bridge.MobileBridge | None = None


def _stop_background_services() -> None:
    """Гасить фонові сервіси: мобільний місток і проактивний демон."""
    global _mobile_bridge, _proactive_daemon
    if _mobile_bridge is not None:
        try:
            _mobile_bridge.stop()
        except Exception:
            pass
        _mobile_bridge = None
    if _proactive_daemon is not None:
        try:
            _proactive_daemon.stop()
        except Exception:
            pass
        _proactive_daemon = None


def _get_mobile_bridge() -> mobile_bridge.MobileBridge | None:
    """Піднімає HTTP-місток для телефона (порт 8765) і пише URL у лог HUD."""
    global _mobile_bridge
    if _mobile_bridge is not None:
        return _mobile_bridge
    bridge = mobile_bridge.MobileBridge(
        on_text=_mobile_text,
        on_voice=_mobile_voice,
        on_image=_mobile_image,
        on_control=_mobile_control,
        on_buffer=_mobile_buffer,
        on_security=_mobile_security,
    )
    if not bridge.start():
        _log("СИСТЕМА", "⚠ Мобільний місток не піднявся (порт зайнятий).")
        return None
    _mobile_bridge = bridge
    _log("СИСТЕМА", f"📱 Мобільний пульт: {bridge.url}")
    try:
        _log("СИСТЕМА", f"📱 У локальній мережі: {bridge.get_connection_url()}")
    except Exception:
        pass
    return bridge


def _mobile_security(message: str) -> None:
    """Попередження безпеки містка → у HUD."""
    msg = str(message or "").strip()
    if not msg:
        return
    _log("СИСТЕМА", msg)
    try:
        if _app is not None:
            _app.enqueue_ui(lambda t=msg: _app.append_log("СИСТЕМА", t))
    except Exception:
        pass


def _mobile_text(text: str) -> None:
    """Команда текстом із телефона → черга агента."""
    msg = str(text or "").strip()
    if not msg:
        return
    _log("СИСТЕМА", f"📱 {msg}")
    if _app is not None:
        try:
            _app.task_queue.put(("text", msg))
        except Exception:
            pass


def _mobile_voice(data: bytes) -> None:
    """Голосова команда із телефона → черга агента (як аудіо)."""
    if not data:
        return
    _log("СИСТЕМА", "🎙 Голосова команда з телефона.")
    if _app is not None:
        try:
            _app.task_queue.put(("audio", bytes(data)))
        except Exception:
            pass


def _mobile_image(data: bytes) -> None:
    """Знімок з камери телефона → черга агента (як зображення)."""
    if not data:
        return
    _log("СИСТЕМА", "📷 Знімок з камери телефона.")
    if _app is not None:
        try:
            _app.task_queue.put(("image", bytes(data)))
        except Exception:
            pass


def _mobile_buffer(text: str) -> None:
    """Спільний буфер змінено з телефона — показуємо це в HUD."""
    _log("СИСТЕМА", "📝 Спільний буфер оновлено з телефона.")


def shared_buffer(action: str = "get", text: str = "") -> dict[str, Any]:
    """Спільний буфер між телефоном і цим комп'ютером: текст, який бачать обидва.

    Args:
        action: 'get' — прочитати буфер; 'set' — записати новий текст.
        text: Текст для запису (потрібен лише для action='set').
    """
    try:
        bridge = _get_mobile_bridge()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    if bridge is None:
        return {"status": "error", "error": "Мобільний місток не запущено."}
    act = (action or "get").strip().lower()
    if act == "set":
        bridge.set_buffer(text or "")
        return {"status": "ok", "buffer": bridge.get_buffer()}
    if act in ("get", "read", ""):
        return {"status": "ok", "buffer": bridge.get_buffer()}
    return {"status": "error", "error": f"Невідома дія: {action}. Дозволено: get, set."}


def _mobile_control(name: str, arg: str) -> dict[str, Any]:
    """Кнопки пульта на телефоні: виконуємо відповідний інструмент агента."""
    name = (name or "").strip()
    arg = (arg or "").strip()
    mapping = {
        "open_app": ("open_app", {"command_or_path": arg}),
        "media_control": ("media_control", {"action": arg}),
        "screenshot": ("desktop_screenshot", {}),
        "status": ("system_status", {}),
        "lock_pc": ("lock_pc", {}),
        "mute_jarvis": ("mute_jarvis", {"mode": arg or "voice"}),
        "fullscreen_video": ("fullscreen_video", {}),
        "youtube_seek": ("youtube_seek", {"seconds_offset": int(arg or 10)}),
    }
    target = mapping.get(name)
    if target is None:
        return {"status": "error", "error": f"Невідома команда пульта: {name}"}
    tool_name, params = target
    try:
        res = _exec_tool(tool_name, params)
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    if isinstance(res, dict) and res.get("status") == "error":
        return {"status": "error", "error": res.get("error", "помилка")}
    return {"status": "ok", "message": f"{tool_name}: виконано"}


TOOLS_LIST = [
    open_app,
    open_in_default_browser,
    web_search,
    window_control,
    focus_window,
    list_windows,
    media_control,
    set_brightness,
    set_volume,
    save_screenshot,
    remember,
    update_profile,
    add_note,
    forget,
    list_memory,
    set_dark_mode,
    set_wallpaper,
    open_settings,
    power_action,
    system_status,
    kill_process,
    clipboard,
    list_directory,
    find_files,
    read_text_file,
    write_text_file,
    file_operation,
    desktop_screenshot,
    mouse_click,
    mouse_scroll,
    keyboard_type,
    press_key,
    keyboard_hotkey,
    wait,
    run_powershell,
    browser_open,
    browser_click,
    browser_type,
    browser_get_text,
    browser_screenshot,
    self_read_code,
    self_evolve_code,
    # --- нові інструменти (порт з OpenUltron) ---
    gmail_check,
    gmail_draft,
    gmail_send_pending,
    gmail_cancel_draft,
    calendar_events,
    get_weather,
    set_reminder,
    list_reminders,
    cancel_reminder,
    startup_apps,
    set_startup_app,
    clean_temp_files,
    close_app,
    lock_pc,
    app_usage,
    describe_screen,
    morning_brief,
    # --- керування власним станом ---
    shutdown_jarvis,
    mute_jarvis,
    # --- сонний режим і гаряче перезавантаження ---
    brain.enter_sleep_mode,
    brain.wake_up,
    reload_system,
    # --- перевірка «існуюче vs нове» ---
    find_existing_target,
    # --- відео на весь екран ---
    fullscreen_video,
    # --- вкладки браузера й перемотка відео ---
    youtube_seek,
    get_open_tabs,
    switch_browser_tab,
    close_browser_tab,
    restore_closed_tab,
    next_browser_tab,
    # --- камера й Air Canvas ---
    open_camera,
    close_camera,
    clear_canvas,
    save_canvas,
    # --- пристрої, екран, Bluetooth, звук, проєктор ---
    device_hub.list_devices,
    device_hub.switch_display_mode,
    device_hub.connect_bluetooth,
    device_hub.set_audio_output,
    device_hub.open_projector_matrix,
    device_hub.close_projector_matrix,
    # --- фонові задачі ---
    run_in_background,
    list_active_tasks,
    cancel_task,
    # --- проактивний демон ---
    add_reminder,
    # --- власні навички ---
    create_skill,
    list_custom_skills,
    delete_skill,
    # --- мобільний пульт ---
    shared_buffer,
]
TOOLS_MAP = {fn.__name__: fn for fn in TOOLS_LIST}

# Навички, створені через SkillForge, додаються в TOOLS_MAP як динамічні інструменти.
_register_dynamic_skills()





# ==========================================
# ІНТЕФЕЙС J.A.R.V.I.S. HUD (Tkinter) — панель вздовж лівого краю екрана

# ==========================================

class JarvisHUD:
    BG = "#050A14"
    PANEL = "#0A1426"
    CYAN = "#00F0FF"
    CYAN_DIM = "#0B5C73"
    AMBER = "#FFB000"
    RED = "#FF3B5C"
    GREEN = "#00E676"
    TEXT = "#D8F6FF"

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("J.A.R.V.I.S.")
        self.root.configure(bg=self.BG)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.97)
        except Exception:
            pass
        # Фоновий режим: запам'ятовуємо вікно, яке було активним ДО появи HUD,
        # щоб після створення панелі повернути йому фокус.
        self._prev_foreground = self._get_foreground_hwnd()
        self.screen_w = self.root.winfo_screenwidth()
        self.screen_h = self.root.winfo_screenheight()
        self.ui_scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        # Вертикальна панель вздовж лівого краю екрана.
        self.win_w = min(int(400 * self.ui_scale), int(self.screen_w * 0.32))
        self.bar_h = min(int(760 * self.ui_scale), int(self.screen_h * 0.92))
        self.bar_h_expanded = min(int(1020 * self.ui_scale), int(self.screen_h * 0.96))
        self.expanded = False
        self._margin = int(6 * self.ui_scale)
        self._work_top = 0
        self.ui_queue: queue.Queue[Any] = queue.Queue()
        self.task_queue: queue.Queue[tuple[str, Any] | None] = queue.Queue()
        self.state = "idle"
        self.angle = 0.0
        self.mic_level = 0.0
        self.speaking = False
        self.tts_enabled = True
        self.hands_free_actions = True
        self.auto_listen_enabled = True
        self.is_manual_recording = False
        self.manual_recorder = audio_engine.ManualRecorder(on_level=self._on_mic_level)
        self._listener: audio_engine.VoiceListener | None = None
        self._stop_event = threading.Event()
        # Останні рядки журналу — для знімка контексту автономної свідомості.
        self._recent_logs: deque[str] = deque(maxlen=60)
        # Вікно відкритого діалогу: після репліки Джарвіса мікрофон слухає
        # без вимоги казати тригер-слово (див. CONVERSATION_WINDOW_SEC).
        self._conversation_until = 0.0
        # --- Сонний режим ---
        self._is_sleeping = False
        self._sleep_until = 0.0  # 0 = спить, доки розбудить (або таймер)
        self._sleep_badge: tk.Toplevel | None = None  # міні-віконце 48x48 у кутку
        self._last_interaction = time.time()  # для авто-сну за 15 хв тиші
        # --- Гаряче перезавантаження ---
        self._reload_lock = threading.Lock()
        self._code_mtimes: dict[str, float] = {}
        self._brain: Any = None  # живий brain.Brain (перестворюється під час reload)
        self._brain_kwargs: dict[str, Any] = {}
        self._worker_alive = False
        self._worker_busy = False
        self._warned_no_worker = False
        self._memory_win: tk.Toplevel | None = None
        # Глобальне посилання потрібне вже тут: інакше ранні повідомлення потоків губляться.
        global _app
        _app = self
        # Сонний режим: інструменти brain.enter_sleep_mode / brain.wake_up
        # працюють через ці гачки (мозок не залежить від Tkinter).
        brain.set_sleep_hooks(enter=self.enter_sleep_mode, wake=self.wake_up)
        self._apply_geometry()
        self._build_ui()
        self.root.update_idletasks()
        self._dock()
        # Повертаємо фокус користувачу: HUD лишається поверх, але не активується.
        self._restore_foreground()
        self._start_worker()
        self._start_auto_listener()
        self._start_reminder_watch()
        self._start_consciousness()
        self._start_proactive_daemon()
        self._start_mobile_bridge()
        self._start_code_watcher()
        self._start_idle_watch()
        self._animate_reactor()
        self._process_ui_queue()
        self.root.bind("<Control-m>", lambda _e: self.toggle_manual_voice())
        self.root.bind("<Escape>", lambda _e: self._collapse())
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        intro = f"До ваших послуг, {ADDRESS}. Системи Джарвіс в мережі."
        self.append_log("J.A.R.V.I.S.", f"{intro} (Модель: {MODEL_NAME})")
        _speak(intro)
        # Після привітання одразу відкриваємо вікно діалогу: можна продовжити
        # без «Джарвіс, ...».
        self._open_conversation_window()

    # ---------- Фоновий режим: фокус належить користувачу ----------

    @staticmethod

    def _get_foreground_hwnd() -> int:
        """HWND активного вікна (0, якщо не вдалося отримати)."""
        try:
            return int(ctypes.windll.user32.GetForegroundWindow() or 0)
        except Exception:
            return 0

    def _restore_foreground(self) -> None:
        """Повертає фокус вікну, яке було активним до появи панелі.
        Без цього HUD забирає фокус під час старту і користувач не може
        працювати в іншій програмі, поки агент слухає у фоні.
        SetForegroundWindow часто блокується Windows, тому тимчасово
        «приєднуємо» потоки вводу (AttachThreadInput) — це знімає обмеження.
        """
        hwnd = self._prev_foreground
        if not hwnd:
            return
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        try:
            current = user32.GetForegroundWindow()
            if not current:
                return
            cur_tid = kernel32.GetWindowThreadProcessId(current, None)
            our_tid = kernel32.GetCurrentThreadId()
            attached = False
            if cur_tid and cur_tid != our_tid:
                attached = bool(user32.AttachThreadInput(our_tid, cur_tid, True))
            try:
                user32.SetForegroundWindow(hwnd)
                user32.SetActiveWindow(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(our_tid, cur_tid, False)
        except Exception:
            pass

    # ---------- Позиція: вздовж лівого краю ----------

    def _dock(self) -> None:
        """Ставить панель вздовж лівого краю екрана (від верхнього краю до низу)."""
        try:
            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
                self._work_top = rect.top
        except Exception:
            pass
        self._apply_geometry()

    def _apply_geometry(self) -> None:
        """Панель завжди відкривається вздовж лівого краю екрана.
        Прив'язка йде до самого краю екрана (x=0), а не до робочої області:
        інакше з панеллю задач зліва панель від'їжджала б убік від краю.
        Інші вікна (напр. вікно пам'яті) не торкаємося — вони лишаються де є.
        """
        height = self.bar_h_expanded if self.expanded else self.bar_h
        x = self._margin
        y = self._work_top + self._margin
        self.root.geometry(f"{self.win_w}x{height}+{x}+{y}")
        self.root.attributes("-topmost", True)

    def toggle_expand(self) -> None:
        self.expanded = not self.expanded
        self.expand_btn.config(text="▼ ЗГОРНУТИ" if self.expanded else "▲ ЛОГ")
        self._apply_geometry()

    def _collapse(self) -> None:
        if self.expanded:
            self.toggle_expand()

    # ---------- Побудова інтерфейсу ----------

    def _mk_btn(self, parent: tk.Misc, text: str, cmd: Any, bg: str | None = None, fg: str | None = None) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            font=("Consolas", 9, "bold"),
            fg=fg or self.CYAN,
            bg=bg or self.PANEL,
            activebackground=self.CYAN_DIM,
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=self.CYAN_DIM,
            padx=6,
            pady=5,
            width=13,
            cursor="hand2",
        )

    def _build_ui(self) -> None:
        s = self.ui_scale
        px = lambda v: int(v * s)  # noqa: E731
        tk.Frame(self.root, bg=self.CYAN, height=2).pack(side=tk.TOP, fill=tk.X)
        body = tk.Frame(self.root, bg=self.BG)
        body.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=px(12), pady=px(8))
        # --- Заголовок + статус ---
        header = tk.Frame(body, bg=self.BG)
        header.pack(side=tk.TOP, fill=tk.X)
        tk.Label(header, text="J.A.R.V.I.S. // HUD", font=("Consolas", 11, "bold"), fg=self.CYAN, bg=self.BG).pack(side=tk.LEFT)
        self.status_label = tk.Label(header, text="● СЛУХАЮ АВТОНОМНО", font=("Consolas", 9, "bold"), fg=self.GREEN, bg=self.BG)
        self.status_label.pack(side=tk.RIGHT)
        # --- Реактор ---
        d = px(150)
        self.canvas = tk.Canvas(body, width=d, height=d, bg=self.BG, highlightthickness=0)
        self.canvas.pack(side=tk.TOP, pady=(px(6), px(2)))
        self._rc = d / 2
        self._k = d / 200
        c = self.canvas
        self._ring = c.create_oval(0, 0, 0, 0, outline=self.CYAN_DIM, width=2)
        self._outer = [
            c.create_arc(0, 0, 0, 0, style=tk.ARC, extent=110, outline=self.GREEN, width=4)
            for _ in range(2)
        ]
        self._mid = [
            c.create_arc(0, 0, 0, 0, style=tk.ARC, extent=140, outline=self.CYAN, width=3),
            c.create_arc(0, 0, 0, 0, style=tk.ARC, extent=100, outline=self.CYAN_DIM, width=2),
        ]
        self._core = c.create_oval(0, 0, 0, 0, fill=self.PANEL, outline=self.GREEN, width=3)
        self._core_text = c.create_text(self._rc, self._rc, text="AI", fill=self.GREEN, font=("Consolas", 10, "bold"))
        self._vector_items = [self._ring, *self._outer, *self._mid, self._core, self._core_text]
        # Нейронна сфера (порт OpenUltron): коли її кадри готові — вона перекриває
        # векторний реактор; поки рендер іде, лишається звичайний реактор.
        self.orb = orb.NeuralOrb(size=d, frames=20, bg=self.BG)
        self._orb_image = c.create_image(self._rc, self._rc, anchor="center")
        self._orb_photo = None
        self._orb_tick = 0
        self.orb.warm()
        # --- Кнопки (2 колонки) ---
        controls = tk.Frame(body, bg=self.BG)
        controls.pack(side=tk.TOP, fill=tk.X, pady=(px(4), px(4)))
        self.auto_btn = self._mk_btn(controls, "🎙 АВТО: ВКЛ", self.toggle_auto_listen, bg=self.GREEN, fg=self.BG)
        self.handsfree_btn = self._mk_btn(controls, "⚡ БЕЗ ПІДТВ.", self.toggle_hands_free, bg=self.AMBER, fg=self.BG)
        self.voice_btn = self._mk_btn(controls, "🎤 ЗАПИС", self.toggle_manual_voice, bg=self.CYAN, fg=self.BG)
        self.tts_btn = self._mk_btn(controls, "🔊 ГОЛОС: ВКЛ", self.toggle_tts)
        self.expand_btn = self._mk_btn(controls, "▲ ЛОГ", self.toggle_expand)
        self.mem_btn = self._mk_btn(controls, "🧠 ПАМ'ЯТЬ", self.show_memory)
        self.cam_btn = self._mk_btn(controls, "📷 КАМЕРА: ВИМК", self.toggle_camera)
        self.sleep_btn = self._mk_btn(controls, "💤 СОН", self.toggle_sleep)
        self.reload_btn = self._mk_btn(controls, "♻️ RELOAD", self.request_hot_reload)
        self.close_btn = self._mk_btn(controls, "✕ ВИХІД", self._on_close, fg=self.RED)
        for i, btn in enumerate((self.auto_btn, self.handsfree_btn, self.voice_btn, self.tts_btn, self.expand_btn, self.mem_btn, self.cam_btn, self.sleep_btn, self.reload_btn, self.close_btn)):
            btn.grid(row=i // 2, column=i % 2, padx=3, pady=3, sticky="nsew")
        for col in range(2):
            controls.grid_columnconfigure(col, weight=1)
        # --- Лог ---
        log_frame = tk.Frame(body, bg=self.CYAN_DIM, padx=1, pady=1)
        log_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self.log_box = scrolledtext.ScrolledText(
            log_frame,
            wrap=tk.WORD,
            height=8,
            bg=self.PANEL,
            fg=self.TEXT,
            insertbackground=self.CYAN,
            font=("Consolas", 9),
            relief=tk.FLAT,
            padx=8,
            pady=6,
            state=tk.DISABLED,
        )
        self.log_box.pack(fill=tk.BOTH, expand=True)
        self.log_box.tag_config("user", foreground="#FFFFFF", font=("Consolas", 9, "bold"))
        self.log_box.tag_config("agent", foreground=self.CYAN)
        self.log_box.tag_config("step", foreground="#68B5C8")
        self.log_box.tag_config("sys", foreground=self.AMBER)
        # --- Поле вводу ---
        entry_row = tk.Frame(body, bg=self.BG)
        entry_row.pack(side=tk.BOTTOM, fill=tk.X, pady=(px(6), 0))
        self.send_btn = tk.Button(
            entry_row,
            text="▶",
            font=("Consolas", 11, "bold"),
            fg=self.BG,
            bg=self.CYAN,
            activebackground=self.CYAN_DIM,
            activeforeground="#FFFFFF",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.CYAN,
            padx=10,
            pady=5,
            cursor="hand2",
            command=self.send_text,
        )
        self.send_btn.pack(side=tk.RIGHT)
        self.entry = tk.Entry(
            entry_row,
            font=("Consolas", 10),
            bg=self.PANEL,
            fg="#FFFFFF",
            insertbackground=self.CYAN,
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground=self.CYAN_DIM,
            highlightcolor=self.CYAN,
        )
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6, padx=(0, 6))
        self.entry.bind("<Return>", lambda _e: self.send_text())
        # Без рамки вікно не отримує фокус автоматично. У фоновому режимі
        # ми НЕ забираємо фокус при старті — лише коли користувач сам клікне поле.
        self.entry.bind("<Button-1>", lambda _e: self.entry.focus_set())

    # ---------- Перемикачі ----------

    def toggle_tts(self) -> None:
        self.set_tts_enabled(not self.tts_enabled)

    def set_tts_enabled(self, enabled: bool) -> None:
        """Вмикає/вимикає озвучення (TTS) і синхронізує кнопку ГОЛОС."""
        self.tts_enabled = bool(enabled)
        if self.tts_enabled:
            self.tts_btn.config(text="🔊 ГОЛОС: ВКЛ", fg=self.CYAN)
        else:
            self.tts_btn.config(text="🔇 ГОЛОС: ВИМК", fg="#667788")
            audio_engine.stop_speaking()
        brain.set_agent_state(voice=self.tts_enabled)

    def show_memory(self) -> None:
        """Відкриває вікно з довготривалою пам'яттю про користувача."""
        if self._memory_win is not None and self._memory_win.winfo_exists():
            self._memory_win.destroy()
        win = self._memory_win = tk.Toplevel(self.root)
        win.title("J.A.R.V.I.S. — Пам'ять")
        win.configure(bg=self.BG)
        win.geometry(f"{int(620 * self.ui_scale)}x{int(680 * self.ui_scale)}")
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        data = list_memory()
        profile = data.get("profile", {}) if isinstance(data, dict) else {}
        facts = data.get("facts", []) if isinstance(data, dict) else []
        notes = data.get("notes", []) if isinstance(data, dict) else []
        box = scrolledtext.ScrolledText(
            win, wrap=tk.WORD, bg=self.PANEL, fg=self.TEXT,
            font=("Consolas", 10), relief=tk.FLAT, padx=12, pady=10,
        )
        box.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        if profile:
            box.insert(tk.END, "ПРОФІЛЬ\n")
            for k, v in profile.items():
                box.insert(tk.END, f"  {k}: {v}\n")
            box.insert(tk.END, "\n")
        if facts:
            box.insert(tk.END, "ФАКТИ\n")
            for f in facts:
                box.insert(tk.END, f"  • {f}\n")
            box.insert(tk.END, "\n")
        if notes:
            box.insert(tk.END, "НОТАТКИ\n")
            for n in notes:
                box.insert(tk.END, f"  · {n}\n")
        if not (profile or facts or notes):
            box.insert(tk.END, "Пам'ять порожня.")
        row = tk.Frame(win, bg=self.BG)
        row.pack(side=tk.BOTTOM, fill=tk.X, padx=8, pady=(0, 8))
        entry = tk.Entry(row, bg=self.PANEL, fg="#FFFFFF", insertbackground=self.CYAN,
                         font=("Consolas", 10), relief=tk.FLAT)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4, padx=(0, 6))
        def do_remember() -> None:
            text = entry.get().strip()
            if not text:
                return
            remember(text)
            entry.delete(0, tk.END)
            self.show_memory()
        def do_forget() -> None:
            text = entry.get().strip()
            if not text:
                return
            forget(text)
            entry.delete(0, tk.END)
            self.show_memory()
        tk.Button(row, text="ЗАПОМ'ЯТАТИ", font=("Consolas", 9, "bold"), fg=self.BG, bg=self.GREEN,
                  activebackground=self.CYAN_DIM, relief=tk.FLAT, padx=8, pady=4,
                  command=do_remember).pack(side=tk.RIGHT, padx=3)
        tk.Button(row, text="ЗАБУТИ", font=("Consolas", 9, "bold"), fg=self.BG, bg=self.RED,
                  activebackground=self.CYAN_DIM, relief=tk.FLAT, padx=8, pady=4,
                  command=do_forget).pack(side=tk.RIGHT, padx=3)
        entry.focus_set()

    def toggle_hands_free(self) -> None:
        self.hands_free_actions = not self.hands_free_actions
        if self.hands_free_actions:
            self.handsfree_btn.config(text="⚡ БЕЗ ПІДТВ.", bg=self.AMBER, fg=self.BG)
        else:
            self.handsfree_btn.config(text="🛡 З ПІДТВ.", bg=self.PANEL, fg=self.CYAN)

    # ---------- Камера (комп'ютерний зір + Air Canvas) ----------

    def toggle_camera(self) -> None:
        """Вмикає/вимикає камеру. Позиція HUD (ліву краю) не змінюється."""
        ctrl = _vision_ctrl
        running = bool(ctrl is not None and ctrl.is_running)
        if running:
            result = close_camera()
            if result.get("status") == "ok":
                self.cam_btn.config(text="📷 КАМЕРА: ВИМК", bg=self.PANEL, fg=self.CYAN)
                self.set_state("idle", "СИСТЕМА ГОТОВА")
            else:
                self.append_log("КАМЕРА", str(result.get("error", "")))
            return
        # Умикаємо камеру у фоні: відкриття вебкамери блокує UI на пару секунд.
        def _start() -> None:
            result = open_camera()
            if result.get("status") == "ok":
                self.enqueue_ui(lambda: self.cam_btn.config(text="📷 КАМЕРА: ВКЛ", bg=self.GREEN, fg=self.BG))
                self.enqueue_ui(lambda: self.append_log("КАМЕРА", "Камеру увімкнено."))
            else:
                self.enqueue_ui(lambda: self.append_log("КАМЕРА", str(result.get("error", "не вдалося"))))
                self.enqueue_ui(lambda: self.cam_btn.config(text="📷 КАМЕРА: ВИМК", bg=self.PANEL, fg=self.CYAN))
        threading.Thread(target=_start, daemon=True, name="jarvis-camera").start()

    def toggle_auto_listen(self) -> None:
        self.set_auto_listen_enabled(not self.auto_listen_enabled)

    # ==========================================
    # СОННИЙ РЕЖИМ (сон + згортання в трей/кутик екрана)
    # ==========================================

    def toggle_sleep(self) -> None:
        """Кнопка «СОН»: заснути або прокинутися."""
        if self._is_sleeping:
            self.wake_up()
        else:
            self.enter_sleep_mode(0)

    def enter_sleep_mode(self, minutes: int = 0) -> dict[str, Any]:
        """Переводить Джарвіса в сонний режим: HUD ховається, фонова активність на паузі.

        Args:
            minutes: На скільки хвилин заснути (0 — нехай спить, доки розбудить голосом/кліком).
        """
        if self._is_sleeping:
            return {"status": "ok", "message": "Джарвіс уже спить.", "sleeping": True}
        self._is_sleeping = True
        self._sleep_until = (time.time() + max(0, int(minutes)) * 60) if minutes else 0.0
        brain.set_agent_state(sleeping=True)
        self.enqueue_ui(self._ui_enter_sleep)
        _log("СИСТЕМА", "💤 Сонний режим: HUD згорнуто, фонова активність на паузі.")
        return {
            "status": "ok",
            "sleeping": True,
            "minutes": int(minutes or 0),
            "message": "Засинаю. Розбуди мене голосом «Джарвіс прокинься» або кліком по значку.",
        }

    def wake_up(self) -> dict[str, Any]:
        """Будить Джарвіса: розгортає HUD і повертає активний режим."""
        if not self._is_sleeping:
            return {"status": "ok", "message": "Джарвіс не спить.", "sleeping": False}
        self._is_sleeping = False
        self._sleep_until = 0.0
        brain.set_agent_state(sleeping=False)
        self._last_interaction = time.time()
        self.enqueue_ui(self._ui_wake)
        _log("СИСТЕМА", "☀️ Джарвіс прокинувся — HUD розгорнуто.")
        try:
            _speak(f"Я тут, {ADDRESS}.")
        except Exception:
            pass
        return {"status": "ok", "sleeping": False, "message": "Прокинувся."}

    def _ui_enter_sleep(self) -> None:
        """Ховає HUD (Tk-потік) і показує міні-значок у кутку екрана."""
        self._hide_sleep_badge()
        try:
            self.root.withdraw()
        except Exception:
            pass
        try:
            self.sleep_btn.config(text="☀️ ПРОКИНУТИ", bg=self.GREEN, fg=self.BG)
        except Exception:
            pass
        self._show_sleep_badge()

    def _ui_wake(self) -> None:
        """Розгортає HUD назад (Tk-потік)."""
        self._hide_sleep_badge()
        try:
            self.root.deiconify()
            self.root.lift()
            self._apply_geometry()
        except Exception:
            pass
        try:
            self.sleep_btn.config(text="💤 СОН", bg=self.PANEL, fg=self.CYAN)
        except Exception:
            pass

    def _show_sleep_badge(self) -> None:
        """Міні-віконце 48x48 у правому нижньому кутку: клік — будить Джарвіса.

        Використовується, коли pystray не встановлено: так ніколи не залишаємо
        користувача без способу розбудити агента.
        """
        try:
            if self._sleep_badge is not None and self._sleep_badge.winfo_exists():
                return
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.configure(bg=self.PANEL)
            try:
                win.attributes("-topmost", True)
                win.attributes("-alpha", 0.9)
            except Exception:
                pass
            size = int(48 * max(1.0, self.ui_scale / 1.25))
            x = max(0, self.screen_w - size - 12)
            y = max(0, self.screen_h - size - 12)
            win.geometry(f"{size}x{size}+{x}+{y}")
            label = tk.Label(
                win, text="💤", font=("Segoe UI Emoji", 16), bg=self.PANEL, fg=self.CYAN, cursor="hand2"
            )
            label.pack(fill=tk.BOTH, expand=True)
            for widget in (win, label):
                widget.bind("<Button-1>", lambda _e: self.wake_up())
            self._sleep_badge = win
        except Exception:
            self._sleep_badge = None

    def _hide_sleep_badge(self) -> None:
        """Прибирає міні-віконце сну."""
        badge = self._sleep_badge
        self._sleep_badge = None
        if badge is None:
            return
        try:
            if badge.winfo_exists():
                badge.destroy()
        except Exception:
            pass

    # ==========================================
    # ГАРЯЧЕ ПЕРЕЗАВАНТАЖЕННЯ МОДУЛІВ
    # ==========================================

    def request_hot_reload(self) -> dict[str, Any]:
        """Ставить перезавантаження модулів у чергу робочого потоку (Tk-потік безпечний)."""
        if self.task_queue is None:
            return {"status": "error", "error": "Черга задач недоступна."}
        self.task_queue.put(("hot_reload", None))
        _log("СИСТЕМА", "♻️ Запит на перезавантаження модулів поставлено в чергу.")
        return {"status": "ok", "message": "Перезавантажую модулі."}

    def hot_reload_modules(self) -> dict[str, Any]:
        """Перезавантажує робочі модулі на льоту й перестворює Brain зі старою історією."""
        with self._reload_lock:
            reloaded: list[str] = []
            failed: list[str] = []
            for name in RELOADABLE_MODULES:
                module = sys.modules.get(name)
                if module is None:
                    continue
                try:
                    importlib.reload(module)
                    reloaded.append(name)
                except Exception as exc:
                    failed.append(f"{name}: {type(exc).__name__}: {exc}")

            # Перезавантажені модулі дають нові функції — оновлюємо карту інструментів.
            try:
                _refresh_tools_map()
            except Exception as exc:
                failed.append(f"tools_map: {exc}")

            # Логгери живуть у модулях: після reload їх треба підключити знову.
            try:
                brain.set_logger(_log)
                brain.set_status_callback(_set_status)
                jarvis_tools.set_logger(_log)
            except Exception:
                pass

            # Стан агента (голос/мікрофон/сон) переносимо в новий модуль мозку.
            try:
                state = brain.agent_state()
                brain.set_agent_state(
                    voice=state.get("voice", True),
                    mic=state.get("mic", True),
                    sleeping=state.get("sleeping", self._is_sleeping),
                )
            except Exception:
                pass

            # Навички, створені через SkillForge, знову стають інструментами.
            try:
                _register_dynamic_skills()
            except Exception:
                pass

            # Новий Brain — з тією самою історією діалогу.
            brain_ok = True
            try:
                self._rebuild_brain()
            except Exception as exc:
                brain_ok = False
                failed.append(f"brain: {type(exc).__name__}: {exc}")

            _log("СИСТЕМА", "♻️ Модулі оновлено на льоту.")
            if failed:
                _log("СИСТЕМА", "⚠ Проблеми під час reload: " + "; ".join(failed[:4]))
            return {
                "status": "ok" if brain_ok and not failed else "error",
                "reloaded": reloaded,
                "failed": failed,
                "brain_rebuilt": brain_ok,
            }

    def _rebuild_brain(self) -> Any:
        """Створює новий Brain, зберігаючи поточну історію діалогу."""
        global _brain_ref
        kwargs = self._brain_kwargs
        if not kwargs:
            return None
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        old = self._brain
        new_brain = brain.Brain(api_key, TOOLS_MAP, **kwargs)
        if old is not None:
            try:
                new_brain.history = old.history
            except Exception:
                pass
        self._brain = new_brain
        _brain_ref = new_brain
        return new_brain

    def _start_code_watcher(self) -> None:
        """Фоновий наглядач за файлами модулів: змінив файл у VS Code — перезавантажуємо."""
        threading.Thread(target=self._watch_code_changes, daemon=True, name="jarvis-code-watch").start()

    def _watch_code_changes(self) -> None:
        """Раз на 2 секунди перевіряє mtime модулів і перезавантажує їх після Ctrl+S."""
        while not self._stop_event.is_set():
            if self._stop_event.wait(2.0):
                break
            changed: list[str] = []
            for name in RELOADABLE_MODULES:
                module = sys.modules.get(name)
                path = getattr(module, "__file__", None)
                if not path or not path.endswith(".py"):
                    continue
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                previous = self._code_mtimes.get(path)
                if previous is None:
                    self._code_mtimes[path] = mtime
                    continue
                if mtime > previous:
                    self._code_mtimes[path] = mtime
                    changed.append(name)
            if changed:
                _log("СИСТЕМА", f"♻️ Виявлено зміни: {', '.join(changed)} — перезавантажую на льоту.")
                try:
                    self.request_hot_reload()
                except Exception:
                    pass

    def _start_idle_watch(self) -> None:
        """Наглядач тиші: 15 хв без звернень — Джарвіс тихо засинає."""
        def loop() -> None:
            while not self._stop_event.is_set():
                if self._stop_event.wait(20.0):
                    break
                try:
                    if self._is_sleeping:
                        # Сон із таймером: минав час — прокидаємось.
                        if self._sleep_until and time.time() >= self._sleep_until:
                            self.enqueue_ui(self.wake_up)
                        continue
                    idle = time.time() - self._last_interaction
                    if idle >= AUTO_SLEEP_SEC and not self._conversation_open():
                        _log("СИСТЕМА", f"💤 {int(idle // 60)} хв тиші — засинаю.")
                        self.enter_sleep_mode(0)
                except Exception:
                    pass

        threading.Thread(target=loop, daemon=True, name="jarvis-idle-watch").start()

    def set_auto_listen_enabled(self, enabled: bool) -> None:
        """Вмикає/вимикає автономне прослуховування й синхронізує кнопку АВТО."""
        self.auto_listen_enabled = bool(enabled)
        if self.auto_listen_enabled:
            self.auto_btn.config(text="🎙 АВТО: ВКЛ", bg=self.GREEN, fg=self.BG)
            self.set_state("idle", "СЛУХАЮ АВТОНОМНО")
        else:
            self.auto_btn.config(text="🎙 АВТО: ВИКЛ", bg=self.PANEL, fg="#8899AA")
            self.set_state("idle", "АВТОНОМНИЙ РЕЖИМ ВИМКНЕНО")
        brain.set_agent_state(mic=self.auto_listen_enabled)

    def enqueue_ui(self, fn: Any) -> None:
        self.ui_queue.put(fn)

    def _process_ui_queue(self) -> None:
        while not self.ui_queue.empty():
            try:
                fn = self.ui_queue.get_nowait()
                fn()
            except Exception:
                pass
        self.root.after(30, self._process_ui_queue)

    def set_state(self, state: str, text: str) -> None:
        self.state = state
        if state == "listening":
            color = self.RED
        elif state in {"thinking", "confirm"}:
            color = self.AMBER
        else:
            color = self.GREEN if self.auto_listen_enabled else self.CYAN
        self.status_label.config(text=f"● {text}", fg=color)

    def append_log(self, tag: str, message: str) -> None:
        # Журнал живиться й у буфері: автономна свідомість читає останні події.
        try:
            self._recent_logs.append(f"[{tag}] {message}")
        except Exception:
            pass
        self.log_box.config(state=tk.NORMAL)
        style = "agent"
        if tag == "ТИ":
            style = "user"
        elif tag == "КРОК":
            style = "step"
        elif tag == "СИСТЕМА":
            style = "sys"
        self.log_box.insert(tk.END, f"[{tag}] ", style)
        self.log_box.insert(tk.END, f"{message}\n")
        total = int(self.log_box.index("end-1c").split(".")[0])
        if total > 400:
            self.log_box.delete("1.0", f"{total - 300}.0")
        self.log_box.see(tk.END)
        self.log_box.config(state=tk.DISABLED)

    def _orb_state(self) -> str:
        """Який стан показує нейронна сфера."""
        if self.speaking:
            return "speaking"
        if self.state == "listening":
            return "listening"
        if self.state == "thinking":
            return "thinking"
        if self.state == "confirm":
            return "confirm"
        return "idle"

    def _animate_reactor(self) -> None:
        c = self.canvas
        cx = cy = self._rc
        k = self._k
        speed = 2.0
        primary = self.GREEN if self.auto_listen_enabled else self.CYAN
        if self.state == "listening":
            speed = 5.5
            primary = self.RED
        elif self.state in {"thinking", "confirm"}:
            speed = 7.0
            primary = self.AMBER
        self.angle = (self.angle + speed) % 360
        pulse = 3.5 * math.sin(math.radians(self.angle * 2)) + min(self.mic_level * 30, 15)

        # 1) Нейронна сфера (OpenUltron). Коли кадр готовий — малюємо його
        #    поверх векторного реактора й ховаємо сам реактор.
        self._orb_tick += 1
        frame = self.orb.frame(self._orb_state(), self._orb_tick)
        if frame is not None:
            try:
                from PIL import ImageTk

                self._orb_photo = ImageTk.PhotoImage(frame)
                c.itemconfigure(self._orb_image, image=self._orb_photo)
                for item in self._vector_items:
                    c.itemconfigure(item, state="hidden")
            except Exception:
                pass
            self.root.after(40, self._animate_reactor)
            return

        # 2) Фолбек: звичайний векторний реактор (працює, поки sphere рендериться).
        c.itemconfigure(self._orb_image, image="")
        for item in self._vector_items:
            c.itemconfigure(item, state="normal")

        def box(r: float) -> tuple[float, float, float, float]:
            return cx - r * k, cy - r * k, cx + r * k, cy + r * k
        c.coords(self._ring, *box(64 + pulse * 0.25))
        r2 = 52 + pulse * 0.35
        for i, item in enumerate(self._outer):
            c.coords(item, *box(r2))
            c.itemconfig(item, start=self.angle + 180 * i, outline=primary)
        r3 = 36 + pulse * 0.4
        c.coords(self._mid[0], *box(r3))
        c.itemconfig(self._mid[0], start=-self.angle * 1.5)
        c.coords(self._mid[1], *box(r3))
        c.itemconfig(self._mid[1], start=-self.angle * 1.5 + 180)
        r_core = 16 + pulse * 0.45
        c.coords(self._core, *box(r_core))
        c.itemconfig(self._core, outline=primary)
        c.itemconfig(self._core_text, fill=primary)
        self.root.after(40, self._animate_reactor)

    # ---------- Нагадування ----------

    def _start_reminder_watch(self) -> None:
        """Фоновий наглядач: коли настає час нагадування — озвучує його."""
        def loop() -> None:
            while not self._stop_event.is_set():
                try:
                    for item in jarvis_tools.due_reminders():
                        text = f"Нагадування, {ADDRESS}: {item.get('text')}"
                        self.enqueue_ui(lambda t=text: self.append_log("СИСТЕМА", t))
                        _speak(text)
                except Exception:
                    pass
                self._stop_event.wait(5)

        threading.Thread(target=loop, daemon=True, name="jarvis-reminders").start()
    # ==========================================
    # АВТОНОМНА СВІДОМІСТЬ ТА ВІКНО ВІДКРИТОГО ДІАЛОГУ
    # ==========================================

    def _start_proactive_daemon(self) -> None:
        """Піднімає проактивний демон: нагадування через N секунд, батарея, RAM/CPU."""
        try:
            _get_proactive_daemon()
            self.append_log("СИСТЕМА", "💡 Проактивний демон запущено.")
        except Exception as exc:
            self.append_log("СИСТЕМА", f"⚠ Проактивний демон: {exc}")

    def _start_mobile_bridge(self) -> None:
        """Піднімає HTTP-місток для телефона й показує локальну URL-адресу."""
        try:
            bridge = _get_mobile_bridge()
        except Exception as exc:
            self.append_log("СИСТЕМА", f"⚠ Мобільний пульт: {exc}")
            return
        if bridge is None:
            self.append_log("СИСТЕМА", "⚠ Мобільний пульт не піднявся (порт зайнятий).")
            return
        self.append_log("СИСТЕМА", f"📱 Мобільний пульт: {bridge.url}")
        try:
            self.append_log("СИСТЕМА", f"📱 У мережі: {bridge.get_connection_url()}")
        except Exception:
            pass

    def _start_consciousness(self) -> None:
        global _consciousness
        if _consciousness is not None and _consciousness.alive:
            return
        _consciousness = consciousness_loop.AutonomousConsciousness(
            speak=_speak,
            log=_log,
            brain_provider=lambda: _brain_ref,
            log_tail=lambda: list(self._recent_logs),
            memory_provider=brain.memory_snippet,
            is_busy=lambda: self._worker_busy or self.speaking or self._is_sleeping,
            on_spoke=lambda _text: self._open_conversation_window(),
            stop_event=self._stop_event,
        )
        _consciousness.start()

    def _open_conversation_window(self) -> None:
        """Відкриває 15-секундне вікно, де мікрофон слухає без тригер-слова."""
        self._conversation_until = time.time() + CONVERSATION_WINDOW_SEC

    def _conversation_open(self) -> bool:
        """Чи триває зараз вікно відкритого діалогу."""
        return time.time() < self._conversation_until

    # ==========================================
    # АВТОНОМНЕ ПРОСЛУХОВУВАННЯ (VAD) — рух у audio_engine
    # ==========================================

    def _on_mic_level(self, level: float) -> None:
        """Рівень гучності мікрофона для реактора."""
        self.mic_level = level

    def _start_auto_listener(self) -> None:
        """Запускає фонового слухача мікрофона (VAD) з audio_engine."""
        self._listener = audio_engine.VoiceListener(
            should_listen=lambda: self.auto_listen_enabled,
            is_busy=lambda: self._worker_busy,
            submit=self._submit_auto_audio,
            is_manual_recording=lambda: self.is_manual_recording,
            get_state=lambda: self.state,
            on_level=self._on_mic_level,
            on_error=lambda _exc: self._release_stuck_state(),
            on_barge_in=self._on_barge_in,
            stop_event=self._stop_event,
        )
        self._listener.start()

    def _on_barge_in(self) -> None:
        """Перебивання: користувач заговорив поверх озвучення — миттєво зупиняємо TTS."""
        audio_engine.stop_speaking()
        _log("СИСТЕМА", "🎙 Перебивання: озвучення зупинено.")
        _set_status("idle", "СЛУХАЮ АВТОНОМНО" if self.auto_listen_enabled else "СИСТЕМА ГОТОВА")

    def _submit_auto_audio(self, wav: bytes) -> None:
        """Передає розпізнану фразу в чергу задач (фонове прослуховування)."""
        if not self._worker_alive:
            if not self._warned_no_worker:
                self._warned_no_worker = True
                _log("СИСТЕМА", "Робочий потік агента не працює — команду прийнято, але не виконано.")
            _set_status("idle", "СИСТЕМА НЕ ГОТОВА")
            return
        self.task_queue.put(("auto_audio", wav))

    def _release_stuck_state(self) -> None:
        """Повертає стан у «слухаю», якщо агент застряг у thinking/listening."""
        if self.state == "listening" or (self.state == "thinking" and not self._worker_busy):
            _set_status("idle", "СЛУХАЮ АВТОНОМНО" if self.auto_listen_enabled else "СИСТЕМА ГОТОВА")
    # ==========================================
    # РУЧНИЙ ВВІД (ТЕКСТ ТА КНОПКА ЗАПИСУ)
    # ==========================================

    def send_text(self) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        self._last_interaction = time.time()
        self.entry.delete(0, tk.END)
        self.append_log("ТИ", text)
        if text.lower() == "/ping":
            self.task_queue.put(("ping", None))
            return
        if text.lower() in {"/test", "/діагностика"}:
            threading.Thread(target=self._run_diagnostics, daemon=True).start()
            return
        self.task_queue.put(("text", text))

    def _run_diagnostics(self) -> None:
        """Перевіряє безпечні інструменти і показує в лозі, що працює, а що ні."""
        global _pending_screenshot
        checks: list[tuple[str, dict[str, Any]]] = [
            ("system_status", {}),
            ("list_windows", {}),
            ("list_directory", {"path": "~"}),
            ("find_files", {"query": "jarvis", "root": "~/Desktop", "max_results": 1}),
            ("clipboard", {"action": "get"}),
            ("desktop_screenshot", {}),
            ("list_memory", {}),
        ]
        _log("СИСТЕМА", "Діагностика інструментів...")
        for name, args in checks:
            try:
                result = TOOLS_MAP[name](**args)
                ok = result.get("status") == "ok"
                detail = "" if ok else f": {result.get('error') or result}"
            except Exception as exc:
                ok, detail = False, f": {exc}"
            _log("СИСТЕМА", f"{'OK ' if ok else 'ПОМИЛКА '}{name}{detail}")
        _pending_screenshot = None
        _log("СИСТЕМА", "Діагностику завершено.")

    def toggle_manual_voice(self) -> None:
        if not self.is_manual_recording:
            self._start_manual_recording()
        else:
            self._stop_manual_recording()

    def _start_manual_recording(self) -> None:
        try:
            audio_engine.stop_speaking()
            self.is_manual_recording = True
            self.manual_recorder.start()
            self.set_state("listening", "РУЧНИЙ ЗАПИС...")
            self.voice_btn.config(text="⏹ СТОП", bg=self.RED, fg="#FFFFFF")
        except Exception as exc:
            self.is_manual_recording = False
            self.mic_level = 0.0
            self.set_state("idle", "СЛУХАЮ АВТОНОМНО" if self.auto_listen_enabled else "СИСТЕМА ГОТОВА")
            self.voice_btn.config(text="🎤 ЗАПИС", bg=self.CYAN, fg=self.BG)
            self.append_log("СИСТЕМА", f"Помилка мікрофона: {exc}")

    def _stop_manual_recording(self) -> None:
        self.is_manual_recording = False
        self.mic_level = 0.0
        self.voice_btn.config(text="🎤 ЗАПИС", bg=self.CYAN, fg=self.BG)
        wav_bytes = self.manual_recorder.stop()
        if not wav_bytes:
            self.set_state("idle", "СЛУХАЮ АВТОНОМНО" if self.auto_listen_enabled else "СИСТЕМА ГОТОВА")
            return
        self.append_log("ТИ", "🎤 [Голосова команда]")
        self.task_queue.put(("audio", wav_bytes))
    # ==========================================
    # РОБОЧИЙ ПОТІК АГЕНТА
    # ==========================================

    def _start_worker(self) -> None:
        t = threading.Thread(target=self._worker_loop, daemon=True)
        t.start()

    def _build_user_parts(self, kind: str, payload: Any) -> list[types.Part]:
        screen_jpg, screen_info = _capture_screen_context_jpeg()
        parts: list[types.Part] = [types.Part.from_text(text=screen_info)]
        if screen_jpg is not None:
            parts.append(types.Part.from_bytes(data=screen_jpg, mime_type="image/jpeg"))
        if kind == "text":
            parts.append(types.Part.from_text(text=payload))
        elif kind == "image":
            # Знімок з камери телефона (mobile_bridge) — JPEG-байти.
            parts.append(types.Part.from_bytes(data=bytes(payload), mime_type="image/jpeg"))
            parts.append(types.Part.from_text(
                text=(
                    "Користувач надіслав знімок з камери свого телефона. "
                    "Опиши, що на ньому, і врахуй це у відповіді."
                )
            ))
        elif kind == "audio":
            parts += [
                types.Part.from_bytes(data=audio_engine.optimize_audio(payload), mime_type="audio/wav"),
                types.Part.from_text(
                    text=(
                        "Користувач натиснув кнопку запису і звернувся до тебе голосом. "
                        "Ти — ДЖАРВІС. Ім'я може прозвучати як «Джарвіс», «Джарві», «Джавіс», «Я, Джарвіс» — "
                        "усе це звернення ДО ТЕБЕ. Виконай команду (враховуючи те, що бачиш на екрані) або відповідай. "
                        "У JSON додай поле \"heard\" — коротко, що почув (це йде в журнал, не озвучується)."
                    )
                ),
            ]
        else:
            if self._conversation_open():
                # ВІКНО ВІДКРИТОГО ДІАЛОГУ: щойно Джарвіс заговорив, тож
                # тригер-слово «Джарвіс» не потрібне — це продовження розмови.
                instruction = (
                    "Це продовження живої розмови: Джарвіс щойно сам заговорив (або відповів), "
                    "і тепер мікрофон відкритий для природного продовження без звернення на ім'я. "
                    "Ти — ДЖАРВІС. Це НЕ шум: це репліка співрозмовника, адресована тобі. "
                    "Тригер-слово «Джарвіс» зараз НЕ потрібне — це перебиває звичайний "
                    "фоновий фільтр шуму, описаний у системному промпті. "
                    "Відповідай живо, як у розмові: підтримай тему, постав доречне питання або "
                    "прокоментуй те, що бачиш на екрані. Якщо репліка все ж порожня або це шум — "
                    "поверни [IGNORE]. "
                    "У JSON додай поле \"heard\" — коротко, що почув (це йде в журнал, не озвучується)."
                )
            else:
                instruction = (
                    "Це фонове прослуховування мікрофона. Ти — ДЖАРВІС. "
                    "Звернення до тебе звучить як «Джарвіс», «Джарві», «Джавіс», «Я, Джарвіс» — "
                    "це завжди команда ДО ТЕБЕ: виконай її або відповіди. "
                    "Якщо почув ім'я «Богдан» або «Джарвіс» — це звернення до тебе. "
                    "Виконай команду (враховуючи екран) або відповідай голосом. "
                    "Відповідай [IGNORE] лише якщо це точно шум, музика або чужа розмова БЕЗ звернення до тебе; "
                    "якщо сумніваєшся — виконай або відповіси, а не мовчи. "
                    "У JSON додай поле \"heard\" — коротко, що почув (це йде в журнал, не озвучується)."
                )
            parts += [
                types.Part.from_bytes(data=audio_engine.optimize_audio(payload), mime_type="audio/wav"),
                types.Part.from_text(text=instruction),
            ]
        return parts

    def _worker_loop(self) -> None:
        """Обгортка робочого потоку: після збою стан не має залишитись у «thinking»."""
        self._worker_alive = True
        try:
            self._run_tasks()
        except Exception as exc:
            _log("СИСТЕМА", f"Робочий потік зупинено: {exc}")
        finally:
            self._worker_alive = False
            self._worker_busy = False
            _set_status("idle", "СИСТЕМА ГОТОВА")

    def _run_tasks(self) -> None:
        """Робочий потік: бере задачі з черги та віддає їх мозку (brain.Brain)."""
        global _pending_screenshot, _auto_approve_session, _brain_ref
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            # Без Gemini працюємо офлайн: OmniRoute (127.0.0.1:20128) або Ollama.
            _log("СИСТЕМА", "GEMINI_API_KEY не задано — працюю через OmniRoute/Ollama (офлайн-режим).")

        current_kind = "text"
        last_activity = time.time()

        def exec_tool(name: str, params: dict[str, Any]) -> dict[str, Any]:
            """Виконує інструмент агента за назвою та повертає результат мозку."""
            fn = TOOLS_MAP.get(name)
            if fn is None:
                return {"status": "error", "error": f"Невідомий інструмент: {name}"}
            try:
                result = fn(**(params or {}))
            except Exception as exc:
                return {"status": "error", "error": str(exc)}
            status = result.get("status") if isinstance(result, dict) else "ok"
            if status not in ("ok", None):
                reason = result.get("error") or result.get("message") or status
                _log("СИСТЕМА", f"{name}: {reason}")
            return result

        def take_media() -> list[types.Part]:
            """Віддає мозку скріншот, якщо інструмент його створив."""
            global _pending_screenshot
            if _pending_screenshot is None:
                return []
            data, mime = _pending_screenshot
            _pending_screenshot = None
            return [types.Part.from_bytes(data=data, mime_type=mime)]

        def on_reply(text: str) -> None:
            nonlocal current_kind
            if not text:
                return
            if current_kind == "auto_audio":
                _log("ТИ", "🎙 [Голос]")
            elif current_kind == "image":
                _log("ТИ", "📷 [Фото з телефона]")
            elif current_kind == "audio":
                _log("ТИ", "🎙 [Голос з телефона]")
            _log("J.A.R.V.I.S.", text)
            # Репліка Джаравіса з'являється і на телефоні (спільний журнал).
            if _mobile_bridge is not None:
                try:
                    _mobile_bridge.push_log("Джарвіс: " + text)
                except Exception:
                    pass
            # Відкриваємо вікно відкритого діалогу: 15 секунд мікрофон слухає
            # без вимоги казати тригер-слово «Джарвіс».
            self._open_conversation_window()
            _speak(text)

        def on_ignore() -> None:
            _log("СИСТЕМА", "🎙 Двічі сприйнято як шум — команду не розпізнав. Скажіть голосніше або введіть текстом.")

        def on_finish() -> None:
            self._worker_busy = False
            _set_status("idle", "СЛУХАЮ АВТОНОМНО" if self.auto_listen_enabled else "СИСТЕМА ГОТОВА")

        agent = brain.Brain(
            api_key,
            TOOLS_MAP,
            exec_tool=exec_tool,
            take_media=take_media,
            on_reply=on_reply,
            on_ignore=on_ignore,
            on_finish=on_finish,
            is_busy=lambda: self._worker_busy,
        )
        # Живий мозок — для автономної рефлексії (вікно роздумів).
        _brain_ref = agent
        # Калбейки нового Brain при гарячому перезавантаженні модулів.
        self._brain = agent
        self._brain_kwargs = {
            "exec_tool": exec_tool,
            "take_media": take_media,
            "on_reply": on_reply,
            "on_ignore": on_ignore,
            "on_finish": on_finish,
            "is_busy": lambda: self._worker_busy,
        }

        while True:
            # З коротким таймаутом, щоб у простої перевіряти, чи не треба звільнити RAM.
            try:
                item = self.task_queue.get(timeout=5.0)
            except queue.Empty:
                if _browser is not None and (time.time() - last_activity) > BROWSER_IDLE_CLOSE:
                    _close_browser()
                    _log("СИСТЕМА", "Браузер закрито після простою — звільнив пам'ять.")
                continue
            if item is None:
                break
            last_activity = time.time()
            kind, payload = item
            # Мозок міг бути перезавантажений — беремо найсвіжіший екземпляр.
            agent = self._brain or agent

            if kind == "hot_reload":
                # Перезавантаження модулів: робимо у робочому потоці, щоб не
                # чіпати Tk з іншого потоку й не ламати поточний хід.
                try:
                    self.hot_reload_modules()
                except Exception as exc:
                    _log("СИСТЕМА", f"⚠ Reload не вдався: {exc}")
                continue

            if kind == "ping":
                _set_status("thinking", "ПІНГ...")
                agent.ping()
                _set_status("idle", "СЛУХАЮ АВТОНОМНО" if self.auto_listen_enabled else "СИСТЕМА ГОТОВА")
                continue

            if self._is_sleeping and kind == "auto_audio":
                # Сонний режим: слухаємо ТІЛЬКИ тригери пробудження.
                # Усе інше ігнорується мовчки — без запитів до LLM.
                trigger = ""
                try:
                    trigger = agent.detect_wake_trigger(payload)
                except Exception:
                    trigger = ""
                if not trigger:
                    continue
                _log("СИСТЕМА", f"☀️ Тригер пробудження: «{trigger}».")
                self.wake_up()
                self._last_interaction = time.time()

            _auto_approve_session = False
            audio_engine.stop_speaking()
            _set_status("thinking", "АНАЛІЗУЮ...")
            current_kind = kind
            self._worker_busy = True
            try:
                agent.run_turn(
                    self._build_user_parts(kind, payload),
                    kind=kind,
                    text_payload=payload if kind == "text" else "",
                )
            except Exception as exc:
                _log("СИСТЕМА", f"Помилка: {exc}")
            finally:
                self._worker_busy = False
                _set_status("idle", "СЛУХАЮ АВТОНОМНО" if self.auto_listen_enabled else "СИСТЕМА ГОТОВА")
        _close_browser()

    def _on_close(self) -> None:
        self._stop_event.set()
        self.task_queue.put(None)
        audio_engine.stop_speaking()
        _stop_background_services()
        self.root.destroy()

    def _quit(self) -> None:
        """Коректне завершення HUD: дочекатися кінця фрази, потім закрити вікно."""
        self._stop_event.set()
        self.task_queue.put(None)
        _stop_background_services()
        self._quit_wait(0)

    def _quit_wait(self, waited_ms: int) -> None:
        """Чекає, доки агент договорить, і закриває HUD (максимум ~10 с)."""
        try:
            still_talking = audio_engine.mic_should_be_muted()
        except Exception:
            still_talking = False
        if not still_talking or waited_ms >= 10000:
            audio_engine.stop_speaking()
            try:
                self.root.destroy()
            except Exception:
                pass
            return
        try:
            self.root.after(150, lambda: self._quit_wait(waited_ms + 150))
        except Exception:
            try:
                self.root.destroy()
            except Exception:
                pass

def main() -> None:
    global _app, _shot_scale
    root = tk.Tk()
    try:
        _shot_scale = max(1.0, pyautogui.size().width / SHOT_W)
    except Exception:
        pass
    _app = JarvisHUD(root)
    root.mainloop()

if __name__ == "__main__":
    main()
 