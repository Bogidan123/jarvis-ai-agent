"""Аудіо-двигун J.A.R.V.I.S.: мікрофон, VAD, запис аудіо та озвучення (TTS).

Винесено з windows_agent.py — увесь звук живе в одному модулі:

    VoiceListener   — фонове прослуховування мікрофона з VAD (детектором голосу);
    ManualRecorder  — ручний запис кнопкою «ЗАПИС»;
    speak()         — озвучення відповіді (edge-tts або ElevenLabs);
    stop_speaking() — миттєво обриває мову;
    release_speech()— обриває мову і гарантовано розблоковує мікрофон;
    chunks_to_wav() / optimize_audio() — підготовка аудіо для моделі.

Головна гарантія: після будь-якої фрази мікрофон НЕ лишається заблокованим.
Стан «притихнення» тримається лише поки реально грає озвучення, лічильник
зависань і watchdog повертають мікрофон у фонове прослуховування, а
VoiceListener у finally-блоці завжди скидає стан VAD.

Публічні зворотні зв'язки (налаштовуються з HUD):
    set_logger(fn)            — fn(tag, message)
    set_status_callback(fn)   — fn(state, text)
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import os
import queue
import re
import tempfile
import threading
import time
import urllib.request
import wave
from collections import deque
from typing import Any, Callable

import edge_tts
import numpy as np
import sounddevice as sd
from dotenv import load_dotenv

load_dotenv()


# ==========================================
# НАЛАШТУВАННЯ
# ==========================================

SAMPLE_RATE = 16000
VAD_THRESHOLD = float(os.getenv("VAD_THRESHOLD", "450"))  # вище = менше хибних спрацювань на шуми
MIN_SPEECH_SEC = float(os.getenv("JARVIS_MIN_SPEECH", "0.45"))  # мінімум голоса, щоб вважати це зверненням
AUDIO_SEND_SR = int(os.getenv("JARVIS_AUDIO_SR", "16000"))  # частота аудіо для моделі (16 кГц = точніше розпізнавання імені)
SILENCE_HANGOVER_SEC = float(os.getenv("JARVIS_HANGOVER", "0.8"))  # тиша, що завершує фразу
NOISE_GAIN = float(os.getenv("JARVIS_NOISE_GAIN", "1.8"))  # у скільки разів вище порогу вважаємо фоновий шум
PRE_ROLL_SEC = float(os.getenv("JARVIS_PRE_ROLL", "0.4"))  # скільки секунд «до фрази» тримаємо у буфері
ECHO_TAIL_SEC = float(os.getenv("JARVIS_ECHO_TAIL", "0.25"))  # хвіст голосу агента, який ще лунає в кімнаті
DEFERRED_LIMIT = 5  # скільки команд чекає в черзі, поки агент зайнятий
BLOCK_SIZE = 800  # розмір блоку мікрофона (16 кГц)

TTS_VOICE = os.getenv("JARVIS_VOICE", "uk-UA-OstapNeural")
TTS_RATE = os.getenv("JARVIS_RATE", "+8%")
TTS_PITCH = os.getenv("JARVIS_PITCH", "+0Hz")
TTS_STUCK_TIMEOUT = float(os.getenv("JARVIS_TTS_TIMEOUT", "90"))  # секунд, після яких зависле озвучення обриваємо
TTS_SYNTH_TIMEOUT = float(os.getenv("JARVIS_TTS_SYNTH_TIMEOUT", "20"))  # межа синтезу одного речення
MUTE_TAIL_SEC = float(os.getenv("JARVIS_MUTE_TAIL", "1.2"))  # пауза перед розблокуванням мікрофона після голосу
# --- Перебивання (barge-in) ---
# Коли агент говорить, мікрофон притихнений. Але якщо користувач починає
# говорити ПОВЕРХ нашого голосу — треба миттєво зупинити озвучення.
BARGE_IN_ENABLED = os.getenv("JARVIS_BARGE_IN", "1") != "0"
BARGE_IN_RMS = float(os.getenv("JARVIS_BARGE_IN_RMS", "1800"))  # рівень гучності, що вважається мовою поверх голосу агента
BARGE_IN_MIN_SEC = float(os.getenv("JARVIS_BARGE_IN_SEC", "1.0"))  # скільки секунд має говорити користувач, щоб перебити
BARGE_IN_COOLDOWN_SEC = float(os.getenv("JARVIS_BARGE_IN_COOLDOWN", "3"))  # пауза між спробами перебивання
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "").strip()
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "pNInz6obpgDQGcFmaJgB").strip()


# ==========================================
# ЛОГ ТА СТАТУС (callbacks у HUD)
# ==========================================

_log_cb: Callable[[str, str], None] | None = None
_status_cb: Callable[[str, str], None] | None = None


def set_logger(fn: Callable[[str, str], None] | None) -> None:
    """Підключає логгер (tag, message) — зазвичай _log з windows_agent."""
    global _log_cb
    _log_cb = fn


def set_status_callback(fn: Callable[[str, str], None] | None) -> None:
    """Підключає оновлення статусу (state, text)."""
    global _status_cb
    _status_cb = fn


def _log(tag: str, message: str) -> None:
    if _log_cb is None:
        return
    try:
        _log_cb(tag, message)
    except Exception:
        pass


def _set_status(state: str, text: str) -> None:
    if _status_cb is None:
        return
    try:
        _status_cb(state, text)
    except Exception:
        pass


# ==========================================
# ПІДГОТОВКА АУДІО ДЛЯ МОДЕЛІ
# ==========================================

def chunks_to_wav(chunks: list[np.ndarray]) -> bytes:
    """Склеює блоки мікрофона в WAV-байти (моно, 16 кГц, 16 біт)."""
    audio_data = np.concatenate(chunks, axis=0)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio_data.tobytes())
    return buf.getvalue()


def optimize_audio(wav_bytes: bytes) -> bytes:
    """Стискає аудіо перед відправкою: обрізає тишу й знижує частоту дискретизації.

    Модель витрачає в рази більше часу на довге аудіо, тому коротший,
    чистіший запис означає помітно швидшу відповідь.
    """
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                return wav_bytes
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        samples = np.frombuffer(frames, dtype=np.int16)
        if samples.size == 0:
            return wav_bytes

        # Обрізаємо тишу з країв (залишаємо 100 мс запасу).
        envelope = np.abs(samples.astype(np.float32))
        peak = float(envelope.max()) if envelope.size else 0.0
        if peak > 0:
            threshold = max(peak * 0.02, 120.0)
            loud = np.flatnonzero(envelope > threshold)
            if loud.size:
                pad = int(rate * 0.1)
                start = max(0, int(loud[0]) - pad)
                end = min(samples.size, int(loud[-1]) + pad)
                samples = samples[start:end]

        # Нормалізація гучності: тихий запис модель розуміє як шум.
        # Витягуємо гучність до комфортного рівня, обмежуючи підсилення.
        peak = float(np.abs(samples.astype(np.float32)).max()) if samples.size else 0.0
        if 0 < peak < 12000:
            gain = min(8.0, 12000.0 / max(peak, 1.0))
            samples = (samples.astype(np.float32) * gain).clip(-32768, 32767).astype(np.int16)

        # Ресемплювання (просте усереднення) до AUDIO_SEND_SR.
        if AUDIO_SEND_SR and rate > AUDIO_SEND_SR:
            factor = max(1, rate // AUDIO_SEND_SR)
            usable = (samples.size // factor) * factor
            if usable:
                samples = samples[:usable].reshape(-1, factor).mean(axis=1).astype(np.int16)
                rate = rate // factor

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(samples.tobytes())
        return buf.getvalue()
    except Exception:
        return wav_bytes


# ==========================================
# ОЗВУЧЕННЯ (TTS): синтез + відтворення
# ==========================================

_speech_q: "queue.Queue[tuple[int, str]]" = queue.Queue()
_play_q: "queue.Queue[tuple[int, str]]" = queue.Queue()
_speech_gen = 0
_pending = 0  # скільки речень ще в обіцянці (синтез/відтворення)
_pending_started_at = 0.0
_mute_tail_until = 0.0  # до цього моменту мікрофон лишається притихненим (хвіст ехі)
_pending_lock = threading.Lock()
_tts_threads_started = False
_tts_watchdog_started = False
_tts_start_lock = threading.Lock()

# Прапорці «агент говорить» — для зовнішнього коду (HUD, діагностика).
is_speaking = threading.Event()


def _pending_add(n: int) -> None:
    global _pending, _pending_started_at, _mute_tail_until
    with _pending_lock:
        _pending += n
        _pending_started_at = time.time()
        _mute_tail_until = 0.0
        is_speaking.set()


def _pending_done(gen: int) -> None:
    """Одне речення завершилося (або було відкинуте).

    Коли останнє речення договорено — ставимо «хвіст» на MUTE_TAIL_SEC,
    щоб агент не почув самого себе в кінці фрази.
    """
    global _pending, _pending_started_at, _mute_tail_until
    with _pending_lock:
        # Скасовані речення не повинні зменшувати лічильник нової фрази.
        if gen != _speech_gen or _pending <= 0:
            return
        _pending -= 1
        if _pending == 0:
            _pending_started_at = 0.0
            _mute_tail_until = time.time() + MUTE_TAIL_SEC
        else:
            _pending_started_at = time.time()  # є прогрес: відлік зависання заново


def mic_should_be_muted() -> bool:
    """Чи треба притихнити мікрофон прямо зараз.

    Гарантія: якщо озвучення фактично завершилось (лічильник 0, хвіст минув) —
    прапорець знімається і мікрофон повертається у фонове прослуховування.
    Навіть якщо прапорець «залип» через збій, ця функція його вилічить.
    """
    with _pending_lock:
        pending = _pending
        tail_left = _mute_tail_until - time.time()
    if pending > 0 or tail_left > 0:
        is_speaking.set()
        return True
    is_speaking.clear()
    return False


def _remove_file(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


def _play_mp3_windows(mp3_path: str, gen: int) -> None:
    """Програє MP3 через Windows MCI (winmm.dll) і обриває, якщо мову скасовано.

    MCI-пристрій належить потоку, який його відкрив, тому stop/close
    виконуються тут, а не з потоку, що викликав stop_speaking().
    """
    winmm = ctypes.windll.winmm
    alias = f"jarvis_tts_{time.time_ns()}"
    rc = winmm.mciSendStringW(f'open "{mp3_path}" type mpegvideo alias {alias}', None, 0, None)
    if rc != 0:
        raise RuntimeError(f"MCI open failed: {rc}")
    try:
        rc = winmm.mciSendStringW(f"play {alias}", None, 0, None)
        if rc != 0:
            raise RuntimeError(f"MCI play failed: {rc}")
        mode = ctypes.create_unicode_buffer(32)
        while gen == _speech_gen:
            winmm.mciSendStringW(f"status {alias} mode", mode, len(mode), None)
            if mode.value != "playing":
                break
            time.sleep(0.05)
    finally:
        winmm.mciSendStringW(f"stop {alias}", None, 0, None)
        winmm.mciSendStringW(f"close {alias}", None, 0, None)


def _synth_elevenlabs(text: str, out_path: str) -> None:
    """Синтезує голос через ElevenLabs API (якщо вказано ELEVENLABS_API_KEY)."""
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
    payload = json.dumps({
        "text": text,
        "model_id": "eleven_flash_v2_5",
        "voice_settings": {"stability": 0.45, "similarity_boost": 0.78},
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "xi-api-key": ELEVENLABS_API_KEY,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp, open(out_path, "wb") as f:
        f.write(resp.read())


async def _edge_synth(text: str, out_path: str) -> None:
    communicate = edge_tts.Communicate(text, TTS_VOICE, rate=TTS_RATE, pitch=TTS_PITCH)
    await communicate.save(out_path)


def _synth_worker() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    while True:
        gen, text = _speech_q.get()
        if gen != _speech_gen:
            # Речення скасовано (покликання stop) — звільняємо лічильник.
            continue
        path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
                path = tmp.name
            if ELEVENLABS_API_KEY:
                _synth_elevenlabs(text, path)
            else:
                # Межа часу: завислий синтез не має назавжди тримати мікрофон заблокованим.
                loop.run_until_complete(
                    asyncio.wait_for(_edge_synth(text, path), timeout=TTS_SYNTH_TIMEOUT)
                )
            _play_q.put((gen, path))
        except Exception as exc:
            _log("СИСТЕМА", f"Помилка озвучення: {exc}")
            _remove_file(path)
            _pending_done(gen)


def _play_worker() -> None:
    while True:
        gen, path = _play_q.get()
        try:
            if gen == _speech_gen:
                _play_mp3_windows(path, gen)
        except Exception as exc:
            _log("СИСТЕМА", f"Помилка відтворення: {exc}")
        finally:
            _remove_file(path)
            _pending_done(gen)


def _tts_watchdog() -> None:
    """Страхує від завислого синтезу: голос завис — відпускаємо мікрофон."""
    global _pending, _pending_started_at, _mute_tail_until
    while True:
        time.sleep(5)
        try:
            stuck = False
            with _pending_lock:
                if (
                    _pending > 0
                    and _pending_started_at > 0
                    and (time.time() - _pending_started_at) > TTS_STUCK_TIMEOUT
                ):
                    stuck = True
                    _pending = 0
                    _pending_started_at = 0.0
                    _mute_tail_until = 0.0
            if stuck:
                is_speaking.clear()
                _log("СИСТЕМА", "Голос завис — повертаю мікрофон у режим слухання.")
                stop_speaking()
        except Exception:
            pass


def _ensure_tts_threads() -> None:
    global _tts_threads_started, _tts_watchdog_started
    with _tts_start_lock:
        if _tts_threads_started:
            return
        threading.Thread(target=_synth_worker, daemon=True).start()
        threading.Thread(target=_play_worker, daemon=True).start()
        if not _tts_watchdog_started:
            _tts_watchdog_started = True
            threading.Thread(target=_tts_watchdog, daemon=True).start()
        _tts_threads_started = True


def _drain_queues() -> None:
    """Очищає черги синтезу/відтворення (викликається при обриві мови)."""
    while True:
        try:
            _speech_q.get_nowait()
        except queue.Empty:
            break
    while True:
        try:
            _gen, path = _play_q.get_nowait()
        except queue.Empty:
            break
        _remove_file(path)


def stop_speaking() -> None:
    """Миттєво обриває поточну мову, чистить чергу і розблоковує мікрофон."""
    global _speech_gen, _pending, _pending_started_at, _mute_tail_until
    _speech_gen += 1  # потік відтворення побачить це і зупинить звук
    _drain_queues()
    with _pending_lock:
        _pending = 0
        _pending_started_at = 0.0
        _mute_tail_until = 0.0
    is_speaking.clear()


def release_speech() -> None:
    """Обриває озвучення та гарантовано розблоковує мікрофон.

    Без цього лічильник озвучення може «залишитись» на >0, прапорці
    притихнення не скидаються — і VAD-цикл перестає слухати мікрофон
    назавжди (агент не приймає наступну фразу).
    """
    stop_speaking()


def _split_sentences(text: str) -> list[str]:
    raw = re.split(r"(?<=[.!?…])\s+", text)
    out: list[str] = []
    carry = ""
    for piece in raw:
        piece = f"{carry} {piece}".strip() if carry else piece.strip()
        carry = ""
        if not piece:
            continue
        if len(piece) < 25:
            carry = piece
            continue
        out.append(piece)
    if carry:
        if out:
            out[-1] += " " + carry
        else:
            out.append(carry)
    return out


def speak(text: str) -> None:
    """Озвучує текст по реченнях (ElevenLabs, якщо є ключ, інакше edge-tts)."""
    clean = text.replace("*", "").replace("`", "").replace("#", "").replace("\n", " ").strip()
    if not clean or "[IGNORE]" in clean:
        return

    _ensure_tts_threads()
    for sentence in _split_sentences(clean):
        _pending_add(1)
        _speech_q.put((_speech_gen, sentence))


# ==========================================
# ФОНОВЕ ПРОСЛУХОВУВАННЯ (VAD)
# ==========================================

class VoiceListener:
    """Постійне прослуховування мікрофона з детектором голосу.

    Що враховано:
    - поріг адаптивний до фонового шуму, тож вентилятор/музика не ловляться;
    - «хвіст тиші» довший, тож команда не обривається на паузі посередині фрази;
    - поки агент говорить — мікрофон притихнений (щоб не чути сам себе);
    - поки агент думає — голос користувача не губиться, команда йде в чергу.

    Гарантії:
    - після будь-якої фрази стан повертається у фонове прослуховування;
    - помилки мікрофона не ламають цикл — він перепідключається сам;
    - мікрофон розблоковується, навіть якщо озвучення обрилося або зависло.
    """

    def __init__(
        self,
        *,
        should_listen: Callable[[], bool],
        is_busy: Callable[[], bool],
        submit: Callable[[bytes], None],
        is_manual_recording: Callable[[], bool] | None = None,
        get_state: Callable[[], str] | None = None,
        on_level: Callable[[float], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_barge_in: Callable[[], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._should_listen = should_listen
        self._is_busy = is_busy
        self._submit = submit
        self._is_manual_recording = is_manual_recording or (lambda: False)
        self._get_state = get_state or (lambda: "")
        self._on_level = on_level or (lambda _v: None)
        self._on_error = on_error
        self._on_barge_in = on_barge_in
        self._stop_event = stop_event or threading.Event()
        self._thread: threading.Thread | None = None
        self._deferred: list[bytes] = []
        self._block_sec = BLOCK_SIZE / SAMPLE_RATE

    # ---------- Керування ----------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ---------- Головний цикл ----------

    def _run(self) -> None:
        """Зовнішній цикл: перепідключає мікрофон, якщо він відвалився."""
        delay = 0.5
        while not self._stop_event.is_set():
            try:
                self._listen_session()
                delay = 0.5
            except Exception as exc:
                _log("СИСТЕМА", f"Мікрофон недоступний ({exc}). Перепідключаюсь через {delay:.1f} с.")
                self._on_level(0.0)
                if self._on_error is not None:
                    try:
                        self._on_error(exc)
                    except Exception:
                        pass
                if self._stop_event.wait(delay):
                    break
                delay = min(delay * 2, 5.0)

    def _listen_session(self) -> None:
        """Один сеанс прослуховування: читає блоки мікрофона і витягує команду."""
        block_size = BLOCK_SIZE
        block_sec = self._block_sec
        hang_blocks = max(1, int(SILENCE_HANGOVER_SEC / block_sec))

        pre_roll: deque[np.ndarray] = deque(maxlen=max(2, int(PRE_ROLL_SEC / block_sec)))
        recording: list[np.ndarray] = []
        in_speech = False
        silence_blocks = 0
        noise = float(VAD_THRESHOLD)
        echo_tail_until = 0.0
        was_muted = False
        muted_since = 0.0
        barge_blocks = 0
        barge_started = 0.0
        barge_last = 0.0

        try:
            with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=block_size) as stream:
                while not self._stop_event.is_set():
                    data, _ = stream.read(block_size)
                    rms = float(np.sqrt(np.mean(data.astype(np.float32) ** 2)))
                    self._on_level(min(rms / 3000.0, 1.0))

                    # --- Агент говорить: не слухаємо (інакше почуємо себе) ---
                    muted = mic_should_be_muted()
                    if muted:
                        if not was_muted:
                            muted_since = time.time()
                            barge_blocks = 0
                            barge_started = 0.0
                        was_muted = True
                        in_speech = False
                        recording.clear()
                        pre_roll.clear()
                        silence_blocks = 0
                        self._on_level(0.0)
                        # --- ПЕРЕБИВАННЯ (barge-in) ---
                        # Користувач заговорив поверх нашого голосу: якщо рівень
                        # стабільно вищий за поріг і тримається BARGE_IN_MIN_SEC —
                        # миттєво обриваємо озвучення і відпускаємо мікрофон.
                        if (
                            BARGE_IN_ENABLED
                            and self._on_barge_in is not None
                            and rms >= BARGE_IN_RMS
                            and time.time() - barge_last >= BARGE_IN_COOLDOWN_SEC
                        ):
                            if barge_started <= 0:
                                barge_started = time.time()
                                barge_blocks = 0
                            barge_blocks += 1
                            if time.time() - barge_started >= BARGE_IN_MIN_SEC:
                                barge_started = 0.0
                                barge_blocks = 0
                                barge_last = time.time()
                                _log("СИСТЕМА", "🎙 Перебивання: користувач заговорив — озвучення зупинено.")
                                try:
                                    self._on_barge_in()
                                except Exception:
                                    pass
                                release_speech()
                                continue
                        else:
                            barge_started = 0.0
                            barge_blocks = 0
                        continue

                    if was_muted:
                        # Голос агента щойно затих — коротко пропускаємо хвіст ехі
                        # і починаємо слухати чисто, щоб не вплутати його у фразу.
                        was_muted = False
                        barge_started = 0.0
                        barge_blocks = 0
                        echo_tail_until = time.time() + ECHO_TAIL_SEC
                        pre_roll.clear()
                        if muted_since and (time.time() - muted_since) > TTS_STUCK_TIMEOUT:
                            # Голос завис надовго — відпускаємо мікрофон примусово.
                            release_speech()

                    if not self._should_listen() or self._is_manual_recording():
                        in_speech = False
                        recording.clear()
                        pre_roll.clear()
                        silence_blocks = 0
                        self._on_level(0.0)
                        continue

                    if time.time() < echo_tail_until:
                        # Хвіст ехі — блоки пропускаємо, але VAD лишається живим.
                        pre_roll.clear()
                        continue

                    busy = self._is_busy()
                    if not busy and self._deferred:
                        # Агент звільнився — виконуємо відкладені команди в порядку надходження.
                        for wav in self._deferred:
                            self._submit(wav)
                        self._deferred.clear()

                    # Фоновий шум визначаємо лише коли мовлення немає.
                    if not in_speech:
                        noise = noise * 0.97 + rms * 0.03
                    threshold = max(float(VAD_THRESHOLD), noise * NOISE_GAIN)

                    if rms > threshold:
                        if not in_speech:
                            in_speech = True
                            recording = list(pre_roll)
                            if not busy:
                                _set_status("listening", "ЧУЮ МОВУ...")
                        recording.append(data.copy())
                        silence_blocks = 0
                    elif in_speech:
                        recording.append(data.copy())
                        silence_blocks += 1
                        if silence_blocks >= hang_blocks:
                            in_speech = False
                            segment = recording
                            recording = []
                            pre_roll.clear()
                            silence_blocks = 0
                            self._handle_segment(segment, busy)
                    else:
                        pre_roll.append(data.copy())
        finally:
            # Гарантований скид стану VAD: наступний сеанс починається чисто.
            in_speech = False
            recording.clear()
            pre_roll.clear()
            silence_blocks = 0
            self._on_level(0.0)

    # ---------- Обробка фрази ----------

    def _handle_segment(self, segment: list[np.ndarray], busy: bool) -> None:
        """Віддає розпізнану фразу в чергу задач і повертає фонове прослуховування."""
        speech_sec = len(segment) * self._block_sec
        if speech_sec < MIN_SPEECH_SEC:
            # Це не звернення (короткий звук) — повертаємось у фонове прослуховування.
            self._restore_listening()
            return

        wav_bytes = chunks_to_wav(segment)
        if busy:
            # Агент зайнятий — зберігаємо команду і виконаємо після.
            if len(self._deferred) < DEFERRED_LIMIT:
                self._deferred.append(wav_bytes)
            self._restore_listening()
            return

        try:
            self._submit(wav_bytes)
        except Exception as exc:
            _log("СИСТЕМА", f"Не вдалося передати команду в роботу: {exc}")
        self._restore_listening()

    def _restore_listening(self) -> None:
        """Повертає стан «слухаю», якщо це ми показували (не перебиває «думаю»)."""
        if self._get_state() != "listening":
            return
        if self._should_listen():
            _set_status("idle", "СЛУХАЮ АВТОНОМНО")
        else:
            _set_status("idle", "АВТОНОМНИЙ РЕЖИМ ВИМКНЕНО")


# ==========================================
# РУЧНИЙ ЗАПИС (кнопка «ЗАПИС»)
# ==========================================

class ManualRecorder:
    """Запис мікрофона за натисканням кнопки (без VAD)."""

    def __init__(self, *, on_level: Callable[[float], None] | None = None) -> None:
        self._chunks: list[np.ndarray] = []
        self._stream: sd.InputStream | None = None
        self._on_level = on_level or (lambda _v: None)
        self.recording = False

    def start(self) -> None:
        if self.recording:
            return
        self._chunks = []
        self.recording = True

        def callback(indata: np.ndarray, _frames: int, _time_info: Any, _status: Any) -> None:
            if self.recording:
                self._chunks.append(indata.copy())
                rms = float(np.sqrt(np.mean(indata.astype(np.float32) ** 2)))
                self._on_level(min(rms / 3000.0, 1.0))

        try:
            self._stream = sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="int16",
                callback=callback,
            )
            self._stream.start()
        except Exception:
            self.recording = False
            self._stream = None
            raise

    def stop(self) -> bytes | None:
        """Зупиняє запис і повертає WAV-байти (None, якщо нічого не записано)."""
        self.recording = False
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
                self._stream = None
        except Exception:
            pass
        if not self._chunks:
            return None
        return chunks_to_wav(self._chunks)
