"""
The restaurant (tenant) a webhook request belongs to.

app.py resolves one Restaurant per request from the Twilio `To` number and
passes it to everything that used to read a global setting: menu, hours,
time zone, currency, owner number and language, PDF, template SID, Twilio
credentials. There is no fallback to environment variables or to "the first
restaurant": a missing setting fails closed.

`Restaurant.menu` has the same shape as menu.json, so order_flow.py,
campaigns.py and menu_lists.py need no tenant knowledge. The restaurant's
own settings (name, currency, minimum order, time zone, hours) override any
copy of them inside the imported menu document.
"""

from dataclasses import dataclass, field
from typing import Optional
from zoneinfo import ZoneInfo

import campaigns
import db

# Keys of menu.json that are restaurant settings, not menu content. The admin
# CLI reads them once when a restaurant is created from a menu file.
SETTING_KEYS = ("restaurant", "currency", "minimum_order", "timezone", "working_hours")


@dataclass(frozen=True)
class Restaurant:
    id: int
    slug: str
    name: str
    sender: str                 # "+49..." the customer wrote to (Twilio To)
    owner_phone: str            # "+49..."
    owner_lang: str
    timezone: str
    currency: str
    min_order: float
    open_time: Optional[str]
    close_time: Optional[str]
    pdf_url: Optional[str]
    owner_template_sid: Optional[str]
    twilio_account_sid: Optional[str]
    twilio_auth_token: Optional[str] = field(repr=False)
    menu_version: int
    active: bool
    menu: dict = field(repr=False, compare=False, hash=False)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def whatsapp_sender(self) -> str:
        return f"whatsapp:{self.sender}"

    @property
    def menu_by_id(self) -> dict:
        return {int(item["id"]): item for item in self.menu["items"]}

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
    return menu


def from_row(row: dict, sender: str) -> Optional["Restaurant"]:
    """Build the Restaurant for a db row; None if it has no active menu."""
    active = db.get_active_menu(row["id"])
    if active is None:
        return None
    version, document = active
    return Restaurant(
        id=row["id"], slug=row["slug"], name=row["name"], sender=db.bare_number(sender),
        owner_phone=row["owner_phone"], owner_lang=row["owner_lang"], timezone=row["timezone"],
        currency=row["currency"], min_order=float(row["min_order"] or 0),
        open_time=row.get("open_time"), close_time=row.get("close_time"),
        pdf_url=row.get("pdf_url") or None, owner_template_sid=row.get("owner_template_sid") or None,
        twilio_account_sid=row.get("twilio_account_sid") or None,
        twilio_auth_token=row.get("twilio_auth_token") or None,
        menu_version=version, active=bool(row["active"]),
        menu=build_menu(row, version, document),
    )


def for_sender(to_number: str) -> Optional[Restaurant]:
    """The restaurant behind the WhatsApp number a message was sent to, or None."""
    row = db.restaurant_for_sender(to_number)
    if row is None:
        return None
    return from_row(row, to_number)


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
    problems.extend(campaigns.validate_rules(menu))
    return problems
