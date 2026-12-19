"""Issue #6: effective-dated Thursday cutoff, address text, upcoming order, items priced on the order."""
from app import rules
from tests.fakes import ticket
from tests.test_desk import Base

ITEMS = [{"meal": "Steak frites", "price": 2001}, {"meal": "Chicken tagine", "price": 2000},
         {"meal": "Lentil dahl", "price": 1999}]


class Repair4(Base):
    def decide(self, aid, word="approved", rid="d1"):
        return self.app.handle({"request_id": rid, "kind": "approval.decided", "virtual_now": "2026-12-19T10:00:00Z",
                                "payload": {"approval_id": aid, "status": word, "decided_by": "aoife"}})

    def test_thursday_cutoff_before_effective_date_is_tuesday_18(self):      # REQ-01
        self.w.subs["s1"]["delivery_day"] = "thu"
        ticket(self.w, "t1", "Please skip my Thursday box this week.", sub="s1", order=None)
        self.go("t1", now="2026-03-03T15:00:00Z")        # Tuesday 15:00, old cutoff 18:00 not reached
        self.assertEqual(self.w.written("subscription_skip")[0]["week"], "2026-W10")

    def test_thursday_cutoff_after_effective_date_is_tuesday_12(self):
        self.w.subs["s1"]["delivery_day"] = "thu"
        ticket(self.w, "t1", "Please skip my Thursday box this week.", sub="s1", order=None)
        self.go("t1", now="2026-03-10T15:00:00Z")        # Tuesday 15:00 after the new 12:00 cutoff
        self.assertEqual(self.w.written("subscription_skip")[0]["week"], "2026-W12")

    def test_address_with_for_my_box_to(self):
        self.assertEqual(rules.new_address("Can you change the delivery address for my Thursday box to "
                                           "4 Harbour Road, Howth, Co. Dublin?"), "4 Harbour Road, Howth, Co. Dublin")

    def test_address_goes_to_the_upcoming_order_once(self):                   # REQ-01
        self.w.subs["s1"]["delivery_day"] = "thu"
        self.w.orders["o1"]["delivery_date"] = "2026-12-17"
        self.w.orders["o2"] = dict(self.w.orders["o1"], delivery_date="2026-12-24")
        ticket(self.w, "t1", "Can you change the delivery address for my Thursday box to 4 Harbour Road, Howth, Co. Dublin?", sub="s1")
        self.assertEqual(self.go("t1")["status"], "handled")
        self.go("t1", rid="r2")
        w = self.w.written("orders_update_address")
        self.assertEqual([(x["order_id"], x["address"]) for x in w], [("o2", "4 Harbour Road, Howth, Co. Dublin")])

    def _refund_world(self, oid, total=6001):
        self.w.orders[oid] = dict(self.w.orders["o1"], total=total, items=ITEMS, subscription_id="nosuch")
        self.w.pay[oid] = {"paid": total, "refunded": 0, "credited": 0, "remaining": total}

    def test_missing_item_priced_from_order_items(self):                      # REQ-04, REQ-11
        self._refund_world("o9")
        ticket(self.w, "t1", "The Lentil dahl was missing from my box.", order="o9", sub="nosuch")
        self.assertEqual(self.go("t1")["status"], "handled")
        self.assertEqual(self.w.written("payments_refund")[0]["amount"], 1999)

    def test_missing_item_above_20_needs_approval_then_one_refund(self):      # REQ-11, REQ-13
        self._refund_world("o9")
        ticket(self.w, "t1", "The Steak frites was missing from my box.", order="o9", sub="nosuch")
        self.assertEqual(self.go("t1")["status"], "deferred")
        req = self.w.written("teamchat_request_approval")[0]
        self.assertEqual((req["channel"], req["amount"]), ("#accounts", 2001))
        self.assertEqual(self.w.written("payments_refund"), [])
        aid = next(iter(self.w.approvals))
        self.w.approvals[aid]["status"] = "approved"
        self.decide(aid)
        self.decide(aid, rid="d2")
        self.assertEqual([x["amount"] for x in self.w.written("payments_refund")], [2001])

    def test_rejected_approval_moves_no_money(self):                          # REQ-18
        self._refund_world("o9")
        ticket(self.w, "t1", "The Steak frites was missing from my box.", order="o9", sub="nosuch")
        self.go("t1")
        aid = next(iter(self.w.approvals))
        self.w.approvals[aid]["status"] = "rejected"
        self.decide(aid, "rejected")
        self.assertEqual(self.w.written("payments_refund"), [])
        self.assertEqual(self.w.tickets["t1"]["status"], "pending")
