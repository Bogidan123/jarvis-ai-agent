"""Маршрутизатор моделей для J.A.R.V.I.S. (ідея з OpenUltron / OpenJarvis).

Ланцюг бекендів за замовчуванням:

1. **Gemini** (`gemini-3.5-flash-lite`) — основний хмарний API.
2. **OmniRoute** (`http://127.0.0.1:20128`) — локальний OpenAI-сумісний шлюз;
   комбо `ultron-free` (NVIDIA Nemotron + OpenRouter `:free`) сам перебирає
   моделі всередині.
3. **NVIDIA NIM** (`https://integrate.api.nvidia.com`) — якщо заданий `NIM_API_KEY`.
4. **Ollama** (`http://localhost:11434`) — офлайн-фолбек, модель `qwen3.5:2b`.

Кожен наступний бекенд береться тільки тоді, коли попередній впав або
недоступний (немає інтернету, шлюз не запущено, модель не відповідає).

Усі секрети й адреси — у `.env`; у коді жодного ключа немає.

Змінні `.env`:

    JARVIS_BACKEND=auto|gemini|omniroute|nim|ollama|offline
    OMNIROUTE_URL=http://127.0.0.1:20128
    OMNIROUTE_MODELS=ultron-free
    OMNIROUTE_API_KEY=            # порожньо для локального шлюзу без auth
    OMNIROUTE_REASONING=none
    OLLAMA_HOST=http://localhost:11434
    OLLAMA_MODEL=qwen3.5:2b
    NIM_HOST=https://integrate.api.nvidia.com
    NIM_API_KEY=nvapi-...
    NIM_MODEL=
    JARVIS_HTTP_TIMEOUT=60
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable


HTTP_TIMEOUT = float(os.getenv("JARVIS_HTTP_TIMEOUT", "60"))
OLLAMA_TIMEOUT = float(os.getenv("JARVIS_OLLAMA_WARMUP_TIMEOUT", "120"))
RETRY_DELAY = float(os.getenv("JARVIS_RETRY_DELAY", "3"))
# Повторюємо лише те, що може пройти за секунди. Квоту (429 RESOURCE_EXHAUSTED)
# не ретраїмо: вона відновлюється за хвилину, а не за 3 секунди.
RETRYABLE = ("500", "502", "503", "504", "UNAVAILABLE", "OVERLOADED", "ECONNRESET")
QUOTA = ("429", "RESOURCE_EXHAUSTED", "RATE_LIMIT", "КВОТА ВИЧЕРПАНА", "QUOTA EXCEEDED")
# Пауза після помилки квоти Gemini: наступні запити одразу йдуть у Ollama,
# не витрачаючи час на завідомо провальний запит до хмари.
GEMINI_COOLDOWN = float(os.getenv("JARVIS_GEMINI_COOLDOWN", "300"))
# Локальні бекенди (Ollama / OmniRoute) тримають модель у пам'яті — це
# економить секунди на кожному запиті.
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "30m")

# Бекенди, яким має сенс віддавати СКОРОЧЕНИЙ системний промпт:
# локальна модель на RTX 3050 не встигає обробити повний «епос» промпту.
LOCAL_BACKENDS = ("ollama", "omniroute")


def gemini_cooldown_remaining() -> float:
    """Скільки секунд лишилось до кінця паузи Gemini (0 — паузи немає)."""
    return max(0.0, _gemini_cooldown_until - time.time())

# Запасні моделі Gemini з надійним JSON-виводом (протокол дій J.A.R.V.I.S.).
# Основна модель з .env може виявитися неактуальною (404 / NOT_FOUND) —
# тоді запит автоматично переходить на наступну зі списку.
GEMINI_FALLBACK_MODELS = "gemini-2.5-flash-lite,gemini-2.5-flash,gemini-3-flash-preview"


class BackendUnavailable(Exception):
    """Бекенд недоступний: переходимо до наступного в ланцюжку."""


@dataclass
class ChatReply:
    """Відповідь моделі разом із інформацією, хто саме відповів."""

    text: str
    backend: str
    model: str


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _is_retryable(exc: BaseException) -> bool:
    """Чи варто повторити запит: тимчасові помилки (5xx, перевантаження, обрив мережі)."""
    text = f"{type(exc).__name__} {exc}".upper()
    if any(marker in text for marker in QUOTA):
        return False  # квота хвилинна — повтор лише витратить час
    return any(marker in text for marker in RETRYABLE)


def _is_quota(exc: BaseException) -> bool:
    """Чи це вичерпання квоти (429 / RESOURCE_EXHAUSTED)."""
    text = f"{type(exc).__name__} {exc}".upper()
    return any(marker in text for marker in QUOTA)


def _is_model_missing(exc: BaseException) -> bool:
    """Чи API каже, що такої моделі немає (404 / NOT_FOUND).

    Саме це найчастіша причина ClientError у Gemini: у запиті названо модель,
    якої в API вже немає (або яка недоступна для ключа).
    """
    text = f"{type(exc).__name__} {exc}".upper()
    return "404" in text or "NOT_FOUND" in text or "MODEL_NOT_FOUND" in text


def _clean_contents(contents: Any) -> list[Any]:
    """Прибирає з історії порожні частини (ще одна часта причина ClientError).

    Google-Genai відхиляє запит, якщо у Content немає жодної частини
    (порожній текст або порожній список parts).
    """
    from google.genai import types as gtypes

    out: list[Any] = []
    for item in contents or []:
        if isinstance(item, dict):
            role = str(item.get("role") or "user")
            parts = item.get("parts") or []
        else:
            role = str(getattr(item, "role", None) or "user")
            parts = getattr(item, "parts", None) or []
        keep = []
        for part in parts:
            text = getattr(part, "text", None)
            if text is not None and not str(text).strip():
                continue
            if text is None and getattr(part, "inline_data", None) is None:
                continue
            keep.append(part)
        if not keep:
            continue
        if role not in ("user", "model"):
            role = "user"
        out.append(gtypes.Content(role=role, parts=keep))
    return out


def _probe_url(url: str, timeout: float = 1.5, headers: dict[str, str] | None = None) -> bool:
    """Швидка перевірка, що сервіс живий (без повного запиту до моделі)."""
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "J.A.R.V.I.S/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except Exception:
        return False


def _post_json(url: str, payload: dict[str, Any], timeout: float, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """POST із JSON-тілом. Усі помилки (мережа, HTTP-коди, JSON) — BackendUnavailable."""
    data = json.dumps(payload).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method="POST", headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise BackendUnavailable(f"HTTP {exc.code} від {url}: {detail}") from exc
    except Exception as exc:
        raise BackendUnavailable(f"{url} недоступний: {exc}") from exc
    try:
        return json.loads(body)
    except Exception as exc:
        raise BackendUnavailable(f"Не JSON від {url}: {exc}") from exc


def history_to_messages(history: Any) -> list[dict[str, str]]:
    """Перетворює історію Gemini (`types.Content`) на список messages OpenAI-формату.

    Приймає і об'єкти з `.role`/`.parts`, і звичайні словники
    `{"role": ..., "content": ...}`.

    Нетекстові вкладення (аудіо, скріншоти) замінюються короткими мітками —
    локальні моделі їх не зрозуміють, а зміст вже є в історії текстом.
    """
    out: list[dict[str, str]] = []
    for item in history or []:
        if isinstance(item, dict):
            role = str(item.get("role") or "user")
            raw_content = item.get("content")
            if isinstance(raw_content, list):
                chunks = [str(c.get("text", "")) if isinstance(c, dict) else str(c) for c in raw_content]
            else:
                chunks = [str(raw_content or "")]
        else:
            role = getattr(item, "role", None) or "user"
            parts = getattr(item, "parts", None) or []
            chunks = []
            for part in parts:
                text = getattr(part, "text", None)
                if text:
                    chunks.append(str(text))
                    continue
                inline = getattr(part, "inline_data", None)
                if inline is not None:
                    mime = getattr(inline, "mime_type", "") or ""
                    if mime.startswith("image/"):
                        chunks.append("[скріншот екрана]")
                    elif mime.startswith("audio/"):
                        chunks.append("[голосова команда]")
        content = "\n".join(c for c in chunks if c).strip()
        if not content:
            continue
        if role == "model":
            role = "assistant"
        elif role not in ("user", "assistant", "system"):
            role = "user"
        out.append({"role": role, "content": content})
    return out


# ==========================================
# БЕКЕНДИ
# ==========================================

def _openai_chat(
    base_url: str,
    model: str,
    system: str,
    messages: list[dict[str, str]],
    *,
    temperature: float,
    max_tokens: int,
    timeout: float,
    api_key: str = "",
    reasoning_effort: str = "",
    backend_name: str = "",
) -> ChatReply:
    """Запит до будь-якого OpenAI-сумісного ендпоїнта (OmniRoute, NIM, vLLM...)."""
    url = base_url.rstrip("/") + "/v1/chat/completions"
    msgs: list[dict[str, str]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.extend(messages)
    body: dict[str, Any] = {
        "model": model,
        "messages": msgs,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = _post_json(url, body, timeout, headers)
    choices = data.get("choices") or []
    if not choices:
        raise BackendUnavailable(f"{backend_name or url}: порожня відповідь (choices=[])")
    msg = choices[0].get("message") or {}
    text = msg.get("content") or ""
    if not text.strip():
        raise BackendUnavailable(f"{backend_name or url}: модель повернула порожній текст")
    return ChatReply(text=text, backend=backend_name or url, model=data.get("model") or model)


def _ollama_chat(
    host: str,
    model: str,
    system: str,
    messages: list[dict[str, str]],
    *,
    temperature: float,
    max_tokens: int,
    timeout: float,
) -> ChatReply:
    """Запит до локального Ollama через нативний /api/chat.

    `think: False` обов'язковий: у Qwen3.5 «роздуми» з'їдають весь бюджет
    токенів і видимий контент приходить порожнім.
    """
    url = host.rstrip("/") + "/api/chat"
    msgs: list[dict[str, str]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.extend(messages)
    body: dict[str, Any] = {
        "model": model,
        "messages": msgs,
        "stream": False,
        "think": False,
        "options": {
            "temperature": temperature,
            "num_predict": max_tokens,
            "num_ctx": int(_env("OLLAMA_NUM_CTX", "16384")),
        },
    }
    data = _post_json(url, body, timeout)
    text = (data.get("message") or {}).get("content") or ""
    if not text.strip():
        raise BackendUnavailable(f"Ollama: модель {model} повернула порожній текст")
    return ChatReply(text=text, backend="ollama", model=data.get("model") or model)


# ==========================================
# МАРШРУТИЗАТОР
# ==========================================

BackendFn = Callable[..., ChatReply]


class ModelRouter:
    """Перемикає моделі за ланцюжком і повертає текст відповіді."""

    def __init__(
        self,
        gemini_client: Any = None,
        gemini_model: str = "",
        *,
        logger: Callable[[str, str], None] | None = None,
    ) -> None:
        self.gemini_client = gemini_client
        self.gemini_model = gemini_model or _env("GEMINI_MODEL", "gemini-3.5-flash-lite")
        self.gemini_models = self._build_gemini_models()
        self._log = logger or (lambda tag, msg: None)
        self._last_backend = "—"
        self.backends: list[tuple[str, BackendFn]] = self._build_backends()

    # ---------- конфігурація ----------

    def _build_gemini_models(self) -> list[str]:
        """Список моделей Gemini: основна + запасні з надійним JSON-виводом."""
        models = [self.gemini_model]
        raw = _env("GEMINI_FALLBACK_MODELS", GEMINI_FALLBACK_MODELS)
        for name in raw.split(","):
            name = name.strip()
            if name and name not in models:
                models.append(name)
        return models

    def gemini_generate(self, contents: Any, config: Any = None, *, model: str = "") -> Any:
        """Викликає Gemini, перебираючи моделі-кандидати.

        Якщо модель недоступна (404 / NOT_FOUND) — береться наступна зі списку,
        а не кидається ClientError назовні. Решта помилок ідуть далі як є.

        Помилка квоти (429 / RESOURCE_EXHAUSTED) ставить cooldown на 5 хвилин:
        наступні запити миттєво йдуть в локальний Ollama, не витрачаючи час
        на завідомо провальний запит до хмари.
        """
        if self.gemini_client is None:
            raise BackendUnavailable("Gemini: клієнт не ініціалізовано (немає ключа).")
        left = gemini_cooldown_remaining()
        if left > 0:
            raise BackendUnavailable(
                f"Gemini: RESOURCE_EXHAUSTED (квота вичерпана) — пауза {left:.0f} с, йду до локальної моделі."
            )
        candidates = [model] if model else self.gemini_models
        last: Exception | None = None
        for name in candidates:
            try:
                return self.gemini_client.models.generate_content(
                    model=name, contents=contents, config=config
                )
            except Exception as exc:
                last = exc
                if _is_quota(exc):
                    self._gemini_cooldown_until = time.time() + GEMINI_COOLDOWN
                    self._log(
                        "СИСТЕМА",
                        f"⚠ Gemini: квота вичерпана ({type(exc).__name__}) — пауза {GEMINI_COOLDOWN:.0f} с, "
                        "наступні запити підуть у локальний Ollama.",
                    )
                    raise BackendUnavailable(
                        f"Gemini: RESOURCE_EXHAUSTED (квота вичерпана): {exc}"
                    ) from exc
                if _is_model_missing(exc):
                    self._log("СИСТЕМА", f"⚠ Модель {name} недоступна ({type(exc).__name__}) — пробую наступну.")
                    continue
                raise
        raise BackendUnavailable(f"Gemini: жодна модель не відповіла ({last})")

    # ---------- конфігурація ----------

    def _build_backends(self) -> list[tuple[str, BackendFn]]:
        mode = _env("JARVIS_BACKEND", "auto").lower() or "auto"
        gemini_fn = self._gemini_backend()
        omni_fn = self._omniroute_backend()
        nim_fn = self._nim_backend()
        ollama_fn = self._ollama_backend()

        if mode == "gemini":
            chain = [("gemini", gemini_fn)]
        elif mode == "omniroute":
            chain = [("omniroute", omni_fn)]
        elif mode == "nim":
            chain = [("nim", nim_fn)]
        elif mode == "ollama":
            chain = [("ollama", ollama_fn)]
        elif mode == "offline":
            chain = [("ollama", ollama_fn)]
        else:  # auto
            # Порядок важливий: спершу хмарний Gemini, потім ЛОКАЛЬНИЙ qwen
            # (він уміє тримати JSON-протокол дій), і лише потім OmniRoute.
            # Комбо ultron-free (nemotron) не виконує інструменти — він просто
            # відповідає «Готово, сер», тому це останній фолбек, а не другий.
            chain = [
                ("gemini", gemini_fn),
                ("ollama", ollama_fn),
                ("omniroute", omni_fn),
                ("nim", nim_fn),
            ]
        return [(name, fn) for name, fn in chain if fn is not None]

    # ---------- окремі бекенди ----------

    def _gemini_backend(self) -> BackendFn | None:
        if self.gemini_client is None:
            return None

        def call(system: str, history: Any, messages: list[dict[str, str]], temperature: float, max_tokens: int, timeout: float) -> ChatReply:
            from google.genai import types as gtypes

            # Gemini отримує оригінальну історію: у ній можуть бути скріншоти
            # й аудіо, які OpenAI-сумісні бекенди не вміють.
            contents = _clean_contents(history or [])
            if not contents:
                contents = [
                    gtypes.Content(role=m["role"], parts=[gtypes.Part.from_text(text=m["content"])])
                    for m in messages
                ]
            cfg = gtypes.GenerateContentConfig(
                system_instruction=system or None,
                temperature=temperature,
                max_output_tokens=max_tokens,
                # Протокол дій — це JSON. response_mime_type гарантує, що
                # модель не залишить «Готово, сер» замість об'єкта з дією.
                response_mime_type="application/json",
            )
            try:
                resp = self.gemini_generate(contents, cfg)
            except BackendUnavailable:
                raise
            except Exception as exc:
                raise BackendUnavailable(f"Gemini: {type(exc).__name__}: {exc}") from exc
            text = getattr(resp, "text", "") or ""
            if not text.strip():
                raise BackendUnavailable("Gemini: порожня відповідь")
            return ChatReply(text=text, backend="gemini", model=self.gemini_model)

        return call

    def _omniroute_backend(self) -> BackendFn | None:
        base = _env("OMNIROUTE_URL", "http://127.0.0.1:20128")
        if not base:
            return None
        model = _env("OMNIROUTE_MODELS", "ultron-free") or "ultron-free"
        api_key = _env("OMNIROUTE_API_KEY")
        effort = _env("OMNIROUTE_REASONING", "none")
        cap = float(_env("JARVIS_OMNIROUTE_TIMEOUT", "45"))

        def call(system: str, history: Any, messages: list[dict[str, str]], temperature: float, max_tokens: int, timeout: float) -> ChatReply:
            return _openai_chat(
                base, model, system, messages,
                temperature=temperature, max_tokens=max_tokens, timeout=min(timeout, cap),
                api_key=api_key, reasoning_effort=effort, backend_name="omniroute",
            )

        return call

    def _nim_backend(self) -> BackendFn | None:
        api_key = _env("NIM_API_KEY")
        if not api_key:
            return None
        base = _env("NIM_HOST", "https://integrate.api.nvidia.com")
        model = _env("NIM_MODEL") or "nvidia/llama-3.1-nemotron-nano-vl-8b-v1"
        cap = float(_env("JARVIS_NIM_TIMEOUT", "45"))

        def call(system: str, history: Any, messages: list[dict[str, str]], temperature: float, max_tokens: int, timeout: float) -> ChatReply:
            return _openai_chat(
                base, model, system, messages,
                temperature=temperature, max_tokens=max_tokens, timeout=min(timeout, cap),
                api_key=api_key, backend_name="nim",
            )

        return call

    def _ollama_backend(self) -> BackendFn | None:
        host = _env("OLLAMA_HOST", "http://localhost:11434")
        model = _env("OLLAMA_MODEL") or _env("OMNIROUTE_LOCAL_FALLBACK", "qwen3.5:2b")
        cap = float(_env("JARVIS_OLLAMA_TIMEOUT", "90"))

        def call(system: str, history: Any, messages: list[dict[str, str]], temperature: float, max_tokens: int, timeout: float) -> ChatReply:
            return _ollama_chat(
                host, model, system, messages,
                temperature=temperature, max_tokens=max_tokens, timeout=min(timeout, cap),
            )

        return call

    # ---------- прогрів локальної моделі ----------

    def warmup(self) -> None:
        """Прогріває Ollama: модель завантажується в пам'ять заздалегідь.

        Без цього перший офлайн-виклик чекає ~90 с на завантаження і
        впирається в таймаут. Прогрів іде тим самим шляхом (/api/chat) і з
        тим самим розміром контексту, що й реальний запит — інакше Ollama
        перезавантажить модель при першому ж зверненні.
        """
        host = _env("OLLAMA_HOST", "http://localhost:11434")
        model = _env("OLLAMA_MODEL") or _env("OMNIROUTE_LOCAL_FALLBACK", "qwen3.5:2b")
        keep = _env("OLLAMA_KEEP_ALIVE", "10m")
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "ok"}],
            "stream": False,
            "think": False,
            "keep_alive": keep,
            "options": {"num_predict": 1, "num_ctx": int(_env("OLLAMA_NUM_CTX", "16384"))},
        }
        try:
            _post_json(host.rstrip("/") + "/api/chat", body, OLLAMA_TIMEOUT)
            self._log("СИСТЕМА", f"🔥 Ollama прогріта: {model} (тримається {keep}).")
        except Exception as exc:
            self._log("СИСТЕМА", f"⚠ Не вдалося прогріти Ollama: {exc}")

    # ---------- основний виклик ----------

    def chat(
        self,
        history: Any,
        *,
        system: str = "",
        temperature: float = 0.35,
        max_tokens: int = 2048,
        timeout: float = 0.0,
        validator: Callable[[str], bool] | None = None,
    ) -> ChatReply:
        """Опитує ланцюг бекендів і повертає першу вдалу відповідь.

        Args:
            validator: Необов'язкова перевірка відповіді. Якщо вона повертає
                False, відповідь вважається непридатною (наприклад, модель
                відповіла «Готово, сер» без жодної дії) — і ройтер переходить
                до наступного бекенду.

        Raises:
            BackendUnavailable: якщо недоступні всі бекенди.
        """
        messages = history_to_messages(history)
        if not messages:
            raise BackendUnavailable("Немає повідомлень для моделі.")
        tmo = timeout or HTTP_TIMEOUT
        errors: list[str] = []
        for name, fn in self.backends:
            reply: ChatReply | None = None
            for attempt in range(2):  # одна повторна спроба на тимчасові помилки
                try:
                    reply = fn(system, history, messages, temperature, max_tokens, tmo)
                    break
                except BackendUnavailable as exc:
                    if attempt == 0 and _is_retryable(exc):
                        self._log("СИСТЕМА", f"↻ {name}: тимчасова помилка, повторюю через {RETRY_DELAY:.1f} с…")
                        time.sleep(RETRY_DELAY)
                        continue
                    errors.append(f"{name}: {exc}")
                    if _is_quota(exc):
                        self._log("СИСТЕМА", f"⚠ {name}: квота вичерпана — переходжу до фолбеку.")
                    else:
                        self._log("СИСТЕМА", f"⚠ {name} недоступний — переходжу до наступного.")
                    break
                except Exception as exc:  # несподівана помилка — теж не ламаємо хід
                    if attempt == 0 and _is_retryable(exc):
                        self._log("СИСТЕМА", f"↻ {name}: {type(exc).__name__}, повторюю через {RETRY_DELAY:.1f} с…")
                        time.sleep(RETRY_DELAY)
                        continue
                    errors.append(f"{name}: {type(exc).__name__}: {exc}")
                    self._log("СИСТЕМА", f"⚠ {name} впав ({type(exc).__name__}) — пробую далі.")
                    break
            if reply is None:
                continue
            if validator is not None:
                try:
                    acceptable = bool(validator(reply.text))
                except Exception:
                    acceptable = True
                if not acceptable:
                    errors.append(f"{name}: відповідь без дії (фальшиве «Готово»)")
                    self._log("СИСТЕМА", f"⚠ {name}: відповідь без дії — переходжу до наступної моделі.")
                    continue
            if self._last_backend != name:
                self._log("СИСТЕМА", f"🧠 Модель: {name} ({reply.model}).")
                self._last_backend = name
            return reply
        raise BackendUnavailable("Жоден бекенд не відповів: " + " | ".join(errors))

    def probe(self) -> dict[str, bool]:
        """Перевіряє, які бекенди реально доступні зараз.

        Використовується при старті, щоб одразу сказати користувачу, чи працює
        локальний фолбек, а не чекати першої помилки в роботі.
        """
        out: dict[str, bool] = {}
        for name, _fn in self.backends:
            if name == "gemini":
                out[name] = self.gemini_client is not None
            elif name == "omniroute":
                base = _env("OMNIROUTE_URL", "http://127.0.0.1:20128")
                out[name] = _probe_url(base + "/")
            elif name == "nim":
                base = _env("NIM_HOST", "https://integrate.api.nvidia.com")
                headers = {"Authorization": f"Bearer {_env('NIM_API_KEY')}"}
                out[name] = _probe_url(base + "/v1/models", headers=headers)
            elif name == "ollama":
                host = _env("OLLAMA_HOST", "http://localhost:11434")
                out[name] = _probe_url(host + "/api/tags")
            else:
                out[name] = False
        return out

    @property
    def last_backend(self) -> str:
        """Назва бекенду, який відповів останнім (для HUD і журналу)."""
        return self._last_backend

    def describe(self) -> dict[str, Any]:
        """Короткий опис конфігурації ланцюжка (без секретів)."""
        return {
            "chain": [name for name, _ in self.backends],
            "gemini_model": self.gemini_model if self.gemini_client is not None else None,
            "gemini_models": list(self.gemini_models) if self.gemini_client is not None else [],
            "omniroute_url": _env("OMNIROUTE_URL", "http://127.0.0.1:20128"),
            "omniroute_model": _env("OMNIROUTE_MODELS", "ultron-free"),
            "ollama_host": _env("OLLAMA_HOST", "http://localhost:11434"),
            "ollama_model": _env("OLLAMA_MODEL") or _env("OMNIROUTE_LOCAL_FALLBACK", "qwen3.5:2b"),
            "nim_configured": bool(_env("NIM_API_KEY")),
        }
