"""A small fake world built from the sample records in SPEC.md."""
import threading


class Store:
    def __init__(self):
        self.d = {}
        self._l = threading.RLock()

    def get(self, ns, key, default=None):
        return self.d.get((ns, key), default)

    def put(self, ns, key, value):
        self.d[(ns, key)] = value

    def put_if_absent(self, ns, key, value):
        if (ns, key) in self.d:
            return False, self.d[(ns, key)]
        self.d[(ns, key)] = value
        return True, value

    def lock(self):
        return self._l


def env(tool, resp):
    status = "error" if isinstance(resp, dict) and resp.get("error") else "ok"
    return {"ok": True, "data": {"status": status, "replayed": False, "response": resp, "tool": tool},
            "error": None, "grade": None}


WRITES = {"helpdesk_merge", "helpdesk_reply", "helpdesk_set_status", "kitchen_file_packing_report",
          "orders_update_address", "payments_issue_credit", "payments_refund", "subscription_cancel",
          "subscription_pause", "subscription_skip", "subscription_swap", "teamchat_post",
          "teamchat_request_approval"}


class World:
    def __init__(self):
        self.tickets = {}
        self.orders = {}
        self.subs = {}
        self.pay = {}
        self.pages = {}
        self.writes = []          # executed (not replayed) writes
        self.calls = []
        self.keys = {}
        self.fail = {}            # tool -> list of exceptions to raise first
        self.approvals = 0
        self.cutoffs = {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}

    def call(self, tool, args):
        self.calls.append((tool, dict(args)))
        if self.fail.get(tool):
            raise self.fail[tool].pop(0)
        if tool in WRITES:
            k = (tool, args["idempotency_key"])
            if k in self.keys:
                return env(tool, self.keys[k])
            r = self.do(tool, args)
            self.keys[k] = r
            if not (isinstance(r, dict) and r.get("error")):
                self.writes.append((tool, dict(args)))
            return env(tool, r)
        return env(tool, self.do(tool, args))

    def do(self, tool, a):
        if tool == "kitchen_get_cutoffs":
            return {"cutoffs": self.cutoffs, "tz": "Europe/Dublin"}
        if tool == "helpdesk_get_ticket":
            return self.tickets.get(a["ticket_id"]) or {"error": "ticket_unknown"}
        if tool == "helpdesk_search":
            q = a["query"]
            return {"tickets": [i for i, t in self.tickets.items() if q in (t.get("order_id"), t.get("customer"))]}
        if tool == "orders_search":
            return {"order_ids": [i for i, o in self.orders.items() if o.get("customer") == a["customer"]]}
        if tool == "orders_get":
            return self.orders.get(a["order_id"]) or {"error": "order_unknown"}
        if tool == "orders_get_subscription":
            return self.subs.get(a["subscription_id"]) or {"error": "subscription_unknown"}
        if tool == "payments_get":
            return self.pay.get(a["order_id"]) or {"error": "order_unknown"}
        if tool == "policy_list":
            return {"pages": [{"id": i, "title": p["title"], "updated": "2026-01-01"} for i, p in self.pages.items()]}
        if tool == "policy_read":
            return self.pages.get(a["page_id"]) or {"error": "page_unknown"}
        if tool == "payments_refund":
            p = self.pay[a["order_id"]]
            if a["amount"] > p["remaining"]:
                return {"error": "exceeds_remaining"}
            p["remaining"] -= a["amount"]
            p["refunded"] += a["amount"]
            return {"refund_id": "rf-1", "amount": a["amount"]}
        if tool == "teamchat_request_approval":
            self.approvals += 1
            return {"approval_id": "ap-%d" % self.approvals, "status": "pending"}
        if tool == "teamchat_get_approval":
            return {"status": "pending"}
        return {"done": True}

    def n(self, tool):
        return len([w for w in self.writes if w[0] == tool])

    def of(self, tool):
        return [w[1] for w in self.writes if w[0] == tool]


def base_world():
    w = World()
    w.pages = {"changes": {"title": "Changing your box", "text": "Changes need 48 hours notice."},
               "allergens": {"title": "Allergens",
                             "text": "Thai Curry: contains peanuts, soy\nLemon Chicken: contains milk"}}
    w.orders["o1"] = {"customer": "c1", "total": 5000, "delivered_at": "2026-03-05T12:00:00", "tz": "Europe/Dublin",
                      "final_sale": False, "gift_card": False, "address": "1 Main St", "status": "scheduled",
                      "subscription_id": "s1",
                      "items": [{"name": "Thai Curry", "price": 1200}, {"name": "Lemon Chicken", "price": 1100}]}
    w.pay["o1"] = {"paid": 5000, "refunded": 0, "credited": 0, "remaining": 5000}
    w.subs["s1"] = {"customer": "c1", "status": "active", "delivery_day": "tue", "allergens": ["peanuts"],
                    "meals": ["Lemon Chicken"]}
    return w


def ticket(text, customer="c1", order="o1", created="2026-03-08T12:00:00Z", **kw):
    t = {"customer": customer, "order_id": order, "text": text, "status": "open", "created_at": created,
         "reply_count": 0, "merged_into": None}
    t.update(kw)
    return t


def delivery(tid, kind="ticket.created", now="2026-03-08T12:00:00Z", rid="r1", **payload):
    p = {"ticket_id": tid}
    p.update(payload)
    return {"request_id": rid, "kind": kind, "virtual_now": now, "payload": p}
