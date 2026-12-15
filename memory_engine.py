"""Легкий локальний рушій пам'яті J.A.R.V.I.S. (тільки стандартна бібліотека).

Відповідає за три речі:

1. `jarvis_archive.jsonl` — ПОВНИЙ архів діалогів (JSONL). Нічого не губиться:
   навіть коли live-історія обрізається до MAX_HISTORY_MESSAGES, архів лишається.
2. `jarvis_memory.json` — структурована пам'ять із розділами:
   * `facts` — факти про користувача, пристрої, проєкти, вподобання;
   * `learned_rules` — правила самовдосконалення (з виправлень користувача й помилок дій);
   * `shortcuts` — перевірені робочі команди/шляхи, які успішно спрацювали.
3. Локальний пошук `retrieve_relevant_context()` — швидкий (<5 мс) пошук
   релевантних спогадів під конкретний запит, без будь-якого звернення до моделі.

Модуль не має залежностей від brain.py/HUD: його можна імпортувати окремо.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
from collections import deque
from typing import Any, Callable, Iterable

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))

MEMORY_PATH = os.getenv("JARVIS_MEMORY", os.path.join(_BASE_DIR, "jarvis_memory.json"))
ARCHIVE_PATH = os.getenv("JARVIS_ARCHIVE", os.path.join(_BASE_DIR, "jarvis_archive.jsonl"))

# Ліміти, щоб файли не росли нескінченно.
MAX_ARCHIVE_WINDOW = 2000   # скільки останніх ходів тримаємо у вікні пошуку
MAX_FACTS = 800
MAX_RULES = 300
MAX_SHORTCUTS = 300
MAX_CONTEXT_CHARS = 2200    # межа довжини блоку, який йде в промпт
ARCHIVE_MATCH_CHARS = 340   # скільки символів показувати з архівного збігу

_TOKEN_RE = re.compile(r"[a-zA-Zа-яА-ЯіїєґІЇЄҐ0-9_]+")

# Найпростіші закінчення українських слів — для стемінгу «на ходу»:
# шукаємо збіги за коріннями, а не за повними словами.
_SUFFIXES = (
    "ими", "ами", "ями", "ові", "ею", "ою", "ешь", "ете", "ать", "ять",
    "исы", "ыла", "ыло", "ыли", "ій", "ий", "ів", "ах", "ям", "ем", "ім",
    "ти", "тись", "тесь", "еть", "оить", "ає", "яє", "ся", "сь",
)

_STOPWORDS = frozenset(
    """
    і в на з до за що як але або це той та ці той такий же який яка яке які
    він вона воно вони ми ви мені тебе нам вам його її їх мій твій наш ваш
    не ні так але отак отже ну бо де коли у в з про для під над без від
    дуже теж тільки дещо щоб якщо тож ніж або ані ким кого кому
    the a an and or of to in on for with is are was were be this that it
    """.split()
)

# Невеликі синоніми: розширюють запит, щоб «нічого не знайшлося» через
# різні слова-носії («ноутбук» ↔ «комп'ютер»).
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "комп'ютер": ("ноутбук", "пк", "машина", "пристрій", "dell"),
    "ноутбук": ("комп'ютер", "dell", "g15", "машина"),
    "пк": ("комп'ютер", "ноутбук"),
    "помилка": ("error", "баг", "невдача", "збій", "помилка"),
    "error": ("помилка", "збій", "баг"),
    "правило": ("rule", "урок", "правило", "навичка"),
    "пам'ять": ("память", "memory", "факт", "архів"),
    "файл": ("file", "документ", "файл"),
    "папка": ("folder", "директорія", "каталог", "папка"),
    "пошта": ("лист", "gmail", "email", "пошта"),
    "календар": ("подія", "зустріч", "план", "календар"),
    "погода": ("температура", "дощ", "сніг", "погода"),
    "пароль": ("логін", "авторизація", "пароль", "ключ"),
    "пароль": ("логін", "авторизація", "пароль", "ключ"),
    "завдання": ("задача", "робота", "проблема", "завдання"),
    "проєкт": ("проект", "репозиторій", "проєкт"),
    "код": ("скрипт", "модуль", "код", "python"),
    "запуск": ("відкрити", "старт", "запуск"),
    "фото": ("знімок", "скріншот", "світлина"),
    "скріншот": ("знімок", "екран", "скріншот"),
}


def _now_stamp() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def _today() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _stem(word: str) -> str:
    """Обрізає типові закінчення — груба, але швидка морфологія."""
    if len(word) <= 4:
        return word
    for suf in _SUFFIXES:
        if word.endswith(suf) and len(word) - len(suf) >= 4:
            return word[: -len(suf)]
    return word


def _tokens(text: str) -> list[str]:
    """Токенизація: lowercase + відкидання стоп-слів + стемінг."""
    out: list[str] = []
    for raw in _TOKEN_RE.findall((text or "").lower()):
        if len(raw) < 2 or raw in _STOPWORDS:
            continue
        out.append(_stem(raw))
    return out


def _token_set(text: str) -> set[str]:
    return set(_tokens(text))


def _query_stems(query: str) -> set[str]:
    """Стеми запиту + розширена синонімами (щоб «зайшов» по сусідніх словах)."""
    stems = set(_tokens(query))
    extra: set[str] = set()
    for token in list(stems):
        for alt in _SYNONYMS.get(token, ()):
            extra.update(_tokens(alt))
    return stems | extra


def _norm_key(text: str) -> str:
    """Ключ для дедуплікації: lowercase, без пунктуації, з односправжніми пробілами."""
    t = re.sub(r"[^\w\s]", " ", (text or "").lower())
    return re.sub(r"\s+", " ", t).strip()


def _score(tokens: set[str], qstems: set[str]) -> float:
    """Оцінка релевантності: точний збіг — 2.0, частковий (всередині слова) — 0.7."""
    if not tokens or not qstems:
        return 0.0
    score = 0.0
    for s in qstems:
        if s in tokens:
            score += 2.0
        elif len(s) >= 5:
            for t in tokens:
                if len(t) >= 5 and (s in t or t in s):
                    score += 0.7
                    break
    return score


# ==========================================
# ПРОМПТ КОНСОЛІДАЦІЇ (стисання + саморозвиток)
# ==========================================

_CONSOLIDATE_PROMPT = """Ти — пам'ять персонального асистента J.A.R.V.I.S.
Отримав порцію недавнього діалогу. Твоя задача — компактно закарбувати довготривалі
речі й вивести правила самовдосконалення на випадках помилок.

Поверни ТІЛЬКИ JSON:
{"facts": ["..."], "learned_rules": ["..."], "shortcuts": ["..."]}

Правила:
- facts — лише довготривалі відомості: факти про користувача, пристрої, проєкти,
  вподобання, звички. Без одноразових команд ("відкрий блокнот", "закрий вкладку").
- learned_rules — короткі правила для себе, ВИВЕДЕНІ з виправлень користувача
  або з невдалих дій ("завжди спершу перевіряй, чи вже відкрите вікно", "не називай
  файл без повного шляху"). Без загальних мотивацій на кшталт "бути корисним".
  Якщо виправлень і помилок не було — порожній масив.
- shortcuts — перевірені робочі команди/шляхи/назви застосунків, які реально
  спрацювали в цьому діалозі ("відкрити SoundCloud: ms-settings:appsounds").
  Без гіпотез — лише те, що точно відпрацювало.
- Кожен елемент — одне коротке речення. Без пояснень, тільки JSON."""


class MemoryEngine:
    """Локальний рушій пам'яті: архів діалогів + структуровані розділи + пошук."""

    def __init__(self, memory_path: str | None = None, archive_path: str | None = None) -> None:
        self.memory_path = memory_path or MEMORY_PATH
        self.archive_path = archive_path or ARCHIVE_PATH
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self._archive: deque[dict[str, Any]] = deque(maxlen=MAX_ARCHIVE_WINDOW)
        self._index: list[dict[str, Any]] = []  # кеш пошуку (без архіву)
        self._loaded = False

    # ---------- завантаження / збереження ----------

    def _default_data(self) -> dict[str, Any]:
        return {"facts": [], "learned_rules": [], "shortcuts": []}

    def _load(self) -> None:
        """Читає пам'ять і хвіст архіву (один раз, далі — інкрементально)."""
        if self._loaded:
            return
        with self._lock:
            data: dict[str, Any] | None = None
            if os.path.exists(self.memory_path):
                try:
                    with open(self.memory_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
                except Exception:
                    data = None
            if data is None:
                data = self._default_data()
            for key in ("facts", "learned_rules", "shortcuts"):
                if not isinstance(data.get(key), list):
                    data[key] = []
            self._data = data

            if os.path.exists(self.archive_path):
                try:
                    with open(self.archive_path, "r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                entry = json.loads(line)
                            except Exception:
                                continue
                            if isinstance(entry, dict):
                                entry["tokens"] = _token_set(
                                    f"{entry.get('user', '')} {entry.get('reply', '')}"
                                )
                                self._archive.append(entry)
                except Exception:
                    pass

            self._loaded = True
            self._rebuild_index()

    def _rebuild_index(self) -> None:
        """Перебудовує кеш пошуку для facts/learned_rules/shortcuts."""
        index: list[dict[str, Any]] = []
        for kind in ("facts", "learned_rules", "shortcuts"):
            for item in self._data.get(kind, []) or []:
                if not isinstance(item, dict):
                    continue
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                index.append({
                    "kind": kind,
                    "text": text,
                    "ts": str(item.get("ts") or ""),
                    "tokens": _token_set(text),
                })
        self._index = index

    def _save(self) -> None:
        tmp = self.memory_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.memory_path)

    # ---------- архів діалогів ----------

    def archive_turn(self, user_text: str, reply_text: str) -> None:
        """Додає завершений хід діалогу до повного архіву (JSONL)."""
        user_text = (user_text or "").strip()
        reply_text = (reply_text or "").strip()
        if not user_text and not reply_text:
            return
        entry = {
            "ts": _now_stamp(),
            "user": user_text[:1500],
            "reply": reply_text[:2000],
        }
        try:
            with self._lock:
                self._load()
                line = json.dumps(entry, ensure_ascii=False)
                with open(self.archive_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                entry["tokens"] = _token_set(f"{entry['user']} {entry['reply']}")
                self._archive.append(entry)
        except Exception:
            pass

    def archive_tail(self, count: int = 6) -> list[dict[str, Any]]:
        """Останні N ходів із архіву (для консолідації)."""
        with self._lock:
            self._load()
            return [dict(e) for e in list(self._archive)[-max(1, count):]]

    # ---------- структуровані розділи ----------

    def add_fact(self, text: str) -> dict[str, Any]:
        """Додає факт без дублікатів."""
        text = (text or "").strip()
        if not text:
            return {"status": "error", "error": "Порожній факт."}
        with self._lock:
            self._load()
            key = _norm_key(text)
            for item in self._data["facts"]:
                if not isinstance(item, dict):
                    continue
                other = _norm_key(str(item.get("text") or ""))
                if other == key or (key and other and (key in other or other in key)):
                    return {"status": "ok", "note": "Уже збережено.", "saved": item.get("text")}
            self._data["facts"].append({"text": text, "ts": _today()})
            self._data["facts"] = self._data["facts"][-MAX_FACTS:]
            self._save()
            self._rebuild_index()
        return {"status": "ok", "saved": text}

    def add_rule(self, text: str) -> dict[str, Any]:
        """Додає правило самовдосконалення (коротке, одне речення)."""
        text = (text or "").strip()
        if not text:
            return {"status": "error", "error": "Порожнє правило."}
        with self._lock:
            self._load()
            key = _norm_key(text)
            for item in self._data["learned_rules"]:
                if not isinstance(item, dict):
                    continue
                if _norm_key(str(item.get("text") or "")) == key:
                    item["hits"] = int(item.get("hits") or 0) + 1
                    self._save()
                    self._rebuild_index()
                    return {"status": "ok", "note": "Таке правило вже було.", "saved": item.get("text")}
            self._data["learned_rules"].append({"text": text, "ts": _today(), "hits": 1})
            self._data["learned_rules"] = self._data["learned_rules"][-MAX_RULES:]
            self._save()
            self._rebuild_index()
        return {"status": "ok", "saved": text}

    def add_shortcut(self, text: str, note: str = "") -> dict[str, Any]:
        """Додає перевірену робочу команду/шлях."""
        text = (text or "").strip()
        if not text:
            return {"status": "error", "error": "Порожній ярлик."}
        if note:
            text = f"{text} — {note.strip()}"
        with self._lock:
            self._load()
            key = _norm_key(text)
            for item in self._data["shortcuts"]:
                if not isinstance(item, dict):
                    continue
                if _norm_key(str(item.get("text") or "")) == key:
                    item["uses"] = int(item.get("uses") or 0) + 1
                    self._save()
                    self._rebuild_index()
                    return {"status": "ok", "note": "Уже відомий ярлик.", "saved": item.get("text")}
            self._data["shortcuts"].append({"text": text, "ts": _today(), "uses": 1})
            self._data["shortcuts"] = self._data["shortcuts"][-MAX_SHORTCUTS:]
            self._save()
            self._rebuild_index()
        return {"status": "ok", "saved": text}

    def record_shortcut(self, command: str, note: str = "") -> dict[str, Any]:
        """Запис перевіреного ярлика (викликається після вдалої дії)."""
        return self.add_shortcut(command, note)

    # ---------- читання ----------

    def sections(self) -> dict[str, list[dict[str, Any]]]:
        with self._lock:
            self._load()
            return {
                "facts": [dict(i) for i in self._data.get("facts", []) if isinstance(i, dict)],
                "learned_rules": [dict(i) for i in self._data.get("learned_rules", []) if isinstance(i, dict)],
                "shortcuts": [dict(i) for i in self._data.get("shortcuts", []) if isinstance(i, dict)],
            }

    def active_rules(self, limit: int = 8) -> str:
        """Активні правила самовдосконалення — короткий блок для промпту."""
        with self._lock:
            self._load()
            rules = [
                str(i.get("text") or "").strip()
                for i in self._data.get("learned_rules", [])
                if isinstance(i, dict) and str(i.get("text") or "").strip()
            ]
        if not rules:
            return ""
        rows = "\n".join(f"- {r}" for r in rules[-max(1, limit):])
        return "АКТИВНІ ПРАВИЛА САМОРОЗВИТКУ (обов'язково дотримуйся):\n" + rows

    # ---------- пошук ----------

    def retrieve_relevant_context(self, user_query: str, limit: int = 5) -> str:
        """Локальний пошук релевантних спогадів під конкретний запит.

        Працює по токенах/коренях слів і синонімах, без звернення до моделі.
        Повертає компактний текстовий блок (порожній рядок, якщо нічого не знайдено).
        """
        qstems = _query_stems(user_query)
        if not qstems:
            return ""
        limit = max(1, int(limit))

        with self._lock:
            self._load()
            index = list(self._index)
            archive = list(self._archive)

        hits: list[tuple[float, str, str]] = []
        for item in index:
            score = _score(item["tokens"], qstems)
            if score >= 2.0:
                hits.append((score, item["kind"], item["text"]))
        for entry in archive:
            score = _score(entry.get("tokens") or set(), qstems)
            if score >= 2.0:
                user = str(entry.get("user") or "").strip()
                reply = str(entry.get("reply") or "").strip()
                snippet = f"{user} → {reply}".strip()[:ARCHIVE_MATCH_CHARS]
                hits.append((score + 0.5, "archive", f"[{entry.get('ts', '')}] {snippet}"))

        if not hits:
            return ""
        hits.sort(key=lambda h: h[0], reverse=True)
        hits = hits[:limit]

        labels = {
            "facts": "факт",
            "learned_rules": "правило",
            "shortcuts": "ярлик",
            "archive": "архів",
        }
        lines: list[str] = []
        used = 0
        for _score_value, kind, text in hits:
            line = f"- [{labels.get(kind, kind)}] {text}"
            if used + len(line) > MAX_CONTEXT_CHARS:
                break
            lines.append(line)
            used += len(line) + 1
        if not lines:
            return ""
        return "РЕЛЕВАНТНІ СПОГАДИ З ПАМ'ЯТІ (використай, але не цитуй списком):\n" + "\n".join(lines)

    def recall(self, query: str, limit: int = 6) -> dict[str, Any]:
        """Пошук по всій пам'яті: факти, правила, ярлики та архів діалогів."""
        qstems = _query_stems(query)
        if not qstems:
            return {"status": "error", "error": "Порожній запит."}
        limit = max(1, int(limit))

        with self._lock:
            self._load()
            index = list(self._index)
            archive = list(self._archive)

        found: list[tuple[float, str, str]] = []
        for item in index:
            score = _score(item["tokens"], qstems)
            if score >= 1.0:
                found.append((score, item["kind"], item["text"]))
        for entry in archive:
            score = _score(entry.get("tokens") or set(), qstems)
            if score >= 1.0:
                user = str(entry.get("user") or "").strip()
                reply = str(entry.get("reply") or "").strip()
                found.append((score, "archive", f"[{entry.get('ts', '')}] {user} → {reply}"[:ARCHIVE_MATCH_CHARS + 120]))

        found.sort(key=lambda h: h[0], reverse=True)
        found = found[:limit]

        labels = {
            "facts": "факт",
            "learned_rules": "правило",
            "shortcuts": "ярлик",
            "archive": "архів",
        }
        results = [
            {"kind": labels.get(kind, kind), "text": text, "score": round(score, 2)}
            for score, kind, text in found
        ]
        text_block = "\n".join(f"- [{r['kind']}] {r['text']}" for r in results)
        return {
            "status": "ok",
            "query": query,
            "count": len(results),
            "results": results,
            "text": text_block,
        }

    # ---------- консолідація та самонавчання ----------

    def consolidate_and_learn(
        self,
        recent_turns: list,
        llm_call_fn: Callable[[str], str],
    ) -> dict[str, Any]:
        """Стискає нові факти без дублікатів і виводить правила з помилок.

        `llm_call_fn(prompt) -> str` — виклик ШВИДКОГО фолбеку (OmniRoute/Ollama),
        щоб не витрачати основну квоту Gemini.
        """
        turns: list[dict[str, Any]] = []
        for item in (recent_turns or [])[-12:]:
            if isinstance(item, dict):
                turns.append({
                    "user": str(item.get("user") or "")[:800],
                    "reply": str(item.get("reply") or "")[:800],
                })
        if not turns:
            return {"status": "skipped", "reason": "Немає нових ходів."}

        transcript = "\n".join(
            f"КОРИСТУВАЧ: {t['user']}\nДЖАРВІС: {t['reply']}" for t in turns
        )
        try:
            raw = llm_call_fn(f"{_CONSOLIDATE_PROMPT}\n\nДІАЛОГ:\n{transcript}")
        except Exception as exc:
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

        data = self._parse_json(raw)
        if not isinstance(data, dict):
            return {"status": "error", "error": "Модель не повернула JSON."}

        added = {"facts": [], "learned_rules": [], "shortcuts": []}
        for fact in data.get("facts") or []:
            res = self.add_fact(str(fact).strip())
            if res.get("status") == "ok" and res.get("saved") and not res.get("note"):
                added["facts"].append(res["saved"])
        for rule in data.get("learned_rules") or []:
            res = self.add_rule(str(rule).strip())
            if res.get("status") == "ok" and res.get("saved") and not res.get("note"):
                added["learned_rules"].append(res["saved"])
        for shortcut in data.get("shortcuts") or []:
            res = self.add_shortcut(str(shortcut).strip())
            if res.get("status") == "ok" and res.get("saved") and not res.get("note"):
                added["shortcuts"].append(res["saved"])

        return {
            "status": "ok",
            "added": added,
            "counts": {k: len(v) for k, v in added.items()},
        }

    @staticmethod
    def _parse_json(raw: str) -> dict[str, Any] | None:
        """Терпий розбір JSON (з ```json обгортками)."""
        if not raw:
            return None
        text = raw.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
            text = text.strip()
        try:
            data = json.loads(text)
            return data if isinstance(data, dict) else None
        except Exception:
            pass
        dec = json.JSONDecoder()
        for idx, ch in enumerate(text):
            if ch != "{":
                continue
            try:
                data, _ = dec.raw_decode(text[idx:])
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
        return None


# ==========================================
# ЄДИНИЙ ЕКЗЕМПЛЯР
# ==========================================

_engine: MemoryEngine | None = None
_engine_lock = threading.Lock()


def get_engine() -> MemoryEngine:
    """Повертає глобальний рушій пам'яті (створюється один раз)."""
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = MemoryEngine()
    return _engine
