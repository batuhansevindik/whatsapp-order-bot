"""
The owner's panel: the list of changes, their undo, and what the page after a
change confirms. Used by the menu and the campaign pages.
"""

import re
from datetime import date, datetime, timedelta, timezone

from flask import g, request, url_for

import allergens
import campaigns
import db
import opening_hours
import order_flow

DOUBLE_TAP = timedelta(minutes=2)  # the phone may only show the answer to the second tap

TEXTS = {
    "changes": {"tr": "Son değişiklikler", "de": "Letzte Änderungen", "en": "Latest changes"},
    "no_changes": {"tr": "Henüz değişiklik yok.", "de": "Noch keine Änderungen.", "en": "No changes yet."},
    "changes_hint": {"tr": "Yalnızca menüdeki en son değişiklik geri alınabilir. Onu geri alınca sıra bir öncekine gelir.",
                     "de": "Rückgängig geht nur mit der letzten Änderung der Speisekarte, danach mit der davor.",
                     "en": "Only the latest change of the menu can be undone, then the one before it."},
    "undone": {"tr": "Geri alındı", "de": "Rückgängig gemacht", "en": "Undone"},
    "done_undone": {"tr": "Geri alındı: {change}", "de": "Rückgängig gemacht: {change}", "en": "Undone: {change}"},
    "in_campaign": {"tr": "Kampanya: {names}", "de": "Aktion: {names}", "en": "Campaign: {names}"},
    "campaign_off": {"tr": "{name} (kapalı)", "de": "{name} (ausgeschaltet)", "en": "{name} (switched off)"},
    "still_off": {"tr": "hâlâ kapalı", "de": "weiter ausgeschaltet", "en": "still switched off"},
    "is_on": {"tr": "Açık", "de": "An", "en": "On"},
    "is_off": {"tr": "Kapalı", "de": "Aus", "en": "Off"},
    "is_expired": {"tr": "Süresi doldu", "de": "Abgelaufen", "en": "Expired"},
    "is_later": {"tr": "Henüz başlamadı", "de": "Startet später", "en": "Starts later"},
    "bundle_price": {"tr": "{name} {price} (ayrı ayrı {regular})", "de": "{name} {price} (einzeln {regular})",
                     "en": "{name} {price} (separately {regular})"},
    "nothing_changed": {"tr": "Değişiklik yok, menü aynı.", "de": "Nichts geändert, die Karte ist wie zuvor.",
                        "en": "No change, the menu is as before."},
    "log_added": {"tr": "{name} eklendi, {price}", "de": "{name} hinzugefügt, {price}", "en": "{name} added, {price}"},
    "log_removed": {"tr": "{name} kaldırıldı", "de": "{name} entfernt", "en": "{name} removed"},
    "log_changed": {"tr": "{name}: {what}", "de": "{name}: {what}", "en": "{name}: {what}"},
    "log_name": {"tr": "ad {old} → {new}", "de": "Name {old} → {new}", "en": "name {old} → {new}"},
    "log_price": {"tr": "fiyat {old} → {new}", "de": "Preis {old} → {new}", "en": "price {old} → {new}"},
    "log_category": {"tr": "kategori {old} → {new}", "de": "Kategorie {old} → {new}", "en": "category {old} → {new}"},
    "log_variants": {"tr": "seçenekler {old} → {new}", "de": "Varianten {old} → {new}", "en": "options {old} → {new}"},
    "log_allergens": {"tr": "alerjenler {old} → {new}", "de": "Allergene {old} → {new}", "en": "allergens {old} → {new}"},
    "log_min_order": {"tr": "Minimum tutar {old} → {new}", "de": "Mindestbestellwert {old} → {new}",
                      "en": "Minimum order {old} → {new}"},
    "log_campaigns_off": {"tr": "Artık ucuz olmadığı için kapanan kampanya: {names}",
                          "de": "Aktion ausgeschaltet, weil sie nicht mehr günstiger ist: {names}",
                          "en": "Campaign switched off, it is no longer cheaper: {names}"},
    "log_campaigns_removed": {"tr": "Silinen kampanya: {names}", "de": "Gelöschte Aktion: {names}",
                              "en": "Deleted campaign: {names}"},
    "log_campaigns_left": {"tr": "Şu kampanyadan da çıktı: {names}", "de": "Auch aus dieser Aktion entfernt: {names}",
                           "en": "Taken out of this campaign too: {names}"},
    "nothing": {"tr": "yok", "de": "keine", "en": "none"},
    "unknown": {"tr": "bilinmiyor", "de": "unbekannt", "en": "unknown"},
    "error_undo": {"tr": "Geri alınmadı: Menü bu arada yine değişti. Son değişikliklere bak.",
                   "de": "Nicht rückgängig gemacht: Die Karte wurde inzwischen wieder geändert. Siehe Letzte Änderungen.",
                   "en": "Not undone: the menu was changed again meanwhile. See the latest changes."},
    "discount_text": {"tr": "{name} (ayrı ayrı {regular})", "de": "{name} (einzeln {regular})",
                      "en": "{name} (separately {regular})"},
    # Campaigns
    "log_campaign_added": {"tr": "Kampanya eklendi: {name} ({when})", "de": "Aktion hinzugefügt: {name} ({when})",
                           "en": "Campaign added: {name} ({when})"},
    "log_campaign_changed": {"tr": "Kampanya değişti: {old} ({old_when}) → {name} ({when})",
                             "de": "Aktion geändert: {old} ({old_when}) → {name} ({when})",
                             "en": "Campaign changed: {old} ({old_when}) → {name} ({when})"},
    "log_campaign_removed": {"tr": "Kampanya silindi: {name}", "de": "Aktion gelöscht: {name}",
                             "en": "Campaign deleted: {name}"},
    "log_campaign_on": {"tr": "Kampanya açıldı: {name} ({when})", "de": "Aktion eingeschaltet: {name} ({when})",
                        "en": "Campaign switched on: {name} ({when})"},
    "log_campaign_off": {"tr": "Kampanya kapatıldı: {name}", "de": "Aktion ausgeschaltet: {name}",
                         "en": "Campaign switched off: {name}"},
    "log_commission_rate": {"tr": "Karşılaştırılan komisyon {old} → {new}", "de": "Vergleichsprovision {old} → {new}",
                            "en": "Commission compared with {old} → {new}"},
    "every_day": {"tr": "her gün", "de": "jeden Tag", "en": "every day"},
    "from_day": {"tr": "{day} tarihinden itibaren", "de": "ab {day}", "en": "from {day}"},
    "until_day": {"tr": "son gün {day}", "de": "bis {day}", "en": "until {day}"},
}


def text(key: str, lang: str, **fmt) -> str:
    return TEXTS[key].get(lang, TEXTS[key]["de"]).format(**fmt)


def names_text(rules: list, lang: str) -> str:
    return ", ".join(r.get(lang) or r["de"] for r in rules)


def describe(change: dict, menu: dict, lang: str) -> str:
    """One line of the list of changes, from the stored old and new values."""
    kind, d = change["kind"], change["details"]

    def shown(field, value):
        if field in ("price", "min_order"):
            return order_flow.money(menu, value, lang)
        if field == "commission_rate":
            return percent_text(value, lang)
        if field == "category":
            return order_flow.category_name(menu, value, lang)
        if field == "variants":
            return " / ".join(value) or text("nothing", lang)
        if field == "allergens":
            return text("unknown", lang) if value is None else allergens.names(value, lang) or text("nothing", lang)
        return value

    def pair(field, old, new):
        return text("log_" + field, lang, old=shown(field, old), new=shown(field, new))

    if kind == "hours":
        times = [" – ".join(d[k]) if d[k] else _CLOSED[lang] for k in ("old", "new")]
        return f"{opening_hours.weekday_name(d['weekday'], lang)}: {times[0]} → {times[1]}"
    if kind == "min_order":
        return pair(kind, d["old"], d["new"])
    if kind == "commission_rate":
        return pair(kind, d["old"], d["new"])
    if kind.startswith("campaign_"):
        old = d.get("old") or d
        when = when_text(d, lang)
        if kind == "campaign_changed" and d.get("off"):  # changed, but it still does not count
            when += ", " + text("still_off", lang)
        return text("log_" + kind, lang, name=names_text([d["names"]], lang), when=when,
                    old=names_text([old["names"]], lang), old_when=when_text(old, lang))
    if kind == "changed":
        line = text("log_changed", lang, name=d["name"], what="; ".join(pair(f, *v) for f, v in d["fields"].items()))
    else:
        line = text("log_" + kind, lang, name=d["name"], price=shown("price", d["price"]))
    for key in ("campaigns_off", "campaigns_removed", "campaigns_left"):
        if d.get(key):
            line += ". " + text("log_" + key, lang, names=names_text(d[key], lang))
    if d.get("bundles"):  # their price stayed: the owner should see what the discount is now
        line += ". " + text("in_campaign", lang, names=", ".join(bundle_text(b, menu, lang) for b in d["bundles"]))
    return line


def bundle_text(bundle: dict, menu: dict, lang: str) -> str:
    """A bundle of menu_edit.bundles_with: its price next to what the products cost alone."""
    name = names_text([bundle["names"]], lang)
    if not bundle["active"]:
        return text("campaign_off", lang, name=name)
    return text("bundle_price" if bundle.get("own_name", True) else "discount_text", lang, name=name, **{
        k: order_flow.money(menu, bundle[k], lang) for k in ("price", "regular")})


def campaign_text(rule: dict, menu: dict, lang: str) -> str:
    """The name of a campaign, and for a bundle what its products cost without it."""
    name = campaigns.rule_name(rule, lang, menu)
    if rule["type"] != "bundle":
        return name
    return bundle_text({"names": {"de": name}, "own_name": bool(rule.get("name")), "active": True,
                        "price": float(rule["price"]), "regular": campaigns.regular_price(menu, rule)}, menu, lang)


def percent_text(value: float, lang: str) -> str:
    number = f"{value:g}".replace(".", "," if lang != "en" else ".")
    return {"tr": f"%{number}", "de": f"{number} %"}.get(lang, f"{number}%")


def when_text(rule: dict, lang: str) -> str:
    """When a campaign counts: "Montag, Dienstag, bis 31.12.2026"."""
    days = [opening_hours.weekday_name(n, lang) for n in campaigns.weekdays(rule)]
    parts = [", ".join(days) or text("every_day", lang)]
    for key, field in (("from_day", "valid_from"), ("until_day", "valid_until")):
        if rule.get(field):
            parts.append(text(key, lang, day=f"{date.fromisoformat(rule[field]):%d.%m.%Y}"))
    return ", ".join(parts)


_CLOSED = {"tr": "kapalı", "de": "geschlossen", "en": "closed"}


def _just_now(stamp: str) -> bool:
    return datetime.now(timezone.utc) - datetime.fromisoformat(stamp) < DOUBLE_TAP


class Changes:
    """
    Adds the pages "latest changes" and "undo" to the panel. `logged_in`, `page`:
    see panel.create_blueprint. `go(endpoint, *note)` redirects after a change,
    `read_note()` is what it left for the next page.
    """

    def __init__(self, bp, logged_in, page, go, read_note):
        self.read_note = read_note

        def changes_page(error: str = "", code: int = 200):
            rows = [{"id": c["id"], "text": self.text(c), "undone": bool(c["undone_at"]), "undoable": c["undoable"],
                     "when": f"{datetime.fromisoformat(c['created_at']).astimezone(g.restaurant.tz):%d.%m. %H:%M}"}
                    for c in db.list_panel_changes(g.restaurant.id)]
            return page("changes", code, restaurant=g.restaurant, tab="menu", error=error, changes=rows)

        @bp.get("/changes")
        @logged_in
        def changes():
            return changes_page()

        @bp.post("/undo")
        @logged_in
        def undo():
            wanted = request.form.get("change", "")
            undone = re.fullmatch(r"\d{1,15}", wanted, re.ASCII) and db.undo_menu_change(g.restaurant.id, int(wanted))
            change = self._find(wanted)
            if change and (undone or change["undone_at"] and _just_now(change["undone_at"])):
                # Also for the second tap of a double tap.
                return go("panel.campaigns" if change["kind"].startswith("campaign_") else "panel.menu", "undone", wanted)
            return changes_page("error_undo", 400)

        @bp.get("/undo")
        def reloaded_undo():
            """The address of a form's result page, opened again."""
            return go("panel.changes")

    @staticmethod
    def text(change: dict) -> str:
        return describe(change, g.restaurant.menu, g.lang)

    @staticmethod
    def _find(change_id: str):
        return next((c for c in db.list_panel_changes(g.restaurant.id) if str(c["id"]) == change_id), None)

    def confirmation(self) -> dict:
        """What the change before left for this page: {"done": text, "undo": its button or None}."""
        what, wanted = (self.read_note() + [""])[:2]
        change = self._find(wanted)
        if what == "same":
            return {"done": text("nothing_changed", g.lang), "undo": None}
        if change is None:
            return {"done": "", "undo": None}
        if what == "undone":
            return {"done": text("done_undone", g.lang, change=self.text(change)), "undo": None}
        return {"done": self.text(change), "undo": {
            "action": url_for("panel.undo"), "fields": {"change": change["id"]}} if change["undoable"] else None}

    @staticmethod
    def just_changed(kind: str, base: str = None, **details):
        """
        The id (as text) of the menu's latest change, if it is this one and only just made.
        `base`: the menu version of the page it was made on. A second change that looks the
        same comes from a newer page.
        """
        latest = next((c for c in db.list_panel_changes(g.restaurant.id) if c["undoable"]), None)
        if latest and latest["kind"] == kind and base in (None, str(latest["base_version"])) and _just_now(latest["created_at"]) \
                and all(latest["details"].get(k) == v for k, v in details.items()):
            return str(latest["id"])
        return None
