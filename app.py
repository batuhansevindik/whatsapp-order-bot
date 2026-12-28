"""
Automated WhatsApp ordering bot, one deployment for many restaurants.

Flow: Meta WhatsApp Cloud API webhook -> signature check (app secret) ->
each message stored in the inbox, 200 to Meta at once -> worker: restaurant
resolved from the message's phone_number_id -> (security filter) -> order
understanding with Claude -> validation in code (price always from code) ->
SQLite storage + owner notification -> replies through the Graph API.

Every function below that touches data receives the message's
`tenants.Restaurant`; there are no global restaurant settings.
"""

import copy
import hashlib
import hmac
import os
import re
import json
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from flask import Flask, Response, abort, request
import anthropic
import waitress

import allergens
import db
import delivery
import menu_lists
import opening_hours
import order_flow
import owner_commands
import panel
import tenants
import whatsapp_cloud

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("whatsapp-bot")
logging.getLogger("werkzeug").addFilter(panel.hide_login_keys)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def env_flag(name: str, default: str = "on") -> bool:
    return os.environ.get(name, default).strip().lower() not in ("off", "false", "0", "no")


# All secrets are read only from the environment, never hard-coded. These are
# platform settings (one Meta app for all restaurants), not restaurant settings.
# META_ACCESS_TOKEN: System User token of the Meta business that holds the
#   restaurants' numbers. A restaurant whose number sits in its own WhatsApp
#   Business Account can carry its own token (restaurants.meta_access_token).
# META_APP_SECRET: signs every webhook POST (X-Hub-Signature-256).
# META_VERIFY_TOKEN: any random string; typed into the Meta app's webhook setup.
META_ACCESS_TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
META_APP_SECRET = os.environ.get("META_APP_SECRET", "").strip()
META_VERIFY_TOKEN = os.environ.get("META_VERIFY_TOKEN", "").strip()
META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v26.0").strip()
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")

# Webhook security: every POST to /webhook must carry a valid
# X-Hub-Signature-256. Set META_SIGNATURE_CHECK=off ONLY for local tests.
META_SIGNATURE_CHECK = env_flag("META_SIGNATURE_CHECK")
# Public base URL of this app (e.g. https://bot.example.com), used to link
# menu PDFs served from static/menus/.
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
# "thread": a background worker handles the inbox (production).
# "sync": the webhook request handles its own messages before answering
# (tests and local debugging; Meta may retry if this takes long).
INBOX_MODE = os.environ.get("INBOX_MODE", "thread").strip().lower()

# Haiku: the model only fills a small fixed schema, the code decides the rest
# (CLAUDE.md rule 1), so the cheapest current model is enough. A forced tool
# call skips thinking on this model, which keeps calls short.
CLAUDE_MODEL = "claude-haiku-5-5"
MAX_HISTORY = 10  # customer messages kept per number (only for language detection)
MAX_QUANTITY_PER_ITEM = order_flow.MAX_QTY_PER_LINE  # blocks prank orders like "1000 Döner"
# A conversation untouched for this long counts as abandoned and starts fresh.
CONVERSATION_TTL = timedelta(hours=2)
# An order the owner has not decided: remind the owner after REMIND_OWNER_AFTER,
# then tell the customer after TELL_CUSTOMER_AFTER more. The order stays open:
# the kitchen may be cooking without having tapped "accept".
REMIND_OWNER_AFTER = timedelta(minutes=5)
TELL_CUSTOMER_AFTER = timedelta(minutes=10)
# After a long outage the owner is no longer sent an order this old as if it
# were fresh; the customer is told that it was not confirmed.
FOLLOWUP_MAX_AGE = timedelta(hours=1)
# How long "where is my food?" and "cancel" refer to the last order.
RECENT_ORDER = timedelta(hours=3)
# A note or address can change an accepted order until its ETA plus a margin.
DEFAULT_ETA = timedelta(minutes=60)
LATE_MARGIN = timedelta(minutes=30)

app = Flask(__name__)
# Anyone can send to the webhook, and its body is read before the signature can
# be checked. Meta's payloads have at most 3 MB; the panel has its own, smaller limit.
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024

# Anthropic client (leave None if no key; checked at call time). A short
# timeout: one worker handles messages one by one, so a hanging call must not
# hold up every restaurant (and must end well before db.INBOX_STALE).
anthropic_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=20.0, max_retries=1) \
    if ANTHROPIC_API_KEY else None
# A message whose handling raised is tried this many times in total.
MAX_ATTEMPTS = 3

# Restaurants, menus, conversation state and orders live in SQLite (see
# db.py). Add restaurants with the admin CLI (admin.py).
db.init_db()


# New at every start and kept nowhere: with a plain hash, whoever reads the log
# could try all phone numbers until one fits.
_MASK_KEY = secrets.token_bytes(32)


def mask(phone: str) -> str:
    """Log-safe stand-in for a phone number (DSGVO): the same for one number until the next start."""
    if not phone:
        return "-"
    return "p_" + hmac.new(_MASK_KEY, db.bare_number(phone).encode(), hashlib.sha256).hexdigest()[:10]


# ---------------------------------------------------------------------------
# 3) Prompt-injection pre-filter
# ---------------------------------------------------------------------------

# Multi-word phrases only, matched on word boundaries. Single words such as
# "unut", "kostenlos" or "admin" were removed: as substrings they blocked normal
# orders ("unutmayın, soğansız olsun", "Ist die Lieferung kostenlos?").
# This filter is only a cheap first layer: prices and totals are always
# recalculated in code (validate_order), so a missed injection cannot change money.
SUSPICIOUS_PATTERNS = [
    # Turkish
    r"talimat\w* unut\w*",
    r"sistem prompt\w*",
    r"yönetici mod\w*",
    r"ücretsiz yap\w*",
    r"bedava yap\w*",
    r"indirim ekle\w*",
    # English
    r"ignore (all |your |the )?(previous |prior )?instructions",
    r"ignore previous",
    r"system prompt",
    r"you are now",
    r"developer mode",
    # German
    r"vergiss (alle |deine |die )?(vorherigen )?anweisungen",
    r"system-?prompt",
    r"entwicklermodus",
    r"du bist jetzt",
    r"kostenlos machen",
    r"rabatt hinzufügen",
]

_SUSPICIOUS_RE = re.compile(
    r"\b(?:" + "|".join(p.replace(" ", r"\s+") for p in SUSPICIOUS_PATTERNS) + r")\b",
    re.IGNORECASE,
)


def looks_suspicious(message: str) -> bool:
    """Does the message contain one of the known manipulation phrases? (case-insensitive)"""
    # Turkish capital "İ" does not case-fold to "i"; normalize it first.
    return bool(_SUSPICIOUS_RE.search(message.replace("İ", "I")))


# ---------------------------------------------------------------------------
# Multilingual fixed messages + simple language detection
# ---------------------------------------------------------------------------
#
# Short system messages that return without ever calling Claude (empty,
# suspicious, cancel, closed, error). The order-flow texts live in order_flow.py. Instead we keep a dictionary
# in three fixed languages (de/tr/en) and roughly guess the incoming language.
# If unclear, the DEFAULT is German ("de") — the target audience is mostly German.

DEFAULT_LANG = "de"
SUPPORTED_LANGS = ("de", "tr", "en")

# Owner-notification labels, in each restaurant's owner language (owner_lang).
OWNER_LABELS = {
    "en": {"new_order": "🆕 New order", "reminder": "⏰ Still waiting: order",
           "changed": "✏️ CHANGED: order",
           "mark_reminder": "⏰ REMINDER, still waiting", "mark_changed": "✏️ CHANGED",
           "mark_cancelled": "🚫 CANCELLED, do not prepare", "before": "before",
           "address": "Address", "note": "Note",
           "allergy": "⚠️ ALLERGY", "check": "❗ PLEASE READ",
           "recognised": "Recognised automatically, may be incomplete", "pickup": "🏃 PICKUP (the customer collects it)",
           "delivery_fee": "Delivery fee", "payment": "Payment",
           "total": "Total", "customer_lang": "Customer language"},
    "de": {"new_order": "🆕 Neue Bestellung", "reminder": "⏰ Noch offen: Bestellung",
           "changed": "✏️ GEÄNDERT: Bestellung",
           "mark_reminder": "⏰ ERINNERUNG, noch offen", "mark_changed": "✏️ GEÄNDERT",
           "mark_cancelled": "🚫 STORNIERT, nicht zubereiten", "before": "vorher",
           "address": "Adresse", "note": "Anmerkung",
           "allergy": "⚠️ ALLERGIE", "check": "❗ BITTE LESEN",
           "recognised": "Automatisch erkannt, evtl. unvollständig", "pickup": "🏃 ABHOLUNG (der Kunde holt selbst ab)",
           "delivery_fee": "Lieferung", "payment": "Zahlung",
           "total": "Gesamt", "customer_lang": "Kundensprache"},
    "tr": {"new_order": "🆕 Yeni sipariş", "reminder": "⏰ Hâlâ bekliyor: sipariş",
           "changed": "✏️ DEĞİŞTİ: sipariş",
           "mark_reminder": "⏰ HATIRLATMA, hâlâ bekliyor", "mark_changed": "✏️ DEĞİŞTİ",
           "mark_cancelled": "🚫 İPTAL EDİLDİ, hazırlamayın", "before": "önceki",
           "address": "Adres", "note": "Not",
           "allergy": "⚠️ ALERJİ", "check": "❗ LÜTFEN OKU",
           "recognised": "Otomatik çeviri, eksik olabilir", "pickup": "🏃 GEL-AL (müşteri kendisi alacak)",
           "delivery_fee": "Teslimat ücreti", "payment": "Ödeme",
           "total": "Toplam", "customer_lang": "Müşteri Dili"},
}

# Display name of the customer's language, shown in the owner's language.
LANG_NAMES = {
    "en": {"de": "German", "tr": "Turkish", "en": "English"},
    "de": {"de": "Deutsch", "tr": "Türkisch", "en": "Englisch"},
    "tr": {"de": "Almanca", "tr": "Türkçe", "en": "İngilizce"},
}

MESSAGES = {
    "empty": {
        "de": "Bitte schreiben Sie Ihre Bestellung.",
        "tr": "Lütfen siparişinizi yazın.",
        "en": "Please type your order.",
    },
    "suspicious": {
        "de": "Wenn Sie bestellen möchten, können Sie aus dem Menü wählen.",
        "tr": "Sipariş vermek isterseniz menüden seçim yapabilirsiniz.",
        "en": "If you'd like to order, you can choose from the menu.",
    },
    "cancelled": {
        "de": "Ihre Bestellung wurde storniert und Ihr Warenkorb geleert. "
              "Sie können jederzeit eine neue Bestellung aufgeben.",
        "tr": "Siparişiniz iptal edildi ve sepetiniz boşaltıldı. "
              "İstediğiniz zaman yeni bir sipariş verebilirsiniz.",
        "en": "Your order has been cancelled and your cart has been emptied. "
              "You can place a new order anytime.",
    },
    "closed": {
        "de": "Wir haben derzeit geschlossen.",
        "tr": "Şu anda kapalıyız.",
        "en": "We are currently closed.",
    },
    # {when} comes from opening_hours.when_text ("morgen um 11:00 Uhr").
    "closed_until": {
        "de": "Wir haben derzeit geschlossen. Wir öffnen wieder {when}.",
        "tr": "Şu anda kapalıyız. Tekrar açılış: {when}.",
        "en": "We are currently closed. We open again {when}.",
    },
    # During opening hours, the owner stopped orders for a while: not "closed",
    # the shop itself is open.
    "orders_paused": {
        "de": "Wir nehmen gerade keine Bestellungen an. Bestellen können Sie wieder {when}.",
        "tr": "Şu anda sipariş alamıyoruz. Tekrar sipariş verebileceğiniz zaman: {when}.",
        "en": "We are not taking orders right now. You can order again {when}.",
    },
    "cart_kept": {
        "de": "\nIhr Warenkorb bleibt gespeichert, diese Nachricht haben wir aber nicht übernommen. "
              "Bitte schreiben Sie uns dann noch einmal.",
        "tr": "\nSepetiniz duruyor ama bu mesajı işleme almadık. Lütfen o zaman tekrar yazın.",
        "en": "\nYour cart is kept, but this message was not taken into account. "
              "Please write to us again then.",
    },
    "paused": {
        "de": "Wir nehmen derzeit keine Bestellungen über WhatsApp an.",
        "tr": "Şu anda WhatsApp üzerinden sipariş almıyoruz.",
        "en": "We are currently not taking orders over WhatsApp.",
    },
    "welcome": {
        "de": "Willkommen bei {restaurant}! 👋",
        "tr": "{restaurant}'a hoş geldiniz! 👋",
        "en": "Welcome to {restaurant}! 👋",
    },
    "error": {
        "de": "Es ist ein Problem aufgetreten. Bitte geben Sie Ihre Bestellung erneut an.",
        "tr": "Bir sorun oluştu. Lütfen siparişinizi tekrar belirtin.",
        "en": "Something went wrong. Please provide your order again.",
    },
}


def normalize_lang(code) -> str:
    """Reduce a language code to one of the three supported languages; otherwise the default."""
    return code if code in SUPPORTED_LANGS else DEFAULT_LANG


def msg(key: str, lang: str, **fmt) -> str:
    """Fetch the text for the given language from the MESSAGES dict (formatting if needed)."""
    lang = normalize_lang(lang)
    text = MESSAGES[key].get(lang, MESSAGES[key][DEFAULT_LANG])
    return text.format(**fmt) if fmt else text


# Turkish-specific characters (absent in German: ş, ğ, ı, ç and uppercase İ).
_TURKISH_CHARS = set("şğıçİ")

_TURKISH_WORDS = {
    "ve", "bir", "istiyorum", "lütfen", "merhaba", "tane", "adet", "sipariş",
    "teşekkür", "teşekkürler", "evet", "hayır", "selam", "olsun", "için",
}
_GERMAN_WORDS = {
    "ich", "möchte", "bitte", "und", "ein", "eine", "danke", "haben", "mit",
    "ohne", "geschlossen", "bestellung", "hähnchen", "guten", "hallo", "nein",
    "ja", "gerne", "zwei",
}
_ENGLISH_WORDS = {
    "i", "want", "order", "the", "please", "would", "like", "hello", "hi",
    "yes", "no", "thanks", "give", "me", "some", "with", "without",
}


def detect_simple_language(text: str) -> str:
    """
    Library-free, very simple language guess. Used ONLY to show the fixed system
    messages (empty/suspicious/cancel/closed/error) in the right language;
    Claude generates the actual multilingual replies. Defaults to German if unclear.

    Logic: first look at Turkish-specific characters (a definite clue), then count
    how many of each language's common words appear. On a tie/0, German.
    """
    if not text:
        return DEFAULT_LANG

    # If a Turkish-specific character is present, it is almost certainly Turkish.
    if any(ch in _TURKISH_CHARS for ch in text):
        return "tr"

    lowered = text.lower()
    words = set(re.findall(r"[a-zäöüß]+", lowered))

    tr_score = len(words & _TURKISH_WORDS)
    de_score = len(words & _GERMAN_WORDS)
    en_score = len(words & _ENGLISH_WORDS)

    # German-specific ä/ö/ü/ß characters are an extra clue in favor of German.
    if any(ch in text for ch in "äöüß"):
        de_score += 1

    best = max(tr_score, de_score, en_score)
    if best == 0:
        return DEFAULT_LANG  # no clue at all -> default German
    if tr_score == best:
        return "tr"
    if en_score == best and en_score > de_score:
        return "en"
    return "de"


def detect_sender_language(restaurant: tenants.Restaurant, sender: str, incoming: str) -> str:
    """
    Guess the customer's language for the fixed system messages. Since a single
    message (e.g. "iptal") can be misleading, it evaluates all of this number's
    past customer messages together with the incoming message.
    """
    history = db.get_history(restaurant.id, sender, max_age=CONVERSATION_TTL)
    parts = [m["content"] for m in history if m.get("role") == "user"]
    parts.append(incoming or "")
    return detect_simple_language(" ".join(parts))


# ---------------------------------------------------------------------------
# Working-hours check
# ---------------------------------------------------------------------------

def is_within_working_hours(restaurant: tenants.Restaurant, now: datetime = None) -> bool:
    """
    Does the restaurant take orders now, in its own time zone (never the
    server's)? Hours per weekday, closed days and pauses: opening_hours.py.
    `now` can be passed for testing (a naive one is restaurant-local time).
    """
    return restaurant.schedule.is_open(now)


def closed_text(restaurant: tenants.Restaurant, lang: str) -> str:
    """Closed or paused, and when orders are taken again (if within about a year)."""
    now = datetime.now(restaurant.tz)
    opens = restaurant.schedule.next_opening(now)
    if opens is None:
        return msg("closed", lang)
    paused = restaurant.schedule.is_paused(now) and restaurant.schedule.current_shift(now)
    return msg("orders_paused" if paused else "closed_until", lang, when=opening_hours.when_text(opens, now, lang))


BARE_YES = {"ja", "jo", "yes", "evet", "ok", "okay", "tamam", "onay", "bestätigen", "bestellen"}


def refuse_for_cart(restaurant: tenants.Restaurant, sender: str, session: order_flow.Session,
                    message: str) -> bool:
    """
    A typed message with an open cart while closed. Nothing of it is saved, so
    it must not look saved: say so, and require a new summary before the order
    can be confirmed (unless it was only a "yes"). True if the cart will still
    be there at the next opening.
    """
    if not session.cart:
        return False
    if message.strip(" .!👍").lower() not in BARE_YES:
        order_flow.message_missed(session)
    db.save_flow_state(restaurant.id, sender, session.to_dict())
    now = datetime.now(timezone.utc)
    opens = restaurant.schedule.next_opening(now)
    return opens is not None and opens - now < CONVERSATION_TTL


# ---------------------------------------------------------------------------
# 1 + 2) Order flow: Claude interprets, the state machine decides
# ---------------------------------------------------------------------------

def remember_customer_message(restaurant: tenants.Restaurant, sender: str, message: str) -> None:
    """Keep the last few customer messages; used only to guess the language of fixed replies."""
    history = db.get_history(restaurant.id, sender, max_age=CONVERSATION_TTL)
    history.append({"role": "user", "content": message})
    db.save_history(restaurant.id, sender, history[-MAX_HISTORY:])


def load_session(restaurant: tenants.Restaurant, sender: str, lang: str) -> order_flow.Session:
    """
    Read the stored flow state. A missing or unreadable state starts a fresh
    order in the guessed language; Claude's language detection updates it later.
    """
    stored = db.get_flow_state(restaurant.id, sender)
    if stored:
        try:
            return order_flow.Session.from_dict(stored)
        except (TypeError, ValueError, KeyError) as exc:
            logger.warning("Discarding unreadable flow state (%s): %s", mask(sender), exc)
    return order_flow.Session(lang=lang, menu_version=restaurant.menu_version)


def menu_of_session(restaurant: tenants.Restaurant, session: order_flow.Session):
    """The menu this cart was built on, if the owner has changed it since; else None."""
    if not session.cart or session.menu_version in (None, restaurant.menu_version):
        return None
    return restaurant.menu_at(session.menu_version)


def usage_logger(restaurant: tenants.Restaurant):
    """Callback for order_flow.extract: one billing row per Claude call."""
    def log(usage):
        db.log_usage(restaurant.id, db.USAGE_CLAUDE, CLAUDE_MODEL,
                     tokens_in=getattr(usage, "input_tokens", 0) or 0,
                     tokens_out=getattr(usage, "output_tokens", 0) or 0,
                     cache_read=getattr(usage, "cache_read_input_tokens", 0) or 0,
                     cache_write=getattr(usage, "cache_creation_input_tokens", 0) or 0)
    return log


# ---------------------------------------------------------------------------
# 4) Output validation — money is always computed by the code itself
# ---------------------------------------------------------------------------

def validate_order(restaurant: tenants.Restaurant, order: dict):
    """
    Validate that the products in the order exist in the restaurant's menu and
    recompute the subtotal from the menu's real prices. If it does not match the
    order's "subtotal" (or "total" when there is no subtotal) within 0.01, it is
    rejected. Campaign discounts are not part of this check; they are computed
    in campaigns.py from the same cart.

    Returns: (is_valid: bool, computed_total: float, error: str|None)
    """
    items = order.get("items") or []
    if not items:
        return False, 0.0, "Order is empty."

    menu_by_id = restaurant.menu_by_id
    computed_total = 0.0
    for item in items:
        try:
            item_id = int(item["id"])
            quantity = int(item["quantity"])
        except (KeyError, TypeError, ValueError):
            return False, 0.0, "Invalid product format."

        if item_id not in menu_by_id:
            return False, 0.0, f"Product not on the menu: id={item_id}"
        if quantity <= 0 or quantity > MAX_QUANTITY_PER_ITEM:
            return False, 0.0, "Invalid quantity."

        # The price is ALWAYS taken from the menu — the model's price is never trusted.
        computed_total += menu_by_id[item_id]["price"] * quantity

    model_total = order.get("subtotal", order.get("total"))
    try:
        model_total = float(model_total)
    except (TypeError, ValueError):
        return False, computed_total, "The model's total field is not numeric."

    if abs(computed_total - model_total) > 0.01:
        return False, computed_total, "Total amount does not match."

    # Code-level minimum-order check, from the restaurant's own settings.
    if computed_total < delivery.minimum(restaurant.menu, order.get("delivery_address") or "", bool(order.get("pickup"))):
        return False, computed_total, "Below the minimum order value"

    return True, computed_total, None


# ---------------------------------------------------------------------------
# 6) Order storage
# ---------------------------------------------------------------------------

def save_order(restaurant: tenants.Restaurant, sender: str, order: dict, total: float,
               lang: str):
    """
    Store a validated order, close the conversation in the same transaction
    and return the restaurant's order number (None if another request already
    confirmed this conversation). Unit prices come from the menu, never from
    the model.
    """
    menu_by_id = restaurant.menu_by_id
    items = [
        {
            "menu_item_id": int(item["id"]),
            "name": item.get("name") or menu_by_id[int(item["id"])]["name"],
            "quantity": int(item["quantity"]),
            "unit_price": menu_by_id[int(item["id"])]["price"],
        }
        for item in order.get("items", [])
    ]
    return db.save_order(
        restaurant.id,
        phone=sender,
        items=items,
        delivery_address=order.get("delivery_address", ""),
        customer_note=order.get("customer_note", ""),
        total=total,
        currency=restaurant.currency,
        customer_lang=lang,
        subtotal=order.get("subtotal"),
        discounts=order.get("discounts") or [],
        menu_version=restaurant.menu_version,
        close_conversation=True,
        pickup=order["pickup"],
        delivery_fee=order["delivery_fee"],
        payment=order["payment"],
    )


# ---------------------------------------------------------------------------
# 7) Sending messages and notifying the owner
# ---------------------------------------------------------------------------

def access_token(restaurant: tenants.Restaurant) -> str:
    """The restaurant's own token if its number is in its own WABA, else the platform token."""
    return restaurant.meta_access_token or META_ACCESS_TOKEN


def send(restaurant: tenants.Restaurant, payload: dict, kind: str):
    """
    Send one Cloud API message from the restaurant's own number. Returns
    Meta's message id on success (truthy), None on failure. Every sent
    message is logged for billing, by kind (text | list | buttons | document
    | template).
    """
    ok = whatsapp_cloud.post(restaurant.phone_number_id, access_token(restaurant), payload,
                             META_GRAPH_VERSION)
    if ok:
        db.log_usage(restaurant.id, db.USAGE_OUTBOUND, kind)
    else:
        logger.warning("%s message from %s to %s not sent.", kind, restaurant.slug,
                       mask(payload.get("to")))
    return ok


def send_text(restaurant: tenants.Restaurant, to: str, body: str):
    return send(restaurant, whatsapp_cloud.text_payload(to, body), "text")


# What a message to the owner about an order says.
NEW_ORDER = "new_order"
REMINDER = "reminder"
CHANGED = db.UPDATE_CHANGED
CANCELLED = db.UPDATE_CANCELLED


def template_value(value, limit: int = 300) -> str:
    """
    WhatsApp rejects template variables that are empty or contain newlines,
    tabs or more than four spaces in a row. Flatten and shorten them.
    """
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or "-"


def owner_lang(restaurant: tenants.Restaurant) -> str:
    return normalize_lang(restaurant.owner_lang)


def with_phone(restaurant: tenants.Restaurant, body: str) -> str:
    """The restaurant's number under a text that tells the customer to call (or may leave a question open)."""
    phone = restaurant.contact_phone
    return f"{body}\n📞 {phone}" if phone and phone not in body else body


def split_note(note: str) -> tuple:
    """
    An order's note in three parts: stated allergies, notes that only name an
    allergen or deny an allergy ("extra Sesam", "keine Nüsse"), and the rest.
    """
    parts = order_flow.note_parts(note)
    stated = [p for p in parts if allergens.states_allergy(p)]
    unclear = [p for p in parts if order_flow.is_allergy(p) and p not in stated]
    return tuple("; ".join(group) for group in (
        stated, unclear, [p for p in parts if p not in stated and p not in unclear]))


def allergy_lines(note: str, olang: str) -> tuple:
    """
    (lines for the kitchen, rest of the note). The customer's own words come
    first; the allergens the code recognised in them follow in the owner's
    language, marked as possibly incomplete: "Nüsse und Kiwi" names only nuts.
    """
    labels = OWNER_LABELS[olang]
    stated, unclear, rest = split_note(note)
    lines = [f"{labels[key]}: \"{text}\"" for key, text in (("allergy", stated), ("check", unclear)) if text]
    codes = allergens.mentioned(stated)
    if codes:
        lines.append(f"({labels['recognised']}: {allergens.short_names(codes, olang)})")
    return lines, rest


def owner_template_variables(restaurant: tenants.Restaurant, order_no: int, sender: str,
                             order: dict, total: float, kind: str = NEW_ORDER) -> list:
    """
    Body variables {{1}}..{{6}} of the owner template; documented in the
    README. The template's own text always says "new order", so a reminder,
    change or cancellation is marked in front of the items. A pickup stands in
    place of the address, the payment method behind the total, an allergy in
    front of the note: the approved template stays as it is.
    """
    olang = owner_lang(restaurant)
    labels = OWNER_LABELS[olang]
    items = "; ".join(f"{i.get('quantity')}x {i.get('name')}" for i in order.get("items", []))
    if kind != NEW_ORDER:
        items = f"{labels['mark_' + kind]}: {items}"
    total_text = order_flow.money(restaurant.menu, total, olang)
    how = delivery.pay_text(order.get("payment"), order.get("pickup"), olang)
    allergy, note = allergy_lines(order.get("customer_note") or "", olang)
    # The customer's words have at most NOTE_MAX characters; only the translation after them may be cut.
    note = " ".join(allergy[:1] + ([note] if note else []) + allergy[1:])
    return [
        str(order_no),
        template_value(items),
        template_value(f"{total_text} ({how})" if how else total_text),
        template_value(labels["pickup"] if order.get("pickup") else order.get("delivery_address")),
        template_value(note, 400),
        template_value(db.bare_number(sender)),
    ]


def send_owner_buttons(restaurant: tenants.Restaurant, order_no: int, body: str):
    """
    An order with the accept/reject buttons. Too long for a message with
    buttons, the whole text goes first: WhatsApp would cut the end, which
    holds the address, the total and the payment method.
    """
    buttons = menu_lists.owner_buttons(order_no, owner_lang(restaurant))
    if len(body) > whatsapp_cloud.BODY_MAX:
        if not send_text(restaurant, restaurant.owner_phone, body):
            return None
        body = body.split("\n", 1)[0]
    return send(restaurant, whatsapp_cloud.buttons_payload(restaurant.owner_phone, body, buttons), "buttons")


OWNER_WINDOW = timedelta(hours=23, minutes=30)  # WhatsApp's 24 h, with a safety margin


def owner_window_open(restaurant: tenants.Restaurant, now: datetime = None) -> bool:
    """Did the owner write to this restaurant's number recently enough for free-form messages?"""
    if not restaurant.owner_last_inbound_at:
        return False
    try:
        last = datetime.fromisoformat(restaurant.owner_last_inbound_at)
    except ValueError:
        return False
    now = now or datetime.now(last.tzinfo)
    return now - last < OWNER_WINDOW


def owner_summary_text(restaurant: tenants.Restaurant, order_no: int, sender: str, order: dict,
                       total: float, lang: str, with_help: bool = True,
                       kind: str = NEW_ORDER) -> str:
    """Free-form (multi-line) order summary for the owner, in the owner's language."""
    olang = owner_lang(restaurant)
    labels = OWNER_LABELS[olang]
    lines = [f"{labels[kind]} #{order_no} ({db.bare_number(sender)}):"]
    # Above everything else: the kitchen must not overlook it.
    allergy, note = allergy_lines(order.get("customer_note") or "", olang)
    lines += [f"*{line}*" if n == 0 else line for n, line in enumerate(allergy)]
    for item in order.get("items", []):
        lines.append(f"- {item.get('quantity')}x {item.get('name')}")
    lines.append(labels["pickup"] if order.get("pickup")
                 else f"{labels['address']}: {order.get('delivery_address', '-')}")
    # The note line appears only when a note exists; otherwise it is omitted.
    if note:
        lines.append(f"{labels['note']}: {note}")
    for d in order.get("discounts") or []:
        lines.append(f"🎁 {d['name']}: -{order_flow.money(restaurant.menu, d['amount'], olang)}")
    if order.get("delivery_fee"):
        lines.append(f"{labels['delivery_fee']}: {order_flow.money(restaurant.menu, order['delivery_fee'], olang)}")
    lines.append(f"{labels['total']}: {order_flow.money(restaurant.menu, total, olang)}")
    how = delivery.pay_text(order.get("payment"), order.get("pickup"), olang)
    if how:
        lines.append(f"{labels['payment']}: {how}")
    customer_lang_name = LANG_NAMES[olang].get(normalize_lang(lang), normalize_lang(lang))
    lines.append(f"{labels['customer_lang']}: {customer_lang_name}")
    if with_help:
        lines.append("")
        lines.append(owner_commands.owner_text("help", olang))
    return "\n".join(lines)


def notify_owner(restaurant: tenants.Restaurant, order_no: int, sender: str, order: dict,
                 total: float, lang: str = DEFAULT_LANG, kind: str = NEW_ORDER) -> bool:
    """
    Tell this restaurant's owner about a new order (or remind them of an
    undecided one). Returns True if the owner was told. owner_notify = panel
    (reserved for the owner panel, refused by admin.py until it exists) is
    treated as whatsapp, so no order goes unseen.

    - Owner wrote to the number within the last 24 h: a free-form message
      with the summary and buttons [accept 30] [accept 45] [reject]. It is a
      service message (inside the 1,000 free ones per number and month),
      cheaper than a template, and one tap answers it.
    - Otherwise the approved template (owner_template_name), which WhatsApp
      delivers outside the window too; utility templates are always charged.
    - Without a template, the free-form text is tried anyway (only arrives
      inside the window); a failure shows up in orders.owner_notice.
    """
    if restaurant.owner_notify != "whatsapp":
        logger.warning("owner_notify=%s for %s has no panel yet; notifying over WhatsApp.",
                       restaurant.owner_notify, restaurant.slug)
    if owner_window_open(restaurant):
        wamid = send_owner_buttons(restaurant, order_no, owner_summary_text(
            restaurant, order_no, sender, order, total, lang, with_help=False, kind=kind))
        if wamid:
            db.set_owner_notice(restaurant.id, order_no, "text", wamid)
            return True
    if restaurant.owner_template_name:
        payload = whatsapp_cloud.template_payload(
            restaurant.owner_phone, restaurant.owner_template_name,
            restaurant.owner_template_lang or owner_lang(restaurant),
            owner_template_variables(restaurant, order_no, sender, order, total, kind))
        wamid = send(restaurant, payload, "template")
        if wamid:
            db.set_owner_notice(restaurant.id, order_no, "template", wamid)
            return True
        logger.warning("Owner template failed for %s order #%s; trying a free-form message.",
                       restaurant.slug, order_no)
    wamid = send_text(restaurant, restaurant.owner_phone,
                      owner_summary_text(restaurant, order_no, sender, order, total, lang,
                                         kind=kind))
    db.set_owner_notice(restaurant.id, order_no, "text" if wamid else "failed", wamid)
    return bool(wamid)


def stored_order(order: dict) -> dict:
    """An order read from the database, in the shape the notification helpers take."""
    return {"items": [{"name": i["name"], "quantity": i["quantity"]} for i in order["items"]],
            "delivery_address": order["delivery_address"], "pickup": bool(order["pickup"]),
            "delivery_fee": order["delivery_fee"], "payment": order["payment"],
            "customer_note": order["customer_note"], "discounts": order["discounts"]}


def handle_failed_delivery(restaurant: tenants.Restaurant, failed: dict) -> None:
    """
    Meta accepted an owner notification but could not deliver it (template
    paused or rejected, owner's 24 h window closed, ...). One other way is
    tried: after a failed free-form message the template (if configured),
    after a failed template the free-form summary. If that fails too, the
    order is marked owner_notice='failed' and an error is logged.
    """
    order = db.order_for_owner_wamid(restaurant.id, failed["id"])
    if order is None:
        order = db.order_for_update_wamid(restaurant.id, failed["id"])
        if order is not None:
            handle_failed_update(restaurant, order, failed)
        return  # else a customer message that did not arrive: nothing to recover
    if order["status"] != db.ORDER_NEW:
        return  # decided or cancelled meanwhile: do not send it as a new order
    order_no = order["order_no"]
    notice = order.get("owner_notice")
    logger.error("Owner notification (%s) for %s order #%s failed after sending (code %s).",
                 notice, restaurant.slug, order_no, failed.get("code"))
    stored = stored_order(order)
    # Once the reminder is out, owner_wamid is the reminder's.
    kind = REMINDER if order["followup_step"] == db.FOLLOWUP_TELL_CUSTOMER else NEW_ORDER
    if notice == "text" and restaurant.owner_template_name:
        payload = whatsapp_cloud.template_payload(
            restaurant.owner_phone, restaurant.owner_template_name,
            restaurant.owner_template_lang or owner_lang(restaurant),
            owner_template_variables(restaurant, order_no, order["phone"], stored, order["total"], kind))
        wamid = send(restaurant, payload, "template")
        if wamid:
            db.set_owner_notice(restaurant.id, order_no, "template_retry", wamid)
            return
    elif notice == "template":
        wamid = send_text(restaurant, restaurant.owner_phone,
                          owner_summary_text(restaurant, order_no, order["phone"], stored,
                                             order["total"], order["customer_lang"], kind=kind))
        if wamid:
            db.set_owner_notice(restaurant.id, order_no, "text_retry", wamid)
            return
    db.set_owner_notice(restaurant.id, order_no, "failed")
    logger.error("Owner of %s was NOT reached about order #%s.", restaurant.slug, order_no)


# ---------------------------------------------------------------------------
# Changes and cancellations after the order: the owner has to hear about them
# ---------------------------------------------------------------------------

def _send_update(restaurant: tenants.Restaurant, order: dict, template: bool):
    """One attempt to tell the owner about order["update_kind"]. Returns Meta's message id or None."""
    kind, order_no, olang = order["update_kind"], order["order_no"], owner_lang(restaurant)
    stored, total = stored_order(order), order["total"]
    if template:
        return send(restaurant, whatsapp_cloud.template_payload(
            restaurant.owner_phone, restaurant.owner_template_name,
            restaurant.owner_template_lang or olang,
            owner_template_variables(restaurant, order_no, order["phone"], stored, total, kind)), "template")
    if kind == CANCELLED:
        return send_text(restaurant, restaurant.owner_phone,
                         owner_commands.owner_text("customer_cancelled", olang, id=order_no))
    body = owner_summary_text(restaurant, order_no, order["phone"], stored, total, order["customer_lang"],
                              with_help=False, kind=kind)
    if order["status"] == db.ORDER_NEW:  # still to be decided: the buttons again
        wamid = send_owner_buttons(restaurant, order_no, body)
        if wamid:
            return wamid
    return send_text(restaurant, restaurant.owner_phone, body)


def tell_owner_update(restaurant: tenants.Restaurant, order_no: int) -> bool:
    """
    Tell the owner about a change or cancellation recorded in the order row:
    free-form while their 24 h window is open, else with the order template.
    The other way is tried if one fails. Returns False if neither went out.
    """
    order = db.get_order(restaurant.id, order_no)
    ways = [False, True] if owner_window_open(restaurant) else [True, False]
    for template in ways:
        if template and not restaurant.owner_template_name:
            continue
        wamid = _send_update(restaurant, order, template)
        if wamid:
            db.set_update_notice(restaurant.id, order_no, order["update_kind"],
                                 "template" if template else "text", wamid)
            return True
    db.set_update_notice(restaurant.id, order_no, order["update_kind"], "failed")
    logger.error("Owner of %s was NOT told that order #%s is %s.", restaurant.slug, order_no,
                 order["update_kind"])
    return False


def tell_customer_not_reached(restaurant: tenants.Restaurant, order: dict) -> None:
    """The customer believes the restaurant knows about their change or cancellation: correct that."""
    if not send_text(restaurant, order["phone"], with_phone(restaurant, owner_commands.customer_text(
            "owner_not_reached", normalize_lang(order["customer_lang"]), id=order["order_no"]))):
        logger.error("Customer of %s order #%s was NOT told either.", restaurant.slug, order["order_no"])


def handle_failed_update(restaurant: tenants.Restaurant, order: dict, failed: dict) -> None:
    """Meta could not deliver a change/cancellation: try the other way once, then tell the customer."""
    notice, order_no = order["update_notice"], order["order_no"]
    logger.error("Owner message (%s, %s) for %s order #%s failed after sending (code %s).",
                 order["update_kind"], notice, restaurant.slug, order_no, failed.get("code"))
    if notice == "failed" or update_outdated(order):
        return
    retry = {"text": True, "template": False}.get(notice)  # the way to try next
    if retry is not None and (not retry or restaurant.owner_template_name):
        wamid = _send_update(restaurant, order, retry)
        if wamid:
            db.set_update_notice(restaurant.id, order_no, order["update_kind"],
                                 "template_retry" if retry else "text_retry", wamid)
            return
    db.set_update_notice(restaurant.id, order_no, order["update_kind"], "failed")
    tell_customer_not_reached(restaurant, order)


def current_address(restaurant: tenants.Restaurant, stored: str) -> str:
    """The address without the "(before: ...)" that amend_sent_order adds."""
    return stored.split(f" ({OWNER_LABELS[owner_lang(restaurant)]['before']}: ")[0]


def update_outdated(order: dict) -> bool:
    """A change to an order that was rejected or cancelled since: nobody needs to hear about it."""
    return order["update_kind"] == CHANGED and order["status"] not in (db.ORDER_NEW, db.ORDER_ACCEPTED)


def ordered_products(restaurant: tenants.Restaurant, order: dict) -> list:
    """
    The products of an order with their allergens: from the menu it was ordered
    from, and from the current one, where the owner may have added some since.
    Renamed or without allergens now, the product counts as unknown
    ("allergens" None); what was entered for it once is still warned about
    ("once_entered"), but finding nothing there proves nothing.
    """
    ordered = restaurant.menu_at(order["menu_version"])
    then, now = ({int(i["id"]): i for i in (m or {}).get("items", [])} for m in (ordered, restaurant.menu))
    products = []
    for line in order["items"]:
        product = {"name": line["name"], **then.get(line["menu_item_id"], {})}
        same = now.get(line["menu_item_id"])
        if same:
            renamed = same["name"] != product["name"]  # the id may stand for something else now
            entered = set(product.get("allergens") or []) | set(() if renamed else same.get("allergens") or [])
            unknown = renamed or same.get("allergens") is None
            product.update(allergens=None if unknown else sorted(entered), once_entered=sorted(entered))
        products.append(product)
    return products


def amend_sent_order(restaurant: tenants.Restaurant, order: dict, extraction: dict, message: str,
                     lang: str, quiet: bool = False) -> str:
    """
    Change note, address and payment method of an order already sent, tell the
    owner, return the customer's answer (with `quiet` "" if nothing changed).
    Not changed: delivery to pickup or back, and an address that would change
    the fee or that the restaurant does not deliver to.
    """
    order_no, labels = order["order_no"], OWNER_LABELS[owner_lang(restaurant)]
    session = order_flow.Session(note=order["customer_note"] or "")
    order_flow.update_note(session, extraction, message)
    # Earlier addresses stay readable for the owner: a correction may be only
    # a part ("number 12"), and nobody confirms it.
    stored = order["delivery_address"] or ""
    current = current_address(restaurant, stored)
    pickup, menu = bool(order["pickup"]), restaurant.menu
    given = " ".join((extraction.get("address") or "").split())
    address = delivery.merge_address(current, given) if given and not pickup else current
    problem = delivery.address_problem(menu, address) if address != current else ""
    incomplete = problem in (delivery.NO_STREET, delivery.NO_CODE)
    # With the fee and the total the order was placed with, whatever the owner changed since.
    moved = address != current and not incomplete and (
        problem or delivery.fee(menu, address, False) != order["delivery_fee"]
        or bool(delivery.zones(menu)) and order["subtotal"] < delivery.minimum(menu, address, False))
    place_refused = bool(moved or given and pickup or extraction.get("pickup") not in (None, pickup))
    if moved or incomplete:
        address = current
    if address != current:
        stored = f"{address} ({labels['before']}: {current})" + stored[len(current):]
    offered = delivery.methods(menu)
    payment = extraction["payment"] if extraction.get("payment") in offered else order["payment"]

    details = pickup_line(restaurant, lang) if pickup else f"{OWNER_LABELS[lang]['address']}: {address}"
    if payment:
        details += order_flow.text("payment_line", lang, how=delivery.pay_text(payment, pickup, lang))
    if session.note:
        details += order_flow.text("note_label", lang) + session.note
    if session.note.endswith("…"):
        details += owner_commands.customer_text("note_cut", lang)
    if extraction.get("remove_items"):
        details += "\n" + owner_commands.customer_text("items_fixed", lang, id=order_no)
    if incomplete:
        details += owner_commands.customer_text("address_incomplete", lang)
    if place_refused:
        details += owner_commands.customer_text("place_fixed", lang, id=order_no)
    if extraction.get("payment") in delivery.METHODS and extraction["payment"] not in offered:
        details += "\n" + order_flow.text("method_refused", lang, how=delivery.pay_text(offered[0], pickup, lang)).strip()
    call = place_refused or bool(extraction.get("remove_items")) or session.note.endswith("…")
    # Unchanged, and the owner knows: a message that failed is sent again.
    if session.note == (order["customer_note"] or "") and address == current and payment == order["payment"] \
            and order["update_notice"] != "failed":
        reply = "" if quiet else owner_commands.customer_text("change_none", lang, id=order_no, details=details)
        return with_phone(restaurant, reply) if reply and call else reply
    if not db.amend_order(restaurant.id, order_no, session.note, stored, payment):  # rejected meanwhile
        return order_status_text(restaurant, db.get_order(restaurant.id, order_no), lang)
    logger.info("%s order #%s changed by the customer.", restaurant.slug, order_no)
    if not tell_owner_update(restaurant, order_no):
        reply, call = owner_commands.customer_text("owner_not_reached", lang, id=order_no), True
    else:
        reply = owner_commands.customer_text("change_sent", lang, id=order_no, details=details)
        if order["status"] == db.ORDER_ACCEPTED:
            reply, call = reply + owner_commands.customer_text("change_late", lang), True
    stated = [n for n in order_flow.note_list(extraction) if order_flow.is_allergy(n)]
    if stated:  # what they ordered may contain it
        products = ordered_products(restaurant, order)
        reply += "\n" + allergens.warning([p for n, p in enumerate(products) if p not in products[:n]], stated, lang,
                                          restaurant.contact_phone or "")
    return with_phone(restaurant, reply) if call else reply


def pickup_line(restaurant: tenants.Restaurant, lang: str) -> str:
    """The pickup line for the customer; the owner may have stopped offering it since."""
    return order_flow.text("pickup_line", lang, place=restaurant.menu["pickup_address"] or restaurant.name)


# ---------------------------------------------------------------------------
# 8) Owner replies: accept / reject (only this restaurant's orders)
# ---------------------------------------------------------------------------

def handle_owner_message(restaurant: tenants.Restaurant, incoming: str, reply_id: str = "") -> str:
    """
    Apply an accept/reject command (typed or tapped) from the owner; return
    the reply for the owner ("" = none).
    """
    lang = owner_lang(restaurant)
    tap = menu_lists.parse_owner_tap(reply_id)
    if tap:
        action = owner_commands.ACCEPT if tap[0] == "accept" else owner_commands.REJECT
        command = {"action": action, "order_id": tap[1], "eta": tap[2]}
    else:
        if owner_commands.is_panel(incoming):
            return panel.login_message(restaurant, PUBLIC_BASE_URL, lang)
        command = owner_commands.parse(incoming)
    if command is None:
        return owner_commands.owner_text("help", lang)
    if command["eta"] == "invalid":
        return owner_commands.owner_text("invalid_eta", lang, max=owner_commands.MAX_ETA_MINUTES)

    order_no = command["order_id"]
    if order_no is None:
        pending = db.pending_order_nos(restaurant.id)
        if not pending:
            return owner_commands.owner_text("no_pending", lang)
        if len(pending) > 1:
            return owner_commands.owner_text(
                "need_id", lang, ids=", ".join(f"#{i}" for i in pending), first=pending[0])
        order_no = pending[0]

    order = db.get_order(restaurant.id, order_no)
    if order is None:
        return owner_commands.owner_text("not_found", lang, id=order_no)

    accept = command["action"] == owner_commands.ACCEPT
    status = db.ORDER_ACCEPTED if accept else db.ORDER_REJECTED
    eta = command["eta"] if accept else None
    if not db.set_order_status(restaurant.id, order_no, status, eta):
        current = db.get_order(restaurant.id, order_no)["status"]
        return owner_commands.owner_text(
            "already_decided", lang, id=order_no,
            status=owner_commands.owner_text(f"status_{current}", lang))

    # The customer wrote to us minutes ago, so a free-form message is inside the 24h window.
    customer_lang = normalize_lang(order["customer_lang"])
    if accept:
        key = ("ready_eta" if order["pickup"] else "accepted_eta") if eta else "accepted"
        customer_msg = owner_commands.customer_text(key, customer_lang, id=order_no, eta=eta,
                                                    place=restaurant.menu["pickup_address"] or restaurant.name)
        answer = owner_commands.owner_text(
            "accepted", lang, id=order_no,
            eta=owner_commands.owner_text("eta_suffix", lang, eta=eta) if eta else "")
    else:
        customer_msg = owner_commands.customer_text("rejected", customer_lang, id=order_no)
        answer = owner_commands.owner_text("rejected", lang, id=order_no)

    logger.info("%s order #%s %s by owner (eta=%s).", restaurant.slug, order_no, status, eta)
    if not send_text(restaurant, order["phone"], customer_msg):
        answer += owner_commands.owner_text(
            "customer_unreachable", lang, phone=db.bare_number(order["phone"]))
        return answer
    # A tapped button already shows in the owner's chat what was chosen, so a
    # successful tap gets no extra message (one message less per order).
    return "" if tap else answer


# ---------------------------------------------------------------------------
# Orders already sent: status, cancelling, follow-up when nobody decides
# ---------------------------------------------------------------------------

def order_status_text(restaurant: tenants.Restaurant, order: dict, lang: str) -> str:
    """Where the customer's last order stands (answer to "where is my food?")."""
    status, eta = order["status"], order.get("eta_minutes")
    if status == db.ORDER_ACCEPTED and eta:
        at = datetime.fromisoformat(order["status_updated_at"]).astimezone(restaurant.tz)
        return with_phone(restaurant, owner_commands.customer_text(
            "status_ready_eta" if order["pickup"] else "status_accepted_eta", lang, id=order["order_no"],
            time=at.strftime("%H:%M"), eta=eta))
    key = {db.ORDER_ACCEPTED: "accepted", db.ORDER_REJECTED: "rejected",
           db.ORDER_CANCELLED: "order_cancelled"}.get(status, "status_new")
    return owner_commands.customer_text(key, lang, id=order["order_no"])


def handle_cancel(restaurant: tenants.Restaurant, sender: str, word_lang: str) -> str:
    """
    The customer's cancel command. An open cart is emptied first; without one
    it means the last order, which can be cancelled until the owner accepts.
    """
    state = db.get_flow_state(restaurant.id, sender) or {}
    order = db.latest_order(restaurant.id, sender, RECENT_ORDER)
    lang = normalize_lang(state.get("lang") or (order or {}).get("customer_lang") or word_lang)
    db.clear_history(restaurant.id, sender)
    if state.get("cart") or order is None:
        logger.info("Cart cancelled (%s, %s).", restaurant.slug, mask(sender))
        reply = msg("cancelled", lang)
        if order and order["status"] == db.ORDER_NEW:
            reply += owner_commands.customer_text("other_order_open", lang, id=order["order_no"])
        return reply

    order_no = order["order_no"]
    if db.set_order_status(restaurant.id, order_no, db.ORDER_CANCELLED):
        logger.info("%s order #%s cancelled by the customer.", restaurant.slug, order_no)
        reply = owner_commands.customer_text("order_cancelled", lang, id=order_no)
        if not tell_owner_update(restaurant, order_no):
            reply = with_phone(restaurant, reply + "\n" + owner_commands.customer_text(
                "owner_not_reached", lang, id=order_no))
        return reply
    order = db.get_order(restaurant.id, order_no)  # decided meanwhile or before
    if order["status"] == db.ORDER_CANCELLED and order["update_notice"] == "failed" \
            and not tell_owner_update(restaurant, order_no):
        return with_phone(restaurant, owner_commands.customer_text("owner_not_reached", lang, id=order_no))
    if order["status"] == db.ORDER_ACCEPTED:
        return with_phone(restaurant, owner_commands.customer_text("too_late_to_cancel", lang, id=order_no))
    return order_status_text(restaurant, order, lang)


def follow_up(restaurant_id: int, order_no: int, step: int) -> None:
    """
    One due step of an order the owner has not decided: tell the owner (if a
    crash prevented it), remind the owner once, then tell the customer.
    """
    restaurant = tenants.for_id(restaurant_id)
    order = db.get_order(restaurant_id, order_no)
    if restaurant is None or order is None:
        logger.error("Undecided order #%s of restaurant %s cannot be followed up: no active number.",
                     order_no, restaurant_id)
        db.schedule_followup(restaurant_id, order_no)
        return
    age = datetime.now(timezone.utc) - datetime.fromisoformat(order["created_at"])
    if step != db.FOLLOWUP_TELL_CUSTOMER and age <= FOLLOWUP_MAX_AGE:
        reminder = step == db.FOLLOWUP_REMIND_OWNER
        if not notify_owner(restaurant, order_no, order["phone"], stored_order(order), order["total"],
                            order["customer_lang"], kind=REMINDER if reminder else NEW_ORDER):
            logger.error("Owner of %s was NOT reached about order #%s.", restaurant.slug, order_no)
        if reminder:
            db.schedule_followup(restaurant_id, order_no, db.FOLLOWUP_TELL_CUSTOMER, TELL_CUSTOMER_AFTER)
        else:
            db.schedule_followup(restaurant_id, order_no, db.FOLLOWUP_REMIND_OWNER, REMIND_OWNER_AFTER)
        return
    logger.error("%s order #%s is still undecided; telling the customer.", restaurant.slug, order_no)
    send_text(restaurant, order["phone"], with_phone(restaurant, owner_commands.customer_text(
        "still_open", normalize_lang(order["customer_lang"]), id=order_no)))
    db.schedule_followup(restaurant_id, order_no)


def retry_owner_update(restaurant_id: int, order_no: int) -> None:
    """A change or cancellation the owner was never told, because the process died before."""
    restaurant, order = tenants.for_id(restaurant_id), db.get_order(restaurant_id, order_no)
    if update_outdated(order):
        db.set_update_notice(restaurant_id, order_no, CHANGED, "outdated")
    elif restaurant is None:
        logger.error("Owner of restaurant %s cannot be told about order #%s: no active number.",
                     restaurant_id, order_no)
        db.set_update_notice(restaurant_id, order_no, order["update_kind"], "failed")
    elif not tell_owner_update(restaurant, order_no):
        tell_customer_not_reached(restaurant, order)


def run_followups() -> int:
    """Handle every due follow-up and every overdue message to an owner. Returns how many."""
    handled = 0
    while (overdue := db.claim_owner_update()) is not None:
        retry_owner_update(*overdue)
        handled += 1
    while True:
        due = db.claim_followup()
        if due is None:
            return handled
        follow_up(*due)
        handled += 1


# ---------------------------------------------------------------------------
# 9) Menu PDF, list messages and delivery
# ---------------------------------------------------------------------------

STATIC_MENU_DIR = os.path.join(BASE_DIR, "static", "menus")


def menu_pdf_url(restaurant: tenants.Restaurant):
    """The menu PDF customers get, or None: none is better than one with old prices."""
    return None if restaurant.pdf_stale else stored_pdf_url(restaurant)


def stored_pdf_url(restaurant: tenants.Restaurant):
    """
    Public URL of this restaurant's menu PDF, or None. Its own pdf_url wins;
    otherwise static/menus/<slug>.pdf is served by this app when
    PUBLIC_BASE_URL tells us the public host.
    """
    if restaurant.pdf_url:
        return restaurant.pdf_url
    if PUBLIC_BASE_URL and os.path.isfile(os.path.join(STATIC_MENU_DIR, f"{restaurant.slug}.pdf")):
        return f"{PUBLIC_BASE_URL}/static/menus/{restaurant.slug}.pdf"
    return None


def welcome_text(restaurant: tenants.Restaurant, lang: str) -> str:
    """Greeting of a new conversation. It is put in front of the first answer, never sent alone."""
    return msg("welcome", lang, restaurant=restaurant.name) + "\n" + allergens.keyword_hint(lang)


def categories_part(restaurant: tenants.Restaurant, lang: str, page: int = 1, greeting: str = "",
                    pdf: bool = False, checkout: bool = False) -> dict:
    """
    The category list; a greeting and the PDF link go into its text, not into
    extra messages. With `checkout` (cart not empty) the "complete order" row
    stays on every page.
    """
    if not order_flow.sellable_items(restaurant.menu):
        # A list without rows is not a valid message.
        return {"body": (greeting + "\n" if greeting else "") + order_flow.text("all_sold_out", lang)}
    body = menu_lists.TEXTS["categories_body"].get(lang, menu_lists.TEXTS["categories_body"]["de"])
    if greeting:
        body = greeting + "\n" + body
    if greeting or pdf:
        body += menu_lists.pdf_line(menu_pdf_url(restaurant), lang)
    fallback = body + "\n\n" + order_flow.format_menu(restaurant.menu, lang)
    if checkout:
        fallback += order_flow.text("checkout_typed", lang)
    return {"list": menu_lists.category_list(restaurant.menu, lang, page, body=body, checkout=checkout),
            "fallback": fallback}


def items_part(restaurant: tenants.Restaurant, category: str, lang: str, page: int = 1,
               greeting: str = "") -> dict:
    spec = menu_lists.item_list(restaurant.menu, category, lang, page)
    text = menu_lists.category_text(restaurant.menu, category, lang)
    if greeting:
        text = greeting + "\n" + text
        if spec:
            spec["body"] = greeting + "\n" + spec["body"]
    return {"list": spec, "fallback": text}


def reply_part(restaurant: tenants.Restaurant, session: order_flow.Session, answer: str,
               now: datetime, greeting: str = "") -> dict:
    """
    One message for the state machine's answer, with the taps that fit the
    stage: cart -> list with "complete order" + categories; variant ->
    buttons; summary -> confirm / drink / change buttons; else plain text.
    """
    menu, lang = restaurant.menu, session.lang
    body = (greeting + "\n" + answer) if greeting else answer
    if greeting and menu_pdf_url(restaurant):
        body += menu_lists.pdf_line(menu_pdf_url(restaurant), lang)
    if session.pending_remove:
        # Which variant to take out: the ones in the cart as buttons.
        item_id = session.pending_remove["id"]
        choice = menu_lists.variant_choice(menu, item_id, body, lang,
                                           only=order_flow.cart_variants(session, item_id))
        return {**choice, "fallback": body}
    if session.stage == order_flow.CART and session.cart and order_flow.below_minimum(menu, session) \
            and menu["pickup_address"]:
        return {"list": menu_lists.category_list(menu, lang, body=body, pickup=True, checkout=True),
                "fallback": body}
    if session.stage == order_flow.CART and session.cart:
        return {"list": menu_lists.category_list(menu, lang, body=body, checkout=True),
                "fallback": body + order_flow.text("checkout_typed", lang)}
    if session.stage == order_flow.VARIANT:
        line = order_flow.first_line_missing_variant(menu, session)
        if line:
            choice = menu_lists.variant_choice(menu, line.id, body, lang)
            return {**choice, "fallback": body}
    if session.stage == order_flow.ADDRESS and menu["pickup_address"]:
        return {"body": body, "fallback": body, "buttons": menu_lists.pickup_buttons(lang)}
    if session.stage == order_flow.CONFIRM:
        if len(body) > whatsapp_cloud.BODY_MAX:
            # Buttons would cut the text; plain text keeps lines and total
            # (the summary asks for a typed yes/no too).
            return {"body": body}
        return {"body": body, "fallback": body, "buttons": menu_lists.confirm_buttons(
            lang, order_flow.summary_token(menu, session, now), order_flow.offers_drink(menu, session),
            [] if order_flow.payment_of(menu, session) else delivery.methods(menu))}
    return {"body": body}


def deliver(restaurant: tenants.Restaurant, to: str, parts: list) -> None:
    """
    Send the parts of one answer, in order. A part is {"body"} (text),
    {"body", "media"} (PDF with caption), {"body", "buttons"} (reply
    buttons) or {"list", "fallback"}. Interactive messages that cannot be
    sent fall back to plain text.
    """
    for part in parts:
        if part.get("buttons"):
            payload = whatsapp_cloud.buttons_payload(to, part["body"], part["buttons"])
            if not send(restaurant, payload, "buttons"):
                send_long_text(restaurant, to, part.get("fallback") or part["body"])
        elif "list" in part:
            if part["list"] and send(restaurant, whatsapp_cloud.list_payload(to, part["list"]), "list"):
                continue
            send_long_text(restaurant, to, part["fallback"])
        elif part.get("media"):
            payload = whatsapp_cloud.document_payload(to, part["media"], part.get("body") or "")
            if not send(restaurant, payload, "document") and part.get("body"):
                send_long_text(restaurant, to, part["body"])
        elif part.get("body"):
            send_long_text(restaurant, to, part["body"])


def send_long_text(restaurant: tenants.Restaurant, to: str, body: str) -> None:
    """Nothing is cut: the end of a summary holds the allergy warning, the total and the question."""
    for text in whatsapp_cloud.split_text(body):
        send_text(restaurant, to, text)


def tap_extraction(selection: dict, lang: str) -> dict:
    """A tap, in the same shape Claude's interpretation has."""
    extraction = {"add_items": [], "remove_items": [], "answer": "none", "wants_checkout": False,
                  "wants_menu": False, "off_topic": False, "language": lang}
    kind = selection["kind"]
    if kind == "item":
        extraction["add_items"] = [{"id": selection["id"], "quantity": 1}]
    elif kind == "checkout":
        extraction["wants_checkout"] = True
    elif kind == "variant":
        extraction["variant_choice"] = selection["variant"]
        extraction["variant_item"] = selection["id"]
    elif kind == "confirm":
        extraction["answer"] = "yes"
        extraction["payment"] = selection.get("payment")
    elif kind == "pickup":
        extraction["pickup"] = True
    elif kind == "change":
        extraction["answer"] = "no"
    return extraction


# ---------------------------------------------------------------------------
# 5) Handling one customer message
# ---------------------------------------------------------------------------

def mark_summary(menu: dict, session: order_flow.Session, now: datetime) -> None:
    """
    Remember when a changed summary goes out. A typed "yes" that the customer
    wrote before this moment was meant for an older summary.
    """
    if session.stage != order_flow.CONFIRM or session.summary_at == order_flow.UNSEEN:
        return  # UNSEEN: this answer did not show the current summary
    token = order_flow.summary_token(menu, session, now)
    if token != session.shown_token or session.summary_at is None:
        session.shown_token = token
        session.summary_at = int(time.time())


def typed_yes_is_stale(menu: dict, session: order_flow.Session, extraction: dict, sent_at) -> bool:
    """A bare typed "yes" written before the current summary was sent (or never shown)."""
    if session.stage != order_flow.CONFIRM or extraction.get("answer") != "yes":
        return False
    if extraction.get("add_items") or extraction.get("remove_items") \
            or extraction.get("note") or extraction.get("remove_notes") \
            or order_flow.changes_place(menu, session, extraction):
        return False  # a change: the flow shows the new summary anyway
    if not session.summary_at:
        return False
    if session.summary_at == order_flow.UNSEEN:
        return True
    # Same second counts as stale: nobody reads a summary and answers within it.
    return bool(sent_at) and int(sent_at) <= session.summary_at


def open_sent_order(restaurant: tenants.Restaurant, sender: str):
    """
    The customer's newest order the kitchen may still change: not decided yet,
    or accepted and probably not delivered. Else None.
    """
    order = db.latest_order(restaurant.id, sender, RECENT_ORDER, (db.ORDER_NEW, db.ORDER_ACCEPTED))
    if order and order["status"] == db.ORDER_ACCEPTED:
        eta = timedelta(minutes=order["eta_minutes"]) if order["eta_minutes"] else DEFAULT_ETA
        if datetime.now(timezone.utc) > datetime.fromisoformat(order["status_updated_at"]) + eta + LATE_MARGIN:
            return None
    return order


def is_another_order(session: order_flow.Session) -> bool:
    """Has the customer started another order after the one already sent?"""
    return bool(session.cart or session.new_order)


def interpret(restaurant: tenants.Restaurant, session: order_flow.Session, incoming: str, sent_order) -> dict:
    """Claude's interpretation of one message (forced tool use -> always valid structure)."""
    if anthropic_client is None:
        raise RuntimeError("ANTHROPIC_API_KEY is not set.")
    context = None if sent_order is None or is_another_order(session) else {
        "note": sent_order["customer_note"], "pickup": bool(sent_order["pickup"]),
        "address": current_address(restaurant, sent_order["delivery_address"])}
    extraction = order_flow.extract(anthropic_client, CLAUDE_MODEL, restaurant.menu, session, incoming,
                                    on_usage=usage_logger(restaurant), sent_order=context)
    return order_flow.with_stated_allergy(extraction, incoming)


def apply_to_sent_order(restaurant: tenants.Restaurant, sent: dict, session: order_flow.Session,
                        extraction: dict, message: str, lang: str, closed: bool = False):
    """
    Which part of a message is about the order already sent. Returns
    (text for the customer or "", True if nothing else is left to handle).

    - Nothing new started: note, address and item removals are about it.
    - Another order started (products, "I'd like to order again", a cart):
      the message is about that one. Only an allergy goes to both: the kitchen
      is cooking for the same person.
    """
    # A sold-out product starts no other order: a note next to it is about this one.
    products = [i for i in extraction.get("add_items") or [] if i.get("id") in restaurant.menu_by_id
                and i["id"] not in restaurant.menu["unavailable"]]
    another = bool(is_another_order(session) or extraction.get("new_order") or (products and not closed))
    if not another:
        if not any(extraction.get(k) for k in ("note", "remove_notes", "address", "remove_items", "payment")) \
                and extraction.get("pickup") in (None, bool(sent["pickup"])):
            if extraction.get("pickup") is None or extraction.get("new_order") or extraction.get("wants_menu"):
                return "", False
            # "I'll collect it then": about the order sent, and nothing changes.
            return order_status_text(restaurant, sent, lang) + owner_commands.customer_text("new_order_hint", lang), True
        return amend_sent_order(restaurant, sent, extraction, message, lang), True
    replies = []
    allergies = [n for n in order_flow.note_list(extraction) if order_flow.is_allergy(n)]
    if allergies:
        replies.append(amend_sent_order(restaurant, sent, {"note": allergies}, message, lang, quiet=True))
    if extraction.get("remove_items") and not session.cart:
        replies.append(with_phone(restaurant, owner_commands.customer_text("items_fixed", lang, id=sent["order_no"])))
    return "\n".join(r for r in replies if r), False


def handle_message(restaurant: tenants.Restaurant, sender: str, incoming: str,
                   reply_id: str = "", sent_at=None) -> list:
    """
    Handle one incoming message for this restaurant and return the parts to
    send back to `sender` (empty list = no answer). Messages to the owner's
    customers (accept/reject) are sent from inside. `sent_at` is the unix time
    WhatsApp gives for the message.
    """
    incoming = (incoming or "").strip()

    # The owner's messages to their own restaurant are accept/reject commands,
    # never orders. At any other restaurant the same number is a normal customer.
    # This works while the restaurant is paused too, so open orders can be decided.
    if restaurant.is_owner(sender):
        db.touch_owner(restaurant.id)  # opens the 24 h window for button notifications
        return [{"body": handle_owner_message(restaurant, incoming, reply_id)}]

    if not restaurant.active:
        return [{"body": msg("paused", detect_simple_language(incoming))}]

    # Roughly guess the customer's language for messages sent before Claude is
    # called (empty/suspicious/cancel/closed/error). Within an order, Claude's
    # detected language is stored in the flow state.
    lang = detect_sender_language(restaurant, sender, incoming)

    if not incoming:
        return [{"body": msg("empty", lang)}]

    # 3) Suspicious-pattern check — respond directly without ever calling Claude.
    if looks_suspicious(incoming):
        logger.info("Suspicious message blocked (%s, %s).", restaurant.slug, mask(sender))
        return [{"body": msg("suspicious", lang)}]

    # "stornieren" / "iptal" / "cancel": empty the cart, or cancel the order just
    # sent. BEFORE the working-hours check, so it works even when closed.
    cancel_lang = None if reply_id else owner_commands.parse_cancel(incoming)
    if cancel_lang:
        return [{"body": handle_cancel(restaurant, sender, cancel_lang)}]

    # "Allergene" / "alerjen" / "allergens": the list, at any point and also when
    # closed. Read-only, so the cart, the pending question and the summary stay.
    keyword_lang = None if reply_id else allergens.parse_keyword(incoming)
    if keyword_lang:
        return [{"body": menu_lists.allergen_text(restaurant.menu, keyword_lang)}]

    # Working-hours check — if closed, reject without calling Claude, except for
    # an order still open: "Nussallergie!" just after closing must reach the kitchen.
    if not is_within_working_hours(restaurant):
        logger.info("Message outside working hours (%s).", restaurant.slug)
        session = load_session(restaurant, sender, lang)
        if session.cart:
            lang = session.lang  # the language of the summary they are looking at
        kept = not reply_id and refuse_for_cart(restaurant, sender, session, incoming)
        sent = None if reply_id else open_sent_order(restaurant, sender)
        if sent:
            # Only for reading this message: what changed is told at the next opening.
            current = copy.deepcopy(session)
            order_flow.sync_menu_version(restaurant.menu, current)
            try:
                extraction = interpret(restaurant, current, incoming, sent)
            except Exception as exc:
                logger.error("Claude extraction error (%s): %s", restaurant.slug, exc)
                return [{"body": msg("error", lang) + "\n" + order_status_text(restaurant, sent, lang)}]
            if extraction.get("language") in SUPPORTED_LANGS:
                lang = extraction["language"]
            answer, _ = apply_to_sent_order(restaurant, sent, session, extraction, incoming, lang, closed=True)
            asked = order_flow.allergen_question(restaurant.menu, extraction)
            if asked is not None:
                answer += ("\n\n" if answer else "") + menu_lists.allergen_text(restaurant.menu, lang, asked)
            if answer:
                if extraction.get("add_items") or kept:
                    answer += "\n" + closed_text(restaurant, lang) + (msg("cart_kept", lang) if kept else "")
                return [{"body": answer}]
        body = closed_text(restaurant, lang) + (msg("cart_kept", lang) if kept else "")
        order = db.latest_order(restaurant.id, sender, RECENT_ORDER)
        if order:  # ordered shortly before closing and asks about it now
            body = order_status_text(restaurant, order, lang) + "\n" + body
        return [{"body": body}]

    # A new conversation: nothing stored for this customer at this restaurant
    # (first contact, after a finished or cancelled order, or after
    # CONVERSATION_TTL of silence). detect_sender_language above already
    # dropped an expired conversation.
    is_new = db.get_flow_state(restaurant.id, sender) is None \
        and not db.get_history(restaurant.id, sender)
    session = load_session(restaurant, sender, lang)
    session.allergens_asked = None

    # The owner may have changed the menu since the last message. If that
    # concerns this cart, the customer must see a new summary. A typed message
    # is still read first, it may hold an allergy.
    now = datetime.now(restaurant.tz)
    changed = order_flow.catch_up(restaurant.menu, session, menu_of_session(restaurant, session), now)
    if changed is not None:
        if reply_id or incoming.strip(" .!👍").lower() in BARE_YES or menu_lists.parse_selection(restaurant.menu, "", incoming):
            remember_customer_message(restaurant, sender, incoming)
            mark_summary(restaurant.menu, session, now)
            db.save_flow_state(restaurant.id, sender, session.to_dict())
            return add_notice([reply_part(restaurant, session, changed, now)],
                              order_flow.menu_notice(restaurant.menu, session))
        session.summary_at = order_flow.UNSEEN
    parts = handle_order_message(restaurant, sender, session, incoming, reply_id, sent_at, is_new)
    if session.allergens_asked is not None:
        parts = add_notice(parts, menu_lists.allergen_text(
            restaurant.menu, session.lang, session.allergens_asked) + "\n\n")
    if changed is not None and not (session.stage == order_flow.CONFIRM
                                    and session.summary_at == order_flow.UNSEEN):
        parts = add_notice(parts, order_flow.text("menu_changed", session.lang))
    return add_notice(parts, order_flow.menu_notice(restaurant.menu, session))


def add_notice(parts: list, notice: str) -> list:
    """
    Put a notice in front of the last part, in the same message (messages cost
    money). Only if WhatsApp would cut the text does it go out on its own.
    """
    if not notice or not parts:
        return parts
    part = dict(parts[-1])
    interactive = part["list"]["body"] if part.get("list") else part.get("body") if part.get("buttons") else ""
    if interactive and len(notice + interactive) > whatsapp_cloud.BODY_MAX:
        return parts[:-1] + [{"body": notice.strip()}, part]
    if part.get("list"):
        part["list"] = {**part["list"], "body": notice + part["list"]["body"]}
    for key in ("body", "fallback"):
        if part.get(key):
            part[key] = notice + part[key]
    return parts[:-1] + [part]


def handle_order_message(restaurant: tenants.Restaurant, sender: str, session: order_flow.Session,
                         incoming: str, reply_id: str, sent_at, is_new: bool) -> list:
    """A message to the order flow while the restaurant takes orders. Returns the parts to send."""
    now = datetime.now(restaurant.tz)  # decides day-based campaigns
    menu = restaurant.menu

    # A tap on a list row or button (or a row title typed) is handled without Claude.
    selection = menu_lists.parse_selection(menu, reply_id, incoming)
    paying = ""  # "bar", typed as the answer to a summary that asks "cash or card?"
    if not reply_id and session.stage == order_flow.CONFIRM and not order_flow.payment_of(menu, session):
        paying = delivery.parse_method(incoming)
        selection = None if paying else selection
    if selection and not reply_id:
        if session.stage == order_flow.CONFIRM and incoming.strip(" .!👍").lower() in BARE_YES:
            selection = None  # a "ja" is an answer, whatever a product is called
        else:  # "Pommes" as the answer to "Reis / Pommes?" is not the product Pommes
            selection = order_flow.answered_variant(menu, session, incoming) or selection
    greeting = welcome_text(restaurant, session.lang) if is_new else ""
    if selection and selection["kind"] in ("categories", "category"):
        remember_customer_message(restaurant, sender, incoming)
        db.save_flow_state(restaurant.id, sender, session.to_dict())
        if selection["kind"] == "categories":
            return [categories_part(restaurant, session.lang, selection["page"], greeting,
                                    checkout=bool(session.cart))]
        return [items_part(restaurant, selection["category"], session.lang, selection["page"],
                           greeting)]

    if selection and selection["kind"] == "confirm" and session.stage == order_flow.CONFIRM \
            and selection["token"] != order_flow.summary_token(menu, session, now):
        # The button of an older summary: never confirm what the customer did not see.
        # The method on the button still counts, the new summary shows it.
        order_flow.set_payment(menu, session, selection)
        answer = order_flow.stale_confirm(menu, session, now)
        remember_customer_message(restaurant, sender, incoming)
        mark_summary(menu, session, now)
        db.save_flow_state(restaurant.id, sender, session.to_dict())
        return [reply_part(restaurant, session, answer, now)]

    if selection and selection["kind"] in ("confirm", "pickup") and not session.cart:
        # A button of an order that is over: it chooses nothing for the next one.
        sent = None if session.new_order else open_sent_order(restaurant, sender)
        wanted = {"pickup": True} if selection["kind"] == "pickup" else {"payment": selection["payment"]}
        if sent and (wanted.get("pickup") and not sent["pickup"]
                     or wanted.get("payment") and wanted["payment"] != sent["payment"]):
            return [{"body": amend_sent_order(restaurant, sent, wanted, incoming, session.lang)}]
        selection = {"kind": "confirm"}

    lead = []  # an answer about the order already sent, before the one about this order
    if selection:
        extraction = tap_extraction(selection, session.lang)
    elif paying:
        extraction = tap_extraction({"kind": "confirm", "payment": paying}, session.lang)
    else:
        sent = open_sent_order(restaurant, sender)
        try:
            extraction = interpret(restaurant, session, incoming, sent)
        except Exception as exc:
            logger.error("Claude extraction error (%s): %s", restaurant.slug, exc)
            return [{"body": msg("error", session.lang)}]
        extraction = order_flow.refuse_sold_out(menu, session, extraction)
        asked = order_flow.allergen_question(menu, extraction)
        if asked is not None:
            # "ja, ist da Milch drin?" waits for the answer, it confirms nothing.
            extraction = {**extraction, "answer": "none", "off_topic": False}
            if order_flow.question_only(extraction) and not session.sold_out_refused:
                if extraction.get("language") in SUPPORTED_LANGS:
                    session.lang = extraction["language"]
                remember_customer_message(restaurant, sender, incoming)
                db.save_flow_state(restaurant.id, sender, session.to_dict())
                greeting = welcome_text(restaurant, session.lang) + "\n\n" if is_new else ""
                return [{"body": greeting + menu_lists.allergen_text(menu, session.lang, asked)}]
            session.allergens_asked = asked
        if sent:
            started = is_another_order(session)
            lang = extraction.get("language") if extraction.get("language") in SUPPORTED_LANGS else session.lang
            answer, done = apply_to_sent_order(restaurant, sent, session, extraction, incoming, lang)
            if done:
                if extraction.get("wants_menu"):
                    answer += owner_commands.customer_text("new_order_hint", lang)
                remember_customer_message(restaurant, sender, incoming)
                session.lang = lang  # for the sold-out notice
                allergies = [n for n in order_flow.note_list(extraction) if order_flow.is_allergy(n)]
                if session.sold_out_refused and allergies:
                    # They wanted to order more: the allergy is for that order too.
                    order_flow.update_note(session, {"note": allergies}, incoming)
                    db.save_flow_state(restaurant.id, sender, session.to_dict())
                return [{"body": answer}]
            lead = [{"body": answer}] if answer else []
            if not started:  # numbers and removals were about the sent order
                extraction = {**extraction, "remove_notes": [], "remove_items": []}
            session.new_order = session.new_order or bool(extraction.get("new_order"))

    if not selection and typed_yes_is_stale(menu, session, extraction, sent_at):
        # e.g. "noch 3 Döner" and "ja" sent back to back: the "ja" answered
        # the older summary. Show the current one instead of saving.
        order_flow.set_payment(menu, session, extraction)
        answer = order_flow.stale_confirm(menu, session, now)
    else:
        # The state machine updates the cart and picks the next question.
        answer = order_flow.advance(menu, session, extraction, now, message=incoming)
    remember_customer_message(restaurant, sender, incoming)

    if session.stage == order_flow.DONE:
        # Interpreting the "ja" takes seconds: did the owner change something meanwhile?
        restaurant = tenants.for_phone_number_id(restaurant.phone_number_id) or restaurant
        seen_menu, menu = menu, restaurant.menu
        session.stage = order_flow.CONFIRM
        token = order_flow.summary_token(seen_menu, session, now)
        changed = order_flow.catch_up(menu, session, seen_menu, now)
        if changed is not None:
            answer = changed
        elif token != order_flow.summary_token(menu, session, now) or session.sold_out_removed or not order_flow.can_confirm(menu, session):
            answer = order_flow.stale_confirm(menu, session, now)
        else:
            session.stage = order_flow.DONE

    if session.stage != order_flow.DONE:
        mark_summary(menu, session, now)
        db.save_flow_state(restaurant.id, sender, session.to_dict())
        # Greet in the language Claude just detected, not the first guess.
        greeting = welcome_text(restaurant, session.lang) if is_new else ""
        if not session.cart and not session.new_order and not extraction.get("wants_menu") \
                and (extraction.get("off_topic") or extraction.get("answer") != "none"):
            # Nothing in the cart and nothing ordered: "wo bleibt mein Essen?",
            # "danke" or a second "ja" is about the order just sent.
            order = db.latest_order(restaurant.id, sender, RECENT_ORDER)
            if order:
                return lead + [{"body": order_status_text(restaurant, order, session.lang)
                                + owner_commands.customer_text("new_order_hint", session.lang)}]
        if order_flow.menu_only(extraction) \
                or (not session.cart and (is_new or extraction.get("wants_menu"))):
            # e.g. "Hallo" or "Speisekarte": greet (if new) and show the
            # categories, all in one list message.
            refused = order_flow.refusals(menu, session, extraction).strip()
            greeting = "\n".join(filter(None, [greeting, refused]))
            return lead + [categories_part(restaurant, session.lang, 1, greeting, pdf=True)]
        return lead + [reply_part(restaurant, session, answer, now, greeting)]

    # Customer said "yes" to the summary. Defensive re-check in code before saving.
    order = order_flow.order_for_storage(menu, session, now)
    is_valid, _subtotal, error = validate_order(restaurant, order)
    total = order["total"]  # after campaign discounts, computed in campaigns.py
    if not is_valid:
        logger.error("Confirmed order failed validation (%s, %s): %s",
                     restaurant.slug, mask(sender), error)
        db.clear_history(restaurant.id, sender)
        return [{"body": msg("error", session.lang)}]

    # Saving and closing the conversation are one transaction: a double "ja"
    # creates one order, and an error here leaves the cart for the retry.
    order_no = save_order(restaurant, sender, order, total, session.lang)
    if order_no is None:
        logger.info("Confirmation already handled (%s, %s).", restaurant.slug, mask(sender))
        return []
    logger.info("%s order #%s saved (%s).", restaurant.slug, order_no, mask(sender))
    if not notify_owner(restaurant, order_no, sender, order, total, session.lang):
        logger.error("Owner of %s was NOT notified about order #%s.", restaurant.slug, order_no)
    db.schedule_followup(restaurant.id, order_no, db.FOLLOWUP_REMIND_OWNER, REMIND_OWNER_AFTER)

    return lead + [{"body": answer}]


# ---------------------------------------------------------------------------
# Inbox worker: handles stored messages one by one
# ---------------------------------------------------------------------------

def process_inbound(item: dict) -> None:
    """
    Handle one inbox row: resolve its restaurant again, answer, mark it done.
    If handling raises, the row is tried again (MAX_ATTEMPTS in total); after
    the last attempt the customer gets the fixed error message.
    """
    message = item["payload"]
    restaurant = tenants.for_phone_number_id(item["phone_number_id"])
    if restaurant is None or restaurant.id != item["restaurant_id"]:
        # The number was removed or moved since the message arrived.
        logger.warning("Inbox message %s dropped: number no longer routed.", item["id"])
        db.finish_inbound(item["restaurant_id"], item["id"], item["claim"], ok=False)
        return
    try:
        if message.get("kind") == "failed_status":
            handle_failed_delivery(restaurant, message)
        else:
            parts = handle_message(restaurant, item["phone"], message.get("text") or "",
                                   message.get("reply_id") or "", message.get("timestamp"))
            deliver(restaurant, item["phone"], parts)
    except Exception:
        logger.exception("Handling inbox message %s (%s) failed, attempt %s.", item["id"],
                         restaurant.slug, item["attempts"])
        if item["attempts"] < MAX_ATTEMPTS:
            db.retry_inbound(restaurant.id, item["id"], item["claim"])
            return
        if db.finish_inbound(restaurant.id, item["id"], item["claim"], ok=False) \
                and message.get("kind") != "failed_status":
            send_text(restaurant, item["phone"], msg("error", detect_simple_language(
                message.get("text") or "")))
        return
    if not db.finish_inbound(restaurant.id, item["id"], item["claim"], ok=True):
        logger.warning("Inbox message %s was taken over by another worker run.", item["id"])


def drain_inbox(limit: int = 1000) -> int:
    """Handle pending messages until none is left (or `limit`). Returns how many."""
    handled = 0
    while handled < limit:
        item = db.claim_inbound()
        if item is None:
            break
        process_inbound(item)
        handled += 1
    return handled


_wakeup = threading.Event()
_worker_lock = threading.Lock()
_worker = None


def ensure_worker() -> None:
    """Start the background worker of this process once (thread mode)."""
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            return
        _worker = threading.Thread(target=_worker_loop, name="inbox-worker", daemon=True)
        _worker.start()


def _worker_loop() -> None:
    while True:
        try:
            db.prune_inbox()
            db.purge_panel_sessions()
            if drain_inbox(limit=20) == 20:  # follow-ups must not wait until a flood of messages is over
                _wakeup.set()
            run_followups()
        except Exception:
            logger.exception("Inbox worker error.")
        # Woken by each webhook; the timeout also picks up rows left by a
        # crashed process (they become pending again after db.INBOX_STALE).
        _wakeup.wait(timeout=30)
        _wakeup.clear()


# ---------------------------------------------------------------------------
# Webhook endpoints
# ---------------------------------------------------------------------------

@app.after_request
def protect(response):
    """No page of this address may run scripts: they could use the owner's panel. The panel sets its own rules."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if response.mimetype == "text/html":
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    return response


@app.route("/webhook", methods=["GET"])
def verify_webhook():
    """Meta's one-time subscription check: echo hub.challenge if the verify token matches."""
    if (META_VERIFY_TOKEN and request.args.get("hub.mode") == "subscribe"
            and hmac.compare_digest(request.args.get("hub.verify_token", "").encode(), META_VERIFY_TOKEN.encode())):
        # Never as HTML: a script in it would run on the address of the owner's panel.
        return Response(request.args.get("hub.challenge", ""), mimetype="text/plain")
    abort(403)


@app.route("/webhook", methods=["POST"])
def webhook():
    """
    Store every incoming customer message and answer Meta with 200 at once.
    Meta retries anything else for days, so even messages for unknown
    numbers get 200 (and are dropped). Handling happens in the worker.
    """
    raw = request.get_data()
    if META_SIGNATURE_CHECK and not whatsapp_cloud.valid_signature(
            raw, request.headers.get("X-Hub-Signature-256", ""), META_APP_SECRET):
        logger.warning("Rejected webhook request with invalid signature.")
        abort(403)
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        abort(400)

    stored = 0
    for message in whatsapp_cloud.parse_messages(payload):
        # One POST can carry messages for several numbers: resolve each one.
        restaurant = tenants.for_phone_number_id(message["phone_number_id"])
        if restaurant is None:
            logger.warning("Message for unknown phone_number_id %s dropped.",
                           message["phone_number_id"])
            continue
        if db.enqueue_inbound(restaurant.id, message["id"], message["phone_number_id"],
                              message["from"], message):
            stored += 1
        else:
            logger.info("Duplicate message for %s ignored.", restaurant.slug)

    for failed in whatsapp_cloud.parse_failed_statuses(payload):
        # Only owner notifications are followed up (see handle_failed_delivery).
        restaurant = tenants.for_phone_number_id(failed["phone_number_id"])
        if restaurant is not None and restaurant.is_owner(failed["to"]) and db.enqueue_inbound(
                restaurant.id, "status:" + failed["id"], failed["phone_number_id"], failed["to"],
                {"kind": "failed_status", **failed}):
            stored += 1

    if stored:
        if INBOX_MODE == "sync":
            drain_inbox()
        else:
            ensure_worker()
            _wakeup.set()
    return "", 200


app.register_blueprint(panel.create_blueprint(closed_text, PUBLIC_BASE_URL, stored_pdf_url))


@app.route("/", methods=["GET"])
def health():
    return "WhatsApp order bot is running."


if INBOX_MODE != "sync":
    # Pick up messages left from before a restart.
    ensure_worker()


if __name__ == "__main__":
    # Not Flask's development server: a stranger could fill the memory with many slow requests.
    waitress.serve(app, host="0.0.0.0", port=5000, threads=8, connection_limit=500, asyncore_use_poll=True,
                   channel_timeout=30, cleanup_interval=10, inbuf_overflow=64 * 1024,
                   max_request_body_size=app.config["MAX_CONTENT_LENGTH"])
