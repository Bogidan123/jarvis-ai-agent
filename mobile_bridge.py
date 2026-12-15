"""mobile_bridge.py — легкий HTTP/PWA-місток між телефоном і J.A.R.V.I.S.

Модуль піднімає власний HTTP-сервер (стандартна бібліотека, без залежностей)
на локальному порту 8765 і віддає односторінкову PWA-сторінку, яка працює
як пульт до агента:

* голосовий ввід — браузер записує аудіо і надсилає його як команду;
* камера — знімок з телефону йде в модель як візуальний контекст;
* спільний буфер — текстовий буфер, спільний для телефона й ПК;
* пульт — кнопки керування (відкрити додаток, скриншот, звук, тощо).

Уся інтеграція — через зворотні зв'язки (callbacks), тож модуль не залежить
від Tkinter/HUD і може бути піднятий окремо.

Використання:

    from mobile_bridge import MobileBridge

    bridge = MobileBridge(
        on_text=lambda t: ...,
        on_voice=lambda wav: ...,
        on_image=lambda jpeg: ...,
        on_control=lambda name, args: ...,
    )
    bridge.start()
    print(bridge.url)
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional

__all__ = ["MobileBridge", "DEFAULT_PORT"]

DEFAULT_PORT = 8765

# Ліміт на тіло запиту (голосовий кліп або фото з камери).
MAX_UPLOAD_BYTES = 12 * 1024 * 1024

# Захист від брутфорсу: скільки невдалих спроб з однієї IP → блокування.
MAX_AUTH_FAILURES = 5
AUTH_BLOCK_SECONDS = 300


# --------------------------------------------------------------------------- #
# Сторінка PWA
# --------------------------------------------------------------------------- #

_INDEX_HTML = """<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b1220">
<title>J.A.R.V.I.S. — пульт</title>
<link rel="manifest" href="/manifest.webmanifest">
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body {
    margin: 0; padding: 18px 16px 40px;
    background: #0b1220; color: #dbe7ff;
    font: 16px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  }
  h1 { font-size: 20px; margin: 0 0 4px; letter-spacing: .04em; }
  .sub { color: #7f92b5; font-size: 13px; margin-bottom: 16px; }
  .card {
    background: #131c2e; border: 1px solid #24314b; border-radius: 14px;
    padding: 14px; margin-bottom: 14px;
  }
  .row { display: flex; gap: 10px; flex-wrap: wrap; }
  button {
    flex: 1 1 30%; min-width: 96px; padding: 13px 10px; border-radius: 12px;
    border: 1px solid #2d3c5c; background: #1b2740; color: #dbe7ff;
    font-size: 15px; font-weight: 600; cursor: pointer;
  }
  button:active { background: #26365a; }
  button.rec { background: #7a2330; border-color: #a33a4a; }
  button.rec.on { background: #d63a4f; }
  textarea {
    width: 100%; min-height: 74px; resize: vertical; margin: 10px 0;
    background: #0e1626; color: #dbe7ff; border: 1px solid #2d3c5c;
    border-radius: 10px; padding: 10px; font: inherit;
  }
  video { width: 100%; border-radius: 12px; background: #000; margin-top: 10px; }
  #log {
    white-space: pre-wrap; font: 13px/1.5 ui-monospace, Menlo, Consolas, monospace;
    color: #8fa5cc; max-height: 190px; overflow: auto;
  }
  .pill {
    display: inline-block; padding: 3px 9px; border-radius: 999px;
    background: #17263f; color: #7f92b5; font-size: 12px; margin-bottom: 10px;
  }
  #auth-card { border-color: #7a2330; }
  #auth-card .sub { color: #d8a0a8; margin: 6px 0 10px; }
  input[type="password"] {
    width: 100%; padding: 12px 10px; border-radius: 12px; margin-bottom: 10px;
    background: #0e1626; color: #dbe7ff; border: 1px solid #2d3c5c; font: inherit;
  }
</style>
</head>
<body>
<h1>J.A.R.V.I.S.</h1>
<div class="sub">Мобільний пульт &middot; локальна мережа</div>

<div class="card" id="auth-card" style="display:none">
  <b>🔐 Автентифікація</b>
  <div class="sub">Введи PIN/токен доступу, який показав Джарвіс у HUD.</div>
  <input type="password" id="token-input" placeholder="Токен доступу" autocomplete="off">
  <div class="row"><button id="btn-token">Підключити</button></div>
</div>

<div class="card">
  <span class="pill" id="status">підключення…</span>
  <div class="row">
    <button id="btn-mic">🎙 Голос</button>
    <button id="btn-cam">📷 Камера</button>
    <button id="btn-shot">🖼 Знімок</button>
  </div>
  <textarea id="text" placeholder="Напиши команду для Джарвіса…"></textarea>
  <div class="row"><button id="btn-send">Надіслати</button></div>
</div>

<div class="card">
  <b>Спільний буфер</b>
  <textarea id="buffer" placeholder="Спільний текст для ПК і телефона…"></textarea>
  <div class="row"><button id="btn-buffer">Зберегти буфер</button></div>
</div>

<div class="card">
  <b>Пульт</b>
  <div class="row" style="margin-top:10px">
    <button data-ctl="open_app:Блокнот">📝 Блокнот</button>
    <button data-ctl="media_control:play_pause">⏯ Медіа</button>
    <button data-ctl="screenshot">🖥 Скриншот</button>
    <button data-ctl="status">📊 Статус</button>
    <button data-ctl="lock_pc">🔒 Замкнути</button>
    <button data-ctl="mute_jarvis:voice">🔇 Заглушити</button>
  </div>
</div>

<div class="card"><div id="log"></div></div>

<video id="cam" playsinline muted style="display:none"></video>

<script>
const $ = (id) => document.getElementById(id);
const logEl = $("log");
function log(msg) {
  logEl.textContent = new Date().toLocaleTimeString() + "  " + msg + "\\n" + logEl.textContent;
}

// --- токен: з URL (?token=...) -> localStorage, далі завжди в заголовку ---
const TOKEN_KEY = "jarvis_bridge_token";
let TOKEN = "";

(function initToken() {
  const params = new URLSearchParams(window.location.search);
  const fromUrl = params.get("token");
  if (fromUrl) {
    try { localStorage.setItem(TOKEN_KEY, fromUrl); } catch (e) {}
    // Прибираємо токен з адресного рядка, щоб він не потрапляв у логи/історію.
    params.delete("token");
    const q = params.toString();
    history.replaceState(null, document.title,
      window.location.pathname + (q ? "?" + q : "") + window.location.hash);
  }
  try { TOKEN = localStorage.getItem(TOKEN_KEY) || ""; } catch (e) { TOKEN = ""; }
  if (!TOKEN) showAuth();
})();

function showAuth() {
  $("auth-card").style.display = "block";
  $("token-input").focus();
}

function setToken(tok) {
  TOKEN = (tok || "").trim();
  if (!TOKEN) return false;
  try { localStorage.setItem(TOKEN_KEY, TOKEN); } catch (e) {}
  $("auth-card").style.display = "none";
  $("token-input").value = "";
  return true;
}

$("btn-token").onclick = () => {
  if (setToken($("token-input").value)) {
    log("✓ токен збережено");
    pull();
  } else {
    log("✗ порожній токен");
  }
};
$("token-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("btn-token").click();
});

function authHeaders(extra) {
  const h = Object.assign({}, extra || {});
  if (TOKEN) h["X-Jarvis-Token"] = TOKEN;
  return h;
}

async function api(path, body, isBinary) {
  const opt = { method: "POST" };
  if (isBinary) { opt.body = body; opt.headers = authHeaders({ "Content-Type": "application/octet-stream" }); }
  else { opt.body = JSON.stringify(body || {}); opt.headers = authHeaders({ "Content-Type": "application/json" }); }
  const r = await fetch(path, opt);
  if (r.status === 401) { showAuth(); return { ok: false, error: "Потрібен токен доступу" }; }
  if (r.status === 429) { return { ok: false, error: "Забагато спроб — зачекай 5 хв" }; }
  const t = await r.text();
  try { return JSON.parse(t); } catch { return { ok: false, error: t.slice(0, 200) }; }
}
let logCursor = 0;
async function pull() {
  if (!TOKEN) { $("status").textContent = "очікує токен"; return; }
  try {
    const r = await fetch("/api/state?since=" + logCursor, { headers: authHeaders() });
    if (r.status === 401) { showAuth(); return; }
    if (r.status === 429) { $("status").textContent = "заблоковано"; return; }
    const s = await r.json();
    $("status").textContent = s.status || "онлайн";
    if (s.buffer !== undefined && document.activeElement !== $("buffer")) $("buffer").value = s.buffer || "";
    if (s.log && s.log.length) {
      s.log.forEach((m) => log(m));
      logCursor = s.cursor !== undefined ? s.cursor : logCursor;
    }
  } catch { $("status").textContent = "немає зв'язку"; }
}
setInterval(pull, 1500);
pull();

// --- текст ---
$("btn-send").onclick = async () => {
  const v = $("text").value.trim();
  if (!v) return;
  $("text").value = "";
  const r = await api("/api/command", { text: v });
  log(r.ok ? "→ " + v : "✗ " + (r.error || "помилка"));
};

// --- буфер ---
$("btn-buffer").onclick = async () => {
  const r = await api("/api/buffer", { text: $("buffer").value });
  log(r.ok ? "буфер збережено" : "✗ " + (r.error || "помилка"));
};

// --- пульт ---
document.querySelectorAll("[data-ctl]").forEach((b) => {
  b.onclick = async () => {
    const raw = b.dataset.ctl;
    const i = raw.indexOf(":");
    const name = i < 0 ? raw : raw.slice(0, i);
    const arg = i < 0 ? "" : raw.slice(i + 1);
    const r = await api("/api/control", { name: name, arg: arg });
    log(r.ok ? (r.message || ("✓ " + name)) : "✗ " + (r.error || "помилка"));
  };
});

// --- голос ---
let rec = null, chunks = [];
// Gemini приймає WAV, а MediaRecorder пише webm/opus — конвертуємо на боці клієнта.
async function toWav16k(blob) {
  const raw = await blob.arrayBuffer();
  const ctx = new (window.AudioContext || window.webkitAudioContext)();
  let audio;
  try { audio = await ctx.decodeAudioData(raw); } finally { ctx.close(); }
  const target = 16000;
  const len = Math.max(1, Math.floor(audio.duration * target));
  const off = audio.getChannelData(0);
  const pcm = new Int16Array(len);
  const ratio = audio.sampleRate / target;
  for (let i = 0; i < len; i++) {
    const s = Math.min(off.length - 1, Math.floor(i * ratio));
    pcm[i] = Math.max(-32768, Math.min(32767, off[s] * 32767));
  }
  const buf = new ArrayBuffer(44 + pcm.length * 2);
  const dv = new DataView(buf);
  const str = (off, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(off + i, s.charCodeAt(i)); };
  str(0, "RIFF"); dv.setUint32(4, 36 + pcm.length * 2, true); str(8, "WAVE");
  str(12, "fmt "); dv.setUint32(16, 16, true); dv.setUint16(20, 1, true);
  dv.setUint16(22, 1, true); dv.setUint32(24, target, true);
  dv.setUint32(28, target * 2, true); dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
  str(36, "data"); dv.setUint32(40, pcm.length * 2, true);
  for (let i = 0; i < pcm.length; i++) dv.setInt16(44 + i * 2, pcm[i], true);
  return buf;
}
const btnMic = $("btn-mic");
btnMic.onclick = async () => {
  if (rec && rec.state === "recording") { rec.stop(); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    rec = new MediaRecorder(stream);
    chunks = [];
    rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
    rec.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop());
      btnMic.classList.remove("on");
      btnMic.textContent = "🎙 Голос";
      try {
        const blob = new Blob(chunks, { type: rec.mimeType || "audio/webm" });
        const wav = await toWav16k(blob);
        const r = await api("/api/voice", wav, true);
        log(r.ok ? "🎙 команду надіслано" : "✗ " + (r.error || "помилка"));
      } catch (e) { log("✗ не вдалося підготувати аудіо: " + e.message); }
    };
    rec.start();
    btnMic.classList.add("on");
    btnMic.textContent = "⏹ Зупинити";
    log("🎙 записую…");
  } catch (e) { log("✗ мікрофон: " + e.message); }
};

// --- камера ---
$("btn-cam").onclick = async () => {
  const v = $("cam");
  if (v.style.display === "none") {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" } });
      v.srcObject = stream; v.style.display = "block"; await v.play();
      log("📷 камера увімкнена");
    } catch (e) { log("✗ камера: " + e.message); }
  } else {
    v.srcObject.getTracks().forEach((t) => t.stop());
    v.style.display = "none"; log("📷 камера вимкнена");
  }
};
$("btn-shot").onclick = async () => {
  const v = $("cam");
  if (v.style.display === "none" || !v.videoWidth) { log("✗ увімкни камеру"); return; }
  const c = document.createElement("canvas");
  c.width = v.videoWidth; c.height = v.videoHeight;
  c.getContext("2d").drawImage(v, 0, 0);
  const blob = await new Promise((res) => c.toBlob(res, "image/jpeg", 0.8));
  const r = await api("/api/camera", await blob.arrayBuffer(), true);
  log(r.ok ? "🖼 знімок надіслано" : "✗ " + (r.error || "помилка"));
};
</script>
</body>
</html>
"""

_MANIFEST = {
    "name": "J.A.R.V.I.S. Remote",
    "short_name": "JARVIS",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0b1220",
    "theme_color": "#0b1220",
    "description": "Мобільний пульт J.A.R.V.I.S.: голос, камера, буфер, керування.",
}


# --------------------------------------------------------------------------- #
# Обробник HTTP
# --------------------------------------------------------------------------- #

class _Handler(BaseHTTPRequestHandler):
    """HTTP-обробник PWA. Усі дії делеговані у MobileBridge."""

    server_version = "JarvisBridge/1.0"
    bridge: "MobileBridge" = None  # type: ignore[assignment]

    # --- базові відповіді ---

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, code: int, payload: Dict[str, Any]) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return b""
        if length <= 0:
            return b""
        if length > MAX_UPLOAD_BYTES:
            return b""
        return self.rfile.read(length)

    # --- автентифікація ---

    def _client_ip(self) -> str:
        try:
            return str(self.client_address[0])
        except Exception:
            return "unknown"

    def _provided_token(self) -> str:
        """Токен із заголовка X-Jarvis-Token або з query-параметра ?token=."""
        header = self.headers.get("X-Jarvis-Token") or ""
        if header.strip():
            return header.strip()
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query or "")
        except Exception:
            return ""
        values = qs.get("token") or []
        return str(values[0]).strip() if values else ""

    def _origin_allowed(self) -> bool:
        """Відкидає запити зі сторонніх Origin (захист від CSRF з вкладок).

        Браузер надсилає Origin для cross-origin запитів; запит із «нашого»
        ж origin (або без Origin — нативний клієнт) пропускаємо.
        """
        origin = (self.headers.get("Origin") or "").strip()
        if not origin or origin == "null":
            return True
        try:
            parsed = urllib.parse.urlparse(origin)
            host = (parsed.hostname or "").lower()
            port = parsed.port
        except Exception:
            return False
        # Порт має збігатися з портом сервера, якщо origin його вказав.
        if port is not None and port != int(self.bridge.port):
            return False
        if host in ("127.0.0.1", "localhost", "::1"):
            return True
        # Приватні адреси в локальній мережі (телефон підключається саме так).
        try:
            import ipaddress
            if ipaddress.ip_address(host).is_private or ipaddress.ip_address(host).is_loopback:
                return True
        except Exception:
            pass
        if host.endswith(".local") or host.endswith(".lan"):
            return True
        try:
            if host == self.bridge._lan_ip().lower():
                return True
        except Exception:
            pass
        return False

    def _authorize(self) -> bool:
        """Перевіряє токен; повертає False, якщо відповідь уже надіслано.

        Порядок: спершу перевірка блокування брутфорсу, потім порівняння токена
        через hmac.compare_digest (захист від тайминг-атак).
        """
        bridge = self.bridge
        ip = self._client_ip()

        blocked_for = bridge.auth_block_remaining(ip)
        if blocked_for > 0:
            bridge.notify_security(
                f"⚠ Мобільний місток: {ip} заблоковано на {blocked_for} с. "
                "(забагато невдалих спроб автентифікації)."
            )
            self._json(429, {"ok": False, "error": "Забагато спроб. Зачекай."})
            return False

        if not self._origin_allowed():
            bridge.notify_security(
                f"⚠ Мобільний місток: відхилено запит зі стороннім Origin "
                f"({self.headers.get('Origin')})."
            )
            self._json(403, {"ok": False, "error": "Forbidden"})
            return False

        provided = self._provided_token()
        if bridge.check_token(provided):
            bridge.auth_reset(ip)
            return True

        bridge.auth_failure(ip)
        bridge.notify_security(
            f"⚠ Мобільний місток: невдала автентифікація з {ip} "
            "(невірний або відсутній токен)."
        )
        self._json(401, {"ok": False, "error": "Unauthorized"})
        return False

    def log_message(self, fmt: str, *args: Any) -> None:
        """Тиша в консолі: сервер не сміє засмічувати лог HUD."""

    # --- маршрути ---

    def do_GET(self) -> None:  # noqa: N802 — назва зBaseHTTPRequestHandler
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        bridge = self.bridge
        if path in ("/", "/index.html"):
            self._send(200, _INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/manifest.webmanifest":
            self._send(200, json.dumps(_MANIFEST, ensure_ascii=False).encode("utf-8"),
                       "application/manifest+json")
        elif path == "/api/state":
            if not self._authorize():
                return
            qs = urllib.parse.parse_qs(parsed.query or "")
            try:
                since = int((qs.get("since") or ["0"])[0])
            except (TypeError, ValueError):
                since = 0
            self._json(200, bridge.state(since))
        else:
            self._json(404, {"ok": False, "error": "Не знайдено"})

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        bridge = self.bridge

        if not path.startswith("/api/"):
            self._json(404, {"ok": False, "error": "Не знайдено"})
            return

        # Усі API-ендпоінти закриті токеном (LAN RCE / CSRF-захист).
        if not self._authorize():
            # Тіло все одно дочитуємо (обмежено), щоб клієнт отримав коректну
            # відповідь, а не обрив з'єднання.
            try:
                self._read_body()
            except Exception:
                pass
            return

        raw = self._read_body()

        if path == "/api/command":
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json(400, {"ok": False, "error": "Поганий JSON"})
                return
            text = str(data.get("text") or "").strip()
            if not text:
                self._json(400, {"ok": False, "error": "Порожня команда"})
                return
            ok, err = bridge.submit_text(text)
            self._json(200 if ok else 502, {"ok": ok, "error": err})

        elif path == "/api/voice":
            if not raw:
                self._json(400, {"ok": False, "error": "Порожнє аудіо"})
                return
            ok, err = bridge.submit_voice(raw)
            self._json(200 if ok else 502, {"ok": ok, "error": err})

        elif path == "/api/camera":
            if not raw:
                self._json(400, {"ok": False, "error": "Порожнє зображення"})
                return
            ok, err = bridge.submit_image(raw)
            self._json(200 if ok else 502, {"ok": ok, "error": err})

        elif path == "/api/buffer":
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json(400, {"ok": False, "error": "Поганий JSON"})
                return
            bridge.set_buffer(str(data.get("text") or ""))
            self._json(200, {"ok": True})

        elif path == "/api/control":
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                self._json(400, {"ok": False, "error": "Поганий JSON"})
                return
            ok, err, msg = bridge.control(
                str(data.get("name") or ""), str(data.get("arg") or "")
            )
            self._json(200 if ok else 502, {"ok": ok, "error": err, "message": msg})

        else:
            self._json(404, {"ok": False, "error": "Не знайдено"})


# --------------------------------------------------------------------------- #
# Основний клас
# --------------------------------------------------------------------------- #

class MobileBridge:
    """HTTP-місток «телефон ↔ J.A.R.V.I.S.».

    Зворотні зв'язки:
        on_text(text)              — команда текстом
        on_voice(wav_bytes)        — голосова команда (байти)
        on_image(jpeg_bytes)       — знімок з камери
        on_control(name, arg)      — пульт: назва дії та аргумент
        on_buffer(text)            — буфер змінено з телефона
    """

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
        *,
        token: str | None = None,
        on_text: Callable[[str], Any] | None = None,
        on_voice: Callable[[bytes], Any] | None = None,
        on_image: Callable[[bytes], Any] | None = None,
        on_control: Callable[[str, str], Any] | None = None,
        on_buffer: Callable[[str], Any] | None = None,
        on_security: Callable[[str], Any] | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.on_text = on_text
        self.on_voice = on_voice
        self.on_image = on_image
        self.on_control = on_control
        self.on_buffer = on_buffer
        self.on_security = on_security

        # Токен доступу: із змінної оточення або криптостійка генерація.
        raw_token = token if token is not None else os.getenv("JARVIS_BRIDGE_TOKEN")
        self.token = (raw_token or "").strip() or secrets.token_urlsafe(16)

        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._buffer = ""
        self._log: list[str] = []
        self._status = "онлайн"

        # Захист від брутфорсу: ip -> список часів невдалих спроб.
        self._auth_failures: Dict[str, list[float]] = {}
        self._auth_blocked_until: Dict[str, float] = {}

    # ------------------------------------------------------------------ #
    # Життєвий цикл
    # ------------------------------------------------------------------ #

    @property
    def url(self) -> str:
        """Локальна адреса містка (для HUD-логу)."""
        return f"http://127.0.0.1:{self.port}/"

    @property
    def lan_url(self) -> str:
        """Адреса для телефона в локальній мережі (за першою не-loopback IP)."""
        return f"http://{self._lan_ip()}:{self.port}/"

    def get_connection_url(self) -> str:
        """Посилання для підключення з токеном (готове до QR/копіювання)."""
        host = self._lan_ip()
        return f"http://{host}:{self.port}/?token={urllib.parse.quote(self.token, safe='')}"

    # ------------------------------------------------------------------ #
    # Автентифікація та захист від брутфорсу
    # ------------------------------------------------------------------ #

    def check_token(self, provided: str) -> bool:
        """Порівнює наданий токен із серверним (constant-time)."""
        candidate = (provided or "").strip()
        if not candidate:
            return False
        try:
            return hmac.compare_digest(
                candidate.encode("utf-8"), self.token.encode("utf-8")
            )
        except Exception:
            return False

    def auth_failure(self, ip: str) -> None:
        """Реєструє невдалу спробу; після MAX_AUTH_FAILURES блокує IP."""
        now = time.time()
        with self._lock:
            attempts = self._auth_failures.setdefault(ip, [])
            attempts.append(now)
            del attempts[:-MAX_AUTH_FAILURES]
            if len(attempts) >= MAX_AUTH_FAILURES:
                self._auth_blocked_until[ip] = now + AUTH_BLOCK_SECONDS

    def auth_reset(self, ip: str) -> None:
        """Успішна автентифікація скидає лічильник невдалих спроб."""
        with self._lock:
            self._auth_failures.pop(ip, None)
            self._auth_blocked_until.pop(ip, None)

    def auth_block_remaining(self, ip: str) -> int:
        """Скільки секунд залишилось блокування IP (0 — не заблокований)."""
        now = time.time()
        with self._lock:
            until = self._auth_blocked_until.get(ip, 0.0)
            if until <= now:
                self._auth_blocked_until.pop(ip, None)
                self._auth_failures.pop(ip, None)
                return 0
            return int(until - now)

    def notify_security(self, message: str) -> None:
        """Пише попередження про безпеку в HUD (і в журнал PWA)."""
        try:
            self.push_log(message)
        except Exception:
            pass
        if self.on_security is not None:
            try:
                self.on_security(message)
            except Exception:
                pass

    def _lan_ip(self) -> str:
        """Перший не-loopback IPv4 цього комп'ютера (best effort)."""
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
            finally:
                s.close()
            return ip or "127.0.0.1"
        except Exception:
            return "127.0.0.1"

    def start(self) -> bool:
        """Піднімає сервер у фоновому потоці. Повертає True, якщо сервер живий."""
        with self._lock:
            if self._server is not None:
                return True
            handler = type("_BoundHandler", (_Handler,), {"bridge": self})
            try:
                server = ThreadingHTTPServer((self.host, self.port), handler)
            except OSError:
                # Порт зайнятий — пробуємо наступний вільний.
                for candidate in range(self.port + 1, self.port + 12):
                    try:
                        server = ThreadingHTTPServer((self.host, candidate), handler)
                        self.port = candidate
                        break
                    except OSError:
                        continue
                else:
                    return False
            server.daemon_threads = True
            self._server = server
            self._thread = threading.Thread(
                target=server.serve_forever, name="jarvis-mobile-bridge", daemon=True
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 3.0) -> None:
        """Зупиняє сервер."""
        with self._lock:
            server = self._server
            self._server = None
        if server is None:
            return
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    @property
    def is_running(self) -> bool:
        return self._server is not None

    # ------------------------------------------------------------------ #
    # Стан для PWA
    # ------------------------------------------------------------------ #

    def state(self, since: int = 0) -> Dict[str, Any]:
        """Стан містка для періодичного опитування зі сторони PWA.

        Args:
            since: Номер останнього прочитаного рядка журналу (курсор).
        """
        with self._lock:
            try:
                cursor = max(0, int(since))
            except (TypeError, ValueError):
                cursor = 0
            fresh = self._log[cursor:][-40:]
            return {
                "ok": True,
                "status": self._status,
                "buffer": self._buffer,
                "log": fresh,
                "cursor": len(self._log),
            }

    def set_status(self, text: str) -> None:
        """Оновлює статус, який бачить телефон."""
        with self._lock:
            self._status = str(text or "")[:120]

    def push_log(self, text: str) -> None:
        """Додає рядок у журнал, видимий на телефоні."""
        with self._lock:
            self._log.append(str(text or "")[:300])
            del self._log[:-60]

    def get_buffer(self) -> str:
        """Поточний вміст спільного буфера."""
        with self._lock:
            return self._buffer

    def set_buffer(self, text: str) -> None:
        """Записує спільний буфер і повідомляє про це агента."""
        with self._lock:
            self._buffer = str(text or "")
        if self.on_buffer is not None:
            try:
                self.on_buffer(self._buffer)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # Прийом команд
    # ------------------------------------------------------------------ #

    def submit_text(self, text: str) -> tuple[bool, str]:
        """Передає текстову команду агенту."""
        if self.on_text is None:
            return False, "Агент недоступний"
        try:
            self.on_text(text)
        except Exception as exc:
            return False, str(exc)
        return True, ""

    def submit_voice(self, data: bytes) -> tuple[bool, str]:
        """Передає голосову команду агенту (байти аудіо)."""
        if self.on_voice is None:
            return False, "Голосовий ввід недоступний"
        try:
            self.on_voice(data)
        except Exception as exc:
            return False, str(exc)
        return True, ""

    def submit_image(self, data: bytes) -> tuple[bool, str]:
        """Передає знімок з камери агенту."""
        if self.on_image is None:
            return False, "Камера недоступна"
        try:
            self.on_image(data)
        except Exception as exc:
            return False, str(exc)
        return True, ""

    def control(self, name: str, arg: str) -> tuple[bool, str, str]:
        """Виконує команду пульта (назва дії + аргумент).

        Returns:
            (успіх, помилка, повідомлення для користувача)
        """
        name = (name or "").strip()
        if not name:
            return False, "Порожня команда пульта", ""
        if self.on_control is None:
            return False, "Пульт недоступний", ""
        try:
            result = self.on_control(name, arg)
        except Exception as exc:
            return False, str(exc), ""
        if isinstance(result, dict):
            ok = bool(result.get("ok", result.get("status") == "ok"))
            err = str(result.get("error") or "")
            msg = str(result.get("message") or "")
            return ok, err, msg
        return True, "", ""
