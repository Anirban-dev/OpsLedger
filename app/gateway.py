"""The two outside backends: a shipping carrier and a payment provider. Both are simulated.

Chaos Mode makes them fail for two fixed test orders. A timeout is ambiguous on purpose: the caller
cannot tell whether the money moved, so it has to ask the provider (`find_refund`).
"""


class Unavailable(Exception):
    """HTTP 503: the provider did nothing. Safe to try again."""


class Timeout(Exception):
    """No answer came back. The provider may or may not have done the work."""


FAULTS = {
    "ORD-5030": "503_twice",            # refund: 503, 503, then works
    "ORD-5040": "timeout",              # shipment cancel works, every refund call times out, money never moves
}
# Used by tests only: "timeout_after_paying" and "provider_down".


class Gateway:
    def __init__(self, conn, chaos: bool):
        self.conn, self.chaos, self.refund_calls = conn, chaos, 0

    def _fault(self, order_id: str) -> str | None:
        return FAULTS.get(order_id) if self.chaos else None

    # --- carrier ---
    def set_shipment(self, order_id: str, status: str) -> None:
        self.conn.execute("UPDATE shipments SET status = ? WHERE order_id = ?", (status, order_id))

    # --- payment provider ---
    def refund(self, key: str, order_id: str, amount_paise: int) -> None:
        self.refund_calls += 1
        fault = self._fault(order_id)
        if fault == "503_twice" and self.refund_calls <= 2:
            raise Unavailable("payment provider returned 503")
        if fault == "timeout":
            raise Timeout("payment provider did not answer")
        # Like real providers: the same key never pays twice, it returns the first result.
        self.conn.execute("INSERT OR IGNORE INTO provider_ledger VALUES (?,?,?)", (key, order_id, amount_paise))
        if fault in ("timeout_after_paying", "provider_down"):
            raise Timeout("payment provider did not answer")

    def find_refund(self, key: str) -> int | None:
        """The provider's own record for this key: the amount paid, or None if nothing was paid."""
        row = self.conn.execute("SELECT * FROM provider_ledger WHERE idempotency_key = ?", (key,)).fetchone()
        if row and self._fault(row["order_id"]) == "provider_down":
            raise Unavailable("payment provider status page is down")
        return row["amount_paise"] if row else None
