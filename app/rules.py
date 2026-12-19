"""Deterministic text rules. Customer text is only ever classified, never obeyed."""
import re

_WHOLE = re.compile(r"whole box|entire box|complete box|box (?:never|didn'?t|did not|hasn'?t|has not) (?:arrive|come|show)|"
                    r"no box\b|nothing (?:arrived|came)|empty box|never (?:got|received) (?:my|the) box|all (?:of )?(?:the|my) (?:meals|items)", re.I)
_SPOILED = re.compile(r"spoil|rotten|\boff\b|mou?ldy|went bad|gone bad|smell|expired|slimy|sour", re.I)
_MISSING = re.compile(r"missing|didn'?t (?:get|arrive|receive|come)|did not (?:get|arrive|receive)|not in (?:my|the) box|"
                      r"wasn'?t (?:in|there)|was not (?:in|there)|never (?:arrived|came)|left out|forgot|damaged|broken|leak|crushed|squashed", re.I)


_IDIOM = re.compile(r"\bspoil(?:ed|t|s|ing)?\s+(?:us|me|you|him|her|them|our\w*|my\w*)(?:\s+(?:rotten|silly))?|spoil(?:ed|t) for choice", re.I)
# "we'll be missing the whole box next week" is about the customer's absence, not a complaint
_FUTURE = re.compile(r"\b(?:we'?ll|i'?ll|will|would|gonna|going to|to|be)\s+(?:be\s+)?(?:missing|miss)\s+(?:out\s+on\s+)?"
                     r"(?:the\s+|our\s+|my\s+|this\s+|next\s+)?(?:(?:whole|entire|next)\s+)?(?:box|delivery|week)\w*", re.I)
_SUB = re.compile(r"\b(S-[A-Za-z0-9]+)\b", re.I)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"


def subscription_id(text):
    m = _SUB.search(text or "")
    return m.group(1).upper() if m else None


def until_date(text, today):
    """A calendar date the customer names ('week of 11 January', 'until January 11th'): the next such date on/after today."""
    from datetime import date
    t = text or ""
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON + r"(?:\s+(\d{4}))?", t, re.I)
    if m:
        day, mon, yr = int(m.group(1)), m.group(2), m.group(3)
    else:
        m = re.search(_MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", t, re.I)
        if not m:
            return None
        mon, day, yr = m.group(1), int(m.group(2)), m.group(3)
    mon = _MONTHS.index(mon.lower()[:3]) + 1
    try:
        if yr:
            return date(int(yr), mon, day)
        d = date(today.year, mon, day)
        return d if d >= today else date(today.year + 1, mon, day)
    except ValueError:
        return None


def classify(text):
    t = _FUTURE.sub(" ", _IDIOM.sub(" ", text or ""))
    whole = bool(_WHOLE.search(t))
    spoiled = bool(_SPOILED.search(t))
    missing = bool(_MISSING.search(t)) or whole
    if spoiled and missing:
        return "mixed"
    if spoiled:
        return "spoiled"
    if missing:
        return "missing"
    low = t.lower()
    for kind, pat in (("cancel", r"cancel"), ("pause", r"pause|put .* on hold|\bhold (?:my|the)"), ("skip", r"\bskip"),
                      ("address", r"address|moving|moved|deliver(?:ed)? to"), ("swap", r"swap|switch|replace|instead of|change (?:my|the) meal")):
        if re.search(pat, low):
            return kind
    return "other"


def is_whole_box(text):
    return bool(_WHOLE.search(text or ""))


def has_photo(text, attachments=None):
    if attachments:
        return True
    t = (text or "").lower()
    if not re.search(r"photo|picture|\bpic\b|image|screenshot", t):
        return False
    if re.search(r"(?:no|without|don'?t have|do not have|haven'?t (?:got|taken)|didn'?t (?:take|get)|can'?t (?:send|attach)|cannot (?:send|attach)|not able to (?:send|attach))\W+(?:\w+\W+){0,2}?(?:a |any |the )?(?:photo|picture|pic|image|screenshot)", t):
        return False
    if re.search(r"(?:photo|picture|pic|image)s?\W+(?:is |are )?(?:not|isn'?t|aren'?t) (?:attached|available)", t):
        return False
    return True


def weeks_requested(text):
    m = re.search(r"(\d+)\s*weeks?", text or "", re.I)
    if m and 0 < int(m.group(1)) <= 52:
        return int(m.group(1))
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "a": 1, "next": 1}
    m = re.search(r"\b(one|two|three|four|a)\s+weeks?\b", text or "", re.I)
    return words[m.group(1).lower()] if m else None


def new_address(text):
    m = re.search(r"(?:new address|address (?:is|to|:)|change (?:it |my address )?to|moving to|moved to|"
                  r"(?:deliver(?:ed)?|send|ship|post|redirect|forward)\b[^.\n]{0,40}?\bto)\s*[:\-]?\s*(.+)", text or "", re.I | re.S)
    if not m:
        # "change the delivery address for my Thursday box to 4 Harbour Road, ..."
        if not re.search(r"address|deliver|send|ship", text or "", re.I):
            return None
        m = re.search(r"\bto\s+[:\-]?\s*(\d[^\n]*)", text or "", re.I)
        if not m:
            return None
    addr = m.group(1).strip().split("\n")[0].strip()
    addr = re.split(r"[.!?]\s+(?=(?:thanks?|thank|many|cheers|regards|kind|best|please|sorry|hi|we|i|it|the)\b)", addr, flags=re.I)[0]
    addr = addr.strip().rstrip(".!?")
    return addr if len(addr) >= 6 and re.search(r"\d", addr) else None


def swap_target(text):
    t = text or ""
    for pat in (r"(?:swap|switch|replace|change)\b.*?\b(?:for|with|to|into)\s+(?:the\s+|a\s+|an\s+)?[\"'“]?([^\"'”.,!?\n]+)",
                r"instead of\s+.*?,?\s*(?:i'?d like|give me|send)\s+(?:the\s+)?([^.,!?\n]+)",
                r"[\"“']([^\"”']{3,60})[\"”']"):
        m = re.search(pat, t, re.I)
        if m:
            return m.group(1).strip()
    return None
