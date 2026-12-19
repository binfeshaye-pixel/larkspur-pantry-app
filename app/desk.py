"""The box desk: one delivery in, decisions stored by business id, every write idempotent."""
import hashlib
import re
from decimal import Decimal

from . import config, rules
from .util import (box_timing, box_timing_for, cents, day_key, fld, fmt_minor, get_tz, is_outage, meal_allergens, meal_name,
                   meal_price_minor, parse_amounts, parse_dt, unwrap, week_label, WEEKDAYS)

APPROVE = {"approved", "approve", "granted", "accepted", "yes"}
REJECT = {"rejected", "reject", "denied", "deny", "declined", "refused", "no"}


def first(d, *names):
    if isinstance(d, dict):
        for n in names:
            v = d.get(n)
            if isinstance(v, dict):
                v = v.get("id")
            if v not in (None, "", [], {}):
                return v
    return None


def short(s):
    return hashlib.sha1(str(s).encode()).hexdigest()[:10]


class Desk:
    def __init__(self, version, world, store, log=None, llm=None):
        self.version, self.world, self.store, self._log, self.llm = version, world, store, log, llm

    # ------------------------------------------------------------ plumbing
    def log(self, event, **kw):
        if self._log:
            try:
                self._log(event, **kw)
            except Exception:
                pass

    def call(self, tool, args):
        """(ok, response, error). Outages propagate; other refusals are answers."""
        try:
            res = self.world.call(tool, args)
        except Exception as e:
            if is_outage(e):
                raise
            return False, {}, str(e) or "refused"
        return unwrap(res)

    def handle(self, delivery):
        kind = str(delivery.get("kind") or "")
        payload = delivery.get("payload") or {}
        now = parse_dt(delivery.get("virtual_now")) if delivery.get("virtual_now") else None
        if kind == "approval.decided":
            return self.approval_decided(payload)
        if kind == "refund.settled":
            return self.refund_settled(payload)
        if kind == "schedule.packing_report":
            return self.packing_report(now)
        if kind.startswith("schedule."):
            return self.out("handled", "nothing to do")
        if first(payload, "ticket_id", "ticket") or first(payload, "text", "message", "body"):
            return self.ticket(delivery, now)
        return self.out("rejected", "nothing to act on")

    @staticmethod
    def out(status, summary):
        return {"status": status, "summary": summary}

    def save(self, st):
        self.store.put("ticket", st["tid"], st)

    # ------------------------------------------------------------ customer messages
    def signed(self, body):
        return "%s\n\n%s" % (body, config.SIGNATURE)

    def reply(self, st, purpose, body):
        name = "reply:" + purpose
        if st["steps"].get(name) or st.get("merged"):
            return
        ok, _, err = self.call("helpdesk_reply", {"ticket_id": st["tid"], "text": self.signed(body),
                                                   "idempotency_key": "reply:%s:%s" % (st["tid"], purpose)})
        if ok or (err and "merged" in err):
            st["steps"][name] = True
            self.save(st)

    def set_status(self, st, status):
        name = "status:" + status
        if st["steps"].get(name) or st.get("merged"):
            return
        ok, _, err = self.call("helpdesk_set_status", {"ticket_id": st["tid"], "status": status,
                                                        "idempotency_key": "status:%s:%s" % (st["tid"], status)})
        if ok:
            st["steps"][name] = True
            self.save(st)

    def finish(self, st, summary, status="handled"):
        st["final"] = status == "handled"
        st["summary"] = summary
        self.save(st)
        return self.out(status, summary)

    def handoff(self, st, why, message=None):
        """Hand to a person: tell the customer (no promises), ticket pending, record it, post if a channel is named."""
        self.reply(st, "handoff", message or "Thanks for getting in touch. I've passed this to a team member who will look at it and follow up with you.")
        self.set_status(st, "pending")
        self.store.put("handoff", st["tid"], {"why": why, "customer": st.get("customer"), "order": st.get("order_id")})
        channel = config.OFFICE_CHANNEL if st.get("office") else config.HANDOFF_CHANNEL
        if channel and not st["steps"].get("handoff_post"):
            ok, _, _ = self.call("teamchat_post", {"channel": channel, "idempotency_key": "handoff:%s:%s" % (st["tid"], short(why)),
                                                   "text": "Ticket %s needs a person: %s" % (st["tid"], why)})
            st["steps"]["handoff_post"] = True   # a refused post (channel_unknown) is recorded, not retried
            self.save(st)
        return self.finish(st, "handed to a person: " + why)

    def ask(self, st, purpose, body, summary):
        self.reply(st, purpose, body)
        self.set_status(st, "pending")
        return self.finish(st, "asked the customer: " + summary)

    # ------------------------------------------------------------ ticket flow
    def ticket(self, delivery, now):
        p = delivery.get("payload") or {}
        tid = first(p, "ticket_id", "ticket", "id")
        if not tid:
            return self.out("rejected", "no ticket id to act on")
        tid = str(tid)
        with self.store.named_lock("ticket:%s" % tid):
            st = self.store.get("ticket", tid) or {"tid": tid, "steps": {}}
            if "rules" not in st and not st.get("plan") and not st.get("phase"):
                # the rule set a record is opened under; records without it were opened by the previous version
                st["rules"] = "v2" if (now is not None and now >= parse_dt(config.CHANGE_AT)) else "v1"
            ptext = first(p, "text", "message", "body")
            if st.get("phase") == "awaiting_approval":
                return self.out("deferred", st.get("summary") or "waiting for approval")
            if st.get("final") and (ptext is None or st.get("hash") == short(ptext)):
                return self.out("handled", st.get("summary") or "already handled")
            if st.get("phase") == "ready":
                return self.run_plan(st, st["plan"])
            ok, resp, err = self.call("helpdesk_get_ticket", {"ticket_id": tid})
            if not ok:
                return self.out("rejected", "ticket not found: %s" % err)
            if fld(resp, "ticket", "merged_into", "merged_into_ticket_id"):
                st["merged"] = True
                return self.finish(st, "ticket already merged, no reply")
            text = fld(resp, "ticket", "text", "body", "message", "description") or ptext or ""
            st["hash"] = short(text)
            st["customer"] = str(fld(resp, "ticket", "customer", "customer_id") or first(p, "customer", "customer_id") or "")
            st["order_id"] = first({"o": fld(resp, "ticket", "order_id", "order")}, "o") or first(p, "order_id", "order")
            st["office"] = st["customer"].startswith(config.OFFICE_PREFIX)
            st["sub_id"] = first({"s": fld(resp, "ticket", "subscription_id", "subscription")}, "s") or first(p, "subscription_id", "subscription") or rules.subscription_id(text)
            st["text"] = text
            self.save(st)
            if not text.strip():
                return self.ask(st, "ask_details", "Thanks for writing in. Could you tell us a little more about what you need?", "no message text")
            kind = rules.classify(text)
            st["kind"] = kind
            attach = p.get("attachments") or fld(resp, "ticket", "attachments", "photos")
            if kind in ("missing", "spoiled", "mixed"):
                return self.complaint(st, kind, text, attach, now)
            if kind in ("cancel", "pause", "skip", "swap", "address"):
                return self.change(st, kind, text, now)
            return self.handoff(st, "request not recognised")

    # ---- complaints
    def complaint(self, st, kind, text, attach, now):
        tid = st["tid"]
        order_id = st.get("order_id")
        if not order_id:
            ok, resp, _ = self.call("orders_search", {"customer": st["customer"]}) if st["customer"] else (False, {}, "")
            ids = resp.get("items") or resp.get("orders") or resp.get("order_ids") or [] if ok else []
            ids = [first({"i": i}, "i") for i in ids] if isinstance(ids, list) else []
            if len(ids) != 1:
                return self.ask(st, "ask_order", "Sorry about that! Could you send us your order number so we can look into it?", "order number")
            order_id = st["order_id"] = str(ids[0])
        # duplicate complaints about the same box: first ticket wins, the second is merged into it (REQ-06)
        _, claimed = self.store.put_if_absent("box_claim", "%s|%s" % (st["customer"], order_id), tid)
        if claimed != tid:
            if not st["steps"].get("merge"):
                ok, _, err = self.call("helpdesk_merge", {"ticket_id": tid, "into_ticket_id": claimed,
                                                          "idempotency_key": "merge:%s:%s" % (tid, claimed)})
                if ok or (err and "merged" in err):
                    st["steps"]["merge"] = True
                    st["merged"] = True
                    self.save(st)
                else:
                    return self.handoff(st, "could not merge duplicate into %s: %s" % (claimed, err))
            return self.finish(st, "duplicate of %s: merged, no second action" % claimed)
        ok, resp, err = self.call("orders_get", {"order_id": order_id})
        if not ok:
            return self.ask(st, "ask_order", "Sorry about that! We couldn't find that order. Could you double-check the order number for us?", "order not found")
        ocust = fld(resp, "order", "customer", "customer_id")
        if ocust and st["customer"] and str(ocust) != st["customer"]:
            return self.handoff(st, "order belongs to another customer")
        st["customer"] = st["customer"] or str(ocust or "")
        st["office"] = st["customer"].startswith(config.OFFICE_PREFIX)
        total = fld(resp, "order", "total", "total_minor", "total_cents")
        delivered = fld(resp, "order", "delivered_at", "delivered")
        otz = get_tz(fld(resp, "order", "tz") or config.TZ)
        flagged = [f for f in config.FINAL_SALE_FLAGS if fld(resp, "order", f) in (True, "true", "True", 1)]
        st["sub_id"] = st.get("sub_id") or first({"s": fld(resp, "order", "subscription_id", "subscription")}, "s")
        if flagged:
            return self.handoff(st, "%s order, claim needs a person" % "/".join(flagged))
        if kind == "mixed" or rules.is_whole_box(text):
            return self.handoff(st, "whole box or mixed complaint needs a person")
        d = parse_dt(delivered, naive_tz=otz) if delivered else None
        if d is None or now is None:
            return self.handoff(st, "delivery date or current date unavailable")
        if (now - d).total_seconds() > config.COMPLAINT_WINDOW_DAYS * 86400:
            return self.handoff(st, "outside the %d-day complaint window" % config.COMPLAINT_WINDOW_DAYS)
        if kind == "spoiled" and not rules.has_photo(text, attach):
            return self.ask(st, "ask_photo", "We're so sorry about that! Could you send us a photo of the item so we can sort it out?", "photo needed")
        # amount: meal prices from the records; the customer's own figure only when no meal is named
        amount = None
        items = fld(resp, "order", "items", "meals", "lines")
        meals = [m for m in items if isinstance(m, dict)] if isinstance(items, list) else []
        if not any(meal_name(m).lower() in text.lower() for m in meals if meal_name(m)) and st["sub_id"]:
            ok, sresp, _ = self.call("orders_get_subscription", {"subscription_id": str(st["sub_id"])})
            meals = fld(sresp, "subscription", "meals") if ok else None
        if meals:
            hits = []
            for m in meals or []:
                n = meal_name(m).lower()
                if n and n in text.lower():
                    hits.append(m)
            if hits:
                prices = [meal_price_minor(m) for m in hits]
                if any(x is None for x in prices):
                    return self.handoff(st, "meal price not in the records")
                amount = sum(prices)
        if amount is None:
            seen = parse_amounts(text)
            if len(seen) == 1:
                amount = cents(next(iter(seen)))
            elif len(seen) > 1:
                return self.ask(st, "ask_amount", "Sorry about that! Could you tell us which item was affected and how much it cost?", "amount unclear")
            else:
                return self.ask(st, "ask_item", "Sorry about that! Could you tell us which item was affected?", "which item")
        try:
            if total is not None and amount > int(total):
                return self.handoff(st, "claimed amount above the order total")
        except (TypeError, ValueError):
            pass
        if st.get("rules") == "v2":
            plan = {"kind": "refund", "order_id": str(order_id), "amount": int(amount)}
            if kind == "spoiled":
                plan["spoiled"] = True
        else:
            plan = {"kind": "refund" if kind == "missing" else "credit", "order_id": str(order_id), "amount": int(amount)}
        return self.decide(st, plan)

    # ---- subscription changes
    def change(self, st, kind, text, now):
        tid = st["tid"]
        if now is None:
            return self.handoff(st, "current time unavailable")
        order = None
        if kind == "address":
            if not st.get("order_id"):
                return self.ask(st, "ask_order", "Happy to help with that! Could you send us your order number?", "order number")
            addr = rules.new_address(text)
            if not addr:
                return self.ask(st, "ask_address", "Happy to update that! What's the new delivery address?", "new address")
            ok, oresp, _ = self.call("orders_get", {"order_id": str(st["order_id"])})
            if not ok:
                return self.ask(st, "ask_order", "We couldn't find that order. Could you double-check the order number?", "order not found")
            ocust = fld(oresp, "order", "customer", "customer_id")
            if ocust and st["customer"] and str(ocust) != st["customer"]:
                return self.handoff(st, "order belongs to another customer")
            st["customer"] = st["customer"] or str(ocust or "")
            st["office"] = st["customer"].startswith(config.OFFICE_PREFIX)
            st["sub_id"] = st.get("sub_id") or first({"s": fld(oresp, "order", "subscription_id", "subscription")}, "s")
            day = None
            delivered = fld(oresp, "order", "delivered_at", "delivered")
            if delivered:
                dd = parse_dt(delivered, naive_tz=get_tz(fld(oresp, "order", "tz") or config.TZ))
                day = WEEKDAYS[dd.weekday()] if dd else None
            if st.get("sub_id"):
                ok, sresp, _ = self.call("orders_get_subscription", {"subscription_id": str(st["sub_id"])})
                day = day_key(fld(sresp, "subscription", "delivery_day", "day")) or day if ok else day
            return self.timed(st, kind, day, now, {"kind": "address", "order_id": str(st["order_id"]), "address": addr,
                                                   "order_date": str(fld(oresp, "order", "delivery_date") or "")[:10],
                                                   "customer": st["customer"]})
        if not st.get("sub_id") and st.get("order_id"):
            ok, oresp, _ = self.call("orders_get", {"order_id": str(st["order_id"])})
            if ok:
                st["sub_id"] = first({"s": fld(oresp, "order", "subscription_id", "subscription")}, "s")
        if not st.get("sub_id"):
            return self.handoff(st, "no subscription id on the ticket")
        sub_id = str(st["sub_id"])
        ok, sresp, err = self.call("orders_get_subscription", {"subscription_id": sub_id})
        if not ok:
            return self.handoff(st, "subscription lookup failed: %s" % err)
        scust = fld(sresp, "subscription", "customer", "customer_id")
        if scust and st["customer"] and str(scust) != st["customer"]:
            return self.handoff(st, "subscription belongs to another customer")
        st["customer"] = st["customer"] or str(scust or "")
        st["office"] = st["customer"].startswith(config.OFFICE_PREFIX)
        sstatus = str(fld(sresp, "subscription", "status") or "").lower()
        day = day_key(fld(sresp, "subscription", "delivery_day", "day"))
        self.registry(sub_id, day=day, status=sstatus)
        if sstatus in ("cancelled", "canceled") and kind != "cancel":
            return self.ask(st, "sub_cancelled", "Your subscription is currently cancelled, so there's nothing to change. Let us know if you'd like to restart it!", "subscription cancelled")
        if kind == "cancel":
            if sstatus in ("cancelled", "canceled"):
                self.reply(st, "done", "Your subscription is already cancelled. We're sorry to see you go!")
                self.set_status(st, "solved")
                return self.finish(st, "already cancelled")
            return self.decide(st, {"kind": "cancel", "sub_id": sub_id})
        if kind == "swap":
            want = rules.swap_target(text)
            if not want:
                return self.ask(st, "ask_meal", "Happy to swap! Which meal would you like instead?", "which meal")
            allergens = [str(a).strip().lower() for a in (fld(sresp, "subscription", "allergens") or []) if str(a).strip()]
            hit = None
            for key in ("available_swaps", "meals"):   # the wanted meal is normally one of the offered swaps
                for m in fld(sresp, "subscription", key) or []:
                    if hit is None and meal_name(m).strip().lower() == want.strip().lower():
                        hit = m
            mal = meal_allergens(hit) if hit is not None else None
            clash = [a for a in allergens if a in want.lower() or (mal and a in mal)]
            if clash:
                return self.ask(st, "swap_refused", "Sorry, we can't swap to %s because it contains %s, which is on your account as an allergen. "
                                "Is there another meal you'd like?" % (want, ", ".join(clash)), "swap refused for allergen")
            if allergens and mal is None:
                return self.handoff(st, "swap meal allergens not in the records")
            plan = {"kind": "swap", "sub_id": sub_id, "meal": want}
        elif kind == "skip":
            plan = {"kind": "skip", "sub_id": sub_id}
            from datetime import timedelta
            local_today = now.astimezone(get_tz()).date()
            named = rules.until_date(text, local_today - timedelta(days=local_today.weekday()))
            if named:
                plan["named"] = named.isoformat()   # the customer named the week: skip that box, not the next one
        else:
            weeks = rules.weeks_requested(text)
            until = rules.until_date(text, now.astimezone(get_tz()).date()) if not weeks else None
            if until:
                plan = {"kind": "pause", "sub_id": sub_id, "until_date": until.isoformat()}
                return self.timed(st, kind, day, now, plan)
            if not weeks:
                return self.ask(st, "ask_weeks", "Happy to pause your box! For how many weeks would you like to pause?", "pause length")
            plan = {"kind": "pause", "sub_id": sub_id, "weeks": weeks}
        return self.timed(st, kind, day, now, plan)

    def timed(self, st, kind, day, now, plan):
        if day not in config.CUTOFFS:
            return self.handoff(st, "delivery day unknown")
        if plan.get("named"):
            from datetime import date as _date
            t = box_timing_for(now, day, _date.fromisoformat(plan["named"]))
        else:
            t = box_timing(now, day)
        plan["late"] = t["late"]
        plan["day"] = day
        target = t["target"]
        plan["week"] = week_label(target)
        if plan["kind"] == "pause":
            from datetime import date, timedelta
            if plan.get("until_date"):
                plan["until"] = week_label(date.fromisoformat(plan["until_date"]))
            else:
                plan["until"] = week_label(target + timedelta(days=7 * plan["weeks"]))
        if plan["kind"] == "address" and plan.get("order_date") and plan["order_date"] != target.isoformat():
            # the ticket names a box that is not the one this change applies to: find the order of the target box
            ok, sr, _ = self.call("orders_search", {"customer": plan["customer"]})
            ids = (sr.get("order_ids") or sr.get("orders") or sr.get("items") or []) if ok else []
            found = None
            for i in [first({"i": x}, "i") for x in ids][:8]:
                if str(i) == plan["order_id"]:
                    continue
                ok, orr, _ = self.call("orders_get", {"order_id": str(i)})
                if ok and str(fld(orr, "order", "delivery_date") or "")[:10] == target.isoformat():
                    found = str(i)
                    break
            if not found:
                return self.handoff(st, "no order found for the %s box of %s" % (day, target.isoformat()))
            plan["order_id"] = found
        if t["late"] and plan["kind"] == "swap":
            # no tool can aim these at the following week's box: a person applies them from that week
            plan["kind"] = "late_" + plan["kind"]
            return self.handoff(st, "late %s after the %s cutoff, applies to the following week's box" % (kind, day),
                                "Thanks for letting us know! This week's box is already being packed, so the change will apply from the following week's box. "
                                "A team member will make sure it's set up.")
        return self.decide(st, plan)

    # ---- approvals
    def decide(self, st, plan):
        amount = plan.get("amount", 0)
        st["plan"] = plan
        limit, accounts = config.AUTO_LIMIT_MINOR, False
        if st.get("rules") == "v2" and plan["kind"] == "refund":
            accounts = True
            limit = config.SPOILED_AUTO_LIMIT_MINOR if plan.get("spoiled") else config.MISSING_AUTO_LIMIT_MINOR
        needs = st.get("office") or (plan["kind"] in ("refund", "credit") and amount > limit)
        if not needs:
            st["phase"] = "ready"
            self.save(st)
            return self.run_plan(st, plan)
        channel = config.OFFICE_CHANNEL if st.get("office") else (config.ACCOUNTS_CHANNEL if accounts else config.APPROVAL_CHANNEL)
        if not channel:
            st.pop("plan", None)
            return self.handoff(st, "%s needs approval and no approval channel is configured" % plan["kind"])
        subject = plan.get("order_id") if plan["kind"] == "address" else st["tid"]
        reason = "%s%s on ticket %s (customer %s)" % (plan["kind"], (" of " + fmt_minor(amount)) if amount else "", st["tid"], st["customer"])
        ok, resp, err = self.call("teamchat_request_approval", {
            "channel": channel, "subject": subject, "amount": int(amount), "reason": reason,
            "idempotency_key": "approval:%s:%s:%s" % (st["tid"], plan["kind"], plan.get("order_id") or plan.get("sub_id"))})
        if not ok:
            st.pop("plan", None)
            return self.handoff(st, "approval request refused (%s)" % err)
        aid = first(resp, "approval_id", "id") or first(resp.get("approval") if isinstance(resp.get("approval"), dict) else {}, "approval_id", "id")
        plan["approval_id"] = str(aid) if aid else None
        st["phase"] = "awaiting_approval"
        if aid:
            self.store.put("approval_idx", str(aid), st["tid"])
        st["summary"] = "waiting for approval of %s" % plan["kind"]
        self.save(st)
        # no customer message while waiting: the only message is the outcome (REQ-18: one neutral follow-up, no promises)
        self.set_status(st, "pending")
        return self.out("deferred", st["summary"])

    @staticmethod
    def decision_word(p):
        for k in ("decision", "outcome", "result", "verdict", "status", "state"):
            v = p.get(k)
            if isinstance(v, str):
                w = v.strip().lower()
                if w in APPROVE:
                    return "approved"
                if w in REJECT:
                    return "rejected"
        if isinstance(p.get("approved"), bool):
            return "approved" if p["approved"] else "rejected"
        return None

    def approval_decided(self, p):
        aid = first(p, "approval_id", "id")
        subject = first(p, "subject", "ticket_id")
        if p.get("signature_valid") is False or p.get("verified") is False:
            return self.out("rejected", "signature not verified")
        if not aid and not subject:
            return self.out("rejected", "decision carries no approval id")
        word = self.decision_word(p)
        tid = self.store.get("approval_idx", str(aid)) if aid else None
        ginfo = None
        if aid:
            ok, gresp, _ = self.call("teamchat_get_approval", {"approval_id": str(aid)})
            if ok:
                ginfo = str(fld(gresp, "approval", "status", "decision") or "").strip().lower()
            if not tid and ok:
                tid = first({"s": fld(gresp, "approval", "subject")}, "s")
        tid = str(tid or subject or "")
        if not tid:
            return self.out("rejected", "decision cannot be matched")
        with self.store.named_lock("ticket:%s" % tid):
            st = self.store.get("ticket", tid)
            plan = (st or {}).get("plan")
            if not plan or (aid and plan.get("approval_id") and plan["approval_id"] != str(aid)):
                return self.out("rejected", "decision cannot be matched to a request")
            if st.get("phase") in ("executed", "rejected"):
                return self.out("handled", "decision already processed")
            if ginfo in APPROVE | REJECT:
                word = "approved" if ginfo in APPROVE else "rejected"
            elif ginfo == "pending":
                word = None
            if word is None:
                return self.out("deferred", "no explicit decision yet, nothing done")
            if word == "rejected":
                st["phase"] = "rejected"
                self.reply(st, "rejected", "Thanks for your patience. We haven't been able to make this change automatically, so a team member will follow up with you about it.")
                self.set_status(st, "pending")
                self.store.put("handoff", st["tid"], {"why": "approval rejected", "customer": st.get("customer"), "order": st.get("order_id")})
                return self.finish(st, "approval rejected: no action")
            st["phase"] = "ready"
            self.save(st)
            return self.run_plan(st, plan)

    # ---- acting on a plan
    def run_plan(self, st, plan):
        k = plan["kind"]
        if k in ("refund", "credit"):
            return self.pay(st, plan)
        tid = st["tid"]
        args, tool = {}, None
        if k == "cancel":
            tool, args, key = "subscription_cancel", {"subscription_id": plan["sub_id"]}, "cancel:%s" % plan["sub_id"]
            msg = "Your subscription has been cancelled. We're sorry to see you go, and you're always welcome back!"
        elif k == "skip":
            tool, args, key = "subscription_skip", {"subscription_id": plan["sub_id"], "week": plan["week"]}, "skip:%s:%s" % (plan["sub_id"], plan["week"])
            msg = "All done: we've skipped your box for %s." % plan["week"]
        elif k == "pause":
            tool, args, key = "subscription_pause", {"subscription_id": plan["sub_id"], "until_week": plan["until"]}, "pause:%s:%s" % (plan["sub_id"], plan["until"])
            msg = "All done: your box is paused until %s." % plan["until"]
        elif k == "swap":
            tool, args, key = "subscription_swap", {"subscription_id": plan["sub_id"], "meal": plan["meal"]}, "swap:%s:%s" % (plan["sub_id"], short(plan["meal"]))
            msg = "All done: we've swapped in %s for your next box." % plan["meal"]
        else:
            tool, args, key = "orders_update_address", {"order_id": plan["order_id"], "address": plan["address"]}, "address:%s:%s" % (plan["order_id"], short(plan["address"]))
            msg = "All done: your delivery address has been updated."
        if plan.get("late") and k in ("skip", "pause", "address"):
            msg += " As this week's box is already being packed, the change starts with the following week's box."
        if not st["steps"].get("do"):
            ok, _, err = self.call(tool, dict(args, idempotency_key=key))
            if not ok:
                st["phase"] = None
                return self.handoff(st, "%s refused by the system: %s" % (k, err))
            st["steps"]["do"] = True
            self.save(st)
            self.log_change(st, plan)
        self.reply(st, "done", msg)
        self.set_status(st, "solved")
        st["phase"] = "executed"
        return self.finish(st, "%s done" % k)

    def pay(self, st, plan):
        order_id, kind, amount = plan["order_id"], plan["kind"], int(plan["amount"])
        tid = st["tid"]
        try:
            with self.store.named_lock("order:%s" % order_id):
                if not st["steps"].get("paid"):
                    ok, pr, err = self.call("payments_get", {"order_id": order_id})
                    if not ok:
                        st["phase"] = None
                        return self.handoff(st, "payment record unavailable: %s" % err)

                    def num(*names):
                        v = fld(pr, "payments", *names)
                        return int(Decimal(str(v))) if v is not None else None
                    remaining = num("remaining", "remaining_minor", "remaining_cents")
                    paid, refunded, credited = num("paid", "paid_minor"), num("refunded", "refunded_minor") or 0, num("credited", "credited_minor") or 0
                    if remaining is None and paid is not None:
                        remaining = paid - refunded - credited
                    moved = refunded if kind == "refund" else credited
                    done = False
                    if "pay_before" in st:   # an earlier attempt may have gone through: check before any retry (REQ-12)
                        done = moved >= st["pay_before"] + amount
                    else:
                        st["pay_before"] = moved
                        self.save(st)
                    if not done:
                        if kind == "refund" and (remaining is None or amount > remaining):
                            st["phase"] = None
                            return self.handoff(st, "refund of %s exceeds what remains on the order" % fmt_minor(amount))
                        tool = "payments_refund" if kind == "refund" else "payments_issue_credit"
                        why = ("Spoiled item with photo, ticket %s" % tid if plan.get("spoiled") else "Missing or damaged item, ticket %s" % tid) if kind == "refund" else "Spoiled item with photo, ticket %s" % tid
                        ok, _, err = self.call(tool, {"order_id": order_id, "amount": amount, "reason": why,
                                                      "idempotency_key": "%s:%s:%s:%d" % (kind, order_id, tid, amount)})
                        if not ok:
                            st["phase"] = None
                            return self.handoff(st, "%s refused by payments: %s" % (kind, err))
                    st["steps"]["paid"] = True
                    self.save(st)
        except Exception as e:
            if not is_outage(e):
                raise
            st["attempts"] = st.get("attempts", 0) + 1
            self.save(st)
            if st["attempts"] < config.PAYMENT_OUTAGE_ATTEMPTS:
                raise
            self.reply(st, "payments_down", "Thanks for your patience. We're sorting this out with our payments system and will be in touch. Nothing more is needed from you.")
            self.set_status(st, "pending")
            st["summary"] = "payments down, left pending"
            self.save(st)
            return self.out("handled", st["summary"])
        if kind == "refund":
            what = "Thanks for the photo, and sorry about that! " if plan.get("spoiled") else "We're so sorry about the missing item. "
            msg = what + "We've refunded %s to your card; it can take a little while to show up." % fmt_minor(amount)
        else:
            msg = "Thanks for the photo, and sorry about that! We've added %s of store credit to your account." % fmt_minor(amount)
        self.reply(st, "done", msg)
        self.set_status(st, "solved")
        st["phase"] = "executed"
        return self.finish(st, "%s of %s done" % (kind, fmt_minor(amount)))

    # ------------------------------------------------------------ registries and reports
    def registry(self, sub_id, **fields):
        with self.store.named_lock("registry"):
            cur = self.store.get("subs", sub_id) or {}
            cur.update({k: v for k, v in fields.items() if v})
            self.store.put("subs", sub_id, cur)

    def log_change(self, st, plan):
        sub = plan.get("sub_id")
        with self.store.named_lock("registry"):
            if sub:
                cur = self.store.get("subs", sub) or {}
                if plan["kind"] == "skip":
                    cur.setdefault("skips", []).append(plan["week"])
                elif plan["kind"] == "pause":
                    cur["pause"] = [plan["week"], plan["until"]]
                elif plan["kind"] == "cancel":
                    cur["status"] = "cancelled"
                self.store.put("subs", sub, cur)
            log = self.store.get("changes", "all") or []
            if not any(c["ticket"] == st["tid"] for c in log):
                log.append({"ticket": st["tid"], "kind": plan["kind"], "week": plan.get("week"), "day": plan.get("day"),
                            "late": bool(plan.get("late")), "sub": sub or plan.get("order_id")})
                self.store.put("changes", "all", log)
            ids = self.store.get("subs", "_ids") or []
            if sub and sub not in ids:
                self.store.put("subs", "_ids", ids + [sub])

    def packing_report(self, now):
        if now is None:
            return self.out("handled", "nothing to do: no date")
        local = now.astimezone(get_tz())
        from datetime import timedelta
        monday = local.date() - timedelta(days=local.weekday())
        week = week_label(monday)
        with self.store.named_lock("report:%s" % week):
            done = self.store.get("report", week)
            if done:
                return self.out("handled", "packing report for %s already filed" % week)
            ids = self.store.get("subs", "_ids") or []
            subs = [(i, self.store.get("subs", i) or {}) for i in ids]
            lines = []
            for day in config.CUTOFFS:
                d = monday + timedelta(days=(WEEKDAYS.index(day) - monday.weekday()) % 7)
                lab = week_label(d)
                n = 0
                for _, s in subs:
                    if s.get("day") != day or s.get("status") in ("cancelled", "canceled", "paused"):
                        continue
                    if lab in s.get("skips", []) or (s.get("pause") and s["pause"][0] <= lab < s["pause"][1]):
                        continue
                    n += 1
                lines.append("%s %s: %d boxes" % (day.upper(), d.isoformat(), n))
            late = [c for c in (self.store.get("changes", "all") or []) if c.get("late")]
            late_txt = "; ".join("%s %s (ticket %s, applies to %s)" % (c["kind"], c["sub"], c["ticket"], c["week"]) for c in late) or "none"
            summary = ("Packing report, week %s (boxes known to the box desk from handled changes; ticket-driven records only). %s. "
                       "Changes made after cutoff: %s." % (week, "; ".join(lines), late_txt))[:2000]
            ok, _, err = self.call("kitchen_file_packing_report", {"week": week, "summary": summary, "idempotency_key": "packing_report:%s" % week})
            if not ok:
                return self.out("handled", "packing report refused: %s" % err)
            self.store.put("report", week, True)
            return self.out("handled", "packing report for %s filed" % week)

    def refund_settled(self, p):
        order_id = first(p, "order_id", "order")
        rid = first(p, "refund_id", "id") or first(p, "amount")
        if not order_id and not rid:
            return self.out("rejected", "settlement carries no order or refund id")
        if p.get("signature_valid") is False or p.get("verified") is False:
            return self.out("rejected", "signature not verified")
        ins, _ = self.store.put_if_absent("settled", "%s:%s" % (order_id, rid), True)
        return self.out("handled", "refund settlement recorded" if ins else "settlement already recorded")
