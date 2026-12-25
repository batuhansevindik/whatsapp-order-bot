"""
Order campaigns (discounts), computed entirely in code.

Rules live in menu.json under "campaigns". Claude never sees or calculates a
discount: a customer cannot talk the price down, because the only input here
is the cart (ids and quantities validated against the menu) and the clock.

Supported rule types (see README, "Campaigns"):

    bundle      {"type": "bundle", "items": [{"id": 7, "qty": 2}, {"id": 6, "qty": 1}], "price": 15.0}
                The listed items together cost `price`. Applied as many times as the
                cart allows; variants don't matter.
    free_item   {"type": "free_item", "min_subtotal": 25.0, "item_ids": [6, 9]}
                From `min_subtotal`, one of these items is free (the cheapest one in the cart).
    percent     {"type": "percent", "percent": 10, "min_subtotal": 0}
                Percentage off what is left after the rules above.

Every rule may also have:
    "name":        {"de": "...", "tr": "...", "en": "..."}  shown as the discount line
    "days":        ["mon", "tue", ...]  weekdays it is valid, in the restaurant's time zone
    "valid_from" / "valid_until": "YYYY-MM-DD" (inclusive)
    "active":      false to switch a rule off without deleting it

Rules are applied in file order. The minimum order value is checked against the
subtotal before discounts.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_TZ = "Europe/Berlin"


def restaurant_now(menu: dict) -> datetime:
    return datetime.now(ZoneInfo(menu.get("timezone") or DEFAULT_TZ))


def _is_active(rule: dict, now: datetime) -> bool:
    if rule.get("active") is False:
        return False
    days = rule.get("days")
    if days and WEEKDAYS[now.weekday()] not in [d.lower()[:3] for d in days]:
        return False
    today = now.date()
    if rule.get("valid_from") and today < date.fromisoformat(rule["valid_from"]):
        return False
    if rule.get("valid_until") and today > date.fromisoformat(rule["valid_until"]):
        return False
    return True


def rule_name(rule: dict, lang: str) -> str:
    name = rule.get("name")
    if isinstance(name, dict):
        return name.get(lang) or name.get("de") or next(iter(name.values()), "")
    return name or {"de": "Rabatt", "tr": "İndirim", "en": "Discount"}.get(lang, "Rabatt")


def _r(amount: float) -> float:
    return round(amount + 1e-9, 2)


def compute(menu: dict, cart: Iterable, lang: str = "de", now: Optional[datetime] = None) -> dict:
    """
    Price a cart. `cart` is a list of objects/dicts with id and qty.
    Returns {"subtotal", "discounts": [{"campaign", "name", "amount"}], "discount_total", "total"}.
    Unknown ids are ignored (the cart is validated before this is called).
    """
    if now is None:
        now = restaurant_now(menu)
    prices = {int(i["id"]): float(i["price"]) for i in menu["items"]}

    remaining: dict = {}  # item id -> units not yet used by a rule
    for line in cart:
        item_id = int(line["id"] if isinstance(line, dict) else line.id)
        qty = int(line["qty"] if isinstance(line, dict) else line.qty)
        if item_id in prices and qty > 0:
            remaining[item_id] = remaining.get(item_id, 0) + qty

    subtotal = _r(sum(prices[i] * q for i, q in remaining.items()))
    discounts = []

    def add(rule, amount):
        amount = _r(min(amount, subtotal - sum(d["amount"] for d in discounts)))
        if amount > 0:
            discounts.append({"campaign": rule.get("id", rule["type"]),
                              "name": rule_name(rule, lang), "amount": amount})

    for rule in menu.get("campaigns") or []:
        if not _is_active(rule, now):
            continue
        kind = rule.get("type")

        if kind == "bundle":
            need = {int(p["id"]): int(p.get("qty", 1)) for p in rule.get("items", [])}
            if not need or any(i not in prices for i in need):
                continue
            times = min(remaining.get(i, 0) // q for i, q in need.items())
            if times <= 0:
                continue
            regular = sum(prices[i] * q for i, q in need.items())
            for i, q in need.items():
                remaining[i] -= q * times
            add(rule, (regular - float(rule["price"])) * times)

        elif kind == "free_item":
            if subtotal < float(rule.get("min_subtotal", 0)):
                continue
            candidates = [int(i) for i in rule.get("item_ids", []) if remaining.get(int(i), 0) > 0]
            if not candidates:
                continue
            cheapest = min(candidates, key=lambda i: prices[i])
            remaining[cheapest] -= 1
            add(rule, prices[cheapest])

        elif kind == "percent":
            if subtotal < float(rule.get("min_subtotal", 0)):
                continue
            base = subtotal - sum(d["amount"] for d in discounts)
            add(rule, base * float(rule["percent"]) / 100)

    discount_total = _r(sum(d["amount"] for d in discounts))
    return {"subtotal": subtotal, "discounts": discounts,
            "discount_total": discount_total, "total": _r(subtotal - discount_total)}


def free_item_hint(menu: dict, cart: Iterable, now: Optional[datetime] = None) -> Optional[dict]:
    """
    The active free_item rule the cart already qualifies for but doesn't use yet
    (no eligible item in the cart), so the drink question can mention it.
    """
    if now is None:
        now = restaurant_now(menu)
    lines = list(cart)
    priced = compute(menu, lines, now=now)
    in_cart = {int(l["id"] if isinstance(l, dict) else l.id) for l in lines}
    for rule in menu.get("campaigns") or []:
        if rule.get("type") == "free_item" and _is_active(rule, now) \
                and priced["subtotal"] >= float(rule.get("min_subtotal", 0)) \
                and not in_cart & {int(i) for i in rule.get("item_ids", [])}:
            return rule
    return None


def regular_price(menu: dict, rule: dict) -> float:
    """What the products of a bundle cost without it."""
    prices = {int(i["id"]): float(i["price"]) for i in menu["items"]}
    return _r(sum(prices.get(int(p["id"]), 0) * int(p.get("qty", 1)) for p in rule.get("items", [])))


def validate_rules(menu: dict) -> list:
    """Return a list of problems in menu["campaigns"] (empty = fine). Run at startup."""
    ids = {int(i["id"]) for i in menu["items"]}
    problems = []
    for n, rule in enumerate(menu.get("campaigns") or []):
        where = f"campaign #{n + 1} ({rule.get('id', '?')})"
        kind = rule.get("type")
        if kind not in ("bundle", "free_item", "percent"):
            problems.append(f"{where}: unknown type {kind!r}")
            continue
        for d in rule.get("days") or []:
            if d.lower()[:3] not in WEEKDAYS:
                problems.append(f"{where}: unknown weekday {d!r}")
        for key in ("valid_from", "valid_until"):
            if rule.get(key):
                try:
                    date.fromisoformat(rule[key])
                except ValueError:
                    problems.append(f"{where}: {key} must be YYYY-MM-DD")
        refs = [p.get("id") for p in rule.get("items", [])] if kind == "bundle" else \
            rule.get("item_ids", []) if kind == "free_item" else []
        for i in refs:
            if int(i) not in ids:
                problems.append(f"{where}: item id {i} is not on the menu")
        if kind == "bundle":
            regular = regular_price(menu, rule)
            # The panel switches a bundle off when it is no longer cheaper; such a menu stays importable.
            too_expensive = rule.get("active") is not False and float(rule.get("price", 0)) >= regular
            if "price" not in rule or float(rule["price"]) <= 0 or too_expensive:
                problems.append(f"{where}: price must be above 0 and below the regular {regular:.2f}")
        if kind == "percent" and not 0 < float(rule.get("percent", 0)) < 100:
            problems.append(f"{where}: percent must be between 0 and 100")
    return problems
