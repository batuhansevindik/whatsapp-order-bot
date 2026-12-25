"""
Changes to a menu document (the shape of menu.json) made in the owner's panel:
add, change or remove a product. Pure: no Flask, no database.

Every function returns a new document and leaves the old one as it is, because
older menu versions are kept (undo makes one of them active again).
"""

import copy
import hashlib
import json
import unicodedata

import allergens
import campaigns

NAME_MAX = 24           # the title of a WhatsApp list row (menu_lists.TITLE_MAX): longer names are cut there
VARIANT_MAX = 20        # a WhatsApp button (menu_lists.BUTTON_MAX)
MAX_VARIANTS = 10       # rows of one list message (menu_lists.MAX_ROWS)
MAX_PRICE = 500.0
JOINER = "\u200d"        # holds emojis like 👨‍🍳 together
FIELDS = ("name", "price", "category", "variants", "allergens")


class Refused(Exception):
    """The change was not made. `key` names the reason (panel_menu.TEXTS)."""

    def __init__(self, key: str):
        super().__init__(key)
        self.key = key


def clean(value: str) -> str:
    """
    One line without control characters, "ä" always as one character. Names go
    into messages, templates and the model's prompt.
    """
    kept = (c if c == JOINER or unicodedata.category(c)[0] != "C" else "" if unicodedata.category(c) == "Cf" else " "
            for c in unicodedata.normalize("NFC", value or ""))
    return " ".join("".join(kept).split()).strip(JOINER)


def _same_name(one: str, other: str) -> bool:
    """Two names a customer cannot tell apart."""
    return len({unicodedata.normalize("NFKC", clean(n)).replace(JOINER, "").casefold() for n in (one, other)}) == 1


def find(document: dict, item_id: int):
    return next((i for i in document["items"] if int(i["id"]) == item_id), None)


def values_of(item: dict) -> dict:
    """What the owner can change of a product. "allergens" is None if nobody entered them."""
    codes = item.get("allergens")
    return {"name": clean(item["name"]), "price": float(item["price"]), "category": item.get("category"),
            "variants": [clean(v) for v in item.get("variants") or []],
            "allergens": None if codes is None else [c for c in allergens.NAMES if c in codes]}


def fingerprint(item: dict) -> str:
    """Changes with every value of the product: a form carries it, so an old page cannot overwrite newer data."""
    return hashlib.sha256(json.dumps([item["id"], values_of(item)]).encode()).hexdigest()[:16]


def category_ids(document: dict) -> list:
    """All categories in display order, also empty ones."""
    listed = [c["id"] for c in document.get("categories") or []]
    return list(dict.fromkeys(listed + [i["category"] for i in document["items"] if i.get("category")]))


def unusual_price(document: dict, item, price: float) -> bool:
    """Probably a typo (750 for 7,50): the owner has to say that it is right."""
    if item and float(item["price"]) > 0:
        old = float(item["price"])
        return not old * 0.7 <= price <= old * 1.3
    prices = [float(i["price"]) for i in document["items"] if float(i["price"]) > 0]
    return bool(prices) and not min(prices) / 3 <= price <= max(prices) * 2


def allergens_token(values: dict) -> str:
    """What the owner confirms with "the allergens are still right"."""
    return hashlib.sha256(json.dumps([values[k] for k in ("name", "variants", "allergens")]).encode()).hexdigest()[:16]


def _other_food(old: dict, values: dict) -> bool:
    """
    A new name or a new variant can stand for something else ("Cola" becomes
    "Almond cake"): allergens entered before must not be taken over unread.
    """
    return bool(old["allergens"] is not None and values["allergens"] == old["allergens"]
                and (not _same_name(old["name"], values["name"]) or set(values["variants"]) - set(old["variants"])))


def check(document: dict, item, values: dict, confirmed_price=None, confirmed_allergens: str = "") -> None:
    """Raise Refused if `values` cannot be saved for this product (None = a new one)."""
    old = values_of(item) if item else dict.fromkeys(FIELDS)
    name, price, variants, codes = (values[k] for k in ("name", "price", "variants", "allergens"))
    if name != old["name"]:  # an imported name may break these rules, that must not block a new price
        if not any(c.isalnum() for c in name):
            raise Refused("error_name")
        if len(name) > NAME_MAX:
            raise Refused("error_name_long")
        if any(i is not item and _same_name(i["name"], name) for i in document["items"]):
            raise Refused("error_name_taken")
    if price is None or price != old["price"] and not 0 < price <= MAX_PRICE:
        raise Refused("error_price")
    if values["category"] not in category_ids(document):
        raise Refused("error_category")
    if variants != old["variants"] and variants:
        if len(variants) == 1 or len(variants) > MAX_VARIANTS or any(len(v) > VARIANT_MAX for v in variants) \
                or len({v.casefold() for v in variants}) < len(variants):
            raise Refused("error_variants")
    # An old product without allergens may stay so: whoever only wants a new
    # price must not be pushed to tick "none of them".
    if codes is None and (item is None or old["allergens"] is not None):
        raise Refused("error_allergens")
    if codes and any(c not in allergens.NAMES for c in codes):
        raise Refused("error_allergens")
    if item and _other_food(old, values) and confirmed_allergens != allergens_token(values):
        raise Refused("error_allergens_check")
    if price != old["price"] and confirmed_price != price and unusual_price(document, item, price):
        raise Refused("error_price_check")


def save_item(document: dict, item_id, values: dict, new_id: int, seen: str = "", confirmed_price=None,
              confirmed_allergens: str = ""):
    """
    Add (item_id None) or change a product. Returns (document, kind, details),
    or None if nothing would change, e.g. on a second tap. `seen` is the
    fingerprint of the product when the form was opened.
    """
    if item_id is None:
        same = next((i for i in document["items"] if _same_name(i["name"], values["name"])), None)
        if same and values_of(same) == values:
            return None
        check(document, None, values, confirmed_price)
        document = copy.deepcopy(document)
        item = {"id": new_id}
        document["items"].append(item)
        kind, details = "added", {"id": new_id, "name": values["name"], "price": values["price"]}
    else:
        item = find(document, item_id)
        if item is None:
            raise Refused("error_gone")
        old = values_of(item)
        if old == values:
            return None
        if fingerprint(item) != seen:
            raise Refused("error_changed")
        check(document, item, values, confirmed_price, confirmed_allergens)
        document = copy.deepcopy(document)
        item = find(document, item_id)
        kind, details = "changed", {"id": item_id, "name": values["name"],
                                    "fields": {k: [old[k], values[k]] for k in FIELDS if old[k] != values[k]}}
    item.update({k: values[k] for k in ("name", "price", "category")})
    for key, empty in (("variants", []), ("allergens", None)):
        if values[key] == empty:
            item.pop(key, None)
        else:
            item[key] = values[key]
    details["campaigns_off"] = off = _switch_off_bundles(document)
    if "price" in details.get("fields", ()):  # a bundle keeps its price: the discount changed
        details["bundles"] = [b for b in bundles_with(document, item_id) if b["names"] not in off]
    return document, kind, details


def remove_item(document: dict, item_id: int, seen: str):
    """Take a product off the menu, and out of its campaigns. Returns (document, kind, details)."""
    item = find(document, item_id)
    if item is None:
        raise Refused("error_gone")
    if fingerprint(item) != seen:
        raise Refused("error_changed")
    if len(document["items"]) == 1:
        raise Refused("error_last_item")
    old_document, document = document, copy.deepcopy(document)
    document["items"] = [i for i in document["items"] if int(i["id"]) != item_id]
    kept, gone, left = [], [], []
    for rule in document.get("campaigns") or []:
        name = names(old_document, rule)
        if rule.get("type") == "free_item":
            others = [i for i in rule.get("item_ids", []) if int(i) != item_id]
            keep = bool(others)
            if keep and len(others) < len(rule["item_ids"]):
                left.append(name)
                if item["name"].casefold() in json.dumps(rule.get("name", ""), ensure_ascii=False).casefold():
                    rule.pop("name")  # "Free Ayran" is no longer true
            rule["item_ids"] = others
        else:
            keep = not any(int(p["id"]) == item_id for p in rule.get("items") or [])
        if keep:
            kept.append(rule)
        else:
            gone.append(name)
    if gone:
        document["campaigns"] = kept
    return document, "removed", {"id": item_id, "name": item["name"], "price": float(item["price"]),
                                 "campaigns_removed": gone, "campaigns_left": left}


def campaigns_with(document: dict, item_id: int) -> list:
    """The campaigns a product is part of."""
    return [r for r in document.get("campaigns") or []
            if item_id in [int(i) for i in r.get("item_ids") or []] + [int(p["id"]) for p in r.get("items") or []]]


def bundles_with(document: dict, item_id: int) -> list:
    """The bundles with this product: names, their price, what the products cost alone, switched on?"""
    return [{"names": names(document, r), "own_name": bool(r.get("name")), "price": float(r["price"]),
             "regular": campaigns.regular_price(document, r), "active": r.get("active") is not False}
            for r in campaigns_with(document, item_id) if r.get("type") == "bundle"]


def names(document: dict, rule: dict) -> dict:
    """What customers read as the name of a campaign, by language."""
    return {lang: campaigns.rule_name(rule, lang, document) for lang in ("de", "tr", "en")}


def _switch_off_bundles(document: dict) -> list:
    """Bundles that are no longer cheaper than their products are switched off. Returns their names."""
    off = []
    for rule in document.get("campaigns") or []:
        if rule.get("type") == "bundle" and rule.get("active") is not False \
                and float(rule["price"]) >= campaigns.regular_price(document, rule):
            rule["active"] = False
            off.append(names(document, rule))
    return off


def differs_on_paper(printed: dict, document: dict) -> bool:
    """Would the PDF made for `printed` be wrong for `document`? Allergens entered since do not count."""
    old, new = ({int(i["id"]): values_of(i) for i in d["items"]} for d in (printed, document))
    return old.keys() != new.keys() or any(
        old[i][k] != new[i][k] for i in old for k in FIELDS if k != "allergens" or old[i][k] is not None)
