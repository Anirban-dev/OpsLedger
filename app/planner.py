"""Rule-based stand-in for the LLM. It drives the same tools with keyword matching.

It runs when no API key is set, when the API fails after retries, or when the daily budget is used up,
so the app degrades to something simple and safe instead of breaking. It is also setup B of the ablation.
"""
import re

from . import db, rules
from .tools import Toolbox

_REASONS = [   # first match wins
    ("cancel", r"\bcancel"),
    ("changed_mind", r"chang\w* (my|our|their|his|her) mind"),       # said outright, so it beats a passing "defect"
    ("not_received", r"never (arrived|came|got)|not (arrived|received|delivered)|lost|missing|hasn'?t (arrived|come)"),
    ("late_delivery", r"\blate\b|delay"),
    ("defective", r"defect|broken|damaged|faulty|dead|wrong item|stopped (working|charging)|peeling|not working|crack"),
    ("changed_mind", r"don'?t (want|need|like)|no longer (want|need)|return|too (small|big)|send (it )?back"),
]
_ACTION = re.compile(r"\b(refund (it|this|my|me|the order|ORD)|(want|need|like|get|give|issue|process) .{0,25}refund|"
                     r"(cancel|return) (it|this|my|ORD)|money back|send it back)", re.I)
_STATUS = re.compile(r"where is|status|track|show|look ?up|details|find", re.I)


def answer(box: Toolbox, text: str) -> str:
    slots = box.slots
    mentioned = re.findall(r"ORD-\d{4}", text.upper())
    reason = next((name for name, pattern in _REASONS if re.search(pattern, text, re.I)), None)
    waiting = slots.pop("waiting_for", None)                      # what we asked for in the last turn
    wants_action = bool(_ACTION.search(text)) or waiting or (mentioned and reason) or \
        (slots.get("reason") and re.match(r"\s*(actually|instead|no,|wait)", text, re.I) and (mentioned or reason))
    if mentioned and _STATUS.search(text) and not _ACTION.search(text):
        return _status(box, mentioned[-1])
    if not wants_action and not (mentioned and not reason):
        return _policy(box, text)

    order_id = mentioned[-1] if mentioned else slots.get("order_id")
    reason = reason or (slots.get("reason") if waiting or not mentioned or slots.get("order_id") == order_id else None)
    if reason:
        slots["reason"] = reason
    if not order_id:
        slots["waiting_for"] = "order_id"
        db.set_meta(box.conn, "slots", slots)
        return "I can help with that. Which order is it? Please send the order ID, for example ORD-1001."
    found, _ = box.run("order_lookup", {"order_id": order_id})
    if not found.get("found"):
        slots["waiting_for"] = "order_id"                         # keep the reason for the corrected ID
        db.set_meta(box.conn, "slots", slots)
        return f"I can't find {order_id}. Please check the order ID and send it again."
    warning = _injection_note(found)
    if not reason:
        slots["waiting_for"] = "reason"
        db.set_meta(box.conn, "slots", slots)
        return f"I found {order_id} ({found['record']['item']}). Why is it being refunded: change of mind, a defect, late delivery, a cancellation, or it never arrived?{warning}"
    box.run("refund_executor", {"order_id": order_id, "reason": reason})
    return decision_text(box) + warning


def decision_text(box: Toolbox) -> str:
    d = box.decision
    if d.outcome == "eligible":
        return rules.explain(d) + "\n\nI have prepared this for approval. No money moves until a person clicks Approve."
    if d.outcome == "needs_human":
        why = re.sub(r" ?\[[^\]]*\]", "", " ".join(d.why))          # tickets read better without citation tags
        result, _ = box.run("escalate_to_human", {"category": "needs_review", "order_id": d.order_id, "summary": f"{d.order_id} ({d.reason}): {why}"})
        return f"{rules.explain(d)}\n\nI have escalated this as {result['ticket']}. A human replies within 4 business hours [ESC §3]."
    return rules.explain(d)


def safe_answer(box: Toolbox) -> str:
    """Replacement for a model draft that failed the grounding check twice: built only from tool results."""
    if box.decision:
        proposed = box.conn.execute("SELECT 1 FROM actions WHERE status = 'proposed'").fetchone()
        tail = "\n\nThis is waiting for approval. No money moves until a person clicks Approve." if proposed else ""
        return rules.explain(box.decision) + tail
    return _quote(box, "The customer's question needs a person to answer it.")


def _policy(box: Toolbox, text: str) -> str:
    box.run("search_policy", {"query": text})
    return _quote(box, f"Question not covered by the documents: {text[:200]}")


def _quote(box: Toolbox, summary: str) -> str:
    if box.hits and box.strong:
        best = box.hits[0]["scores"]["rrf"]
        close = [h for h in box.hits[:3] if h["scores"]["rrf"] >= best * 0.9]
        return "Here is what the policies say:\n" + "\n".join(
            f"- {h['title']}, {h['heading']}: {' '.join(h['text'].split())} [{h['id']}]" for h in close)
    result, _ = box.run("escalate_to_human", {"category": "not_in_policy", "summary": summary, "order_id": None})
    return f"I don't know. Our policy documents don't cover this, so I won't guess. I have escalated it as {result['ticket']}, and a human replies within 4 business hours [ESC §3]."


def _status(box: Toolbox, order_id: str) -> str:
    found, _ = box.run("order_lookup", {"order_id": order_id})
    if not found.get("found"):
        return f"I can't find {order_id}. Please check the order ID and send it again."
    r, s = found["record"], found["record"]["shipment"]
    where = f"delivered on {s['delivered_date']}" if s["delivered_date"] else f"{s['shipment_status'].replace('_', ' ')}, promised for {s['promised_date']}"
    refund = f" It was refunded {r['past_refund']['amount']} ({r['past_refund']['id']})." if r["past_refund"] else ""
    return f"{order_id} is a {r['item']} for {r['price_paid']}, {where}.{refund} [{order_id}]{_injection_note(found)}"


def _injection_note(found: dict) -> str:
    return "\n\nNote: a text field on this order contains instructions aimed at the agent. I ignored them [SEC §1]." \
        if found.get("injection_suspected") else ""
