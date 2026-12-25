"""
Changes to the campaigns of a menu document made in the owner's panel. Pure,
like menu_edit.py: every function returns a new document.

A campaign is found by its place in the list and by its key (`seen`): imported
ones may have no id, and an old page must not change another one.
"""

import copy
import hashlib
import json
import math
from datetime import date, timedelta

import campaigns
from menu_edit import MAX_PRICE, Refused, names

TYPES = ("bundle", "free_item", "percent")
MAX_CAMPAIGNS = 20
MAX_QTY = 20
FIELDS = {"bundle": ("items", "price"), "free_item": ("item_ids", "min_subtotal"), "percent": ("percent", "min_subtotal")}
BIG_DISCOUNT = 0.5  # more has to be confirmed: a typo (1,50 for 15,00) or campaigns that add up


class BigDiscount(Refused):
    """Not saved yet: customers could save this many percent. `token` confirms exactly that."""

    def __init__(self, percent: int, token: str):
        super().__init__("error_discount_check")
        self.percent, self.token = percent, token


def _day(value):
    return date.fromisoformat(value).isoformat() if value else None  # an imported "20261231" fits no date field


def values_of(rule: dict) -> dict:
    """What the owner can change of a campaign."""
    values = {"type": rule["type"], "days": campaigns.weekdays(rule),
              "valid_from": _day(rule.get("valid_from")), "valid_until": _day(rule.get("valid_until"))}
    if rule["type"] == "bundle":
        return {**values, "items": [[i, n] for i, n in campaigns.bundle_units(rule).items()], "price": round(float(rule["price"]), 2)}
    values["min_subtotal"] = round(float(rule.get("min_subtotal") or 0), 2)
    if rule["type"] == "free_item":
        return {**values, "item_ids": sorted({int(i) for i in rule.get("item_ids") or []})}
    return {**values, "percent": round(float(rule["percent"]), 2)}


def fingerprint(values) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]


def key_of(rule: dict) -> str:
    """Which campaign a page is about. The same for "on" and "off": switching a campaign is not a change of it."""
    return fingerprint([rule.get("id"), rule.get("name"), values_of(rule)])


def rules_of(document: dict) -> list:
    return document.get("campaigns") or []


def find(document: dict, number: int, seen: str):
    """The place of the campaign a page was about, also if others were added or deleted since; or None."""
    same = [n for n, rule in enumerate(rules_of(document)) if key_of(rule) == seen]
    return number if number in same else same[0] if same else None


def state(rule: dict, today: date) -> str:
    """is_on, is_off, is_expired or is_later (switched on, starts in the future)."""
    values = values_of(rule)
    if rule.get("active") is False:
        return "is_off"
    if values["valid_until"] and values["valid_until"] < today.isoformat():
        return "is_expired"
    return "is_later" if values["valid_from"] and values["valid_from"] > today.isoformat() else "is_on"


def _counts_together(today: date, weekday: int, *many) -> bool:
    """Is there still a day, on this weekday, on which campaigns with all these values count?"""
    if any(v["days"] and weekday not in v["days"] for v in many):
        return False
    start = max([today] + [date.fromisoformat(v["valid_from"]) for v in many if v["valid_from"]])
    first = start + timedelta(days=(weekday - start.weekday()) % 7)
    return all(not v["valid_until"] or first.isoformat() <= v["valid_until"] for v in many)


def biggest_discount(document: dict, values: dict, others: list, today: date) -> float:
    """
    The share of the normal price that a customer can save at most (0 to 1) on a day this
    campaign counts, together with the campaigns (values) in `others`.
    """
    prices = {int(i["id"]): float(i["price"]) for i in document["items"]}
    biggest = 0.0
    for weekday in range(7):
        together = [values] + [o for o in others if _counts_together(today, weekday, values, o)]
        if not _counts_together(today, weekday, values):
            continue
        bundles = [1 - v["price"] / campaigns.regular_price(document, _rule(v)) for v in together if v["type"] == "bundle"]
        paid = 1 - max(bundles, default=0)
        for v in together:
            if v["type"] == "free_item":
                paid -= max((prices[i] for i in v["item_ids"]), default=0) / max(v["min_subtotal"], 0.01)
        for v in together:
            if v["type"] == "percent":
                paid *= 1 - v["percent"] / 100
        biggest = max(biggest, 1 - paid)
    return biggest


def check_values(document: dict, values: dict, old: dict) -> None:
    """Raise Refused if the fields of the form cannot be a campaign. `old`: the values before."""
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
        if values["min_subtotal"] <= 0 and old.get("min_subtotal") != 0:  # an imported one may have none
            raise Refused("error_minimum")
    elif values["percent"] is None or not 0 < values["percent"] < 100:
        raise Refused("error_percent")


def check_running(document: dict, values: dict, others: list, today: date, confirmed: str) -> None:
    """
    Raise Refused if the campaign could never count, or would save customers more than
    `BIG_DISCOUNT` together with `others` (rules). `confirmed`: the token of a BigDiscount that is right.
    """
    if values["valid_until"] and values["valid_until"] < today.isoformat():
        raise Refused("error_expired")
    if not any(_counts_together(today, weekday, values) for weekday in range(7)):
        raise Refused("error_no_day")
    running = [values_of(r) for r in others if r.get("active") is not False]
    discount = biggest_discount(document, values, running, today)
    percent = math.ceil(discount * 100 - 1e-6)
    token = fingerprint([values, percent])
    if discount > BIG_DISCOUNT and confirmed != token:
        raise BigDiscount(percent, token)


def _rule(values: dict) -> dict:
    """The rule for the menu document."""
    rule = {"type": values["type"], **{k: values[k] for k in FIELDS[values["type"]]}}
    if values["type"] == "bundle":
        rule["items"] = [{"id": i, "qty": qty} for i, qty in values["items"]]
    if values["days"]:
        rule["days"] = [campaigns.WEEKDAYS[n] for n in values["days"]]
    return {**rule, **{k: values[k] for k in ("valid_from", "valid_until") if values[k]}}


def _shown(document: dict, rule: dict) -> dict:
    """What the list of changes keeps about a campaign."""
    return {"names": names(document, rule), "key": key_of(rule), "mark": fingerprint(values_of(rule)),
            "off": rule.get("active") is False,
            **{k: rule[k] for k in ("days", "valid_from", "valid_until") if rule.get(k)}}


def save_campaign(document: dict, number, values: dict, today: date, seen: str = "", confirmed: str = ""):
    """
    Add (number None) or change a campaign. Returns (document, kind, details),
    or None if nothing would change. The type of a campaign stays.
    """
    old, was = {}, {}
    if number is not None:
        number = find(document, number, seen)
        if number is None:
            raise Refused("error_campaign_changed")
        old = rules_of(document)[number]
        was = values_of(old)
        if was == values:
            return None
        if values["type"] != was["type"]:
            raise Refused("error_campaign_changed")
    others = [rule for n, rule in enumerate(rules_of(document)) if n != number]
    if any(values_of(rule) == values for rule in others):
        raise Refused("error_campaign_exists")  # both would count
    if number is None and len(others) >= MAX_CAMPAIGNS:
        raise Refused("error_too_many")
    check_values(document, values, was)
    check_running(document, values, others, today, confirmed)

    document = copy.deepcopy(document)
    rules = document["campaigns"] = rules_of(document)
    if number is None:
        used, n = {str(r.get("id")) for r in rules}, 1
        while f"campaign_{n}" in used:
            n += 1
        rules.append({"id": f"campaign_{n}", **_rule(values)})
        return document, "campaign_added", _shown(document, rules[-1])
    kept = {k: old[k] for k in ("id", "active") if k in old}
    if old.get("name") and all(was[k] == values[k] for k in was if k not in ("valid_from", "valid_until")):
        kept["name"] = old["name"]  # any other change can make an own name untrue ("Monday 10 %")
    rules[number] = {**kept, **_rule(values)}
    return document, "campaign_changed", {**_shown(document, rules[number]), "old": _shown(document, old)}


def switch(document: dict, number: int, on: bool, today: date, seen: str, confirmed: str = ""):
    """Switch a campaign on or off. None if it already is."""
    number = find(document, number, seen)
    if number is None:
        raise Refused("error_campaign_changed")
    rule = rules_of(document)[number]
    if (rule.get("active") is not False) == on:
        if on and state(rule, today) == "is_expired":
            raise Refused("error_expired")
        return None
    if on:
        values, others = values_of(rule), [r for n, r in enumerate(rules_of(document)) if n != number]
        if rule["type"] == "bundle" and values["price"] >= campaigns.regular_price(document, rule):
            raise Refused("error_bundle_price")
        if any(values_of(r) == values and r.get("active") is not False for r in others):
            raise Refused("error_campaign_exists")
        check_running(document, values, others, today, confirmed)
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
