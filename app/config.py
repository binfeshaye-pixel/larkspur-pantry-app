"""Every number and name the rules depend on lives here (change orders: edit this file only)."""

TZ = "Europe/Dublin"
# REQ-01 / REQ-02: Declan's cutoffs win over the stale 48-hour policy page and over kitchen_get_cutoffs.
# Change order larkspur-change-1: Thursday boxes now close Tuesday 12:00 (was Tuesday 18:00).
CUTOFFS = {"tue": "sun 18:00", "thu": "tue 12:00", "sat": "thu 18:00"}
# Before CHANGE_DATE (local date) Thursday boxes closed Tuesday 18:00.
CUTOFFS_BEFORE_CHANGE = {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}
CHANGE_DATE = "2026-03-10"                 # local date the change order took effect
CHANGE_AT = "2026-03-10T00:00:00+00:00"   # same moment as a timestamp (Dublin is on UTC in March)
LATE_CHANGE_APPLIES_TO = "following week"

COMPLAINT_WINDOW_DAYS = 7          # REQ-09, counted from the order's delivered_at
AUTO_LIMIT_MINOR = 3000            # REQ-11: refunds/credits above this need approval (30.00 euro)
# Change order: missing-item refunds above 20.00 need Aoife's approval in #accounts (REQ-11).
MISSING_AUTO_LIMIT_MINOR = 2000
# Spoiled-item card refunds (REQ-05, replaces store credit): earlier default limit stays (open assumption).
SPOILED_AUTO_LIMIT_MINOR = 3000
ACCOUNTS_CHANNEL = "#accounts"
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
