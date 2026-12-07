"""
SQLite persistence: restaurants, menus, conversations, orders, usage.

Multi-tenant rule: every function that touches tenant data takes
`restaurant_id` as its FIRST, REQUIRED argument and filters on it. No SQL
outside this module, so this file is the single place where tenant isolation
is enforced (tests/test_tenancy.py checks it). When a second app server or an
owner panel arrives, this module is what gets ported to Postgres.

A new connection is opened per call: sqlite3 connections must not be shared
across threads, and opening one is cheap. WAL mode lets readers and a writer
work at the same time.
"""

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "bot.db")

_db_path = os.environ.get("DB_PATH") or DEFAULT_DB_PATH

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS restaurants (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    slug                TEXT NOT NULL UNIQUE,      -- short admin name, e.g. "lezzet-bochum"
    name                TEXT NOT NULL,             -- shown to customers
    owner_phone         TEXT NOT NULL,             -- "+49...", receives orders
    owner_lang          TEXT NOT NULL DEFAULT 'de',
    timezone            TEXT NOT NULL DEFAULT 'Europe/Berlin',
    currency            TEXT NOT NULL DEFAULT 'EUR',
    min_order           REAL NOT NULL DEFAULT 0,
    open_time           TEXT,                      -- "HH:MM"; both NULL = always open
    close_time          TEXT,
    pdf_url             TEXT,                      -- public https link to the menu PDF
    owner_template_sid  TEXT,                      -- approved Twilio Content SID (HX...)
    twilio_account_sid  TEXT,                      -- the restaurant's Twilio subaccount (AC...)
    twilio_auth_token   TEXT,                      -- its auth token (secret; data/ is never committed)
    active              INTEGER NOT NULL DEFAULT 1,
    next_order_no       INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL
);

-- WhatsApp sender numbers that route to a restaurant (Twilio "To").
-- Separate table so a restaurant can change or add a number.
CREATE TABLE IF NOT EXISTS restaurant_senders (
    sender         TEXT PRIMARY KEY,               -- "+49..." without the whatsapp: prefix
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    active         INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL
);

-- Menus are versioned JSON documents (same shape as menu.json). Exactly one
-- version per restaurant is active. Orders keep their own name/price copy.
CREATE TABLE IF NOT EXISTS menus (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    version        INTEGER NOT NULL,
    json           TEXT NOT NULL,
    is_active      INTEGER NOT NULL DEFAULT 0,
    imported_at    TEXT NOT NULL,
    PRIMARY KEY (restaurant_id, version)
);

CREATE TABLE IF NOT EXISTS conversations (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    phone          TEXT NOT NULL,
    messages       TEXT NOT NULL,          -- JSON list of {"role", "content"}
    flow_state     TEXT,                   -- JSON object, owned by the order-flow logic
    updated_at     TEXT NOT NULL,          -- ISO-8601, UTC
    PRIMARY KEY (restaurant_id, phone)
);

CREATE TABLE IF NOT EXISTS orders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,   -- internal only, never shown
    restaurant_id     INTEGER NOT NULL REFERENCES restaurants(id),
    order_no          INTEGER NOT NULL,                    -- per restaurant: #1, #2, ...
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
    menu_version      INTEGER,
    status            TEXT NOT NULL DEFAULT 'new',  -- new | accepted | rejected
    eta_minutes       INTEGER,          -- set by the owner when accepting
    status_updated_at TEXT,             -- ISO-8601, UTC
    UNIQUE (restaurant_id, order_no)
);

CREATE TABLE IF NOT EXISTS order_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    menu_item_id  INTEGER NOT NULL,
    name          TEXT NOT NULL,
    quantity      INTEGER NOT NULL,
    unit_price    REAL NOT NULL         -- price from the menu at order time
);

CREATE INDEX IF NOT EXISTS idx_orders_restaurant_status ON orders(restaurant_id, status);

-- Twilio Content resources (list messages) created on demand. A Content SID
-- belongs to one Twilio (sub)account, so the cache is per restaurant.
CREATE TABLE IF NOT EXISTS content_templates (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    content_hash   TEXT NOT NULL,
    sid            TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (restaurant_id, content_hash)
);

-- What each restaurant uses, for billing. Our own count: Twilio's usage
-- records per subaccount stay the source of truth for message fees.
CREATE TABLE IF NOT EXISTS usage_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    created_at     TEXT NOT NULL,
    kind           TEXT NOT NULL,      -- claude | outbound
    detail         TEXT NOT NULL DEFAULT '',   -- model name / reply | rest | template | list
    quantity       INTEGER NOT NULL DEFAULT 1,
    tokens_in      INTEGER NOT NULL DEFAULT 0,
    tokens_out     INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_usage_restaurant_time ON usage_events(restaurant_id, created_at);

-- Twilio MessageSids already handled, so a retried or replayed webhook is
-- processed once. Rows older than PROCESSED_TTL are pruned on insert.
CREATE TABLE IF NOT EXISTS processed_messages (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    message_sid    TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    PRIMARY KEY (restaurant_id, message_sid)
);
"""

# Columns a restaurant row may be created/updated with (admin CLI).
RESTAURANT_FIELDS = (
    "slug", "name", "owner_phone", "owner_lang", "timezone", "currency", "min_order",
    "open_time", "close_time", "pdf_url", "owner_template_sid", "twilio_account_sid",
    "twilio_auth_token", "active",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().isoformat(timespec="seconds")


def bare_number(number: str) -> str:
    """'whatsapp:+49 151 123' -> '+49151123'. Numbers are stored in this form."""
    return re.sub(r"[^\d+]", "", (number or "").replace("whatsapp:", ""))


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
        _migrate_legacy(conn)
        conn.executescript(SCHEMA)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _migrate_legacy(conn) -> None:
    """
    A database from the single-restaurant version (no restaurant_id) is kept,
    not converted in place: orders and items are renamed to legacy_* so the
    admin CLI can copy them into a restaurant (`admin.py import-legacy-orders`).
    Conversations (2 h lifetime) and the Content SID cache are dropped.
    """
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "orders" not in tables:
        return
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(orders)")}
    if "restaurant_id" in columns:
        return
    conn.execute("ALTER TABLE orders RENAME TO legacy_orders")
    if "order_items" in tables:
        conn.execute("ALTER TABLE order_items RENAME TO legacy_order_items")
    conn.execute("DROP TABLE IF EXISTS conversations")
    conn.execute("DROP TABLE IF EXISTS content_templates")


# ---------------------------------------------------------------------------
# Restaurants and their sender numbers (admin side, not tenant-scoped)
# ---------------------------------------------------------------------------

def create_restaurant(**fields) -> int:
    unknown = set(fields) - set(RESTAURANT_FIELDS)
    if unknown:
        raise ValueError(f"Unknown restaurant fields: {sorted(unknown)}")
    for required in ("slug", "name", "owner_phone"):
        if not fields.get(required):
            raise ValueError(f"{required} is required")
    fields["owner_phone"] = bare_number(fields["owner_phone"])
    fields = {k: v for k, v in fields.items() if v is not None}
    columns = list(fields) + ["created_at"]
    with connect() as conn:
        cur = conn.execute(
            f"INSERT INTO restaurants ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
            [*fields.values(), _stamp()],
        )
        return cur.lastrowid


def update_restaurant(restaurant_id: int, **fields) -> None:
    unknown = set(fields) - set(RESTAURANT_FIELDS)
    if unknown:
        raise ValueError(f"Unknown restaurant fields: {sorted(unknown)}")
    if not fields:
        return
    if "owner_phone" in fields:
        fields["owner_phone"] = bare_number(fields["owner_phone"])
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE restaurants SET {sets} WHERE id = ?", [*fields.values(), restaurant_id])


def get_restaurant(restaurant_id: int):
    with connect() as conn:
        row = conn.execute("SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)).fetchone()
        return dict(row) if row else None


def get_restaurant_by_slug(slug: str):
    with connect() as conn:
        row = conn.execute("SELECT * FROM restaurants WHERE slug = ?", (slug,)).fetchone()
        return dict(row) if row else None


def list_restaurants() -> list:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT r.id, r.slug, r.name, r.active,
                   (SELECT group_concat(sender, ', ') FROM restaurant_senders s
                     WHERE s.restaurant_id = r.id AND s.active = 1) AS senders,
                   (SELECT max(version) FROM menus m
                     WHERE m.restaurant_id = r.id AND m.is_active = 1) AS menu_version
            FROM restaurants r ORDER BY r.id
            """
        ).fetchall()
        return [dict(r) for r in rows]


def add_sender(restaurant_id: int, sender: str) -> None:
    """Route a WhatsApp number to this restaurant. A number belongs to one restaurant only."""
    number = bare_number(sender)
    if not number:
        raise ValueError("sender number is empty")
    with connect() as conn:
        row = conn.execute("SELECT restaurant_id FROM restaurant_senders WHERE sender = ?",
                           (number,)).fetchone()
        if row and row["restaurant_id"] != restaurant_id:
            raise ValueError(f"{number} already belongs to restaurant {row['restaurant_id']}")
        conn.execute(
            """
            INSERT INTO restaurant_senders (sender, restaurant_id, active, created_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(sender) DO UPDATE SET active = 1
            """,
            (number, restaurant_id, _stamp()),
        )


def deactivate_sender(sender: str) -> bool:
    with connect() as conn:
        cur = conn.execute("UPDATE restaurant_senders SET active = 0 WHERE sender = ?",
                           (bare_number(sender),))
        return cur.rowcount == 1


def restaurant_for_sender(sender: str):
    """
    The restaurant row behind an active number, else None. Paused restaurants
    (active = 0) are returned too: their owner can still decide open orders.
    """
    number = bare_number(sender)
    if not number:
        return None
    with connect() as conn:
        row = conn.execute(
            """
            SELECT r.* FROM restaurant_senders s JOIN restaurants r ON r.id = s.restaurant_id
            WHERE s.sender = ? AND s.active = 1
            """,
            (number,),
        ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Menus
# ---------------------------------------------------------------------------

def save_menu(restaurant_id: int, menu: dict) -> int:
    """Store a new menu version and make it the active one. Returns the version."""
    with connect() as conn:
        version = conn.execute(
            "SELECT coalesce(max(version), 0) + 1 FROM menus WHERE restaurant_id = ?",
            (restaurant_id,),
        ).fetchone()[0]
        conn.execute("UPDATE menus SET is_active = 0 WHERE restaurant_id = ?", (restaurant_id,))
        conn.execute(
            "INSERT INTO menus (restaurant_id, version, json, is_active, imported_at) VALUES (?, ?, ?, 1, ?)",
            (restaurant_id, version, json.dumps(menu, ensure_ascii=False), _stamp()),
        )
        return version


def get_active_menu(restaurant_id: int):
    """(version, menu dict) of the active menu, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT version, json FROM menus WHERE restaurant_id = ? AND is_active = 1",
            (restaurant_id,),
        ).fetchone()
        return (row["version"], json.loads(row["json"])) if row else None


# ---------------------------------------------------------------------------
# Conversations (key: restaurant + customer phone)
# ---------------------------------------------------------------------------

def get_history(restaurant_id: int, phone: str, max_age: timedelta = None) -> list:
    """
    Return the stored message list for this customer at this restaurant.
    If `max_age` is given and the conversation is older, it counts as abandoned:
    it is deleted and an empty history is returned.
    """
    with connect() as conn:
        row = conn.execute(
            "SELECT messages, updated_at FROM conversations WHERE restaurant_id = ? AND phone = ?",
            (restaurant_id, phone),
        ).fetchone()
        if row is None:
            return []
        if max_age is not None:
            updated_at = datetime.fromisoformat(row["updated_at"])
            if _now() - updated_at > max_age:
                conn.execute("DELETE FROM conversations WHERE restaurant_id = ? AND phone = ?",
                             (restaurant_id, phone))
                return []
        return json.loads(row["messages"])


def save_history(restaurant_id: int, phone: str, messages: list) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO conversations (restaurant_id, phone, messages, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(restaurant_id, phone) DO UPDATE SET messages = excluded.messages,
                                                            updated_at = excluded.updated_at
            """,
            (restaurant_id, phone, json.dumps(messages, ensure_ascii=False), _now().isoformat()),
        )


def clear_history(restaurant_id: int, phone: str) -> None:
    """Delete the whole conversation, including its flow state."""
    with connect() as conn:
        conn.execute("DELETE FROM conversations WHERE restaurant_id = ? AND phone = ?",
                     (restaurant_id, phone))


def get_flow_state(restaurant_id: int, phone: str):
    """Return the stored order-flow state dict, or None if there is none."""
    with connect() as conn:
        row = conn.execute(
            "SELECT flow_state FROM conversations WHERE restaurant_id = ? AND phone = ?",
            (restaurant_id, phone),
        ).fetchone()
        if row is None or row["flow_state"] is None:
            return None
        return json.loads(row["flow_state"])


def claim_conversation(restaurant_id: int, phone: str) -> bool:
    """
    Delete the conversation and report whether this call deleted it. Only the
    request that wins this can save the confirmed order, so two "ja" messages
    arriving together never create two orders.
    """
    with connect() as conn:
        cur = conn.execute("DELETE FROM conversations WHERE restaurant_id = ? AND phone = ?",
                           (restaurant_id, phone))
        return cur.rowcount == 1


def save_flow_state(restaurant_id: int, phone: str, state: dict) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO conversations (restaurant_id, phone, messages, flow_state, updated_at)
            VALUES (?, ?, '[]', ?, ?)
            ON CONFLICT(restaurant_id, phone) DO UPDATE SET flow_state = excluded.flow_state,
                                                            updated_at = excluded.updated_at
            """,
            (restaurant_id, phone, json.dumps(state, ensure_ascii=False), _now().isoformat()),
        )


# ---------------------------------------------------------------------------
# Orders (owners and customers only ever see order_no)
# ---------------------------------------------------------------------------

def save_order(restaurant_id: int, phone: str, items: list, delivery_address: str,
               customer_note: str, total: float, currency: str, customer_lang: str,
               subtotal: float = None, discounts: list = None, menu_version: int = None) -> int:
    """
    Store a validated order and its items in one transaction. Returns the
    restaurant's order number (#1, #2, ...).
    `items` elements: {"menu_item_id", "name", "quantity", "unit_price"}.
    `total` is what the customer pays; `discounts` are the campaign lines behind
    the difference to `subtotal` (defaults: no discount).
    """
    discounts = discounts or []
    discount_total = round(sum(d["amount"] for d in discounts), 2)
    if subtotal is None:
        subtotal = total + discount_total
    with connect() as conn:
        # The first statement is a write, so the transaction takes the write
        # lock right here: two concurrent orders can never get the same number.
        row = conn.execute(
            "UPDATE restaurants SET next_order_no = next_order_no + 1 WHERE id = ? "
            "RETURNING next_order_no - 1",
            (restaurant_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown restaurant {restaurant_id}")
        order_no = row[0]
        cur = conn.execute(
            """
            INSERT INTO orders (restaurant_id, order_no, created_at, phone, delivery_address,
                                customer_note, total, subtotal, discount_total, discounts,
                                currency, customer_lang, menu_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (restaurant_id, order_no, _stamp(), phone, delivery_address or "",
             customer_note or "", round(total, 2), round(subtotal, 2), discount_total,
             json.dumps(discounts, ensure_ascii=False), currency, customer_lang, menu_version),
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
        return order_no


def get_order(restaurant_id: int, order_no: int) -> dict:
    """Return this restaurant's order with its items, or None."""
    with connect() as conn:
        row = conn.execute("SELECT * FROM orders WHERE restaurant_id = ? AND order_no = ?",
                           (restaurant_id, order_no)).fetchone()
        if row is None:
            return None
        order = dict(row)
        order["discounts"] = json.loads(order.get("discounts") or "[]")
        order["items"] = [
            dict(r) for r in conn.execute(
                "SELECT menu_item_id, name, quantity, unit_price FROM order_items "
                "WHERE order_id = ? ORDER BY id", (order["id"],)
            )
        ]
        return order


ORDER_NEW = "new"
ORDER_ACCEPTED = "accepted"
ORDER_REJECTED = "rejected"
ORDER_ARCHIVED = "archived"   # imported from the single-restaurant version, never pending


def set_order_status(restaurant_id: int, order_no: int, status: str, eta_minutes: int = None) -> bool:
    """
    Move a still-new order to accepted/rejected. Returns False if the order does
    not exist at this restaurant or was already decided, so a double reply from
    the owner can never notify the customer twice.
    """
    if status not in (ORDER_ACCEPTED, ORDER_REJECTED):
        raise ValueError(f"Unknown order status: {status}")
    with connect() as conn:
        cur = conn.execute(
            """
            UPDATE orders SET status = ?, eta_minutes = ?, status_updated_at = ?
            WHERE restaurant_id = ? AND order_no = ? AND status = ?
            """,
            (status, eta_minutes, _stamp(), restaurant_id, order_no, ORDER_NEW),
        )
        return cur.rowcount == 1


def pending_order_nos(restaurant_id: int) -> list:
    """Numbers of this restaurant's orders not yet accepted or rejected, oldest first."""
    with connect() as conn:
        return [row["order_no"] for row in conn.execute(
            "SELECT order_no FROM orders WHERE restaurant_id = ? AND status = ? ORDER BY order_no",
            (restaurant_id, ORDER_NEW),
        )]


def import_legacy_orders(restaurant_id: int) -> int:
    """
    Copy orders of the single-restaurant version (legacy_orders) into this
    restaurant, before it takes any new order, so numbering stays in time
    order. Old orders the owner never decided become "archived", not pending.
    """
    with connect() as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "legacy_orders" not in tables:
            return 0
        if conn.execute("SELECT 1 FROM orders WHERE restaurant_id = ? LIMIT 1",
                        (restaurant_id,)).fetchone():
            raise ValueError("restaurant already has orders; import legacy orders first")
        legacy = conn.execute("SELECT * FROM legacy_orders ORDER BY id").fetchall()
        has_items = "legacy_order_items" in tables
        for old in legacy:
            old = dict(old)
            order_no = conn.execute(
                "UPDATE restaurants SET next_order_no = next_order_no + 1 WHERE id = ? "
                "RETURNING next_order_no - 1", (restaurant_id,)).fetchone()[0]
            cur = conn.execute(
                """
                INSERT INTO orders (restaurant_id, order_no, created_at, phone, delivery_address,
                                    customer_note, total, subtotal, discount_total, discounts,
                                    currency, customer_lang, status, eta_minutes, status_updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (restaurant_id, order_no, old["created_at"], old["phone"],
                 old.get("delivery_address") or "", old.get("customer_note") or "", old["total"],
                 old.get("subtotal"), old.get("discount_total") or 0, old.get("discounts") or "[]",
                 old["currency"], old["customer_lang"],
                 old["status"] if old.get("status") in (ORDER_ACCEPTED, ORDER_REJECTED) else ORDER_ARCHIVED,
                 old.get("eta_minutes"), old.get("status_updated_at")),
            )
            if has_items:
                conn.execute(
                    """
                    INSERT INTO order_items (order_id, menu_item_id, name, quantity, unit_price)
                    SELECT ?, menu_item_id, name, quantity, unit_price
                    FROM legacy_order_items WHERE order_id = ? ORDER BY id
                    """,
                    (cur.lastrowid, old["id"]),
                )
        if has_items:
            conn.execute("DROP TABLE legacy_order_items")
        conn.execute("DROP TABLE legacy_orders")
        return len(legacy)


# ---------------------------------------------------------------------------
# Twilio Content SID cache
# ---------------------------------------------------------------------------

def get_content_sid(restaurant_id: int, content_hash: str):
    with connect() as conn:
        row = conn.execute(
            "SELECT sid FROM content_templates WHERE restaurant_id = ? AND content_hash = ?",
            (restaurant_id, content_hash),
        ).fetchone()
        return row["sid"] if row else None


def save_content_sid(restaurant_id: int, content_hash: str, sid: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO content_templates (restaurant_id, content_hash, sid, created_at) "
            "VALUES (?, ?, ?, ?)",
            (restaurant_id, content_hash, sid, _stamp()),
        )


# ---------------------------------------------------------------------------
# Usage (billing)
# ---------------------------------------------------------------------------

PROCESSED_TTL = timedelta(days=2)


def mark_processed(restaurant_id: int, message_sid: str) -> bool:
    """Record a Twilio MessageSid; False if it was handled before (retry or replay)."""
    if not message_sid:
        return True
    with connect() as conn:
        conn.execute("DELETE FROM processed_messages WHERE created_at < ?",
                     ((_now() - PROCESSED_TTL).isoformat(timespec="seconds"),))
        cur = conn.execute(
            "INSERT OR IGNORE INTO processed_messages (restaurant_id, message_sid, created_at) "
            "VALUES (?, ?, ?)",
            (restaurant_id, message_sid, _stamp()),
        )
        return cur.rowcount == 1


USAGE_CLAUDE = "claude"
USAGE_OUTBOUND = "outbound"


def log_usage(restaurant_id: int, kind: str, detail: str = "", quantity: int = 1,
              tokens_in: int = 0, tokens_out: int = 0) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO usage_events (restaurant_id, created_at, kind, detail, quantity, tokens_in, tokens_out) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (restaurant_id, _stamp(), kind, detail or "", quantity, tokens_in or 0, tokens_out or 0),
        )


def usage_summary(restaurant_id: int, start: datetime, end: datetime) -> list:
    """Totals per (kind, detail) between start (inclusive) and end (exclusive), UTC."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT kind, detail, sum(quantity) AS quantity, sum(tokens_in) AS tokens_in,
                   sum(tokens_out) AS tokens_out
            FROM usage_events
            WHERE restaurant_id = ? AND created_at >= ? AND created_at < ?
            GROUP BY kind, detail ORDER BY kind, detail
            """,
            (restaurant_id, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
        ).fetchall()
        return [dict(r) for r in rows]
