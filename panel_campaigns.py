"""
The owner's panel, campaign part: list, form, on/off, delete. The changes are
computed in campaign_edit.py, the discounts in campaigns.py.
"""

import re
from datetime import date, datetime

from flask import abort, g, request

import campaign_edit
import campaigns
import db
import opening_hours
import order_flow
import tenants
from menu_edit import Refused
from panel_changes import campaign_text, percent_text, when_text
from panel_menu import amount_text, parse_amount

BUNDLE_ROWS = 3  # products a new bundle can have; imported ones may have more

TEXTS = {
    "tab_campaigns": {"tr": "Kampanya", "de": "Aktionen", "en": "Offers"},
    "add_campaign": {"tr": "Kampanya ekle", "de": "Aktion hinzufügen", "en": "Add an offer"},
    "new_campaign": {"tr": "Yeni kampanya", "de": "Neue Aktion", "en": "New offer"},
    "no_campaigns": {"tr": "Henüz kampanya yok.", "de": "Noch keine Aktionen.", "en": "No offers yet."},
    "campaigns_hint": {
        "tr": "İndirim, sepet uygunsa kendiliğinden düşer. Müşteri onu sepette ve sipariş özetinde görür. "
              "Bot kampanyaları önceden duyurmaz, yalnızca sepet yeterse bedava ürünü hatırlatır. Aynı anda geçerli "
              "kampanyalar birlikte uygulanır, ama bir ürün yalnızca birinde sayılır: Müşteriye en ucuz olan geçerlidir.",
        "de": "Der Rabatt wird von selbst abgezogen, wenn der Warenkorb passt. Kunden sehen ihn im Warenkorb und in "
              "der Zusammenfassung. Der Bot kündigt Aktionen nicht vorher an, er erinnert nur an ein Gratis-Produkt, wenn "
              "der Warenkorb reicht. Gleichzeitige Aktionen gelten zusammen, aber jedes Produkt zählt nur für eine: Es "
              "gilt, was für Kunden am günstigsten ist.",
        "en": "The discount is taken off by itself when the cart fits. Customers see it in the cart and the summary. "
              "The bot does not announce offers, it only mentions a free product once the cart is big enough. Offers that "
              "count at the same time add up, but each product counts for one of them: the cheapest way for the customer."},
    "choose_type": {"tr": "Nasıl bir kampanya?", "de": "Was für eine Aktion?", "en": "What kind of offer?"},
    "type_bundle": {"tr": "Birlikte sabit fiyat", "de": "Festpreis zusammen", "en": "Fixed price together"},
    "type_free_item": {"tr": "Bedava ürün", "de": "Gratis-Produkt", "en": "Free product"},
    "type_percent": {"tr": "Yüzde indirim", "de": "Prozent-Rabatt", "en": "Percentage off"},
    "about_bundle": {"tr": "Örneğin 2 Döner + 1 Ayran 15 €, ya da salı günleri Döner 6 €",
                     "de": "Zum Beispiel 2 Döner + 1 Ayran für 15 €, oder dienstags Döner für 6 €",
                     "en": "For example 2 Döner + 1 Ayran for €15, or Döner for €6 on Tuesdays"},
    "about_free_item": {"tr": "Örneğin 25 € ve üzeri siparişte Ayran bedava", "de": "Zum Beispiel ab 25 € ein Ayran gratis",
                        "en": "For example a free Ayran from €25"},
    "about_percent": {"tr": "Örneğin pazartesi %10", "de": "Zum Beispiel montags 10 %", "en": "For example 10% on Mondays"},
    "customer_name": {"tr": "Müşteri böyle görür", "de": "So sehen es Kunden", "en": "What customers see"},
    "bundle_products": {"tr": "Ürünler", "de": "Produkte", "en": "Products"},
    "product_n": {"tr": "{n}. ürün", "de": "Produkt {n}", "en": "Product {n}"},
    "quantity": {"tr": "Adet", "de": "Anzahl", "en": "Quantity"},
    "no_product": {"tr": "Yok", "de": "Keins", "en": "None"},
    "bundle_price_label": {"tr": "Hepsi birlikte (€)", "de": "Alles zusammen (€)", "en": "All together (€)"},
    "bundle_hint": {"tr": "Seçenekler (örneğin dana ya da tavuk) fark etmez.", "de": "Die Variante spielt keine Rolle.",
                    "en": "It does not matter which option the customer takes."},
    "free_products": {"tr": "Bunlardan biri bedava", "de": "Eins davon gratis", "en": "One of these is free"},
    "free_hint": {"tr": "Sepette birkaçı varsa en ucuzu bedava olur.", "de": "Liegen mehrere im Warenkorb, ist das günstigste gratis.",
                  "en": "If several are in the cart, the cheapest one is free."},
    "percent_label": {"tr": "İndirim (%)", "de": "Rabatt (%)", "en": "Discount (%)"},
    "minimum_needed": {"tr": "En az sepet tutarı (€)", "de": "Ab Warenkorb (€)", "en": "From a cart of (€)"},
    "minimum_optional": {"tr": "En az sepet tutarı (€), boş = yok", "de": "Ab Warenkorb (€), leer = immer",
                         "en": "From a cart of (€), empty = always"},
    "days": {"tr": "Günler (boş = her gün)", "de": "Tage (leer = jeden Tag)", "en": "Days (empty = every day)"},
    "days_hint": {"tr": "Gün gece 00:00'da değişir, dükkan daha geç kapansa da.",
                  "de": "Der Tag wechselt um 0 Uhr, auch wenn Sie länger geöffnet haben.",
                  "en": "The day changes at midnight, also if you close later."},
    "campaign_from": {"tr": "İlk gün (isteğe bağlı)", "de": "Erster Tag (freiwillig)", "en": "First day (optional)"},
    "campaign_until": {"tr": "Son gün (isteğe bağlı)", "de": "Letzter Tag (freiwillig)", "en": "Last day (optional)"},
    "delete_campaign": {"tr": "Kampanyayı sil", "de": "Aktion löschen", "en": "Delete the offer"},
    "delete_hint": {"tr": "Bir süre sonra yine lazımsa silmek yerine kapat.",
                    "de": "Wenn Sie sie später wieder brauchen: lieber ausschalten.",
                    "en": "If you will need it again, switch it off instead."},
    "discount_is_right": {"tr": "Bu kadar indirim doğru, böyle kaydet", "de": "So viel Rabatt stimmt, so speichern",
                          "en": "That much discount is right, save it"},
    "switch_on_anyway": {"tr": "Bu kadar indirim doğru, aç", "de": "So viel Rabatt stimmt, einschalten",
                         "en": "That much discount is right, switch it on"},
    # Refused (campaign_edit)
    "error_bundle_items": {"tr": "Kaydedilmedi: En az bir ürün seç, adetler 1 ile 20 arasında olmalı.",
                           "de": "Nicht gespeichert: Mindestens ein Produkt wählen, Anzahl 1 bis 20.",
                           "en": "Not saved: choose at least one product, quantity 1 to 20."},
    "error_bundle_price": {"tr": "Kaydedilmedi: Kampanya, ürünlerin normal fiyatından ucuz olmalı.",
                           "de": "Nicht gespeichert: Die Aktion muss günstiger sein als die Produkte einzeln.",
                           "en": "Not saved: the offer must be cheaper than its products alone."},
    "error_free_items": {"tr": "Kaydedilmedi: Bedava olabilecek en az bir ürün seç.",
                         "de": "Nicht gespeichert: Mindestens ein Gratis-Produkt wählen.",
                         "en": "Not saved: choose at least one free product."},
    "error_minimum": {"tr": "Kaydedilmedi: En az sepet tutarını 25,00 gibi yaz.",
                      "de": "Nicht gespeichert: Den Betrag wie 25,00 angeben.", "en": "Not saved: enter an amount like 25.00."},
    "error_percent": {"tr": "Kaydedilmedi: İndirimi 1 ile 99 arasında yaz.", "de": "Nicht gespeichert: Rabatt zwischen 1 und 99.",
                      "en": "Not saved: the discount must be between 1 and 99."},
    "error_expired": {"tr": "Kaydedilmedi: Son gün geçmişte. Yeni bir gün seç ya da boş bırak.",
                      "de": "Nicht gespeichert: Der letzte Tag ist vorbei. Einen neuen wählen oder leer lassen.",
                      "en": "Not saved: the last day is over. Choose a new one or leave it empty."},
    "error_no_day": {"tr": "Kaydedilmedi: Bu tarihler arasında kampanyanın geçerli olacağı bir gün yok.",
                     "de": "Nicht gespeichert: Zwischen diesen Daten liegt kein Tag, an dem die Aktion gilt.",
                     "en": "Not saved: there is no day between these dates on which the offer counts."},
    "error_date": {"tr": "Kaydedilmedi: Bu geçerli bir tarih değil.", "de": "Nicht gespeichert: Das ist kein gültiges Datum.",
                   "en": "Not saved: this is not a valid date."},
    "error_discount_check": {
        "tr": "Henüz kaydedilmedi: Aynı anda geçerli kampanyalarla birlikte %{percent} indirime kadar çıkabilir. Doğruysa aşağıda onayla.",
        "de": "Noch nicht gespeichert: Zusammen mit gleichzeitigen Aktionen sind bis zu {percent} % Rabatt möglich. Wenn es "
              "stimmt, unten bestätigen.",
        "en": "Not saved yet: together with offers that count at the same time, this can be up to {percent}% off. If it is "
              "right, confirm it below."},
    "error_campaign_exists": {"tr": "Kaydedilmedi: Aynı kampanya listede zaten var.",
                              "de": "Nicht gespeichert: Dieselbe Aktion steht schon in der Liste.",
                              "en": "Not saved: the same offer is already in the list."},
    "error_campaign_changed": {"tr": "Hiçbir şey değişmedi: Bu kampanya bu arada değişti ya da silindi. Güncel liste burada.",
                               "de": "Nichts geändert: Diese Aktion wurde inzwischen geändert oder gelöscht. Hier ist die aktuelle Liste.",
                               "en": "Nothing was changed: this offer was changed or deleted meanwhile. Here is the current list."},
    "error_too_many": {"tr": "Kaydedilmedi: En fazla 20 kampanya olabilir. Önce eskileri sil.",
                       "de": "Nicht gespeichert: Höchstens 20 Aktionen. Bitte erst alte löschen.",
                       "en": "Not saved: 20 offers at most. Delete old ones first."},
}


def text(key: str, lang: str, **fmt) -> str:
    return TEXTS[key].get(lang, TEXTS[key]["de"]).format(**fmt)


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------

def form_of(values: dict, lang: str, seen: str = "") -> dict:
    """The fields of the form as text, for the values of a campaign (or only {"type"}: a new one)."""
    minimum = values.get("min_subtotal")
    return {"type": values["type"], "items": [(str(i), str(qty)) for i, qty in values.get("items", [])],
            "price": amount_text(values["price"], lang) if "price" in values else "",
            "free": [str(i) for i in values.get("item_ids", [])], "min": amount_text(minimum, lang) if minimum else "",
            "percent": percent_text(values["percent"], "de").removesuffix(" %") if "percent" in values else "",
            "days": values.get("days", []), "start": values.get("valid_from") or "",
            "until": values.get("valid_until") or "", "seen": seen}


def sent_form(kind: str) -> dict:
    form = request.form
    return {"type": kind, "items": list(zip(form.getlist("product"), form.getlist("qty"))), "price": form.get("price", ""),
            "free": form.getlist("free"), "min": form.get("min", ""), "percent": form.get("percent", ""),
            "days": [n for n in range(7) if str(n) in form.getlist("days")], "start": form.get("start", ""),
            "until": form.get("until", ""), "seen": form.get("seen", "")}


def _number(value: str) -> int:
    """A product id or a quantity; -1 if it is none."""
    return int(value) if re.fullmatch(r"\d{1,9}", value.strip(), re.ASCII) else -1


def values_from(form: dict) -> dict:
    """The form as values for campaign_edit."""
    try:
        start, until = (date.fromisoformat(form[k]).isoformat() if form[k] else None for k in ("start", "until"))
    except ValueError:
        raise Refused("error_date")
    values = {"type": form["type"], "days": form["days"] if len(form["days"]) < 7 else [],
              "valid_from": start, "valid_until": until}
    if form["type"] == "bundle":
        units = {}
        for product, qty in form["items"]:
            if product:
                item_id, qty = _number(product), _number(qty)
                units[item_id] = units.get(item_id, 0) + qty if qty > 0 else -10 ** 9  # refused, not summed up
        return {**values, "items": [[i, n] for i, n in units.items()], "price": parse_amount(form["price"])}
    values["min_subtotal"] = parse_amount(form["min"]) if form["min"].strip() else 0.0
    if form["type"] == "free_item":
        return {**values, "item_ids": sorted({_number(i) for i in form["free"]})}
    return {**values, "percent": parse_amount(form["percent"].replace("%", ""))}


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def add_routes(bp, logged_in, page, go, changes) -> None:
    """The arguments are those of panel_menu.add_routes."""

    def today() -> date:
        return datetime.now(g.restaurant.tz).date()

    def list_page(error: str = "", code: int = 200):
        menu, rows = g.restaurant.menu, []
        for n, rule in enumerate(campaign_edit.rules_of(menu)):
            rows.append({"n": n, "name": campaign_text(rule, menu, g.lang), "state": campaign_edit.state(rule, today()),
                         "when": when_text(rule, g.lang)})
        return page("campaigns", code, restaurant=g.restaurant, tab="campaigns", error=error, rows=rows,
                    **changes.confirmation())

    def form_page(form, number=None, refused=None, switching=False):
        menu, lang = g.restaurant.menu, g.lang
        rule = campaign_edit.rules_of(menu)[number] if number is not None else None
        big = isinstance(refused, campaign_edit.BigDiscount)
        rows = form["items"] + [("", "1")] * (BUNDLE_ROWS - len(form["items"]))
        return page(
            "campaign", 400 if refused else 200, restaurant=g.restaurant, tab="campaigns", form=form, n=number, rows=rows,
            error=refused.key if refused else "", error_values={"percent": refused.percent} if big else {},
            confirm=refused.token if big else "", switching=switching, kind=form["type"], today=today().isoformat(),
            state=campaign_edit.state(rule, today()) if rule else "", name=campaigns.rule_name(rule, lang, menu) if rule else "",
            weekdays=[(n, opening_hours.weekday_name(n, lang)) for n in range(7)],
            products=[(str(int(i["id"])), i["name"], order_flow.money(menu, float(i["price"]), lang)) for i in menu["items"]],
            **(changes.confirmation() if not refused else {}))

    def just_changed(kind, **details):
        return changes.just_changed(kind, base=request.form.get("version", ""), **details)

    def known_kind(kind):
        return kind if kind in campaign_edit.TYPES else abort(404)

    def opened(number):
        """The form of a campaign as it is stored."""
        rule = campaign_edit.rules_of(g.restaurant.menu)[number]
        return form_of(campaign_edit.values_of(rule), g.lang, campaign_edit.key_of(rule))

    @bp.get("/campaigns", endpoint="campaigns")  # `campaigns` is the module here
    @logged_in
    def all_campaigns():
        return list_page()

    @bp.get("/campaigns/new")
    @logged_in
    def new_campaign():
        return page("campaign_type", restaurant=g.restaurant, tab="campaigns", types=campaign_edit.TYPES)

    @bp.get("/campaigns/new/<kind>")
    @logged_in
    def new_campaign_form(kind):
        return form_page(form_of({"type": known_kind(kind)}, g.lang))

    @bp.get("/campaigns/<int:number>")
    @logged_in
    def campaign(number):
        if number >= len(campaign_edit.rules_of(g.restaurant.menu)):
            return list_page("error_campaign_changed", 404)
        return form_page(opened(number), number)

    @bp.post("/campaigns/new/<kind>")
    @logged_in
    def add_campaign(kind):
        return save(sent_form(known_kind(kind)))

    @bp.post("/campaigns/<int:number>")
    @logged_in
    def save_campaign(number):
        return save(sent_form(known_kind(request.form.get("kind"))), number)

    def save(form, number=None):
        def change(document, _):
            return campaign_edit.save_campaign(document, number, values_from(form), today(), form["seen"],
                                               request.form.get("discount_ok", ""))
        try:
            change_id = db.change_menu(g.restaurant.id, change)
        except Refused as refused:
            try:  # the second tap of a double tap finds its own change
                mark = campaign_edit.fingerprint(values_from(form))
                change_id = just_changed("campaign_added" if number is None else "campaign_changed", mark=mark)
            except Refused:
                change_id = None
            if not change_id:
                g.restaurant = tenants.for_id(g.restaurant.id)
                place = number if number is None else campaign_edit.find(g.restaurant.menu, number, form["seen"])
                if refused.key == "error_campaign_changed" or number is not None and place is None:
                    return list_page("error_campaign_changed", 409)
                return form_page(form, place, refused)
        return go("panel.campaigns", "change", str(change_id)) if change_id else go("panel.campaigns", "same")

    @bp.post("/campaigns/<int:number>/switch")
    @logged_in
    def switch_campaign(number):
        on, seen = request.form.get("state") == "on", request.form.get("seen", "")
        try:
            change_id = db.change_menu(
                g.restaurant.id, lambda document, _: campaign_edit.switch(
                    document, number, on, today(), seen, request.form.get("discount_ok", "")))
        except Refused as refused:
            g.restaurant = tenants.for_id(g.restaurant.id)
            place = campaign_edit.find(g.restaurant.menu, number, seen)
            if place is None:
                return list_page("error_campaign_changed", 409)
            return form_page(opened(place), place, refused, switching=True)
        change_id = change_id or changes.just_changed("campaign_on" if on else "campaign_off", key=seen)
        place = campaign_edit.find(tenants.for_id(g.restaurant.id).menu, number, seen)
        if place is None:
            return go("panel.campaigns")
        # The same page again: the buttons stay in their place, a second tap changes nothing.
        return go("panel.campaign", *(["change", str(change_id)] if change_id else []), number=place)

    @bp.post("/campaigns/<int:number>/remove")
    @logged_in
    def remove_campaign(number):
        seen = request.form.get("seen", "")
        # First the double tap: its second tap must not find a campaign that is the same.
        change_id = just_changed("campaign_removed", key=seen)
        if not change_id:
            try:
                change_id = db.change_menu(
                    g.restaurant.id, lambda document, _: campaign_edit.remove_campaign(document, number, seen))
            except Refused as refused:
                change_id = just_changed("campaign_removed", key=seen)  # both taps at the same moment
                if not change_id:
                    g.restaurant = tenants.for_id(g.restaurant.id)
                    return list_page(refused.key, 409)
        return go("panel.campaigns", "change", str(change_id))

    @bp.get("/campaigns/<int:number>/remove")
    @bp.get("/campaigns/<int:number>/switch")
    def reloaded_campaign(number):
        """The address of a form's result page, opened again."""
        return go("panel.campaigns")
