"""The eligibility engine: every date window, tier rule and refund amount is decided here.

Pure functions over plain facts. No LLM, no database, no clock. The model may say WHY the customer
is asking (the `reason`), but each reason is checked against the order record before it changes money.
"""
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

Reason = Literal["changed_mind", "defective", "late_delivery", "cancel", "not_received"]

WINDOW_DAYS = {"Standard": 30, "Plus": 45, "Enterprise": 60}   # REF §1, TIR §2
REMOTE_EXTRA_DAYS = 7                                          # REG §2
FREE_RETURN_DAYS = 14                                          # REF §2, ADD §2
OLD_FEE_PERCENT, NEW_FEE_PERCENT = 15, 10                      # REF §2, ADD §1
NEW_FEE_FROM = date(2026, 11, 1)                               # ADD §1
EU_WITHDRAWAL_DAYS = 14                                        # REG §1
LATE_AFTER_DAYS = 3                                            # SHP §2
LOST_AFTER_DAYS = 10                                           # SHP §5
WARRANTY_MONTHS = 12                                           # WAR §1
FRAUD_REFUND_COUNT = 3                                         # FRD §1 (in the last 90 days)
FRAUD_LOOKBACK_DAYS = 90
MANAGER_LIMIT_PAISE = 50_000 * 100                             # ESC §2


@dataclass(frozen=True)
class Facts:
    order_id: str
    category: str
    order_date: date
    item_paise: int
    shipping_paise: int
    tier: str
    region: str
    defect_status: str
    shipment_status: str
    promised_date: date
    delivered_date: date | None
    last_scan_date: date | None
    fraud_flag: bool
    recent_refunds: int
    existing_refund: str | None


@dataclass
class Decision:
    order_id: str
    reason: str
    outcome: str                                   # eligible | not_eligible | needs_human
    refund_paise: int = 0
    lines: list[tuple[str, int]] = field(default_factory=list)        # money breakdown
    why: list[str] = field(default_factory=list)                      # one sentence each, already cited

    def cite(self, text: str, *sections: str) -> None:
        self.why.append(text + " " + " ".join(f"[{s}]" for s in sections))


def inr(paise: int) -> str:
    """6300000 -> ₹63,000 and 15000000 -> ₹1,50,000 (Indian grouping)."""
    sign, paise = ("-" if paise < 0 else ""), abs(paise)
    rupees, rest = str(paise // 100), paise % 100
    head, tail = rupees[:-3], rupees[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"{sign}₹{','.join([*groups, tail])}" + (f".{rest:02d}" if rest else "")


def percent_of(paise: int, percent: int) -> int:
    return (paise * percent + 50) // 100           # integer maths, half a paisa rounds up


def evaluate(f: Facts, reason: Reason, today: date) -> Decision:
    d = Decision(f.order_id, reason, "not_eligible")

    # 1. Hard stops, checked before anything else.
    if f.existing_refund:
        d.cite(f"This order was already refunded ({f.existing_refund}), and each order can be refunded once.", "REF §6")
        return d
    if f.shipment_status == "cancelled":
        d.cite("This order's shipment is already cancelled, so a person must check it.", "ESC §1")
        d.outcome = "needs_human"
        return d
    if f.fraud_flag or f.recent_refunds >= FRAUD_REFUND_COUNT:
        cause = "The account has a fraud flag" if f.fraud_flag else \
            f"The account already received {f.recent_refunds} refunds in the last {FRAUD_LOOKBACK_DAYS} days"
        d.outcome = "needs_human"
        d.cite(f"{cause}, so automated refunds stop and the Fraud Desk reviews the case.", "FRD §1")
        return d

    # 2. The reason decides which policy applies.
    {"cancel": _cancel, "not_received": _not_received, "late_delivery": _late,
     "defective": _return, "changed_mind": _return}[reason](d, f, today)

    # 3. Money summary and the manager limit.
    d.refund_paise = sum(p for _, p in d.lines)
    if d.outcome == "eligible" and d.refund_paise > MANAGER_LIMIT_PAISE:
        d.outcome = "needs_human"
        d.cite(f"A refund above {inr(MANAGER_LIMIT_PAISE)} needs a manager.", "ESC §2")
    return d


def _full_refund(d: Decision, f: Facts) -> None:
    d.outcome = "eligible"
    d.lines.append(("Item price paid", f.item_paise))
    if f.shipping_paise:
        d.lines.append(("Shipping fee", f.shipping_paise))


def _cancel(d: Decision, f: Facts, today: date) -> None:
    if f.shipment_status == "processing":
        _full_refund(d, f)
        d.cite("The order has not been dispatched, so it can be cancelled for a full refund including shipping.", "SHP §3")
    elif f.shipment_status == "in_transit":
        d.outcome = "eligible"
        d.lines.append(("Item price paid", f.item_paise))
        d.cite("The order is in transit, so the item price is refunded and the shipping fee is kept.", "SHP §4")
    else:
        d.cite("The order is already delivered, so it cannot be cancelled and must follow the return process.", "SHP §4")


def _not_received(d: Decision, f: Facts, today: date) -> None:
    if f.delivered_date:
        d.outcome = "needs_human"
        d.cite("The carrier shows this parcel as delivered, so a human must open a carrier investigation.", "SHP §5")
        return
    quiet = (today - f.last_scan_date).days if f.last_scan_date else 0
    if quiet >= LOST_AFTER_DAYS:
        _full_refund(d, f)
        d.cite(f"There has been no carrier scan for {quiet} days, and {LOST_AFTER_DAYS} days or more counts as lost.", "SHP §5", f.order_id)
    else:
        d.cite(f"The shipment is not lost yet: that needs {LOST_AFTER_DAYS} days without a carrier scan.", "SHP §5")


def _late(d: Decision, f: Facts, today: date) -> None:
    if not f.delivered_date:
        d.cite("The late delivery credit is worked out once the order has arrived.", "SHP §2")
        return
    late = (f.delivered_date - f.promised_date).days
    if late > LATE_AFTER_DAYS and f.shipping_paise:
        d.outcome = "eligible"
        d.lines.append(("Shipping fee", f.shipping_paise))
        d.cite(f"The order arrived {late} days after its promised date, which is more than {LATE_AFTER_DAYS} days, so the shipping fee is refunded.", "SHP §2", f.order_id)
    elif late > LATE_AFTER_DAYS:
        d.cite("The order arrived late, but no shipping fee was charged, so there is nothing to credit.", "SHP §2")
    else:
        d.cite(f"The credit needs an arrival more than {LATE_AFTER_DAYS} days after the promised date, and this order does not meet that.", "SHP §2")


def _return(d: Decision, f: Facts, today: date) -> None:
    if not f.delivered_date:
        d.cite("The order has not been delivered, so it cannot be returned yet. It can be cancelled instead.", "SHP §4")
        return
    if f.category == "gift_card":
        d.cite("Gift cards cannot be refunded.", "PRO §1", "PRO §2")
        return
    if f.category == "clearance" and not (d.reason == "defective" and f.defect_status == "verified"):
        d.cite("Clearance items cannot be returned unless a defect is verified.", "PRO §1", "PRO §2")
        return

    age = (today - f.delivered_date).days
    window = WINDOW_DAYS[f.tier]
    sources = ["REF §1"] if f.tier == "Standard" else ["TIR §2"]
    if f.region == "IN-REMOTE":
        window += REMOTE_EXTRA_DAYS
        sources.append("REG §2")
    # The engine's own result is cited by order ID, because a sum like 30 + 7 = 37 is in no document.
    in_window = f"The order was delivered {age} days ago and the refund window for this order is {window} days"
    if age > window:
        d.cite(f"{in_window}, so the window has closed.", *sources, f.order_id)
        if d.reason == "defective" and f.category == "electronics" and _months_between(f.delivered_date, today) < WARRANTY_MONTHS:
            d.cite(f"The {WARRANTY_MONTHS} month warranty still applies.", "WAR §1")
            d.cite("It gives a repair or a replacement, not a refund.", "WAR §2")
        return
    d.cite(f"{in_window}.", *sources, f.order_id)

    if d.reason == "defective":
        if f.defect_status == "verified":
            _full_refund(d, f)
            d.cite("The defect is verified, so the refund is full with no restocking fee.", "REF §3", "ADD §2")
        else:
            d.outcome = "needs_human"
            d.cite("The defect is not verified yet, so a human must check photos before any money is paid.", "REF §3")
        return

    if f.region == "EU" and age <= EU_WITHDRAWAL_DAYS:
        _full_refund(d, f)
        d.cite(f"European Union customers can withdraw within {EU_WITHDRAWAL_DAYS} days and get the shipping fee back too.", "REG §1")
        return

    d.outcome = "eligible"
    d.lines.append(("Item price paid", f.item_paise))
    if f.shipping_paise:
        d.cite("The original shipping fee is not refunded on a change-of-mind return.", "REF §4")
    if age <= FREE_RETURN_DAYS:
        d.cite(f"There is no restocking fee within {FREE_RETURN_DAYS} days of delivery.", "REF §2")
    elif f.tier == "Enterprise":
        d.cite("Enterprise accounts never pay a restocking fee, which overrides the general rule.", "TIR §3", "REF §7")
    else:
        new = f.order_date >= NEW_FEE_FROM
        pct = NEW_FEE_PERCENT if new else OLD_FEE_PERCENT
        d.lines.append((f"Restocking fee {pct}%", -percent_of(f.item_paise, pct)))
        if new:
            d.cite(f"The restocking fee is {pct}% because the order was placed on or after 1 November 2026, and the addendum replaces the older rate.", "ADD §1", "REF §7")
        else:
            d.cite(f"The restocking fee is {pct}% because the order was placed before 1 November 2026.", "REF §2", "ADD §1")


def _months_between(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month - (end.day < start.day)


def explain(d: Decision) -> str:
    """A complete, cited answer built from the decision alone. Used in the approval pop-up, by the
    offline planner, and as the safe replacement when a model draft fails the grounding check."""
    head = {
        "eligible": f"{d.order_id} qualifies for a refund of {inr(d.refund_paise)} [{d.order_id}].",
        "not_eligible": f"{d.order_id} does not qualify for a refund on this request [{d.order_id}].",
        "needs_human": f"I can't process a refund for {d.order_id} automatically. A person has to decide [{d.order_id}].",
    }[d.outcome]
    parts = [head]
    if d.outcome == "eligible" and len(d.lines) > 1:
        parts += [f"- {label}: {inr(p)} [{d.order_id}]" for label, p in d.lines]
    parts += [f"- {w}" for w in d.why]
    return "\n".join(parts)
