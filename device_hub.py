"""device_hub.py — центр керування пристроями Windows для J.A.R.V.I.S.

Ізольований модуль: не імпортує й не змінює `windows_agent.py`. Усі функції
повертають словник із ключем `"status"` (`"ok"` / `"error"` / `"cancelled"`),
щоб їх можна було легко віддати мозку агента.

Що вміє:
- `list_devices()` — монітори (через EnumDisplayMonitors), аудіопристрої,
  Bluetooth-пристрої та камери (через PowerShell + PnP);
- `switch_display_mode(mode)` — «extend» / «duplicate» / «internal» /
  «external» через `DisplaySwitch.exe`;
- `connect_bluetooth(device_name)` — пошук Bluetooth-пристрою, парування
  (WinRT) і ввімкнення пристрою;
- `set_audio_output(device_name)` — перемикання виходу звуку на потрібний
  пристрій (увімкнення цілі та вимкнення попереднього виходу);
- `open_projector_matrix()` — окреме повноекранне вікно HUD на другому
  моніторі (проєкторі): сфера з `orb.py`, годинник і погода.

Залежності: тільки стандартна бібліотека + Tkinter/Pillow (вже є у проєкті).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import datetime
import json
import os
import subprocess
import threading
import time
from typing import Any

__all__ = [
    "list_devices",
    "switch_display_mode",
    "connect_bluetooth",
    "set_audio_output",
    "open_projector_matrix",
    "close_projector_matrix",
    "set_projector_state",
]

_CREATE_NO_WINDOW = 0x08000000  # прибирає консольне вікно у subprocess
_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECTOR_STATE = {"state": "idle"}
_PROJECTOR_LOCK = threading.Lock()


# ==========================================
# НИЗЬКОРІВНЕВІ ДОПОМОЖНИКИ
# ==========================================

def _run(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    """Запускає команду без вікна консолі. Повертає (код, stdout, stderr)."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", f"Не знайдено: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", "Таймаут команди."
    except Exception as exc:  # pragma: no cover
        return 1, "", str(exc)


def _run_powershell(script: str, timeout: int = 45) -> tuple[int, str, str]:
    """Виконує PowerShell-скрипт (без профілю) і повертає (код, stdout, stderr)."""
    cmd = [
        "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-Command", script,
    ]
    return _run(cmd, timeout=timeout)


def _ps_json(script: str, timeout: int = 45) -> Any:
    """Виконує PowerShell, що друкує JSON, і парсить його."""
    code, out, err = _run_powershell(script, timeout=timeout)
    text = (out or "").strip()
    if not text:
        return {"status": "error", "error": (err or "Порожній вивід PowerShell").strip()[:400]}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # іноді PowerShell домешує текст попереду JSON — беремо останній JSON-об'єкт
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                pass
        return {"status": "error", "error": text[:400]}


# ==========================================
# МОНІТОРИ (через Win32, без залежностей)
# ==========================================

class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("rcMonitor", ctypes.wintypes.RECT),
        ("rcWork", ctypes.wintypes.RECT),
        ("dwFlags", ctypes.wintypes.DWORD),
    ]


class _DISPLAY_DEVICE(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.wintypes.DWORD),
        ("DeviceName", ctypes.c_wchar * 32),
        ("DeviceString", ctypes.c_wchar * 128),
        ("StateFlags", ctypes.wintypes.DWORD),
        ("DeviceID", ctypes.c_wchar * 128),
        ("DeviceKey", ctypes.c_wchar * 128),
    ]


def _enum_monitors() -> list[dict[str, Any]]:
    """Перелік підключених моніторів із координатами в робочому столі."""
    out: list[dict[str, Any]] = []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except Exception:
        return out

    MonEnumProc = ctypes.WINFUNCTYPE(
        ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
    )

    def _callback(hmon, _hdc, _rect, _data) -> bool:
        try:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                return True
            name = ""
            try:
                dev = _DISPLAY_DEVICE()
                dev.cb = ctypes.sizeof(_DISPLAY_DEVICE)
                user32.EnumDisplayDevicesW(
                    ctypes.c_void_p(int(hmon)), 0, ctypes.byref(dev), 2
                )
                name = dev.DeviceString
            except Exception:
                pass
            out.append({
                "name": name or f"Монітор {len(out) + 1}",
                "handle": int(hmon or 0),
                "primary": bool(info.dwFlags & 1),
                "left": int(info.rcMonitor.left),
                "top": int(info.rcMonitor.top),
                "width": int(info.rcMonitor.right - info.rcMonitor.left),
                "height": int(info.rcMonitor.bottom - info.rcMonitor.top),
            })
        except Exception:
            pass
        return True

    try:
        user32.EnumDisplayMonitors(None, None, MonEnumProc(_callback), None)
    except Exception:
        pass
    return out


# ==========================================
# СПИСОК ПРИСТРОЇВ
# ==========================================

_PS_DEVICES = r"""
$ErrorActionPreference = 'SilentlyContinue'
$out = @{}
function Convert-Dev($d) {
    if (-not $d) { return @() }
    $res = @()
    foreach ($x in $d) {
        $res += [ordered]@{
            name   = [string]$x.FriendlyName
            id     = [string]$x.InstanceId
            status = [string]$x.Status
            class  = [string]$x.Class
        }
    }
    return $res
}
$out.audio    = Convert-Dev (Get-PnpDevice -Class 'AudioEndpoint')
$out.media    = Convert-Dev (Get-PnpDevice -Class 'MEDIA')
$out.bt       = Convert-Dev (Get-PnpDevice -Class 'Bluetooth')
$out.camera   = Convert-Dev (Get-PnpDevice -Class 'Camera')
$out | ConvertTo-Json -Depth 4 -Compress
"""


def list_devices() -> dict[str, Any]:
    """Повертає список підключених моніторів, аудіо-, Bluetooth-пристроїв і камер.

    Returns:
        {"status": "ok", "monitors": [...], "audio": [...], "bluetooth": [...],
         "cameras": [...], "count": {...}}
    """
    result: dict[str, Any] = {
        "status": "ok",
        "monitors": _enum_monitors(),
        "audio": [],
        "bluetooth": [],
        "cameras": [],
        "errors": [],
    }

    data = _ps_json(_PS_DEVICES, timeout=60)
    if isinstance(data, dict) and data.get("status") == "error":
        result["errors"].append(data.get("error", ""))
    elif isinstance(data, dict):
        def _norm(raw: Any) -> list[dict[str, Any]]:
            if isinstance(raw, dict):
                raw = [raw]
            items = []
            for row in raw or []:
                if not isinstance(row, dict):
                    continue
                items.append({
                    "name": row.get("name") or "",
                    "id": row.get("id") or "",
                    "status": row.get("status") or "",
                    "class": row.get("class") or "",
                })
            return items

        audio = _norm(data.get("audio")) + _norm(data.get("media"))
        # прибираємо дублікати за назвою
        seen: set[str] = set()
        unique_audio = []
        for dev in audio:
            key = (dev["name"] or dev["id"]).lower()
            if key and key not in seen:
                seen.add(key)
                unique_audio.append(dev)
        result["audio"] = unique_audio
        result["bluetooth"] = _norm(data.get("bt"))
        result["cameras"] = _norm(data.get("camera"))
    else:
        result["errors"].append("Не вдалося розібрати відповідь PowerShell.")

    result["count"] = {
        "monitors": len(result["monitors"]),
        "audio": len(result["audio"]),
        "bluetooth": len(result["bluetooth"]),
        "cameras": len(result["cameras"]),
    }
    return result


# ==========================================
# РЕЖИМИ ЕКРАНА
# ==========================================

_DISPLAY_SWITCH = {
    "extend": "/extend",
    "extend_mode": "/extend",
    "duplicate": "/clone",
    "clone": "/clone",
    "mirror": "/clone",
    "internal": "/internal",
    "second": "/internal",
    "external": "/external",
    "primary": "/external",
    "first": "/internal",
}


def switch_display_mode(mode: str) -> dict[str, Any]:
    """Перемикає режим екрана через `DisplaySwitch.exe`.

    Args:
        mode: `"extend"`, `"duplicate"` (дзеркало), `"internal"` або `"external"`.
    """
    key = str(mode or "").strip().lower()
    arg = _DISPLAY_SWITCH.get(key)
    if not arg:
        return {
            "status": "error",
            "error": f"Невідомий режим '{mode}'. Доступні: extend, duplicate, internal, external.",
        }
    exe = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "DisplaySwitch.exe")
    if not os.path.isfile(exe):
        return {"status": "error", "error": "Не знайдено DisplaySwitch.exe."}
    code, _out, err = _run([exe, arg], timeout=20)
    if code != 0:
        return {"status": "error", "error": err.strip() or f"DisplaySwitch завершився з кодом {code}."}
    names = {"extend": "розширений", "duplicate": "дублювання", "internal": "лише вбудований",
             "external": "лише зовнішній"}
    return {
        "status": "ok",
        "mode": key,
        "display_mode": names.get(key, key),
        "note": "Перемикання екрана виконується системою — може зайняти кілька секунд.",
    }


# ==========================================
# BLUETOOTH
# ==========================================

_PS_BT_ENABLE = r"""
$ErrorActionPreference = 'Stop'
$name = [Console]::In.ReadToEnd()
$dev = Get-PnpDevice -Class 'Bluetooth' | Where-Object { $_.FriendlyName -like "*$name*" } | Select-Object -First 1
if (-not $dev) { Write-Output 'NOT_FOUND'; exit 2 }
if ($dev.Status -ne 'OK') {
    Enable-PnpDevice -InstanceId $dev.InstanceId -Confirm:$false | Out-Null
    Start-Sleep -Milliseconds 800
}
$dev2 = Get-PnpDevice -InstanceId $dev.InstanceId
Write-Output ("OK|" + $dev2.FriendlyName + "|" + $dev2.Status)
"""

_PS_BT_PAIR = r"""
$ErrorActionPreference = 'SilentlyContinue'
$target = [Console]::In.ReadToEnd().Trim()
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($op, $type) {
    $task = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    return $task.Result
}
$selector = [Windows.Devices.Bluetooth.BluetoothDevice,Windows.Devices.Bluetooth,ContentType=WindowsRuntime]::GetDeviceSelector()
$op = [Windows.Devices.Enumeration.DeviceInformation,Windows.Devices.Enumeration,ContentType=WindowsRuntime]::FindAllAsync($selector)
$devices = Await $op ([Windows.Devices.Enumeration.DeviceInformationCollection])
foreach ($d in $devices) {
    if ($d.Name -like "*$target*") {
        $pairing = $d.Pairing
        if ($pairing.Status -eq 1) { Write-Output ('ALREADY|' + $d.Name); exit 0 }
        $res = Await ($pairing.PairAsync()) ([Windows.Devices.Enumeration.DeviceInformationPairingResult])
        Write-Output ('PAIRED|' + $d.Name + '|' + $res.Status)
        exit 0
    }
}
Write-Output 'NOT_FOUND'
"""


def connect_bluetooth(device_name: str) -> dict[str, Any]:
    """Підключає Bluetooth-пристрій (напр. навушники) за назвою.

    Кроки: парування через WinRT (якщо ще не спарено) + ввімкнення пристрою
    в диспетчері пристроїв (щоб піднявся A2DP/HFP-профіль).

    Args:
        device_name: Часткова назва пристрою, наприклад 'AirPods Pro'.
    """
    name = str(device_name or "").strip()
    if not name:
        return {"status": "error", "error": "Не вказано назву пристрою."}

    # 1) парування (WinRT)
    pair_state = "unknown"
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-Command", _PS_BT_PAIR],
            input=name, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=45, creationflags=_CREATE_NO_WINDOW,
        )
        pair_state = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else ""
    except Exception:
        pair_state = ""

    # 2) ввімкнення пристрою (PnP)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-Command", _PS_BT_ENABLE],
            input=name, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=45, creationflags=_CREATE_NO_WINDOW,
        )
        out = (proc.stdout or "").strip()
    except Exception as exc:
        return {"status": "error", "error": f"Bluetooth: {exc}", "pairing": pair_state}

    if out.startswith("OK|"):
        parts = out.split("|")
        return {
            "status": "ok",
            "device": parts[1] if len(parts) > 1 else name,
            "device_status": parts[2] if len(parts) > 2 else "OK",
            "pairing": pair_state or "—",
            "note": "Пристрій увімкнено. Якщо звук не перемкнувся — виклич set_audio_output.",
        }
    if out.startswith("NOT_FOUND"):
        return {
            "status": "error",
            "error": f"Bluetooth-пристрій '{name}' не знайдено.",
            "pairing": pair_state,
        }
    return {
        "status": "error",
        "error": ((proc.stderr or "").strip() or "Не вдалося підключити пристрій.")[:400],
        "pairing": pair_state,
    }


# ==========================================
# АУДІОВИХІД
# ==========================================

_PS_AUDIO_SET = r"""
$ErrorActionPreference = 'Stop'
$name = [Console]::In.ReadToEnd().Trim()
$ends = Get-PnpDevice -Class 'AudioEndpoint' | Where-Object { $_.FriendlyName -like "*$name*" }
if (-not $ends) { Write-Output 'NOT_FOUND'; exit 2 }
$target = $ends | Select-Object -First 1
# Вмикаємо цільовий endpoint
if ($target.Status -ne 'OK') {
    Enable-PnpDevice -InstanceId $target.InstanceId -Confirm:$false | Out-Null
    Start-Sleep -Milliseconds 900
}
# Вимикаємо інші вихідні endpoint'и (щоб Windows перемкнула на ціль)
$others = Get-PnpDevice -Class 'AudioEndpoint' | Where-Object {
    $_.InstanceId -ne $target.InstanceId -and $_.Status -eq 'OK' -and
    ($_.FriendlyName -match 'Speaker|Headphone|Headset|Receiver|HDMI|Digital Output|Ducking|Realtek|Speakers|Динамик|Навушник')
}
foreach ($o in $others) {
    try { Disable-PnpDevice -InstanceId $o.InstanceId -Confirm:$false | Out-Null } catch { }
}
Start-Sleep -Milliseconds 500
$final = Get-PnpDevice -InstanceId $target.InstanceId
Write-Output ("OK|" + $final.FriendlyName + "|" + $final.Status)
"""


def set_audio_output(device_name: str) -> dict[str, Any]:
    """Перемикає вихід звуку Windows на потрібний пристрій.

    Реалізація: вмикає цільовий аудіоendpoint і вимикає решту активних
    виходів — Windows після цього призначає ціль пристроєм за замовчуванням.

    Args:
        device_name: Часткова назва, наприклад 'Headphones' або 'AirPods'.
    """
    name = str(device_name or "").strip()
    if not name:
        return {"status": "error", "error": "Не вказано назву аудіопристрою."}
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-Command", _PS_AUDIO_SET],
            input=name, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, creationflags=_CREATE_NO_WINDOW,
        )
        out = (proc.stdout or "").strip()
    except Exception as exc:
        return {"status": "error", "error": f"Аудіо: {exc}"}

    if out.startswith("OK|"):
        parts = out.split("|")
        return {
            "status": "ok",
            "device": parts[1] if len(parts) > 1 else name,
            "device_status": parts[2] if len(parts) > 2 else "OK",
            "note": "Вихід звуку перемкнено.",
        }
    if out.startswith("NOT_FOUND"):
        return {"status": "error", "error": f"Аудіопристрій '{name}' не знайдено."}
    return {"status": "error", "error": ((proc.stderr or "").strip() or "Не вдалося перемкнути звук.")[:400]}


# ==========================================
# ПРОЕКТОРНИЙ HUD (окреме вікно на 2-му моніторі)
# ==========================================

class _ProjectorMatrix:
    """Окреме повноекранне вікно на другому моніторі: сфера + годинник + погода."""

    def __init__(self, city: str = "") -> None:
        self.city = city or os.getenv("JARVIS_CITY", "") or "Львів"
        self.root: Any = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._weather_text = "погода завантажується..."
        self._orb: Any = None

    # ---------- життєвий цикл ----------

    def start(self) -> dict[str, Any]:
        with _PROJECTOR_LOCK:
            if self._thread and self._thread.is_alive():
                return {"status": "ok", "note": "Проєкторний HUD уже відкритий."}
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, daemon=True, name="projector-matrix")
            self._thread.start()
        time.sleep(0.8)
        return {"status": "ok", "monitor": self._target_monitor_name(), "city": self.city}

    def stop(self) -> None:
        self._stop.set()
        root = self.root
        if root is not None:
            try:
                root.after(0, root.destroy)
            except Exception:
                pass

    def _target_monitor(self) -> dict[str, Any] | None:
        monitors = _enum_monitors()
        if not monitors:
            return None
        # 1) перший не-основний монітор (проєктор), 2) другий за списком, 3) основний
        for mon in monitors:
            if not mon["primary"]:
                return mon
        if len(monitors) > 1:
            return monitors[1]
        return monitors[0]

    def _target_monitor_name(self) -> str:
        mon = self._target_monitor()
        return mon["name"] if mon else "немає моніторів"

    # ---------- внутрішня реалізація ----------

    def _run(self) -> None:
        try:
            import tkinter as tk
            from PIL import Image, ImageTk
        except Exception as exc:
            self._weather_text = f"помилка GUI: {exc}"
            return

        import orb  # локальний модуль проекту — сфера OpenUltron
        import jarvis_tools

        mon = self._target_monitor() or {"left": 0, "top": 0, "width": 1920, "height": 1080,
                                         "name": "основний"}
        try:
            root = tk.Tk()
        except Exception as exc:
            self._weather_text = f"помилка Tk: {exc}"
            return
        self.root = root

        root.title("J.A.R.V.I.S. — Projector Matrix")
        root.configure(bg="#03060c")
        root.overrideredirect(True)
        root.geometry(f"{mon['width']}x{mon['height']}+{mon['left']}+{mon['top']}")
        try:
            root.attributes("-fullscreen", True)
            root.attributes("-topmost", True)
        except Exception:
            pass

        # --- елементи ---
        from PIL import ImageTk as _ImageTk  # noqa: F401  (для сумісності старших Pillow)

        orb_size = max(180, min(int(mon["height"] * 0.42), int(mon["width"] * 0.32)))
        self._orb = orb.NeuralOrb(size=orb_size, frames=20, bg=(3, 6, 12))
        self._orb.warm(("idle", "listening", "thinking", "speaking", "tool"))

        center = tk.Frame(root, bg="#03060c")
        center.place(relx=0.5, rely=0.42, anchor="center")

        canvas = tk.Canvas(center, width=orb_size, height=orb_size, bg="#03060c",
                           highlightthickness=0, bd=0)
        canvas.pack()
        label = tk.Label(center, text="J.A.R.V.I.S.", bg="#03060c", fg="#39e6ff",
                         font=("Consolas", max(16, orb_size // 18), "bold"))
        label.pack(pady=(18, 4))
        clock_lbl = tk.Label(center, text="", bg="#03060c", fg="#e8f6ff",
                             font=("Consolas", max(26, orb_size // 9), "bold"))
        clock_lbl.pack()
        weather_lbl = tk.Label(center, text=self._weather_text, bg="#03060c", fg="#9fd8e6",
                               font=("Segoe UI", max(13, orb_size // 24)))
        weather_lbl.pack(pady=(10, 0))

        tick = {"n": 0}
        photo_ref: dict[str, Any] = {}

        def _draw() -> None:
            if self._stop.is_set():
                return
            state = _PROJECTOR_STATE.get("state", "idle")
            frame = self._orb.frame(state, tick["n"])
            if frame is not None:
                photo = ImageTk.PhotoImage(frame)
                photo_ref["img"] = photo
                canvas.delete("all")
                canvas.create_image(orb_size // 2, orb_size // 2, image=photo)
            tick["n"] += 1
            root.after(40, _draw)

        def _clock() -> None:
            if self._stop.is_set():
                return
            now = datetime.datetime.now()
            clock_lbl.config(text=now.strftime("%H:%M:%S"))
            root.after(500, _clock)

        def _weather() -> None:
            if self._stop.is_set():
                return
            try:
                data = jarvis_tools.get_weather(self.city)
                if data.get("status") == "ok":
                    now = data.get("now", {})
                    today = data.get("today", {})
                    sky = now.get("sky", "")
                    temp = now.get("temp_c")
                    lo = today.get("min_c")
                    hi = today.get("max_c")
                    text = f"{data.get('place', self.city)}  •  {sky}  •  {temp}°C"
                    if lo is not None and hi is not None:
                        text += f"  ({round(lo)}° … {round(hi)}°)"
                else:
                    text = f"погода недоступна: {data.get('error', '')}"
            except Exception as exc:
                text = f"погода недоступна: {exc}"
            self._weather_text = text
            weather_lbl.config(text=text)
            root.after(600_000, _weather)

        # Esc / клік — закрити матрицю
        root.bind("<Escape>", lambda _e: self.stop())
        root.bind("<Button-1>", lambda _e: self.stop())

        _draw()
        _clock()
        _weather()
        try:
            root.mainloop()
        except Exception:
            pass


_projector: _ProjectorMatrix | None = None


def open_projector_matrix(city: str = "") -> dict[str, Any]:
    """Відкриває окреме повноекранне HUD-вікно на другому моніторі (проєкторі).

    У вікні: нейронна сфера з `orb.py`, цифровий годинник і поточна погода
    (місто — аргумент `city`, інакше `JARVIS_CITY`).

    Args:
        city: Місто для погоди, наприклад 'Львів'.
    """
    global _projector
    with _PROJECTOR_LOCK:
        if _projector is None:
            _projector = _ProjectorMatrix(city=city)
        elif city:
            _projector.city = city
    try:
        return _projector.start()
    except Exception as exc:
        return {"status": "error", "error": f"Проєкторний HUD: {exc}"}


def close_projector_matrix() -> dict[str, Any]:
    """Закриває проєкторний HUD (якщо він відкритий)."""
    global _projector
    if _projector is None:
        return {"status": "ok", "note": "Проєкторний HUD не відкритий."}
    _projector.stop()
    return {"status": "ok", "note": "Проєкторний HUD закрито."}


def set_projector_state(state: str) -> dict[str, Any]:
    """Змінює стан сфери на проєкторному HUD (idle/listening/thinking/speaking/...)."""
    _PROJECTOR_STATE["state"] = str(state or "idle").strip().lower()
    return {"status": "ok", "state": _PROJECTOR_STATE["state"]}


