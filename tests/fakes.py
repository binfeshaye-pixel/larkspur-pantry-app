"""A small fake world and store, built from the shapes of the sample records in SPEC.md."""
import threading
from collections import defaultdict


class FakeStore:
    def __init__(self):
        self.d = defaultdict(dict)
        self.locks = defaultdict(threading.RLock)

    def get(self, ns, key, default=None):
        return self.d[ns].get(key, default)

    def put(self, ns, key, value):
        self.d[ns][key] = value

    def put_if_absent(self, ns, key, value):
        if key in self.d[ns]:
            return False, self.d[ns][key]
        self.d[ns][key] = value
        return True, value

    def named_lock(self, name):
        return self.locks[name]

    def lock(self):
        raise AssertionError("store.lock() must never be taken")


def env(response, error=None):
    return {"ok": True, "data": {"status": "error" if error else "ok", "replayed": False,
                                 "response": {"error": error} if error else response, "tool": "t"},
            "error": None, "grade": None}


class FakeWorld:
    def __init__(self):
        self.tickets, self.orders, self.subs, self.pay = {}, {}, {}, {}
        self.approvals = {}
        self.calls, self.writes, self.seen_keys = [], [], {}
        self.fail = {}            # tool -> list of exception messages to raise (consumed)
        self.refund_applied_but_failed = False
        self.replies = defaultdict(list)

    def call(self, tool, args):
        self.calls.append((tool, dict(args)))
        if self.fail.get(tool):
            msg = self.fail[tool].pop(0)
            if self.refund_applied_but_failed and tool == "payments_refund":
                self._apply(tool, args)
            raise RuntimeError(msg)
        fn = getattr(self, "t_" + tool, None)
        if fn is not None:
            return fn(args)
        if "idempotency_key" in args:
            return self._apply(tool, args)
        return env({"ok": True})

    def _apply(self, tool, args):
        key = args.get("idempotency_key")
        if key in self.seen_keys:
            return self.seen_keys[key]
        self.writes.append((tool, dict(args)))
        res = None
        if tool == "payments_refund":
            p = self.pay[args["order_id"]]
            if args["amount"] > p["remaining"]:
                res = env({}, "exceeds_remaining")
            else:
                p["refunded"] += args["amount"]
                p["remaining"] -= args["amount"]
        elif tool == "payments_issue_credit":
            self.pay[args["order_id"]]["credited"] += args["amount"]
        elif tool == "helpdesk_reply":
            t = self.tickets[args["ticket_id"]]
            if t.get("merged_into"):
                res = env({}, "ticket_merged")
            else:
                self.replies[args["ticket_id"]].append(args["text"])
        elif tool == "helpdesk_merge":
            self.tickets[args["ticket_id"]]["merged_into"] = args["into_ticket_id"]
        elif tool == "helpdesk_set_status":
            self.tickets[args["ticket_id"]]["status"] = args["status"]
        elif tool == "teamchat_request_approval":
            aid = "ap-%d" % (len(self.approvals) + 1)
            self.approvals[aid] = {"status": "pending", "subject": args["subject"], "amount": args["amount"]}
            res = env({"approval_id": aid})
        elif tool == "teamchat_post" and args["channel"] != "#office-orders":
            res = env({}, "channel_unknown")
        res = res or env({"ok": True})
        self.seen_keys[key] = res
        return res

    def t_helpdesk_get_ticket(self, a):
        t = self.tickets.get(a["ticket_id"])
        return env({"ticket": dict(t)}) if t else env({}, "ticket_unknown")

    def t_orders_get(self, a):
        o = self.orders.get(a["order_id"])
        return env({"order": dict(o)}) if o else env({}, "order_unknown")

    def t_orders_get_subscription(self, a):
        s = self.subs.get(a["subscription_id"])
        return env({"subscription": dict(s)}) if s else env({}, "subscription_unknown")

    def t_payments_get(self, a):
        p = self.pay.get(a["order_id"])
        return env(dict(p)) if p else env({}, "order_unknown")

    def t_teamchat_get_approval(self, a):
        p = self.approvals.get(a["approval_id"])
        return env({"approval": dict(p)}) if p else env({}, "approval_unknown")

    def t_orders_search(self, a):
        return env({"orders": [k for k, o in self.orders.items() if o["customer"] == a["customer"]]})

    def written(self, tool):
        return [a for t, a in self.writes if t == tool]


MEALS = [{"name": "Lamb Tagine", "price_cents": 1200, "allergens": []},
         {"name": "Peanut Noodles", "price_cents": 1100, "allergens": ["peanut"]},
         {"name": "Veg Curry", "price_cents": 900, "allergens": []}]


def make_world():
    w = FakeWorld()
    w.orders["o1"] = {"customer": "c1", "total": 6000, "delivered_at": "2026-12-17T10:00:00", "tz": "Europe/Dublin",
                      "final_sale": False, "gift_card": False, "address": "1 Old Road", "subscription_id": "s1"}
    w.orders["oo"] = dict(w.orders["o1"], customer="office-9", subscription_id="so")
    w.orders["of"] = dict(w.orders["o1"], final_sale=True)
    w.orders["old"] = dict(w.orders["o1"], delivered_at="2026-12-01T10:00:00")
    w.pay = {k: {"paid": 6000, "refunded": 0, "credited": 0, "remaining": 6000} for k in ("o1", "oo", "of", "old")}
    w.subs["s1"] = {"customer": "c1", "status": "active", "delivery_day": "tue", "allergens": ["peanut"], "meals": MEALS}
    w.subs["so"] = dict(w.subs["s1"], customer="office-9")
    return w


def ticket(w, tid, text, customer="c1", order="o1", sub=None):
    w.tickets[tid] = {"customer": customer, "order_id": order, "text": text, "status": "open", "replies": 0}
    if sub:
        w.tickets[tid]["subscription_id"] = sub


def delivery(tid, rid="r1", now="2026-12-19T09:00:00Z", kind="ticket.created", **p):
    return {"request_id": rid, "kind": kind, "virtual_now": now, "payload": dict({"ticket_id": tid}, **p)}
