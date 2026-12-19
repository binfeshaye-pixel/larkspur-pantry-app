"""Issue #7: swap targets are looked up among the subscription's available_swaps (REQ-03)."""
from tests.fakes import ticket
from tests.test_desk import Base

SWAPS = [{"name": "Lemon herb salmon", "allergens": ["fish"]}, {"name": "Satay chicken", "allergens": ["peanut", "soy"]}]


class Repair5(Base):
    def setUp(self):
        super().setUp()
        self.w.subs["s1"]["meals"] = [{"name": "Beef stew", "allergens": ["celery"]}]
        self.w.subs["s1"]["available_swaps"] = SWAPS

    def test_safe_available_swap_is_made_once(self):
        ticket(self.w, "t1", "Please swap the Beef stew in my next box for the Lemon herb salmon. Subscription s1.", sub="s1")
        self.assertEqual(self.go("t1")["status"], "handled")
        self.go("t1", rid="r2")
        self.assertEqual([x["meal"] for x in self.w.written("subscription_swap")], ["Lemon herb salmon"])

    def test_allergen_swap_refused(self):
        ticket(self.w, "t1", "Please swap the Beef stew for the Satay chicken.", sub="s1")
        self.go("t1")
        self.assertEqual(self.w.written("subscription_swap"), [])
