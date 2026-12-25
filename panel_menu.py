"""
The owner's panel, menu part: products and what is sold out.
The changes themselves are computed in menu_edit.py; login, session and form
key come from panel.py, which adds these routes to its blueprint.
"""

import re
from datetime import date, datetime

from flask import g, request

import allergens
import campaign_edit
import campaigns
import db
import menu_edit
import order_flow
import tenants
from panel_changes import campaign_text
from panel_changes import text as change_text

TEXTS = {
    "tab_status": {"tr": "Durum", "de": "Status", "en": "Status"},
    "tab_menu": {"tr": "Menü", "de": "Speisekarte", "en": "Menu"},
    "add_item": {"tr": "Ürün ekle", "de": "Produkt hinzufügen", "en": "Add a product"},
    "new_item": {"tr": "Yeni ürün", "de": "Neues Produkt", "en": "New product"},
    "menu_hint": {"tr": "Değiştirmek için ürüne dokun. Değişiklik müşterinin bir sonraki mesajında geçerli olur.",
                  "de": "Zum Ändern auf ein Produkt tippen. Änderungen gelten ab der nächsten Nachricht des Kunden.",
                  "en": "Tap a product to change it. Changes count from the customer's next message."},
    "allergens_missing": {"tr": "Alerjen bilgisi eksik", "de": "Allergene fehlen", "en": "Allergens missing"},
    "allergens_none": {"tr": "Alerjen yok", "de": "Keine Allergene", "en": "No allergens"},
    "some_missing": {
        "tr": "Alerjen bilgisi eksik ürün var. Müşteri bu bilgiyi sipariş vermeden önce görebilmeli.",
        "de": "Bei manchen Produkten fehlen die Allergene. Kunden müssen sie vor der Bestellung sehen können.",
        "en": "Some products have no allergen information. Customers must be able to see it before ordering."},
    "pdf_stopped": {
        "tr": "Menü PDF'i eski menüyü gösterdiği için artık gönderilmiyor. Yeni PDF için bize yaz.",
        "de": "Das Menü-PDF zeigt die alte Speisekarte und wird nicht mehr gesendet. Für ein neues PDF "
              "melden Sie sich bitte bei uns.",
        "en": "The menu PDF shows the old menu and is no longer sent. Please contact us for a new PDF."},
    # Sold out
    "on_sale": {"tr": "Satışta", "de": "Im Verkauf", "en": "On sale"},
    "off_today": {"tr": "Bugün yok", "de": "Heute aus", "en": "Out today"},
    "off_open": {"tr": "Ben açana kadar yok", "de": "Aus, bis ich es ändere", "en": "Out until I change it"},
    "sold_out_hint": {"tr": "Biten ürün müşterinin listesinde görünmez. \"Bugün yok\" kapanışta kendiliğinden biter.",
                      "de": "Kunden sehen es dann nicht in der Liste. „Heute aus“ endet von selbst mit dem Ladenschluss.",
                      "en": "Customers then do not see it in the list. \"Out today\" ends by itself at closing time."},
    # The form
    "name": {"tr": "Ad (en fazla 24 harf)", "de": "Name (höchstens 24 Zeichen)", "en": "Name (24 characters at most)"},
    "price": {"tr": "Fiyat (€)", "de": "Preis (€)", "en": "Price (€)"},
    "category": {"tr": "Kategori", "de": "Kategorie", "en": "Category"},
    "variants": {"tr": "Seçenekler (isteğe bağlı)", "de": "Varianten (freiwillig)", "en": "Options (optional)"},
    "variants_hint": {
        "tr": "Her satıra bir seçenek, örneğin Dana ve Tavuk. Hepsinin fiyatı aynıdır, müşteri birini seçer.",
        "de": "Eine pro Zeile, z.B. Rind und Hähnchen. Alle kosten gleich viel, der Kunde wählt eine.",
        "en": "One per line, e.g. beef and chicken. They all cost the same, the customer picks one."},
    "allergens": {"tr": "Alerjenler", "de": "Allergene", "en": "Allergens"},
    "allergens_hint": {
        "tr": "Seçeneklerden birinde bile varsa işaretle. Bilgiler müşteriye bu haliyle gösterilir.",
        "de": "Ankreuzen, auch wenn es nur in einer Variante steckt. Kunden sehen genau diese Angaben.",
        "en": "Tick it even if only one option contains it. Customers see exactly this."},
    "gluten_group": {"tr": "Glutenli tahıllar", "de": "Glutenhaltiges Getreide", "en": "Cereals with gluten"},
    "nuts_group": {"tr": "Sert kabuklu yemişler", "de": "Schalenfrüchte", "en": "Tree nuts"},
    "other_group": {"tr": "Genel", "de": "Allgemein", "en": "General"},
    "none_checked": {"tr": "Hiçbiri yok, kontrol ettim", "de": "Keine davon, ich habe es geprüft",
                     "en": "None of them, I checked"},
    "price_is_right": {"tr": "{new} doğru, böyle kaydet", "de": "{new} stimmt, so speichern",
                       "en": "{new} is right, save it"},
    "price_now": {"tr": " (şu an {old})", "de": " (jetzt {old})", "en": " (now {old})"},
    "allergens_are_right": {"tr": "İşaretli alerjenler yeni hali için de doğru",
                            "de": "Die Allergene stimmen auch für die neue Fassung",
                            "en": "The allergens are right for the new version too"},
    "choose": {"tr": "Seç", "de": "Bitte wählen", "en": "Choose"},
    "remove_item": {"tr": "Menüden kaldır", "de": "Von der Karte nehmen", "en": "Take off the menu"},
    "remove_hint": {"tr": "Ürün menüden çıkar. \"Son değişiklikler\"den geri alabilirsin.",
                    "de": "Das Produkt verschwindet von der Karte. Unter „Letzte Änderungen“ können Sie es zurückholen.",
                    "en": "The product leaves the menu. You can bring it back under \"Latest changes\"."},
    "remove_campaigns": {"tr": "Yalnızca bu ürünle çalışan kampanya da silinir.",
                         "de": "Eine Aktion, die ohne dieses Produkt nicht geht, wird mit gelöscht.",
                         "en": "A campaign that does not work without this product is deleted too."},
    # Refused (menu_edit.Refused)
    "error_name": {"tr": "Kaydedilmedi: Ürünün adını yaz.", "de": "Nicht gespeichert: Bitte einen Namen eingeben.",
                   "en": "Not saved: enter a name."},
    "error_name_long": {"tr": "Kaydedilmedi: Ad en fazla 24 harf olabilir, uzunu WhatsApp listesine sığmaz.",
                        "de": "Nicht gespeichert: Der Name darf höchstens 24 Zeichen haben, mehr passt nicht in die "
                              "WhatsApp-Liste.",
                        "en": "Not saved: the name can have 24 characters at most, more does not fit the WhatsApp list."},
    "error_name_taken": {"tr": "Kaydedilmedi: Menüde bu adla bir ürün zaten var.",
                         "de": "Nicht gespeichert: Es gibt schon ein Produkt mit diesem Namen.",
                         "en": "Not saved: there already is a product with this name."},
    "error_price": {"tr": "Kaydedilmedi: Fiyatı 7,50 gibi yaz (en fazla 500).",
                    "de": "Nicht gespeichert: Preis wie 7,50 angeben (höchstens 500).",
                    "en": "Not saved: enter a price like 7.50 (500 at most)."},
    "error_price_check": {"tr": "Henüz kaydedilmedi: Bu fiyat alışılmadık. Doğruysa aşağıda onayla.",
                          "de": "Noch nicht gespeichert: Dieser Preis ist ungewöhnlich. Wenn er stimmt, unten bestätigen.",
                          "en": "Not saved yet: this price is unusual. If it is right, confirm it below."},
    "error_category": {"tr": "Kaydedilmedi: Kategori seç.", "de": "Nicht gespeichert: Bitte eine Kategorie wählen.",
                       "en": "Not saved: choose a category."},
    "error_variants": {
        "tr": "Kaydedilmedi: Seçenek varsa 2 ile 10 arasında olmalı, her biri farklı ve en fazla 20 harf.",
        "de": "Nicht gespeichert: Varianten müssen 2 bis 10 sein, alle verschieden und höchstens 20 Zeichen lang.",
        "en": "Not saved: there must be 2 to 10 options, all different, with 20 characters at most."},
    "error_allergens": {"tr": "Kaydedilmedi: Alerjenleri işaretle ya da \"Hiçbiri yok, kontrol ettim\"i seç.",
                        "de": "Nicht gespeichert: Allergene ankreuzen oder „Keine davon, ich habe es geprüft“ wählen.",
                        "en": "Not saved: tick the allergens, or \"None of them, I checked\"."},
    "error_allergens_check": {
        "tr": "Henüz kaydedilmedi: Ad veya seçenekler değişti. Alerjenlere bak, doğruysa onayla.",
        "de": "Noch nicht gespeichert: Name oder Varianten sind neu. Bitte die Allergene prüfen und bestätigen.",
        "en": "Not saved yet: the name or the options are new. Check the allergens and confirm them."},
    "error_allergens_both": {"tr": "Kaydedilmedi: Hem alerjen hem \"Hiçbiri yok\" işaretli.",
                             "de": "Nicht gespeichert: Allergene und „Keine davon“ sind beide angekreuzt.",
                             "en": "Not saved: allergens and \"None of them\" are both ticked."},
    "error_gone": {"tr": "Bu ürün artık menüde yok, hiçbir şey değişmedi.",
                   "de": "Dieses Produkt ist nicht mehr auf der Karte, es wurde nichts geändert.",
                   "en": "This product is no longer on the menu, nothing was changed."},
    "error_changed": {"tr": "Kaydedilmedi: Bu ürün bu arada değişti. Aşağıda güncel hali var.",
                      "de": "Nicht gespeichert: Das Produkt wurde inzwischen geändert. Unten steht der aktuelle Stand.",
                      "en": "Not saved: the product was changed meanwhile. Below is the current version."},
    "error_last_item": {"tr": "Kaldırılmadı: Menüde en az bir ürün kalmalı.",
                        "de": "Nicht entfernt: Mindestens ein Produkt muss bleiben.",
                        "en": "Not removed: at least one product has to stay."},
}

GROUPS = (("other_group", [c for c in allergens.NAMES if c not in allergens.GLUTEN + allergens.NUTS]),
          ("gluten_group", allergens.GLUTEN), ("nuts_group", allergens.NUTS))
SALE_STATES = ("on_sale", "off_today", "off_open")


def text(key: str, lang: str, **fmt) -> str:
    return TEXTS[key].get(lang, TEXTS[key]["de"]).format(**fmt)


def parse_amount(value: str):
    """12.5 from "12,50", "12.5" or "12,50 €"; None if it is not such an amount."""
    value = (value or "").replace("€", "").strip()
    return float(value.replace(",", ".")) if re.fullmatch(r"\d{1,4}([.,]\d{1,2})?", value, re.ASCII) else None


def amount_text(amount: float, lang: str) -> str:
    return f"{amount:.2f}".replace(".", "," if lang != "en" else ".")


# ---------------------------------------------------------------------------
# What the pages show
# ---------------------------------------------------------------------------

def sale_state(restaurant: tenants.Restaurant, item_id: int) -> str:
    sold_out = db.get_unavailable(restaurant.id)
    return "on_sale" if item_id not in sold_out else "off_today" if sold_out[item_id] else "off_open"


def menu_view(restaurant: tenants.Restaurant, lang: str) -> list:
    """The products by category: [{"name", "items": [...]}]."""
    menu, sold_out, shown = restaurant.menu, db.get_unavailable(restaurant.id), []
    for category in menu_edit.category_ids(menu):
        items = []
        for item in menu["items"]:
            if item.get("category") != category:
                continue
            item_id, codes = int(item["id"]), item.get("allergens")
            items.append({
                "id": item_id, "name": item["name"], "price": order_flow.money(menu, float(item["price"]), lang),
                "off": "" if item_id not in sold_out else text("off_today" if sold_out[item_id] else "off_open", lang),
                "missing": codes is None,
                "allergens": text("allergens_missing", lang) if codes is None
                else allergens.names(codes, lang) or text("allergens_none", lang)})
        if items:
            shown.append({"name": order_flow.category_name(menu, category, lang), "items": items})
    return shown


def campaigns_text(menu: dict, item_id: int, today: date, lang: str) -> str:
    """The campaigns a product is part of, for its form ("" = none)."""
    shown = []
    for rule in menu_edit.campaigns_with(menu, item_id):
        state = campaign_edit.state(rule, today)
        name = campaigns.rule_name(rule, lang, menu)
        shown.append(campaign_text(rule, menu, lang) if state == "is_on"
                     else change_text("campaign_off", lang, name=name) if state == "is_off"
                     else f"{name} ({change_text(state, lang)})")
    return change_text("in_campaign", lang, names=", ".join(shown)) if shown else ""


# ---------------------------------------------------------------------------
# The product form
# ---------------------------------------------------------------------------

def form_of(item, lang: str) -> dict:
    """The fields of the form as text, for a product or (None) a new one."""
    if item is None:
        return {"name": "", "price": "", "category": "", "variants": "", "allergens": [], "none": False, "seen": ""}
    values = menu_edit.values_of(item)
    return {**values, "price": amount_text(values["price"], lang), "variants": "\n".join(values["variants"]),
            "allergens": values["allergens"] or [], "none": values["allergens"] == [],
            "seen": menu_edit.fingerprint(item)}


def sent_form() -> dict:
    form = request.form
    return {"name": form.get("name", ""), "price": form.get("price", ""), "category": form.get("category", ""),
            "variants": form.get("variants", ""), "allergens": form.getlist("allergens"),
            "none": bool(form.get("none")), "seen": form.get("seen", "")}


def values_from(form: dict) -> dict:
    """The form as values for menu_edit."""
    if form["allergens"] and form["none"]:
        raise menu_edit.Refused("error_allergens_both")
    lines = (menu_edit.clean(line) for line in form["variants"].splitlines())
    codes = [c for c in allergens.NAMES if c in form["allergens"]]
    if len(codes) < len(set(form["allergens"])):
        raise menu_edit.Refused("error_allergens")
    return {"name": menu_edit.clean(form["name"]), "price": parse_amount(form["price"]),
            "category": form["category"], "variants": [line for line in lines if line],
            "allergens": codes or ([] if form["none"] else None)}


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def add_routes(bp, logged_in, page, go, changes, stored_pdf_url) -> None:
    """
    `logged_in`, `page`: see panel.create_blueprint. `go(endpoint, *note)`
    redirects after a change, `changes` (panel_changes.Changes) says there what was done.
    """
    @bp.get("/menu")
    @logged_in
    def menu():
        return menu_page()

    def menu_page(error: str = "", code: int = 200):
        return page("menu", code, restaurant=g.restaurant, tab="menu", error=error, **changes.confirmation(),
                    categories=menu_view(g.restaurant, g.lang),
                    some_missing=any(i.get("allergens") is None for i in g.restaurant.menu["items"]),
                    pdf_stopped=g.restaurant.pdf_stale and bool(stored_pdf_url(g.restaurant)))

    def item_page(item, form, error="", code=200):
        item_id = int(item["id"]) if item else None
        price, confirm = parse_amount(form["price"]), ""
        # What was already ticked stays on the page, both may be asked for one after the other.
        price_ok = price is not None and parse_amount(request.form.get("price_ok")) == price
        try:
            token = menu_edit.allergens_token(values_from(form))
        except menu_edit.Refused:
            token = ""
        allergens_ok = bool(token) and request.form.get("allergens_ok") == token
        if error == "error_price_check" or price_ok:
            confirm = text("price_is_right", g.lang, new=order_flow.money(g.restaurant.menu, price, g.lang))
            if item:
                confirm += text("price_now", g.lang, old=order_flow.money(g.restaurant.menu, float(item["price"]), g.lang))
        return page(
            "item", code, restaurant=g.restaurant, tab="menu", error=error, item=item, form=form,
            confirm=confirm, confirm_value=price, price_ok=price_ok, allergens_ok=allergens_ok,
            allergens_token=token if error == "error_allergens_check" or allergens_ok else "",
            state=sale_state(g.restaurant, item_id) if item else "", states=SALE_STATES,
            categories=[(c, order_flow.category_name(g.restaurant.menu, c, g.lang))
                        for c in menu_edit.category_ids(g.restaurant.menu)],
            groups=[(key, [(c, re.sub(r" \(gluten\)", "", allergens.names([c], g.lang), flags=re.I)) for c in codes])
                    for key, codes in GROUPS],
            in_campaign=campaigns_text(
                g.restaurant.menu, item_id, datetime.now(g.restaurant.tz).date(), g.lang) if item else "")

    @bp.get("/menu/new")
    @logged_in
    def new_item():
        return item_page(None, form_of(None, g.lang))

    @bp.get("/menu/<int:item_id>")
    @logged_in
    def item(item_id):
        found = menu_edit.find(g.restaurant.menu, item_id)
        return item_page(found, form_of(found, g.lang)) if found else menu_page("error_gone", 404)

    @bp.post("/menu/new")
    @bp.post("/menu/<int:item_id>")
    @logged_in
    def save_item(item_id=None):
        form = sent_form()

        def change(document, new_id):
            return menu_edit.save_item(document, item_id, values_from(form), new_id, form["seen"],
                                       parse_amount(request.form.get("price_ok")), request.form.get("allergens_ok", ""))
        return apply(change, item_id, form)

    @bp.post("/menu/<int:item_id>/remove")
    @logged_in
    def remove_item(item_id):
        return apply(lambda document, _: menu_edit.remove_item(document, item_id, request.form.get("seen", "")), item_id)

    def apply(change, item_id, form=None):
        try:
            change_id = db.change_menu(g.restaurant.id, change)
        except menu_edit.Refused as refused:
            g.restaurant = tenants.for_id(g.restaurant.id)  # the other phone may just have changed it
            found = menu_edit.find(g.restaurant.menu, item_id) if item_id is not None else None
            if refused.key == "error_gone" or item_id is not None and found is None:
                removed = changes.just_changed("removed", id=item_id) if form is None else None
                return go("panel.menu", "change", removed) if removed else menu_page("error_gone", 404)
            if form is None or refused.key == "error_changed":
                form = form_of(found, g.lang)
            return item_page(found, form, refused.key, 400)
        if change_id is None:  # nothing left to do: often the second tap of a double tap
            change_id = changes.just_changed("changed", id=item_id) if item_id is not None else \
                changes.just_changed("added", name=menu_edit.clean(form["name"]))
        return go("panel.menu", "change", str(change_id)) if change_id else go("panel.menu", "same")

    @bp.post("/menu/<int:item_id>/sale")
    @logged_in
    def sale(item_id):
        if menu_edit.find(g.restaurant.menu, item_id) is None:
            return menu_page("error_gone", 404)
        state = request.form.get("state")
        if state == "on_sale":
            db.set_available(g.restaurant.id, item_id)
        elif state in SALE_STATES:
            db.set_unavailable(g.restaurant.id, item_id,
                               g.restaurant.schedule.end_of_day() if state == "off_today" else None)
        return go("panel.item", item_id=item_id)

    @bp.get("/menu/<int:item_id>/remove")
    @bp.get("/menu/<int:item_id>/sale")
    def reloaded_menu(item_id=None):
        """The address of a form's result page, opened again."""
        return go("panel.menu")
