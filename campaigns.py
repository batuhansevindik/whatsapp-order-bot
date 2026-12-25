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
    "name":        {"de": "...", "tr": "...", "en": "..."}  shown as the discount line;
                   without it the name is written from the rule (rule_name)
    "days":        ["mon", "tue", ...]  weekdays it is valid, in the restaurant's time zone
    "valid_from" / "valid_until": "YYYY-MM-DD" (inclusive)
    "active":      false to switch a rule off without deleting it

Each unit counts for one bundle or free item only. If rules compete for a product,
the customer gets the cheapest combination; percentages come last. The order of the
rules does not matter. The minimum order value is checked against the subtotal
before discounts.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from amounts import money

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


def weekdays(rule: dict) -> list:
    """The weekdays a rule is limited to (0 = Monday); [] = every day."""
    days = sorted({WEEKDAYS.index(d.lower()[:3]) for d in rule.get("days") or []})
    return days if len(days) < 7 else []


def rule_name(rule: dict, lang: str, menu: dict) -> str:
    """The name from the menu file, else one written from the rule, so it is always true."""
    name = rule.get("name")
    if isinstance(name, dict):
        name = name.get(lang) or name.get("de") or next(iter(name.values()), "")
    return name or _written_name(rule, lang if lang in _WRITTEN else "de", menu)


_WRITTEN = {
    "de": {"bundle": "{items} für {price}", "free_item": "Ab {minimum} gratis: {items}", "or": " oder ",
           "more": "{count} weitere", "percent": "{percent} % Rabatt", "minimum": " ab {minimum}"},
    "tr": {"bundle": "{items}, birlikte {price}", "free_item": "{minimum} ve üzeri bedava: {items}", "or": " veya ",
           "more": "{count} ürün daha", "percent": "%{percent} indirim", "minimum": ", {minimum} ve üzeri"},
    "en": {"bundle": "{items} for {price}", "free_item": "Free from {minimum}: {items}", "or": " or ",
           "more": "{count} more", "percent": "{percent}% off", "minimum": " from {minimum}"},
}
MAX_RULES = 50
NAMED_FREE_ITEMS = 3  # more would make every summary long


def _written_name(rule: dict, lang: str, menu: dict) -> str:
    words, products = _WRITTEN[lang], {int(i["id"]): i["name"] for i in menu["items"]}
    minimum = money(menu, float(rule.get("min_subtotal") or 0), lang)
    if rule["type"] == "bundle":
        parts = [(qty, products.get(i, "?")) for i, qty in bundle_units(rule).items()]
        return words["bundle"].format(items=" + ".join(f"{qty} {name}" for qty, name in parts),
                                      price=money(menu, float(rule["price"]), lang))
    if rule["type"] == "free_item":
        named = [products.get(int(i), "?") for i in rule.get("item_ids", [])]
        if len(named) > NAMED_FREE_ITEMS + 1:
            named = named[:NAMED_FREE_ITEMS] + [words["more"].format(count=len(named) - NAMED_FREE_ITEMS)]
        return words["free_item"].format(minimum=minimum, items=words["or"].join(named))
    percent = f"{float(rule['percent']):g}".replace(".", "," if lang != "en" else ".")
    return words["percent"].format(percent=percent) \
        + (words["minimum"].format(minimum=minimum) if rule.get("min_subtotal") else "")


def bundle_units(rule: dict) -> dict:
    """{item id: quantity} of a bundle."""
    units = {}
    for part in rule.get("items") or []:
        units[int(part["id"])] = units.get(int(part["id"]), 0) + int(part.get("qty", 1))
    return units


def _r(amount: float) -> float:
    return round(amount + 1e-9, 2)


def names_product(rule: dict, product: str) -> bool:
    """Does the own name of a campaign ("Free Ayran") mention this product?"""
    name = rule.get("name") or ""
    words = re.compile(rf"(?<!\w){re.escape(product.strip())}(?!\w)", re.IGNORECASE)
    return any(words.search(str(n)) for n in (name.values() if isinstance(name, dict) else [name]))


MAX_STEPS = 3000  # of the search below; a few milliseconds


def _best_combination(rules: list, units: dict, prices: dict) -> dict:
    """
    {number of the rule: amount} of the bundles and free items that save the most.
    `units`: {item id: quantity} in the cart. The rules are tried in an order of
    their own, so the result is the same in whatever order they were added. With very
    many overlapping rules the search stops at the best combination found so far.
    """
    tried = []  # (number, {item id: quantity} or None, what one use saves, item ids of a free item)
    for number, rule in enumerate(rules):
        if rule.get("type") == "bundle":
            need = bundle_units(rule)
            if need and all(units.get(i, 0) >= qty > 0 for i, qty in need.items()):
                saves = sum(prices[i] * qty for i, qty in need.items()) - float(rule["price"])
                if saves > 0:
                    tried.append((number, need, saves, []))
        elif rule.get("type") == "free_item":
            ids = sorted({int(i) for i in rule.get("item_ids") or []} & units.keys(), key=lambda i: (prices[i], i))
            if ids:
                tried.append((number, None, prices[ids[-1]], ids))
    # Free items last, those with the fewest choices first.
    tried.sort(key=lambda t: (t[1] is None, len(t[3]), -t[2], sorted((t[1] or {}).items()), t[3]))
    best, seen, steps = (0.0, {}), {}, 0

    def times_left(need: dict, left: dict) -> int:
        return min(left[i] // qty for i, qty in need.items())

    def search(n: int, left: dict, saved: float, used: dict) -> None:
        nonlocal best, steps
        steps += 1
        if saved > best[0] + 1e-6:
            best = (saved, used)
        if n == len(tried) or steps > MAX_STEPS:
            return
        most = sum(saves * times_left(need, left) if need else saves for _, need, saves, _ in tried[n:])
        state = (n, tuple(left.values()))
        if saved + most <= best[0] + 1e-6 or saved <= seen.get(state, -1):
            return
        seen[state] = saved
        number, need, saves, ids = tried[n]
        if need:
            for times in range(times_left(need, left), 0, -1):
                rest = {i: qty - need.get(i, 0) * times for i, qty in left.items()}
                search(n + 1, rest, saved + saves * times, {**used, number: saves * times})
        else:
            cheapest = next((i for i in ids if left[i] > 0), None)
            if cheapest is not None:
                search(n + 1, {**left, cheapest: left[cheapest] - 1}, saved + prices[cheapest],
                       {**used, number: prices[cheapest]})
        search(n + 1, left, saved, used)

    search(0, units, 0.0, {})
    return best[1]


def compute(menu: dict, cart: Iterable, lang: str = "de", now: Optional[datetime] = None) -> dict:
    """
    Price a cart. `cart` is a list of objects/dicts with id and qty.
    Returns {"subtotal", "discounts": [{"campaign", "name", "amount"}], "discount_total", "total"}.
    Unknown ids are ignored (the cart is validated before this is called).
    """
    if now is None:
        now = restaurant_now(menu)
    prices = {int(i["id"]): float(i["price"]) for i in menu["items"]}

    remaining: dict = {}  # item id -> units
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
                              "name": rule_name(rule, lang, menu), "amount": amount})

    rules = [r for r in menu.get("campaigns") or [] if _is_active(r, now)
             and (r.get("type") == "bundle" or subtotal >= float(r.get("min_subtotal") or 0))]
    for number, amount in sorted(_best_combination(rules, remaining, prices).items()):
        add(rules[number], amount)
    for rule in rules:
        if rule.get("type") == "percent":
            add(rule, (subtotal - sum(d["amount"] for d in discounts)) * float(rule["percent"]) / 100)

    discount_total = _r(sum(d["amount"] for d in discounts))
    return {"subtotal": subtotal, "discounts": discounts,
            "discount_total": discount_total, "total": _r(subtotal - discount_total)}


def free_item_hint(menu: dict, cart: Iterable, now: Optional[datetime] = None) -> Optional[dict]:
    """
    The active free_item rule the cart already qualifies for but doesn't use yet
    (no eligible item in the cart), so the drink question can mention it. Without the
    items that are sold out.
    """
    if now is None:
        now = restaurant_now(menu)
    lines = list(cart)
    priced = compute(menu, lines, now=now)
    in_cart = {int(l["id"] if isinstance(l, dict) else l.id) for l in lines}
    sold_out = {int(i["id"]): i["name"] for i in menu["items"] if int(i["id"]) in (menu.get("unavailable") or ())}
    for rule in menu.get("campaigns") or []:
        if rule.get("type") == "free_item" and _is_active(rule, now) \
                and priced["subtotal"] >= float(rule.get("min_subtotal") or 0) \
                and not in_cart & {int(i) for i in rule.get("item_ids", [])}:
            left = [i for i in rule.get("item_ids", []) if int(i) not in sold_out]
            if left:
                untrue = any(names_product(rule, name) for name in sold_out.values())
                return {**rule, "item_ids": left, "name": None if untrue else rule.get("name")}
    return None


def regular_price(menu: dict, rule: dict) -> float:
    """What the products of a bundle cost without it."""
    prices = {int(i["id"]): float(i["price"]) for i in menu["items"]}
    return _r(sum(prices.get(i, 0) * qty for i, qty in bundle_units(rule).items()))


def validate_rules(menu: dict) -> list:
    """Return a list of problems in menu["campaigns"] (empty = fine). Run at startup."""
    ids = {int(i["id"]) for i in menu["items"]}
    problems = [] if len(menu.get("campaigns") or []) <= MAX_RULES else [f"more than {MAX_RULES} campaigns"]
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
        if kind == "free_item" and not refs:
            problems.append(f"{where}: item_ids is empty")
        if kind == "bundle" and any(int(p.get("qty", 1)) < 1 for p in rule.get("items", [])):
            problems.append(f"{where}: qty must be at least 1")
        if kind == "bundle":
            regular = regular_price(menu, rule)
            # The panel switches a bundle off when it is no longer cheaper; such a menu stays importable.
            too_expensive = rule.get("active") is not False and float(rule.get("price", 0)) >= regular
            if "price" not in rule or float(rule["price"]) <= 0 or too_expensive:
                problems.append(f"{where}: price must be above 0 and below the regular {regular:.2f}")
        if kind == "percent" and not 0 < float(rule.get("percent", 0)) < 100:
            problems.append(f"{where}: percent must be between 0 and 100")
    return problems
