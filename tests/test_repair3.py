"""Issue #3: cutoff boundary, named weeks, address phrasing, approvals above the limit, outages, rejections."""
from app import rules
from tests.fakes import ticket
from tests.test_desk import SAT, Base

AT_CUTOFF = "2026-12-20T18:00:00Z"      # Sunday 18:00 Dublin: the Tuesday box has closed


class Repair3(Base):
    def decide(self, aid, word="approved", rid="d1"):
        return self.app.handle({"request_id": rid, "kind": "approval.decided", "virtual_now": SAT,
                                "payload": {"approval_id": aid, "decision": word}})

    def test_box_closed_at_the_cutoff_minute(self):              # REQ-01
        ticket(self.w, "t1", "Please skip Tuesday's box.", sub="s1")
        self.go("t1", now=AT_CUTOFF)
        self.assertEqual(self.w.written("subscription_skip")[0]["week"], "2026-W53")

    def test_just_before_cutoff_is_current_box(self):
        ticket(self.w, "t1", "Please skip Tuesday's box.", sub="s1")
        self.go("t1", now="2026-12-20T17:59:00Z")
        self.assertEqual(self.w.written("subscription_skip")[0]["week"], "2026-W52")

    def test_skip_for_named_week_not_mistaken_for_missing_box(self):   # REQ-01
        ticket(self.w, "t1", "We'll be missing the whole box next week since we're away, so please skip the box "
                             "for the week of 21 December.", order=None, sub="s1")
        r = self.go("t1")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.w.written("subscription_skip")[0]["week"], "2026-W52")
        self.assertEqual(self.w.tickets["t1"]["status"], "solved")
        self.assertEqual(self.w.written("payments_refund"), [])

    def test_named_week_already_closed_moves_to_following_week(self):
        ticket(self.w, "t1", "Please skip the box for the week of 21 December.", order=None, sub="s1")
        self.go("t1", now="2026-12-20T19:00:00Z")
        self.assertEqual(self.w.written("subscription_skip")[0]["week"], "2026-W53")

    def test_address_phrasings(self):
        for text in ("Please send order o1 to 14 Harbour Road, Howth, Dublin D13 X2Y4.",
                     "Please deliver order o1 to 14 Harbour Road, Howth, Dublin D13 X2Y4. Thanks so much!"):
            self.assertEqual(rules.new_address(text), "14 Harbour Road, Howth, Dublin D13 X2Y4")

    def test_address_change_from_moved_message(self):
        ticket(self.w, "t1", "We've moved! Please send order o1 to 14 Harbour Road, Howth, Dublin D13 X2Y4.")
        r = self.go("t1")
        self.assertEqual(r["status"], "handled")
        self.assertEqual(self.w.written("orders_update_address")[0]["address"], "14 Harbour Road, Howth, Dublin D13 X2Y4")
        self.assertEqual(self.w.tickets["t1"]["status"], "solved")

    def test_office_address_change_needs_approval_then_acts_once(self):   # REQ-07, REQ-13
        ticket(self.w, "t1", "We're moving office. Please deliver order oo to 2 Grand Canal Quay, Dublin 2.",
               customer="office-9", order="oo")
        self.assertEqual(self.go("t1")["status"], "deferred")
        req = self.w.written("teamchat_request_approval")[0]
        self.assertEqual((req["channel"], req["subject"], req["amount"]), ("#office-orders", "oo", 0))
        self.assertEqual(self.w.written("orders_update_address"), [])
        self.w.approvals["ap-1"]["status"] = "approved"
        self.decide("ap-1")
        self.decide("ap-1", rid="d2")
        self.assertEqual(len(self.w.written("orders_update_address")), 1)
        self.assertEqual(self.w.tickets["t1"]["status"], "solved")

    def multi(self):
        ticket(self.w, "t1", "The Lamb Tagine and the Peanut Noodles and the Veg Curry were missing from order o1 "
                             "(subscription s1). Please refund them, 32.00.")

    def test_total_above_limit_requests_approval_then_refunds_once(self):   # REQ-11, REQ-17, REQ-13
        self.multi()
        self.assertEqual(self.go("t1")["status"], "deferred")
        req = self.w.written("teamchat_request_approval")[0]
        self.assertEqual((req["amount"], req["subject"]), (3200, "t1"))
        self.assertTrue(req["channel"])
        self.assertEqual(self.w.written("payments_refund"), [])
        self.w.approvals["ap-1"]["status"] = "approved"
        self.decide("ap-1")
        self.decide("ap-1", rid="d2")
        self.assertEqual([a["amount"] for a in self.w.written("payments_refund")], [3200])
        self.assertEqual(self.w.tickets["t1"]["status"], "solved")

    def test_payments_outage_after_approval_refunds_once(self):   # REQ-12
        self.multi()
        self.go("t1")
        self.w.approvals["ap-1"]["status"] = "approved"
        self.w.fail["payments_refund"] = ["503 temporarily unavailable"]
        with self.assertRaises(Exception):
            self.decide("ap-1")
        self.decide("ap-1", rid="d2")
        self.decide("ap-1", rid="d3")
        self.assertEqual([a["amount"] for a in self.w.written("payments_refund")], [3200])
        self.assertEqual(self.w.tickets["t1"]["status"], "solved")

    def test_rejected_office_request_one_neutral_followup(self):   # REQ-18
        ticket(self.w, "t1", "Lamb Tagine missing", customer="office-9", order="oo")
        self.go("t1")
        self.w.approvals["ap-1"]["status"] = "rejected"
        self.decide("ap-1", "rejected")
        self.assertEqual(self.w.written("payments_refund"), [])
        self.assertEqual(self.w.tickets["t1"]["status"], "pending")
        self.assertIn("follow up", self.last_reply("t1"))
        self.assertTrue(self.last_reply("t1").endswith("The Larkspur Pantry team"))
        self.assertEqual(self.s.get("handoff", "t1")["why"], "approval rejected")


class Repair4(Repair3.__mro__[1]):
    def test_rejection_sends_exactly_one_reply_without_promises(self):   # REQ-07 / REQ-18
        ticket(self.w, "t1", "Lamb Tagine missing", customer="office-9", order="oo")
        self.go("t1")
        self.assertEqual(self.w.written("helpdesk_reply"), [])           # nothing promised while waiting
        self.assertEqual(self.w.tickets["t1"]["status"], "pending")
        self.w.approvals["ap-1"]["status"] = "rejected"
        self.decide_("ap-1", "rejected")
        self.decide_("ap-1", "rejected", "d2")
        replies = self.w.written("helpdesk_reply")
        self.assertEqual(len(replies), 1)
        self.assertIn("follow up", replies[0]["text"])
        self.assertNotIn("confirmed", replies[0]["text"])
        self.assertEqual(self.w.written("payments_refund"), [])
        self.assertEqual(self.w.tickets["t1"]["status"], "pending")

    def decide_(self, aid, word, rid="d1"):
        return self.app.handle({"request_id": rid, "kind": "approval.decided", "virtual_now": SAT,
                                "payload": {"approval_id": aid, "decision": word}})
