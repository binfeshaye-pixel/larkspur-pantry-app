"""Helpers: world answers, text reading, money, Irish time."""
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

OUTAGE_WORDS = ("503", "temporarily", "timeout", "timed out")


def is_outage(exc):
    m = str(exc).lower()
    return any(w in m for w in OUTAGE_WORDS)


def unwrap(res):
    """Strip the world's envelope; business errors come back as {"error": code}."""
    for _ in range(4):
        if isinstance(res, str):
            try:
                res = json.loads(res)
            except ValueError:
                return res
        if not isinstance(res, dict):
            return res
        if res.get("ok") is False:
            return {"error": str(res.get("error") or "failed")}
        if "ok" in res and isinstance(res.get("data"), dict):
            res = res["data"]
            continue
        if "response" in res and res.get("status") in ("ok", "error"):
            r = res["response"]
            if res["status"] == "error":
                if isinstance(r, dict) and r.get("error"):
                    return r
                return {"error": str(r or "error")}
            res = r
            continue
        return res
    return res


def is_err(r):
    return isinstance(r, dict) and bool(r.get("error"))


def pick(d, *keys, default=None):
    if isinstance(d, dict):
        for k in keys:
            v = d.get(k)
            if v not in (None, "", [], {}):
                return v
    return default


def as_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        return list(v)
    if isinstance(v, str):
        return [x.strip() for x in re.split(r"[,;/]| and ", v) if x.strip()]
    return [v]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", str(s).lower()).strip("-")


# ---------- money ----------
def to_cents(v, key=""):
    """Minor units as int, or None. Ints are minor units; decimals/strings with '.' are major units."""
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, int):
            return v
        d = Decimal(str(v).replace(",", "").lstrip("€$£ ").strip())
    except Exception:
        return None
    if key.endswith(("cents", "minor")):
        return int(d)
    if isinstance(v, str) and "." not in v:
        return int(d)
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def money(cents, symbol="€"):
    return "%s%s" % (symbol, (Decimal(int(cents)) / 100).quantize(Decimal("0.01")))


_AMT = re.compile(
    r"(?<![\w.,])(?P<cur>[€$£]\s*)?(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<dec>\d{1,2}))?(?![\d])"
    r"(?P<word>\s*(?:dollars?|euros?|eur|usd|gbp|pounds?|quid|bucks))?", re.I)


def parse_amounts(text):
    """Distinct amounts (Decimal) a customer wrote; sentence punctuation after the number is not part of it.
    A bare integer counts only with a currency sign/word or decimals."""
    out = []
    for m in _AMT.finditer(text or ""):
        if not (m.group("cur") or m.group("dec") or m.group("word")):
            continue
        v = Decimal(m.group("int").replace(",", "") + ("." + m.group("dec") if m.group("dec") else ""))
        v = v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if v not in out:
            out.append(v)
    return out


# ---------- time ----------
def parse_dt(s):
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    if not isinstance(s, str) or not s.strip():
        return None
    s = s.strip().replace("Z", "+00:00").replace(" ", "T", 1) if "T" not in s else s.strip().replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _last_sunday(year, month):
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def dublin_offset(utc_dt):
    y = utc_dt.year
    start = datetime.combine(_last_sunday(y, 3), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=1)
    end = datetime.combine(_last_sunday(y, 10), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=1)
    return timedelta(hours=1) if start <= utc_dt < end else timedelta(0)


def to_local(dt, tz="Europe/Dublin"):
    """Naive local datetime in tz."""
    dt = dt.astimezone(timezone.utc)
    if tz in ("Europe/Dublin", "Europe/London", "", None):
        return (dt + dublin_offset(dt)).replace(tzinfo=None)
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo(tz)).replace(tzinfo=None)
    except Exception:
        return (dt + dublin_offset(dt)).replace(tzinfo=None)


def week_label(d):
    y, w, _ = d.isocalendar()
    return "%d-W%02d" % (y, w)


_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_MON = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"


def parse_date(text, today):
    """A specific date a customer wrote, or None when vague."""
    t = text or ""
    m = re.search(r"\b(\d{4})-W(\d{2})\b", t, re.I)
    if m:
        try:
            return date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
        except ValueError:
            pass
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", t)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            pass
    m = (re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON + r"\b(?:,?\s+(\d{4}))?", t, re.I))
    if m:
        day, mon, yr = int(m.group(1)), _MONTHS[m.group(2)[:3].lower()], m.group(3)
    else:
        m = re.search(_MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", t, re.I)
        if not m:
            return None
        mon, day, yr = _MONTHS[m.group(1)[:3].lower()], int(m.group(2)), m.group(3)
    try:
        if yr:
            return date(int(yr), mon, day)
        d = date(today.year, mon, day)
        return d if d >= today else date(today.year + 1, mon, day)
    except ValueError:
        return None
