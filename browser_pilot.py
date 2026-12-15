"""
browser_pilot.py — ізольований модуль точного керування браузером, вкладками
та відеоплеєрами Windows.

Залежності: лише стандартна бібліотека (ctypes, subprocess, urllib.request, json).

Модуль не імпортує жодних файлів проєкту і не має побічних ефектів при імпорті —
усі системні дії виконуються лише всередині явних викликів функцій.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes  # потрібен, щоб ctypes.wintypes.RECT() працював у _list_windows()
import json
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Константи Win32
# ---------------------------------------------------------------------------

CREATE_NO_WINDOW = 0x08000000

# Віртуальні мультимедіа клавіші (працюють у будь-якому браузері, у фоні)
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF

# Звичайні віртуальні клавіші
VK_TAB = 0x09
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12
VK_LEFT = 0x25
VK_RIGHT = 0x27

# Скан-коди (потрібні, коли браузер ігнорує синтетичні VK-коди)
SCANCODE_J = 0x24
SCANCODE_L = 0x36
SCANCODE_LEFT = 0x4B
SCANCODE_RIGHT = 0x4D

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

SW_RESTORE = 9
SW_MINIMIZE = 6

CDP_PORT = 9222
CDP_HOST = "127.0.0.1"

BROWSER_PROCESS_HINTS = (
    "chrome.exe",
    "msedge.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "yandex.exe",
    "chromium.exe",
)

PLAYER_PROCESS_HINTS = (
    "vlc.exe",
    "mpv.exe",
    "potplayermini64.exe",
    "potplayermini.exe",
    "kmplayer.exe",
)

# Клас вікна Chromium-браузерів (Chrome/Edge/Brave/Opera/Vivaldi однаковий)
_CHROMIUM_CLASS = "Chrome_WidgetWin_1"
_VLC_CLASS = "Qt51514QWindowIcon"

_MEDIA_ACTIONS: Dict[str, int] = {
    "play_pause": VK_MEDIA_PLAY_PAUSE,
    "play": VK_MEDIA_PLAY_PAUSE,
    "pause": VK_MEDIA_PLAY_PAUSE,
    "playpause": VK_MEDIA_PLAY_PAUSE,       # стара назва (сумісність з windows_agent)
    "next": VK_MEDIA_NEXT_TRACK,
    "next_track": VK_MEDIA_NEXT_TRACK,
    "nexttrack": VK_MEDIA_NEXT_TRACK,
    "prev": VK_MEDIA_PREV_TRACK,
    "previous": VK_MEDIA_PREV_TRACK,
    "prev_track": VK_MEDIA_PREV_TRACK,
    "prevtrack": VK_MEDIA_PREV_TRACK,
    "mute": VK_VOLUME_MUTE,
    "unmute": VK_VOLUME_MUTE,
    "volumemute": VK_VOLUME_MUTE,
    "vol_up": VK_VOLUME_UP,
    "volume_up": VK_VOLUME_UP,
    "volumeup": VK_VOLUME_UP,
    "vol_down": VK_VOLUME_DOWN,
    "volume_down": VK_VOLUME_DOWN,
    "volumedown": VK_VOLUME_DOWN,
}


# ---------------------------------------------------------------------------
# Дрібні утиліти
# ---------------------------------------------------------------------------

def _user32():
    import ctypes

    return ctypes.windll.user32


def _ok(**payload: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {"ok": True}
    result.update(payload)
    return result


def _err(message: str, **payload: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {"ok": False, "error": message}
    result.update(payload)
    return result


def _run_hidden(args: List[str], timeout: float = 5.0) -> str:
    """Виконує команду без вікна консолі (CREATE_NO_WINDOW)."""
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        out = proc.stdout.decode("utf-8", "replace")
        if not out.strip():
            out = proc.stderr.decode("utf-8", "replace")
        return out
    except Exception as exc:  # pragma: no cover - best effort
        return ""


# ---------------------------------------------------------------------------
# Клавіатура / миша
# ---------------------------------------------------------------------------

def _tap_vk(vk: int, extended: bool = False) -> None:
    u = _user32()
    flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if extended else 0)
    u.keybd_event(vk, 0, 0, 0)
    time.sleep(0.02)
    u.keybd_event(vk, 0, flags, 0)


def _tap_scancode(scancode: int) -> None:
    """Натискання клавіші за скан-кодом (bVk = 0)."""
    u = _user32()
    u.keybd_event(0, scancode, 0, 0)
    time.sleep(0.02)
    u.keybd_event(0, scancode, KEYEVENTF_KEYUP, 0)


def _combo(vk: int) -> None:
    u = _user32()
    u.keybd_event(VK_CONTROL, 0, 0, 0)
    time.sleep(0.02)
    u.keybd_event(vk, 0, 0, 0)
    time.sleep(0.02)
    u.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)
    u.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


def _combo_ctrl_shift(vk: int) -> None:
    u = _user32()
    u.keybd_event(VK_CONTROL, 0, 0, 0)
    u.keybd_event(VK_SHIFT, 0, 0, 0)
    time.sleep(0.02)
    u.keybd_event(vk, 0, 0, 0)
    time.sleep(0.02)
    u.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)
    u.keybd_event(VK_SHIFT, 0, KEYEVENTF_KEYUP, 0)
    u.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)


def _click_at(x: int, y: int, double: bool = False) -> None:
    u = _user32()
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    u.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.03)
    u.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    if double:
        time.sleep(0.06)
        u.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.03)
        u.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


# ---------------------------------------------------------------------------
# Вікна
# ---------------------------------------------------------------------------

def _window_text(hwnd: int) -> str:
    u = _user32()
    length = u.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    u.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _window_class(hwnd: int) -> str:
    u = _user32()
    buf = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _window_pid(hwnd: int) -> int:
    import ctypes

    pid = ctypes.c_ulong(0)
    _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _process_image(pid: int) -> str:
    """Повний шлях до виконуваного файлу процесу (через QueryFullProcessImageName)."""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _process_name(pid: int) -> str:
    path = _process_image(pid)
    if path:
        return path.replace("/", "\\").rsplit("\\", 1)[-1].lower()
    return ""


def _enum_windows() -> List[int]:
    import ctypes
    from ctypes import wintypes

    user32 = _user32()
    handles: List[int] = []
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            handles.append(int(hwnd))
        return True

    user32.EnumWindows(proc_type(_cb), 0)
    return handles


def _list_windows() -> List[Dict[str, Any]]:
    """Перелік видимих вікон браузерів/плеєрів з метаданими."""
    import ctypes

    u = _user32()
    windows: List[Dict[str, Any]] = []
    for hwnd in _enum_windows():
        title = _window_text(hwnd)
        if not title.strip():
            continue
        cls = _window_class(hwnd)
        pid = _window_pid(hwnd)
        name = _process_name(pid)
        kind = _classify_window(cls, name)
        if kind is None:
            continue
        rect = ctypes.wintypes.RECT() if hasattr(ctypes, "wintypes") else None
        if rect is None:
            from ctypes import wintypes  # type: ignore

            rect = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(rect))
        windows.append(
            {
                "hwnd": hwnd,
                "title": title,
                "class": cls,
                "pid": pid,
                "process": name,
                "kind": kind,
                "left": int(rect.left),
                "top": int(rect.top),
                "right": int(rect.right),
                "bottom": int(rect.bottom),
            }
        )
    return windows


def _classify_window(cls: str, process: str) -> Optional[str]:
    if process in PLAYER_PROCESS_HINTS:
        return "player"
    if cls == _VLC_CLASS:
        return "player"
    if process in BROWSER_PROCESS_HINTS:
        return "browser"
    if cls == _CHROMIUM_CLASS:
        return "browser"
    return None


def _focus_window(hwnd: int) -> bool:
    u = _user32()
    u.ShowWindow(hwnd, SW_RESTORE)
    # Обхід обмеження SetForegroundWindow: прив'язати до поточного потоку.
    try:
        u.SetForegroundWindow(hwnd)
    except Exception:
        pass
    try:
        u.SwitchToThisWindow(hwnd, True)
    except Exception:
        pass
    time.sleep(0.15)
    return True


def _find_target_window(prefer: str = "player") -> Optional[Dict[str, Any]]:
    windows = _list_windows()
    if not windows:
        return None
    if prefer == "player":
        players = [w for w in windows if w["kind"] == "player"]
        if players:
            return players[0]
        browsers = [w for w in windows if w["kind"] == "browser"]
        return browsers[0] if browsers else None
    browsers = [w for w in windows if w["kind"] == "browser"]
    if browsers:
        return browsers[0]
    return windows[0]


def _screen_size() -> Tuple[int, int]:
    u = _user32()
    return int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))


# ---------------------------------------------------------------------------
# CDP (Chrome DevTools Protocol) через HTTP-ендпоінти
# ---------------------------------------------------------------------------

def _cdp_http(path: str, timeout: float = 2.0) -> Optional[Any]:
    url = f"http://{CDP_HOST}:{CDP_PORT}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError):
        return None
    body = body.strip()
    if not body:
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return None


def _cdp_targets() -> Optional[List[Dict[str, Any]]]:
    data = _cdp_http("/json/list")
    if data is None:
        return None
    if not isinstance(data, list):
        return None
    return [t for t in data if isinstance(t, dict)]


def _cdp_activate(target_id: str) -> bool:
    """Активація вкладки через /json/activate/<id> (Chrome/Edge підтримують)."""
    url = f"http://{CDP_HOST}:{CDP_PORT}/json/activate/{target_id}"
    try:
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            return resp.status in (200, 204)
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _browser_running() -> bool:
    out = _run_hidden(["tasklist", "/FO", "CSV", "/NH"])
    low = out.lower()
    return any(name in low for name in BROWSER_PROCESS_HINTS)


# ---------------------------------------------------------------------------
# 1. Керування медіа
# ---------------------------------------------------------------------------

def media_control(action: str, times: int = 1) -> Dict[str, Any]:
    """
    Керує медіа відтворенням через апаратні мультимедіа віртуальні клавіші.

    Підтримувані дії: play_pause, next, prev, mute, vol_up, vol_down
    (також синоніми: play, pause, next_track, previous, unmute, volume_up/down).

    Args:
        action: Що зробити ('play_pause', 'next', 'prev', 'mute', 'vol_up', 'vol_down').
        times: Скільки разів повторити дію (гучность: 1 крок ≈ 2%).
    """
    if not isinstance(action, str):
        return _err("action має бути рядком")

    key = action.strip().lower().replace("-", "_").replace(" ", "_")
    vk = _MEDIA_ACTIONS.get(key)
    if vk is None:
        return _err(
            f"Невідома дія: {action}",
            supported=sorted(set(_MEDIA_ACTIONS.keys())),
        )

    count = max(1, min(int(times or 1), 60))
    for _ in range(count):
        _tap_vk(vk)
    return _ok(action=key, times=count, method="media_key")


# ---------------------------------------------------------------------------
# 2. Повноекранний режим відео
# ---------------------------------------------------------------------------

def fullscreen_video() -> Dict[str, Any]:
    """
    Знаходить вікно браузера/плеєра, виводить його вперед, клікає в зону
    плеєра (правіше від лівого HUD) і робить подвійний клік для входу/виходу
    з повноекранного режиму.
    """
    win = _find_target_window("player")
    if win is None:
        return _err("Не знайдено вікно браузера або медіаплеєра")

    _focus_window(win["hwnd"])

    sw, sh = _screen_size()
    # Зона плеєра: правіше від лівого HUD (≈35% екрана), 65% ширини × 45% висоти.
    region_w = int(sw * 0.65)
    region_h = int(sh * 0.45)
    region_x = int(sw * 0.35)
    region_y = max(0, int((sh - region_h) / 2))
    click_x = region_x + region_w // 2
    click_y = region_y + region_h // 2

    _click_at(click_x, click_y, double=False)
    time.sleep(0.15)
    _click_at(click_x, click_y, double=True)

    return _ok(
        window={"hwnd": win["hwnd"], "title": win["title"], "process": win["process"]},
        click={"x": click_x, "y": click_y},
        region={"x": region_x, "y": region_y, "w": region_w, "h": region_h},
    )


# ---------------------------------------------------------------------------
# 3. Перемотка YouTube
# ---------------------------------------------------------------------------

def youtube_seek(seconds_offset: int) -> Dict[str, Any]:
    """
    Перемотує відео вперед/назад на seconds_offset секунд.

    Використовує J / L (по 10 с) та стрілки ←/→ (по 5 с) — це працює
    в YouTube та більшості HTML5-плеєрів.
    """
    try:
        offset = int(seconds_offset)
    except (TypeError, ValueError):
        return _err("seconds_offset має бути цілим числом")
    if offset == 0:
        return _ok(offset=0, message="Нема зсуву")

    win = _find_target_window("player")
    if win is None:
        return _err("Не знайдено вікно браузера або медіаплеєра")
    _focus_window(win["hwnd"])

    remaining = abs(offset)
    presses: List[str] = []
    # Спершу кроки по 10 с (J / L), потім по 5 с (стрілки).
    while remaining >= 10:
        presses.append("l" if offset > 0 else "j")
        remaining -= 10
    while remaining >= 5:
        presses.append("right" if offset > 0 else "left")
        remaining -= 5

    for key in presses:
        if key == "l":
            _tap_scancode(SCANCODE_L)
        elif key == "j":
            _tap_scancode(SCANCODE_J)
        elif key == "right":
            _tap_scancode(SCANCODE_RIGHT)
        elif key == "left":
            _tap_scancode(SCANCODE_LEFT)
        time.sleep(0.05)

    return _ok(
        offset=offset,
        presses=presses,
        window={"hwnd": win["hwnd"], "title": win["title"]},
    )


# ---------------------------------------------------------------------------
# 4. Вкладки: CDP + гарячі клавіші
# ---------------------------------------------------------------------------

def get_open_tabs() -> Dict[str, Any]:
    """
    Повертає список відкритих вкладок браузера.

    Основне джерело — CDP (http://localhost:9222/json/list).
    Якщо CDP недоступний — перелік вікон браузерів (fallback).
    """
    targets = _cdp_targets()
    if targets is not None:
        tabs = []
        for t in targets:
            if t.get("type") != "page":
                continue
            tabs.append(
                {
                    "id": t.get("id"),
                    "title": t.get("title") or "",
                    "url": t.get("url") or "",
                    "type": t.get("type"),
                }
            )
        if tabs:
            return _ok(source="cdp", count=len(tabs), tabs=tabs)
        return _ok(source="cdp", count=0, tabs=[])

    windows = [w for w in _list_windows() if w["kind"] == "browser"]
    tabs = [
        {
            "id": None,
            "title": w["title"],
            "url": "",
            "type": "window",
            "hwnd": w["hwnd"],
            "process": w["process"],
        }
        for w in windows
    ]
    return _ok(
        source="windows",
        count=len(tabs),
        tabs=tabs,
        cdp_available=False,
        browser_running=_browser_running(),
    )


def switch_browser_tab(query_or_index: str) -> Dict[str, Any]:
    """
    Перемикає на вкладку за номером (1..9) або за назвою/заголовком.

    Порядок: CDP (точніше) -> гарячі клавіші Ctrl+1..9 -> пошук вікна за назвою.
    """
    if query_or_index is None:
        return _err("Не вказано вкладку")
    query = str(query_or_index).strip()
    if not query:
        return _err("Не вказано вкладку")

    # --- 1) CDP ---
    targets = _cdp_targets()
    if targets is not None:
        pages = [t for t in targets if t.get("type") == "page"]
        chosen = None

        if query.isdigit():
            idx = int(query)
            if 1 <= idx <= len(pages):
                chosen = pages[idx - 1]
        else:
            low = query.lower()
            for t in pages:
                if low in (t.get("title") or "").lower() or low in (t.get("url") or "").lower():
                    chosen = t
                    break

        if chosen is not None:
            target_id = chosen.get("id")
            if target_id and _cdp_activate(target_id):
                return _ok(
                    source="cdp",
                    index=pages.index(chosen) + 1,
                    title=chosen.get("title"),
                    url=chosen.get("url"),
                )

    # --- 2) Гарячі клавіші (номер вкладки) ---
    if query.isdigit():
        digit = int(query)
        if 1 <= digit <= 9:
            win = _find_target_window("browser")
            if win is not None:
                _focus_window(win["hwnd"])
                _combo(ord("0") + digit)
                return _ok(source="hotkey", key=f"ctrl+{digit}", window=win["title"])
        return _err(f"Немає вкладки з номером {query}")

    # --- 3) Пошук вікна браузера за назвою ---
    low = query.lower()
    for w in _list_windows():
        if w["kind"] != "browser":
            continue
        if low in w["title"].lower():
            _focus_window(w["hwnd"])
            return _ok(source="window_title", title=w["title"], hwnd=w["hwnd"])

    # --- 4) Універсальні гарячі клавіші як останній варіант ---
    if query.lower() in ("next", "вперед"):
        _combo(VK_TAB)
        return _ok(source="hotkey", key="ctrl+tab")
    if query.lower() in ("close", "закрити"):
        _combo(ord("W"))
        return _ok(source="hotkey", key="ctrl+w")
    if query.lower() in ("restore", "restore_tab", "відновити"):
        _combo_ctrl_shift(ord("T"))
        return _ok(source="hotkey", key="ctrl+shift+t")

    return _err(f"Не знайдено вкладку за запитом: {query}")


def close_browser_tab() -> Dict[str, Any]:
    """Закриває поточну вкладку (Ctrl+W)."""
    win = _find_target_window("browser")
    if win is not None:
        _focus_window(win["hwnd"])
    _combo(ord("W"))
    return _ok(source="hotkey", key="ctrl+w")


def restore_closed_tab() -> Dict[str, Any]:
    """Відновлює закриту вкладку (Ctrl+Shift+T)."""
    win = _find_target_window("browser")
    if win is not None:
        _focus_window(win["hwnd"])
    _combo_ctrl_shift(ord("T"))
    return _ok(source="hotkey", key="ctrl+shift+t")


def next_browser_tab() -> Dict[str, Any]:
    """Перемикає на наступну вкладку (Ctrl+Tab)."""
    win = _find_target_window("browser")
    if win is not None:
        _focus_window(win["hwnd"])
    _combo(VK_TAB)
    return _ok(source="hotkey", key="ctrl+tab")


__all__ = [
    "media_control",
    "fullscreen_video",
    "youtube_seek",
    "switch_browser_tab",
    "get_open_tabs",
    "close_browser_tab",
    "restore_closed_tab",
    "next_browser_tab",
]
