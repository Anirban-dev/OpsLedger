"""Never twice, never half-finished."""
import sqlite3
import threading

import pytest

from app import db, executor, gateway


def prepare(conn, order="ORD-1007", reason="changed_mind"):
    return executor.propose(conn, executor.check(conn, order, reason))["id"]


def money(conn, order):
    return (conn.execute("SELECT COUNT(*) FROM refunds WHERE order_id = ?", (order,)).fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM provider_ledger WHERE order_id = ?", (order,)).fetchone()[0])


def shipment(conn, order):
    return conn.execute("SELECT status FROM shipments WHERE order_id = ?", (order,)).fetchone()[0]


def test_twenty_clicks_pay_once(sid, conn):
    action = prepare(conn)

    def click():
        with db.connect(sid) as own:
            executor.approve(own, action)
    threads = [threading.Thread(target=click) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert money(conn, "ORD-1007") == (1, 1)


def test_nothing_changes_before_approval(conn):
    prepare(conn, "ORD-1017", "cancel")
    assert money(conn, "ORD-1017") == (0, 0) and shipment(conn, "ORD-1017") == "processing"


def test_database_refuses_a_second_refund(conn):
    executor.approve(conn, prepare(conn))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO refunds VALUES ('RFD-X','ORD-1007',1,'x','other-key','2026-12-30')")


def test_503_is_retried(conn):
    db.set_meta(conn, "chaos", True)
    result = executor.approve(conn, prepare(conn, "ORD-5030"))
    assert result["status"] == "succeeded" and money(conn, "ORD-5030") == (1, 1)
    assert [s["result"] for s in result["steps"] if s["step"] == "refund_payment"] == ["payment provider returned 503"] * 2 + ["ok"]


def test_timeout_without_payment_is_undone(conn):
    db.set_meta(conn, "chaos", True)
    result = executor.approve(conn, prepare(conn, "ORD-5040", "cancel"))
    assert result["status"] == "compensated" and money(conn, "ORD-5040") == (0, 0)
    assert shipment(conn, "ORD-5040") == "processing"
    assert conn.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 1


def test_timeout_after_the_money_moved_counts_as_paid(conn, monkeypatch):
    monkeypatch.setitem(gateway.FAULTS, "ORD-5040", "timeout_after_paying")
    db.set_meta(conn, "chaos", True)
    result = executor.approve(conn, prepare(conn, "ORD-5040", "cancel"))
    assert result["status"] == "succeeded" and money(conn, "ORD-5040") == (1, 1)


def test_unknown_payment_state_freezes_the_order(conn, monkeypatch):
    monkeypatch.setitem(gateway.FAULTS, "ORD-5040", "provider_down")
    db.set_meta(conn, "chaos", True)
    assert executor.approve(conn, prepare(conn, "ORD-5040", "cancel"))["status"] == "escalated"
    conn.execute("UPDATE shipments SET status = 'processing' WHERE order_id = 'ORD-5040'")
    assert executor.check(conn, "ORD-5040", "cancel").outcome == "needs_human"


@pytest.mark.parametrize("paid, status, expected", [(True, "succeeded", (1, 1)), (False, "compensated", (0, 0))])
def test_server_crash_is_recovered(conn, paid, status, expected):
    action = prepare(conn, "ORD-1017", "cancel")
    conn.execute("UPDATE actions SET status = 'executing', prior_shipment_status = 'processing', updated_at = 0 WHERE id = ?", (action,))
    conn.execute("UPDATE shipments SET status = 'cancelled' WHERE order_id = 'ORD-1017'")
    if paid:
        conn.execute("INSERT INTO provider_ledger VALUES ('refund:ORD-1017', 'ORD-1017', 125900)")
    executor.recover_stuck(conn)
    assert executor.get_action(conn, action)["status"] == status and money(conn, "ORD-1017") == expected
    assert shipment(conn, "ORD-1017") == ("cancelled" if paid else "processing")


def test_rules_run_again_at_approval(conn):
    action = prepare(conn)
    conn.execute("UPDATE accounts SET fraud_flag = 1 WHERE id = 'ACC-08'")
    assert executor.approve(conn, action)["status"] == "superseded" and money(conn, "ORD-1007") == (0, 0)


def test_new_proposal_replaces_the_old_one(conn):
    old = prepare(conn)
    prepare(conn, "ORD-1017", "cancel")
    assert executor.approve(conn, old)["status"] == "superseded" and money(conn, "ORD-1007") == (0, 0)
