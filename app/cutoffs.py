"""Packing cutoffs: which box a change received at a given moment lands in."""
from datetime import datetime, timedelta

from . import config
from .util import week_label

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _parse(spec):
    try:
        d, hm = str(spec).strip().lower().split()
        h, m = hm.split(":")
        return DAYS.index(d[:3]), int(h), int(m)
    except Exception:
        return None


def normalise(cutoffs):
    """{"tue": (6, 18, 0), ...}; falls back to the configured table for anything unusable."""
    out = {}
    src = cutoffs if isinstance(cutoffs, dict) else {}
    for day, spec in list(config.DEFAULT_CUTOFFS.items()):
        p = _parse(src.get(day)) or _parse(spec)
        out[day] = p
    for day, spec in src.items():
        k = str(day)[:3].lower()
        if k in DAYS and k not in out and _parse(spec):
            out[k] = _parse(spec)
    return out


def box_for(received_local, delivery_day, cutoffs):
    """-> (target_delivery_date, closed_delivery_date_or_None).
    target is the box the change applies to; closed is the box that had already closed (late change)."""
    day = str(delivery_day or "tue")[:3].lower()
    if day not in cutoffs:
        day = "tue"
    cday, h, m = cutoffs[day]
    wd = DAYS.index(day)
    d1 = received_local.date()
    d1 += timedelta(days=(wd - d1.weekday()) % 7)
    cut_date = d1 - timedelta(days=(wd - cday) % 7)
    cut = datetime(cut_date.year, cut_date.month, cut_date.day, h, m)
    if received_local <= cut:
        return d1, None
    return d1 + timedelta(days=7), d1


def label(d):
    return week_label(d)


def cutoff_for(delivery_date, cutoffs):
    """The (naive Irish local) moment the box for a given delivery date closes; None if that weekday has no cutoff."""
    day = DAYS[delivery_date.weekday()]
    if day not in cutoffs:
        return None
    cday, h, m = cutoffs[day]
    d = delivery_date - timedelta(days=(delivery_date.weekday() - cday) % 7)
    return datetime(d.year, d.month, d.day, h, m)
