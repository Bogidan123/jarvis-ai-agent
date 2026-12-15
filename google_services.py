"""Gmail (App Password) і Google Calendar (приватне .ics-посилання) для J.A.R.V.I.S.

Ідеї запозичені з OpenUltron (OpenJarvis):
- Gmail читається через IMAP за двомафакторним паролем (App Password);
- календар береться з приватного iCal-посилання (`Secret address in iCal format`),
  тож OAuth-токени не потрібні.

Секрети — тільки в `.env`:
    GMAIL_ADDRESS=...
    GMAIL_APP_PASSWORD=...
    GOOGLE_CALENDAR_ICS=https://calendar.google.com/calendar/ical/.../basic.ics

Жодного секрету в коді немає. Надсилання листів вимагає явної згоди
користувача: чернетка чекає на наступну репліку, і лише вона відправляється.
"""

from __future__ import annotations

import datetime
import email
import imaplib
import os
import re
import smtplib
import threading
import urllib.request
from datetime import date, datetime as dt, timedelta, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any

from dotenv import load_dotenv

try:  # зона часу з TZID у .ics (Europe/Kiev тощо)
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


# ==========================================
# НАЛАШТУВАННЯ
# ==========================================

GMAIL_ADDRESS = ""
GMAIL_APP_PASSWORD = ""
CALENDAR_ICS_URL = ""
CAL_CACHE_TTL = 300  # секунд між завантаженнями .ics

_lock = threading.Lock()
_cal_cache: dict[str, Any] = {"at": 0.0, "events": []}
_pending_draft: dict[str, str] | None = None
_last_utterance = ""


def reload_env() -> None:
    """Перечитує змінні оточення (викликається після load_dotenv у власника)."""
    global GMAIL_ADDRESS, GMAIL_APP_PASSWORD, CALENDAR_ICS_URL
    load_dotenv()
    GMAIL_ADDRESS = (os.getenv("GMAIL_ADDRESS") or "").strip()
    GMAIL_APP_PASSWORD = (os.getenv("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    CALENDAR_ICS_URL = (os.getenv("GOOGLE_CALENDAR_ICS") or "").strip()


reload_env()


# ==========================================
# ЗГОДА КОРИСТУВАЧА (для надсилання листів)
# ==========================================

_YES_RE = re.compile(
    r"^\W*(так|так[иі]|yes|yeah|yep|ok|okay|sure|go ahead|send( it| now)?|"
    r"відправ(и|ий|ити)|надішли|надсилай|haan|bhej do)\b[\s.!,]*$",
    re.I,
)
_NO_RE = re.compile(r"^\W*(ні|ни|нет|no|nope|cancel|stop|don't|не надсилай|відміна)\b", re.I)


def begin_turn(user_text: str) -> None:
    """Запам'ятовує останню репліку користувача.

    Чернетка листа надсилається тільки якщо ця репліка — явне «так».
    Модель не може підробити згоду: вона бачить лише результат інструмента.
    """
    global _last_utterance
    _last_utterance = (user_text or "").strip()


def _user_approved() -> bool:
    return bool(_YES_RE.match(_last_utterance or ""))


def _user_refused() -> bool:
    return bool(_NO_RE.match(_last_utterance or ""))


# ==========================================
# GMAIL
# ==========================================

def _creds() -> tuple[str, str]:
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        raise RuntimeError(
            "Gmail не налаштовано: додай GMAIL_ADDRESS і GMAIL_APP_PASSWORD у .env "
            "(App Password з Google Account → Security → 2-Step Verification)."
        )
    return GMAIL_ADDRESS, GMAIL_APP_PASSWORD


def _decode_header(value: str | None) -> str:
    return str(make_header(decode_header(value or ""))).strip()


def _plain_text(msg: email.message.Message, limit: int = 400) -> str:
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_type() == "text/plain" and not part.get_filename():
            raw = part.get_payload(decode=True) or b""
            body = raw.decode(part.get_content_charset() or "utf-8", "replace")
            return re.sub(r"\s+", " ", body).strip()[:limit]
    return ""


def gmail_check(limit: int = 5) -> dict[str, Any]:
    """Читає непрочитані листи у вхідній Gmail (лише читання, нічого не позначається).

    Args:
        limit: Скільки листів показати (1-10, за замовчуванням 5).
    """
    try:
        addr, pw = _creds()
    except RuntimeError as exc:
        return {"status": "error", "error": str(exc)}
    try:
        limit = max(1, min(int(limit or 5), 10))
        with imaplib.IMAP4_SSL("imap.gmail.com", timeout=20) as imap:
            imap.login(addr, pw)
            imap.select("INBOX", readonly=True)
            _, data = imap.search(None, "UNSEEN")
            ids = data[0].split()
            messages: list[dict[str, str]] = []
            for mid in reversed(ids[-limit:]):
                _, parts = imap.fetch(mid, "(BODY.PEEK[])")
                if not parts or not parts[0] or not isinstance(parts[0][1], (bytes, bytearray)):
                    continue
                msg = email.message_from_bytes(bytes(parts[0][1]))
                messages.append({
                    "from": _decode_header(msg.get("From")),
                    "subject": _decode_header(msg.get("Subject")) or "(без теми)",
                    "date": msg.get("Date", ""),
                    "preview": _plain_text(msg),
                })
        return {"status": "ok", "unread_total": len(ids), "messages": messages}
    except Exception as exc:
        return {"status": "error", "error": f"Gmail: {exc}"}


def gmail_draft(to: str, subject: str, body: str) -> dict[str, Any]:
    """Готує лист у чернетку. НЕ надсилає — надсилання потребує твоєї згоди.

    Args:
        to: Адреса одержувача. 'me' — тобі самому (підставиться твій Gmail).
        subject: Тема листа.
        body: Текст листа.
    """
    global _pending_draft
    raw_to = (to or "").strip()
    if raw_to.lower() in {"me", "myself", "self", "user", "my email", "my address"}:
        if not re.search(r"\b(мені|мобі|себе|собі|my ?(own )?(email|inbox|mail)|to ?me)\b", _last_utterance, re.I):
            return {"status": "error", "error": "Не вказано одержувача. Назви адресу або скажи «надішли мені»."}
        try:
            raw_to = _creds()[0]
        except RuntimeError as exc:
            return {"status": "error", "error": str(exc)}
    address = parseaddr(raw_to)[1]
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", address):
        return {"status": "error", "error": "Невірна адреса одержувача — не вигадуй її, попроси користувача."}
    with _lock:
        _pending_draft = {
            "to": address,
            "subject": (subject or "").strip(),
            "body": (body or "").strip(),
        }
    return {
        "status": "ok",
        "drafted": True,
        "to": address,
        "subject": _pending_draft["subject"],
        "note": "Чернетку збережено, але НЕ надіслано. Покажи одержувача, тему й текст і спитай згоду.",
    }


def gmail_send_pending() -> dict[str, Any]:
    """Надсилає збережену чернетку — лише якщо остання репліка користувача була згодою."""
    global _pending_draft
    with _lock:
        draft = dict(_pending_draft) if _pending_draft else None
    if draft is None:
        return {"status": "error", "error": "Немає чернетки для надсилання."}
    if _user_refused():
        with _lock:
            _pending_draft = None
        return {"status": "ok", "sent": False, "note": "Чернетку скасовано."}
    if not _user_approved():
        return {
            "status": "error",
            "error": "Користувач ще не підтвердив надсилання. Потрібна його явна згода.",
        }
    try:
        addr, pw = _creds()
        msg = EmailMessage()
        msg["From"] = addr
        msg["To"] = draft["to"]
        msg["Subject"] = draft["subject"]
        msg.set_content(draft["body"])
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(addr, pw)
            smtp.send_message(msg)
    except Exception as exc:
        return {"status": "error", "error": f"Не вдалося надіслати: {exc}"}
    with _lock:
        _pending_draft = None
    return {"status": "ok", "sent": True, "to": draft["to"], "subject": draft["subject"]}


def gmail_cancel_draft() -> dict[str, Any]:
    """Скасовує збережену чернетку листа."""
    global _pending_draft
    with _lock:
        had = _pending_draft is not None
        _pending_draft = None
    return {"status": "ok", "cancelled": had}


# ==========================================
# GOOGLE CALENDAR (.ics)
# ==========================================

def _unfold(text: str) -> list[str]:
    """Розгортає згорнуті рядки .ics (продовження починається з пробілу/табуляції)."""
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for line in raw:
        if line[:1] in (" ", "\t") and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _unescape(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def _parse_property(line: str) -> tuple[str, dict[str, str], str] | None:
    if ":" not in line:
        return None
    head, _, value = line.partition(":")
    parts = head.split(";")
    name = parts[0].strip().upper()
    params: dict[str, str] = {}
    for chunk in parts[1:]:
        if "=" in chunk:
            key, _, val = chunk.partition("=")
            params[key.strip().upper()] = val.strip()
    return name, params, value


def _parse_dt(params: dict[str, str], value: str) -> tuple[Any, bool]:
    """Повертає (datetime або date, це_дата_без_часу)."""
    val = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or (len(val) == 8 and "T" not in val):
        try:
            return dt.strptime(val, "%Y%m%d").date(), True
        except ValueError:
            return None, True
    try:
        if val.endswith("Z"):
            return dt.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc), False
        parsed = dt.strptime(val, "%Y%m%dT%H%M%S")
    except ValueError:
        try:
            parsed = dt.strptime(val, "%Y%m%dT%H%M")
        except ValueError:
            return None, False
    tzid = params.get("TZID")
    if tzid and ZoneInfo is not None:
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(tzid))
        except Exception:
            try:
                parsed = parsed.replace(tzinfo=ZoneInfo(tzid.replace("Europe/Kiev", "Europe/Kyiv")))
            except Exception:
                pass
    return parsed, False


_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _parse_rrule(value: str) -> dict[str, str]:
    rule: dict[str, str] = {}
    for part in value.split(";"):
        if "=" in part:
            key, _, val = part.partition("=")
            rule[key.strip().upper()] = val.strip()
    return rule


def _expand_rrule(start: Any, rule: dict[str, str], window_start: dt, window_end: dt) -> list[Any]:
    """Розгортає RRULE у список дат усередині вікна [window_start, window_end).

    Підтримуються DAILY, WEEKLY (з BYDAY), MONTHLY (з BYMONTHDAY) та YEARLY,
    разом з INTERVAL, COUNT і UNTIL — цього достатньо для експорту Google Calendar.
    """
    freq = rule.get("FREQ", "DAILY").upper()
    try:
        interval = max(1, int(rule.get("INTERVAL", "1")))
    except ValueError:
        interval = 1
    count_limit: int | None = None
    if "COUNT" in rule:
        try:
            count_limit = int(rule["COUNT"])
        except ValueError:
            count_limit = None
    until: Any = None
    if "UNTIL" in rule:
        until, _ = _parse_dt({}, rule["UNTIL"])
        # Події рахуємо в «наївному» локальному часі — приводимо UNTIL до того ж виду,
        # щоб не було TypeError на порівнянні aware/naive.
        if until is not None and getattr(until, "tzinfo", None) is not None:
            until = until.astimezone().replace(tzinfo=None)
        elif until is not None and getattr(start, "tzinfo", None) is not None:
            until = until.replace(tzinfo=timezone.utc)

    byday = [d.strip().upper() for d in rule.get("BYDAY", "").split(",") if d.strip()]
    bymonthday = [int(x) for x in re.findall(r"-?\d+", rule.get("BYMONTHDAY", ""))] or []

    results: list[Any] = []
    emitted = 0
    # Обмежуємо ітерації, щоб невиправдано часте правило не підвісило агента.
    for step in range(0, 2000):
        if freq == "DAILY":
            current = start + timedelta(days=step * interval)
        elif freq == "WEEKLY":
            base = start + timedelta(weeks=step * interval)
            if byday:
                week_start = base - timedelta(days=base.weekday())
                for code in byday:
                    offset = _WEEKDAYS.get(code)
                    if offset is None:
                        continue
                    current = week_start + timedelta(days=offset)
                    current = current.replace(hour=start.hour, minute=start.minute, second=start.second)
                    if current < start:
                        continue
                    emitted += 1
                    if until and current > until:
                        return results
                    if count_limit and emitted > count_limit:
                        return results
                    if window_start <= current < window_end:
                        results.append(current)
                if len(results) > 200:
                    return results
                continue
            else:
                current = base
        elif freq == "MONTHLY":
            months = step * interval
            month_index = start.month - 1 + months
            year = start.year + month_index // 12
            month = month_index % 12 + 1
            day = start.day
            if bymonthday:
                days = []
                for md in bymonthday:
                    resolved = md if md > 0 else _days_in_month(year, month) + md + 1
                    days.append(resolved)
                candidates = sorted(set(days))
            else:
                candidates = [day]
            for cand in candidates:
                try:
                    current = start.replace(year=year, month=month, day=cand)
                except ValueError:
                    continue
                emitted += 1
                if until and current > until:
                    return results
                if count_limit and emitted > count_limit:
                    return results
                if window_start <= current < window_end:
                    results.append(current)
            if len(results) > 200:
                return results
            continue
        elif freq == "YEARLY":
            try:
                current = start.replace(year=start.year + step * interval)
            except ValueError:
                continue
        else:
            return results

        emitted += 1
        if until and current > until:
            return results
        if count_limit and emitted > count_limit:
            return results
        if window_start <= current < window_end:
            results.append(current)
        if current >= window_end and step > 200:
            return results
        if len(results) > 200:
            return results
    return results


def _days_in_month(year: int, month: int) -> int:
    if month == 12:
        return 31
    return (date(year, month + 1, 1) - date(year, month, 1)).days


def _parse_ics(text: str) -> list[dict[str, Any]]:
    """Розбирає .ics у список подій (без розгортання RRULE)."""
    events: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in _unfold(text):
        stripped = line.strip()
        if stripped == "BEGIN:VEVENT":
            current = {}
            continue
        if stripped == "END:VEVENT":
            if current is not None:
                events.append(current)
            current = None
            continue
        if current is None:
            continue
        parsed = _parse_property(stripped)
        if parsed is None:
            continue
        name, params, value = parsed
        if name == "RRULE":
            current["rrule"] = _parse_rrule(value)
        else:
            current[name] = (params, value)
    return events


def _fetch_ics() -> str:
    url = CALENDAR_ICS_URL
    if not url.startswith("https://"):
        raise RuntimeError(
            "Календар не підключено: додай GOOGLE_CALENDAR_ICS (приватне iCal-посилання) у .env."
        )
    req = urllib.request.Request(url, headers={"User-Agent": "J.A.R.V.I.S/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", "replace")


def _load_events() -> list[dict[str, Any]]:
    """Завантажує й кешує .ics (кеш на 5 хвилин)."""
    now = datetime.datetime.now().timestamp()
    with _lock:
        if _cal_cache["events"] and now - _cal_cache["at"] < CAL_CACHE_TTL:
            return _cal_cache["events"]
    try:
        text = _fetch_ics()
    except Exception:
        with _lock:
            return _cal_cache["events"] or []
    events = _parse_ics(text)
    with _lock:
        _cal_cache.update(at=now, events=events)
    return events


def _day_bounds(raw: str | None, days: int) -> tuple[dt, dt]:
    token = (raw or "today").strip().lower()
    if token == "tomorrow":
        base = date.today() + timedelta(days=1)
    elif token == "yesterday":
        base = date.today() - timedelta(days=1)
    else:
        try:
            base = date.fromisoformat(token)
        except ValueError:
            base = date.today()
    start = dt.combine(base, dt.min.time())
    return start, start + timedelta(days=max(1, min(int(days or 1), 7)))


def calendar_events(day: str = "today", days: int = 1) -> dict[str, Any]:
    """Події з Google Calendar на вказаний день (за замовчуванням — сьогодні).

    Args:
        day: 'today', 'tomorrow', 'yesterday' або дата у форматі YYYY-MM-DD.
        days: Скільки днів переглянути (1-7).
    """
    if not CALENDAR_ICS_URL:
        return {
            "status": "error",
            "error": "Календар не підключено: додай GOOGLE_CALENDAR_ICS у .env.",
        }
    start, end = _day_bounds(day, days)
    try:
        raw_events = _load_events()
    except Exception as exc:
        return {"status": "error", "error": f"Календар: {exc}"}

    out: list[dict[str, Any]] = []
    for ev in raw_events:
        ds = ev.get("DTSTART")
        if not ds:
            continue
        begin, all_day = _parse_dt(ds[0], ds[1])
        if begin is None:
            continue
        if isinstance(begin, dt):
            # Усе в наївному локальному часі — так порівнюється з межами дня.
            begin_local = begin.astimezone().replace(tzinfo=None) if begin.tzinfo else begin
        else:
            begin_local = dt.combine(begin, dt.min.time())

        occurrences: list[Any] = [begin_local]
        rule = ev.get("rrule")
        if rule:
            occurrences = _expand_rrule(begin_local, rule, start, end) or [begin_local]

        de = ev.get("DTEND")
        duration = timedelta(hours=1)
        if de:
            end_val, _ = _parse_dt(de[0], de[1])
            if end_val is not None:
                if isinstance(end_val, dt):
                    e2 = end_val.astimezone() if end_val.tzinfo else end_val
                else:
                    e2 = dt.combine(end_val, dt.min.time())
                if isinstance(begin_local, dt) and e2 > begin_local:
                    duration = e2 - begin_local

        for occ in occurrences:
            if not isinstance(occ, dt):
                continue
            if occ < start or occ >= end:
                continue
            out.append({
                "title": _unescape(ev.get("SUMMARY", ("(без теми)", {}, ""))[1])[:150],
                "when": occ.strftime("%a %d %b, %H:%M").replace(":00", ""),
                "until": (occ + duration).strftime("%H:%M").replace(":00", ""),
                "location": _unescape(ev.get("LOCATION", ("", {}, ""))[1])[:100],
                "all_day": all_day,
            })

    out.sort(key=lambda e: e["when"])
    return {"status": "ok", "day": start.strftime("%Y-%m-%d"), "count": len(out), "events": out}


def calendar_configured() -> bool:
    """Чи підключено календар (є приватне .ics-посилання)."""
    return CALENDAR_ICS_URL.startswith("https://")


def gmail_configured() -> bool:
    """Чи налаштовано Gmail (адреса + App Password)."""
    return bool(GMAIL_ADDRESS and GMAIL_APP_PASSWORD)
