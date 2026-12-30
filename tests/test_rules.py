"""The maths and date windows, checked at their edges."""
from dataclasses import replace
from datetime import date, timedelta

import pytest

from app import kb, rules

TODAY = date(2026, 12, 30)
BASE = rules.Facts(order_id="ORD-1001", category="home", order_date=date(2026, 11, 20), item_paise=100_000, shipping_paise=5_000,
                   tier="Standard", region="IN", defect_status="none", shipment_status="delivered", promised_date=date(2026, 12, 20),
                   delivered_date=TODAY - timedelta(days=10), last_scan_date=None, fraud_flag=False, recent_refunds=0, existing_refund=None)


def decide(reason="changed_mind", days=10, **changes):
    return rules.evaluate(replace(BASE, delivered_date=TODAY - timedelta(days=days), **changes), reason, TODAY)


@pytest.mark.parametrize("days, tier, region, outcome, paise", [
    (14, "Standard", "IN", "eligible", 100_000),        # last free day
    (15, "Standard", "IN", "eligible", 90_000),         # fee starts
    (30, "Standard", "IN", "eligible", 90_000),         # last day of the window
    (31, "Standard", "IN", "not_eligible", 0),
    (45, "Plus", "IN", "eligible", 90_000),
    (46, "Plus", "IN", "not_eligible", 0),
    (60, "Enterprise", "IN", "eligible", 100_000),      # fee waived
    (61, "Enterprise", "IN", "not_eligible", 0),
    (37, "Standard", "IN-REMOTE", "eligible", 90_000),  # 30 + 7
    (38, "Standard", "IN-REMOTE", "not_eligible", 0),
    (14, "Standard", "EU", "eligible", 105_000),        # withdrawal right includes shipping
    (15, "Standard", "EU", "eligible", 90_000),
])
def test_windows_and_fees(days, tier, region, outcome, paise):
    d = decide(days=days, tier=tier, region=region)
    assert (d.outcome, d.refund_paise) == (outcome, paise)


def test_addendum_applies_by_order_date():
    assert decide(days=20, order_date=date(2026, 11, 1)).refund_paise == 90_000
    assert decide(days=20, order_date=date(2026, 10, 31)).refund_paise == 85_000


def test_defect_needs_verification_from_the_record():
    assert decide("defective", days=20).outcome == "needs_human"
    assert decide("defective", days=20, defect_status="verified").refund_paise == 105_000


def test_hard_stops():
    assert decide(fraud_flag=True).outcome == "needs_human"
    assert decide(recent_refunds=3).outcome == "needs_human"
    assert decide(existing_refund="RFD-1").outcome == "not_eligible"
    assert decide(item_paise=50_000_01).outcome == "needs_human"
    assert decide(item_paise=50_000_00).outcome == "eligible"


def test_rounding_and_format():
    assert rules.percent_of(333, 10) == 33 and rules.percent_of(335, 10) == 34
    assert rules.inr(449_910) == "₹4,499.10" and rules.inr(1_50_000_00) == "₹1,50,000" and rules.inr(9900) == "₹99"


def test_constants_match_the_policy_documents():
    """If someone edits a policy number without editing the code (or the reverse), this fails."""
    text = {s.id: s.text for s in kb.load_sections()}
    for section, phrase in {
        "REF §1": f"within {rules.WINDOW_DAYS['Standard']} days", "REF §2": f"fee of {rules.OLD_FEE_PERCENT}%",
        "TIR §2": f"{rules.WINDOW_DAYS['Plus']} days for Plus and {rules.WINDOW_DAYS['Enterprise']} days for Enterprise",
        "ADD §1": f"fee is {rules.NEW_FEE_PERCENT}%", "ADD §2": f"after {rules.FREE_RETURN_DAYS} days",
        "REG §1": f"within {rules.EU_WITHDRAWAL_DAYS} days", "REG §2": f"{rules.REMOTE_EXTRA_DAYS} days longer",
        "SHP §2": f"more than {rules.LATE_AFTER_DAYS} days", "SHP §5": f"for {rules.LOST_AFTER_DAYS} days",
        "WAR §1": f"{rules.WARRANTY_MONTHS} month", "ESC §2": f"above {rules.inr(rules.MANAGER_LIMIT_PAISE)}",
        "FRD §1": f"{rules.FRAUD_REFUND_COUNT} or more refunds in the last {rules.FRAUD_LOOKBACK_DAYS} days",
    }.items():
        assert phrase in text[section], f"{section} no longer says {phrase!r}"
