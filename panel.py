"""
The owner's settings page, opened on the phone now and then: server-rendered
HTML in the same Flask app as the bot, no JavaScript.

Login without a password: the owner writes "panel" to the bot from their own
number and gets a link that works once, for LOGIN_LIFETIME. Opening the link
only shows a button (WhatsApp opens links itself for the preview); the button
starts a session on that phone. A cookie set with the button (LOGIN_COOKIE)
ties the two together: the same browser may tap twice, another site cannot tap.

Rules:
- The restaurant always comes from the session, never from a form or the URL.
- Only hashes of the login and session keys are stored.
- No customer data (phone, address, notes) on any page: whoever holds the
  owner's phone gets in here.
- Every POST carries the session's form key (CSRF).
"""

import hashlib
import hmac
import logging
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urlsplit

from flask import Blueprint, abort, g, make_response, redirect, render_template, request, url_for

import db
import opening_hours
import order_flow
import panel_campaigns
import panel_changes
import panel_menu
import panel_summary
import tenants
from panel_menu import amount_text, parse_amount

LOGIN_LIFETIME = timedelta(minutes=10)
SESSION_LIFETIME = timedelta(days=30)
FORM_MAX_BYTES = 64 * 1024
NOTE_LIFETIME = timedelta(minutes=1)
COOKIE = "panel"
LOGIN_COOKIE = "panel_login"    # which browser opened the link
NOTE_COOKIE = "panel_note"      # what the page after a change confirms, once
MAX_MIN_ORDER = 200.0           # a typo such as 1500 would refuse every order
PAUSE = timedelta(hours=1)
CLOSE_AHEAD = timedelta(days=365)
LANGS = order_flow.SUPPORTED_LANGS

TEXTS = {
    "link": {
        "tr": "Panel bağlantın (10 dakika geçerli, bir kez açılır, kimseye gönderme):\n{url}",
        "de": "Ihr Panel-Link (10 Minuten gültig, nur einmal nutzbar, bitte nicht weitergeben):\n{url}",
        "en": "Your panel link (valid for 10 minutes, works once, do not share it):\n{url}"},
    "not_set_up": {
        "tr": "Panel henüz kurulmadı.", "de": "Das Panel ist noch nicht eingerichtet.",
        "en": "The panel is not set up yet."},
    "title": {"tr": "Restoran paneli", "de": "Restaurant-Panel", "en": "Restaurant panel"},
    "log_in": {"tr": "Giriş yap", "de": "Anmelden", "en": "Log in"},
    "log_in_hint": {"tr": "Bu telefon 30 gün hatırlanır.", "de": "Dieses Telefon bleibt 30 Tage angemeldet.",
                    "en": "This phone stays logged in for 30 days."},
    "old_page": {"tr": "Bu sayfa eskimiş, hiçbir şey değişmedi. Paneli yeniden aç.",
                 "de": "Diese Seite ist veraltet, es wurde nichts geändert. Bitte öffnen Sie das Panel neu.",
                 "en": "This page is out of date, nothing was changed. Please open the panel again."},
    "open_panel": {"tr": "Paneli aç", "de": "Panel öffnen", "en": "Open the panel"},
    "open_panel_of": {"tr": "{name} panelini aç", "de": "Panel von {name} öffnen", "en": "Open the panel of {name}"},
    "log_in_first": {
        "tr": "Giriş yapmak için WhatsApp'tan restoranın bot numarasına \"panel\" yaz. Sana yeni bir bağlantı gelir.",
        "de": "Zum Anmelden schreiben Sie per WhatsApp „panel“ an die Bot-Nummer des Restaurants. "
              "Sie erhalten einen neuen Link.",
        "en": "To log in, write \"panel\" to the restaurant's bot number on WhatsApp. You will get a new link."},
    "link_expired": {"tr": "Bu bağlantı artık geçerli değil.", "de": "Dieser Link ist nicht mehr gültig.",
                     "en": "This link is no longer valid."},
    "open": {"tr": "Şu an açık", "de": "Jetzt geöffnet", "en": "Open now"},
    "closed": {"tr": "Şu an kapalı", "de": "Jetzt geschlossen", "en": "Closed now"},
    "paused": {"tr": "Sipariş durduruldu", "de": "Bestellungen gestoppt", "en": "Orders stopped"},
    "switched_off": {"tr": "Bot kapalı", "de": "Bot ausgeschaltet", "en": "Bot switched off"},
    "switched_off_hint": {"tr": "Bot sipariş almıyor. Açtırmak için bize yaz.",
                          "de": "Der Bot nimmt keine Bestellungen an. Bitte melden Sie sich bei uns.",
                          "en": "The bot takes no orders. Please contact us."},
    "closes": {"tr": "Kapanış: {when}", "de": "Schließt {when}", "en": "Closes {when}"},
    "always_open": {"tr": "Her zaman açık", "de": "Durchgehend geöffnet", "en": "Always open"},
    "opens": {"tr": "Açılış: {when}", "de": "Öffnet {when}", "en": "Opens {when}"},
    "resumes": {"tr": "Devam: {when}", "de": "Weiter {when}", "en": "Resumes {when}"},
    "never_opens": {"tr": "Açılacağı bir gün yok. Haftalık saatleri kontrol et.",
                    "de": "Kein Öffnungstag gefunden. Bitte Wochenzeiten prüfen.",
                    "en": "No opening day found. Please check the weekly hours."},
    "stop_orders": {"tr": "Siparişi durdur", "de": "Bestellungen stoppen", "en": "Stop orders"},
    "stop_hint": {"tr": "Verilmiş siparişler etkilenmez. Bot süre bitince kendiliğinden açılır.",
                  "de": "Bereits gesendete Bestellungen bleiben bestehen. Danach öffnet der Bot von selbst.",
                  "en": "Orders already sent are not affected. The bot opens again by itself."},
    "one_hour": {"tr": "1 saat", "de": "1 Stunde", "en": "1 hour"},
    "today": {"tr": "Bugün", "de": "Heute", "en": "Today"},
    "tomorrow": {"tr": "Yarın", "de": "Morgen", "en": "Tomorrow"},
    "pick_dates": {"tr": "Tarih seç", "de": "Datum wählen", "en": "Pick dates"},
    "first_day": {"tr": "İlk kapalı gün", "de": "Erster geschlossener Tag", "en": "First closed day"},
    "last_day": {"tr": "Son kapalı gün", "de": "Letzter geschlossener Tag", "en": "Last closed day"},
    "close_days": {"tr": "Bu günleri kapat", "de": "Diese Tage schließen", "en": "Close on these days"},
    "planned": {"tr": "Kapalı zamanlar", "de": "Geschlossene Zeiten", "en": "Closed times"},
    "until": {"tr": "Şimdi, {when} saatine kadar", "de": "Jetzt, bis {when}", "en": "Now, until {when}"},
    "remove": {"tr": "Kaldır", "de": "Entfernen", "en": "Remove"},
    "removed": {"tr": "Kaldırıldı", "de": "Entfernt", "en": "Removed"},
    "undo": {"tr": "Geri al", "de": "Rückgängig", "en": "Undo"},
    "customer_reads": {"tr": "Müşteri şimdi yazarsa", "de": "Wenn ein Kunde jetzt schreibt",
                       "en": "If a customer writes now"},
    "weekly": {"tr": "Haftalık saatler", "de": "Wochenzeiten", "en": "Weekly hours"},
    "day_closed": {"tr": "Kapalı", "de": "Geschlossen", "en": "Closed"},
    "all_day": {"tr": "Tüm gün", "de": "Ganztägig", "en": "All day"},
    "close_weekday": {"tr": "Bu gün hep kapalı", "de": "An diesem Tag immer geschlossen",
                      "en": "Always closed on this day"},
    "is_closed_weekday": {"tr": "Bu gün şu anda kapalı. Açmak için saatleri girip kaydet.",
                          "de": "Dieser Tag ist geschlossen. Zum Öffnen Zeiten eingeben und speichern.",
                          "en": "This day is closed. To open it, enter the hours and save."},
    "opening": {"tr": "Açılış", "de": "Öffnung", "en": "Opening"},
    "closing": {"tr": "Kapanış", "de": "Schließung", "en": "Closing"},
    "hours_hint": {"tr": "Kapanış açılıştan erkense ertesi güne geçer, örneğin 17:00 – 02:00. "
                         "Tüm gün için 00:00 – 00:00.",
                   "de": "Liegt die Schließung vor der Öffnung, gilt der nächste Tag, z.B. 17:00 – 02:00. "
                         "Ganztägig: 00:00 – 00:00.",
                   "en": "A closing time before the opening time means the next day, e.g. 17:00 – 02:00. "
                         "All day: 00:00 – 00:00."},
    "min_order": {"tr": "Minimum sipariş tutarı (€)", "de": "Mindestbestellwert (€)", "en": "Minimum order (€)"},
    "min_order_hint": {"tr": "0 = yok. Yalnızca teslimat için geçerli. İndirimlerden önceki sepet tutarına bakılır.",
                       "de": "0 = keiner. Gilt nur für Lieferungen. Es zählt der Warenkorb vor Rabatten.",
                       "en": "0 = none. Only for deliveries. The cart before discounts counts."},
    "save": {"tr": "Kaydet", "de": "Speichern", "en": "Save"},
    "back": {"tr": "Vazgeç", "de": "Abbrechen", "en": "Cancel"},
    "log_out": {"tr": "Çıkış yap", "de": "Abmelden", "en": "Log out"},
    "log_out_all": {"tr": "Bütün telefonlardan çık", "de": "Auf allen Telefonen abmelden",
                    "en": "Log out on all phones"},
    # After a change (NOTE_COOKIE) and errors
    "done_paused": {"tr": "{when} saatine kadar sipariş alınmayacak.", "de": "Keine Bestellungen bis {when}.",
                    "en": "No orders until {when}."},
    "done_closed": {"tr": "Kapatıldı: {days}", "de": "Geschlossen: {days}", "en": "Closed: {days}"},
    "done_removed": {"tr": "Artık kapalı değil: {days}", "de": "Nicht mehr geschlossen: {days}",
                     "en": "No longer closed: {days}"},
    "done_resumed": {"tr": "Durdurma kaldırıldı.", "de": "Der Bestellstopp ist aufgehoben.",
                     "en": "Orders are no longer stopped."},
    "done_hours": {"tr": "Saatler kaydedildi.", "de": "Zeiten gespeichert.", "en": "Hours saved."},
    "done_min_order": {"tr": "Minimum tutar kaydedildi.", "de": "Mindestbestellwert gespeichert.",
                       "en": "Minimum order saved."},
    "error_dates": {"tr": "Kaydedilmedi: Tarihler bugünden başlamalı, son gün ilk günden önce olamaz, "
                          "en fazla bir yıl ilerisi seçilebilir.",
                    "de": "Nicht gespeichert: Die Tage müssen ab heute liegen, höchstens ein Jahr voraus, "
                          "und der letzte Tag darf nicht vor dem ersten liegen.",
                    "en": "Not saved: the days must start today or later, at most a year ahead, "
                          "and the last day cannot be before the first."},
    "error_hours": {"tr": "Kaydedilmedi: Açılış ve kapanışı 11:00 gibi yaz. İkisi aynı olamaz (tüm gün: 00:00 – 00:00).",
                    "de": "Nicht gespeichert: Zeiten wie 11:00 angeben. Beide dürfen nicht gleich sein "
                          "(ganztägig: 00:00 – 00:00).",
                    "en": "Not saved: enter times like 11:00. They cannot be equal (all day: 00:00 – 00:00)."},
    "error_min_order": {"tr": "Kaydedilmedi: 0 ile 200 arasında, 12,50 gibi bir tutar yaz.",
                        "de": "Nicht gespeichert: Betrag zwischen 0 und 200, z.B. 12,50.",
                        "en": "Not saved: enter an amount between 0 and 200, e.g. 12.50."},
}

for part in (panel_changes, panel_menu, panel_campaigns, panel_summary):
    TEXTS.update(part.TEXTS)

DONE = ("paused", "closed", "removed", "resumed", "hours", "min_order")


def text(key: str, lang: str, **fmt) -> str:
    return TEXTS[key].get(lang, TEXTS[key]["de"]).format(**fmt)


def digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def form_key(session_key: str) -> str:
    """The CSRF value in every form of this session. It does not reveal the session key."""
    return digest("form:" + session_key)


# ---------------------------------------------------------------------------
# Login link (asked for over WhatsApp)
# ---------------------------------------------------------------------------

def usable_base_url(base_url: str) -> bool:
    """The keys travel in the URL and a cookie: https only, except on this machine."""
    parts = urlsplit(base_url or "")
    return parts.scheme == "https" and bool(parts.hostname) or \
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")


def login_message(restaurant: tenants.Restaurant, base_url: str, lang: str) -> str:
    """The answer to the owner's "panel": a new link; an unused older one stops working."""
    if not usable_base_url(base_url):
        return text("not_set_up", lang)
    key = secrets.token_urlsafe(32)
    db.create_panel_login(restaurant.id, digest(key), LOGIN_LIFETIME, restaurant.owner_phone)
    return text("link", lang, url=f"{base_url}/panel/login/{key}")


def hide_login_keys(record: logging.LogRecord) -> bool:
    """A filter for the web server's log: whoever reads it must not be able to log in."""
    record.msg = _LOGIN_PATH.sub(r"\1...", record.getMessage())
    record.args = None
    return True


_LOGIN_PATH = re.compile(r"(/panel/login/)[^\s\"?]+")


# ---------------------------------------------------------------------------
# What the status page shows
# ---------------------------------------------------------------------------

def day_text(day: date, lang: str) -> str:
    return f"{opening_hours.weekday_name(day.weekday(), lang)}, {day:%d.%m.}"


def days_text(first: date, last: date, lang: str) -> str:
    return day_text(first, lang) + (f" – {day_text(last, lang)}" if last != first else "")


def until_text(ends: datetime, now: datetime, lang: str) -> str:
    """When a pause ends, with the day if it is not today."""
    ends = opening_hours.round_up(ends.astimezone(now.tzinfo))
    return f"{ends:%H:%M}" if ends.date() == now.date() else f"{day_text(ends.date(), lang)} {ends:%H:%M}"


def closures(rows: list, schedule: opening_hours.Schedule, now: datetime, lang: str) -> list:
    """The closures that still matter, as {"id", "text"}, oldest first."""
    shown = []
    for row in sorted(rows, key=lambda r: r["first_day"] or r["starts_at"]):
        if row["first_day"]:
            first, last = date.fromisoformat(row["first_day"]), date.fromisoformat(row["last_day"])
            # Yesterday still counts while the shift it removed would be running.
            if last < now.date() and not (last == now.date() - timedelta(days=1)
                                          and schedule.regular_end(last) > now):
                continue
            label = days_text(first, last, lang)
        else:
            ends = datetime.fromisoformat(row["ends_at"])  # compared in UTC: the clocks may change
            if ends <= now.astimezone(timezone.utc):
                continue
            label = text("until", lang, when=until_text(ends, now, lang))
        shown.append({"id": row["id"], "text": label})
    return shown


def status_view(restaurant: tenants.Restaurant, now: datetime, lang: str, closed_text, removed: dict = None) -> dict:
    """`removed`: the closure taken out just now. It keeps its line, so a second tap does not hit the next one."""
    schedule = restaurant.schedule
    shift, paused, opens = schedule.current_shift(now), schedule.is_paused(now), schedule.next_opening(now)
    is_open = restaurant.active and schedule.is_open(now)
    if not restaurant.active:
        state, detail = "switched_off", text("switched_off_hint", lang)
    elif is_open:
        state = "open"
        ends = schedule.open_until(now)
        detail = text("closes", lang, when=opening_hours.when_text(ends.astimezone(schedule.tz), now, lang)) \
            if ends else text("always_open", lang)
    else:
        state = "paused" if paused and shift else "closed"
        detail = text("never_opens", lang) if opens is None else text(
            "resumes" if state == "paused" else "opens", lang, when=opening_hours.when_text(opens, now, lang))

    today = schedule.business_day(now)
    days = []
    for key, day in (("today", today), ("tomorrow", today + timedelta(days=1))):
        own = schedule.shift(day)
        # Closed or over: the button stays in its place, so a second tap never hits the next one.
        days.append({"label": text(key, lang), "day": day.isoformat(), "active": bool(own and own[1] > now),
                     "text": day_text(day, lang) if own else text("day_closed", lang)})
    weekly = []
    for weekday in range(7):
        hours = schedule.hours(weekday)
        weekly.append({"weekday": weekday, "name": opening_hours.weekday_name(weekday, lang),
                       "hours": text("day_closed", lang) if hours is None
                       else text("all_day", lang) if hours == ("00:00", "00:00") else " – ".join(hours)})
    return {
        "state": state, "detail": detail,
        "can_pause": is_open or paused or (
            opens is not None and opens.astimezone(timezone.utc) - now.astimezone(timezone.utc) < PAUSE),
        "days": days, "tomorrow": days[1]["day"], "min_day": today.isoformat(),
        "max_day": (now.date() + CLOSE_AHEAD).isoformat(),
        "closures": closures(db.list_closures(restaurant.id) + ([removed] if removed else []), schedule, now, lang),
        "customer_reads": closed_text(restaurant, lang) if restaurant.active and not is_open else "",
        "weekly": weekly, "min_order": amount_text(restaurant.min_order, lang),
    }


# ---------------------------------------------------------------------------
# Form values
# ---------------------------------------------------------------------------

def parse_day(value: str):
    """date from "YYYY-MM-DD", or None."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value or "", re.ASCII):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def create_blueprint(closed_text, base_url: str, stored_pdf_url) -> Blueprint:
    """
    `closed_text(restaurant, lang)`: what a customer is told while no orders
    are taken. `stored_pdf_url(restaurant)`: the menu PDF, also an outdated one.
    """
    secure_cookie = urlsplit(base_url).scheme != "http"  # http only works on this machine, see usable_base_url
    bp = Blueprint("panel", __name__, url_prefix="/panel")

    def page(template: str, status: int = 200, lang: str = None, **values):
        lang = lang or g.lang
        return render_template(f"panel/{template}.html", lang=lang, t=lambda key, **fmt: text(key, lang, **fmt),
                               form_key=g.get("form_key", ""), **values), status

    def owner_lang(restaurant) -> str:
        return restaurant.owner_lang if restaurant.owner_lang in LANGS else "de"

    def visitor_lang() -> str:
        return request.accept_languages.best_match(LANGS) or "de"

    def logged_in(view):
        """Resolve the session to its restaurant; check the form key of a POST."""
        @wraps(view)
        def wrapper(*args, **kwargs):
            key, restaurant = session_restaurant()
            if restaurant is None:
                return page("message", 401, visitor_lang(), message="log_in_first")
            if request.method == "POST" and not hmac.compare_digest(
                    request.form.get("key", "").encode(), form_key(key).encode()):
                # e.g. a page from before the last login
                return page("message", 403, visitor_lang(), message="old_page",
                            to_panel=text("open_panel", visitor_lang()))
            g.restaurant, g.session_key, g.form_key = restaurant, key, form_key(key)
            g.lang = owner_lang(restaurant)
            return view(*args, **kwargs)
        return wrapper

    def session_restaurant():
        key = request.cookies.get(COOKIE, "")
        return key, tenants.for_id(db.panel_session(digest(key))) if key else None

    def set_cookie(response, name: str, value: str, lifetime: timedelta, path: str = "/panel"):
        response.set_cookie(name, value, max_age=lifetime, path=path, secure=secure_cookie, httponly=True,
                            samesite="Lax")

    def go(endpoint: str, *note: str, **values):
        """
        Redirect after a change, so that reloading does not repeat it. What
        the next page confirms goes into a cookie, not into the address: a
        reopened tab or a link must not claim something that is not so.
        """
        response = make_response(redirect(url_for(endpoint, **values), 303))
        if note:
            set_cookie(response, NOTE_COOKIE, "|".join(note), NOTE_LIFETIME)
        return response

    def done(*note: str):
        return go("panel.status", *note)

    def read_note() -> list:
        """What the change before left for this page. Read once, `protect` deletes it."""
        g.note_read = True
        return request.cookies.get(NOTE_COOKIE, "").split("|")

    def status_page(error: str = "", code: int = 200):
        now = datetime.now(g.restaurant.tz)
        what, start, end = (read_note() + ["", ""])[:3]
        first, last = parse_day(start), parse_day(end)
        note, removed, undo = "", None, None
        if error or what not in DONE:
            pass
        elif what == "paused":
            ends = max((e for s, e in g.restaurant.schedule.pauses if s <= now < e), default=None)
            note = text("done_paused", g.lang, when=until_text(ends, now, g.lang)) if ends else ""
        elif what not in ("closed", "removed"):
            note = text("done_" + what, g.lang)
        elif first and last:
            note = text("done_" + what, g.lang, days=days_text(first, last, g.lang))
            if what == "removed":
                removed = {"id": None, "first_day": start, "last_day": end}
                undo = {"action": url_for("panel.close"), "fields": {
                    "first": max(first, g.restaurant.schedule.business_day(now)).isoformat(), "last": end}}
        return page("status", code, restaurant=g.restaurant, tab="status", error=error, done=note, undo=undo,
                    **status_view(g.restaurant, now, g.lang, closed_text, removed))

    @bp.before_request
    def refuse_huge_forms():
        request.max_content_length = FORM_MAX_BYTES  # also counts a body sent without its length
        if (request.content_length or 0) > FORM_MAX_BYTES:
            abort(413)

    @bp.after_request
    def protect(response):
        if g.get("note_read") and NOTE_COOKIE in request.cookies:
            response.delete_cookie(NOTE_COOKIE, path="/panel")
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Robots-Tag"] = "noindex"
        return response

    @bp.get("/login/<key>")
    def login(key):
        restaurant_id = db.panel_login(digest(key))
        if restaurant_id is None:
            return used_link()
        response = make_response(page("login", lang=visitor_lang(), restaurant=tenants.for_id(restaurant_id)))
        set_cookie(response, LOGIN_COOKIE, request.cookies.get(LOGIN_COOKIE) or secrets.token_urlsafe(32),
                   LOGIN_LIFETIME, "/panel/login")
        return response

    def used_link():
        """If this phone is logged in, offer that panel by name: the link may be for another restaurant."""
        _, restaurant = session_restaurant()
        lang = owner_lang(restaurant) if restaurant else visitor_lang()
        return page("message", 410, lang, message="log_in_first", heading="link_expired",
                    to_panel=text("open_panel_of", lang, name=restaurant.name) if restaurant else "")

    @bp.post("/login/<key>")
    def start_session(key):
        browser = request.cookies.get(LOGIN_COOKIE)
        if not browser:  # sent by another site, or the page is too old
            return used_link() if db.panel_login(digest(key)) is None else redirect(request.path, 303)
        # Two taps on a slow connection: the phone only keeps the second answer, so both start the same session.
        session_key = digest(f"session:{key}:{browser}")
        if db.redeem_panel_login(digest(key), digest(session_key), SESSION_LIFETIME) is None \
                and db.panel_session(digest(session_key)) is None:
            return used_link()
        old_key = request.cookies.get(COOKIE, "")
        old_restaurant = db.panel_session(digest(old_key))
        if old_restaurant and old_key != session_key:  # this phone cannot use it any more
            db.end_panel_sessions(old_restaurant, digest(old_key))
        response = make_response(redirect(url_for("panel.status"), 303))
        set_cookie(response, COOKIE, session_key, SESSION_LIFETIME)
        return response

    @bp.post("/logout")
    @logged_in
    def logout():
        if request.form.get("all"):
            db.end_panel_sessions(g.restaurant.id)
        else:
            db.end_panel_sessions(g.restaurant.id, digest(g.session_key))
        response = make_response(page("message", message="log_in_first"))
        response.delete_cookie(COOKIE, path="/panel")
        return response

    @bp.get("/", strict_slashes=False)
    @logged_in
    def status():
        return status_page()

    @bp.post("/pause")
    @logged_in
    def pause():
        db.extend_pause(g.restaurant.id, PAUSE)
        return done("paused")

    @bp.post("/close")
    @logged_in
    def close():
        first = parse_day(request.form.get("first"))
        last = parse_day(request.form.get("last") or request.form.get("first"))
        now = datetime.now(g.restaurant.tz)
        if not first or not last or not \
                g.restaurant.schedule.business_day(now) <= first <= last <= now.date() + CLOSE_AHEAD:
            return status_page("error_dates", 400)
        db.add_closed_days(g.restaurant.id, first, last)
        return done("closed", first.isoformat(), last.isoformat())

    @bp.post("/reopen")
    @logged_in
    def reopen():
        closure = request.form.get("closure", "")
        removed = db.remove_closure(g.restaurant.id, int(closure)) \
            if re.fullmatch(r"\d{1,15}", closure, re.ASCII) else None
        if not removed:
            return done()
        return done("removed", removed["first_day"], removed["last_day"]) if removed["first_day"] else done("resumed")

    @bp.get("/pause")
    @bp.get("/close")
    @bp.get("/reopen")
    @bp.get("/min-order")
    @bp.get("/logout")
    def reloaded():
        """The address of a form's result page, opened again: nothing to do there."""
        return done()

    @bp.get("/hours/<int:weekday>")
    @logged_in
    def hours(weekday):
        if weekday > 6:
            abort(404)
        current = g.restaurant.schedule.hours(weekday)
        return hours_page(weekday, current is None, *(current or ("11:00", "22:00")))

    def hours_page(weekday, closed, open_time, close_time, error="", code=200):
        return page("hours", code, restaurant=g.restaurant, tab="status", error=error, weekday=weekday, closed=closed,
                    name=opening_hours.weekday_name(weekday, g.lang), open_time=open_time, close_time=close_time)

    @bp.post("/hours/<int:weekday>")
    @logged_in
    def save_hours(weekday):
        if weekday > 6:
            abort(404)
        closed = bool(request.form.get("closed"))  # the button "always closed", not a state
        times = request.form.get("open", ""), request.form.get("close", "")
        old = g.restaurant.schedule.hours(weekday)
        try:
            if not closed and not all(times):
                raise ValueError("times missing")
            db.set_opening_hours(g.restaurant.id, weekday, *((None, None) if closed else times))
        except ValueError:
            return hours_page(weekday, old is None, *times, "error_hours", 400)
        new = None if closed else times
        if new != old:
            db.log_panel_change(g.restaurant.id, "hours", {"weekday": weekday, "old": old, "new": new})
        return done("hours")

    @bp.post("/min-order")
    @logged_in
    def min_order():
        amount = parse_amount(request.form.get("amount"))
        if amount is None or amount > MAX_MIN_ORDER:
            return status_page("error_min_order", 400)
        db.update_restaurant(g.restaurant.id, min_order=amount)
        if amount != g.restaurant.min_order:
            db.log_panel_change(g.restaurant.id, "min_order", {"old": g.restaurant.min_order, "new": amount})
        return done("min_order")

    changes = panel_changes.Changes(bp, logged_in, page, go, read_note)
    panel_menu.add_routes(bp, logged_in, page, go, changes, stored_pdf_url)
    panel_campaigns.add_routes(bp, logged_in, page, go, changes)
    panel_summary.add_routes(bp, logged_in, page, go, read_note)
    return bp
