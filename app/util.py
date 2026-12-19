"""Helpers: answer unwrapping, field lookup, amounts, time."""
import json
import re
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, ROUND_HALF_UP

from . import config

OUTAGE_WORDS = ("503", "temporarily", "timeout")


def is_outage(exc):
    msg = str(exc).lower()
    return any(w in msg for w in OUTAGE_WORDS)


def empty(v):
    return v is None or v == "" or v == [] or v == {}


def unwrap(res):
    """Return (ok, response_dict, error_text) from whatever envelope the world used."""
    if isinstance(res, str):
        try:
            res = json.loads(res)
        except ValueError:
            return True, {"value": res}, None
    if isinstance(res, list):
        return True, {"items": res}, None
    if not isinstance(res, dict):
        return True, {"value": res}, None
    data = res
    err = None
    if isinstance(res.get("data"), dict):
        data = res["data"]
    if res.get("ok") is False:
        err = str(res.get("error") or "error")
    if res.get("error") and not isinstance(res.get("error"), bool):
        err = str(res["error"])
    resp = data.get("response") if isinstance(data.get("response"), (dict, list)) else data
    if isinstance(resp, list):
        resp = {"items": resp}
    if data.get("status") == "error":
        err = err or str(resp.get("error") or data.get("error") or "error")
    if resp.get("error"):
        err = str(resp["error"])
    elif data.get("error"):
        err = str(data["error"])
    return err is None, resp, err


def fld(resp, kind, *names):
    """Read a field from the nested record (resp[kind]) first, then from the response around it."""
    spots = []
    if isinstance(resp.get(kind), dict):
        spots.append(resp[kind])
    spots.append(resp)
    for spot in spots:
        for n in names:
            if not empty(spot.get(n)):
                return spot[n]
    return None


def cents(d):
    return int((Decimal(d) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fmt_minor(minor):
    return "%s%s" % (config.CURRENCY_SYMBOL, (Decimal(minor) / 100).quantize(Decimal("0.01")))


_AMT = re.compile(
    r"(?P<sym>[€$\u00a3])?\s*(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+\.\d{1,2}|\d+)(?![\d])"
    r"(?P<word>\s*(?:euros?|eur|dollars?|usd|pounds?|gbp|bucks))?", re.I)


def parse_amounts(text):
    """Distinct amounts (Decimal) a customer wrote. Plain integers count only with a symbol or currency word."""
    found = set()
    for m in _AMT.finditer(text or ""):
        num = m.group("num")
        if not (m.group("sym") or m.group("word") or "." in num):
            continue
        try:
            found.add(Decimal(num.replace(",", "")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        except Exception:
            pass
    return found


def meal_name(m):
    if isinstance(m, dict):
        return str(m.get("name") or m.get("title") or m.get("meal") or m.get("id") or "").strip()
    return str(m).strip()


def meal_price_minor(m):
    """Price of a meal record in minor units, or None when the record has none."""
    if not isinstance(m, dict):
        return None
    for k in ("price_cents", "price_minor", "price_in_cents", "cents", "amount_minor"):
        if isinstance(m.get(k), (int, float, str)) and str(m[k]).strip() != "":
            return cents(Decimal(str(m[k])) / 100)
    for k in ("price", "unit_price", "amount", "cost"):
        v = m.get(k)
        if isinstance(v, bool) or v is None or v == "":
            continue
        try:
            d = Decimal(str(v).replace(",", "").lstrip("€$\u00a3"))
        except Exception:
            continue
        if isinstance(v, int) and v >= 100:      # a whole number of 100+ is minor units
            return int(d)
        return cents(d)
    return None


def meal_allergens(m):
    if isinstance(m, dict):
        a = m.get("allergens")
        if isinstance(a, str):
            a = [x for x in re.split(r"[,;/]", a)]
        if isinstance(a, list):
            return [str(x).strip().lower() for x in a if str(x).strip()]
    return None


# ---------------------------------------------------------------- time
class _Dublin(tzinfo):
    """Fallback for machines without tz data: EU rules (BST between last Sundays of March and October, 01:00 UTC)."""

    @staticmethod
    def _last_sunday(year, month):
        d = datetime(year, month + 1, 1) - timedelta(days=1) if month < 12 else datetime(year, 12, 31)
        return d - timedelta(days=(d.weekday() + 1) % 7)

    def dst(self, dt):
        start = self._last_sunday(dt.year, 3).replace(hour=1)
        end = self._last_sunday(dt.year, 10).replace(hour=1)
        return timedelta(hours=1) if start <= dt.replace(tzinfo=None) < end else timedelta(0)

    def utcoffset(self, dt):
        return self.dst(dt)

    def tzname(self, dt):
        return "IST" if self.dst(dt) else "GMT"


def get_tz(name=None):
    name = name or config.TZ
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return _Dublin() if name == "Europe/Dublin" else timezone.utc


def parse_dt(value, tz=None, naive_tz=None):
    """Parse an ISO-ish timestamp. A naive value is read in naive_tz (default UTC)."""
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip().replace("Z", "+00:00").replace("z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            try:
                dt = datetime.fromisoformat(s[:10])
            except ValueError:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=naive_tz or timezone.utc)
    return dt.astimezone(tz) if tz else dt


WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def day_key(value):
    s = str(value or "").strip().lower()[:3]
    return s if s in WEEKDAYS else None


def cutoff_dt(delivery_date, spec, tz):
    wd, hm = spec.split()
    hh, mm = hm.split(":")
    cwd = WEEKDAYS.index(wd[:3])
    for k in range(1, 8):
        d = delivery_date - timedelta(days=k)
        if d.weekday() == cwd:
            return datetime(d.year, d.month, d.day, int(hh), int(mm), tzinfo=tz)
    raise ValueError(spec)


def cutoffs_at(now, tz=None):
    """The cutoff table in force at `now`: the change order moved Thursday's cutoff from its effective date."""
    tz = tz or get_tz()
    if now.astimezone(tz).date().isoformat() < config.CHANGE_DATE:
        return config.CUTOFFS_BEFORE_CHANGE
    return config.CUTOFFS


def box_timing(now, day, tz=None):
    """For delivery day 'tue'/'thu'/'sat': the next box's date, whether its cutoff has passed, the date a change applies to."""
    tz = tz or get_tz()
    local = now.astimezone(tz)
    today = local.date()
    nxt = today + timedelta(days=(WEEKDAYS.index(day) - today.weekday()) % 7)
    cut = cutoff_dt(nxt, cutoffs_at(now, tz)[day], tz)
    late = local >= cut      # the box closes AT the cutoff time
    target = nxt + timedelta(days=7) if late else nxt
    return {"next_box": nxt, "late": late, "target": target, "cutoff": cut}


def week_label(d):
    y, w, _ = d.isocalendar()
    return "%d-W%02d" % (y, w)


def box_timing_for(now, day, week_date, tz=None):
    """Like box_timing for the box of the week containing week_date (a customer-named week)."""
    tz = tz or get_tz()
    local = now.astimezone(tz)
    monday = week_date - timedelta(days=week_date.weekday())
    box = monday + timedelta(days=WEEKDAYS.index(day))
    cut = cutoff_dt(box, cutoffs_at(now, tz)[day], tz)
    late = local >= cut
    return {"next_box": box, "late": late, "target": box + timedelta(days=7) if late else box, "cutoff": cut}
