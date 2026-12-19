"""Every number and name the rules depend on lives here (change orders: edit this file only)."""

TZ = "Europe/Dublin"
# REQ-01 / REQ-02: Declan's cutoffs win over the stale 48-hour policy page and over kitchen_get_cutoffs.
CUTOFFS = {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}
LATE_CHANGE_APPLIES_TO = "following week"

COMPLAINT_WINDOW_DAYS = 7          # REQ-09, counted from the order's delivered_at
AUTO_LIMIT_MINOR = 3000            # REQ-11: refunds/credits above this need approval (30.00 euro)
CURRENCY_SYMBOL = "€"

OFFICE_PREFIX = "office-"          # REQ-07
OFFICE_CHANNEL = "#office-orders"
OFFICE_APPROVER = "tomas"

# REQ-11 decision: "a configurable channel, name unknown". None = no channel invented: the request is then
# handed over through the ticket (status pending + stored hand-off) instead of a chat post.
APPROVAL_CHANNEL = "#approvals"   # configurable; SPEC.md names no channel for non-office approvals (open question)
HANDOFF_CHANNEL = None             # optional chat channel for plain hand-offs (never invented)

SIGNATURE = "The Larkspur Pantry team"   # REQ-08
PAYMENT_OUTAGE_ATTEMPTS = 3        # REQ-12: after this many failed attempts tell the customer, leave pending

FINAL_SALE_FLAGS = ("final_sale", "gift_card")   # REQ-14
