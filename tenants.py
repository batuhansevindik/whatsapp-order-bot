"""
The restaurant (tenant) a webhook request belongs to.

app.py resolves one Restaurant per incoming message from the Meta
phone_number_id it was sent to, and passes it to everything that used to
read a global setting: menu, hours, time zone, currency, owner number and
language, PDF, owner template, Cloud API number and token. There is no fallback to environment variables or to "the first
restaurant": a missing setting fails closed.

`Restaurant.menu` has the same shape as menu.json, so order_flow.py,
campaigns.py and menu_lists.py need no tenant knowledge. The restaurant's
own settings (name, currency, minimum order, time zone, hours) override any
copy of them inside the imported menu document.
"""

from dataclasses import dataclass, field
from typing import Optional
from zoneinfo import ZoneInfo

import allergens
import campaigns
import db
import menu_edit
import opening_hours

# Keys of menu.json that are restaurant settings, not menu content. The admin
# CLI reads them once when a restaurant is created from a menu file.
SETTING_KEYS = ("restaurant", "currency", "minimum_order", "timezone", "working_hours")
# Restaurant settings the order flow reads from the menu dict; never taken from a menu file.
FLOW_KEYS = ("unavailable", "delivery_zones", "pickup_address", "payment_methods", "contact_phone")


@dataclass(frozen=True)
class Restaurant:
    id: int
    slug: str
    name: str
    sender: str                 # "+49..." the customer wrote to
    phone_number_id: str        # Meta Cloud API id of that number (sends go through it)
    owner_phone: str            # "+49..."
    owner_lang: str
    timezone: str
    currency: str
    min_order: float
    open_time: Optional[str]
    close_time: Optional[str]
    pdf_url: Optional[str]
    owner_template_name: Optional[str]
    owner_template_lang: Optional[str]
    meta_access_token: Optional[str] = field(repr=False)   # None = the platform token
    commission_rate: float                                  # percent, see panel_summary.py
    contact_phone: Optional[str]                            # "+49...", customers are told to call it
    owner_notify: str                                       # whatsapp | panel
    owner_last_inbound_at: Optional[str]                    # ISO-8601 UTC
    menu_version: int
    pdf_stale: bool                                         # the menu says something else than its PDF
    active: bool
    menu: dict = field(repr=False, compare=False, hash=False)
    schedule: opening_hours.Schedule = field(repr=False, compare=False, hash=False)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def menu_by_id(self) -> dict:
        return {int(item["id"]): item for item in self.menu["items"]}

    def menu_at(self, version) -> Optional[dict]:
        """An earlier version of the menu, with today's settings; None if there is none."""
        document = db.get_menu(self.id, version)
        if document is None:
            return None
        settings = {k: v for k, v in self.menu.items() if k in SETTING_KEYS + FLOW_KEYS}
        return {**{k: v for k, v in document.items() if k not in SETTING_KEYS + FLOW_KEYS}, **settings,
                "version": version}

    def is_owner(self, phone: str) -> bool:
        return bool(self.owner_phone) and db.bare_number(phone) == self.owner_phone


def build_menu(row: dict, version: int, document: dict) -> dict:
    """The menu dict the order flow sees: menu content + this restaurant's settings."""
    menu = {k: v for k, v in document.items() if k not in SETTING_KEYS}
    menu["restaurant"] = row["name"]
    menu["currency"] = row["currency"]
    menu["minimum_order"] = float(row["min_order"] or 0)
    menu["timezone"] = row["timezone"]
    if row.get("open_time") and row.get("close_time"):
        menu["working_hours"] = {"open": row["open_time"], "close": row["close_time"]}
    menu["version"] = version
    menu["unavailable"] = list(db.get_unavailable(row["id"]))  # ids of sold-out products
    menu["delivery_zones"] = db.get_delivery_zones(row["id"])  # see delivery.py
    menu["pickup_address"] = row.get("pickup_address") or None
    menu["payment_methods"] = (row.get("payment_methods") or "").split(",")
    menu["contact_phone"] = row.get("contact_phone") or None
    return menu


def pdf_is_stale(row: dict, version: int, document: dict) -> bool:
    """Does the menu differ from the version its PDF was made for (see db.set_pdf_version)?"""
    printed = row.get("pdf_menu_version")
    if printed in (None, version):
        return False
    return menu_edit.differs_on_paper(db.get_menu(row["id"], printed) or {"items": []}, document)


def build_schedule(row: dict) -> opening_hours.Schedule:
    """When this restaurant takes orders: general hours, own weekdays, closures."""
    has_hours = row.get("open_time") and row.get("close_time")
    return opening_hours.Schedule(
        ZoneInfo(row["timezone"]),
        default=(row["open_time"], row["close_time"]) if has_hours else None,
        weekly=db.get_opening_hours(row["id"]), closures=db.list_closures(row["id"]))


def from_row(row: dict, sender: str, phone_number_id: str) -> Optional["Restaurant"]:
    """Build the Restaurant for a db row; None if it has no active menu."""
    active = db.get_active_menu(row["id"])
    if active is None:
        return None
    version, document = active
    return Restaurant(
        id=row["id"], slug=row["slug"], name=row["name"], sender=db.bare_number(sender),
        phone_number_id=phone_number_id,
        owner_phone=row["owner_phone"], owner_lang=row["owner_lang"], timezone=row["timezone"],
        currency=row["currency"], min_order=float(row["min_order"] or 0),
        open_time=row.get("open_time"), close_time=row.get("close_time"),
        pdf_url=row.get("pdf_url") or None,
        owner_template_name=row.get("owner_template_name") or None,
        owner_template_lang=row.get("owner_template_lang") or None,
        meta_access_token=row.get("meta_access_token") or None,
        commission_rate=float(row["commission_rate"]),
        contact_phone=row.get("contact_phone") or None,
        owner_notify=row.get("owner_notify") or "whatsapp",
        owner_last_inbound_at=row.get("owner_last_inbound_at") or None,
        menu_version=version, pdf_stale=pdf_is_stale(row, version, document), active=bool(row["active"]),
        menu=build_menu(row, version, document), schedule=build_schedule(row),
    )


def for_phone_number_id(phone_number_id: str) -> Optional[Restaurant]:
    """The restaurant behind the Cloud API number a message was sent to, or None."""
    row = db.restaurant_for_phone_number_id(phone_number_id)
    if row is None:
        return None
    return from_row(row, row["sender"], row["phone_number_id"])


def for_id(restaurant_id: int) -> Optional[Restaurant]:
    """A restaurant with the number it sends from, for messages without an incoming one."""
    row = db.restaurant_row_for_sending(restaurant_id)
    return from_row(row, row["sender"], row["phone_number_id"]) if row else None


def ignored_settings(row: dict, menu: dict) -> list:
    """Setting keys in a menu file that differ from the restaurant's own settings (they are ignored)."""
    current = build_menu(row, 0, {})
    return [k for k in SETTING_KEYS if k in menu and menu[k] != current.get(k)]


def validate_menu(menu: dict) -> list:
    """Problems that stop a menu import (empty list = fine)."""
    problems = []
    items = menu.get("items")
    if not isinstance(items, list) or not items:
        return ["menu has no items"]
    ids = set()
    for item in items:
        try:
            item_id = int(item["id"])
            price = float(item["price"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"item without valid id/price: {item!r}"[:120])
            continue
        if item_id in ids:
            problems.append(f"duplicate item id {item_id}")
        ids.add(item_id)
        if price < 0:
            problems.append(f"negative price for item {item_id}")
        if not item.get("name"):
            problems.append(f"item {item_id} has no name")
        if not item.get("category"):
            problems.append(f"item {item_id} has no category")
        problems.extend(f"item {item_id}: {p}" for p in allergens.problems(item))
    problems.extend(campaigns.validate_rules(menu))
    return problems
