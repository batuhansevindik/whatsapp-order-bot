"""
Delivery or pickup, delivery area and fee, payment at the door. Pure.

The settings are the restaurant's, put into the menu dict by tenants.build_menu:

- menu["delivery_zones"]: {postal code: {"fee", "min_order"}}. The bot delivers
  only there. Empty = the restaurant entered no area: every address is
  accepted, without a fee. "min_order" None = the restaurant's general one.
- menu["pickup_address"]: where customers collect their order; without it no
  pickup is offered.
- menu["payment_methods"]: what the customer can choose from, see METHODS.

The area is checked by the postal code in the address, without a map service:
no address leaves the system for it.
"""

import re
from typing import Optional

CASH = "cash"
CARD = "card"
METHODS = (CASH, CARD)

# What is missing in an address (address_problem).
NO_ADDRESS = "no_address"
NO_STREET = "no_street"
NO_CODE = "no_code"
OUTSIDE = "outside"

_CODE_RE = re.compile(r"(?<![0-9])([0-9]{5})(?![0-9])")
_TOWN_CODE_RE = re.compile(r"(?<![0-9])([0-9]{5})(?![0-9])\s*[^\W\d_]{2}")
_FLOOR_RE = re.compile(r"[0-9]+\s*\.?\s*(?:stock|etage|og|obergeschoss|geschoss|kat|floor)\b", re.IGNORECASE)

METHOD_NAMES = {
    CASH: {"de": "bar", "tr": "nakit", "en": "in cash"},
    CARD: {"de": "mit Karte", "tr": "kartla", "en": "by card"},
}
# {method} + where it is paid, by pickup.
PAY_TEXTS = {
    False: {"de": "{method} bei Lieferung", "tr": "kapıda {method}", "en": "{method} on delivery"},
    True: {"de": "{method} bei Abholung", "tr": "teslim alırken {method}", "en": "{method} on pickup"},
}

# The whole message is the answer to "cash or card?", so no model is needed.
_METHOD_WORDS = {
    CASH: {"bar", "bargeld", "barzahlung", "nakit", "cash"},
    CARD: {"karte", "kartenzahlung", "ec", "eckarte", "girocard", "kreditkarte", "kart", "kartla", "kredi", "card"},
}
_FILLERS = {"mit", "per", "in", "ich", "zahle", "bezahle", "bitte", "lütfen", "ile", "kapıda", "by", "with", "please", "ja",
            "evet", "yes", "kartı"}


def parse_method(message: str) -> str:
    """The payment method a message names and nothing else ("bar", "mit Karte bitte"), else ""."""
    if re.search(r"[^\w\s.,!\-👍✅]", message or ""):
        return ""  # "Karte?" asks, "Karte 👎" refuses: the model reads those
    words = set(re.findall(r"\w+", (message or "").replace("İ", "i").replace("-", "").lower()))
    named = [m for m in METHODS if words & _METHOD_WORDS[m]]
    if len(named) != 1 or words - _METHOD_WORDS[named[0]] - _FILLERS:
        return ""
    return named[0]


def pay_text(method: str, pickup: bool, lang: str) -> str:
    """"bar bei Lieferung"; "" if no method is known (orders from before there was a choice)."""
    if method not in METHOD_NAMES:
        return ""
    names, texts = METHOD_NAMES[method], PAY_TEXTS[bool(pickup)]
    return texts.get(lang, texts["de"]).format(method=names.get(lang, names["de"]))


def methods(menu: dict) -> list:
    """What this restaurant takes; at least one (cash, if nothing valid is set)."""
    return [m for m in METHODS if m in (menu.get("payment_methods") or ())] or [CASH]


def zones(menu: dict) -> dict:
    return menu.get("delivery_zones") or {}


def postal_code(address: str) -> str:
    """
    The postal code of an address, or "". Of several five-digit numbers the
    first one in front of a town counts ("Tor 10203, 44787 Bochum").
    """
    found = _TOWN_CODE_RE.search(address or "") or _CODE_RE.search(address or "")
    return found.group(1) if found else ""


def _street(address: str) -> str:
    """The address without postal code and floor: what may hold a street with its number."""
    return _FLOOR_RE.sub(" ", _CODE_RE.sub(" ", address or ""))


def has_house_number(address: str) -> bool:
    return bool(re.search(r"[0-9]", _street(address)))


def merge_address(old: str, given: str) -> str:
    """
    The address after the customer wrote `given`. Normally a new one, but a
    missing half completes the old one: a postal code without a street goes
    to the street known so far, and a street to a postal code known so far.
    A known postal code is never swapped in an address: that would be a place
    nobody wrote ("Bahnhofstr. 1, 44623 Herne" and then only "44787").
    """
    given = " ".join((given or "").split())
    if not old or not given:
        return given or old
    if postal_code(given) and not has_house_number(given) and not postal_code(old):
        return f"{old}, {given}"
    if postal_code(old) and not has_house_number(old) and not postal_code(given):
        return f"{given}, {old}"
    return given


def address_problem(menu: dict, address: str, insisted: bool = False) -> str:
    """
    What keeps the restaurant from delivering there: NO_ADDRESS, OUTSIDE,
    NO_STREET, NO_CODE or "" (nothing). `insisted`: the customer was already
    asked for the street and number; a few places have none ("Hauptbahnhof").
    Without a delivery area every address is accepted as it is.
    """
    if not (address or "").strip():
        return NO_ADDRESS
    if not zones(menu):
        return ""
    code = postal_code(address)
    if code and code not in zones(menu):
        return OUTSIDE
    words = re.findall(r"[^\W\d_]{3,}", re.sub(r"\bPLZ\b", "", _street(address)))
    if not has_house_number(address) and not (insisted and len(words) >= 2):
        return NO_STREET
    return "" if code else NO_CODE


def fee(menu: dict, address: str, pickup: bool) -> float:
    zone = None if pickup else zones(menu).get(postal_code(address))
    return round(float(zone["fee"]), 2) if zone else 0.0


def minimum(menu: dict, address: str, pickup: bool) -> float:
    """
    The minimum order. It is there to make a delivery worthwhile, so it does
    not count for pickup. Before the address is known: the lowest of the area.
    """
    if pickup:
        return 0.0
    general = float(menu.get("minimum_order") or 0)
    area = {code: general if z["min_order"] is None else float(z["min_order"]) for code, z in zones(menu).items()}
    code = postal_code(address)
    return area[code] if code in area else min(area.values(), default=general)


def area_text(menu: dict, limit: int = 20) -> str:
    """The postal codes delivered to, for the customer; "" if there are too many to read."""
    codes = sorted(zones(menu))
    return ", ".join(codes) if len(codes) <= limit else ""


def check_zone(postal: str, zone_fee: float, min_order: Optional[float]) -> None:
    """Raise ValueError if a zone cannot be stored."""
    if not re.fullmatch(r"[0-9]{5}", postal or ""):
        raise ValueError(f"a postal code has 5 digits, not {postal!r}")
    for name, amount in (("fee", zone_fee), ("minimum order", min_order)):
        # The limits catch typos (150 instead of 1.50); NaN fails the comparison too.
        if amount is not None and not 0 <= amount <= (20 if name == "fee" else 200):
            raise ValueError(f"{postal}: the {name} {amount} is out of range")
