"""
SQLite persistence for conversations and orders.

Replaces the in-memory `conversations` dict and orders.csv, so an in-progress
order survives a server restart and several worker processes can share state.

A new connection is opened per call: sqlite3 connections must not be shared
across threads, and opening one is cheap. WAL mode lets readers and a writer
work at the same time.
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "bot.db")

_db_path = os.environ.get("DB_PATH") or DEFAULT_DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    phone       TEXT PRIMARY KEY,
    messages    TEXT NOT NULL,          -- JSON list of {"role", "content"}
    flow_state  TEXT,                   -- JSON object, owned by the order-flow logic
    updated_at  TEXT NOT NULL           -- ISO-8601, UTC
);

CREATE TABLE IF NOT EXISTS orders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL,    -- ISO-8601, UTC
    phone             TEXT NOT NULL,
    delivery_address  TEXT NOT NULL DEFAULT '',
    customer_note     TEXT NOT NULL DEFAULT '',
    total             REAL NOT NULL,    -- amount to pay, after campaign discounts
    subtotal          REAL,             -- menu prices before discounts
    discount_total    REAL NOT NULL DEFAULT 0,
    discounts         TEXT NOT NULL DEFAULT '[]',  -- JSON list of {"campaign", "name", "amount"}
    currency          TEXT NOT NULL,
    customer_lang     TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'new',  -- new | accepted | rejected
    eta_minutes       INTEGER,          -- set by the owner when accepting
    status_updated_at TEXT              -- ISO-8601, UTC
);

CREATE TABLE IF NOT EXISTS order_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    menu_item_id  INTEGER NOT NULL,
    name          TEXT NOT NULL,
    quantity      INTEGER NOT NULL,
    unit_price    REAL NOT NULL         -- price from the menu at order time
);

CREATE INDEX IF NOT EXISTS idx_orders_phone ON orders(phone);

-- Twilio Content resources (list messages) created on demand, keyed by a hash
-- of their JSON, so an unchanged menu reuses the same HX... SID.
CREATE TABLE IF NOT EXISTS content_templates (
    content_hash  TEXT PRIMARY KEY,
    sid           TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


@contextmanager
def connect():
    conn = sqlite3.connect(_db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path: str = None) -> None:
    """Create the database file and tables if missing. `path` overrides DB_PATH (used by tests)."""
    global _db_path
    if path:
        _db_path = path
    directory = os.path.dirname(_db_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with connect() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)


# Columns added after the first release. CREATE TABLE IF NOT EXISTS does not
# touch an existing table, so older databases get them via ALTER TABLE.
_ADDED_ORDER_COLUMNS = {
    "eta_minutes": "INTEGER",
    "status_updated_at": "TEXT",
    "subtotal": "REAL",
    "discount_total": "REAL NOT NULL DEFAULT 0",
    "discounts": "TEXT NOT NULL DEFAULT '[]'",
}


def _migrate(conn) -> None:
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(orders)")}
    for column, sql_type in _ADDED_ORDER_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {column} {sql_type}")


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------

def get_history(phone: str, max_age: timedelta = None) -> list:
    """
    Return the stored message list for this phone number.
    If `max_age` is given and the conversation is older, it counts as abandoned:
    it is deleted and an empty history is returned.
    """
    with connect() as conn:
        row = conn.execute(
            "SELECT messages, updated_at FROM conversations WHERE phone = ?", (phone,)
        ).fetchone()
        if row is None:
            return []
        if max_age is not None:
            updated_at = datetime.fromisoformat(row["updated_at"])
            if _now() - updated_at > max_age:
                conn.execute("DELETE FROM conversations WHERE phone = ?", (phone,))
                return []
        return json.loads(row["messages"])


def save_history(phone: str, messages: list) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO conversations (phone, messages, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(phone) DO UPDATE SET messages = excluded.messages,
                                             updated_at = excluded.updated_at
            """,
            (phone, json.dumps(messages, ensure_ascii=False), _now().isoformat()),
        )


def clear_history(phone: str) -> None:
    """Delete the whole conversation for this number, including its flow state."""
    with connect() as conn:
        conn.execute("DELETE FROM conversations WHERE phone = ?", (phone,))


def get_flow_state(phone: str):
    """Return the stored order-flow state dict, or None if there is none."""
    with connect() as conn:
        row = conn.execute(
            "SELECT flow_state FROM conversations WHERE phone = ?", (phone,)
        ).fetchone()
        if row is None or row["flow_state"] is None:
            return None
        return json.loads(row["flow_state"])


def save_flow_state(phone: str, state: dict) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO conversations (phone, messages, flow_state, updated_at)
            VALUES (?, '[]', ?, ?)
            ON CONFLICT(phone) DO UPDATE SET flow_state = excluded.flow_state,
                                             updated_at = excluded.updated_at
            """,
            (phone, json.dumps(state, ensure_ascii=False), _now().isoformat()),
        )


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------

def save_order(phone: str, items: list, delivery_address: str, customer_note: str,
               total: float, currency: str, customer_lang: str,
               subtotal: float = None, discounts: list = None) -> int:
    """
    Store a validated order and its items in one transaction. Returns the order id.
    `items` elements: {"menu_item_id", "name", "quantity", "unit_price"}.
    `total` is what the customer pays; `discounts` are the campaign lines behind
    the difference to `subtotal` (defaults: no discount).
    """
    discounts = discounts or []
    discount_total = round(sum(d["amount"] for d in discounts), 2)
    if subtotal is None:
        subtotal = total + discount_total
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO orders (created_at, phone, delivery_address, customer_note,
                                total, subtotal, discount_total, discounts, currency, customer_lang)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_now().isoformat(timespec="seconds"), phone, delivery_address or "",
             customer_note or "", round(total, 2), round(subtotal, 2), discount_total,
             json.dumps(discounts, ensure_ascii=False), currency, customer_lang),
        )
        order_id = cur.lastrowid
        conn.executemany(
            """
            INSERT INTO order_items (order_id, menu_item_id, name, quantity, unit_price)
            VALUES (?, ?, ?, ?, ?)
            """,
            [(order_id, it["menu_item_id"], it["name"], it["quantity"], it["unit_price"])
             for it in items],
        )
        return order_id


def get_order(order_id: int) -> dict:
    """Return an order with its items, or None. Used by tests and future admin tooling."""
    with connect() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            return None
        order = dict(row)
        order["discounts"] = json.loads(order.get("discounts") or "[]")
        order["items"] = [
            dict(r) for r in conn.execute(
                "SELECT menu_item_id, name, quantity, unit_price FROM order_items "
                "WHERE order_id = ? ORDER BY id", (order_id,)
            )
        ]
        return order


# ---------------------------------------------------------------------------
# Order status (owner accept / reject)
# ---------------------------------------------------------------------------

ORDER_NEW = "new"
ORDER_ACCEPTED = "accepted"
ORDER_REJECTED = "rejected"


def set_order_status(order_id: int, status: str, eta_minutes: int = None) -> bool:
    """
    Move a still-new order to accepted/rejected. Returns False if the order does
    not exist or was already decided, so a double reply from the owner can never
    notify the customer twice.
    """
    if status not in (ORDER_ACCEPTED, ORDER_REJECTED):
        raise ValueError(f"Unknown order status: {status}")
    with connect() as conn:
        cur = conn.execute(
            """
            UPDATE orders SET status = ?, eta_minutes = ?, status_updated_at = ?
            WHERE id = ? AND status = ?
            """,
            (status, eta_minutes, _now().isoformat(timespec="seconds"), order_id, ORDER_NEW),
        )
        return cur.rowcount == 1


def pending_order_ids() -> list:
    """Ids of orders the owner has not accepted or rejected yet, oldest first."""
    with connect() as conn:
        return [row["id"] for row in conn.execute(
            "SELECT id FROM orders WHERE status = ? ORDER BY id", (ORDER_NEW,)
        )]


# ---------------------------------------------------------------------------
# Twilio Content SID cache
# ---------------------------------------------------------------------------

def get_content_sid(content_hash: str):
    with connect() as conn:
        row = conn.execute(
            "SELECT sid FROM content_templates WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        return row["sid"] if row else None


def save_content_sid(content_hash: str, sid: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO content_templates (content_hash, sid, created_at) VALUES (?, ?, ?)",
            (content_hash, sid, _now().isoformat(timespec="seconds")),
        )
