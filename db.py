"""
SQLite persistence: restaurants, menus, conversations, orders, usage.

Multi-tenant rule: every function that touches tenant data takes
`restaurant_id` as its FIRST, REQUIRED argument and filters on it. No SQL
outside this module, so this file is the single place where tenant isolation
is enforced (tests/test_tenancy.py checks it). When a second app server
arrives, this module is what gets ported to Postgres.

A new connection is opened per call: sqlite3 connections must not be shared
across threads, and opening one is cheap. WAL mode lets readers and a writer
work at the same time.
"""

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import delivery
import opening_hours

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "bot.db")

_db_path = os.environ.get("DB_PATH") or DEFAULT_DB_PATH

SCHEMA_VERSION = 10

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
    pdf_menu_version    INTEGER,                   -- the menu version that PDF shows; it is not sent for another menu
    owner_template_name TEXT,                      -- approved Meta utility template for new orders
    owner_template_lang TEXT,                      -- its language code, e.g. "de" or "tr"
    meta_access_token   TEXT,                      -- optional own token (number in the restaurant's own WABA)
    commission_rate     REAL NOT NULL DEFAULT 14,  -- percent of a delivery platform, for the savings in the panel
    contact_phone       TEXT,                      -- "+49...", the number customers are told to call
    pickup_address      TEXT,                      -- where customers collect orders; NULL = no pickup
    payment_methods     TEXT NOT NULL DEFAULT 'cash,card',  -- what customers choose from: cash | card | cash,card
    owner_notify        TEXT NOT NULL DEFAULT 'whatsapp',  -- whatsapp; panel reserved for the owner panel
    owner_last_inbound_at TEXT,                    -- owner's last message: opens WhatsApp's 24 h window
    active              INTEGER NOT NULL DEFAULT 1,
    next_order_no       INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL
);

-- WhatsApp numbers that route to a restaurant. Meta's webhook names the
-- number by its phone_number_id; that is the routing key.
-- Separate table so a restaurant can change or add a number.
CREATE TABLE IF NOT EXISTS restaurant_senders (
    sender           TEXT PRIMARY KEY,             -- "+49..." display number
    restaurant_id    INTEGER NOT NULL REFERENCES restaurants(id),
    phone_number_id  TEXT,                         -- Meta Cloud API id of this number
    active         INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL
);

-- Opening hours of single weekdays (0 = Monday). A day without a row uses
-- restaurants.open_time/close_time; a row with NULLs = closed on that weekday.
CREATE TABLE IF NOT EXISTS opening_hours (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    weekday        INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    open_time      TEXT,                   -- "HH:MM"
    close_time     TEXT,                   -- at or before open_time = the next day
    PRIMARY KEY (restaurant_id, weekday),
    CHECK ((open_time IS NULL) = (close_time IS NULL))
);

-- Times without orders. Either closed days (local dates, both included; see
-- opening_hours.py for shifts past midnight) or a pause (UTC). Both always
-- have an end, so a forgotten closure cannot cost a restaurant its orders.
CREATE TABLE IF NOT EXISTS closures (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    first_day      TEXT,                   -- "YYYY-MM-DD"
    last_day       TEXT,
    starts_at      TEXT,                   -- ISO-8601, UTC
    ends_at        TEXT,
    created_at     TEXT NOT NULL,
    -- IS TRUE: a CHECK lets NULL pass, and one unreadable row would stop the restaurant.
    CHECK (((date(first_day) IS first_day AND date(last_day) IS last_day AND last_day >= first_day) IS TRUE
            AND starts_at IS NULL AND ends_at IS NULL)
        OR ((ends_at > starts_at) IS TRUE AND first_day IS NULL AND last_day IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_closures_restaurant ON closures(restaurant_id);

-- Where the restaurant delivers, by postal code. No rows = no area entered:
-- every address is accepted, without a fee.
CREATE TABLE IF NOT EXISTS delivery_zones (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    postal_code    TEXT NOT NULL,
    fee            REAL NOT NULL DEFAULT 0,
    min_order      REAL,                   -- NULL = restaurants.min_order
    PRIMARY KEY (restaurant_id, postal_code)
);

-- Products that ran out. They stay on the menu; the order flow hides and
-- refuses them. Kept outside the menu document: no new menu version, and the
-- cached prompt stays the same.
CREATE TABLE IF NOT EXISTS unavailable_items (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    menu_item_id   INTEGER NOT NULL,
    until          TEXT,                   -- ISO-8601, UTC; NULL = until someone sells it again
    PRIMARY KEY (restaurant_id, menu_item_id)
);

-- Access to the owner's panel (panel.py). Only hashes of the keys. A login
-- link is used up by the session it starts. Both count only while the
-- restaurant still has the owner number they were made for.
CREATE TABLE IF NOT EXISTS panel_sessions (
    key_hash       TEXT PRIMARY KEY,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    kind           TEXT NOT NULL CHECK (kind IN ('login', 'session')),
    owner_phone    TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL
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

-- What the owner changed in the panel, for the list of changes and undo.
-- A menu change names the version it made and the one before it.
CREATE TABLE IF NOT EXISTS panel_changes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    created_at     TEXT NOT NULL,
    kind           TEXT NOT NULL,          -- added | changed | removed | min_order | hours
    details        TEXT NOT NULL,          -- JSON: old and new values
    menu_version   INTEGER,                -- NULL = not a menu change
    base_version   INTEGER,
    undone_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_panel_changes_restaurant ON panel_changes(restaurant_id, id);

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
    pickup            INTEGER NOT NULL DEFAULT 0,  -- 1 = the customer collects it, no address
    delivery_fee      REAL NOT NULL DEFAULT 0,     -- part of total, not of subtotal
    payment           TEXT,             -- cash | card, at the door or on pickup; NULL = not asked (old orders)
    total             REAL NOT NULL,    -- amount to pay, after campaign discounts, with the delivery fee
    subtotal          REAL,             -- menu prices before discounts
    discount_total    REAL NOT NULL DEFAULT 0,
    discounts         TEXT NOT NULL DEFAULT '[]',  -- JSON list of {"campaign", "name", "amount"}
    currency          TEXT NOT NULL,
    customer_lang     TEXT NOT NULL,
    menu_version      INTEGER,
    status            TEXT NOT NULL DEFAULT 'new',  -- new | accepted | rejected | cancelled
    eta_minutes       INTEGER,          -- set by the owner when accepting
    status_updated_at TEXT,             -- ISO-8601, UTC
    owner_wamid       TEXT,             -- Meta id of the owner notification
    owner_notice      TEXT,             -- text | template | text_retry | template_retry | failed
    followup_at       TEXT,             -- when an undecided order needs attention next; NULL = never
    followup_step     INTEGER NOT NULL DEFAULT 0,  -- FOLLOWUP_*: what to do then
    update_kind       TEXT,             -- last thing the owner must hear about this order: changed | cancelled
    update_due        TEXT,             -- when to (re)try telling them; NULL = done
    update_wamid      TEXT,             -- Meta id of that message
    update_notice     TEXT,             -- like owner_notice, for that message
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

-- What each restaurant uses, for billing. Our own count: Meta's billing
-- per phone number stays the source of truth for message fees.
CREATE TABLE IF NOT EXISTS usage_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id),
    created_at     TEXT NOT NULL,
    kind           TEXT NOT NULL,      -- claude | outbound
    detail         TEXT NOT NULL DEFAULT '',   -- model name / text | list | buttons | document | template
    quantity       INTEGER NOT NULL DEFAULT 1,
    tokens_in      INTEGER NOT NULL DEFAULT 0,
    tokens_out     INTEGER NOT NULL DEFAULT 0,
    cache_read     INTEGER NOT NULL DEFAULT 0,  -- prompt-cache hits (billed at 0.1x input)
    cache_write    INTEGER NOT NULL DEFAULT 0   -- prompt-cache writes (billed at 1.25x input)
);

CREATE INDEX IF NOT EXISTS idx_usage_restaurant_time ON usage_events(restaurant_id, created_at);

-- Incoming WhatsApp messages. The webhook stores each message here and
-- answers Meta at once; a worker handles them in order. A row is the dedupe
-- record too (Meta retries a webhook for up to 7 days), so it is kept for
-- INBOX_TTL; the message itself (payload) is erased once handled.
CREATE TABLE IF NOT EXISTS inbox (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    restaurant_id    INTEGER NOT NULL REFERENCES restaurants(id),
    wamid            TEXT NOT NULL,         -- Meta message id
    phone_number_id  TEXT NOT NULL,
    phone            TEXT NOT NULL,         -- customer "+49..."
    payload          TEXT NOT NULL,         -- JSON of the parsed message; '' once handled
    status           TEXT NOT NULL DEFAULT 'pending',   -- pending | working | done | failed
    attempts         INTEGER NOT NULL DEFAULT 0,
    claim            TEXT,                  -- token of the worker run that holds the row
    received_at      TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (restaurant_id, wamid)
);

CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox(status, id);
CREATE INDEX IF NOT EXISTS idx_inbox_updated ON inbox(updated_at, restaurant_id);
"""

# Columns a restaurant row may be created/updated with (admin CLI).
RESTAURANT_FIELDS = (
    "slug", "name", "owner_phone", "owner_lang", "timezone", "currency", "min_order",
    "open_time", "close_time", "pdf_url", "owner_template_name", "owner_template_lang",
    "meta_access_token", "owner_notify", "active", "commission_rate",
    "contact_phone", "pickup_address", "payment_methods",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return _now().isoformat(timespec="seconds")


def bare_number(number: str) -> str:
    """
    '+49 151 123', '49151123' or 'whatsapp:+49151123' -> '+49151123'. Numbers
    are stored in this form. The Cloud API sends numbers without '+', so
    every number goes through here before it is compared or stored.
    """
    digits = re.sub(r"\D", "", (number or "").replace("whatsapp:", ""))
    return "+" + digits if digits else ""


def check_international(number: str) -> str:
    """
    For numbers an admin types: must be international (+49... or 49...), never
    national (0170...) or 00-prefixed, which would silently become wrong ids.
    Returns the stored form.
    """
    raw = re.sub(r"[\s\-/().]", "", (number or "").replace("whatsapp:", ""))
    if not raw or raw.startswith("0") or raw.startswith("+0"):
        raise ValueError(f"use the international format +49..., not {number!r}")
    stored = bare_number(raw)
    if not 8 <= len(stored) <= 16:
        raise ValueError(f"{number!r} is not a phone number")
    return stored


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
        _migrate_v2(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _migrate_legacy(conn) -> None:
    """
    A database from the single-restaurant version (no restaurant_id) is kept,
    not converted in place: orders and items are renamed to legacy_* so the
    admin CLI can copy them into a restaurant (`admin.py import-legacy-orders`).
    Conversations (2 h lifetime) are dropped.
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


def _migrate_v2(conn) -> None:
    """
    Twilio -> Meta Cloud API. Adds the new columns to an existing database;
    the old Twilio columns and tables stay unused (SQLite cannot drop them
    cheaply and nothing reads them).
    """
    def columns(table):
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}

    for name in ("owner_template_name", "owner_template_lang", "meta_access_token",
                 "owner_last_inbound_at"):
        if name not in columns("restaurants"):
            conn.execute(f"ALTER TABLE restaurants ADD COLUMN {name} TEXT")
    if "owner_notify" not in columns("restaurants"):
        conn.execute("ALTER TABLE restaurants ADD COLUMN owner_notify TEXT NOT NULL DEFAULT 'whatsapp'")
    for name in ("cache_read", "cache_write"):
        if name not in columns("usage_events"):
            conn.execute(f"ALTER TABLE usage_events ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    for name in ("owner_wamid", "owner_notice"):
        if name not in columns("orders"):
            conn.execute(f"ALTER TABLE orders ADD COLUMN {name} TEXT")
    # Orders from before these columns keep followup_at NULL: nobody is
    # reminded of an old order when the bot is updated.
    if "followup_at" not in columns("orders"):
        conn.execute("ALTER TABLE orders ADD COLUMN followup_at TEXT")
    if "followup_step" not in columns("orders"):
        conn.execute("ALTER TABLE orders ADD COLUMN followup_step INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_followup ON orders(followup_at) "
                 "WHERE followup_at IS NOT NULL")
    for name in ("update_kind", "update_due", "update_wamid", "update_notice"):
        if name not in columns("orders"):
            conn.execute(f"ALTER TABLE orders ADD COLUMN {name} TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_update_due ON orders(update_due) "
                 "WHERE update_due IS NOT NULL")
    if "pdf_menu_version" not in columns("restaurants"):
        conn.execute("ALTER TABLE restaurants ADD COLUMN pdf_menu_version INTEGER")
        conn.execute("UPDATE restaurants SET pdf_menu_version = "
                     "(SELECT version FROM menus WHERE restaurant_id = restaurants.id AND is_active = 1)")
    if "commission_rate" not in columns("restaurants"):
        conn.execute("ALTER TABLE restaurants ADD COLUMN commission_rate REAL NOT NULL DEFAULT 14")
    for name, kind in (("contact_phone", "TEXT"), ("pickup_address", "TEXT"),
                       ("payment_methods", "TEXT NOT NULL DEFAULT 'cash,card'")):
        if name not in columns("restaurants"):
            conn.execute(f"ALTER TABLE restaurants ADD COLUMN {name} {kind}")
            if name == "payment_methods":
                # Nobody asked these restaurants yet whether they have a card terminal.
                conn.execute("UPDATE restaurants SET payment_methods = 'cash'")
    for name, kind in (("pickup", "INTEGER NOT NULL DEFAULT 0"), ("delivery_fee", "REAL NOT NULL DEFAULT 0"),
                       ("payment", "TEXT")):
        if name not in columns("orders"):
            conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {kind}")
    if "phone_number_id" not in columns("restaurant_senders"):
        conn.execute("ALTER TABLE restaurant_senders ADD COLUMN phone_number_id TEXT")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_senders_phone_number_id "
                 "ON restaurant_senders(phone_number_id) WHERE phone_number_id IS NOT NULL")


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
    fields["owner_phone"] = check_international(fields["owner_phone"])
    if fields.get("contact_phone"):
        fields["contact_phone"] = check_international(fields["contact_phone"])
    opening_hours.check_times(fields.get("open_time"), fields.get("close_time"))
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
        fields["owner_phone"] = check_international(fields["owner_phone"])
    if fields.get("contact_phone"):
        fields["contact_phone"] = check_international(fields["contact_phone"])
    sets = ", ".join(f"{k} = ?" for k in fields)
    with connect() as conn:
        if "open_time" in fields or "close_time" in fields:
            row = conn.execute("SELECT open_time, close_time FROM restaurants WHERE id = ?",
                               (restaurant_id,)).fetchone()
            if row:
                opening_hours.check_times(fields.get("open_time", row["open_time"]),
                                          fields.get("close_time", row["close_time"]))
        conn.execute(f"UPDATE restaurants SET {sets} WHERE id = ?", [*fields.values(), restaurant_id])
        if "owner_phone" in fields:  # gone for good, also if the old number comes back later
            conn.execute("DELETE FROM panel_sessions WHERE restaurant_id = ? AND owner_phone <> ?",
                         (restaurant_id, fields["owner_phone"]))


def set_delivery_zone(restaurant_id: int, postal_code: str, fee: float, min_order: float = None) -> None:
    """Deliver to this postal code for `fee`; `min_order` None = the restaurant's general minimum."""
    delivery.check_zone(postal_code, fee, min_order)
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO delivery_zones (restaurant_id, postal_code, fee, min_order) VALUES (?, ?, ?, ?)
            ON CONFLICT(restaurant_id, postal_code) DO UPDATE SET fee = excluded.fee,
                                                                  min_order = excluded.min_order
            """,
            (restaurant_id, postal_code, fee, min_order))


def remove_delivery_zone(restaurant_id: int, postal_code: str) -> bool:
    with connect() as conn:
        return conn.execute("DELETE FROM delivery_zones WHERE restaurant_id = ? AND postal_code = ?",
                            (restaurant_id, postal_code)).rowcount == 1


def get_delivery_zones(restaurant_id: int) -> dict:
    """{postal code: {"fee", "min_order"}}; empty = the restaurant entered no area."""
    with connect() as conn:
        return {r["postal_code"]: {"fee": r["fee"], "min_order": r["min_order"]} for r in conn.execute(
            "SELECT postal_code, fee, min_order FROM delivery_zones WHERE restaurant_id = ? "
            "ORDER BY postal_code", (restaurant_id,))}


def touch_owner(restaurant_id: int) -> None:
    """The owner just wrote: WhatsApp lets us send them free-form messages for 24 h."""
    with connect() as conn:
        conn.execute("UPDATE restaurants SET owner_last_inbound_at = ? WHERE id = ?",
                     (_stamp(), restaurant_id))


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
                   (SELECT group_concat(sender || ' [' || coalesce(phone_number_id, 'no id') || ']', ', ')
                      FROM restaurant_senders s
                     WHERE s.restaurant_id = r.id AND s.active = 1) AS senders,
                   (SELECT max(version) FROM menus m
                     WHERE m.restaurant_id = r.id AND m.is_active = 1) AS menu_version
            FROM restaurants r ORDER BY r.id
            """
        ).fetchall()
        return [dict(r) for r in rows]


def add_sender(restaurant_id: int, sender: str, phone_number_id: str = None) -> None:
    """
    Route a WhatsApp number to this restaurant. A number (and its Meta
    phone_number_id) belongs to one restaurant only.
    """
    number = check_international(sender)
    phone_number_id = (phone_number_id or "").strip() or None
    with connect() as conn:
        row = conn.execute("SELECT restaurant_id FROM restaurant_senders WHERE sender = ?",
                           (number,)).fetchone()
        if row and row["restaurant_id"] != restaurant_id:
            raise ValueError(f"{number} already belongs to restaurant {row['restaurant_id']}")
        if phone_number_id:
            other = conn.execute(
                "SELECT restaurant_id, sender FROM restaurant_senders WHERE phone_number_id = ?",
                (phone_number_id,)).fetchone()
            if other and other["sender"] != number:
                raise ValueError(f"phone_number_id {phone_number_id} already belongs to "
                                 f"{other['sender']} (restaurant {other['restaurant_id']})")
        conn.execute(
            """
            INSERT INTO restaurant_senders (sender, restaurant_id, phone_number_id, active, created_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(sender) DO UPDATE SET active = 1,
                phone_number_id = coalesce(excluded.phone_number_id, phone_number_id)
            """,
            (number, restaurant_id, phone_number_id, _stamp()),
        )


def deactivate_sender(sender: str) -> bool:
    with connect() as conn:
        cur = conn.execute("UPDATE restaurant_senders SET active = 0 WHERE sender = ?",
                           (bare_number(sender),))
        return cur.rowcount == 1


def restaurant_for_phone_number_id(phone_number_id: str):
    """
    The restaurant row behind an active Meta phone_number_id, plus that
    number as "sender", else None. Paused restaurants (active = 0) are
    returned too: their owner can still decide open orders.
    """
    if not phone_number_id:
        return None
    with connect() as conn:
        row = conn.execute(
            """
            SELECT r.*, s.sender AS sender, s.phone_number_id AS phone_number_id
            FROM restaurant_senders s JOIN restaurants r ON r.id = s.restaurant_id
            WHERE s.phone_number_id = ? AND s.active = 1
            """,
            (str(phone_number_id),),
        ).fetchone()
        return dict(row) if row else None


def restaurant_row_for_sending(restaurant_id: int):
    """
    Like restaurant_for_phone_number_id, but starting from the restaurant: for
    messages the bot sends on its own (follow-ups). None without an active number.
    """
    sender = primary_sender(restaurant_id)
    return restaurant_for_phone_number_id(sender[1]) if sender else None


def primary_sender(restaurant_id: int):
    """(sender, phone_number_id) of the restaurant's first active Cloud API number, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT sender, phone_number_id FROM restaurant_senders WHERE restaurant_id = ? "
            "AND active = 1 AND phone_number_id IS NOT NULL ORDER BY created_at, sender LIMIT 1",
            (restaurant_id,),
        ).fetchone()
        return (row["sender"], row["phone_number_id"]) if row else None


# ---------------------------------------------------------------------------
# Opening hours per weekday, closed days, pauses (rules: opening_hours.py)
# ---------------------------------------------------------------------------

def set_opening_hours(restaurant_id: int, weekday: int, open_time: str = None,
                      close_time: str = None) -> None:
    """Own hours for one weekday (0 = Monday); without times the restaurant is closed on it."""
    opening_hours.check_times(open_time, close_time)
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO opening_hours (restaurant_id, weekday, open_time, close_time) VALUES (?, ?, ?, ?)
            ON CONFLICT(restaurant_id, weekday) DO UPDATE SET open_time = excluded.open_time,
                                                              close_time = excluded.close_time
            """,
            (restaurant_id, weekday, open_time, close_time))


def clear_opening_hours(restaurant_id: int, weekday: int) -> None:
    """Back to the restaurant's general hours on this weekday."""
    with connect() as conn:
        conn.execute("DELETE FROM opening_hours WHERE restaurant_id = ? AND weekday = ?",
                     (restaurant_id, weekday))


def get_opening_hours(restaurant_id: int) -> dict:
    """{weekday: (open, close)} of the weekdays with their own hours; (None, None) = closed."""
    with connect() as conn:
        return {r["weekday"]: (r["open_time"], r["close_time"]) for r in conn.execute(
            "SELECT weekday, open_time, close_time FROM opening_hours WHERE restaurant_id = ? "
            "ORDER BY weekday", (restaurant_id,))}


def add_closed_days(restaurant_id: int, first_day: date, last_day: date) -> int:
    """Close on these local days, both included. Returns the closure's id (the old one if it exists already)."""
    if isinstance(first_day, datetime) or isinstance(last_day, datetime):
        raise ValueError("closed days are dates, not times")
    if last_day < first_day:
        raise ValueError("the last closed day is before the first")
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # tapped twice: one row, so removing it opens the day
        row = conn.execute("SELECT id FROM closures WHERE restaurant_id = ? AND first_day = ? AND last_day = ?",
                           (restaurant_id, first_day.isoformat(), last_day.isoformat())).fetchone()
        if row:
            return row["id"]
        return conn.execute(
            "INSERT INTO closures (restaurant_id, first_day, last_day, created_at) VALUES (?, ?, ?, ?)",
            (restaurant_id, first_day.isoformat(), last_day.isoformat(), _stamp())).lastrowid


def add_pause(restaurant_id: int, duration: timedelta) -> int:
    """Take no orders from now on for `duration`. Returns the closure's id."""
    if not timedelta(0) < duration <= opening_hours.MAX_PAUSE:
        raise ValueError("a pause lasts between 1 minute and 24 hours; use closed days for longer")
    now = _now()
    with connect() as conn:
        return conn.execute(
            "INSERT INTO closures (restaurant_id, starts_at, ends_at, created_at) VALUES (?, ?, ?, ?)",
            (restaurant_id, now.isoformat(timespec="seconds"),
             (now + duration).isoformat(timespec="seconds"), _stamp())).lastrowid


def extend_pause(restaurant_id: int, duration: timedelta) -> int:
    """
    Pause until at least `duration` from now, as one closure: tapping twice
    leaves one to remove, and a longer pause is not cut short. Returns its id.
    """
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = _now()  # after waiting for another tap
        start, end = (t.isoformat(timespec="seconds") for t in (now, now + duration))
        end = conn.execute("SELECT max(?, coalesce(max(ends_at), '')) FROM closures "
                           "WHERE restaurant_id = ? AND starts_at IS NOT NULL AND ends_at > ?",
                           (end, restaurant_id, start)).fetchone()[0]
        conn.execute("DELETE FROM closures WHERE restaurant_id = ? AND starts_at IS NOT NULL", (restaurant_id,))
        return conn.execute(
            "INSERT INTO closures (restaurant_id, starts_at, ends_at, created_at) VALUES (?, ?, ?, ?)",
            (restaurant_id, start, end, start)).lastrowid


def list_closures(restaurant_id: int) -> list:
    """All closures of this restaurant, past ones too, oldest first."""
    with connect() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, first_day, last_day, starts_at, ends_at FROM closures WHERE restaurant_id = ? "
            "ORDER BY coalesce(first_day, starts_at), id", (restaurant_id,))]


def remove_closure(restaurant_id: int, closure_id: int):
    """Returns the removed row, or None if there was none."""
    with connect() as conn:
        row = conn.execute("DELETE FROM closures WHERE restaurant_id = ? AND id = ? "
                           "RETURNING id, first_day, last_day, starts_at, ends_at",
                           (restaurant_id, closure_id)).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Panel login and sessions. The two lookups by key resolve the restaurant,
# like restaurant_for_phone_number_id does for a message.
# ---------------------------------------------------------------------------

_PANEL_KEY = ("FROM panel_sessions AS p JOIN restaurants AS r ON r.id = p.restaurant_id "
              "WHERE p.key_hash = ? AND p.kind = ? AND p.expires_at > ? AND p.owner_phone = r.owner_phone")


def create_panel_login(restaurant_id: int, key_hash: str, lifetime: timedelta, owner_phone: str) -> None:
    """
    Store a login link for the number that asked for it (dead if the owner's
    number was changed meanwhile). It replaces an older unused one.
    """
    now = _now()
    with connect() as conn:
        conn.execute("DELETE FROM panel_sessions WHERE restaurant_id = ? AND kind = 'login'", (restaurant_id,))
        conn.execute(
            "INSERT INTO panel_sessions (key_hash, restaurant_id, kind, owner_phone, created_at, expires_at) "
            "SELECT ?, id, 'login', owner_phone, ?, ? FROM restaurants WHERE id = ? AND owner_phone = ?",
            (key_hash, _stamp(), (now + lifetime).isoformat(timespec="seconds"), restaurant_id, owner_phone))


def panel_login(key_hash: str):
    """The id of the restaurant this link still logs in to, or None. Looking does not use it up."""
    return _panel_restaurant(key_hash, "login")


def redeem_panel_login(key_hash: str, session_hash: str, lifetime: timedelta):
    """Turn a login link into a session, once. Returns the restaurant's id, or None."""
    now = _now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # two taps at the same moment: one session
        row = conn.execute(f"SELECT p.restaurant_id, p.owner_phone {_PANEL_KEY}",
                           (key_hash, "login", _stamp())).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM panel_sessions WHERE key_hash = ?", (key_hash,))
        conn.execute(
            "INSERT INTO panel_sessions (key_hash, restaurant_id, kind, owner_phone, created_at, expires_at) "
            "VALUES (?, ?, 'session', ?, ?, ?)",
            (session_hash, row["restaurant_id"], row["owner_phone"], _stamp(),
             (now + lifetime).isoformat(timespec="seconds")))
        return row["restaurant_id"]


def panel_session(key_hash: str):
    """The id of the restaurant this session belongs to, or None."""
    return _panel_restaurant(key_hash, "session")


def _panel_restaurant(key_hash: str, kind: str):
    with connect() as conn:
        row = conn.execute(f"SELECT p.restaurant_id {_PANEL_KEY}", (key_hash, kind, _stamp())).fetchone()
        return row["restaurant_id"] if row else None


def purge_panel_sessions() -> None:
    """Forget expired links and sessions, with the owner's number in them (the worker calls this regularly)."""
    with connect() as conn:
        conn.execute("DELETE FROM panel_sessions WHERE expires_at <= ?", (_stamp(),))


def end_panel_sessions(restaurant_id: int, key_hash: str = None) -> None:
    """Log out one session, or (without key_hash) all of them and an open login link."""
    with connect() as conn:
        conn.execute("DELETE FROM panel_sessions WHERE restaurant_id = ?"
                     + (" AND key_hash = ?" if key_hash else ""),
                     (restaurant_id, key_hash) if key_hash else (restaurant_id,))


# ---------------------------------------------------------------------------
# Menus
# ---------------------------------------------------------------------------

def save_menu(restaurant_id: int, menu: dict) -> int:
    """
    Store a new menu version and make it the active one. Returns the version.
    "Sold out" marks only stay for products that were on the menu before: a
    file may give the number of a removed product to a new one.
    """
    ids = {int(item["id"]) for item in menu["items"]}
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = conn.execute("SELECT json FROM menus WHERE restaurant_id = ? AND is_active = 1",
                              (restaurant_id,)).fetchone()
        kept = ids & {int(i["id"]) for i in json.loads(before["json"])["items"]} if before else set()
        version = _add_menu_version(conn, restaurant_id, menu)
        conn.execute("DELETE FROM unavailable_items WHERE restaurant_id = ? "
                     "AND menu_item_id NOT IN (SELECT value FROM json_each(?))", (restaurant_id, json.dumps(list(kept))))
        return version


def _add_menu_version(conn, restaurant_id: int, menu: dict) -> int:
    version = conn.execute("SELECT coalesce(max(version), 0) + 1 FROM menus WHERE restaurant_id = ?",
                           (restaurant_id,)).fetchone()[0]
    conn.execute("UPDATE menus SET is_active = 0 WHERE restaurant_id = ?", (restaurant_id,))
    conn.execute("INSERT INTO menus (restaurant_id, version, json, is_active, imported_at) VALUES (?, ?, ?, 1, ?)",
                 (restaurant_id, version, json.dumps(menu, ensure_ascii=False), _stamp()))
    # The first menu is the one the PDF was made for.
    conn.execute("UPDATE restaurants SET pdf_menu_version = ? WHERE id = ? AND pdf_menu_version IS NULL",
                 (version, restaurant_id))
    return version


def change_menu(restaurant_id: int, change):
    """
    One change by the owner: a new menu version and its line in panel_changes.
    `change(menu, new_id)` returns (menu, kind, details), or None for "nothing
    to do"; what it raises stops the change. Returns the id of the change, or
    None. "Sold out" marks stay, for undo: `new_id` is a product id that no
    version and no order ever had.
    """
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # two phones: the second change starts from the first one
        base = conn.execute("SELECT version, json FROM menus WHERE restaurant_id = ? AND is_active = 1",
                            (restaurant_id,)).fetchone()
        used = conn.execute(
            """
            SELECT max(coalesce((SELECT max(CAST(json_extract(i.value, '$.id') AS INTEGER))
                                 FROM menus AS m, json_each(m.json, '$.items') AS i WHERE m.restaurant_id = ?), 0),
                       coalesce((SELECT max(i.menu_item_id) FROM order_items AS i JOIN orders AS o
                                 ON o.id = i.order_id WHERE o.restaurant_id = ?), 0))
            """, (restaurant_id, restaurant_id)).fetchone()[0]
        currency = conn.execute("SELECT currency FROM restaurants WHERE id = ?", (restaurant_id,)).fetchone()[0]
        # The setting counts, whatever the file said: the change is described in this currency.
        result = change({**json.loads(base["json"]), "currency": currency}, used + 1)
        if result is None:
            return None
        menu, kind, details = result
        version = _add_menu_version(conn, restaurant_id, menu)
        return _log_change(conn, restaurant_id, kind, details, version, base["version"])


def _log_change(conn, restaurant_id: int, kind: str, details: dict, menu_version=None, base_version=None) -> int:
    return conn.execute(
        "INSERT INTO panel_changes (restaurant_id, created_at, kind, details, menu_version, base_version) "
        "VALUES (?, ?, ?, ?, ?, ?)", (restaurant_id, _stamp(), kind, json.dumps(details, ensure_ascii=False),
                                      menu_version, base_version)).lastrowid


def log_panel_change(restaurant_id: int, kind: str, details: dict) -> int:
    """A change of a setting (not of the menu): only listed, it cannot be undone with a button."""
    with connect() as conn:
        return _log_change(conn, restaurant_id, kind, details)


def list_panel_changes(restaurant_id: int, limit: int = 50) -> list:
    """The latest changes, newest first, and always the "undoable" one: the menu is as that change left it."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT c.id, c.created_at, c.kind, c.details, c.undone_at, c.base_version,
                   c.undone_at IS NULL AND m.version IS NOT NULL AS undoable
            FROM panel_changes AS c LEFT JOIN menus AS m ON m.restaurant_id = c.restaurant_id
                 AND m.version = c.menu_version AND m.is_active = 1
            WHERE c.restaurant_id = ? AND (c.undone_at IS NULL AND m.version IS NOT NULL OR c.id IN
                  (SELECT id FROM panel_changes WHERE restaurant_id = ? ORDER BY id DESC LIMIT ?))
            ORDER BY c.id DESC
            """, (restaurant_id, restaurant_id, limit)).fetchall()
        return [{**dict(r), "details": json.loads(r["details"]), "undoable": bool(r["undoable"])} for r in rows]


def undo_menu_change(restaurant_id: int, change_id: int) -> bool:
    """Make the version before this change active again. Only while the menu is as the change left it."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT c.base_version FROM panel_changes AS c JOIN menus AS m ON m.restaurant_id = c.restaurant_id "
            "AND m.version = c.menu_version AND m.is_active = 1 "
            "WHERE c.restaurant_id = ? AND c.id = ? AND c.undone_at IS NULL", (restaurant_id, change_id)).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE menus SET is_active = (version = ?) WHERE restaurant_id = ?",
                     (row["base_version"], restaurant_id))
        conn.execute("UPDATE panel_changes SET undone_at = ? WHERE id = ?", (_stamp(), change_id))
        return True


def menu_edited_in_panel(restaurant_id: int) -> bool:
    """Does the active menu hold changes of the owner that no menu file has?"""
    with connect() as conn:
        return conn.execute(
            "SELECT 1 FROM panel_changes AS c JOIN menus AS m ON m.restaurant_id = c.restaurant_id "
            "AND m.version = c.menu_version AND m.is_active = 1 WHERE c.restaurant_id = ?",
            (restaurant_id,)).fetchone() is not None


def set_pdf_version(restaurant_id: int, version: int) -> None:
    """The menu PDF shows this version: send it while the menu says the same (tenants.pdf_is_stale)."""
    with connect() as conn:
        conn.execute("UPDATE restaurants SET pdf_menu_version = ? WHERE id = ?", (version, restaurant_id))


def get_active_menu(restaurant_id: int):
    """(version, menu dict) of the active menu, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT version, json FROM menus WHERE restaurant_id = ? AND is_active = 1",
            (restaurant_id,),
        ).fetchone()
        return (row["version"], json.loads(row["json"])) if row else None


def get_menu(restaurant_id: int, version: int):
    """One stored version of the menu, or None."""
    with connect() as conn:
        row = conn.execute("SELECT json FROM menus WHERE restaurant_id = ? AND version = ?",
                           (restaurant_id, version)).fetchone()
        return json.loads(row["json"]) if row else None


def set_unavailable(restaurant_id: int, menu_item_id: int, until: datetime = None) -> None:
    """The product ran out: until this moment (aware), or until set_available()."""
    until = until.astimezone(timezone.utc).isoformat(timespec="seconds") if until else None
    with connect() as conn:
        conn.execute("INSERT INTO unavailable_items (restaurant_id, menu_item_id, until) VALUES (?, ?, ?) "
                     "ON CONFLICT(restaurant_id, menu_item_id) DO UPDATE SET until = excluded.until",
                     (restaurant_id, menu_item_id, until))


def set_available(restaurant_id: int, menu_item_id: int) -> bool:
    """Sell it again. False if it was not marked."""
    with connect() as conn:
        return conn.execute("DELETE FROM unavailable_items WHERE restaurant_id = ? AND menu_item_id = ?",
                            (restaurant_id, menu_item_id)).rowcount == 1


def get_unavailable(restaurant_id: int) -> dict:
    """{menu_item_id: until (UTC) or None} of the products that are sold out now."""
    with connect() as conn:
        return {r["menu_item_id"]: datetime.fromisoformat(r["until"]) if r["until"] else None
                for r in conn.execute(
                    "SELECT menu_item_id, until FROM unavailable_items WHERE restaurant_id = ? "
                    "AND (until IS NULL OR until > ?)", (restaurant_id, _stamp()))}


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
               subtotal: float = None, discounts: list = None, menu_version: int = None,
               close_conversation: bool = False, pickup: bool = False, delivery_fee: float = 0,
               payment: str = None):
    """
    Store a validated order and its items in one transaction. Returns the
    restaurant's order number (#1, #2, ...).
    `items` elements: {"menu_item_id", "name", "quantity", "unit_price"}.
    `total` is what the customer pays; `discounts` are the campaign lines and
    `delivery_fee` the fee behind the difference to `subtotal` (defaults: none).

    With `close_conversation` the customer's conversation is deleted in the
    same transaction: either the order exists and the cart is gone, or (error,
    crash) the cart is still there and the message can be tried again. If the
    conversation is already gone, another request confirmed it: nothing is
    saved and None is returned, so a double "ja" never creates two orders.

    The order starts with a follow-up due shortly (see claim_followup), so a
    crash before the owner is told is noticed.
    """
    discounts = discounts or []
    discount_total = round(sum(d["amount"] for d in discounts), 2)
    if subtotal is None:
        subtotal = total + discount_total - delivery_fee
    with connect() as conn:
        # The first statement is a write, so the transaction takes the write
        # lock right here: two concurrent orders can never get the same number.
        if close_conversation and conn.execute(
                "DELETE FROM conversations WHERE restaurant_id = ? AND phone = ?",
                (restaurant_id, phone)).rowcount != 1:
            return None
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
                                currency, customer_lang, menu_version, followup_at, followup_step,
                                pickup, delivery_fee, payment)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (restaurant_id, order_no, _stamp(), phone, delivery_address or "",
             customer_note or "", round(total, 2), round(subtotal, 2), discount_total,
             json.dumps(discounts, ensure_ascii=False), currency, customer_lang, menu_version,
             (_now() + FOLLOWUP_LEASE).isoformat(timespec="seconds"), FOLLOWUP_TELL_OWNER,
             int(pickup), round(delivery_fee, 2), payment or None),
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
ORDER_CANCELLED = "cancelled"  # by the customer, before the owner decided
ORDER_ARCHIVED = "archived"   # imported from the single-restaurant version, never pending


def set_owner_notice(restaurant_id: int, order_no: int, notice: str, wamid: str = None) -> None:
    """Record how the owner was told about an order (template | text | failed)."""
    with connect() as conn:
        conn.execute("UPDATE orders SET owner_notice = ?, owner_wamid = coalesce(?, owner_wamid) "
                     "WHERE restaurant_id = ? AND order_no = ?",
                     (notice, wamid, restaurant_id, order_no))


def order_for_owner_wamid(restaurant_id: int, wamid: str):
    """The order whose owner notification had this Meta message id, or None."""
    with connect() as conn:
        row = conn.execute("SELECT order_no FROM orders WHERE restaurant_id = ? AND owner_wamid = ?",
                           (restaurant_id, wamid)).fetchone()
    return get_order(restaurant_id, row["order_no"]) if row else None


def set_order_status(restaurant_id: int, order_no: int, status: str, eta_minutes: int = None) -> bool:
    """
    Move a still-new order to accepted/rejected/cancelled. Returns False if the order does
    not exist at this restaurant or was already decided, so a double reply from
    the owner can never notify the customer twice. A cancellation records in
    the same step that the owner still has to hear about it (claim_owner_update).
    """
    if status not in (ORDER_ACCEPTED, ORDER_REJECTED, ORDER_CANCELLED):
        raise ValueError(f"Unknown order status: {status}")
    with connect() as conn:
        cur = conn.execute(
            """
            UPDATE orders SET status = ?, eta_minutes = ?, status_updated_at = ?, followup_at = NULL
            WHERE restaurant_id = ? AND order_no = ? AND status = ?
            """,
            (status, eta_minutes, _stamp(), restaurant_id, order_no, ORDER_NEW),
        )
        if cur.rowcount == 1 and status == ORDER_CANCELLED:
            _owner_update_due(conn, restaurant_id, order_no, UPDATE_CANCELLED)
        return cur.rowcount == 1


UPDATE_CHANGED = "changed"
UPDATE_CANCELLED = "cancelled"


def _owner_update_due(conn, restaurant_id: int, order_no: int, kind: str) -> None:
    conn.execute("UPDATE orders SET update_kind = ?, update_due = ?, update_wamid = NULL, update_notice = NULL "
                 "WHERE restaurant_id = ? AND order_no = ?",
                 (kind, (_now() + FOLLOWUP_LEASE).isoformat(timespec="seconds"), restaurant_id, order_no))


def amend_order(restaurant_id: int, order_no: int, customer_note: str, delivery_address: str,
                payment: str = None) -> bool:
    """
    Change note, address and payment method (None = as it was) of an order already sent, and record that the
    owner has to hear about it. False if it was rejected or cancelled meanwhile.
    """
    with connect() as conn:
        cur = conn.execute(
            "UPDATE orders SET customer_note = ?, delivery_address = ?, payment = coalesce(?, payment) "
            "WHERE restaurant_id = ? AND order_no = ? AND status IN (?, ?)",
            (customer_note, delivery_address, payment, restaurant_id, order_no, ORDER_NEW, ORDER_ACCEPTED))
        if cur.rowcount != 1:
            return False
        _owner_update_due(conn, restaurant_id, order_no, UPDATE_CHANGED)
        return True


def claim_owner_update():
    """
    An order whose change or cancellation the owner has not been told (the
    process died before), as (restaurant_id, order_no), or None. Leased like
    claim_followup.
    """
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, restaurant_id, order_no FROM orders WHERE update_due <= ? "
                           "ORDER BY update_due, id LIMIT 1", (_stamp(),)).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE orders SET update_due = ? WHERE id = ?",
                     ((_now() + FOLLOWUP_LEASE).isoformat(timespec="seconds"), row["id"]))
        return row["restaurant_id"], row["order_no"]


def set_update_notice(restaurant_id: int, order_no: int, kind: str, notice: str, wamid: str = None) -> None:
    """Record how the owner was told about a change or cancellation; nothing is due any more."""
    with connect() as conn:
        conn.execute("UPDATE orders SET update_notice = ?, update_wamid = ?, update_due = NULL "
                     "WHERE restaurant_id = ? AND order_no = ? AND update_kind = ?",
                     (notice, wamid, restaurant_id, order_no, kind))


def order_for_update_wamid(restaurant_id: int, wamid: str):
    """The order whose change/cancellation message to the owner had this Meta message id, or None."""
    with connect() as conn:
        row = conn.execute("SELECT order_no FROM orders WHERE restaurant_id = ? AND update_wamid = ?",
                           (restaurant_id, wamid)).fetchone()
    return get_order(restaurant_id, row["order_no"]) if row else None


def pending_order_nos(restaurant_id: int) -> list:
    """Numbers of this restaurant's orders not yet accepted or rejected, oldest first."""
    with connect() as conn:
        return [row["order_no"] for row in conn.execute(
            "SELECT order_no FROM orders WHERE restaurant_id = ? AND status = ? ORDER BY order_no",
            (restaurant_id, ORDER_NEW),
        )]


def accepted_orders(restaurant_id: int, start: datetime, end: datetime) -> tuple:
    """
    (number, sum of the totals without delivery fees) of the accepted orders
    placed from `start` until before `end` (aware).
    """
    first, last = (moment.astimezone(timezone.utc).isoformat(timespec="seconds") for moment in (start, end))
    with connect() as conn:
        return tuple(conn.execute(
            "SELECT count(*), coalesce(sum(total - delivery_fee), 0) FROM orders WHERE restaurant_id = ? AND status = ? "
            "AND created_at >= ? AND created_at < ?", (restaurant_id, ORDER_ACCEPTED, first, last)).fetchone())


def latest_order(restaurant_id: int, phone: str, max_age: timedelta, statuses: tuple = ()):
    """This customer's newest order (in one of `statuses`, if given) within `max_age`, or None."""
    with connect() as conn:
        row = conn.execute(
            "SELECT order_no FROM orders WHERE restaurant_id = ? AND phone = ? AND created_at >= ? "
            + (f"AND status IN ({', '.join('?' * len(statuses))}) " if statuses else "")
            + "ORDER BY order_no DESC LIMIT 1",
            (restaurant_id, phone, (_now() - max_age).isoformat(timespec="seconds"), *statuses)).fetchone()
    return get_order(restaurant_id, row["order_no"]) if row else None


# What an order nobody has decided yet needs when followup_at is reached.
FOLLOWUP_TELL_OWNER = 0      # normally done at once; due only if the process died before
FOLLOWUP_REMIND_OWNER = 1
FOLLOWUP_TELL_CUSTOMER = 2
FOLLOWUP_LEASE = timedelta(minutes=2)  # longer than sending takes


def claim_followup():
    """
    The most overdue undecided order as (restaurant_id, order_no, step), or
    None. Worker queue across all restaurants, like claim_inbound. Claiming
    moves followup_at forward by FOLLOWUP_LEASE: no second worker takes the
    order meanwhile, and if this one dies the step comes up again.
    """
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, restaurant_id, order_no, followup_step FROM orders "
            "WHERE followup_at <= ? AND status = ? ORDER BY followup_at, id LIMIT 1",
            (_stamp(), ORDER_NEW)).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE orders SET followup_at = ? WHERE id = ?",
                     ((_now() + FOLLOWUP_LEASE).isoformat(timespec="seconds"), row["id"]))
        return row["restaurant_id"], row["order_no"], row["followup_step"]


def schedule_followup(restaurant_id: int, order_no: int, step: int = None,
                      delay: timedelta = None) -> None:
    """Set the next step of an undecided order; without `step` there is none."""
    due = None if step is None else (_now() + delay).isoformat(timespec="seconds")
    with connect() as conn:
        conn.execute("UPDATE orders SET followup_at = ?, followup_step = coalesce(?, followup_step) "
                     "WHERE restaurant_id = ? AND order_no = ? AND status = ?",
                     (due, step, restaurant_id, order_no, ORDER_NEW))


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
# Inbox: incoming messages, stored by the webhook, handled by the worker
# ---------------------------------------------------------------------------

INBOX_TTL = timedelta(days=8)          # Meta retries a webhook for up to 7 days
INBOX_STALE = timedelta(minutes=5)     # a "working" row this old was left by a crash
INBOX_PENDING = "pending"
INBOX_WORKING = "working"
INBOX_DONE = "done"
INBOX_FAILED = "failed"


def prune_inbox() -> None:
    """Forget handled messages after INBOX_TTL (the worker calls this regularly)."""
    with connect() as conn:
        conn.execute("DELETE FROM inbox WHERE received_at < ? AND status IN (?, ?)",
                     ((_now() - INBOX_TTL).isoformat(timespec="seconds"), INBOX_DONE, INBOX_FAILED))


def enqueue_inbound(restaurant_id: int, wamid: str, phone_number_id: str, phone: str,
                    payload: dict) -> bool:
    """Store an incoming message. False if this wamid was seen before (retry or replay)."""
    stamp = _stamp()
    with connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO inbox (restaurant_id, wamid, phone_number_id, phone, payload, "
            "status, received_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (restaurant_id, wamid, phone_number_id, bare_number(phone),
             json.dumps(payload, ensure_ascii=False), INBOX_PENDING, stamp, stamp),
        )
        return cur.rowcount == 1


def claim_inbound():
    """
    Take the next pending message whose customer has no message in work, so
    one customer's messages are handled one after the other even with several
    worker processes. Nobody can hold up the others by writing a lot: first comes
    the restaurant with the fewest messages in the last minute, then the customer
    with the fewest waiting, then the oldest message. Returns the row as a dict (payload decoded, "claim"
    token set) or None. This is the worker's queue across all restaurants;
    handling then goes through the row's own restaurant_id.
    """
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE inbox SET status = ?, claim = NULL, updated_at = ? "
                     "WHERE status = ? AND updated_at < ?",
                     (INBOX_PENDING, _stamp(), INBOX_WORKING,
                      (_now() - INBOX_STALE).isoformat(timespec="seconds")))
        row = conn.execute(
            """
            WITH waiting AS (SELECT restaurant_id, phone, min(id) AS id, count(*) AS messages FROM inbox
                             WHERE status = ? GROUP BY restaurant_id, phone),
                 served AS (SELECT restaurant_id, count(*) AS messages FROM inbox
                            WHERE updated_at >= ? AND status != ? GROUP BY restaurant_id)
            SELECT i.* FROM waiting AS q JOIN inbox AS i ON i.id = q.id
                 LEFT JOIN served AS s ON s.restaurant_id = q.restaurant_id
            WHERE NOT EXISTS (SELECT 1 FROM inbox w WHERE w.status = ?
                              AND w.restaurant_id = i.restaurant_id AND w.phone = i.phone)
            ORDER BY coalesce(s.messages, 0), q.messages, i.id LIMIT 1
            """,
            (INBOX_PENDING, (_now() - timedelta(minutes=1)).isoformat(timespec="seconds"), INBOX_PENDING, INBOX_WORKING),
        ).fetchone()
        if row is None:
            return None
        claim = uuid.uuid4().hex
        conn.execute("UPDATE inbox SET status = ?, claim = ?, attempts = attempts + 1, updated_at = ? "
                     "WHERE id = ?", (INBOX_WORKING, claim, _stamp(), row["id"]))
        item = dict(row)
        item["claim"] = claim
        item["attempts"] += 1
        item["payload"] = json.loads(item["payload"])
        return item


def finish_inbound(restaurant_id: int, inbox_id: int, claim: str, ok: bool = True) -> bool:
    """
    Mark a message handled (or failed) and erase its content and number; the
    row stays for dedupe. Only the worker run holding `claim` can do this, so
    a run that lost its row (stale, taken over) changes nothing. Returns True
    if the row was still ours.
    """
    with connect() as conn:
        cur = conn.execute(
            "UPDATE inbox SET status = ?, payload = '', phone = '', claim = NULL, updated_at = ? "
            "WHERE restaurant_id = ? AND id = ? AND claim = ?",
            (INBOX_DONE if ok else INBOX_FAILED, _stamp(), restaurant_id, inbox_id, claim))
        return cur.rowcount == 1


def retry_inbound(restaurant_id: int, inbox_id: int, claim: str) -> bool:
    """Put a message whose handling raised back in the queue. False if it was not ours."""
    with connect() as conn:
        cur = conn.execute(
            "UPDATE inbox SET status = ?, claim = NULL, updated_at = ? "
            "WHERE restaurant_id = ? AND id = ? AND claim = ?",
            (INBOX_PENDING, _stamp(), restaurant_id, inbox_id, claim))
        return cur.rowcount == 1


def inbox_counts(restaurant_id: int) -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT status, count(*) AS n FROM inbox WHERE restaurant_id = ? "
                            "GROUP BY status", (restaurant_id,)).fetchall()
        return {r["status"]: r["n"] for r in rows}


# ---------------------------------------------------------------------------
# Usage (billing)
# ---------------------------------------------------------------------------

USAGE_CLAUDE = "claude"
USAGE_OUTBOUND = "outbound"


def log_usage(restaurant_id: int, kind: str, detail: str = "", quantity: int = 1,
              tokens_in: int = 0, tokens_out: int = 0, cache_read: int = 0,
              cache_write: int = 0) -> None:
    """tokens_in counts uncached input only; cache reads/writes are billed differently."""
    with connect() as conn:
        conn.execute(
            "INSERT INTO usage_events (restaurant_id, created_at, kind, detail, quantity, tokens_in, "
            "tokens_out, cache_read, cache_write) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (restaurant_id, _stamp(), kind, detail or "", quantity, tokens_in or 0, tokens_out or 0,
             cache_read or 0, cache_write or 0),
        )


def usage_summary(restaurant_id: int, start: datetime, end: datetime) -> list:
    """Totals per (kind, detail) between start (inclusive) and end (exclusive), UTC."""
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT kind, detail, sum(quantity) AS quantity, sum(tokens_in) AS tokens_in,
                   sum(tokens_out) AS tokens_out, sum(cache_read) AS cache_read,
                   sum(cache_write) AS cache_write
            FROM usage_events
            WHERE restaurant_id = ? AND created_at >= ? AND created_at < ?
            GROUP BY kind, detail ORDER BY kind, detail
            """,
            (restaurant_id, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
        ).fetchall()
        return [dict(r) for r in rows]
