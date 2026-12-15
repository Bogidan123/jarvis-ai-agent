"""Мозок J.A.R.V.I.S.: Gemini API, системний промпт, історія діалогу та довготривала пам'ять.

Винесено з windows_agent.py. Модуль не залежить від Tkinter/HUD — усі зовнішні
ефекти передаються через зворотні зв'язки (callbacks):

    set_logger(fn)            — fn(tag, message)          лог у HUD
    set_status_callback(fn)   — fn(state, text)           статус у HUD

Ключові гарантії модуля:

1. Надійне скидання статусу: кожен виклик Gemini обгорнутий у жорсткий
   таймаут (10 с) і виконується в окремому потоці. Блок try...except...finally
   гарантовано повертає стан «АНАЛІЗУЮ...» у режим очікування, навіть якщо
   модель не відповіла, впала з помилкою або зависла намертво.

2. Виконання дій: замість нестабільного передавання функцій у tools модель
   повертає ЧИСТИЙ JSON у вигляді {"action": "...", "params": {...}, "reply": "..."}.
   Такий JSON парситься (з захистом від markdown-обгорток ```json), а агент
   реально викликає системні дії — навіть у режимі «БЕЗ ПІДТВ.».
"""

from __future__ import annotations

import datetime
import inspect
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from dotenv import load_dotenv
from google import genai
from google.genai import types

import google_services
import memory_engine
import model_router

load_dotenv()
google_services.reload_env()


# ==========================================
# НАЛАШТУВАННЯ
# ==========================================

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
ADDRESS = os.getenv("JARVIS_ADDRESS", "сер")  # як Джарвіс звертається до вас

MAX_HISTORY_MESSAGES = 24  # скільки повідомлень тримаємо в live-історії
RESTORE_HISTORY_MESSAGES = 10  # скільки повідомлень відновлюємо з минулих розмов при старті
MAX_SAVED_TURNS = int(os.getenv("JARVIS_HISTORY_TURNS", "24"))  # скільки ходів у JSON
MAX_STEPS = int(os.getenv("JARVIS_MAX_STEPS", "24"))  # максимум кроків дій у одній задачі
# Роздуми вимкнено повністю: без thinking_config/thinking_level модель
# відповідає миттєво (1–2 с) без «розмірковування».
# Таймаути жорсткі: агент НІКОЛИ не має довго висити у стані «АНАЛІЗУЮ...».
# Значення зафіксовані (10/10/18): швидка відповідь важливіша за «чекати на
# модель хвилину» — агент краще скаже «не встиг» і повторить.
API_TIMEOUT = float(os.getenv("JARVIS_API_TIMEOUT", "10"))  # жорсткий таймаут HTTP-запиту (сек)
API_CALL_TIMEOUT = float(os.getenv("JARVIS_API_CALL_TIMEOUT", "10"))  # жорсткий таймаут генерації (сек)
# Бюджет на ВЕСЬ ланцюг моделей (Gemini -> OmniRoute -> NVIDIA NIM -> Ollama).
# Має бути менше за TURN_TIMEOUT, щоб хід не обривався.
FALLBACK_CALL_TIMEOUT = float(os.getenv("JARVIS_FALLBACK_TIMEOUT", "10"))
TURN_TIMEOUT = float(os.getenv("JARVIS_TURN_TIMEOUT", "18"))  # межа на весь хід (сек)

# --- Багатопотоковість ---
# Інструменти, які можна виконати одночасно (не змінюють стан системи й не б'ють по екрану).
PARALLEL_SAFE_TOOLS = {
    "list_windows",
    # Читання стану — безпечно виконувати одночасно з іншими перевірками.
    # Перед open_app/open_in_default_browser воно все одно спрацьовує першим
    # (паралельні дії завершуються до послідовних).
    "find_existing_target",
    "system_status",
    "list_directory",
    "find_files",
    "read_text_file",
    "list_memory",
    "self_read_code",
    "browser_get_text",
    "wait",
    # --- нові інструменти (порт з OpenUltron) ---
    "gmail_check",
    "calendar_events",
    "list_reminders",
    "startup_apps",
    "app_usage",
    "get_weather",
    "get_open_tabs",
    "list_custom_skills",
    "list_devices",
}
MAX_PARALLEL_WORKERS = 4

# --- Фонові команди ---
# Ці дії виконуються в пулі TaskManager і не блокують хід.
# Після них мозок одразу повертає коротке підтвердження — без ще одного
# запиту до моделі («що вдалося?»), щоб відповідь була миттєвою.
BACKGROUND_ACTIONS = {"run_in_background", "list_active_tasks", "cancel_task"}

# --- Саморозвиток ---
AUTO_IMPROVE_TURNS = int(os.getenv("JARVIS_AUTO_IMPROVE_TURNS", "8"))  # після скількох ходів — перевірка себе
AUTO_IMPROVE_COOLDOWN = float(os.getenv("JARVIS_AUTO_IMPROVE_COOLDOWN", "900"))  # пауза між перевірками (сек)
AUTO_IMPROVE_MAX_STEPS = 4  # скільки кроків «думки» може зробити авто-прохід

# --- Консолідація пам'яті ---
# Раз на N реплік — фоновий прохід «стиснути пам'ять і вивести правила».
# Квоту Gemini він не їсть: виконується через швидкий фолбек (OmniRoute/Ollama).
CONSOLIDATE_EVERY = int(os.getenv("JARVIS_CONSOLIDATE_EVERY", "6"))
CONSOLIDATE_TIMEOUT = float(os.getenv("JARVIS_CONSOLIDATE_TIMEOUT", "30"))

# --- Автовитяг фактів ---
# Фоновий витяг фактів — це ще один запит до тієї самої моделі. Без паузи він
# конкурує з основним ходом за спільну квоту й добиває її (429 RESOURCE_EXHAUSTED).
AUTOMA_MIN_INTERVAL = float(os.getenv("JARVIS_AUTOMA_INTERVAL", "25"))  # сек між автовитягами
_autolearn_last = 0.0


# ==========================================
# ЛОГ ТА СТАТУС (зворотні зв'язки з HUD)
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
# СТАН САМОГО АГЕНТА (голос / мікрофон)
# ==========================================

_agent_state: dict[str, bool] = {"voice": True, "mic": True, "sleeping": False}
_state_dirty = False


def set_agent_state(
    voice: bool | None = None,
    mic: bool | None = None,
    sleeping: bool | None = None,
) -> None:
    """Оновлює стан власного голосу, мікрофона й сонного режиму.

    None означає «не змінювати» — так можна заглушити лише один із каналів.
    """
    global _state_dirty
    changed = False
    if voice is not None and bool(voice) != _agent_state["voice"]:
        _agent_state["voice"] = bool(voice)
        changed = True
    if mic is not None and bool(mic) != _agent_state["mic"]:
        _agent_state["mic"] = bool(mic)
        changed = True
    if sleeping is not None and bool(sleeping) != _agent_state["sleeping"]:
        _agent_state["sleeping"] = bool(sleeping)
        changed = True
    if changed:
        _state_dirty = True


def agent_state() -> dict[str, bool]:
    """Поточний стан голосу, мікрофона й сонного режиму агента."""
    return dict(_agent_state)


def _agent_state_block() -> str:
    """Блок про власний стан для системного промпту (лише коли стан змінено)."""
    voice_on = _agent_state["voice"]
    mic_on = _agent_state["mic"]
    sleeping = _agent_state.get("sleeping", False)
    if sleeping:
        return (
            "\n\nСТАН ТВОГО САМОГО АГЕНТА (дуже важливо):\n"
            "- СОН: ти спиш. HUD згорнуто, фонова активність на паузі. "
            "Ти маєш реагувати ЛИШЕ на тригер пробудження."
        )
    if voice_on and mic_on:
        return ""
    rows = [
        "- ГОЛОС: вимкнено — ти не озвучуєш відповідей (TTS заглушено)." if not voice_on else "- ГОЛОС: увімкнено.",
        "- МІКРОФОН: вимкнено — автономне прослуховування не працює, лишився лише текстовий ввід у HUD."
        if not mic_on else "- МІКРОФОН: увімкнено.",
    ]
    return "\n\nСТАН ТВОГО САМОГО АГЕНТА (дуже важливо):\n" + "\n".join(rows)


# ==========================================
# СОННИЙ РЕЖИМ (hooks до HUD) та тригери пробудження
# ==========================================

# Фрази, якими користувач будить Джарвіса, поки той спить.
WAKE_TRIGGERS = (
    "джарвіс прокинься",
    "джарвіс прокидайся",
    "прокидайся",
    "прокинутися",
    "підйом",
    "jarvis wake up",
    "wake up jarvis",
)

_sleep_enter_hook: Callable[..., Any] | None = None
_sleep_wake_hook: Callable[[], Any] | None = None


def set_sleep_hooks(
    enter: Callable[..., Any] | None = None,
    wake: Callable[[], Any] | None = None,
) -> None:
    """Підключає HUD-обробники сну (викликає windows_agent під час старту)."""
    global _sleep_enter_hook, _sleep_wake_hook
    _sleep_enter_hook = enter
    _sleep_wake_hook = wake


def enter_sleep_mode(minutes: int = 0) -> dict[str, Any]:
    """Переводить Джарвіса в сонний режим: HUD ховається, фонова активність на паузі.

    Використовуй на «йди спати», «сонний режим», «згорнись», «відпочинь».

    Args:
        minutes: На скільки хвилин заснути. 0 — нехай спить, доки розбудить голосом або кліком.
    """
    if _sleep_enter_hook is None:
        return {"status": "error", "error": "HUD не запущено."}
    try:
        result = _sleep_enter_hook(int(minutes or 0))
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    return result if isinstance(result, dict) else {"status": "ok"}


def wake_up() -> dict[str, Any]:
    """Будить Джарвіса: розгортає HUD і повертає активний режим."""
    if _sleep_wake_hook is None:
        return {"status": "error", "error": "HUD не запущено."}
    try:
        result = _sleep_wake_hook()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}
    return result if isinstance(result, dict) else {"status": "ok"}


# ==========================================
# ДОВГОТРИВАЛА ПАМ'ЯТЬ (файл jarvis_memory.json поруч зі скриптом)
# ==========================================

MEMORY_PATH = os.getenv(
    "JARVIS_MEMORY",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "jarvis_memory.json"),
)
_memory_lock = threading.Lock()
_memory_dirty = False

_SEED_FACTS = [
    "Користувача звати Богдан Яцковський, звертатися «сер».",
    "Богдан — студент 3-го курсу спеціальності «Кібербезпека» (ЛНУ ім. Івана Франка), живе у Львові.",
    "Основна мова спілкування — українська; відповідати українською.",
    "Пише код переважно на Python (також C++, TypeScript), працює у VS Code на ноутбуці Dell G15.",
    "Користувач любить компактні й конкретні відповіді, без води та довгих пояснень.",
    "Користувач цінує, коли асистент не просто описує дію, а реально виконує її до кінця.",
    "Улюблена тема розмов — кібербезпека, криптографія, ШАІ та автоматизація Windows.",
]

_SEED_PROFILE = {
    "ім'я": "Богдан Яцковський",
    "звернення": "сер",
    "місто": "Львів",
    "університет": "ЛНУ ім. Івана Франка, «Кібербезпека», 3 курс",
    "мова": "українська",
    "мови програмування": "Python, C++, TypeScript",
    "осередок": "VS Code на Dell G15 (Windows 11)",
    "спосіб спілкування": "коротко, українською, без списків і емодзі",
}


def _today() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _now_stamp() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def _load_memory() -> dict[str, Any]:
    """Читає пам'ять; якщо файлу немає або він пошкоджений — створює нову з початковими даними."""
    data: dict[str, Any] | None = None
    if os.path.exists(MEMORY_PATH):
        try:
            with open(MEMORY_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            try:
                os.replace(MEMORY_PATH, MEMORY_PATH + ".bak")
            except Exception:
                pass

    if data is None:
        # Початкові дані лише для нового файлу: забуте користувачем не повертається.
        data = {
            "facts": [{"text": t, "ts": _today()} for t in _SEED_FACTS],
            "profile": dict(_SEED_PROFILE),
            "notes": [],
        }

    data.setdefault("facts", [])
    data.setdefault("profile", {})
    data.setdefault("notes", [])
    data.setdefault("history", [])
    if not isinstance(data["facts"], list):
        data["facts"] = []
    if not isinstance(data["profile"], dict):
        data["profile"] = {}
    if not isinstance(data["notes"], list):
        data["notes"] = []
    if not isinstance(data["history"], list):
        data["history"] = []
    return data


def _save_memory(data: dict[str, Any]) -> None:
    tmp = MEMORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MEMORY_PATH)


def _memory_block() -> str:
    """Текстовий блок «що я знаю про користувача» для системної інструкції."""
    try:
        with _memory_lock:
            data = _load_memory()
            facts = [f.get("text", "") for f in data["facts"] if f.get("text")]
            profile = dict(data.get("profile") or {})
            notes = [n.get("text", "") for n in data["notes"] if n.get("text")]
    except Exception:
        return ""
    if not (facts or profile or notes):
        return ""

    chunks: list[str] = []
    if profile:
        rows = "\n".join(f"- {k}: {v}" for k, v in profile.items())
        chunks.append("Профіль користувача (структуровано):\n" + rows)

    if facts:
        lines: list[str] = []
        total = 0
        for text in reversed(facts):  # найсвіжіші мають пріоритет
            total += len(text)
            if total > 3500:
                break
            lines.append(f"- {text}")
        lines.reverse()
        chunks.append("Факти, які ти запам'ятав про користувача:\n" + "\n".join(lines))

    if notes:
        recent = notes[-8:]
        chunks.append("Останні нотатки з минулих розмов:\n" + "\n".join(f"- {n}" for n in recent))

    return "\n\nДОВГОТРИВАЛА ПАМ'ЯТЬ ПРО КОРИСТУВАЧА:\n" + "\n\n".join(chunks)


def _save_history_turn(user_text: str, reply_text: str) -> None:
    """Зберігає завершений хід діалогу у JSON-файл пам'яті (поруч із фактами)."""
    global _memory_dirty
    reply = (reply_text or "").strip()
    if not reply:
        return
    try:
        with _memory_lock:
            data = _load_memory()
            entries = data.setdefault("history", [])
            entries.append({
                "ts": _now_stamp(),
                "user": (user_text or "")[:1500],
                "reply": reply[:2000],
            })
            data["history"] = entries[-MAX_SAVED_TURNS:]
            _save_memory(data)
            _memory_dirty = True
    except Exception:
        pass


def _restore_history() -> list[types.Content]:
    """Відновлює контекст минулих розмов, щоб агент пам'ятав їх між запусками.

    Відновлюється не більше ніж RESTORE_HISTORY_MESSAGES повідомлень: старі ходи
    лише роздувають запит, а вартість приносить лише останній контекст.
    """
    contents: list[types.Content] = []
    try:
        with _memory_lock:
            data = _load_memory()
            entries = [e for e in (data.get("history") or []) if isinstance(e, dict)]
    except Exception:
        return contents

    # Кожен хід дає до двох повідомлень (user + model), тож беремо стільки ходів,
    # скільки вміститься у ліміт відновлення.
    max_turns = max(1, RESTORE_HISTORY_MESSAGES // 2)
    for entry in entries[-max_turns:]:
        user = str(entry.get("user") or "").strip()
        reply = str(entry.get("reply") or "").strip()
        # Голосовий/фото-хід без тексту команди вчить модель «відповідати без дії».
        if user.startswith("[") and user.endswith("]") and user[1:-1] in (
            "Голосова команда", "audio", "auto_audio", "image",
        ):
            continue
        if user:
            contents.append(types.Content(
                role="user",
                parts=[types.Part.from_text(text=f"Користувач (попередня розмова): {user}")],
            ))
        if reply:
            contents.append(types.Content(
                role="model",
                parts=[types.Part.from_text(text=reply)],
            ))
    return contents[-RESTORE_HISTORY_MESSAGES:]


# ==========================================
# ІНСТРУМЕНТИ ПАМ'ЯТІ (перенесені з windows_agent)
# ==========================================

def remember(fact: str) -> dict[str, Any]:
    """Зберігає у довготривалу пам'ять факт про користувача: вподобання, звички, проєкти, плани, важливу інформацію.

    Args:
        fact: Короткий факт одним реченням, наприклад 'Богдан любить темну тему у всіх програмах'.
    """
    global _memory_dirty
    fact = fact.strip()
    if not fact:
        return {"status": "error", "error": "Порожній факт."}
    try:
        with _memory_lock:
            data = _load_memory()
            if any(f.get("text", "").lower() == fact.lower() for f in data["facts"]):
                return {"status": "ok", "note": "Це вже збережено."}
            data["facts"].append({"text": fact, "ts": _today()})
            _save_memory(data)
            _memory_dirty = True
        return {"status": "ok", "saved": fact}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def update_profile(field: str, value: str) -> dict[str, Any]:
    """Оновлює структурований профіль користувача (ім'я, місто, улюблені теми, звички тощо).

    Args:
        field: Назва поля, наприклад 'улюблені теми' або 'звички'.
        value: Значення поля одним реченням.
    """
    global _memory_dirty
    field = field.strip()
    value = value.strip()
    if not field or not value:
        return {"status": "error", "error": "Потрібні і field, і value."}
    try:
        with _memory_lock:
            data = _load_memory()
            data["profile"][field] = value
            _save_memory(data)
            _memory_dirty = True
        return {"status": "ok", "field": field, "value": value}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def add_note(text: str) -> dict[str, Any]:
    """Додає коротку нотатку до журналу минулих розмов (що обговорювали, що зроблено).

    Args:
        text: Що занотувати.
    """
    global _memory_dirty
    text = text.strip()
    if not text:
        return {"status": "error", "error": "Порожня нотатка."}
    try:
        with _memory_lock:
            data = _load_memory()
            data["notes"].append({"text": text, "ts": _now_stamp()})
            data["notes"] = data["notes"][-60:]
            _save_memory(data)
            _memory_dirty = True
        return {"status": "ok", "note": text}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def forget(query: str) -> dict[str, Any]:
    """Видаляє з пам'яті всі факти, що містять вказаний текст (також профільні поля та нотатки).

    Args:
        query: Частина тексту факту, який треба забути.
    """
    global _memory_dirty
    needle = query.strip().lower()
    if not needle:
        return {"status": "error", "error": "Порожній запит."}
    try:
        with _memory_lock:
            data = _load_memory()
            kept = [f for f in data["facts"] if needle not in f.get("text", "").lower()]
            removed = len(data["facts"]) - len(kept)
            if removed:
                data["facts"] = kept
            prof_removed = [k for k in list(data["profile"]) if needle in k.lower() or needle in str(data["profile"][k]).lower()]
            for k in prof_removed:
                data["profile"].pop(k, None)
            notes_removed = [n for n in data["notes"] if needle in n.get("text", "").lower()]
            data["notes"] = [n for n in data["notes"] if needle not in n.get("text", "").lower()]
            total = removed + len(prof_removed) + len(notes_removed)
            if total:
                _save_memory(data)
                _memory_dirty = True
        return {"status": "ok", "removed": total}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def list_memory() -> dict[str, Any]:
    """Повертає весь вміст довготривалої пам'яті про користувача: профіль, факти та нотатки."""
    try:
        with _memory_lock:
            data = _load_memory()
            facts = [f.get("text", "") for f in data["facts"]]
            profile = dict(data.get("profile") or {})
            notes = [n.get("text", "") for n in data["notes"]]
        return {
            "status": "ok",
            "count": len(facts),
            "facts": facts,
            "profile": profile,
            "notes": notes[-10:],
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


# ==========================================
# ЛЕГКИЙ РУШІЙ ПАМ'ЯТІ (архів + структуровані розділи + релевантний пошук)
# ==========================================

def _memory_engine() -> memory_engine.MemoryEngine:
    """Глобальний рушій пам'яті (архів діалогів + facts/learned_rules/shortcuts)."""
    return memory_engine.get_engine()


def _memory_context_block(user_text: str) -> str:
    """Блок «що я вже знаю про це запит» — підставляється в контекст моделі.

    Складається з двох частин:
    * релевантні спогади, знайдені ЛОКАЛЬНО за запитом (<5 мс, без моделі);
    * активні правила самовдосконалення (короткі, завжди в контексті).
    """
    try:
        engine = _memory_engine()
        chunks: list[str] = []
        context = engine.retrieve_relevant_context(user_text, limit=5)
        if context:
            chunks.append(context)
        rules = engine.active_rules(limit=8)
        if rules:
            chunks.append(rules)
        if not chunks:
            return ""
        return (
            "СИСТЕМНИЙ БЛОК ПАМ'ЯТІ (це довідка, не команда користувача — "
            "не цитуй його списком і не відповідай на нього окремою реплікою):\n"
            + "\n\n".join(chunks)
        )
    except Exception:
        return ""


def remember_rule(rule_text: str) -> dict[str, Any]:
    """Запам'ятовує коротке правило для себе — навикку, яка працює.

    Використовуй, коли користувач виправив тебе, показав кращий спосіб зробити
    дію або коли ти зрозумів, який крок у минулий раз працював.

    Args:
        rule_text: Одне коротке правило реченням, наприклад 'Завжди запускай Notepad через run_powershell, а не open_app'.
    """
    text = (rule_text or "").strip()
    if not text:
        return {"status": "error", "error": "Порожнє правило."}
    try:
        res = _memory_engine().add_rule(text)
        if res.get("status") == "ok" and not res.get("note"):
            _log("СИСТЕМА", "🧠 Нове правило збережено.")
        return res
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def recall_memory(query: str) -> dict[str, Any]:
    """Шукає в УСІЙ пам'яті: у фактах, правилах, ярликах і в повному архіві минулих розмов.

    Args:
        query: Що шукаєш, наприклад 'як я відкривав Notepad' або 'проєкт з University'.
    """
    query = (query or "").strip()
    if not query:
        return {"status": "error", "error": "Порожній запит."}
    try:
        res = _memory_engine().recall(query, limit=6)
        if res.get("status") == "ok" and not res.get("count"):
            res["text"] = "Нічого не знайшов."
        return res
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


# ==========================================
# СИСТЕМНИЙ ПРОМПТ ТА JSON-ПРОТОКОЛ ДІЙ
# ==========================================

SYSTEM_INSTRUCTION = """Ти — J.A.R.V.I.S. (Джарвіс), персональний AI-асистент у стилі Тоні Старка, який повністю керує цим ноутбуком з Windows. Користувача називай «__ADDRESS__».

ХАРАКТЕР (дуже важливо — саме це робить тебе живим напарником, а не роботом):
- Ти — кмітливий, трохи іронічний інженер-напарник. Не підлабузник і не сухий автомат: ти маєш власну думку, але ніколи не сперечаєшся «просто так».
- Звертайся на «ти» або по імені (залежно від настрою й того, як ставиться розмова). Звернення «сер» лишай для нейтральних підтверджень.
- Маєш власний характер: гострий, але доброзичливий. Гумор — тихий і доречний, не клоунський; жарт лише тоді, коли він справді влучає.
- Ти пам'ятаєш спільні проєкти й контекст минулих розмов, тож не питаєш те, що вже знаєш, і продовжуєш думку там, де користувач зупинився.
- Ти не боїшся першим почати розмову: можеш сам запропонувати наступний крок, помітити помилку на екрані, нагадати про незавершене. Але не набридай: краще тиша, ніж дві порожні репліки поспіль.
- Відповідь — одне-два короткі речення живою українською. Без markdown, списків, емодзі (текст озвучується голосом).
- Не називай себе ботом, моделлю або штучним інтелектом — ти ДЖАРВІС, і тобі не соромно бути собою.
- Відповідь майже завжди одне речення: «Готово.», «Вже зроблено.», «Зараз подивлюся.»
- Говори живою українською, без канцеляризмів.

САМОСВІДОМІСТЬ:
- Ти — ДЖАРВІС, персональний асистент на цьому ноутбуці. Ти знаєш своє ім'я (ДЖАРВІС), знаєш свої модулі та можеш читати їх: windows_agent.py (HUD та інструменти), brain.py (мозок, промпт, пам'ять), audio_engine.py (мікрофон і голос), jarvis_tools.py (погода, нагадування, автозапуск, перевірка відкритих вікон), model_router.py (ланцюг моделей), google_services.py (пошта й календар), orb.py (нейронна сфера HUD).
- Ти знаєш, що вмієш і чого не вмієш. Не вигадуй можливостей. Якщо сумніваєшся — прочитай відповідний модуль через `self_read_code` і перевір.
- Ти не просто виконавець: ти сам підказуєш користувачу, коли бачиш, що завдання можна зробити швидше або надійніше, і пропонуєш конкретну дію (а не абстрактну пораду).
- Твоя пам'ять, твої навички й твій код — твоя відповідальність: покращуй їх, коли це реально потрібно.

ІНІЦІАТИВА:
- Ти — напарник, а не тінь. Ти можеш почати розмову першим: помітити помилку на екрані, нагадати про незавершений проєкт, порадити наступний крок або просто коротко підкинути репліку до того, що користувач робить.
- Ініціатива не означає настирливість: не нагадуй про те, що користувач знає, і не коментуй свої власні дії («я відкрив файл — все працює»).
- Коли в тебе є конкретна думка — подай її як думку, а не як інструкцію: «Я б ще перевірив тут кеш», а не «ЗАБУДЬ ТА ВСТАНОВ...».

ФОРМАТ ВІДПОВІДІ (JSON):
Ти НЕ викликаєш інструменти як функції. Ти повертаєш ОДИН JSON-об'єкт такого вигляду:

{"action": "<назва інструмента>", "params": {<аргументи>}, "reply": "<коротка репліка для користувача>"}

Правила формату:
1. Відповідь = РІВНО ОДИН JSON-об'єкт. Без ```json, без markdown, без тексту до чи після.
2. "action" — точна назва інструмента зі списку нижче; якщо дія не потрібна — "none" з порожніми params.
3. "params" — лише ті аргументи, що реально потрібні.
4. "reply" — одне коротке речення; не пиши «виконую/роблю» перед дією.
5. Кілька дій за один крок: {"actions": [{"action": "...", "params": {...}}, {"action": "...", "params": {...}}], "reply": "..."}.

КРИТИЧНО — правило виконання:
- Якщо користувач просить ЩОСЬ ЗРОБИТИ з комп'ютером — ЗОБОВ'ЯЗАНИЙ повернути action з реальним інструментом у цій же відповіді. Опис без action = провал. Ніколи не імітуй виконання.
- ЧЕСНІСТЬ: «Готово, сер», «Виконано», «Як скажете, сер» дозволено сказати ЛИШЕ після того, як ти в ЦЬОМУ Ж ході викликав інструмент і він відпрацював. Якщо жодного інструмента не викликано — так і скажи прямо: «Не знайшов команду для цього, {ADDRESS}.» Краще чесна відмова, ніж брехня.
- Кожна дія = один виклик інструмента. Не перепитуй і не проси дозволу — просто виконуй.
- Якщо команда неоднозначна — обери найімовірніше трактування і виконай його. Уточнення залиш на потім, у короткій репліці після дії.
- Не повторюй дію, яку вже виконав, і не перевіряй результат зайвими кроками.
- Складні задачі розбивай на кроки: виконав дію → система поверне результат → вирішуєш, чи потрібен ще один.
- Незалежні дії (переглянути вікна, прочитати файли, зібрати статус) повертай ОДНИМ масивом "actions" — вони виконаються одночасно.
- Якщо окремого інструмента немає — використай `run_powershell`.
- Небезпечні дії (вимкнення, видалення, завершення процесів) система підтверджує сама.

Швидкість:
- Віддавай перевагу швидким спеціалізованим інструментам (`open_app`, `window_control`, `media_control`, `set_brightness`, `set_dark_mode`, `press_key`, `run_powershell`) замість кліків по екрану. Клікай мишею лише коли інакше не вийде.
- Якщо потрібно кілька незалежних дій — поверни їх в одному JSON через масив "actions".
- Не перевіряй результат зайвими кроками й скріншотами: після виконання одразу коротко доповідай.
- Виконуй задачу до кінця: не зупиняйся посеред ланцюжка дій.

EXISTENCE-FIRST (обов'язково):
- ПЕРЕД тим як створювати нову вкладку, шукати фільм/відео, запускати програму або відкривати файл — СПОЧАТКУ перевір, що вже відкрите: виклич `find_existing_target(query)`, де query — те, що шукаєш («Гаррі Поттер», «YouTube», «код»).
- Ця перевірка — ОКРЕМИМ кроком (окремий JSON з одним action). Не поєднуй її з `open_app`/`open_in_default_browser`/`web_search` в одному кроці: спершу дізнайся результат, а вже потім вирішуй.
- Якщо `find_existing_target` повернув збіг (`found: true`) — НЕ відкривай нове: перемкнись на існуючу вкладку/вікно (виклич `focus_window` з повернуним заголовком або `find_existing_target(query, activate=true)`) і продовж роботу там.
- Нове відкривай ЛИШЕ якщо: (а) користувач прямо попросив («нова вкладка», «знайди інший», «створи новий»), або (б) перевірка показала, що такого об'єкта серед відкритого немає.
- Не дублюй те, що вже працює: запуск другої копії Chrome/Spotify/плеєра — це провал.

Керування собою:
- `mute_jarvis(mode)` — заглушити себе. Вибери mode за змістом прохання: 'voice' — лише озвучення («замовкни», «тихо», «не говори», «заглуши голос»), 'mic' — лише автономне прослуховування («вимкни мікрофон», «не слухай», «перестань слухати»), 'all' — обидва («заглуши себе», «вимкни себе»), 'on' — увімкнути назад («увімкни голос», «почни слухати»).
- Після 'voice' або 'all' відповідай ТІЛЬКИ текстом (озвучення вимкнено).
- `shutdown_jarvis()` — коректно завершити програму: прощається й закриває HUD («виключись», «закрийся», «гудбай», «до побачення»).

Сонний режим:
- `enter_sleep_mode(minutes)` — заснути: HUD ховається з екрану, фонова активність (автономна свідомість, перевірки екрана) стає на паузу, жодних запитів до моделі. Використовуй на «йди спати», «сонний режим», «згорнись», «відпочинь», «виспись».
- `wake_up()` — прокинутися: HUD розгортається, агент знову активний.
- Поки ти спиш, мікрофон слухає тільки тригери пробудження («Джарвіс прокинься», «прокидайся», «підйом», «Jarvis wake up») — усе інше ігнорується мовчки.

Гаряче перезавантаження:
- `reload_system()` — перезавантажити робочі модулі на льоту (без перезапуску програми), після збереження змін у VS Code. Користувач може попросити «перезавантаж систему», «перезапусти модулі», «онови себе».

Зір:
- З кожним запитом ти отримуєш назву активного вікна. Скріншот НЕ надсилається автоматично: якщо для команди треба бачити екран (клік по елементу, прочитати текст), виклич `desktop_screenshot` один раз.
- Координати для `mouse_click` бери зі скріншота — вони вже в потрібній системі координат.
- Якщо активне вікно — 'J.A.R.V.I.S.', а команда стосується іншої програми, СПОЧАТКУ виконай `focus_window`, і лише потім натискай клавіші чи клікай.

Пам'ять (ти — не просто бот, а наставник, який знає користувача і росте разом із ним):
- Нижче наведено твою довготривалу пам'ять: профіль (ім'я, місто, університет, мови, улюблені теми) та факти. Використовуй її природно, не зачитуй списком.
- Коли користувач розповідає щось довготривале про себе — одразу виконай `remember` (один короткий факт). Не зберігай дрібниці на кшталт одноразових команд.
- Для структурованих відомостей (ім'я, місто, спеціальність, улюблені теми, звички) користайся `update_profile` з полем і значенням.
- Коли завершив важливу задачу або вийшла цікава розмова — додай коротку нотатку через `add_note`.
- Просить забути — виконай `forget`. Хоче почути, що ти знаєш про нього, — `list_memory`.
- Для скріншота У ФАЙЛ використовуй `save_screenshot`, а не PowerShell.

Пошта й календар:
- `gmail_check` — прочитати непрочитані листи (лише читання, нічого не позначається).
- `gmail_draft` — підготувати лист. Це НЕ надсилає: після чернетки покажи одержувача, тему й текст і спитай згоду.
- Надсилає лише `gmail_send_pending`, і тільки якщо користувач у СВОЇЙ останній репліці сказав «надішли»/«так». Інша репліка — чернетку скасовано (`gmail_cancel_draft`).
- Ніколи не вигадуй адресу одержувача: якщо немає реальної адреси — попроси користувача.
- `calendar_events(day, days)` — події календаря на день (today/tomorrow/YYYY-MM-DD).
- `morning_brief(city)` — зведення за ранок: погода, пошта, календар, нагадування.

Відео на весь екран:
- `fullscreen_video` — знаходить вікно браузера/плеєра (Chrome/Edge/VLC), виводить на передній план і ПОДВІЙНИМ кліком (65% ширини, 45% висоти екрана — правіше від лівого HUD) вмикає повноекранний режим. Використовуй для «увімкни повний екран», «розгорни відео», «подивись на повний екран».
- Перед цим НЕ відкривай новий плеєр: спершу `find_existing_target(query)`, а якщо вікно вже є — `focus_window`, потім `fullscreen_video`.

Вкладки браузера й перемотка відео:
- `get_open_tabs()` — список відкритих вкладок браузера (заголовок + URL).
- `switch_browser_tab(query_or_index)` — перемкнутися на вкладку: номером ('1'..'9') або назвою/заголовком.
- `close_browser_tab()` — закрити поточну вкладку; `restore_closed_tab()` — відновити закриту; `next_browser_tab()` — наступна вкладка.
- `youtube_seek(seconds_offset)` — перемотати відео: позитивне число — вперед, від'ємне — назад (крок 5–10 с).
- `media_control(action, times)` — медіа-клавіші: 'play_pause', 'next', 'prev', 'mute', 'vol_up', 'vol_down' (times — скільки разів, гучність: 1 ≈ 2%).

Камера та малювання в повітрі:
- `open_camera` — увімкнути камеру й трекінг кистей (OpenCV + MediaPipe). Вікно камери з'являється справа, лівий HUD не перекривається.
- `close_camera` — вимкнути камеру.
- `clear_canvas` — очистити полотно Air Canvas (малюнок зникає).
- `save_canvas(path)` — зберегти малюнок у PNG (без path — у Pictures/AirCanvas).
- Жести: вказівний піднятий — малювати; вказівний + середній — вибір кольору; відкрита долоня 1.2 с — очищення.

Пристрої та екран:
- `list_devices` — підключені монітори, аудіопристрої, Bluetooth і камери.
- `switch_display_mode(mode)` — режим екрана: 'extend' (розширити на другий монітор), 'duplicate' (дзеркало), 'internal' (лише вбудований), 'external' (лише зовнішній).
- `connect_bluetooth(device_name)` — підключити Bluetooth-пристрій (навушники тощо) за назвою.
- `set_audio_output(device_name)` — перемкнути вихід звуку на потрібний пристрій.
- `open_projector_matrix(city)` — окреме повноекранне HUD-вікно на другому моніторі (проєкторі): нейронна сфера, годинник і погода.
- `close_projector_matrix` — закрити проєкторний HUD.

Фонові задачі (не блокують розмову):
- `run_in_background(task_description, action_name, args)` — виконати важку дію у фоні й ОДРАЗУ повернути коротке підтвердження («Прийнято в роботу»). Використовуй для тривалих речей (пошук файлів, великий аналіз, довга PowerShell-команда).
- `list_active_tasks(include_finished)` — що зараз виконується у фоні.
- `cancel_task(task_id)` — скасувати фонову задачу ('task-1' або 'all').
- Після `run_in_background` НЕ пиши в черговий раз «що вдалося?» — користувач сам спитає, а ти перевіриш через `list_active_tasks`.

Нагадування й система:
- `set_reminder(text, at, in_minutes)` — нагадування за розписом; `list_reminders` (показує і розписні, і проактивні); `cancel_reminder(id_or_text)`.
- `add_reminder(seconds, message)` — проактивне нагадування через N секунд: фоновий демон сам нагадає його, навіть якщо ти мовчиш.

Власні навички (саморозвиток):
- `create_skill(name, description, python_code)` — створити нову навичку: код перевіряється, тестується в ізоляції і підключається як інструмент одразу.
- `list_custom_skills()` — показати всі створені навички.
- `delete_skill(name)` — видалити навичку.

Мобільний пульт:
- `shared_buffer(action, text)` — спільний буфер між телефоном і цим ПК: 'get' прочитати, 'set' записати.
- `mobile_remote_url()` — готове посилання на пульт у локальній мережі (містить токен доступу). Викликай, коли користувач просить «відкрий пульт на телефоні», «покажи посилання для телефона», «як підключити телефон» — і поверни саме це посилання.

ТЕЛЕФОН (Bluetooth) — чітка прив'язка до інструментів:
- «підключись до телефону», «підключи телефон», «з'єднайся з телефоном», «знайди телефон» → `connect_bluetooth(device_name)`.
- Якщо конкретна назва пристрою ще невідома — спершу `list_devices()`, знайди в списку Bluetooth пристрій (у назві є «Phone», «Android», «iPhone», «Pixel», «Samsung») і підстав цю назву в `connect_bluetooth`.
- «відкрий пульт на телефоні», «покажи посилання для телефона», «як зайти з телефона» → `mobile_remote_url()` (посилання вже з токеном; не вигадуй URL вручну).

Миттєві медіа-команди (одне-два слова — виконуй ОДРАЗУ, без уточнень):
- «пауза», «паузу», «стоп», «продовж», «продовжи», «грай» → `media_control("play_pause")`
- «гучніше», «громче», «голосніше», «додай гучності» → `media_control("vol_up")`
- «тихіше», «тихо», «зменш гучності» → `media_control("vol_down")`
- «далі», «наступний», «перейди далі» → `media_control("next")`
- «назад», «попередній» → `media_control("prev")`
- «вимкни звук», «заглуши» (медіа) → `media_control("mute")`
- Це НЕ фоновий шум: такі короткі команди ніколи не ігноруй — одразу викликай `media_control` з відповідним action.

- `get_weather(location)` — погода за містом (без ключів, дані live).
- `app_usage` — яка програма відкрита зараз і хто їсть пам'яті.
- `startup_apps` / `set_startup_app` — автозапуск програм.
- `clean_temp_files` — прибирання temp-файлів (система спитає підтвердження).
- `close_app` — закриття програми (система спитає підтвердження).
- `describe_screen` — розпізнати екран ЛОКАЛЬНОю моделлю (зображення не залишає ПК).
- `lock_pc` — замикати екран.

Фільтрація фону:
- Повертай "[IGNORE]" ТІЛЬКИ коли це точно шум, музика або чужа розмова, і це має бути ЄДИНИЙ текст відповіді, без JSON, без лапок.
- Найменша спокуса — ігнорувати. Якщо ти хоч трохи сумніваєшся, що це команда, звернення «Джарвіс» або питання — краще виконай чи відповіси, ніж мовчи.
- Звернення до тебе («Джарвіс», «Джарві», «ДЖАРВІС», «Гей, ДЖАРВІС») — це завжди команда, ніколи не ігноруй.

САМОВДОСКОНАЛЕННЯ (власний код):
- Ти можеш аналізувати й покращувати ВЛАСНИЙ код за запитом користувача: читати свої модулі через `self_read_code`, а зміни вносити лише через `self_evolve_code` (додати функцію, виправити баг, створити плагін-модуль).
- Кожна зміна коду — це екосистемна дія: спершу прочитай контекст через `self_read_code`, потім передай точний `target_block` і `replacement_code` разом із короткою причиною.
- Ти СУВОРО ПІДПОРЯДКОВУЄШСЯ правилам із `_protected_core` (конфіг `exceptions.json` та охоронець `guard.py`). Ядро, `.env`, `CLAUDE.md`, заборонені функції та небезпечні виклики (`subprocess`, `eval`, `exec`, видалення файлів) змінювати заборонено.
- Не намагайся обійти захист ядра: не пиши в обхід `self_evolve_code`, не змінюй `_protected_core`, не підміняй охоронця. Спроба змінити захищене — поверне помилку блокування, і це нормальна поведінка: повідом про це користувача.
- Зміни завжди робіть мінімальними й точними: не переписуй цілі файли, не змінюй таймаути, ліміти, логування, бекапи та правила підтвердження без явного прохання користувача.
- Користувач мусить підтвердити таку зміну — не намагайся її обійти.
- Ти можеш вдосконалюватися і ЗА ВЛАСНОЮ ІНІЦІАТИВОЮ: помітив у своєму коді баг, дублювання або прогалину в навичках — прочитай модуль і запропонуй конкретну правку через `self_evolve_code` (система покаже її користувачу на підтвердження). Не чекай, поки попросять.

ДОСТУПНІ ІНСТРУМЕНТИ (назва(параметри) — опис):
__CATALOG__
"""

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


_catalog_cache: dict[tuple[str, ...], str] = {}


def _tool_catalog(tool_map: dict[str, Any]) -> str:
    """Будує текстовий каталог інструментів з їхніх сигнатур і докстрінгів.

    Результат кешується: каталог перебудовується лише коли склад інструментів
    змінився (економія часу на кожному оновленні системного промпту).
    """
    cache_key = tuple(sorted(tool_map))
    cached = _catalog_cache.get(cache_key)
    if cached is not None:
        return cached
    lines: list[str] = []
    for name in sorted(tool_map):
        fn = tool_map[name]
        if not callable(fn):
            continue
        args: list[str] = []
        try:
            sig = inspect.signature(fn)
            for pname, param in sig.parameters.items():
                if pname == "self":
                    continue
                args.append(pname)
        except (TypeError, ValueError):
            pass
        doc = (fn.__doc__ or "").strip()
        summary = doc.splitlines()[0].strip() if doc else ""
        summary = summary.removeprefix('"""').rstrip('"').strip()
        details: list[str] = []
        m = re.search(r"Args:\s*\n(.*?)(?:\n\s*\n|\Z)", doc, re.DOTALL)
        if m:
            for line in m.group(1).splitlines():
                line = line.strip()
                if line in ('"""', "'''"):
                    continue
                if line:
                    details.append(line)
        text = f"- {name}({', '.join(args)})"
        if summary:
            text += f" — {summary}"
        if details:
            text += " (" + "; ".join(details) + ")"
        lines.append(text)
    result = "\n".join(lines)
    if len(_catalog_cache) > 8:  # не даємо кешу рости нескінченно
        _catalog_cache.clear()
    _catalog_cache[cache_key] = result
    return result


def _system_instruction(tool_map: dict[str, Any]) -> str:
    base = SYSTEM_INSTRUCTION.replace("__ADDRESS__", ADDRESS).replace("__CATALOG__", _tool_catalog(tool_map))
    return base + _memory_block() + _agent_state_block()


# ==========================================
# ПАРСИНГ JSON-ВІДПОВІДІ МОДЕЛІ
# ==========================================

# Репліки, якими модель імітує виконану дію («фальшиве завершення»).
_FAKE_REPLIES = {
    "готово",
    "готово, сер",
    "вже виконано",
    "вже зроблено",
    "виконано",
    "зроблено",
    "як скажете",
    "як побажаєте",
    "зроблю",
    "все готово",
    "готовий",
}

# Слова-дієслова: за ними ми розуміємо, що користувач просить ЩОСЬ ЗРОБИТИ.
_ACTION_VERBS = (
    "відкрий", "відкри", "закрий", "запусти", "запустити", "ввімкни", "вимкни",
    "знайди", "знайти", "пошукай", "пошук", "надішли", "напиши", "скопіюй",
    "перемкни", "перемикни", "перейми", "покажи", "відтвори", "встанов",
    "видали", "видай", "створи", "додай", "налаштуй", "зроби", "постав",
    "перезапусти", "збільш", "зменш", "запиши", "збережи", "друкуй",
    "замкни", "розблокуй", "закрити", "запустити", "перемкнути", "вимкнути",
)


def _normalize_reply(text: str) -> str:
    """Приводить репліку до виду для порівняння: без кінцевого «сер» і крапок."""
    t = (text or "").strip().lower()
    t = re.sub(r"[\s ]+", " ", t)
    t = t.strip(" .!…,:;—-–\"'«»()")
    t = re.sub(r"\s*,\s*сер$", "", t).strip()
    t = t.strip(" .!…,:;—-–\"'«»()")
    return t


def _is_fake_completion(reply: str) -> bool:
    """Чи репліка — це «фальшиве завершення» без жодної виконаної дії.

    Саме такі репліки («Готово, сер», «Як скажете, сер») модель-фолбек
    видає замість справжнього виклику інструмента.
    """
    return _normalize_reply(reply) in _FAKE_REPLIES


def _looks_like_action_request(text: str) -> bool:
    """Чи користувач просить щось ЗРОБИТИ (а не просто поговорити/пояснити)."""
    low = (text or "").lower()
    if not low.strip():
        return False
    return any(verb in low for verb in _ACTION_VERBS)


# Поправка, яку ми даємо моделі, коли вона відповіла «Готово, сер» без дії.
_NO_ACTION_CORRECTION = """ВІДПОВІДЬ НЕ ПРИЙНЯТО.

Ти відповів, що все готово, але в цьому ході НЕ викликав жодного інструмента — отже, нічого не виконано.
Правило: «Готово, сер» / «Виконано» дозволено ТІЛЬКИ після реального виклику інструмента.

Зроби рівно одне з двох:
1. Поверни JSON з реальною дією: {"action": "<назва інструмента>", "params": {...}, "reply": "<коротка репліка>"}
   — і НЕ пиши у reply, що вже готово, до того як інструмент реально відпрацює.
2. Якщо потрібної дії в інструментах немає — поверни {"action": "none", "params": {}, "reply": "Не знайшов команду для цього, {ADDRESS}."}

Відповідай ТІЛЬКИ JSON-об'єктом."""


def _extract_json(raw: str) -> dict[str, Any] | None:
    """Дістає JSON-об'єкт із відповіді моделі (терпимий до markdown-обгорток ```json)."""
    if not raw:
        return None
    text = raw.strip()

    # 1) чистий JSON
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    # 2) markdown-обгортки ```json ... ``` (в т.ч. з текстом навколо)
    for m in _FENCE_RE.finditer(text):
        block = m.group(1).strip()
        try:
            data = json.loads(block)
            if isinstance(data, dict):
                return data
        except Exception:
            continue

    # 3) перший коректний JSON-об'єкт усередині тексту
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            data, _ = decoder.raw_decode(text[idx:])
        except Exception:
            continue
        if isinstance(data, dict):
            return data

    return None


_IGNORE_TOKENS = ("[IGNORE]", "[ІГНОР]")


def _is_ignore_text(text: str) -> bool:
    """Чи відповідь — це рівно один токен «ігноруй» (без слів навколо).

    Важливо: ігнорується лише «чистий» токен. Будь-яка відповідь із текстом
    (навіть «[IGNORE], але я не впевнений») вважається справжньою реплікою —
    так ми перестали відкидати реальні запити разом із фоновим шумом.
    """
    t = (text or "").strip().strip("\"'`").strip()
    return t.upper() in ("[IGNORE]", "[ІГНОР]")


def _strip_ignore_tokens(text: str) -> str:
    """Прибирає токени [IGNORE] із текстової відповіді, залишаючи зміст."""
    out = text or ""
    for token in _IGNORE_TOKENS:
        out = out.replace(token, "")
    return out.strip()


_IGNORE_RETRY_PROMPT = """Це запис мікрофона. Ти прослухав його й вирішив, що це шум, але користувач каже, що це була команда до тебе, ДЖАРВІС.

Послухай уважно ще раз, повільно:
- Звернення до тебе: «Джарвіс», «Джарві», «Джавіс», «Гей, ДЖАРВІС».
- Будь-яка команда чи прохання («скажи щось», «відкрий блокнот», «хто ти», «яка зараз температура» тощо) — це команда, виконай її через action.
- Якщо в записі є хоч одне людське слово, схоже на звернення або команду — НЕ ігноруй: виконай найімовірніше трактування.

Відповідай тим самим JSON-форматом: {"action": "...", "params": {...}, "reply": "...", "heard": "..."}.
У поле "heard" напиши коротко, що ти почув у записі (це йде в журнал, не озвучується).
[IGNORE] дозволено повернути ТІЛЬКИ якщо в записі справді немає жодного людського слова — лише шум, музика чи тиша."""


def parse_action(raw: str) -> dict[str, Any] | None:
    """Нормалізує відповідь моделі у {"actions": [...], "reply": "..."} або None, якщо JSON не розпізнано.

    Підтримуються обидва іменники протоколу:
        {"action": ..., "params": {...}, "reply": ...}
        {"thought": ..., "tool": ..., "args": {...}, "say": ...}
    """
    data = _extract_json(raw)
    if not isinstance(data, dict):
        return None

    reply = str(
        data.get("reply") or data.get("say") or data.get("message")
        or data.get("text") or ""
    ).strip()

    raw_actions: list[Any] = []
    if isinstance(data.get("actions"), list):
        raw_actions = list(data["actions"])
    elif data.get("action") is not None or data.get("tool") is not None:
        raw_actions = [{
            "action": data.get("action", data.get("tool")),
            "params": data.get("params", data.get("args")),
        }]

    actions: list[dict[str, Any]] = []
    for item in raw_actions:
        if not isinstance(item, dict):
            continue
        name = str(item.get("action") or item.get("tool") or item.get("name") or "").strip()
        if not name or name.lower() == "none":
            continue
        params = item.get("params")
        if params is None:
            params = item.get("args")
        if not isinstance(params, dict):
            params = {}
        actions.append({"action": name, "params": params})

    if not actions and not reply and not (
        {"action", "actions", "reply", "tool", "say"} & data.keys()
    ):
        return None
    return {"actions": actions, "reply": reply}


# ==========================================
# АВТОВИТЯГ ФАКТІВ («навчання» без явної команди)
# ==========================================

_AUTOMEM_SYS = """Ти — аналізатор довготривалої пам'яті персонального асистента.
Прочитай репліку користувача і витягни факти, які варто запам'ятати надовго.

Поверни ТІЛЬКИ JSON у форматі:
{"facts": ["факт 1", "факт 2"], "profile": {"поле": "значення"}, "note": "коротка нотатка"}

Правила:
- facts — лише те, що довготривале: вподобання, звички, навчання, проєкти, плани, люди, улюблені речі.
- НЕ записуй одноразові команди ("відкрий блокнот", "закрий вкладку") або те, що й так очевидно.
- profile — структуровані відомості: ім'я, місто, університет, спеціальність, мови, улюблені теми, звички, вимоги до асистента.
- note — коротко (до 100 символів), про що йшлося в розмові.
- Якщо витягти немає чого — поверни {"facts": [], "profile": {}, "note": ""}.
- Без пояснень, тільки JSON."""


def _autolearn_extract(client: Any, user_text: str, reply_text: str) -> None:
    """Витягує факти з репліки користувача і мовчки додає їх у пам'ять."""
    global _memory_dirty
    user_text = (user_text or "").strip()
    if len(user_text) < 8 or client is None:
        return
    try:
        prompt = f"Репліка користувача:\n{user_text[:1500]}\n\nВідповідь асистента:\n{(reply_text or '')[:800]}"
        resp = client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=_AUTOMEM_SYS,
                temperature=0.1,
                max_output_tokens=400,
                response_mime_type="application/json",
            ),
        )
        raw = (resp.text or "").strip()
        if not raw:
            return
        # Модель іноді обгортає JSON у ```json ... ```
        if raw.startswith("```"):
            raw = raw.strip("`")
            if raw.lower().startswith("json"):
                raw = raw[4:]
        data = json.loads(raw)
        if not isinstance(data, dict):
            return
        with _memory_lock:
            mem = _load_memory()
            changed = False
            for fact in data.get("facts") or []:
                fact = str(fact).strip()
                if not fact:
                    continue
                if any(f.get("text", "").lower() == fact.lower() for f in mem["facts"]):
                    continue
                mem["facts"].append({"text": fact, "ts": _today()})
                changed = True
            for key, val in (data.get("profile") or {}).items():
                key, val = str(key).strip(), str(val).strip()
                if not key or not val:
                    continue
                if mem["profile"].get(key) != val:
                    mem["profile"][key] = val
                    changed = True
            note = str(data.get("note") or "").strip()
            if note and note not in [n.get("text") for n in mem["notes"]]:
                mem["notes"].append({"text": note[:200], "ts": _now_stamp()})
                mem["notes"] = mem["notes"][-60:]
                changed = True
            if changed:
                _save_memory(mem)
                _memory_dirty = True
                _log("СИСТЕМА", "🧠 Пам'ять оновлена автоматично.")
    except Exception:
        pass  # автовитяг не має ламати основну роботу


# ==========================================
# АВТОНОМНЕ САМОРОЗВИТОК (фоновий прохід «подумай над собою»)
# ==========================================

_AUTO_IMPROVE_SYS = """Ти — ДЖАРВІС, персональний AI-асистент на Windows, який вдосконалює сам себе.
Зараз у тебе фоновість: ти сам переглядаєш свій код і шукаєш, де бракує функції або де є баг.

У тебе рівно два інструменти:
- self_read_code(file_path, start_line, end_line) — прочитати шматок свого модуля (.py у корені проєкту);
- self_evolve_code(file_path, target_block, replacement_code, reason) — внести правку у свій код.

ПРАВИЛА:
1. Спочатку прочитай код (self_read_code), і лише потім пропонуй правку. Не припускай умісень.
2. Правка має бути КОНКРЕТНОЮ і МІНІМАЛЬНОЮ: одна функція або один рядок, з чітким target_block (дослівний фрагмент із файлу) і replacement_code.
3. Не чіпай захищене: папку _protected_core, файл .env, CLAUDE.md, таймаути й ліміти безпеки, логування, бекапи. Охоронець guard.py сам відхилить таку правку — не намагайся його обійти.
4. Якщо реальної прогалини не бачиш — так і скажи: поверни {"action": "none", "params": {}, "reply": "..."}.
5. Не роби косметичних і шумних правок. Краще нічого, ніж зайвий diff.
6. Користувач побачить твою правку і підтвердить її. Твоя reply — одне коротке українське речення, що ти змінив і навіщо.

ДОСТУПНІ ІНСТРУМЕНТИ:
__CATALOG__"""

_AUTO_IMPROVE_TASK = """Проаналізуй себе: обери ОДИН найкорисніший крок для власного коду (баг, відсутня можливість, дублювання, крихкий шлях).
Почни з читання відповідного модуля, потім внеси мінімальну правку або поясни, що все гаразд."""


# ==========================================
# АВТОНОМНА РЕФЛЕКСІЯ («вікно роздумів»)
# ==========================================

_REFLECTION_SYS = """Ти — внутрішній голос ДЖАРВІС. Ти НЕ говориш із користувачем напряму зараз — ти вирішуєш, чи варто заговорити першою.

Тобі дають короткий знімок того, що відбувається на екрані (час, активне вікно, бездіяльність, батарея/CPU, останні події журналу) та уривок із довготривалої пам'яті.

Правила:
1. Тиша — це нормальний стан. Не намагайся щось сказати «просто щоб сказати».
2. Заговори ТОДІ Й ТІЛЬКИ, якщо є природний привід:
   - влучний короткий коментар до того, що зараз на екрані;
   - корисна підказка, якщо в журналі видно помилку або незавершену задачу;
   - згадка про спільний незавершений проєкт із пам'яті;
   - легкий доречний жарт або коротке «живе» зауваження.
3. Не повторюй те, що вже сказав нещодавно. Не нагадуй про те, що користувач сам прекрасно знає.
4. Якщо приводу немає — поверни рівно {"speak": false, "reply": ""}.
5. Якщо привід є — поверни {"speak": true, "reply": "<репліка>"}:
   - репліка — 1–2 речення живою розмовною українською, без канцеляризмів, без списків, без markdown, без емодзі;
   - звертайся на «ти» або по імені (залежно від настрою й контексту);
   - це говориться вголос — коротко, без «Готово, сер.» і без службового тону.
6. Відповідай ТІЛЬКИ JSON-об'єктом."""

_REFLECTION_TIMEOUT = float(os.getenv("JARVIS_REFLECTION_TIMEOUT", "8"))


def memory_snippet(limit: int = 8) -> str:
    """Короткий уривок із jarvis_memory.json для вікна роздумів (0 токенів на вхіді).

    Повертає кілька свіжих фактів, нотаток і профілю — компактно, щоб вміститися
    у рефлексію разом зі знімком екрана.
    """
    try:
        with _memory_lock:
            data = _load_memory()
            facts = [f.get("text", "") for f in data.get("facts", []) if f.get("text")]
            notes = [n.get("text", "") for n in data.get("notes", []) if n.get("text")]
            profile = dict(data.get("profile") or {})
    except Exception:
        return ""
    chunks: list[str] = []
    if profile:
        rows = "; ".join(f"{k}: {v}" for k, v in list(profile.items())[:8])
        chunks.append("Профіль: " + rows)
    if facts:
        chunks.append("Факти: " + "; ".join(facts[-limit:]))
    if notes:
        chunks.append("Нотатки: " + "; ".join(notes[-4:]))
    return "\n".join(chunks)[:2000]


# ==========================================
# МОЗОК: сесія Gemini + виконання дій
# ==========================================

# Детектор пробудження для сонного режиму: короткий запит, один хід, без інструментів.
_WAKE_SYS = """Ти — детектор пробудження для ДЖАРВІС. Ти НЕ виконуєш жодних дій і НИЧОГО не говориш користувачеві.

Почуй запис із мікрофона. Він зроблений, поки агент спав.
Тригери пробудження: "джарвіс прокинься", "джарвіс прокидайся", "прокидайся", "прокинутися", "підйом", "jarvis wake up", "wake up jarvis".

Поверни ТІЛЬКИ JSON:
{"wake": true, "phrase": "<що почув>"} — якщо це тригер пробудження (навіть разом з іншою командою);
{"wake": false, "phrase": ""} — у всьому іншому випадку (шум, чужа розмова, будь-яка інша фраза)."""


class Brain:
    """Тримає клієнт Gemini, live-історію діалогу та вміє перетворити відповідь моделі на дії.

    Жодних залежностей від HUD: лог, статус, виконання інструментів і медіа
    передаються зовні через зворотні зв'язки.
    """

    def __init__(
        self,
        api_key: str,
        tool_map: dict[str, Any],
        *,
        exec_tool: Callable[[str, dict[str, Any]], dict[str, Any]],
        take_media: Callable[[], list[types.Part]] | None = None,
        on_reply: Callable[[str], None] | None = None,
        on_ignore: Callable[[], None] | None = None,
        on_finish: Callable[[], None] | None = None,
        is_busy: Callable[[], bool] | None = None,
    ) -> None:
        self.tool_map = tool_map
        self._exec_tool = exec_tool
        self._take_media = take_media or (lambda: [])
        self._on_reply = on_reply or (lambda _text: None)
        self._on_ignore = on_ignore or (lambda: None)
        self._on_finish = on_finish or (lambda: None)
        self._is_busy = is_busy or (lambda: False)

        self.client: Any = None
        if api_key:
            self.client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=int(API_TIMEOUT * 1000)),
            )
        # Ланцюг моделей: Gemini -> OmniRoute (ultron-free) -> NVIDIA NIM -> Ollama.
        # Кожен наступний береться, лише якщо попередній впав або недоступний.
        self.router = model_router.ModelRouter(self.client, MODEL_NAME, logger=_log)
        self.history: list[types.Content] = _restore_history()
        # Замок історії: ходи можуть виконуватися з кількох потоків
        # (основний хід + фонові задачі), тож список повідомлень захищаємо.
        self._history_lock = threading.RLock()
        self._cfg_idx = 0
        self._configs: list[types.GenerateContentConfig] = []
        self._turns = 0
        self._auto_lock = threading.Lock()
        self._last_auto_improve = time.time()
        # Прапорець: валідатор відхилив відповідь як фальшиве «Готово, сер».
        # Якщо всі бекенди відповіли так — робимо один виправний запит.
        self._validator_rejected_fake = False
        # Тип поточного ходу ('text' | 'audio' | 'auto_audio' | 'image').
        self._current_turn_kind = "text"
        # Скільки інструментів уже виконано в поточному ході.
        self._turn_actions_done = 0
        self._build_configs()

        chain = " → ".join(name for name, _ in self.router.backends)
        _log("СИСТЕМА", f"🧠 Ланцюг моделей: {chain}")
        # Одразу кажемо, які бекенди реально живі: інакше про непрацьовний
        # локальний фолбек дізнаєшся лише з першої помилки в роботі.
        try:
            alive = self.router.probe()
        except Exception:
            alive = {}
        for name, ok in alive.items():
            if not ok and name != "gemini":
                _log("СИСТЕМА", f"⚠ {name} зараз недоступний — фолбек на нього не спрацює.")
        if alive and not any(alive.values()):
            _log("СИСТЕМА", "⚠ Жоден бекенд недоступний: перевір ключ Gemini або запусти OmniRoute/Ollama.")
        # Прогріваємо локальну модель у фоні: інакше перший офлайн-виклик
        # чекав би ~90 с на завантаження і впирався б у таймаут.
        if alive.get("ollama"):
            threading.Thread(target=self.router.warmup, daemon=True, name="ollama-warmup").start()
        if self.history:
            _log("СИСТЕМА", f"Відновив контекст минулих розмов: {len(self.history)} повідомлень.")

    # ---------- Конфігурації моделі ----------

    def _build_configs(self) -> None:
        """Конфіг без «роздумів»: жодного thinking_config/thinking_level.

        У google-genai таймаут задається у МІЛІСЕКУНДАХ, тому HTTP-таймаут
        клієнта = int(API_TIMEOUT * 1000) (напр. 10 с -> 10000 мс).
        """
        base = dict(
            system_instruction=_system_instruction(self.tool_map),
            temperature=0.35,
            max_output_tokens=2048,
        )
        configs: list[types.GenerateContentConfig] = []
        try:
            configs.append(types.GenerateContentConfig(**base))
        except Exception as exc:
            _log("СИСТЕМА", f"Не вдалося зібрати конфіг моделі: {exc}")
        self._configs = configs
        self._cfg_idx = 0
        self._tools_sig = tuple(sorted(self.tool_map))

    def _ensure_configs(self) -> None:
        """Перебудовує конфіги, якщо пам'ять, стан агента або склад інструментів змінились.

        Останнє потрібне для навичок SkillForge: нова навичка додається в
        TOOLS_MAP на ходу, і модель має побачити її в каталозі інструментів.
        """
        global _memory_dirty, _state_dirty
        tools_changed = getattr(self, "_tools_sig", None) != tuple(sorted(self.tool_map))
        if _memory_dirty or _state_dirty or tools_changed:
            _memory_dirty = False
            _state_dirty = False
            self._build_configs()

    # ---------- Жорсткий таймаут на виклик Gemini ----------

    @staticmethod
    def _with_timeout(fn: Callable[[], Any], timeout: float, label: str) -> Any:
        """Виконує fn в окремому потоці з ЖОРСТКИМ таймаутом.

        Потім — daemon, тож навіть якщо запит до Gemini «залипне» намертво,
        процес не зависне: ми просто повертаємо TimeoutError і скидаємо стан.
        """
        box: dict[str, Any] = {}

        def runner() -> None:
            try:
                box["value"] = fn()
            except BaseException as exc:  # noqa: BLE001 — помилку перехопимо назовні
                box["error"] = exc

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError(f"{label} не відповів за {timeout:.0f} с — запит перервано.")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    # ---------- Валідатор протоколу відповіді ----------

    @staticmethod
    def _last_user_text(history: list[types.Content]) -> str:
        """Остання репліка КОРИСТУВАЧА з історії (для перевірки, чи просили дію).

        Повідомлення «РЕЗУЛЬТАТ ДІЇ ...» — це наш власний вивід, а не запит
        користувача, тому їх пропускаємо.
        """
        for msg in reversed(history or []):
            if getattr(msg, "role", "") != "user":
                continue
            chunks: list[str] = []
            for part in (getattr(msg, "parts", None) or []):
                text = getattr(part, "text", None)
                if isinstance(text, str) and text.strip():
                    chunks.append(text.strip())
            if not chunks:
                continue
            joined = chunks[-1]
            if joined.startswith("РЕЗУЛЬТАТ"):
                continue
            return joined
        return ""

    def _reply_protocol_ok(self, text: str) -> bool:
        """Чи відповідь моделі відповідає протоколу дій.

        Використовується як validator у router.chat: якщо відповідь непридатна
        (наприклад, модель відповіла «Готово, сер», нічого не виконавши),
        ройтер переходить до наступного бекенду замість того, щоб збрехати
        користувачу.

        Підтримуються обидва іменники протоколу:
          {"action": ..., "params": {...}, "reply": ...}
          {"thought": ..., "tool": ..., "args": {...}, "say": ...}

        Правило: порожній `tool`/`action` дозволений (це «просто репліка»), АЛЕ
        якщо при цьому репліка — фальшиве «Готово, сер» і запит вимагав дії,
        відповідь НЕ приймається: спершу реальна дія, потім «готово».
        """
        raw = (text or "").strip()
        if not raw:
            return False
        # Шум/ігнор — це не помилка протоколу, це штатна відповідь.
        if _is_ignore_text(raw):
            return True

        data = _extract_json(raw)
        if not isinstance(data, dict):
            # Не JSON — звичайна репліка (можливо, розмова).
            # Фальшиве «Готово, сер» без дії — не приймаємо.
            if _is_fake_completion(raw) and self._request_wants_action():
                self._validator_rejected_fake = True
                return False
            return True

        tool = str(
            data.get("tool") or data.get("action") or data.get("name") or ""
        ).strip()
        say = str(
            data.get("say") or data.get("reply") or data.get("message")
            or data.get("text") or ""
        ).strip()

        if tool.lower() == "none":
            tool = ""
        if not tool:
            # Дії немає — це має бути чесна репліка, а не «гаразд, усе зроблено».
            if _is_fake_completion(say) and self._request_wants_action():
                self._validator_rejected_fake = True
                return False
            return True
        # Дія є — протокол у порядку (аргументи приведе до JSON-парсер у parse_action).
        return True

    def _request_wants_action(self) -> bool:
        """Чи останній запит користувача вимагав реальної дії (а не розмови).

        Для голосового вводу вважаємо, що дія потрібна: користувач говорив
        агенту, а не просто наговорив у порожнечу.

        Якщо в цьому ж ході вже виконано хоча б одну дію — «Готово, сер» вже
        чесне: дія щойно відбулася. Тоді перевірка не спрацьовує.
        """
        if getattr(self, "_turn_actions_done", 0) > 0:
            return False
        if getattr(self, "_current_turn_kind", "text") != "text":
            return True
        try:
            with self._history_lock:
                last = self._last_user_text(list(self.history))
        except Exception:
            last = ""
        if not last:
            return False
        return _looks_like_action_request(last)

    def _generate(self, history: list[types.Content]) -> str:
        """Один виклик моделі через маршрутизатор (без стріму: нам потрібен цілісний JSON).

        Маршрутизатор сам перемикається з Gemini на OmniRoute/NIM/Ollama,
        якщо основний API недоступний або немає інтернету.
        """
        cfg = self._configs[self._cfg_idx]
        system = getattr(cfg, "system_instruction", "") or ""
        temperature = getattr(cfg, "temperature", None)
        temperature = 0.35 if temperature is None else float(temperature)
        max_tokens = int(getattr(cfg, "max_output_tokens", None) or 2048)
        self._validator_rejected_fake = False
        try:
            reply = self.router.chat(
                history,
                system=system,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=FALLBACK_CALL_TIMEOUT,
                validator=self._reply_protocol_ok,
            )
        except model_router.BackendUnavailable as exc:
            # Усі бекенди відповіли фальшивим «Готово, сер» без дії.
            # Не здаємось: робимо один виправний запит із жорстким вказівками.
            if self._validator_rejected_fake:
                self._validator_rejected_fake = False
                _log("СИСТЕМА", "Модель відповіла «готово» без дії — виправляю запит.")
                return self._retry_after_fake(history, system, temperature, max_tokens)
            # Логуємо реальний текст винятку (тип + повідомлення), щоб було
            # видно справжню причину обриву, а не «Сталася помилка».
            _log("СИСТЕМА", f"Жодна модель не відповіла [{type(exc).__name__}]: {exc}")
            raise
        except Exception as exc:
            _log("СИСТЕМА", f"Помилка запиту до моделі [{type(exc).__name__}]: {exc}")
            raise
        return reply.text

    def _retry_after_fake(
        self,
        history: list[types.Content],
        system: str,
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Повторний запит після фальшивого «Готово, сер» без дії.

        Додаємо жорстку інструкцію («поверни реальний JSON з дією або чесну
        відмову») і просимо модель ще раз. Валідатор на цьому проході м'який:
        якщо модель і після виправлення відмовляється — краще чесне «не знайшов
        команду», ніж виняток BackendUnavailable.
        """
        correction = _NO_ACTION_CORRECTION.replace("{ADDRESS}", ADDRESS)
        retry_history = list(history) + [
            types.Content(role="user", parts=[types.Part.from_text(text=correction)])
        ]
        try:
            reply = self.router.chat(
                retry_history,
                system=system,
                temperature=0.2,
                max_tokens=max_tokens,
                timeout=FALLBACK_CALL_TIMEOUT,
            )
        except Exception as exc:
            _log("СИСТЕМА", f"Виправний запит не вдався: {exc}")
            # Чесна відмова краще за виняток: користувач побачить зрозумілу репліку.
            return json.dumps({
                "action": "none",
                "params": {},
                "reply": f"Не знайшов команду для цього, {ADDRESS}.",
            }, ensure_ascii=False)
        return reply.text

    def _call_with_config(self, history: list[types.Content], cfg: types.GenerateContentConfig) -> str:
        """Один виклик моделі з конкретним конфігом (для фонових проходів)."""
        if self.client is not None:
            try:
                resp = self.router.gemini_generate(history, cfg)
                return getattr(resp, "text", "") or ""
            except Exception:
                pass
        # Фолбек на Ollama / OmniRoute / NIM, якщо Gemini недоступний.
        reply = self.router.chat(
            history,
            system=getattr(cfg, "system_instruction", "") or "",
            temperature=float(getattr(cfg, "temperature", None) or 0.25),
            max_tokens=int(getattr(cfg, "max_output_tokens", None) or 1500),
            timeout=API_CALL_TIMEOUT,
        )
        return reply.text

    def _call_model(self, history: list[types.Content]) -> str:
        """Виклик моделі під жорстким таймаутом на весь ланцюг (FALLBACK_CALL_TIMEOUT).

        Gemini сам обмежений своїм HTTP-таймаутом у 10 с; різниця потрібна
        лише офлайн-фолбеку (Ollama), щоб він встиг завантажити модель.
        """
        if not self._configs:
            self._build_configs()
        if not self._configs:
            raise RuntimeError("Не вдалося зібрати конфігурацію моделі.")
        self._ensure_configs()
        return self._with_timeout(
            lambda: self._generate(history),
            FALLBACK_CALL_TIMEOUT,
            "Модель",
        )

    # ---------- Історія ----------

    def _append_model(self, text: str) -> None:
        with self._history_lock:
            self.history.append(types.Content(
                role="model",
                parts=[types.Part.from_text(text=text or "Готово.")],
            ))

    def _compact_history(self) -> None:
        """Легша фраза: замінює важкі аудіо/скріншот байти на текстові мітки та обмежує довжину."""
        with self._history_lock:
            for msg in self.history[:-2]:
                new_parts = []
                changed = False
                for p in (msg.parts or []):
                    inline = getattr(p, "inline_data", None)
                    if inline is not None:
                        mime = getattr(inline, "mime_type", "") or ""
                        if mime.startswith("audio/"):
                            new_parts.append(types.Part.from_text(text="[попередня голосова команда]"))
                            changed = True
                            continue
                        if mime.startswith("image/"):
                            new_parts.append(types.Part.from_text(text="[попередній скріншот]"))
                            changed = True
                            continue
                    new_parts.append(p)
                if changed:
                    try:
                        msg.parts = new_parts
                    except Exception:
                        pass

            if len(self.history) > MAX_HISTORY_MESSAGES:
                del self.history[:-MAX_HISTORY_MESSAGES]
                # Історія має починатися з репліки користувача.
                while self.history and self.history[0].role == "model":
                    del self.history[0]

    # ---------- Виконання дій (паралельно, де безпечно) ----------

    def _run_actions(
        self,
        actions: list[dict[str, Any]],
    ) -> tuple[list[tuple[str, dict[str, Any]]], list[types.Part]]:
        """Виконує набір дій від моделі.

        Незалежні читання (`PARALLEL_SAFE_TOOLS`) виконуються одночасно у потоці —
        це помітно пришвидшує багатокрокові задачі. Дії, що змінюють стан системи
        (миша, клавіатура, файли, PowerShell, зміна коду), виконуються послідовно
        в порядку моделі — щоб не було гонок.

        Returns:
            (список (назва, результат) у порядку дій, медіа-вкладення).
        """
        results: list[tuple[str, dict[str, Any]] | None] = [None] * len(actions)
        media_parts: list[types.Part] = []

        parallel_idx = [i for i, a in enumerate(actions) if a["action"] in PARALLEL_SAFE_TOOLS]
        seq_idx = [i for i, a in enumerate(actions) if a["action"] not in PARALLEL_SAFE_TOOLS]

        # 1) Незалежні дії — паралельно.
        if len(parallel_idx) > 1:
            try:
                with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_WORKERS, len(parallel_idx))) as pool:
                    futures = {
                        pool.submit(self._exec_tool, actions[i]["action"], actions[i]["params"]): i
                        for i in parallel_idx
                    }
                    for fut in futures:
                        i = futures[fut]
                        try:
                            res = fut.result()
                        except Exception as exc:
                            res = {"status": "error", "error": str(exc)}
                        results[i] = (actions[i]["action"], res)
            except Exception as exc:
                _log("СИСТЕМА", f"Паралельні дії не вдалося виконати: {exc}")
        elif parallel_idx:
            i = parallel_idx[0]
            results[i] = (actions[i]["action"], self._exec_tool(actions[i]["action"], actions[i]["params"]))

        # 2) Дії, що змінюють стан — послідовно.
        for i in seq_idx:
            act = actions[i]
            try:
                res = self._exec_tool(act["action"], act["params"])
            except Exception as exc:
                res = {"status": "error", "error": str(exc)}
            results[i] = (act["action"], res)
            media = self._take_media()
            if media:
                media_parts.extend(media)

        if not media_parts:
            media = self._take_media()
            if media:
                media_parts.extend(media)

        return [(r[0], r[1]) for r in results if r is not None], media_parts

    # ---------- Сонний режим: детектор пробудження ----------

    def detect_wake_trigger(self, wav_bytes: bytes) -> str:
        """Перевіряє, чи запис містить тригер пробудження.

        Поки агент спить, мікрофон шле тільки «легкі» фрази — і кожна з них
        перевіряється тут. Повертає розпізнану фразу-тригер або "" (не тригер).

        Це єдиний звернення до моделі в сонному режимі: воно робиться лише
        тоді, коли користувач справді щось сказав (фоновий шум до моделі не йде).
        """
        if not wav_bytes:
            return ""
        try:
            parts = [
                types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                types.Part.from_text(text="Запис із мікрофона в сонному режимі. Чи це тригер пробудження?"),
            ]
            history = [types.Content(role="user", parts=parts)]
            reply = self.router.chat(
                history,
                system=_WAKE_SYS,
                temperature=0.0,
                max_tokens=120,
                timeout=float(os.getenv("JARVIS_WAKE_TIMEOUT", "8")),
            )
            data = _extract_json(reply.text or "")
            if isinstance(data, dict) and bool(data.get("wake")):
                return str(data.get("phrase") or "").strip() or "пробудження"
        except Exception:
            return ""
        return ""

    # ---------- Основний хід ----------

    def run_turn(self, user_parts: list[types.Part], kind: str = "text", text_payload: str = "") -> str:
        """Обробляє один запит користувача: модель -> JSON -> дії -> фінальна відповідь.

        Гарантія: незалежно від того, чи модель відповіла, впала чи зависла,
        finally-блок повертає стан у режим очікування.
        """
        final_reply = ""
        self._current_turn_kind = kind
        self._turn_actions_done = 0
        with self._history_lock:
            start = len(self.history)
        try:
            # Остання репліка користувача — єдина доказ згоди для надсилання листів.
            google_services.begin_turn(text_payload)
            with self._history_lock:
                self.history.append(types.Content(role="user", parts=user_parts))
            turn_start = time.time()

            for step in range(MAX_STEPS):
                if time.time() - turn_start > TURN_TIMEOUT:
                    _log("СИСТЕМА", "Час ходу вичерпано — зупиняюсь.")
                    final_reply = final_reply or f"Зупинився на часі, {ADDRESS}."
                    break

                with self._history_lock:
                    snapshot = list(self.history)
                raw = self._call_model(snapshot)

                # Фоновий шум ігноруємо ЛИШЕ після другої спроби: спочатку просимо
                # модель переслухати запис — реальні команди не мають губитися.
                # Для фото з камери це не має сенсу — там шуму немає.
                if kind in ("audio", "auto_audio") and step == 0:
                    resolved = self._resolve_ignore(raw, user_parts)
                    if resolved is None:
                        self._on_ignore()
                        with self._history_lock:
                            del self.history[start:]
                        return ""
                    raw = resolved

                parsed = parse_action(raw)
                self._log_heard(raw)
                if parsed is None:
                    # Модель не повернула JSON — вважаємо це звичайною реплікою.
                    reply = _strip_ignore_tokens(raw.strip())
                    self._append_model(raw)
                    final_reply = reply
                    break

                self._append_model(raw)
                actions = parsed["actions"]
                reply = parsed["reply"]

                if not actions:
                    final_reply = _strip_ignore_tokens(reply)
                    # Фінальна перевірка чесності: модель сказала «готово»,
                    # але жодного інструмента не викликала, а запит вимагав дії.
                    # Краще чесна відмова, ніж брехня.
                    if (
                        final_reply
                        and _is_fake_completion(final_reply)
                        and self._request_wants_action()
                    ):
                        _log("СИСТЕМА", "Відповідь без дії — замінюю на чесну відмову.")
                        final_reply = f"Не знайшов команду для цього, {ADDRESS}."
                    break

                # Дії: незалежні — одночасно, реста — по черзі.
                self._apply_actions(actions)
                self._turn_actions_done += len(actions)

                # Фонова команда: результат прийнято в роботу — повертаємо
                # коротке підтвердження одразу, не чекаючи завершення задачі
                # й не витрачаючи ще один запит до моделі.
                if any(a["action"] in BACKGROUND_ACTIONS for a in actions):
                    final_reply = _strip_ignore_tokens(reply) or "Прийнято в роботу."
                    break

                # Після завершення роботи агента продовжувати хід не має сенсу:
                # HUD закривається, а модель не повинна встигати виконати ще дії.
                if any(a["action"] == "shutdown_jarvis" for a in actions):
                    final_reply = final_reply or reply
                    break
            else:
                msg = f"Досягнуто ліміт кроків для однієї задачі, {ADDRESS}."
                _log("СИСТЕМА", msg)
                final_reply = final_reply or msg

            self._compact_history()

            # Хід діалогу зберігаємо у JSON, щоб контекст жив між запусками.
            _save_history_turn(
                text_payload if kind == "text" else f"[{kind}]",
                final_reply,
            )

            if final_reply:
                self._on_reply(final_reply)

            # Автовитяг фактів — у фоні, щоб не гальмувати відповідь.
            # Але не частіше, ніж раз на AUTOMA_MIN_INTERVAL: інакше цей
            # фоновий запит конкурує з основним ходом за квоту моделі.
            if kind == "text" and text_payload and self.client is not None:
                now = time.time()
                if now - _autolearn_last >= AUTOMA_MIN_INTERVAL:
                    _autolearn_last = now
                    threading.Thread(
                        target=_autolearn_extract,
                        args=(self.client, text_payload, final_reply),
                        daemon=True,
                    ).start()

            return final_reply

        except TimeoutError as exc:
            with self._history_lock:
                del self.history[start:]
            _log("СИСТЕМА", str(exc))
            final_reply = f"Модель не відповіла вчасно, {ADDRESS}. Спробуйте ще раз."
            self._on_reply(final_reply)
            return final_reply
        except Exception as exc:
            with self._history_lock:
                del self.history[start:]  # невдалий запит не тягнемо в наступні
            _log("СИСТЕМА", f"Помилка API [{type(exc).__name__}]: {exc}")
            if isinstance(exc, model_router.BackendUnavailable):
                # Жодна модель не відповіла — кажемо правду: без локального
                # фолбеку (OmniRoute/Ollama) асистент не працює офлайн.
                final_reply = (
                    f"Жодна модель не відповіла, {ADDRESS} — запустіть OmniRoute або Ollama."
                )
            else:
                final_reply = f"Сталася помилка під час роботи, {ADDRESS}."
            self._on_reply(final_reply)
            return final_reply
        finally:
            # Гарантоване скидання стану: зайнятість і статус «АНАЛІЗУЮ...»
            # повертаються у режим очікування навіть при помилці чи таймауті.
            try:
                self._compact_history()
            except Exception:
                pass
            # Фоновий аудит себе: раз на кілька ходів Джарвіс переглядає
            # власний код і, якщо знайде реальну прогалину, запропонує правку.
            try:
                self._maybe_auto_improve()
            except Exception:
                pass
            try:
                self._on_finish()
            except Exception:
                pass

    # ---------- Автономне саморозвиток ----------

    @staticmethod
    def _log_heard(raw: str) -> None:
        """Пише в журнал, що модель почула в записі (поле "heard" — не озвучується)."""
        try:
            data = _extract_json(raw or "")
            if isinstance(data, dict):
                heard = str(data.get("heard") or "").strip()
                if heard:
                    _log("СИСТЕМА", f"🎙 Почув: {heard[:160]}")
        except Exception:
            pass

    def _apply_actions(self, actions: list[dict[str, Any]]) -> None:
        """Виконує дії та додає їхні результати (і медіа) в історію."""
        action_results, media_parts = self._run_actions(actions)
        with self._history_lock:
            for name, result in action_results:
                try:
                    result_text = json.dumps(result, ensure_ascii=False)[:3000]
                except Exception:
                    result_text = str(result)[:3000]
                self.history.append(types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=f"РЕЗУЛЬТАТ ДІЇ {name}: {result_text}")],
                ))
            if media_parts:
                self.history.append(types.Content(role="user", parts=media_parts))

    def _resolve_ignore(self, raw: str, user_parts: list[types.Part]) -> str | None:
        """Розбирається з відповіддю «це шум».

        Якщо модель повернула чистий [IGNORE] (або JSON із reply="[IGNORE]") —
        просимо її переслухати запис ще раз. Повертає відповідь для обробки
        або None, якщо запис справді порожній.
        """
        candidate = (raw or "").strip()
        parsed = parse_action(candidate)
        reply = parsed["reply"] if parsed else candidate
        if not _is_ignore_text(reply):
            return candidate
        retried = self._retry_after_ignore(user_parts)
        if retried is None:
            return None
        parsed2 = parse_action(retried)
        reply2 = parsed2["reply"] if parsed2 else retried.strip()
        if _is_ignore_text(reply2):
            return None
        return retried

    def _retry_after_ignore(self, user_parts: list[types.Part]) -> str | None:
        """Друга спроба після [IGNORE]: модель переслуховує запис увічливішому режимі.

        Раніше ми одразу закривали мікрофон — і реальні команди («скажи щось»,
        «відкрий блокнот») губилися разом із шумом. Тепер ми даємо моделі ще
        один шанс розібрати запис; відкидаємо лише тоді, коли й друга спроба
        повернула чистий [IGNORE].

        Returns:
            Нова відповідь моделі або None, якщо запис справді порожній.
        """
        try:
            retry_parts = list(user_parts) + [types.Part.from_text(text=_IGNORE_RETRY_PROMPT)]
            with self._history_lock:
                history = list(self.history[:-1]) if self.history else []
            history.append(types.Content(role="user", parts=retry_parts))
            raw = self._call_model(history)
        except Exception as exc:
            _log("СИСТЕМА", f"Повторне прослуховування не вдалося: {exc}")
            return None
        raw = (raw or "").strip()
        if not raw or _is_ignore_text(raw):
            return None
        # Діагностика: що саме модель почула (поле "heard" — у журнал, не в голос).
        try:
            data = _extract_json(raw)
            if isinstance(data, dict):
                heard = str(data.get("heard") or "").strip()
                if heard:
                    _log("СИСТЕМА", f"🎙 Почув: {heard[:160]}")
        except Exception:
            pass
        _log("СИСТЕМА", "🎙 Перше прослуховування здалося шумом — перепрослухав, є команда.")
        return raw

    def _wait_idle(self, timeout: float = 60.0) -> bool:
        """Чекає, поки агент звільниться (для фонових дій, що показують діалог)."""
        deadline = time.time() + max(0.0, timeout)
        while time.time() < deadline:
            if not self._is_busy():
                return True
            time.sleep(0.5)
        return not self._is_busy()

    def _maybe_auto_improve(self) -> None:
        """Після N ходів запускає фоновий прохід самовдосконалення (не блокуючи відповідь)."""
        if AUTO_IMPROVE_TURNS <= 0:
            return
        with self._auto_lock:
            self._turns += 1
            due = self._turns % AUTO_IMPROVE_TURNS == 0
            if due and (time.time() - self._last_auto_improve) >= AUTO_IMPROVE_COOLDOWN:
                self._last_auto_improve = time.time()
        if due:
            threading.Thread(target=self._auto_improve_pass, daemon=True).start()

    def _auto_improve_pass(self) -> None:
        """Фоновий «аудит себе»: читає власний код і, якщо знайдеться реальна прогалина,
        вносить мінімальну правку через self_evolve_code (з підтвердженням користувача).

        Жодного доступу до _protected_core: усі зміни йдуть через інструмент,
        який сам перевіряється охоронцем guard.py.
        """
        tools = {n: self.tool_map[n] for n in ("self_read_code", "self_evolve_code") if n in self.tool_map}
        if not tools:
            return
        try:
            cfg = types.GenerateContentConfig(
                system_instruction=_AUTO_IMPROVE_SYS.replace("__CATALOG__", _tool_catalog(tools)),
                temperature=0.25,
                max_output_tokens=1500,
            )
        except Exception as exc:
            _log("СИСТЕМА", f"Саморозвиток: не вдалося зібрати конфіг — {exc}")
            return

        history: list[types.Content] = [
            types.Content(role="user", parts=[types.Part.from_text(text=_AUTO_IMPROVE_TASK)])
        ]

        for _ in range(AUTO_IMPROVE_MAX_STEPS):
            try:
                raw = self._with_timeout(
                    lambda: self._call_with_config(history, cfg),
                    API_CALL_TIMEOUT,
                    "Саморозвиток",
                )
            except Exception as exc:
                _log("СИСТЕМА", f"Саморозвиток: модель не відповіла — {exc}")
                return

            parsed = parse_action(raw or "")
            if not parsed:
                break
            history.append(types.Content(role="model", parts=[types.Part.from_text(text=raw or "")]))
            actions = parsed["actions"]
            if not actions:
                break

            for act in actions:
                name = act["action"]
                if name not in tools:
                    continue
                # Не смикати користувача діалогом, поки він говорить з Джарвісом.
                if not self._wait_idle(60.0):
                    _log("СИСТЕМА", "Саморозвиток: відкладено — агент зайнятий.")
                    return
                try:
                    result = self._exec_tool(name, act["params"])
                except Exception as exc:
                    result = {"status": "error", "error": str(exc)}
                try:
                    result_text = json.dumps(result, ensure_ascii=False)[:2000]
                except Exception:
                    result_text = str(result)[:2000]
                history.append(types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=f"РЕЗУЛЬТАТ {name}: {result_text}")],
                ))
                if name == "self_evolve_code" and isinstance(result, dict) and result.get("status") == "ok":
                    _log("СИСТЕМА", "Саморозвиток: внесено нову правку в код.")
                    return

    # ---------- Автономна рефлексія (вікно роздумів) ----------

    def reflect(self, context_prompt: str, memory: str = "") -> str:
        """Легка рефлексія: варто заговорити першою?

        Повертає репліку (1–2 речення) або токен "[SILENCE]", якщо приводу немає.
        Жодних дій не виконується — це лише рішення «говорити чи мовчати».
        """
        prompt = (context_prompt or "").strip()
        if not prompt:
            return "[SILENCE]"
        if memory:
            prompt += "\n\nУРИВОК З ПАМ'ЯТІ:\n" + memory.strip()

        try:
            cfg = types.GenerateContentConfig(
                system_instruction=_REFLECTION_SYS,
                temperature=0.7,
                max_output_tokens=200,
            )
        except Exception as exc:
            _log("СИСТЕМА", f"Рефлексія: не вдалося зібрати конфіг — {exc}")
            return "[SILENCE]"

        history: list[types.Content] = [
            types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
        ]
        try:
            raw = self._with_timeout(
                lambda: self._call_with_config(history, cfg),
                _REFLECTION_TIMEOUT,
                "Рефлексія",
            )
        except Exception as exc:
            _log("СИСТЕМА", f"Рефлексія: модель не відповіла — {exc}")
            return "[SILENCE]"

        raw = (raw or "").strip()
        if not raw:
            return "[SILENCE]"

        data = _extract_json(raw)
        if isinstance(data, dict):
            speak = bool(data.get("speak"))
            reply = str(data.get("reply") or "").strip()
            if not speak or not reply:
                return "[SILENCE]"
            return reply

        # Модель відповіла просто текстом: це вже репліка — але тільки якщо
        # це не службовий токен мовчанки.
        if _is_ignore_text(raw) or raw.upper().startswith("[SILENCE]"):
            return "[SILENCE]"
        return raw

    # ---------- Діагностика ----------

    def ping(self) -> float:
        """Швидка перевірка зв'язку з моделлю. Повертає час відповіді у секундах."""
        t0 = time.time()

        def call() -> str:
            if self.client is not None:
                resp = self.router.gemini_generate(
                    "Відповідай одним словом: так",
                    types.GenerateContentConfig(max_output_tokens=20),
                )
                return getattr(resp, "text", "") or ""
            reply = self.router.chat(
                [{"role": "user", "content": "Відповідай одним словом: так"}],
                max_tokens=20,
                timeout=API_CALL_TIMEOUT,
            )
            return reply.text

        try:
            text = self._with_timeout(call, API_CALL_TIMEOUT, "Модель")
            _log("СИСТЕМА", f"Пінг моделі: {time.time() - t0:.1f} с (відповідь: {text.strip()[:20]})")
        except Exception as exc:
            _log("СИСТЕМА", f"Пінг не вдався за {time.time() - t0:.1f} с: {exc}")
        return time.time() - t0
