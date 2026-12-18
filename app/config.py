"""All the rules' numbers in one place (change orders are small edits here)."""

BRAND = "The Larkspur Pantry team"
CURRENCY = "€"

# Packing cutoffs (fallback when kitchen_get_cutoffs is unusable): delivery day -> "<cutoff day> HH:MM", Irish time.
DEFAULT_CUTOFFS = {"tue": "sun 18:00", "thu": "tue 12:00", "sat": "thu 18:00"}
DEFAULT_TZ = "Europe/Dublin"

# Approvals
OFFICE_PREFIX = "office-"
OFFICE_CHANNEL = "#office-orders"
APPROVAL_CHANNEL = "#refund-approvals"
# Refunds/credits above this (minor units) need approval. Never answered by the client: low default.
APPROVAL_THRESHOLD_CENTS = 1500

# Missing-item refunds over this (minor units) need Aoife's approval in #accounts (change order larkspur-change-1)
MISSING_APPROVAL_CENTS = 2000
MISSING_APPROVAL_CHANNEL = "#accounts"

# Escalation
HANDOFF_CHANNEL = "#box-desk"

# Refund window (days after delivery, order tz). None = unknown -> hand to a person unless a policy page says it.
REFUND_WINDOW_DAYS = None
REFUND_POLICY_HINTS = ("refund",)

# Repeat complainers: this many earlier missing/spoiled tickets -> hand to a person.
REPEAT_COMPLAINT_THRESHOLD = 3
MAX_HISTORY_TICKETS = 25

# Payments brown-out handling
REFUND_RETRIES = 3  # retries after the first attempt
REFUND_ATTEMPTS = 1 + REFUND_RETRIES

# Order statuses meaning the box is already packed / on its way
PACKED_STATUSES = ("packed", "out_for_delivery", "out for delivery", "shipped", "delivered", "dispatched")
