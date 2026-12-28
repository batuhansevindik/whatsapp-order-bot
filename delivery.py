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
NO_CODE = "no_code"
OUTSIDE = "outside"

_CODE_RE = re.compile(r"(?<![0-9])[0-9]{5}(?![0-9])")
# "44787", "D-44787 Bochum": a postal code without a street.
_ONLY_CODE_RE = re.compile(r"(?:D\s?-?\s?)?([0-9]{5})(?:[\s,]+[^0-9,]{2,40})?[\s.!]*", re.IGNORECASE)

METHOD_NAMES = {
    CASH: {"de": "bar", "tr": "nakit", "en": "cash"},
    CARD: {"de": "mit Karte", "tr": "kartla", "en": "card"},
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
    if "?" in (message or ""):
        return ""  # "Karte?" asks, it does not choose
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
    """The first five-digit number of an address, or ""."""
    found = _CODE_RE.search(address or "")
    return found.group() if found else ""


def only_code(text: str) -> bool:
    """Is this just a postal code (with a town), without a street?"""
    return bool(_ONLY_CODE_RE.fullmatch((text or "").strip()))


def merge_address(old: str, given: str) -> str:
    """
    The address after the customer wrote `given`. Normally a new one, but the
    missing half completes the old one: a bare postal code goes to the street
    already known (or replaces its wrong code), a street to a bare postal code.
    """
    given = " ".join((given or "").split())
    if not old or not given:
        return given or old
    if only_code(given) and not only_code(old):
        code = postal_code(old)
        if not code:
            return f"{old}, {given}"
        # A named town replaces the old one; what follows ("2. Stock") stays.
        town = r"(?:\s+[^\W\d]+)?" if re.search(r"[^\W\d]{2}", given) else ""
        return re.sub(code + town, lambda _: given, old, count=1)
    if only_code(old) and not postal_code(given):
        return f"{given}, {old}"
    return given


def address_problem(menu: dict, address: str) -> str:
    """What keeps the restaurant from delivering there: NO_ADDRESS, NO_CODE, OUTSIDE or "" (nothing)."""
    if not (address or "").strip() or only_code(address):
        # A code outside the area is told at once, before asking for the street.
        return OUTSIDE if address and zones(menu) and postal_code(address) not in zones(menu) else NO_ADDRESS
    if not zones(menu):
        return ""
    code = postal_code(address)
    return NO_CODE if not code else "" if code in zones(menu) else OUTSIDE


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
