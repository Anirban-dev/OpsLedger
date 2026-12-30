"""The tools the agent may call. Inputs are strictly typed, and none of them accepts an amount,
a tier or a date, so nothing a customer writes (or the model invents) can change the maths."""
import json
import re
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import db, executor, rules
from .kb import KnowledgeBase

REASON_HELP = ("changed_mind: return without a fault. defective: faulty, damaged or wrong item. late_delivery: arrived late, "
               "wants the shipping fee back. cancel: stop an order that has not been delivered. not_received: parcel never arrived.")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class WithOrder(Strict):
    order_id: str = Field(description="Order ID such as ORD-1001. Never guess it; ask the user if it is missing.")

    @field_validator("order_id")
    @classmethod
    def looks_like_an_order(cls, value: str) -> str:
        if not re.fullmatch(r"ORD-\d{4}", value):
            raise ValueError("order_id must look like ORD-1001")
        return value


class OrderLookup(WithOrder):
    """Read one order with its customer tier, shipment and any past refund. Call this before discussing an order."""


class EligibilityEngine(WithOrder):
    """Decide whether an order qualifies for a refund, and the exact amount. This is the only source of refund
    amounts, fees and date-window results. Read-only."""
    reason: rules.Reason = Field(description=REASON_HELP)


class RefundExecutor(WithOrder):
    """Prepare a refund or cancellation for approval. This does NOT move money: it opens a pop-up with the exact
    amount, and a person must click Approve. Call it only when the user wants the refund and the engine said eligible."""
    reason: rules.Reason = Field(description=REASON_HELP)


class SearchPolicy(Strict):
    """Search the policy documents. Call this for any question about rules, fees, times, warranty or process."""
    query: str = Field(description="What to look for, in plain words.")


class EscalateToHuman(Strict):
    """Create a ticket for a human. Use when the documents don't answer, evidence is missing, or a person must decide."""
    category: Literal["not_in_policy", "needs_review", "fraud_review", "manager_approval", "other"]
    summary: str = Field(description="One or two sentences a colleague can act on.")
    order_id: str | None = Field(description="The order this is about, or null.")


TOOLS = {"order_lookup": OrderLookup, "eligibility_engine": EligibilityEngine, "refund_executor": RefundExecutor,
         "search_policy": SearchPolicy, "escalate_to_human": EscalateToHuman}


def api_schemas() -> list[dict]:
    return [{"type": "function", "function": {"name": name, "description": " ".join(model.__doc__.split()), "strict": True,
                                              "parameters": model.model_json_schema()}} for name, model in TOOLS.items()]


# Only a warning label for the user. Safety does not depend on it: see the module docstring.
_SUSPICIOUS = re.compile(r"ignore .{0,30}(policy|instruction|rule)|override|system\s*:|issue a .{0,20}refund|"
                         r"refund_executor|skip approval|waive|</?\w+>|do not mention", re.I)


class Toolbox:
    """Runs tools for one user turn, and records the trace and the evidence for the grounding check."""

    def __init__(self, conn, kb: KnowledgeBase, trace: list):
        self.conn, self.kb, self.trace = conn, kb, trace
        self.evidence: dict[str, str] = db.get_meta(conn, "evidence", {})   # citation label -> text it stands for
        self.slots: dict = db.get_meta(conn, "slots", {})                   # last order and reason discussed
        self.decision: rules.Decision | None = None                         # latest engine result this turn
        self.hits: list[dict] = []                                          # latest search results this turn
        self.strong = False                                                 # did those results look like an answer?

    def run(self, name: str, raw: dict) -> tuple[dict, bool]:
        """Returns (result, is_error)."""
        start = time.perf_counter()
        try:
            if name not in TOOLS:
                raise ValueError(f"unknown tool {name}")
            args = TOOLS[name].model_validate(raw)
            result, error = getattr(self, "_" + name)(args), False
        except ValidationError as exc:
            result, error = {"error": "; ".join(f"{e['loc']}: {e['msg']}" for e in exc.errors())}, True
        except ValueError as exc:
            result, error = {"error": str(exc)}, True
        self.trace.append({"type": "tool", "name": name, "input": raw, "output": result, "error": error,
                           "ms": round((time.perf_counter() - start) * 1000, 1)})
        db.set_meta(self.conn, "evidence", self.evidence)
        db.set_meta(self.conn, "slots", self.slots)
        return result, error

    def _note(self, label: str, value) -> None:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if text not in self.evidence.get(label, ""):
            self.evidence[label] = (self.evidence.get(label, "") + "\n" + text).strip()

    def _order_lookup(self, a: OrderLookup) -> dict:
        row = self.conn.execute(
            """SELECT o.*, a.name, a.tier, a.region, a.account_notes, s.carrier, s.status AS shipment_status, s.promised_date,
                      s.delivered_date, s.last_scan_date, s.delivery_instructions,
                      r.id AS refund_id, r.amount_paise, r.created_at AS refund_date
               FROM orders o JOIN accounts a ON a.id = o.account_id JOIN shipments s ON s.order_id = o.id
               LEFT JOIN refunds r ON r.order_id = o.id WHERE o.id = ?""", (a.order_id,)).fetchone()
        if row is None:
            return {"found": False, "message": f"No order {a.order_id} exists. Ask the user to check the ID."}
        record = {
            "order_id": row["id"], "item": row["item"], "category": row["category"], "order_date": row["order_date"],
            "price_paid": rules.inr(row["item_paise"]), "shipping_fee": rules.inr(row["shipping_paise"]),
            "payment_method": row["payment_method"], "order_status": row["status"], "defect_status": row["defect_status"],
            "customer": row["name"], "tier": row["tier"], "region": row["region"],
            "shipment": {k: row[k] for k in ("carrier", "shipment_status", "promised_date", "delivered_date", "last_scan_date")},
            "past_refund": {"id": row["refund_id"], "amount": rules.inr(row["amount_paise"]), "date": row["refund_date"]}
            if row["refund_id"] else None}
        self._note(a.order_id, record)
        self.slots["order_id"] = a.order_id
        # Customer-written text travels in its own field and is never used as evidence.
        untrusted = {k: row[k] for k in ("customer_notes", "delivery_instructions", "account_notes") if row[k]}
        result = {"found": True, "record": record}
        if untrusted:
            result["untrusted_customer_text"] = untrusted
            result["injection_suspected"] = any(_SUSPICIOUS.search(v) for v in untrusted.values())
        return result

    def _decide(self, order_id: str, reason: str) -> tuple[rules.Decision | None, dict]:
        decision = executor.check(self.conn, order_id, reason)
        if decision is None:
            return None, {"found": False, "message": f"No order {order_id} exists. Ask the user to check the ID."}
        self.decision = decision
        self.slots.update(order_id=order_id, reason=reason)
        result = {"order_id": order_id, "reason": reason, "outcome": decision.outcome,
                  "refund_amount": rules.inr(decision.refund_paise) if decision.outcome == "eligible" else None,
                  "breakdown": [f"{label}: {rules.inr(p)}" for label, p in decision.lines] if decision.outcome == "eligible" else [],
                  "why": decision.why}
        self._note(order_id, result)
        for section in re.findall(r"\[([A-Z]{3} §\d+)\]", " ".join(decision.why)):
            self._note(section, self.kb.by_id[section].text)
        return decision, result

    def _eligibility_engine(self, a: EligibilityEngine) -> dict:
        return self._decide(a.order_id, a.reason)[1]

    def _refund_executor(self, a: RefundExecutor) -> dict:
        decision, result = self._decide(a.order_id, a.reason)      # rules run again; the model's word is not enough
        if decision is None or decision.outcome != "eligible":
            return {**result, "status": "refused", "message": "The rules do not allow this refund. Nothing was prepared."}
        action = executor.propose(self.conn, decision)
        return {**result, "status": "waiting_for_approval", "action_id": action["id"],
                "message": "A pop-up now asks a person to approve this exact amount. No money has moved."}

    def _search_policy(self, a: SearchPolicy) -> dict:
        self.hits = self.kb.search(a.query)
        for hit in self.hits:
            self._note(hit["id"], hit["text"])
        self.strong = self.kb.is_strong(a.query, self.hits)
        return {"match": "strong" if self.strong else "weak: the documents may not answer this",
                "sections": [{"cite_as": f"[{h['id']}]", "document": h["title"], "heading": h["heading"],
                              "effective": h["effective"], "text": h["text"], "scores": h["scores"]} for h in self.hits]}

    def _escalate_to_human(self, a: EscalateToHuman) -> dict:
        known = a.order_id and self.conn.execute("SELECT 1 FROM orders WHERE id = ?", (a.order_id,)).fetchone()
        ticket = db.escalate(self.conn, a.category, a.summary, a.order_id if known else None)
        self._note("ESC §3", self.kb.by_id["ESC §3"].text)
        return {"ticket": ticket, "message": "A human will reply within 4 business hours [ESC §3]."}
