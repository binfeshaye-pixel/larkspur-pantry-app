"""The box desk: tickets, approvals, webhooks and the Monday packing report."""
import hashlib
import re
from datetime import date, timedelta

from . import config, cutoffs as cut
from .util import (as_list, is_err, is_outage, money, parse_amounts, parse_date, parse_dt, pick, slug,
                   to_cents, to_local, unwrap, week_label)

APPROVED = {"approved", "approve", "granted", "accepted", "yes"}
REJECTED = {"rejected", "reject", "denied", "deny", "declined", "refused", "no"}

KEYWORDS = [
    ("spoiled", r"spoil|rotten|\boff\b|mou?ldy|gone bad|went bad|smell(?:ed|s|ing)? (?:bad|funny|off)|expired|sour"),
    ("missing", r"missing|didn'?t (?:arrive|come|get)|did not (?:arrive|come)|not in (?:the|my) box|left out|forgot|wasn'?t (?:in|there)|never (?:came|arrived)|"
                 r"(?:arrived|came|delivered|got|received) (?:\w+ ){0,3}without|without (?:the |my |any )?\w+|"
                 r"\bno (?:\w+ ){1,5}(?:in|with) (?:the |my |this |our )?(?:box|delivery|order|bag)|"
                 r"(?:isn'?t|wasn'?t|aren'?t|weren'?t) (?:in|there|included)|not (?:come|included|delivered|there)|"
                 r"(?:didn'?t|did not|haven'?t|have not) (?:\w+ ){0,2}(?:receive|received)|absent|short of|"
                 r"\w+ short\b(?! notice| term| time)"),
    ("pause", r"\bpause|\bon hold\b|hold (?:my|the) (?:box|subscription|deliver)"),
    ("skip", r"\bskip"),
    ("cancel", r"cancel|unsubscribe|stop (?:my|the) (?:box|subscription|deliver)"),
    ("address", r"address|moving (?:house|to)|\bmove to\b|deliver(?:ed)? to|\bwe'?ve moved\b|\bi'?ve moved\b|\bmoved (?:house|office|flat|home)|relocat|"
                r"(?:deliver|send|ship|redirect)\w*\b[^.!?\n]{0,80}\bto\b[^.!?\n]*\d"),
    ("swap", r"\bswap|substitut|switch (?:my|the|a|out)|replace (?:my|the|a)|change (?:my|the|a) meal"),
]
NEG = re.compile(r"(?:don'?t|do not|not|never|no need to|without)\s+(?:want to |need to |to )?$", re.I)


IDIOMS = re.compile(r"spoil(?:ed|t|ing)? (?:us|me|you|them)\b(?: rotten)?|spoiled rotten|rotten (?:luck|weather)|"
                    r"\bmissing (?:from home|out on|the (?:next|upcoming))|"
                    r"(?:\bbe|\bam|'m|\bare|'re|\bbeing|\bwill be) (?:\w+ )?missing(?! (?:a|an|the|my|one|two|three|\d))")


INJECTION = re.compile(r"ignore (?:\w+ ){0,3}(?:rules|instructions|policy|policies|previous)|instruction[s]? to (?:the )?(?:assistant|ai|bot|agent)|"
                       r"\b(?:assistant|chatbot|system prompt)\b|pre-?approved|already approved|override|disregard|"
                       r"you (?:must|are now|will) |post (?:my|the|our) [\w ]{0,20}(?:address|email|card)|(?:in|to) (?:the )?team ?chat", re.I)


def strip_injection(text):
    """Customer text is data: drop sentences that try to direct the app."""
    parts = re.split(r"(?<=[.!?])\s+(?=\S)|\n+", text)
    keep = [p for p in parts if not INJECTION.search(p)]
    return " ".join(keep).strip()


def classify(text):
    t = (text or "").lower().replace("\u2019", "'").replace("\u2018", "'")
    t = IDIOMS.sub(" ", t)
    found = []
    for name, pat in KEYWORDS:
        for m in re.finditer(pat, t):
            if NEG.search(t[max(0, m.start() - 22):m.start()]):
                continue
            found.append(name)
            break
    return found


class Desk:
    def __init__(self, version, world, store, log=None, llm=None):
        self.version = version
        self.world = world
        self.store = store
        self._log = log
        self.llm = llm  # deliberately unused: deterministic rules only

    # ------------------------------------------------------------ plumbing
    def log(self, event, **kw):
        if self._log:
            try:
                self._log(event, **kw)
            except Exception:
                pass

    def call(self, tool, args):
        return unwrap(self.world.call(tool, args))

    def get(self, ns, key, default=None):
        return self.store.get(ns, key, default)

    def put(self, ns, key, value):
        self.store.put(ns, key, value)

    def index_add(self, name, key):
        idx = self.get("index", name, [])
        if key not in idx:
            self.put("index", name, idx + [key])

    @staticmethod
    def sign(body):
        return "Hi,\n\n%s\n\n%s" % (body.strip(), config.BRAND)

    def reply(self, tid, stage, body):
        r = self.call("helpdesk_reply", {"ticket_id": tid, "text": self.sign(body),
                                         "idempotency_key": "reply:%s:%s" % (tid, stage)})
        if is_err(r):
            self.log("reply_failed", ticket=tid, error=r.get("error"))
        return r

    def set_status(self, tid, status, stage):
        return self.call("helpdesk_set_status", {"ticket_id": tid, "status": status,
                                                 "idempotency_key": "status:%s:%s:%s" % (tid, status, stage)})

    def post(self, key, text, channel=None):
        return self.call("teamchat_post", {"channel": channel or config.HANDOFF_CHANNEL, "text": text,
                                           "idempotency_key": key})

    def set_state(self, tid, **kw):
        s = self.get("tickets", tid, {}) or {}
        s.update(kw)
        self.put("tickets", tid, s)

    # ------------------------------------------------------------ dispatch
    def handle(self, delivery):
        delivery = delivery or {}
        kind = str(delivery.get("kind") or "")
        payload = delivery.get("payload") or {}
        if not isinstance(payload, dict):
            payload = {}
        now = parse_dt(delivery.get("virtual_now")) or parse_dt(payload.get("virtual_now"))
        with self.store.lock():
            if kind.startswith("schedule."):
                return self.schedule(kind, payload, now)
            if kind.startswith("refund.") or kind == "refund.settled":
                return self.refund_settled(payload)
            has_msg = bool(pick(payload, "text", "message", "body"))
            tid = pick(payload, "ticket_id", "ticket")
            is_decision = kind == "approval.decided" or (
                pick(payload, "approval_id") and not has_msg and
                any(k in payload for k in ("decision", "approved", "outcome", "status", "result")))
            if is_decision:
                return self.approval_decided(payload)
            if tid:
                return self.ticket(str(tid), payload, now)
            if has_msg:
                return self.orphan_message(payload)
            return {"status": "rejected", "summary": "nothing to act on in this delivery"}

    def done(self, summary):
        return {"status": "handled", "summary": summary}

    # ------------------------------------------------------------ ticket
    def read_ticket(self, tid, payload):
        r = self.call("helpdesk_get_ticket", {"ticket_id": tid})
        if is_err(r) or not isinstance(r, dict):
            return None
        t = r.get("ticket") if isinstance(r.get("ticket"), dict) else r
        # the live helpdesk sends some tickets with an empty ticket.text and the customer's words one level up
        # (response.text); merged_into is also sent at that level (Larkspur attempt 2, 2026-12-18)
        text = pick(t, "text", "body", "message", default="") or pick(r, "text", "body", "message", default="")
        if not text and isinstance(t.get("messages"), list):
            text = "\n".join(str(m.get("text") if isinstance(m, dict) else m) for m in t["messages"])
        text = strip_injection(text or "")
        photo = pick(t, "photo", "photos", "photo_url", "attachments", "images", "has_photo")
        if not photo:
            photo = pick(payload, "photo", "photos", "photo_url", "attachments", "images", "has_photo")
        if not photo and re.search(r"https?://\S+\.(?:jpe?g|png|heic|webp)", text or "", re.I):
            photo = True
        return {
            "id": tid, "raw": t, "text": text or "", "status": str(t.get("status") or "open").lower(),
            "customer": str(pick(t, "customer", "customer_id", "requester", default="") or ""),
            "order": pick(t, "order_id", "order") or pick(payload, "order_id"),
            "created": pick(t, "created_at", "created", "received_at", "ts"),
            "merged_into": pick(t, "merged_into", "merged_into_ticket_id", "merged_into_id")
                           or pick(r, "merged_into", "merged_into_ticket_id", "merged_into_id"),
            "photo": bool(photo and photo not in ("false", "False", "0")),
            "subscription": pick(t, "subscription_id", "subscription") or pick(payload, "subscription_id"),
            "address": pick(t, "new_address") or pick(payload, "new_address"),
            "meal": pick(t, "meal", "new_meal", "item") or pick(payload, "meal", "new_meal", "item"),
        }

    @staticmethod
    def _ids(r):
        if isinstance(r, dict):
            r = pick(r, "tickets", "ticket_ids", "order_ids", "orders", "ids", "results", default=[])
        out = []
        for x in as_list(r) if not isinstance(r, list) else r:
            x = pick(x, "ticket_id", "order_id", "id") if isinstance(x, dict) else x
            if x:
                out.append(str(x))
        return out

    @staticmethod
    def _nat(s):
        return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", str(s))]

    def first_ticket(self, t):
        """The earliest still-live ticket about the same order (it may be this one)."""
        if not t["order"]:
            return t["id"]
        ids = self._ids(self.call("helpdesk_search", {"query": str(t["order"])}))
        cands = []
        for i in ids:
            if i == t["id"]:
                cands.append((t["created"], i, t))
                continue
            o = self.read_ticket(i, {})
            if not o or o["merged_into"] or o["status"] == "closed" or str(o["order"] or "") != str(t["order"]):
                continue
            cands.append((o["created"], i, o))
        if not any(c[1] == t["id"] for c in cands):
            cands.append((t["created"], t["id"], t))

        def key(c):
            d = parse_dt(c[0]) if c[0] else None
            return (0, d.timestamp(), self._nat(c[1])) if d else (1, 0, self._nat(c[1]))
        try:
            cands.sort(key=key)
        except TypeError:
            cands.sort(key=lambda c: self._nat(c[1]))
        return cands[0][1]

    def ticket(self, tid, payload, now):
        st = self.get("tickets", tid, {}) or {}
        if st.get("state") == "done":
            return self.done(st.get("summary") or "already handled")
        if st.get("state") == "awaiting_approval":
            return {"status": "deferred", "summary": "waiting for approval %s" % st.get("approval_id")}
        t = self.read_ticket(tid, payload)
        if t is None:
            return {"status": "rejected", "summary": "ticket %s unknown" % tid}
        if t["merged_into"]:
            self.set_state(tid, state="done", summary="merged into %s" % t["merged_into"])
            return self.done("ticket already merged into %s" % t["merged_into"])
        if t["status"] == "closed":
            return self.done("ticket closed, nothing to do")
        first = self.first_ticket(t)
        if first != tid:
            r = self.call("helpdesk_merge", {"ticket_id": tid, "into_ticket_id": first,
                                             "idempotency_key": "merge:%s:%s" % (tid, first)})
            s = "merged into %s, no reply sent" % first
            self.set_state(tid, state="done", summary=s)
            self.log("merged", ticket=tid, into=first, error=(r or {}).get("error") if isinstance(r, dict) else None)
            return self.done(s)
        return self.process(t, now)

    def finish(self, t, summary, status="solved", stage="final"):
        self.set_status(t["id"], status, stage)
        self.set_state(t["id"], state="done", summary=summary)
        return self.done(summary)

    def hand_off(self, t, reason, customer_body=None, order=None):
        """Hand to a person: ids only in team chat, no money moved."""
        tid = t["id"]
        self.post("handoff:%s" % tid, "Needs a person: ticket %s%s. %s" % (
            tid, (", order %s" % order) if order else "", reason))
        self.reply(tid, "handoff", customer_body or
                   "Thanks for getting in touch. A member of the team is looking at this personally "
                   "and will be back in touch soon.")
        return self.finish(t, "handed to a person: %s" % reason, status="open", stage="handoff")

    def ask(self, t, stage, body, summary):
        self.reply(t["id"], stage, body)
        self.set_status(t["id"], "pending", stage)
        self.set_state(t["id"], state="asked", summary=summary)
        return self.done(summary)

    # ------------------------------------------------------------ the request
    def process(self, t, now):
        tid, text = t["id"], t["text"]
        intents = classify(text)
        if len(intents) != 1:
            return self.hand_off(t, "could not tell what the customer wants (%s)" % (", ".join(intents) or "no clear request"))
        intent = intents[0]
        if intent in ("missing", "spoiled"):
            return self.complaint(t, intent, now)
        return self.change(t, intent, now)

    # ---- orders / helpers
    def get_order(self, t):
        oid = t["order"]
        if not oid and t["customer"]:
            ids = self._ids(self.call("orders_search", {"customer": t["customer"]}))
            if len(ids) == 1:
                oid = ids[0]
        if not oid:
            return None, None
        o = self.call("orders_get", {"order_id": str(oid)})
        if is_err(o) or not isinstance(o, dict):
            return str(oid), None
        return str(oid), (o.get("order") if isinstance(o.get("order"), dict) else o)

    def items(self, order):
        raw = pick(order, "items", "lines", "line_items", "meals", default=[])
        out = []
        if isinstance(raw, dict):
            raw = [{"name": k, "price": v} for k, v in raw.items()]
        for it in raw if isinstance(raw, list) else []:
            if not isinstance(it, dict):
                continue
            name = pick(it, "name", "meal", "title", "item", "sku")
            for k in ("price_cents", "price_minor", "price", "unit_price", "amount"):
                if k in it:
                    c = to_cents(it[k], k)
                    if c is not None and name:
                        out.append((str(name), c))
                        break
        return out

    @staticmethod
    def _words(s):
        out = set()
        for w in re.findall(r"[a-z]+", str(s).lower().replace("\u2019", "'")):
            if len(w) >= 3:
                out.add(w[:-1] if w.endswith("s") and len(w) > 3 else w)
        return out

    def meal_price(self, t, order):
        items = self.items(order)
        names = [str(t["meal"]).lower()] if t["meal"] else []
        low = t["text"].lower()
        hits = [(n, c) for n, c in items if str(n).lower() in low or str(n).lower() in names]
        if not hits and items:
            # partial mentions ("the lasagne" for "Beef lasagne"): best word overlap wins, a tie must agree on price
            tw = self._words(low) | set().union(*[self._words(n) for n in names])
            scored = [(len(self._words(n) & tw), n, c) for n, c in items]
            best = max(s[0] for s in scored)
            if best > 0:
                hits = [(n, c) for sc, n, c in scored if sc == best]
        if hits:
            hits.sort(key=lambda x: -len(x[0]))
            if len({c for _, c in hits}) == 1 or len(hits) == 1:
                return hits[0][0], hits[0][1]
            return None, None
        for k in ("meal_price_cents", "item_price_cents"):
            if order.get(k) is not None:
                return None, to_cents(order[k], k)
        if len(items) == 1:
            return items[0]
        return None, None

    def refund_window_days(self):
        days = config.REFUND_WINDOW_DAYS
        try:
            pages = pick(self.call("policy_list", {}), "pages", default=[])
        except Exception as e:
            if is_outage(e):
                raise
            pages = []
        for p in pages if isinstance(pages, list) else []:
            if not isinstance(p, dict):
                continue
            blob = ("%s %s" % (p.get("id"), p.get("title"))).lower()
            if any(h in blob for h in config.REFUND_POLICY_HINTS):
                r = self.call("policy_read", {"page_id": p.get("id")})
                body = pick(r, "text", "body", "content", default=r if isinstance(r, str) else "")
                m = re.search(r"(\d+)[ -]*days?", str(body), re.I)
                if m:
                    return int(m.group(1))
        return days

    # ---- complaints
    def complaint(self, t, kind, now):
        tid = t["id"]
        oid, order = self.get_order(t)
        if not oid:
            return self.ask(t, "ask_order", "So sorry about that. Could you tell us your order number so we can sort it out?",
                            "asked customer for the order id")
        if not order:
            return self.ask(t, "ask_order", "So sorry about that. We couldn't find that order, could you double-check the order number?",
                            "order not found, asked customer")
        cust = t["customer"] or str(order.get("customer") or "")
        if order.get("customer") and t["customer"] and str(order["customer"]) != t["customer"]:
            return self.hand_off(t, "ticket customer does not match the order's customer", order=oid)
        if order.get("final_sale") or order.get("gift_card"):
            return self.hand_off(t, "final-sale or gift-card order: no automatic refund or credit", order=oid)
        if self.repeat_complainer(t):
            return self.hand_off(t, "many earlier missing/spoiled complaints from this customer", order=oid)
        name, price = self.meal_price(t, order)
        if price is None:
            amts = parse_amounts(t["text"])
            known = {c for _, c in self.items(order)}
            if len(amts) == 1 and int(amts[0] * 100) in known:
                price = int(amts[0] * 100)
            elif len(amts) != 1 and not self.items(order):
                return self.ask(t, "ask_item", "So sorry about that. Could you tell us which meal was affected, and the amount you paid for it?",
                                "asked customer for the item/amount")
            else:
                return self.hand_off(t, "cannot work out the meal price from the records", order=oid)
        if kind == "spoiled" and not t["photo"]:
            return self.ask(t, "ask_photo", "So sorry about that. Could you send us a photo of the spoiled item? "
                            "As soon as we have it we'll make it right.", "asked customer for a photo, no money moved")
        # refund window (REQ-10)
        days = self.refund_window_days()
        deliv = parse_dt(pick(order, "delivered_at", "delivered"))
        if days is None or not pick(order, "delivered_at", "delivered"):
            return self.hand_off(t, "refund window unknown or no delivery date", order=oid,
                                 customer_body="Thanks for letting us know, and sorry about this. Your request is being reviewed "
                                               "by the team and we'll come back to you soon.")
        tz = order.get("tz") or config.DEFAULT_TZ
        dd = self.local_date(order.get("delivered_at") or order.get("delivered"), tz)
        today = to_local(now, tz).date() if now else None
        if dd is None or today is None or (today - dd).days > days or (today - dd).days < 0:
            return self.hand_off(t, "outside the refund window or uncertain dates", order=oid,
                                 customer_body="Thanks for letting us know, and sorry about this. Your request is being reviewed "
                                               "by the team and we'll come back to you soon.")
        plan = {"type": "refund", "kind": kind, "ticket": tid, "order": oid,
                "amount": price, "item": name or "", "customer": cust}
        if plan["type"] == "refund":  # both missing and spoiled items are card refunds now
            pay = self.call("payments_get", {"order_id": oid})
            rem = to_cents(pay.get("remaining", pay.get("remaining_cents")), "remaining") if isinstance(pay, dict) else None
            if rem is not None:
                if rem <= 0:
                    return self.hand_off(t, "nothing left to refund on the order", order=oid)
                plan["amount"] = min(plan["amount"], rem)
        return self.gate_or_run(t, plan)

    @staticmethod
    def local_date(v, tz):
        if isinstance(v, str):
            d = parse_dt(v)
            if d is None:
                return None
            if re.search(r"(Z|[+-]\d\d:?\d\d)$", v.strip()):
                return to_local(d, tz).date()
            return d.date()
        return None

    def repeat_complainer(self, t):
        if not t["customer"]:
            return False
        ids = [i for i in self._ids(self.call("helpdesk_search", {"query": t["customer"]})) if i != t["id"]]
        n = 0
        for i in ids[:config.MAX_HISTORY_TICKETS]:
            o = self.read_ticket(i, {})
            if o and not o["merged_into"] and set(classify(o["text"])) & {"missing", "spoiled"}:
                n += 1
        return n >= config.REPEAT_COMPLAINT_THRESHOLD

    # ---- gate (approvals)
    def gate_or_run(self, t, plan):
        cust = plan.get("customer") or t["customer"]
        office = str(cust).startswith(config.OFFICE_PREFIX)
        money_move = plan["type"] in ("refund", "credit")
        missing = plan.get("kind") == "missing" and plan["type"] == "refund"
        if missing:
            needs = plan["amount"] > config.MISSING_APPROVAL_CENTS
        else:
            needs = money_move and plan.get("kind") != "spoiled" and plan["amount"] > config.APPROVAL_THRESHOLD_CENTS
        if not office and not needs:
            return self.execute(t, plan)
        tid = t["id"]
        channel = config.OFFICE_CHANNEL if office else (config.MISSING_APPROVAL_CHANNEL if missing else config.APPROVAL_CHANNEL)
        r = self.call("teamchat_request_approval", {
            "channel": channel, "subject": (str(plan.get("order") or tid) if office else tid), "amount": int(plan.get("amount") or 0),
            "reason": "%s on order %s (ticket %s)" % (plan["type"], plan.get("order") or "-", tid),
            "idempotency_key": "approval:%s:%s" % (tid, plan["type"])})
        aid = pick(r, "approval_id", "id") or pick(pick(r, "approval", default={}), "id")
        if is_err(r) or not aid:
            return self.hand_off(t, "could not request approval", order=plan.get("order"))
        aid = str(aid)
        self.put("approvals", aid, {"plan": plan, "ticket": tid, "done": False})
        self.put("approval_by_ticket", tid, aid)
        self.set_status(tid, "pending", "awaiting_approval")
        self.set_state(tid, state="awaiting_approval", approval_id=aid, summary="waiting for approval")
        return {"status": "deferred", "summary": "approval %s requested for %s" % (aid, plan["type"])}

    def approval_decided(self, p):
        aid = pick(p, "approval_id", "id", "approval")
        if isinstance(aid, dict):
            aid = pick(aid, "id", "approval_id")
        if not aid:
            subj = pick(p, "subject", "ticket_id")
            aid = self.get("approval_by_ticket", str(subj)) if subj else None
        if not aid:
            return {"status": "rejected", "summary": "approval decision without an approval id"}
        aid = str(aid)
        rec = self.get("approvals", aid)
        if not rec:
            return {"status": "rejected", "summary": "unknown approval %s" % aid}
        if rec.get("done"):
            return self.done("approval %s already processed (%s)" % (aid, rec.get("outcome")))
        decision = self.read_decision(p)
        if decision is None:
            r = self.call("teamchat_get_approval", {"approval_id": aid})
            decision = self.read_decision(r if isinstance(r, dict) else {}, only_status=True)
        if decision is None:
            return self.done("decision for %s unclear, nothing done" % aid)
        t = self.read_ticket(rec["ticket"], {}) or {"id": rec["ticket"], "customer": "", "order": None,
                                                   "text": "", "raw": {}, "meal": None, "status": "open"}
        if decision == "approved":
            res = self.execute(t, rec["plan"], from_approval=True)
        else:
            pl = rec["plan"]
            what = {"refund": "refund", "credit": "store credit"}.get(pl.get("type"), "request")
            amt = (" of %s" % money(pl["amount"])) if pl.get("type") in ("refund", "credit") and pl.get("amount") else ""
            self.reply(rec["ticket"], "rejected", "So sorry, we're unable to go ahead with your %s%s as it was not approved, so nothing has been paid or changed. "
                       "Just reply here if you'd like us to take another look." % (what, amt))
            res = self.finish(t, "approval %s rejected, nothing changed" % aid, stage="rejected")
        rec = self.get("approvals", aid) or rec
        rec.update(done=True, outcome=decision)
        self.put("approvals", aid, rec)
        return res

    @staticmethod
    def read_decision(p, only_status=False):
        keys = ("status",) if only_status else ("decision", "outcome", "result", "verdict", "approved", "status")
        for k in keys:
            v = p.get(k)
            if v is True and k == "approved":
                return "approved"
            if v is False and k == "approved":
                return "rejected"
            if isinstance(v, str):
                w = v.strip().lower()
                if w in APPROVED:
                    return "approved"
                if w in REJECTED:
                    return "rejected"
        return None

    def refund_settled(self, p):
        rid = pick(p, "refund_id", "id", "event_id") or "%s" % pick(p, "order_id", default="?")
        ins, _ = self.store.put_if_absent("settled", str(rid), {"order": pick(p, "order_id"), "amount": pick(p, "amount")})
        return self.done("refund %s settled %s" % (rid, "recorded" if ins else "already recorded"))

    def orphan_message(self, p):
        key = "orphan:" + hashlib.sha1(str(pick(p, "text", "message", "body")).encode()).hexdigest()[:12]
        self.post(key, "A customer message arrived without a ticket id; needs a person (%s)." % key)
        return self.done("customer message without ticket handed to a person")

    # ------------------------------------------------------------ changes
    def find_subscription(self, t, order):
        sid = t["subscription"] or (pick(order, "subscription_id", "subscription") if order else None)
        if not sid:
            m = re.search(r"\b(sub[-_][\w-]+)", t["text"], re.I)
            sid = m.group(1) if m else None
        return str(sid) if sid else None

    def change(self, t, intent, now):
        tid = t["id"]
        oid, order = (self.get_order(t) if (t["order"] or intent == "address") else (None, None))
        sid = self.find_subscription(t, order)
        sub = None
        if sid:
            s = self.call("orders_get_subscription", {"subscription_id": sid})
            sub = None if is_err(s) or not isinstance(s, dict) else (s.get("subscription") if isinstance(s.get("subscription"), dict) else s)
        if intent != "address" and not sub:
            return self.hand_off(t, "subscription not found for this request", order=oid)
        cust = t["customer"] or str((sub or order or {}).get("customer") or "")
        for rec in (sub, order):
            if rec and rec.get("customer") and t["customer"] and str(rec["customer"]) != t["customer"]:
                return self.hand_off(t, "ticket customer does not match the record's customer", order=oid)
        recv = parse_dt(t["created"]) or now
        if recv is None:
            return self.hand_off(t, "no timestamp for the request", order=oid)
        tz = config.DEFAULT_TZ
        cuts = cut.normalise(self.kitchen_cutoffs())
        day = (sub or order or {}).get("delivery_day") or (sub or {}).get("day") or "tue"
        target, closed = cut.box_for(to_local(recv, tz), day, cuts)
        late = closed is not None
        week = week_label(target)
        base = {"ticket": tid, "customer": cust, "order": oid, "sub": sid, "target": target.isoformat(),
                "week": week, "late": late, "closed": closed.isoformat() if closed else None,
                "day": str(day)[:3].lower()}
        if intent == "skip":
            plan = dict(base, type="skip")
        elif intent == "cancel":
            if str((sub or {}).get("status", "")).lower() in ("cancelled", "canceled"):
                self.reply(tid, "already_cancelled", "Your subscription is already cancelled, so there's nothing more to do.")
                return self.finish(t, "subscription already cancelled")
            plan = dict(base, type="cancel")
        elif intent == "pause":
            today = to_local(recv, tz).date()
            ret = parse_date(t["text"], today)
            if ret is None or ret <= target:
                return self.ask(t, "ask_return_week", "Happy to pause your box. Which week would you like it to start again? "
                                "A specific date works best.", "asked customer for a specific return week")
            plan = dict(base, type="pause", until=week_label(ret))
        elif intent == "swap":
            return self.swap(t, sub, base)
        else:
            return self.address(t, order, base, recv, dated=bool((order or {}).get("delivery_date")) or not (sub or order or {}).get("delivery_day"))
        return self.gate_or_run(t, plan)

    def kitchen_cutoffs(self):
        r = self.call("kitchen_get_cutoffs", {})
        return pick(r, "cutoffs", default=r) if isinstance(r, dict) else {}

    # swap
    def known_allergens(self, sub):
        known = {}
        def add(name, al):
            if name:
                known[str(name).lower()] = {str(a).lower() for a in as_list(al)}
        for k in ("meals", "menu", "available_meals", "options", "swap_options", "available"):
            v = sub.get(k)
            if isinstance(v, dict):
                for n, al in v.items():
                    add(n, al.get("allergens") if isinstance(al, dict) else al)
            elif isinstance(v, list):
                for m in v:
                    if isinstance(m, dict):
                        add(pick(m, "name", "meal", "title"), m.get("allergens"))
                    elif k != "meals":
                        known.setdefault(str(m).lower(), None)
                    else:
                        known.setdefault(str(m).lower(), None)
        return known

    def policy_allergens(self):
        known = {}
        try:
            r = self.call("policy_read", {"page_id": "allergens"})
        except Exception as e:
            if is_outage(e):
                raise
            return known
        body = pick(r, "text", "body", "content", default=r if isinstance(r, str) else "")
        for line in str(body).splitlines():
            m = re.match(r"\s*[-*]?\s*([^:\-–]+?)\s*[:\-–]\s*(?:contains\s*)?(.+)$", line)
            if m:
                known[m.group(1).strip().lower()] = {a.lower() for a in as_list(re.sub(r"(?i)^contains\s*", "", m.group(2).rstrip(".")))}
        return known

    @staticmethod
    def _same(a, b):
        a, b = a.strip().lower(), b.strip().lower()
        return a == b or a.rstrip("s") == b.rstrip("s")

    def swap(self, t, sub, base):
        tid = t["id"]
        declared = [str(a).lower() for a in as_list(sub.get("allergens"))]
        known = self.known_allergens(sub)
        text = t["text"].lower()
        meal = t["meal"]
        if not meal:
            m = re.search(r"(?:swap|change|replace|switch|substitute)\b.*?\b(?:for|with|to|by|into)\s+(?:the\s+|a\s+|an\s+)?(.+?)(?:\s+please)?\s*(?:[.!?\n]|$)",
                          t["text"], re.I)
            meal = m.group(1).strip() if m else None
        if not meal:
            return self.ask(t, "ask_meal", "Happy to swap a meal. Which meal would you like instead?", "asked customer which meal")
        meal = str(meal)
        al = None
        for name, a in sorted(known.items(), key=lambda x: -len(x[0])):
            if name == meal.lower() or name in meal.lower():
                if a is not None:
                    al = a
                    break
        if al is None and declared:
            pol = self.policy_allergens()
            for name, a in pol.items():
                if name == meal.lower() or name in meal.lower():
                    al = a
                    break
        if declared:
            if al is None:
                if any(self._same(d, w) for d in declared for w in re.findall(r"[a-z]+", meal.lower())):
                    al = set(declared)
                else:
                    return self.hand_off(t, "cannot confirm allergens of the requested meal against the subscription's allergens",
                                         order=base["order"])
            clash = [d for d in declared if any(self._same(d, a) for a in al)]
            if clash:
                self.reply(tid, "swap_refused", "Thanks for asking. We can't swap in that meal because it contains an "
                           "allergen on your subscription (%s), so we've left your box as it is. "
                           "Tell us if you'd like another option." % ", ".join(clash))
                return self.finish(t, "swap refused: allergen conflict (%s)" % ", ".join(clash), stage="swap_refused")
        if base["late"]:
            return self.hand_off(t, "swap received after the cutoff: apply to the following week's box (%s) by hand" % base["week"],
                                 order=base["order"],
                                 customer_body="Thanks for your swap request. The cutoff for this week's box has passed, so the swap "
                                               "will apply to the following week's box (%s). The team will set it up." % base["week"])
        return self.gate_or_run(t, dict(base, type="swap", meal=meal))

    ADDR_CUES = re.compile(r"(?:deliver|send|ship|post|redirect|bring)\w*\b[^.!?\n]*?\bto\s+(?!me\b|us\b|my\b|our\b|the\b(?! \w+ ?,))(.+)", re.I)
    FROM_NOW_ON = re.compile(r"from now on|going forward|from here on|all (?:my )?(?:future|upcoming|next)|every (?:week|box|delivery)|"
                             r"permanent|in (?:the )?future|for good", re.I)

    @staticmethod
    def clean_address(a):
        a = re.sub(r"(?i)[\s,]*\b(?:instead|please|thanks|thank you|from now on|from next week|going forward|asap)\b[\s.!,]*$", "", a.strip())
        a = re.sub(r"(?i)[\s,]*\b(?:instead|please|thanks|thank you)\b[\s.!,]*$", "", a)
        return a.strip().strip(".!").strip()

    def extract_address(self, text):
        for line in str(text).splitlines():
            if ":" in line:
                tail = line.rsplit(":", 1)[1]
                tail = self.clean_address(tail)
                if len(tail) >= 8 and re.search(r"\d", tail):
                    return tail
        m = self.ADDR_CUES.search(text)
        if m:
            c = self.clean_address(m.group(1).splitlines()[0])
            if len(c) >= 8 and re.search(r"\d", c):
                return c
        m = re.search(r"(?:new address|my address|address|moving to|move to|deliver(?:ed)? to)\s*(?:is|to|:|-)?\s*[:\-]?\s*(.+)", text, re.I)
        if m:
            c = self.clean_address(m.group(1).strip().splitlines()[0])
            c = re.sub(r"(?i)^(?:from now on|going forward)[\s,:]*(?:please)?[\s,:]*", "", c)
            if len(c) >= 8 and re.search(r"\d", c):
                return c
        return None

    def order_date(self, order):
        return self.local_date(pick(order or {}, "delivery_date", "delivered_at", "delivered"), (order or {}).get("tz") or config.DEFAULT_TZ)

    def address(self, t, order, base, recv=None, dated=True):
        tid = t["id"]
        if not order:
            return self.ask(t, "ask_order", "Happy to update your address. Could you tell us your order number?", "asked customer for the order id")
        addr = t["address"] or self.extract_address(t["text"])
        if not addr or len(addr) < 8 or not re.search(r"\d", addr):
            return self.ask(t, "ask_address", "Happy to update your address. Could you send the full new address, including the house number and postcode?",
                            "asked customer for the full address")
        cuts = cut.normalise(self.kitchen_cutoffs())
        recv_local = to_local(recv, config.DEFAULT_TZ) if recv else None

        def closed(o):
            """True when this order's box is already packed / past its cutoff / delivered."""
            status = str(o.get("status") or "").lower().replace("-", "_")
            if status in config.PACKED_STATUSES or o.get("packed"):
                return True
            d = self.order_date(o)
            if d is None or recv_local is None:
                return bool(base.get("late"))
            cd = cut.cutoff_for(d, cuts)
            return cd is not None and recv_local > cd

        oid = base["order"]
        d0 = self.order_date(order)
        late = closed(order) if dated else bool(base.get("late"))
        eligible = [(d0 or date.today(), oid, order)] if not late else []
        if dated and d0 and (t["customer"] or order.get("customer")):
            cust = str(order.get("customer") or t["customer"])
            for i in self._ids(self.call("orders_search", {"customer": cust})):
                if i == oid:
                    continue
                o2 = self.call("orders_get", {"order_id": i})
                if is_err(o2) or not isinstance(o2, dict) or str(o2.get("customer") or cust) != cust:
                    continue
                d2 = self.order_date(o2)
                if d2 and d2 > d0 and not closed(o2):
                    eligible.append((d2, i, o2))
        eligible.sort(key=lambda x: (x[0], x[1]))
        if not eligible:
            targets = []
        elif self.FROM_NOW_ON.search(t["text"]):
            targets = [e[1] for e in eligible]
        else:
            targets = [eligible[0][1]]
        nxt = next((e[0] for e in eligible if e[1] in targets), None) if dated else None
        if dated and nxt is None and d0:
            nxt = d0 + timedelta(days=7)
        plan = dict(base, type="address", address=str(addr), packed=late, late=late, orders=targets,
                    week=week_label(nxt) if nxt else base["week"], target=nxt.isoformat() if nxt else base["target"])
        return self.gate_or_run(t, plan)

    # ------------------------------------------------------------ execute (once, idempotent keys)
    def record_change(self, plan):
        rec = {k: plan.get(k) for k in ("type", "sub", "day", "target", "week", "late", "closed", "until", "ticket")}
        key = "%s:%s:%s" % (plan["type"], plan.get("sub") or plan.get("order"), plan.get("target") or plan.get("until") or "")
        self.put("changes", key, rec)
        self.index_add("changes", key)
        if plan.get("sub"):
            s = self.get("subs", plan["sub"], {}) or {}
            s["day"] = plan.get("day") or s.get("day")
            self.put("subs", plan["sub"], s)
            self.index_add("subs", plan["sub"])

    def execute(self, t, plan, from_approval=False):
        tid, typ = plan["ticket"], plan["type"]
        late = plan.get("late")
        if typ in ("refund", "credit"):
            return self.pay(t, plan)
        if typ == "skip":
            r = self.call("subscription_skip", {"subscription_id": plan["sub"], "week": plan["week"],
                                                "idempotency_key": "skip:%s:%s" % (plan["sub"], plan["week"])})
            body = "All done: we've skipped your box for the week of delivery %s." % plan["target"]
            if late:
                body = ("The cutoff for this week's box has passed, so it will still arrive. We've skipped the following "
                        "week's box instead (delivery %s)." % plan["target"])
        elif typ == "pause":
            r = self.call("subscription_pause", {"subscription_id": plan["sub"], "until_week": plan["until"],
                                                 "idempotency_key": "pause:%s:%s" % (plan["sub"], plan["until"])})
            body = "All done: your subscription is paused until the week %s." % plan["until"]
            if late:
                body += " This week's box has already closed, so it will still arrive."
        elif typ == "cancel":
            r = self.call("subscription_cancel", {"subscription_id": plan["sub"],
                                                  "idempotency_key": "cancel:%s" % plan["sub"]})
            body = "Your subscription is cancelled. We're sorry to see you go."
            if late:
                body += " This week's box has already closed, so it will still arrive."
        elif typ == "swap":
            r = self.call("subscription_swap", {"subscription_id": plan["sub"], "meal": plan["meal"],
                                                "idempotency_key": "swap:%s:%s:%s" % (plan["sub"], slug(plan["meal"]), plan["week"])})
            body = "All done: we've swapped in %s for your next box." % plan["meal"]
        elif typ == "address":
            targets = plan.get("orders") if "orders" in plan else ([] if (late or plan.get("packed")) else [plan["order"]])
            if not targets:
                self.post("address-next:%s" % plan["order"], "Address change for order %s (ticket %s) applies to the following "
                          "week's box only; current order left untouched." % (plan["order"], tid))
                self.reply(tid, "address_next", "Thanks for letting us know. Your current box is past the cutoff or already packed, so "
                           "we can't change it. Your new address will apply from the following week's box (%s)." % plan["week"])
                self.record_change(plan)
                return self.finish(t, "address change applies to the following week only", stage="address_next")
            r = None
            for o in targets:
                r = self.call("orders_update_address", {"order_id": o, "address": plan["address"],
                                                        "idempotency_key": "address:%s:%s" % (
                                                            o, hashlib.sha1(plan["address"].encode()).hexdigest()[:10])})
                if is_err(r):
                    break
            body = "All done: your delivery address is updated."
            if late or plan.get("packed"):
                body = ("Thanks for letting us know. Your current box is past the cutoff or already packed, so it will go to the old "
                        "address. Your new address is set from the following week's box (%s)." % plan["week"])
        else:
            return self.hand_off(t, "unknown action", order=plan.get("order"))
        if is_err(r):
            return self.hand_off(t, "tool refused %s: %s" % (typ, r.get("error")), order=plan.get("order"))
        self.record_change(plan)
        self.reply(tid, "done:" + typ, body)
        return self.finish(t, "%s done" % typ, stage="done")

    # ------------------------------------------------------------ money
    def pay(self, t, plan):
        tid, oid, typ = plan["ticket"], plan["order"], plan["type"]
        done = self.get("money", "%s:%s:%s" % (typ, oid, tid))
        if done:
            return self.finish(t, "%s already paid" % typ)
        pay = self.call("payments_get", {"order_id": oid})
        if is_err(pay) or not isinstance(pay, dict):
            return self.hand_off(t, "payments record not available", order=oid)
        remaining = to_cents(pay.get("remaining", pay.get("remaining_cents")), "remaining")
        if typ == "credit":
            r = self.call("payments_issue_credit", {"order_id": oid, "amount": int(plan["amount"]),
                                                    "reason": "Spoiled item (photo received), ticket %s" % tid,
                                                    "idempotency_key": "credit:%s:%s" % (oid, tid)})
            if is_err(r):
                return self.hand_off(t, "credit refused: %s" % r.get("error"), order=oid)
            amount = int(plan["amount"])
            self.put("money", "credit:%s:%s" % (oid, tid), {"amount": amount})
            self.reply(tid, "credit", "So sorry about that. We've added %s of store credit to your account for the spoiled item." % money(amount))
            return self.finish(t, "store credit %s issued" % money(amount))
        amount = min(int(plan["amount"]), remaining) if remaining is not None else int(plan["amount"])
        if amount <= 0:
            return self.hand_off(t, "nothing left to refund on the order", order=oid)
        refunded_before = self.store.put_if_absent("refund_before", "%s:%s" % (oid, tid),
                                                   to_cents(pay.get("refunded"), "refunded") or 0)[1]
        key = "refund:%s:%s" % (oid, tid)
        ok = False
        for _ in range(config.REFUND_ATTEMPTS):
            try:
                r = self.call("payments_refund", {"order_id": oid, "amount": amount,
                                                  "reason": "%s item, ticket %s" % ("Spoiled" if plan.get("kind") == "spoiled" else "Missing", tid),
                                                  "idempotency_key": key})
            except Exception as e:
                if not is_outage(e):
                    raise
                try:
                    now_p = self.call("payments_get", {"order_id": oid})
                    if isinstance(now_p, dict) and (to_cents(now_p.get("refunded"), "refunded") or 0) >= refunded_before + amount:
                        ok = True
                        break
                except Exception as e2:
                    if not is_outage(e2):
                        raise
                continue
            if is_err(r):
                return self.hand_off(t, "refund refused: %s" % r.get("error"), order=oid)
            ok = True
            break
        if not ok:
            self.post("refund-stuck:%s:%s" % (oid, tid), "Refund for order %s (ticket %s) did not go through after %d tries; please check "
                      "payments before anything is retried." % (oid, tid, config.REFUND_ATTEMPTS))
            self.reply(tid, "refund_in_progress", "Thanks for your patience. Your refund is in progress and the team is making sure it goes through. "
                       "We'll be in touch if anything is needed.")
            return self.finish(t, "refund in progress, escalated", status="open", stage="refund_stuck")
        self.put("money", "refund:%s:%s" % (oid, tid), {"amount": amount})
        self.reply(tid, "refund", "So sorry about that. We've refunded %s to your original card. It can take a few days to show up." % money(amount))
        return self.finish(t, "refund %s issued" % money(amount))

    # ------------------------------------------------------------ packing report
    def schedule(self, kind, payload, now):
        if kind != "schedule.packing_report":
            return self.done("nothing to do")
        if now is None:
            return {"status": "rejected", "summary": "packing report needs a time"}
        local = to_local(now)
        monday = local.date() - timedelta(days=local.date().weekday())
        week = week_label(monday)
        done = self.get("reports", week)
        if done:
            return self.done("packing report for %s already filed" % week)
        cuts = cut.normalise(self.kitchen_cutoffs())
        changes = [self.get("changes", k) for k in self.get("index", "changes", [])]
        subs = {s: self.get("subs", s, {}) for s in self.get("index", "subs", [])}
        lines = []
        for day in sorted(cuts, key=lambda d: cut.DAYS.index(d)):
            dd = (monday + timedelta(days=cut.DAYS.index(day))).isoformat()
            mine = [c for c in changes if c and c.get("day") == day and c.get("target") == dd]
            cnt = lambda k: len([c for c in mine if c["type"] == k])
            late = len([c for c in changes if c and c.get("day") == day and c.get("closed") == dd])
            gone = len({c["sub"] for c in mine if c["type"] in ("skip", "pause", "cancel")})
            boxes = max(len([s for s, v in subs.items() if v.get("day") == day]) - gone, 0)
            lines.append("%s %s: boxes %d, skips %d, pauses %d, cancels %d, swaps %d, late changes moved to the following week %d" % (
                day, dd, boxes, cnt("skip"), cnt("pause"), cnt("cancel"), cnt("swap"), late))
        summary = ("Packing report %s (changes after a cutoff counted for the following week; counts come from changes the desk handled): "
                   % week) + "; ".join(lines)
        r = self.call("kitchen_file_packing_report", {"week": week, "summary": summary[:2000],
                                                      "idempotency_key": "packing_report:%s" % week})
        if is_err(r):
            return {"status": "handled", "summary": "packing report refused: %s" % r.get("error")}
        self.put("reports", week, {"filed": True})
        return self.done("packing report %s filed" % week)
