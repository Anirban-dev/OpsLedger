"""Refunds and cancellations: propose -> human click -> execute -> recover.

  proposed --click--> executing --> succeeded      money moved, all records agree
     |                    |-------> compensated    no money moved, shipment put back, human told
     |                    '-------> escalated      we could not find out; frozen until a human looks
     '--> declined / superseded

Why an order can never be refunded twice (each layer works alone):
  1. approve() flips proposed -> executing in one locked transaction, so a second click finds nothing to do.
  2. The idempotency key is `refund:<order id>`, so the provider treats every retry as the same payment.
  3. refunds.order_id is UNIQUE, so the database refuses a second row.
"""
import json
import time
import uuid
from datetime import date, timedelta

from . import config, db, rules
from .gateway import Gateway, Timeout, Unavailable


def load_facts(conn, order_id: str) -> rules.Facts | None:
    row = conn.execute(
        """SELECT o.*, a.tier, a.region, a.fraud_flag, s.status AS shipment_status, s.promised_date,
                  s.delivered_date, s.last_scan_date,
                  (SELECT id FROM refunds WHERE order_id = o.id) AS existing_refund,
                  (SELECT COUNT(*) FROM refunds r JOIN orders o2 ON o2.id = r.order_id
                    WHERE o2.account_id = o.account_id AND r.created_at >= ?) AS recent_refunds
           FROM orders o JOIN accounts a ON a.id = o.account_id JOIN shipments s ON s.order_id = o.id
           WHERE o.id = ?""",
        ((config.TODAY - timedelta(days=rules.FRAUD_LOOKBACK_DAYS)).isoformat(), order_id)).fetchone()
    if row is None:
        return None
    day = lambda value: date.fromisoformat(value) if value else None  # noqa: E731
    return rules.Facts(
        order_id=row["id"], category=row["category"], order_date=day(row["order_date"]),
        item_paise=row["item_paise"], shipping_paise=row["shipping_paise"], tier=row["tier"],
        region=row["region"], defect_status=row["defect_status"], shipment_status=row["shipment_status"],
        promised_date=day(row["promised_date"]), delivered_date=day(row["delivered_date"]),
        last_scan_date=day(row["last_scan_date"]), fraud_flag=bool(row["fraud_flag"]),
        recent_refunds=row["recent_refunds"], existing_refund=row["existing_refund"])


def check(conn, order_id: str, reason: str) -> rules.Decision | None:
    facts = load_facts(conn, order_id)
    if facts is None:
        return None
    decision = rules.evaluate(facts, reason, config.TODAY)
    open_action = conn.execute("SELECT id FROM actions WHERE order_id = ? AND status IN ('executing','escalated')",
                               (order_id,)).fetchone()
    if open_action and decision.outcome == "eligible":
        decision = rules.Decision(order_id, reason, "needs_human")
        decision.cite("An earlier refund attempt on this order is unresolved, so it is frozen until a person checks it.", "PAY §3")
    return decision


def propose(conn, decision: rules.Decision) -> dict:
    """Store the change for approval. Nothing about the order changes here."""
    assert decision.outcome == "eligible"
    action_id = "ACT-" + uuid.uuid4().hex[:8].upper()
    with db.transaction(conn):
        supersede_open(conn)
        conn.execute(
            "INSERT INTO actions (id, order_id, reason, amount_paise, decision, idempotency_key, status, updated_at) "
            "VALUES (?,?,?,?,?,?,'proposed',?)",
            (action_id, decision.order_id, decision.reason, decision.refund_paise, rules.explain(decision),
             f"refund:{decision.order_id}", time.time()))
    return get_action(conn, action_id)


def supersede_open(conn) -> None:
    """A new chat message or a new proposal cancels any proposal still waiting for a click."""
    conn.execute("UPDATE actions SET status = 'superseded', updated_at = ? WHERE status = 'proposed'", (time.time(),))


def decline(conn, action_id: str) -> dict:
    conn.execute("UPDATE actions SET status = 'declined', message = 'Declined. Nothing was changed.', updated_at = ? "
                 "WHERE id = ? AND status = 'proposed'", (time.time(), action_id))
    return get_action(conn, action_id)


def approve(conn, action_id: str) -> dict:
    with db.transaction(conn):
        action = get_action(conn, action_id)
        if action["status"] != "proposed":
            return {**action, "replayed": True}          # double click, retry or stale tab
        # The world may have changed since the proposal, so the rules run again.
        decision = check(conn, action["order_id"], action["reason"])
        if decision.outcome != "eligible" or decision.refund_paise != action["amount_paise"]:
            _finish(conn, action_id, "superseded", "The order changed after this was proposed, so nothing was paid. Please ask again.")
            return get_action(conn, action_id)
        prior = conn.execute("SELECT status FROM shipments WHERE order_id = ?", (action["order_id"],)).fetchone()["status"]
        conn.execute("UPDATE actions SET status = 'executing', prior_shipment_status = ?, updated_at = ? WHERE id = ?",
                     (prior, time.time(), action_id))
    gateway = Gateway(conn, chaos=db.get_meta(conn, "chaos", False))
    order_id = action["order_id"]
    try:
        if action["reason"] == "cancel":
            _with_retries(conn, action_id, "cancel_shipment", lambda: gateway.set_shipment(order_id, "cancelled"))
        _with_retries(conn, action_id, "refund_payment",
                      lambda: gateway.refund(action["idempotency_key"], order_id, action["amount_paise"]))
    except (Unavailable, Timeout):
        pass                                             # _settle asks the provider what really happened
    return _settle(conn, action_id, gateway)


def _with_retries(conn, action_id, name, call) -> None:
    for attempt in range(1, config.MAX_ATTEMPTS + 1):
        start = time.perf_counter()
        ms = lambda: round((time.perf_counter() - start) * 1000, 1)  # noqa: E731, B023
        try:
            call()
            _log(conn, action_id, name, "ok", attempt, ms())
            return
        except (Unavailable, Timeout) as error:
            _log(conn, action_id, name, str(error), attempt, ms())
            if attempt == config.MAX_ATTEMPTS:
                raise
            time.sleep(config.BACKOFF_SECONDS * 2 ** (attempt - 1))


def _settle(conn, action_id: str, gateway: Gateway) -> dict:
    """Decide the final state from the provider's record, never from whether our call returned."""
    action = get_action(conn, action_id)
    order_id, amount = action["order_id"], rules.inr(action["amount_paise"])
    try:
        paid = gateway.find_refund(action["idempotency_key"])
    except (Unavailable, Timeout) as error:
        _log(conn, action_id, "check_provider_record", str(error))
        with db.transaction(conn):
            esc = db.escalate(conn, "refund_state_unknown", f"{action_id}: could not confirm if {amount} was paid for {order_id}. Check the provider before any retry.", order_id)
            _finish(conn, action_id, "escalated",
                    f"The payment provider stopped answering, so I can't tell whether {amount} for {order_id} was paid. "
                    f"I have frozen the order and escalated it as {esc}. Please do not retry it.")
        return get_action(conn, action_id)
    _log(conn, action_id, "check_provider_record", "refund found" if paid else "no refund found")

    if paid:
        refund_id = "RFD-" + action_id[4:]
        status = {"cancel": "cancelled", "late_delivery": None}.get(action["reason"], "refunded")
        with db.transaction(conn):
            if get_action(conn, action_id)["status"] != "executing":     # another thread settled it first
                return get_action(conn, action_id)
            conn.execute("INSERT INTO refunds VALUES (?,?,?,?,?,?)",
                         (refund_id, order_id, paid, action["reason"], action["idempotency_key"], config.TODAY.isoformat()))
            if status:
                conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
            extra = " The shipment was cancelled." if action["reason"] == "cancel" else ""
            _finish(conn, action_id, "succeeded", f"Done. {rules.inr(paid)} was refunded for {order_id}, reference {refund_id}.{extra}")
        return get_action(conn, action_id)

    # No money moved: undo the shipment change and tell a human.
    with db.transaction(conn):
        if get_action(conn, action_id)["status"] != "executing":
            return get_action(conn, action_id)
        undone = ""
        if action["reason"] == "cancel":
            gateway.set_shipment(order_id, action["prior_shipment_status"])
            _log(conn, action_id, "reinstate_shipment", "ok")
            undone = " The shipment was cancelled first, so I put it back to how it was."
        esc = db.escalate(conn, "refund_failed", f"{action_id}: refund of {amount} for {order_id} failed after {config.MAX_ATTEMPTS} tries. No money moved; changes were undone.", order_id)
        _finish(conn, action_id, "compensated",
                f"The refund of {amount} for {order_id} did not go through. The payment provider confirms no money moved.{undone} "
                f"A person will follow up on {esc}.")
    return get_action(conn, action_id)


def recover_stuck(conn) -> None:
    """If the server died mid-refund, the action is still 'executing'. Finish or undo it."""
    cutoff = time.time() - config.STUCK_AFTER_SECONDS
    for row in conn.execute("SELECT id FROM actions WHERE status = 'executing' AND updated_at < ?", (cutoff,)).fetchall():
        claimed = conn.execute("UPDATE actions SET updated_at = ? WHERE id = ? AND status = 'executing' AND updated_at < ?",
                               (time.time(), row["id"], cutoff)).rowcount
        if claimed:
            _settle(conn, row["id"], Gateway(conn, chaos=db.get_meta(conn, "chaos", False)))


def get_action(conn, action_id: str) -> dict:
    row = conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        raise KeyError("unknown action")
    return {**dict(row), "steps": json.loads(row["steps"]), "amount": rules.inr(row["amount_paise"])}


def _finish(conn, action_id, status, message) -> None:
    conn.execute("UPDATE actions SET status = ?, message = ?, updated_at = ? WHERE id = ?",
                 (status, message, time.time(), action_id))


def _log(conn, action_id, step, result, attempt=1, ms=None) -> None:
    steps = get_action(conn, action_id)["steps"] + [{"step": step, "attempt": attempt, "result": result, "ms": ms}]
    conn.execute("UPDATE actions SET steps = ?, updated_at = ? WHERE id = ?", (json.dumps(steps), time.time(), action_id))
