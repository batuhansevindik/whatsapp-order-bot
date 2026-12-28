"""
Menu as WhatsApp interactive list messages (Cloud API, sent by whatsapp_cloud.py).

Customers tap instead of typing: first a list of categories, then the products
of one category with their price. A tapped product goes into the cart without
calling Claude. Free text ("2 Döner, 1 Ayran") keeps working as before.

WhatsApp limits per list message: 10 rows, row title 24 chars, row description
72 chars, button 20 chars. A category with more than 10 products is split into
pages (9 products + a "more" row).

List messages are service messages: they can only be sent inside the 24-hour
window after the customer's last message (always true here, since we only
answer). They need no Meta approval and no pre-created content: the list is
built from the active menu on every send.
"""

from __future__ import annotations

import logging
from typing import Optional

import allergens
import delivery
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
VARIANT_PREFIX = "var:"        # var:<item id>:<variant index>
CONFIRM_PREFIX = "confirm:"    # confirm:<summary token>[:<payment method>]
PICKUP_ID = "pickup"
CHECKOUT_ID = "checkout"
CHANGE_ID = "change"
DRINKS_ID = "drinks"
OWNER_ACCEPT_PREFIX = "acc:"   # acc:<order no>:<minutes>
OWNER_REJECT_PREFIX = "rej:"   # rej:<order no>
OWNER_ETAS = (30, 45)
MAX_BUTTONS = 3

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
    "checkout_title": {"de": "✅ Bestellung abschließen", "tr": "✅ Siparişi tamamla", "en": "✅ Complete order"},
    "checkout_description": {"de": "Weiter zu Adresse und Zusammenfassung",
                             "tr": "Adres ve özete geç", "en": "Go on to address and summary"},
    "order_section": {"de": "Bestellung", "tr": "Sipariş", "en": "Order"},
    "menu_section": {"de": "Speisekarte", "tr": "Menü", "en": "Menu"},
    "cart_button": {"de": "Weiter", "tr": "Devam", "en": "Continue"},
    "variant_button": {"de": "Auswählen", "tr": "Seç", "en": "Choose"},
    "confirm_title": {"de": "✅ Bestellen", "tr": "✅ Onayla", "en": "✅ Confirm"},
    # Two instead of confirm_title when the customer can choose: one tap orders and says how they pay.
    "confirm_cash": {"de": "✅ Bestellen, bar", "tr": "✅ Onayla, nakit", "en": "✅ Order, cash"},
    "confirm_card": {"de": "✅ Bestellen, Karte", "tr": "✅ Onayla, kart", "en": "✅ Order, card"},
    "pickup_title": {"de": "🏃 Selbst abholen", "tr": "🏃 Gelip alacağım", "en": "🏃 I'll collect it"},
    "drink_title": {"de": "🥤 Getränk dazu", "tr": "🥤 İçecek ekle", "en": "🥤 Add a drink"},
    "change_title": {"de": "✏️ Ändern", "tr": "✏️ Değiştir", "en": "✏️ Change"},
    "owner_accept": {"de": "✅ {eta} Min", "tr": "✅ Kabul {eta} dk", "en": "✅ {eta} min"},
    "owner_reject": {"de": "❌ Ablehnen", "tr": "❌ Reddet", "en": "❌ Reject"},
    "pdf_link": {"de": "\n📄 Speisekarte als PDF: {url}", "tr": "\n📄 Menü (PDF): {url}",
                 "en": "\n📄 Menu as PDF: {url}"},
    "more_description": {"de": "Seite {page}", "tr": "Sayfa {page}", "en": "Page {page}"},
}


def _t(key: str, lang: str, **fmt) -> str:
    texts = TEXTS[key]
    return texts.get(lang, texts[order_flow.DEFAULT_LANG]).format(**fmt)


def _cut(value: str, limit: int) -> str:
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _paginate(rows: list, page: int, more_id: str, lang: str, max_rows: int = MAX_ROWS) -> list:
    """At most max_rows rows; a longer list shows max_rows-1 rows plus a "more" row per page."""
    if len(rows) <= max_rows:
        return rows
    per_page = max_rows - 1
    page = min(page, (len(rows) + per_page - 1) // per_page)  # an old "more" row of a longer list
    start = (page - 1) * per_page
    chunk = rows[start:start + per_page]
    if start + per_page < len(rows):
        chunk.append({"id": f"{more_id}:{page + 1}", "item": _t("more_title", lang),
                      "description": _t("more_description", lang, page=page + 1)})
    return chunk


def _spec(body: str, button: str, rows: list) -> dict:
    return {"body": _cut(body, BODY_MAX), "button": _cut(button, BUTTON_MAX), "items": rows}


def category_list(menu: dict, lang: str, page: int = 1, body: str = None,
                  checkout: bool = False, pickup: bool = False) -> dict:
    """
    Categories as a list message. `body` replaces the default text (a greeting
    or the cart is put there, so no extra message is needed). With
    `checkout`, a first section holds the "complete order" row: the answer to
    a product tap is then one message with the cart, the way to check out and
    the way to add more. `pickup` puts a "collect it myself" row there instead
    (below the minimum for delivery, "complete" would only repeat the message).
    """
    rows = []
    for cat in order_flow.menu_categories(menu):
        items = [i for i in order_flow.sellable_items(menu) if i.get("category") == cat]
        cheapest = min(float(i["price"]) for i in items)
        rows.append({
            "id": f"{CATEGORY_PREFIX}{cat}",
            "item": _cut(order_flow.category_name(menu, cat, lang), TITLE_MAX),
            "description": _cut(_t("category_description", lang, count=len(items),
                                   price=order_flow.money(menu, cheapest, lang)), DESCRIPTION_MAX),
        })
    body = body if body is not None else _t("categories_body", lang)
    if not checkout:
        return _spec(body, _t("categories_button", lang), _paginate(rows, page, "cats", lang))
    rows = _paginate(rows, page, "cats", lang, MAX_ROWS - 1)
    return {"body": _cut_body(body), "button": _cut(_t("cart_button", lang), BUTTON_MAX), "sections": [
        {"title": _t("order_section", lang), "rows": [{
            "id": PICKUP_ID, "title": _t("pickup_title", lang)} if pickup else {
            "id": CHECKOUT_ID, "title": _t("checkout_title", lang),
            "description": _t("checkout_description", lang)}]},
        {"title": _t("menu_section", lang),
         "rows": [{"id": r["id"], "title": r["item"], "description": r.get("description", "")}
                  for r in rows]},
    ]}


def _cut_body(body: str) -> str:
    body = str(body or "").strip()
    return body if len(body) <= BODY_MAX else body[: BODY_MAX - 1] + "…"


def pdf_line(url: str, lang: str) -> str:
    return _t("pdf_link", lang, url=url) if url else ""


def variant_choice(menu: dict, item_id: int, body: str, lang: str, only: list = None) -> dict:
    """
    The variant question with its options as taps: reply buttons for up to 3
    variants, a list for more. `only` limits the options (e.g. to the variants
    in the cart). Returns {"body", "buttons"} or {"list"}.
    """
    item = next(i for i in menu["items"] if int(i["id"]) == int(item_id))
    variants = item.get("variants") or []
    if not variants or len(variants) > MAX_ROWS:
        return {"body": body}  # too many to tap: the question is answered by typing
    options = [{"id": f"{VARIANT_PREFIX}{item['id']}:{n}", "title": t} for n, t in enumerate(variant_titles(variants))
               if only is None or variants[n] in only]
    if not options:  # the variants in the cart are no longer on the menu
        return {"body": body}
    if len(options) <= MAX_BUTTONS:
        return {"body": body, "buttons": options}
    rows = [{"id": o["id"], "item": o["title"]} for o in options]
    return {"list": _spec(body, _t("variant_button", lang), rows)}


def variant_titles(variants: list) -> list:
    limit = BUTTON_MAX if len(variants) <= MAX_BUTTONS else TITLE_MAX
    titles = [_cut(v, limit) for v in variants]
    if len(set(titles)) < len(titles):
        # Cut titles collide ("... groß" / "... klein"): WhatsApp rejects
        # duplicate titles, so number them; the body lists the full names.
        titles = [_cut(f"{n + 1}. {v}", limit) for n, v in enumerate(variants)]
    return titles


def confirm_buttons(lang: str, token: str, offer_drink: bool, methods: list = ()) -> list:
    """
    Buttons under the summary. The confirm id carries the summary's token. With
    several payment `methods` to choose from there is one confirm button for
    each; WhatsApp allows three buttons, so the drink is then typed.
    """
    if len(methods) > 1:
        return [{"id": f"{CONFIRM_PREFIX}{token}:{m}", "title": _t(f"confirm_{m}", lang)} for m in methods] + \
            [{"id": CHANGE_ID, "title": _t("change_title", lang)}]
    buttons = [{"id": f"{CONFIRM_PREFIX}{token}", "title": _t("confirm_title", lang)}]
    if offer_drink:
        buttons.append({"id": DRINKS_ID, "title": _t("drink_title", lang)})
    buttons.append({"id": CHANGE_ID, "title": _t("change_title", lang)})
    return buttons


def pickup_buttons(lang: str) -> list:
    """Under the address question."""
    return [{"id": PICKUP_ID, "title": _t("pickup_title", lang)}]


def owner_buttons(order_no: int, lang: str) -> list:
    """Accept with an ETA, or reject, for one order (the order number is in every id)."""
    return [{"id": f"{OWNER_ACCEPT_PREFIX}{order_no}:{eta}", "title": _t("owner_accept", lang, eta=eta)}
            for eta in OWNER_ETAS] + \
        [{"id": f"{OWNER_REJECT_PREFIX}{order_no}", "title": _t("owner_reject", lang)}]


def parse_owner_tap(reply_id: str):
    """('accept', order_no, eta) / ('reject', order_no, None) for an owner button id, else None."""
    reply_id = reply_id or ""
    try:
        if reply_id.startswith(OWNER_ACCEPT_PREFIX):
            order_no, eta = reply_id[len(OWNER_ACCEPT_PREFIX):].split(":")
            return "accept", int(order_no), int(eta)
        if reply_id.startswith(OWNER_REJECT_PREFIX):
            return "reject", int(reply_id[len(OWNER_REJECT_PREFIX):]), None
    except ValueError:
        return None
    return None


def item_list(menu: dict, category: str, lang: str, page: int = 1) -> Optional[dict]:
    items = [i for i in order_flow.sellable_items(menu) if i.get("category") == category]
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
    for item in order_flow.sellable_items(menu):
        if item.get("category") == category:
            line = f"• {item['name']} – {order_flow.money(menu, float(item['price']), lang)}"
            if item.get("variants"):
                line += " (" + " / ".join(item["variants"]) + ")"
            lines.append(line)
    return "\n".join(lines)


def allergen_text(menu: dict, lang: str, ids: list = None) -> str:
    """
    The allergens of these products (default: everything on sale). Can be
    longer than one text message; deliver() splits it, nothing is left out.
    """
    phone = menu.get("contact_phone") or ""
    if ids:
        chosen = [i for i in menu["items"] if int(i["id"]) in ids]
    else:
        chosen = order_flow.sellable_items(menu) or menu["items"]
    if all(i.get("allergens") is None for i in chosen):
        text = allergens.missing_line(chosen, lang) if ids else allergens.TEXTS["all_missing"][lang]
        return text + (f" 📞 {phone}" if phone else "")
    lines = [allergens.TEXTS["list_header"][lang]]
    if ids:
        lines += allergens.product_lines(chosen, lang)
    else:
        for cat in dict.fromkeys(i.get("category") for i in chosen):
            rows = allergens.product_lines([i for i in chosen if i.get("category") == cat], lang)
            lines += [f"*{order_flow.category_name(menu, cat, lang)}*"] + rows if rows else []
    lines += [allergens.missing_line(chosen, lang), allergens.traces_line(lang, phone)]
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------------------
# Taps
# ---------------------------------------------------------------------------

def parse_selection(menu: dict, list_id: str = "", body: str = "") -> Optional[dict]:
    """
    Turn a tapped row or button into {"kind": "category", "category", "page"},
    {"kind": "item", "id"}, {"kind": "categories", "page"}, {"kind": "checkout"},
    {"kind": "variant", "variant"}, {"kind": "confirm", "token", "payment"},
    {"kind": "pickup"} or {"kind": "change"}; None if not a tap.

    The Cloud API sends the tapped row's id. Without an id, a typed message
    that is exactly a row title is accepted as well.
    """
    list_id = (list_id or "").strip()
    if list_id:
        return _parse_id(menu, list_id, body)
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


def _parse_id(menu: dict, list_id: str, title: str = "") -> Optional[dict]:
    if list_id == CHECKOUT_ID:
        return {"kind": "checkout"}
    if list_id == PICKUP_ID:
        return {"kind": "pickup"}
    if list_id == CHANGE_ID:
        return {"kind": "change"}
    if list_id == DRINKS_ID:
        if order_flow.DRINK_CATEGORY in order_flow.menu_categories(menu):
            return {"kind": "category", "category": order_flow.DRINK_CATEGORY, "page": 1}
        return {"kind": "categories", "page": 1}  # an old button: no drinks left
    if list_id.startswith(CONFIRM_PREFIX):
        token, _, method = list_id[len(CONFIRM_PREFIX):].partition(":")
        return {"kind": "confirm", "token": token, "payment": method if method in delivery.METHODS else None}
    if list_id.startswith(VARIANT_PREFIX):
        try:
            item_id, index = (int(x) for x in list_id[len(VARIANT_PREFIX):].split(":"))
        except ValueError:
            return None
        item = next((i for i in menu["items"] if int(i["id"]) == item_id), None)
        variants = (item or {}).get("variants") or []
        # An old button: the owner may have reordered the variants since. What the customer read counts.
        titles = variant_titles(variants)
        if title in titles:
            index = titles.index(title)
        elif title:
            return None
        if 0 <= index < len(variants):
            return {"kind": "variant", "id": item_id, "variant": variants[index]}
        return None
    if list_id.startswith(ITEM_PREFIX):
        try:
            item_id = int(list_id[len(ITEM_PREFIX):])
        except ValueError:
            return None
        item = next((i for i in menu["items"] if int(i["id"]) == item_id), None)
        # Renamed since: the customer picked what the old row said, not this.
        if item and title in ("", _cut(item["name"], TITLE_MAX)):
            return {"kind": "item", "id": item_id}
        return None
    if list_id.startswith(CATEGORY_PREFIX):
        rest = list_id[len(CATEGORY_PREFIX):]
        category, _, page = rest.partition(":")
        if category in order_flow.menu_categories(menu):
            return {"kind": "category", "category": category,
                    "page": int(page) if page.isdigit() and int(page) > 0 else 1}
        if any(i.get("category") == category for i in menu["items"]):
            return {"kind": "categories", "page": 1}  # everything in it is sold out: show the others
        return None
    if list_id.startswith("cats:"):
        page = list_id[5:]
        return {"kind": "categories", "page": int(page) if page.isdigit() and int(page) > 0 else 1}
    return None
