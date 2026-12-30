"""SQLite schema and per-session databases.

Every browser session gets its own copy of the seeded database, so two reviewers using the
public link at the same time cannot refund each other's orders.
"""
import json
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager

from . import config, seed

SCHEMA = """
CREATE TABLE accounts (
  id TEXT PRIMARY KEY, name TEXT NOT NULL,
  tier TEXT NOT NULL CHECK (tier IN ('Standard','Plus','Enterprise')),
  region TEXT NOT NULL CHECK (region IN ('IN','IN-REMOTE','EU')),
  fraud_flag INTEGER NOT NULL DEFAULT 0, account_notes TEXT NOT NULL DEFAULT '');

CREATE TABLE orders (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
  item TEXT NOT NULL, category TEXT NOT NULL, order_date TEXT NOT NULL,
  item_paise INTEGER NOT NULL CHECK (item_paise > 0),        -- price paid for the item
  shipping_paise INTEGER NOT NULL CHECK (shipping_paise >= 0),
  payment_method TEXT NOT NULL,
  defect_status TEXT NOT NULL CHECK (defect_status IN ('none','reported','verified')),
  status TEXT NOT NULL CHECK (status IN ('processing','shipped','delivered','cancelled','refunded')),
  customer_notes TEXT NOT NULL DEFAULT '');

CREATE TABLE shipments (
  order_id TEXT PRIMARY KEY REFERENCES orders(id), carrier TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('processing','in_transit','delivered','cancelled')),
  promised_date TEXT NOT NULL, delivered_date TEXT, last_scan_date TEXT,
  delivery_instructions TEXT NOT NULL DEFAULT '');

-- UNIQUE(order_id) is the last line of defence: the database itself rejects a second refund.
CREATE TABLE refunds (
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE REFERENCES orders(id),
  amount_paise INTEGER NOT NULL CHECK (amount_paise > 0), reason TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);

-- One row per proposed change. The status column is the state machine in executor.py.
CREATE TABLE actions (
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id), reason TEXT NOT NULL,
  amount_paise INTEGER NOT NULL, decision TEXT NOT NULL, idempotency_key TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN
    ('proposed','declined','superseded','executing','succeeded','compensated','escalated')),
  prior_shipment_status TEXT, steps TEXT NOT NULL DEFAULT '[]', message TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL);

-- Stands in for the payment provider's OWN records. We only touch it through gateway.py.
CREATE TABLE provider_ledger (
  idempotency_key TEXT PRIMARY KEY, order_id TEXT NOT NULL, amount_paise INTEGER NOT NULL);

CREATE TABLE escalations (
  id TEXT PRIMARY KEY, order_id TEXT, category TEXT NOT NULL, summary TEXT NOT NULL, created_at TEXT NOT NULL);

CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);   -- chat history, chaos flag
"""

_SID = re.compile(r"^[0-9a-f]{32}$")


def _path(sid: str):
    if not _SID.match(sid):  # the id becomes a file name, so only accept our own format
        raise KeyError("bad session id")
    return config.DATA_DIR / "sessions" / f"{sid}.db"


def create_session() -> str:
    folder = config.DATA_DIR / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.db*"):
        if time.time() - old.stat().st_mtime > 86400:
            old.unlink(missing_ok=True)
    template = config.DATA_DIR / "template.db"
    if not template.exists():
        build(template)
    sid = uuid.uuid4().hex
    shutil.copyfile(template, _path(sid))
    return sid


def build(path) -> None:
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    conn = sqlite3.connect(tmp)
    conn.executescript(SCHEMA)
    for table, rows in seed.tables().items():
        marks = ",".join("?" * len(rows[0]))
        conn.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    conn.commit()
    conn.close()
    tmp.replace(path)


@contextmanager
def connect(sid: str):
    path = _path(sid)
    if not path.exists():
        raise KeyError("unknown session")
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)  # autocommit; transactions are explicit
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn):
    """BEGIN IMMEDIATE takes the write lock up front, so check-then-write is safe across threads."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_meta(conn, key, value) -> None:
    conn.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value)))


def escalate(conn, category: str, summary: str, order_id: str | None = None) -> str:
    esc_id = "ESC-" + uuid.uuid4().hex[:6].upper()
    conn.execute("INSERT INTO escalations VALUES (?,?,?,?,?)",
                 (esc_id, order_id, category, summary[:500], config.TODAY.isoformat()))
    return esc_id
