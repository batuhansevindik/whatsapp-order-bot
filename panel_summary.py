"""
The owner's panel, summary: accepted orders of this and the last month, and
the commission a delivery platform would have taken for them (an estimate).
"""

from datetime import datetime

from flask import g, request

import db
import order_flow
from panel_changes import percent_text
from panel_menu import parse_amount

MIN_RATE, MAX_RATE = 1, 50  # percent

TEXTS = {
    "tab_summary": {"tr": "Özet", "de": "Übersicht", "en": "Summary"},
    "saved_this_month": {"tr": "Bu ay ödemediğin komisyon", "de": "Diesen Monat gesparte Provision",
                         "en": "Commission not paid this month"},
    "about": {"tr": "yaklaşık {amount}", "de": "etwa {amount}", "en": "about {amount}"},
    "orders": {"tr": "{count} kabul edilen sipariş, toplam {total}", "de": "{count} angenommene Bestellungen, zusammen {total}",
               "en": "{count} accepted orders, {total} in total"},
    "one_order": {"tr": "1 kabul edilen sipariş, toplam {total}", "de": "1 angenommene Bestellung, {total}",
                  "en": "1 accepted order, {total}"},
    "no_orders": {"tr": "Henüz kabul edilen sipariş yok.", "de": "Noch keine angenommene Bestellung.",
                  "en": "No accepted orders yet."},
    "last_month": {"tr": "Geçen ay", "de": "Letzter Monat", "en": "Last month"},
    "no_orders_then": {"tr": "Kabul edilen sipariş yok.", "de": "Keine angenommene Bestellung.", "en": "No accepted orders."},
    "rate_label": {"tr": "Karşılaştırılan komisyon (%)", "de": "Vergleichsprovision (%)", "en": "Commission to compare with (%)"},
    "rate_hint": {
        "tr": "Kendi sözleşmendeki oranı yaz. Lieferando'nun kendi verdiği oran, restoran kendi teslim edince %14, "
              "kurye de onlardan olunca %30 (2025).",
        "de": "Tragen Sie den Satz aus Ihrem Vertrag ein. Lieferando nennt 14 % bei eigener Lieferung und 30 % mit "
              "Lieferando-Fahrern (2025).",
        "en": "Enter the rate of your own contract. Lieferando states 14% if the restaurant delivers and 30% with their "
              "couriers (2025)."},
    "estimate": {
        "tr": "Bu bir tahmindir: Aynı siparişler bu komisyonla bir platformdan gelseydi ödeyeceğin tutar. "
              "Botun ücreti ve mesaj masrafları düşülmedi. Cevaplanmayan, reddedilen ve kabulden önce iptal edilen siparişler "
              "sayılmaz. Kabul ettikten sonra telefonla iptal ettiklerin sayılır.",
        "de": "Eine Schätzung: So viel hätten dieselben Bestellungen über eine Plattform mit diesem Satz gekostet. "
              "Die Kosten des Bots und der Nachrichten sind nicht abgezogen. Offene, abgelehnte und vor der "
              "Annahme stornierte Bestellungen zählen nicht. Was Sie nach der Annahme telefonisch stornieren, zählt mit.",
        "en": "An estimate: what the same orders would have cost on a platform with this rate. The costs of the bot and "
              "its messages are not deducted. Open and rejected orders and those "
              "cancelled before you accepted do not count. Orders you cancel by phone after accepting do."},
    "done_rate": {"tr": "Oran kaydedildi.", "de": "Satz gespeichert.", "en": "Rate saved."},
    "error_rate": {"tr": "Kaydedilmedi: Oranı 1 ile 50 arasında yaz.", "de": "Nicht gespeichert: Satz zwischen 1 und 50 angeben.",
                   "en": "Not saved: enter a rate between 1 and 50."},
}


def text(key: str, lang: str, **fmt) -> str:
    return TEXTS[key].get(lang, TEXTS[key]["de"]).format(**fmt)


def parse_rate(value: str):
    """14.0 from "14", "14,5" or "14 %"; None if it is no such rate."""
    rate = parse_amount((value or "").replace("%", ""))
    return rate if rate is not None and MIN_RATE <= rate <= MAX_RATE else None


def month_starts(now: datetime) -> tuple:
    """The first moments of the last and of this month, in the restaurant's time."""
    this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0, fold=0)
    last = this.replace(year=this.year - 1, month=12) if this.month == 1 else this.replace(month=this.month - 1)
    return last, this


def month_view(restaurant, start: datetime, end: datetime, lang: str, none: str) -> dict:
    """{"orders": text, "saved": text or ""} for the orders placed between the two moments."""
    count, total = db.accepted_orders(restaurant.id, start, end)
    if not count:
        return {"orders": text(none, lang), "saved": ""}
    saved = total * restaurant.commission_rate / 100
    # Whole euros: cents would look like a bill, not like an estimate.
    amount = {"en": f"€{saved:.0f}"}.get(lang, f"{saved:.0f} €") if restaurant.currency == "EUR" else \
        f"{saved:.0f} {restaurant.currency}"
    return {"orders": text("one_order" if count == 1 else "orders", lang, count=count,
                           total=order_flow.money(restaurant.menu, total, lang)),
            "saved": text("about", lang, amount=amount)}


def add_routes(bp, logged_in, page, go, read_note) -> None:
    """The arguments are those of panel_changes.Changes."""

    def summary_page(error: str = "", code: int = 200):
        now = datetime.now(g.restaurant.tz)
        last, this = month_starts(now)
        return page("summary", code, restaurant=g.restaurant, tab="summary", error=error,
                    done=text("done_rate", g.lang) if read_note()[0] == "rate" and not error else "",
                    this_month=month_view(g.restaurant, this, now, g.lang, "no_orders"),
                    last_month=month_view(g.restaurant, last, this, g.lang, "no_orders_then"),
                    rate=percent_text(g.restaurant.commission_rate, "de").removesuffix(" %"))

    @bp.get("/summary")
    @logged_in
    def summary():
        return summary_page()

    @bp.post("/rate")
    @logged_in
    def save_rate():
        rate = parse_rate(request.form.get("rate"))
        if rate is None:
            return summary_page("error_rate", 400)
        old = g.restaurant.commission_rate
        db.update_restaurant(g.restaurant.id, commission_rate=rate)
        if rate != old:
            db.log_panel_change(g.restaurant.id, "commission_rate", {"old": old, "new": rate})
        return go("panel.summary", "rate")

    @bp.get("/rate")
    def reloaded_rate():
        """The address of a form's result page, opened again."""
        return go("panel.summary")
