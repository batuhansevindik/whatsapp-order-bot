"""
Changes to the campaigns of a menu document made in the owner's panel. Pure,
like menu_edit.py: every function returns a new document.

A campaign is found by its place in the list and by its fingerprint (`seen`):
imported ones may have no id, and an old page must not change another one.
"""

import copy
import hashlib
import json
from datetime import date

import campaigns
from menu_edit import MAX_PRICE, Refused, names

TYPES = ("bundle", "free_item", "percent")
MAX_CAMPAIGNS = 20
MAX_QTY = 20
FIELDS = {"bundle": ("items", "price"), "free_item": ("item_ids", "min_subtotal"), "percent": ("percent", "min_subtotal")}
BIG_DISCOUNT = 0.5  # more has to be confirmed: probably a typo (1,50 for 15,00)


def values_of(rule: dict) -> dict:
    """What the owner can change of a campaign."""
    values = {"type": rule["type"], "days": campaigns.weekdays(rule), "valid_until": rule.get("valid_until") or None}
    if rule["type"] == "bundle":
        units = {}
        for part in rule.get("items") or []:
            units[int(part["id"])] = units.get(int(part["id"]), 0) + int(part.get("qty", 1))
        return {**values, "items": [[i, n] for i, n in units.items()], "price": float(rule["price"])}
    values["min_subtotal"] = float(rule.get("min_subtotal") or 0)
    if rule["type"] == "free_item":
        return {**values, "item_ids": sorted({int(i) for i in rule.get("item_ids") or []})}
    return {**values, "percent": float(rule["percent"])}


def fingerprint(values: dict) -> str:
    """The same for "on" and "off": switching a campaign is not a change of it."""
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]


def rules_of(document: dict) -> list:
    return document.get("campaigns") or []


def find(document: dict, number: int, seen: str):
    """The place of the campaign a page was about, also if others were added or deleted since; or None."""
    same = [n for n, rule in enumerate(rules_of(document)) if fingerprint(values_of(rule)) == seen]
    return number if number in same else same[0] if same else None


def expired(rule: dict, today: date) -> bool:
    return bool(rule.get("valid_until")) and date.fromisoformat(rule["valid_until"]) < today


def biggest_discount(document: dict, values: dict) -> float:
    """The share of the normal price that a customer can save, at most (0 to 1)."""
    if values["type"] == "percent":
        return values["percent"] / 100
    if values["type"] == "bundle":
        return 1 - values["price"] / campaigns.regular_price(document, _rule(values))
    prices = [float(i["price"]) for i in document["items"] if int(i["id"]) in values["item_ids"]]
    return max(prices) / max(values["min_subtotal"], 0.01)


def check(document: dict, values: dict, today: date, confirmed: str = "") -> None:
    """Raise Refused if a campaign with these values cannot run. `confirmed`: fingerprint of an allowed big discount."""
    known = {int(i["id"]) for i in document["items"]}
    if values["type"] == "bundle":
        if not values["items"] or any(i not in known or not 1 <= qty <= MAX_QTY for i, qty in values["items"]):
            raise Refused("error_bundle_items")
        price = values["price"]
        if price is None or not 0 < price <= MAX_PRICE:
            raise Refused("error_price")
        if price >= campaigns.regular_price(document, _rule(values)):
            raise Refused("error_bundle_price")
    elif values["min_subtotal"] is None:
        raise Refused("error_minimum")
    elif values["type"] == "free_item":
        if not values["item_ids"] or not known.issuperset(values["item_ids"]):
            raise Refused("error_free_items")
        if values["min_subtotal"] <= 0:
            raise Refused("error_minimum")
    elif values["percent"] is None or not 0 < values["percent"] < 100:
        raise Refused("error_percent")
    if values["valid_until"] and date.fromisoformat(values["valid_until"]) < today:
        raise Refused("error_expired")
    if biggest_discount(document, values) > BIG_DISCOUNT and confirmed != fingerprint(values):
        raise Refused("error_discount_check")


def _rule(values: dict) -> dict:
    """The rule for the menu document."""
    rule = {"type": values["type"], **{k: values[k] for k in FIELDS[values["type"]]}}
    if values["type"] == "bundle":
        rule["items"] = [{"id": i, "qty": qty} for i, qty in values["items"]]
    if values["days"]:
        rule["days"] = [campaigns.WEEKDAYS[n] for n in values["days"]]
    if values["valid_until"]:
        rule["valid_until"] = values["valid_until"]
    return rule


def _shown(document: dict, rule: dict) -> dict:
    """What the list of changes keeps about a campaign."""
    return {"names": names(document, rule), "mark": fingerprint(values_of(rule)),
            **{k: rule[k] for k in ("days", "valid_from", "valid_until") if rule.get(k)}}


def save_campaign(document: dict, number, values: dict, today: date, seen: str = "", confirmed: str = ""):
    """
    Add (number None) or change a campaign. Returns (document, kind, details),
    or None if nothing would change. The type of a campaign stays.
    """
    if number is None:
        if any(values_of(rule) == values for rule in rules_of(document)):
            raise Refused("error_campaign_exists")
        if len(rules_of(document)) >= MAX_CAMPAIGNS:
            raise Refused("error_too_many")
        check(document, values, today, confirmed)
        document = copy.deepcopy(document)
        rules = document["campaigns"] = rules_of(document)
        used, n = {str(r.get("id")) for r in rules}, 1
        while f"campaign_{n}" in used:
            n += 1
        rule = {"id": f"campaign_{n}", **_rule(values)}
        # Percentages count on what is left after the others, whatever was added first.
        place = next((n for n, r in enumerate(rules) if r["type"] == "percent"), len(rules)) \
            if values["type"] != "percent" else len(rules)
        rules.insert(place, rule)
        return document, "campaign_added", _shown(document, rule)

    number = find(document, number, seen)
    if number is None:
        raise Refused("error_campaign_changed")
    old = rules_of(document)[number]
    was = values_of(old)
    if was == values:
        return None
    if values["type"] != was["type"]:
        raise Refused("error_campaign_changed")
    check(document, values, today, confirmed)
    document = copy.deepcopy(document)
    kept = {k: old[k] for k in ("id", "active", "valid_from") if k in old}
    if old.get("name") and {**was, "valid_until": None} == {**values, "valid_until": None}:
        kept["name"] = old["name"]  # any other change can make an own name untrue ("Monday 10 %")
    rule = document["campaigns"][number] = {**kept, **_rule(values)}
    return document, "campaign_changed", {**_shown(document, rule), "old": _shown(document, old)}


def switch(document: dict, number: int, on: bool, today: date, seen: str):
    """Switch a campaign on or off. None if it already is."""
    number = find(document, number, seen)
    if number is None:
        raise Refused("error_campaign_changed")
    rule = rules_of(document)[number]
    if (rule.get("active") is not False) == on:
        return None
    if on:
        values = values_of(rule)
        check(document, values, today, fingerprint(values))
    document = copy.deepcopy(document)
    rule = document["campaigns"][number]
    rule["active"] = on
    return document, "campaign_on" if on else "campaign_off", _shown(document, rule)


def remove_campaign(document: dict, number: int, seen: str):
    number = find(document, number, seen)
    if number is None:
        raise Refused("error_campaign_changed")
    document = copy.deepcopy(document)
    return document, "campaign_removed", _shown(document, document["campaigns"].pop(number))
