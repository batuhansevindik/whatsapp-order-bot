"""
Menu as WhatsApp list messages (Twilio Content type "twilio/list-picker").

Customers tap instead of typing: first a list of categories, then the products
of one category with their price. A tapped product goes into the cart without
calling Claude. Free text ("2 Döner, 1 Ayran") keeps working as before.

WhatsApp limits per list message: 10 rows, row title 24 chars, row description
72 chars, button 20 chars. A category with more than 10 products is split into
pages (9 products + a "more" row).

List messages are session messages: they can only be sent inside the 24-hour
window after the customer's last message (always true here, since we only
answer). They need no Meta approval, but Twilio requires a Content resource
(HX... SID) for each distinct list. Those are created on demand through the
Content API and cached in SQLite by a hash of their JSON, so the same menu
reuses the same SIDs and a changed menu creates new ones automatically.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Optional

import order_flow

logger = logging.getLogger("whatsapp-bot")

CONTENT_API_URL = "https://content.twilio.com/v1/Content"
MAX_ROWS = 10
TITLE_MAX = 24
DESCRIPTION_MAX = 72
BUTTON_MAX = 20
BODY_MAX = 1024

CATEGORY_PREFIX = "cat:"
ITEM_PREFIX = "item:"

TEXTS = {
    "categories_body": {
        "de": "Was darf es sein? Wählen Sie eine Kategorie oder schreiben Sie einfach Ihre Bestellung, z.B. \"2 Döner, 1 Ayran\".",
        "tr": "Ne arzu edersiniz? Bir kategori seçin ya da siparişinizi yazın, örn. \"2 döner, 1 ayran\".",
        "en": "What would you like? Pick a category or just type your order, e.g. \"2 Döner, 1 Ayran\".",
    },
    "categories_button": {"de": "Speisekarte", "tr": "Menü", "en": "Menu"},
    "items_body": {
        "de": "{category}: Tippen Sie auf ein Produkt, um 1 Stück in den Warenkorb zu legen.",
        "tr": "{category}: Sepete 1 adet eklemek için bir ürüne dokunun.",
        "en": "{category}: Tap a product to add 1 to your cart.",
    },
    "items_button": {"de": "Auswählen", "tr": "Seç", "en": "Choose"},
    "category_description": {
        "de": "{count} Artikel, ab {price}",
        "tr": "{count} ürün, {price} başlayan",
        "en": "{count} items, from {price}",
    },
    "more_title": {"de": "Weitere ▸", "tr": "Devamı ▸", "en": "More ▸"},
    "more_description": {"de": "Seite {page}", "tr": "Sayfa {page}", "en": "Page {page}"},
}


def _t(key: str, lang: str, **fmt) -> str:
    texts = TEXTS[key]
    return texts.get(lang, texts[order_flow.DEFAULT_LANG]).format(**fmt)


def _cut(value: str, limit: int) -> str:
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _paginate(rows: list, page: int, more_id: str, lang: str) -> list:
    """At most MAX_ROWS rows; a longer list shows 9 rows plus a "more" row per page."""
    if len(rows) <= MAX_ROWS:
        return rows
    per_page = MAX_ROWS - 1
    start = (page - 1) * per_page
    chunk = rows[start:start + per_page]
    if start + per_page < len(rows):
        chunk.append({"id": f"{more_id}:{page + 1}", "item": _t("more_title", lang),
                      "description": _t("more_description", lang, page=page + 1)})
    return chunk


def _spec(body: str, button: str, rows: list) -> dict:
    return {"body": _cut(body, BODY_MAX), "button": _cut(button, BUTTON_MAX), "items": rows}


def category_list(menu: dict, lang: str, page: int = 1) -> dict:
    rows = []
    for cat in order_flow.menu_categories(menu):
        items = [i for i in menu["items"] if i.get("category") == cat]
        cheapest = min(float(i["price"]) for i in items)
        rows.append({
            "id": f"{CATEGORY_PREFIX}{cat}",
            "item": _cut(order_flow.category_name(menu, cat, lang), TITLE_MAX),
            "description": _cut(_t("category_description", lang, count=len(items),
                                   price=order_flow.money(menu, cheapest, lang)), DESCRIPTION_MAX),
        })
    rows = _paginate(rows, page, "cats", lang)
    return _spec(_t("categories_body", lang), _t("categories_button", lang), rows)


def item_list(menu: dict, category: str, lang: str, page: int = 1) -> Optional[dict]:
    items = [i for i in menu["items"] if i.get("category") == category]
    if not items:
        return None
    rows = []
    for item in items:
        description = order_flow.money(menu, float(item["price"]), lang)
        if item.get("variants"):
            description += " · " + " / ".join(item["variants"])
        rows.append({"id": f"{ITEM_PREFIX}{item['id']}", "item": _cut(item["name"], TITLE_MAX),
                     "description": _cut(description, DESCRIPTION_MAX)})
    rows = _paginate(rows, page, f"{CATEGORY_PREFIX}{category}", lang)
    name = order_flow.category_name(menu, category, lang)
    return _spec(_t("items_body", lang, category=name), _t("items_button", lang), rows)


def category_text(menu: dict, category: str, lang: str) -> str:
    """Plain-text product list of one category, used when a list message can't be sent."""
    lines = [f"*{order_flow.category_name(menu, category, lang)}*"]
    for item in menu["items"]:
        if item.get("category") == category:
            line = f"• {item['name']} – {order_flow.money(menu, float(item['price']), lang)}"
            if item.get("variants"):
                line += " (" + " / ".join(item["variants"]) + ")"
            lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Taps
# ---------------------------------------------------------------------------

def parse_selection(menu: dict, list_id: str = "", body: str = "") -> Optional[dict]:
    """
    Turn a tapped row into {"kind": "category", "category", "page"},
    {"kind": "item", "id"} or {"kind": "categories", "page"}; None if not a tap.

    Twilio forwards the row id (ListId). If it is missing, the message text is
    the row title, so an exact title match is accepted as well.
    """
    list_id = (list_id or "").strip()
    if list_id:
        return _parse_id(menu, list_id)
    wanted = " ".join((body or "").split()).casefold()
    if not wanted:
        return None
    for item in menu["items"]:
        if _cut(item["name"], TITLE_MAX).casefold() == wanted:
            return {"kind": "item", "id": int(item["id"])}
    for cat in order_flow.menu_categories(menu):
        for lang in order_flow.SUPPORTED_LANGS:
            if _cut(order_flow.category_name(menu, cat, lang), TITLE_MAX).casefold() == wanted:
                return {"kind": "category", "category": cat, "page": 1}
    return None


def _parse_id(menu: dict, list_id: str) -> Optional[dict]:
    if list_id.startswith(ITEM_PREFIX):
        try:
            item_id = int(list_id[len(ITEM_PREFIX):])
        except ValueError:
            return None
        if any(int(i["id"]) == item_id for i in menu["items"]):
            return {"kind": "item", "id": item_id}
        return None
    if list_id.startswith(CATEGORY_PREFIX):
        rest = list_id[len(CATEGORY_PREFIX):]
        category, _, page = rest.partition(":")
        if category in order_flow.menu_categories(menu):
            return {"kind": "category", "category": category,
                    "page": int(page) if page.isdigit() and int(page) > 0 else 1}
        return None
    if list_id.startswith("cats:"):
        page = list_id[5:]
        return {"kind": "categories", "page": int(page) if page.isdigit() and int(page) > 0 else 1}
    return None


# ---------------------------------------------------------------------------
# Twilio Content API
# ---------------------------------------------------------------------------

def content_payload(spec: dict, lang: str) -> dict:
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {
        "friendly_name": f"menu_list_{lang}_{digest[:16]}",
        "language": lang,
        "types": {"twilio/list-picker": spec},
    }


def content_sid(spec: dict, lang: str, account_sid: str, auth_token: str,
                cache_get, cache_put, http=None) -> Optional[str]:
    """
    Return the HX... SID for this list, creating the Content resource once.
    `cache_get(hash)` / `cache_put(hash, sid)` persist SIDs (db.py in the app).
    Returns None on any failure; the caller then sends the text version.
    """
    payload = content_payload(spec, lang)
    key = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    cached = cache_get(key)
    if cached:
        return cached
    if http is None:
        import requests as http  # installed with twilio
    try:
        resp = http.post(CONTENT_API_URL, json=payload, auth=(account_sid, auth_token), timeout=10)
        if resp.status_code >= 300:
            logger.error("Content API refused the list (%s): %s", resp.status_code, resp.text[:300])
            return None
        sid = resp.json().get("sid")
    except Exception as exc:
        logger.error("Content API call failed: %s", exc)
        return None
    if sid:
        cache_put(key, sid)
    return sid
