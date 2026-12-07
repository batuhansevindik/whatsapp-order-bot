"""
Automated WhatsApp ordering bot, one deployment for many restaurants.

Flow: Twilio WhatsApp webhook -> restaurant resolved from the `To` number ->
signature check with that restaurant's Twilio credentials -> (security
filter) -> order understanding with Claude -> validation in code (price
always from code) -> SQLite storage + owner notification.

Every function below that touches data receives the request's
`tenants.Restaurant`; there are no global restaurant settings.
"""

import hashlib
import os
import re
import json
import logging
from datetime import datetime, timedelta

from dotenv import load_dotenv
from flask import Flask, abort, request
from twilio.twiml.messaging_response import MessagingResponse
from twilio.rest import Client as TwilioClient
from twilio.request_validator import RequestValidator
import anthropic

import db
import menu_lists
import order_flow
import owner_commands
import tenants

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("whatsapp-bot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# All secrets are read only from the environment — never hard-coded.
# TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN: the main (parent) Twilio account. A
# restaurant with its own subaccount (twilio_account_sid in the restaurants
# table) uses that subaccount's credentials instead.
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")

# Webhook security: every request to /webhook must carry a valid
# X-Twilio-Signature. Set TWILIO_SIGNATURE_CHECK=off ONLY for local tests.
TWILIO_SIGNATURE_CHECK = os.environ.get("TWILIO_SIGNATURE_CHECK", "on").strip().lower() \
    not in ("off", "false", "0", "no")
# The exact public URL configured in the Twilio console (e.g.
# https://bot.example.com/webhook). Recommended behind a reverse proxy / ngrok,
# because Twilio signs the URL it called, not the one Flask sees internally.
PUBLIC_WEBHOOK_URL = os.environ.get("PUBLIC_WEBHOOK_URL", "").strip()

CLAUDE_MODEL = "claude-sonnet-4-6"
MAX_HISTORY = 10  # customer messages kept per number (only for language detection)
MAX_QUANTITY_PER_ITEM = order_flow.MAX_QTY_PER_LINE  # blocks prank orders like "1000 Döner"
# A conversation untouched for this long counts as abandoned and starts fresh.
CONVERSATION_TTL = timedelta(hours=2)

app = Flask(__name__)

# Anthropic client (leave None if no key; checked at call time).
anthropic_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None

# Restaurants, menus, conversation state and orders live in SQLite (see
# db.py). Add restaurants with the admin CLI (admin.py).
db.init_db()


def mask(phone: str) -> str:
    """Log-safe stand-in for a phone number (DSGVO): stable short hash, no digits."""
    if not phone:
        return "-"
    return "p_" + hashlib.sha256(db.bare_number(phone).encode()).hexdigest()[:10]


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
    "en": {"new_order": "🆕 New order", "address": "Address", "note": "Note",
           "total": "Total", "customer_lang": "Customer language"},
    "de": {"new_order": "🆕 Neue Bestellung", "address": "Adresse", "note": "Anmerkung",
           "total": "Gesamt", "customer_lang": "Kundensprache"},
    "tr": {"new_order": "🆕 Yeni sipariş", "address": "Adres", "note": "Not",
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
    # {open} / {close} placeholders are filled with the working hours.
    "closed": {
        "de": "Wir haben derzeit geschlossen. Unsere Öffnungszeiten sind von "
              "{open} bis {close} Uhr.",
        "tr": "Şu anda kapalıyız. Çalışma saatlerimiz {open} - {close} arasındadır.",
        "en": "We are currently closed. Our opening hours are from {open} to {close}.",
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
    "welcome_pdf": {
        "de": " Hier ist unsere Speisekarte als PDF.",
        "tr": " Menümüzü PDF olarak gönderiyoruz.",
        "en": " Here is our menu as a PDF.",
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
    Return whether the restaurant is open now, in its own time zone (never the
    server's). Open from `open` (inclusive) until `close` (exclusive). If close
    is earlier than open (e.g. 17:00-02:00), the range crosses midnight.
    Without opening hours the restaurant is always open.

    `now` can be passed for testing: an aware datetime is converted to the
    restaurant's zone, a naive one is taken as restaurant-local time.
    """
    working_hours = restaurant.menu.get("working_hours")
    if not working_hours:
        return True

    tz = restaurant.tz
    if now is None:
        now = datetime.now(tz)
    elif now.tzinfo is not None:
        now = now.astimezone(tz)

    open_t = datetime.strptime(working_hours["open"], "%H:%M").time()
    close_t = datetime.strptime(working_hours["close"], "%H:%M").time()
    t = now.time()
    if open_t <= close_t:
        return open_t <= t < close_t
    return t >= open_t or t < close_t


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


def usage_logger(restaurant: tenants.Restaurant):
    """Callback for order_flow.extract: one billing row per Claude call."""
    def log(usage):
        db.log_usage(restaurant.id, db.USAGE_CLAUDE, CLAUDE_MODEL,
                     tokens_in=getattr(usage, "input_tokens", 0) or 0,
                     tokens_out=getattr(usage, "output_tokens", 0) or 0)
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

    # Code-level minimum-order check, from the restaurant's own setting.
    if computed_total < restaurant.min_order:
        return False, computed_total, "Below the minimum order value"

    return True, computed_total, None


# ---------------------------------------------------------------------------
# 6) Order storage
# ---------------------------------------------------------------------------

def save_order(restaurant: tenants.Restaurant, sender: str, order: dict, total: float,
               lang: str) -> int:
    """
    Store a validated order and return the restaurant's order number. Unit
    prices are taken from the menu, never from the model.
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
    )


# ---------------------------------------------------------------------------
# 7) Sending messages and notifying the owner
# ---------------------------------------------------------------------------

def twilio_credentials(restaurant: tenants.Restaurant):
    """(account_sid, auth_token): the restaurant's subaccount if it has one, else the main account."""
    if restaurant.twilio_account_sid:
        return restaurant.twilio_account_sid, restaurant.twilio_auth_token
    return TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN


def twilio_rest_ready(restaurant: tenants.Restaurant) -> bool:
    sid, token = twilio_credentials(restaurant)
    return bool(sid and token and restaurant.sender)


def send_whatsapp(restaurant: tenants.Restaurant, to: str, body: str = None,
                  content_sid: str = None, content_variables: dict = None,
                  media_url: str = None, kind: str = "rest") -> bool:
    """
    Send one WhatsApp message from the restaurant's own number through the
    Twilio REST API. Returns True on success. Every sent message is logged
    for billing.
    """
    sid, token = twilio_credentials(restaurant)
    if not (sid and token and to):
        logger.warning("Twilio credentials or recipient missing for restaurant %s; message skipped.",
                       restaurant.slug)
        return False
    to = to if to.startswith("whatsapp:") else f"whatsapp:{to}"
    kwargs = {"from_": restaurant.whatsapp_sender, "to": to}
    if content_sid:
        kwargs["content_sid"] = content_sid
        kwargs["content_variables"] = json.dumps(content_variables or {}, ensure_ascii=False)
    else:
        kwargs["body"] = body
        if media_url:
            kwargs["media_url"] = [media_url]
    try:
        TwilioClient(sid, token).messages.create(**kwargs)
    except Exception as exc:  # external service failure must not break the flow
        # Twilio's error text can contain the phone number: log only code/status.
        logger.error("WhatsApp message (%s) to %s failed: %s code=%s status=%s", restaurant.slug,
                     mask(to), type(exc).__name__, getattr(exc, "code", None),
                     getattr(exc, "status", None))
        return False
    db.log_usage(restaurant.id, db.USAGE_OUTBOUND, kind)
    return True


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


def owner_template_variables(restaurant: tenants.Restaurant, order_no: int, sender: str,
                             order: dict, total: float) -> dict:
    """Variables for the owner template; the numbering is documented in the README."""
    items = "; ".join(f"{i.get('quantity')}x {i.get('name')}" for i in order.get("items", []))
    return {
        "1": str(order_no),
        "2": template_value(items),
        "3": template_value(order_flow.money(restaurant.menu, total, owner_lang(restaurant))),
        "4": template_value(order.get("delivery_address")),
        "5": template_value(order.get("customer_note")),
        "6": template_value(sender.replace("whatsapp:", "")),
    }


def owner_summary_text(restaurant: tenants.Restaurant, order_no: int, sender: str, order: dict,
                       total: float, lang: str) -> str:
    """Free-form (multi-line) order summary for the owner, in the owner's language."""
    olang = owner_lang(restaurant)
    labels = OWNER_LABELS[olang]
    lines = [f"{labels['new_order']} #{order_no} ({sender.replace('whatsapp:', '')}):"]
    for item in order.get("items", []):
        lines.append(f"- {item.get('quantity')}x {item.get('name')}")
    lines.append(f"{labels['address']}: {order.get('delivery_address', '-')}")
    # The note line appears only when a note exists; otherwise it is omitted.
    customer_note = (order.get("customer_note") or "").strip()
    if customer_note:
        lines.append(f"{labels['note']}: {customer_note}")
    for d in order.get("discounts") or []:
        lines.append(f"🎁 {d['name']}: -{order_flow.money(restaurant.menu, d['amount'], olang)}")
    lines.append(f"{labels['total']}: {order_flow.money(restaurant.menu, total, olang)}")
    customer_lang_name = LANG_NAMES[olang].get(normalize_lang(lang), normalize_lang(lang))
    lines.append(f"{labels['customer_lang']}: {customer_lang_name}")
    lines.append("")
    lines.append(owner_commands.owner_text("help", olang))
    return "\n".join(lines)


def notify_owner(restaurant: tenants.Restaurant, order_no: int, sender: str, order: dict,
                 total: float, lang: str = DEFAULT_LANG) -> bool:
    """
    Tell this restaurant's owner about a new order. Returns True if a message went out.

    With an owner template SID set, an approved template is sent, which
    WhatsApp delivers even if the owner has not written to the bot in the last
    24 hours. If that fails (or no template is configured) a free-form summary
    is sent, which only arrives inside the 24-hour window.
    """
    if restaurant.owner_template_sid:
        if send_whatsapp(restaurant, restaurant.owner_phone,
                         content_sid=restaurant.owner_template_sid,
                         content_variables=owner_template_variables(restaurant, order_no, sender,
                                                                    order, total),
                         kind="template"):
            return True
        logger.warning("Owner template failed for %s order #%s; trying a free-form message.",
                       restaurant.slug, order_no)
    return send_whatsapp(restaurant, restaurant.owner_phone,
                         body=owner_summary_text(restaurant, order_no, sender, order, total, lang))


# ---------------------------------------------------------------------------
# 8) Owner replies: accept / reject (only this restaurant's orders)
# ---------------------------------------------------------------------------

def handle_owner_message(restaurant: tenants.Restaurant, incoming: str) -> str:
    """Apply an accept/reject command from the owner; return the reply for the owner."""
    lang = owner_lang(restaurant)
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
        key = "accepted_eta" if eta else "accepted"
        customer_msg = owner_commands.customer_text(key, customer_lang, id=order_no, eta=eta)
        answer = owner_commands.owner_text(
            "accepted", lang, id=order_no,
            eta=owner_commands.owner_text("eta_suffix", lang, eta=eta) if eta else "")
    else:
        customer_msg = owner_commands.customer_text("rejected", customer_lang, id=order_no)
        answer = owner_commands.owner_text("rejected", lang, id=order_no)

    logger.info("%s order #%s %s by owner (eta=%s).", restaurant.slug, order_no, status, eta)
    if not send_whatsapp(restaurant, order["phone"], body=customer_msg):
        answer += owner_commands.owner_text(
            "customer_unreachable", lang, phone=order["phone"].replace("whatsapp:", ""))
    return answer


# ---------------------------------------------------------------------------
# Webhook security
# ---------------------------------------------------------------------------

def webhook_url_for_signature() -> str:
    """The URL Twilio signed: PUBLIC_WEBHOOK_URL if set, else rebuilt from the request."""
    if PUBLIC_WEBHOOK_URL:
        query = request.query_string.decode()
        return PUBLIC_WEBHOOK_URL + (f"?{query}" if query else "")
    url = request.url
    # Behind a TLS-terminating proxy Flask sees http://; Twilio signed https://.
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
    if proto in ("http", "https") and not url.startswith(proto + "://"):
        url = proto + url[url.index("://"):]
    return url


def is_valid_twilio_request(restaurant: tenants.Restaurant) -> bool:
    """
    Check X-Twilio-Signature with the auth token of the Twilio (sub)account
    that owns this restaurant's number. Fails closed if the token is missing.
    """
    if not TWILIO_SIGNATURE_CHECK:
        return True
    sid, token = twilio_credentials(restaurant)
    if not token:
        logger.error("No Twilio auth token for restaurant %s; rejecting webhook request.",
                     restaurant.slug)
        return False
    # A number registered under one restaurant's subaccount must not be
    # reachable through another account (defence in depth; the signature
    # already fails with the wrong token).
    account = request.values.get("AccountSid")
    if account and sid and account != sid:
        return False
    signature = request.headers.get("X-Twilio-Signature", "")
    if not signature:
        return False
    validator = RequestValidator(token)
    return validator.validate(webhook_url_for_signature(), request.form.to_dict(), signature)


def twiml(restaurant: tenants.Restaurant, parts: list) -> str:
    """TwiML with one <Message> per part ({"body", "media"}); empty list = no reply."""
    resp = MessagingResponse()
    for part in parts:
        message = resp.message(part.get("body") or "")
        if part.get("media"):
            message.media(part["media"])
    if parts:
        db.log_usage(restaurant.id, db.USAGE_OUTBOUND, "reply", quantity=len(parts))
    return str(resp)


def reply(restaurant: tenants.Restaurant, text: str) -> str:
    """Build a TwiML response for Twilio."""
    return twiml(restaurant, [{"body": text}])


# ---------------------------------------------------------------------------
# 9) Menu PDF and list messages
# ---------------------------------------------------------------------------

STATIC_MENU_DIR = os.path.join(BASE_DIR, "static", "menus")


def menu_pdf_url(restaurant: tenants.Restaurant):
    """
    Public URL of this restaurant's menu PDF, or None. Its own pdf_url wins;
    otherwise static/menus/<slug>.pdf is served by this app when
    PUBLIC_WEBHOOK_URL tells us the public host.
    """
    if restaurant.pdf_url:
        return restaurant.pdf_url
    if PUBLIC_WEBHOOK_URL and os.path.isfile(os.path.join(STATIC_MENU_DIR, f"{restaurant.slug}.pdf")):
        scheme, _, rest = PUBLIC_WEBHOOK_URL.partition("://")
        return f"{scheme}://{rest.split('/')[0]}/static/menus/{restaurant.slug}.pdf"
    return None


def welcome_part(restaurant: tenants.Restaurant, lang: str) -> dict:
    """First message of a conversation: greeting, with the menu PDF attached if configured."""
    pdf = menu_pdf_url(restaurant)
    body = msg("welcome", lang, restaurant=restaurant.name)
    if pdf:
        body += msg("welcome_pdf", lang)
    return {"body": body, "media": pdf}


def categories_part(restaurant: tenants.Restaurant, lang: str, page: int = 1) -> dict:
    return {"list": menu_lists.category_list(restaurant.menu, lang, page), "lang": lang,
            "fallback": order_flow.format_menu(restaurant.menu, lang)}


def items_part(restaurant: tenants.Restaurant, category: str, lang: str, page: int = 1) -> dict:
    return {"list": menu_lists.item_list(restaurant.menu, category, lang, page), "lang": lang,
            "fallback": menu_lists.category_text(restaurant.menu, category, lang)}


def respond(restaurant: tenants.Restaurant, to: str, parts: list) -> str:
    """
    Deliver the parts of one answer. Plain text and media go back as TwiML.
    List messages can only be sent through the REST API, so when a list is
    involved every part is sent that way, in order; anything that fails falls
    back to text in the TwiML reply (a list becomes its plain-text version).
    """
    if not any("list" in p for p in parts):
        return twiml(restaurant, parts)
    if not twilio_rest_ready(restaurant):
        return twiml(restaurant, [{"body": p["fallback"]} if "list" in p else p for p in parts])

    sid, token = twilio_credentials(restaurant)
    leftovers = []
    for part in parts:
        if "list" in part:
            content = menu_lists.content_sid(
                part["list"], part["lang"], sid, token,
                lambda key: db.get_content_sid(restaurant.id, key),
                lambda key, value: db.save_content_sid(restaurant.id, key, value))
            if not (content and send_whatsapp(restaurant, to, content_sid=content, kind="list")):
                leftovers.append({"body": part["fallback"]})
        elif not send_whatsapp(restaurant, to, body=part.get("body"), media_url=part.get("media")):
            leftovers.append(part)
    return twiml(restaurant, leftovers)


def tap_extraction(item_id: int, lang: str) -> dict:
    """A tapped product, in the same shape Claude's interpretation has: add 1."""
    return {"add_items": [{"id": item_id, "quantity": 1}], "remove_items": [], "answer": "none",
            "wants_checkout": False, "wants_menu": False, "off_topic": False, "language": lang}


# ---------------------------------------------------------------------------
# 5) Webhook endpoint
# ---------------------------------------------------------------------------

@app.route("/webhook", methods=["POST"])
def webhook():
    # Which restaurant? Decided by the number the customer wrote to. `To` is
    # not trusted yet: it only picks whose auth token verifies the signature.
    restaurant = tenants.for_sender(request.values.get("To") or "")
    if restaurant is None:
        # Unknown / retired number or a restaurant without a menu. Same 403 as
        # a bad signature, so unsigned requests cannot probe which numbers exist.
        logger.warning("Webhook for unknown number %s rejected.",
                       db.bare_number(request.values.get("To") or "") or "-")
        abort(403)

    if not is_valid_twilio_request(restaurant):
        logger.warning("Rejected webhook request with invalid Twilio signature (%s).", restaurant.slug)
        abort(403)

    # Twilio retries a webhook that timed out; a replayed request carries the
    # same MessageSid. Each message is handled once.
    if not db.mark_processed(restaurant.id, request.values.get("MessageSid") or ""):
        logger.info("Duplicate MessageSid for %s ignored.", restaurant.slug)
        return str(MessagingResponse())

    incoming = (request.values.get("Body") or "").strip()
    sender = request.values.get("From") or "unknown"

    # The owner's messages to their own restaurant are accept/reject commands,
    # never orders. At any other restaurant the same number is a normal customer.
    # This works while the restaurant is paused too, so open orders can be decided.
    if restaurant.is_owner(sender):
        return reply(restaurant, handle_owner_message(restaurant, incoming))

    if not restaurant.active:
        return reply(restaurant, msg("paused", detect_simple_language(incoming)))

    # Roughly guess the customer's language for messages sent before Claude is
    # called (empty/suspicious/cancel/closed/error). Within an order, Claude's
    # detected language is stored in the flow state.
    lang = detect_sender_language(restaurant, sender, incoming)

    if not incoming:
        return reply(restaurant, msg("empty", lang))

    # 3) Suspicious-pattern check — respond directly without ever calling Claude.
    if looks_suspicious(incoming):
        logger.info("Suspicious message blocked (%s, %s).", restaurant.slug, mask(sender))
        return reply(restaurant, msg("suspicious", lang))

    # "iptal" (cancel) — reset this customer's cart at this restaurant.
    # BEFORE the working-hours check, so the customer can clear the cart even when
    # closed (they cannot start a new order, but cancel always works).
    # The Turkish uppercase "İ" does not lower() to "iptal"; since the phone may
    # auto-capitalize to "İptal", we first normalize İ->I.
    if incoming.replace("İ", "I").strip().lower() == "iptal":
        db.clear_history(restaurant.id, sender)
        logger.info("Cart cancelled (%s, %s).", restaurant.slug, mask(sender))
        return reply(restaurant, msg("cancelled", lang))

    # Working-hours check — if closed, reject without ever calling Claude.
    if not is_within_working_hours(restaurant):
        wh = restaurant.menu.get("working_hours", {})
        logger.info("Message outside working hours (%s).", restaurant.slug)
        return reply(restaurant, msg("closed", lang, open=wh.get("open"), close=wh.get("close")))

    # A new conversation: nothing stored for this customer at this restaurant
    # (first contact, after a finished or cancelled order, or after
    # CONVERSATION_TTL of silence). detect_sender_language above already
    # dropped an expired conversation.
    is_new = db.get_flow_state(restaurant.id, sender) is None \
        and not db.get_history(restaurant.id, sender)
    session = load_session(restaurant, sender, lang)
    now = datetime.now(restaurant.tz)  # decides day-based campaigns
    menu = restaurant.menu

    # The owner may have imported a new menu since this session started.
    changed = order_flow.reconcile_menu(menu, session, now)
    if changed is not None:
        remember_customer_message(restaurant, sender, incoming)
        db.save_flow_state(restaurant.id, sender, session.to_dict())
        return reply(restaurant, changed)

    # A tap on a list row (or its exact title typed) is handled without Claude.
    selection = menu_lists.parse_selection(
        menu, request.values.get("ListId") or request.values.get("ButtonPayload") or "", incoming)
    if selection and selection["kind"] in ("categories", "category"):
        remember_customer_message(restaurant, sender, incoming)
        db.save_flow_state(restaurant.id, sender, session.to_dict())
        parts = [welcome_part(restaurant, session.lang)] if is_new else []
        if selection["kind"] == "categories":
            parts.append(categories_part(restaurant, session.lang, selection["page"]))
        else:
            parts.append(items_part(restaurant, selection["category"], session.lang, selection["page"]))
        return respond(restaurant, sender, parts)

    if selection:  # a product
        extraction = tap_extraction(selection["id"], session.lang)
    else:
        # Claude only interprets the message (forced tool use -> always valid structure).
        try:
            if anthropic_client is None:
                raise RuntimeError("ANTHROPIC_API_KEY is not set.")
            extraction = order_flow.extract(anthropic_client, CLAUDE_MODEL, menu, session, incoming,
                                            on_usage=usage_logger(restaurant))
        except Exception as exc:
            logger.error("Claude extraction error (%s): %s", restaurant.slug, exc)
            return reply(restaurant, msg("error", session.lang))

    # The state machine updates the cart and picks the next question.
    answer = order_flow.advance(menu, session, extraction, now)
    remember_customer_message(restaurant, sender, incoming)

    if session.stage != order_flow.DONE:
        db.save_flow_state(restaurant.id, sender, session.to_dict())
        parts = [welcome_part(restaurant, session.lang)] if is_new else []
        if extraction.get("wants_menu"):
            pdf = menu_pdf_url(restaurant)
            if not is_new and pdf:
                parts.append({"body": "", "media": pdf})
            parts.append(categories_part(restaurant, session.lang))
        elif is_new and not session.cart:
            # e.g. "Hallo": greet and show the categories instead of a generic question.
            parts.append(categories_part(restaurant, session.lang))
        else:
            parts.append({"body": answer})
        return respond(restaurant, sender, parts)

    # Customer said "yes" to the summary. Defensive re-check in code before saving.
    order = order_flow.order_for_storage(menu, session, now)
    is_valid, _subtotal, error = validate_order(restaurant, order)
    total = order["total"]  # after campaign discounts, computed in campaigns.py
    if not is_valid:
        logger.error("Confirmed order failed validation (%s, %s): %s",
                     restaurant.slug, mask(sender), error)
        db.clear_history(restaurant.id, sender)
        return reply(restaurant, msg("error", session.lang))

    # Only the request that removes the conversation may save: a double "ja"
    # sent at the same moment creates one order, not two.
    if not db.claim_conversation(restaurant.id, sender):
        logger.info("Confirmation already handled (%s, %s).", restaurant.slug, mask(sender))
        return str(MessagingResponse())
    order_no = save_order(restaurant, sender, order, total, session.lang)
    logger.info("%s order #%s saved (%s).", restaurant.slug, order_no, mask(sender))
    if not notify_owner(restaurant, order_no, sender, order, total, session.lang):
        logger.error("Owner of %s was NOT notified about order #%s.", restaurant.slug, order_no)

    return reply(restaurant, answer)


@app.route("/", methods=["GET"])
def health():
    return "WhatsApp order bot is running."


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
