"""
Automated WhatsApp ordering bot.

Flow: Twilio WhatsApp webhook -> Flask -> (security filter) -> order
understanding with Claude -> validation in code (price always from code) ->
SQLite storage + owner notification.
"""

import os
import re
import json
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import Flask, abort, request
from twilio.twiml.messaging_response import MessagingResponse
from twilio.rest import Client as TwilioClient
from twilio.request_validator import RequestValidator
import anthropic

import campaigns
import db
import menu_lists
import order_flow
import owner_commands

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("whatsapp-bot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MENU_PATH = os.path.join(BASE_DIR, "menu.json")

# All secrets are read only from the environment — never hard-coded.
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN")
TWILIO_WHATSAPP_NUMBER = os.environ.get("TWILIO_WHATSAPP_NUMBER")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
OWNER_WHATSAPP_NUMBER = os.environ.get("OWNER_WHATSAPP_NUMBER")
# Twilio Content template (HX...) for the new-order notification to the owner.
# WhatsApp only delivers free-form messages within 24 hours of the recipient's
# last message; outside that window only an approved template gets through.
OWNER_ORDER_TEMPLATE_SID = os.environ.get("OWNER_ORDER_TEMPLATE_SID", "").strip()

# Webhook security: every request to /webhook must carry a valid
# X-Twilio-Signature. Set TWILIO_SIGNATURE_CHECK=off ONLY for local tests.
TWILIO_SIGNATURE_CHECK = os.environ.get("TWILIO_SIGNATURE_CHECK", "on").strip().lower() \
    not in ("off", "false", "0", "no")
# The exact public URL configured in the Twilio console (e.g.
# https://bot.example.com/webhook). Recommended behind a reverse proxy / ngrok,
# because Twilio signs the URL it called, not the one Flask sees internally.
PUBLIC_WEBHOOK_URL = os.environ.get("PUBLIC_WEBHOOK_URL", "").strip()

# Menu PDF sent with the first message of every new conversation (and when the
# customer asks for the menu). Twilio fetches media itself, so this must be a
# public https URL. If unset, static/menu.pdf is served by this app and used
# when PUBLIC_WEBHOOK_URL tells us the public host. Nothing set = no PDF.
MENU_PDF_URL = os.environ.get("MENU_PDF_URL", "").strip()

CLAUDE_MODEL = "claude-sonnet-4-6"
MAX_HISTORY = 10  # customer messages kept per number (only for language detection)
MAX_QUANTITY_PER_ITEM = order_flow.MAX_QTY_PER_LINE  # blocks prank orders like "1000 Döner"
# A conversation untouched for this long counts as abandoned and starts fresh.
CONVERSATION_TTL = timedelta(hours=2)

app = Flask(__name__)

# Load the menu file once.
with open(MENU_PATH, "r", encoding="utf-8") as f:
    MENU = json.load(f)

# Opening hours are always checked in the restaurant's own time zone, never the
# server's (a server in a data centre often runs on UTC).
RESTAURANT_TZ = ZoneInfo(os.environ.get("RESTAURANT_TZ") or MENU.get("timezone") or "Europe/Berlin")
CURRENCY = MENU.get("currency", order_flow.DEFAULT_CURRENCY)

for problem in campaigns.validate_rules(MENU):
    logger.error("menu.json: %s (rule ignored or wrong until fixed)", problem)

# id -> product lookup table (for validation and price calculation).
MENU_BY_ID = {int(item["id"]): item for item in MENU["items"]}

# Anthropic client (leave None if no key; checked at call time).
anthropic_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None

# Conversation state, recent customer messages and orders live in SQLite
# (see db.py), so they survive restarts. The order flow itself (which question
# comes next) is the state machine in order_flow.py, stored as flow_state.
db.init_db()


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

# Owner-notification labels, in the owner's configured language (OWNER_LANG).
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
    
# Owner's preferred language for order notifications (independent of the customer's language).
OWNER_LANG = normalize_lang(os.environ.get("OWNER_LANG", "en"))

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


def detect_sender_language(sender: str, incoming: str) -> str:
    """
    Guess the customer's language for the fixed system messages. Since a single
    message (e.g. "iptal") can be misleading, it evaluates all of this number's
    past customer messages together with the incoming message.
    """
    history = db.get_history(sender, max_age=CONVERSATION_TTL)
    parts = [m["content"] for m in history if m.get("role") == "user"]
    parts.append(incoming or "")
    return detect_simple_language(" ".join(parts))


# ---------------------------------------------------------------------------
# Working-hours check
# ---------------------------------------------------------------------------

def is_within_working_hours(now: datetime = None) -> bool:
    """
    Return whether it is currently within the menu's working_hours, in the
    restaurant's time zone (RESTAURANT_TZ, default Europe/Berlin).
    Open from `open` (inclusive) until `close` (exclusive). If close is earlier
    than open (e.g. 17:00-02:00), the range crosses midnight.
    If working_hours is not defined, always returns True (no restriction).

    `now` can be passed for testing: an aware datetime is converted to the
    restaurant's zone, a naive one is taken as restaurant-local time.
    """
    working_hours = MENU.get("working_hours")
    if not working_hours:
        return True

    if now is None:
        now = datetime.now(RESTAURANT_TZ)
    elif now.tzinfo is not None:
        now = now.astimezone(RESTAURANT_TZ)

    open_t = datetime.strptime(working_hours["open"], "%H:%M").time()
    close_t = datetime.strptime(working_hours["close"], "%H:%M").time()
    t = now.time()
    if open_t <= close_t:
        return open_t <= t < close_t
    return t >= open_t or t < close_t


# ---------------------------------------------------------------------------
# 1 + 2) Order flow: Claude interprets, the state machine decides
# ---------------------------------------------------------------------------

def remember_customer_message(sender: str, message: str) -> None:
    """Keep the last few customer messages; used only to guess the language of fixed replies."""
    history = db.get_history(sender, max_age=CONVERSATION_TTL)
    history.append({"role": "user", "content": message})
    db.save_history(sender, history[-MAX_HISTORY:])


def load_session(sender: str, lang: str) -> order_flow.Session:
    """
    Read the stored flow state. A missing or unreadable state starts a fresh
    order in the guessed language; Claude's language detection updates it later.
    """
    stored = db.get_flow_state(sender)
    if stored:
        try:
            return order_flow.Session.from_dict(stored)
        except (TypeError, ValueError, KeyError) as exc:
            logger.warning("Discarding unreadable flow state (%s): %s", sender, exc)
    return order_flow.Session(lang=lang)


# ---------------------------------------------------------------------------
# 4) Output validation — money is always computed by the code itself
# ---------------------------------------------------------------------------

def validate_order(order: dict):
    """
    Validate that the products in the order exist in the menu and recompute the
    subtotal from the menu's real prices. If it does not match the order's
    "subtotal" (or "total" when there is no subtotal) within 0.01, it is rejected.
    Campaign discounts are not part of this check; they are computed in
    campaigns.py from the same cart.

    Returns: (is_valid: bool, computed_total: float, error: str|None)
    """
    items = order.get("items") or []
    if not items:
        return False, 0.0, "Order is empty."

    computed_total = 0.0
    for item in items:
        try:
            item_id = int(item["id"])
            quantity = int(item["quantity"])
        except (KeyError, TypeError, ValueError):
            return False, 0.0, "Invalid product format."

        if item_id not in MENU_BY_ID:
            return False, 0.0, f"Product not on the menu: id={item_id}"
        if quantity <= 0 or quantity > MAX_QUANTITY_PER_ITEM:
            return False, 0.0, "Invalid quantity."

        # The price is ALWAYS taken from the menu — the model's price is never trusted.
        # For variant products (e.g. "Döner (Tavuk)") only the name changes;
        # the price always comes from the original price field in the menu, via id.
        computed_total += MENU_BY_ID[item_id]["price"] * quantity

    model_total = order.get("subtotal", order.get("total"))
    try:
        model_total = float(model_total)
    except (TypeError, ValueError):
        return False, computed_total, "The model's total field is not numeric."

    if abs(computed_total - model_total) > 0.01:
        return False, computed_total, "Total amount does not match."

    # Code-level minimum-order check — caught here even if the model skips the rule.
    # A natural extension since the price is already computed in code.
    minimum_order = MENU.get("minimum_order", 0)
    if computed_total < minimum_order:
        return False, computed_total, "Below the minimum order value"

    return True, computed_total, None


# ---------------------------------------------------------------------------
# 6) Order storage
# ---------------------------------------------------------------------------

def save_order(sender: str, order: dict, total: float, lang: str) -> int:
    """
    Store a validated order in SQLite and return its id. Unit prices are taken
    from the menu, never from the model.
    """
    items = [
        {
            "menu_item_id": int(item["id"]),
            "name": item.get("name") or MENU_BY_ID[int(item["id"])]["name"],
            "quantity": int(item["quantity"]),
            "unit_price": MENU_BY_ID[int(item["id"])]["price"],
        }
        for item in order.get("items", [])
    ]
    return db.save_order(
        phone=sender,
        items=items,
        delivery_address=order.get("delivery_address", ""),
        customer_note=order.get("customer_note", ""),
        total=total,
        currency=CURRENCY,
        customer_lang=lang,
        subtotal=order.get("subtotal"),
        discounts=order.get("discounts") or [],
    )


# ---------------------------------------------------------------------------
# 7) Owner notification
# ---------------------------------------------------------------------------

def send_whatsapp(to: str, body: str = None, content_sid: str = None,
                  content_variables: dict = None, media_url: str = None) -> bool:
    """Send one WhatsApp message through the Twilio REST API. Returns True on success."""
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_WHATSAPP_NUMBER and to):
        logger.warning("Twilio credentials or recipient missing, message to %s skipped.", to)
        return False
    kwargs = {"from_": TWILIO_WHATSAPP_NUMBER, "to": to}
    if content_sid:
        kwargs["content_sid"] = content_sid
        kwargs["content_variables"] = json.dumps(content_variables or {}, ensure_ascii=False)
    else:
        kwargs["body"] = body
        if media_url:
            kwargs["media_url"] = [media_url]
    try:
        TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN).messages.create(**kwargs)
        return True
    except Exception as exc:  # external service failure must not break the flow
        logger.error("WhatsApp message to %s failed: %s", to, exc)
        return False


def template_value(value, limit: int = 300) -> str:
    """
    WhatsApp rejects template variables that are empty or contain newlines,
    tabs or more than four spaces in a row. Flatten and shorten them.
    """
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or "-"


def owner_template_variables(order_id: int, sender: str, order: dict, total: float) -> dict:
    """Variables for OWNER_ORDER_TEMPLATE_SID; the numbering is documented in the README."""
    items = "; ".join(f"{i.get('quantity')}x {i.get('name')}" for i in order.get("items", []))
    return {
        "1": str(order_id),
        "2": template_value(items),
        "3": template_value(order_flow.money(MENU, total, OWNER_LANG)),
        "4": template_value(order.get("delivery_address")),
        "5": template_value(order.get("customer_note")),
        "6": template_value(sender.replace("whatsapp:", "")),
    }


def owner_summary_text(order_id: int, sender: str, order: dict, total: float, lang: str) -> str:
    """Free-form (multi-line) order summary for the owner, in OWNER_LANG."""
    labels = OWNER_LABELS[OWNER_LANG]
    lines = [f"{labels['new_order']} #{order_id} ({sender.replace('whatsapp:', '')}):"]
    for item in order.get("items", []):
        lines.append(f"- {item.get('quantity')}x {item.get('name')}")
    lines.append(f"{labels['address']}: {order.get('delivery_address', '-')}")
    # The note line appears only when a note exists; otherwise it is omitted.
    customer_note = (order.get("customer_note") or "").strip()
    if customer_note:
        lines.append(f"{labels['note']}: {customer_note}")
    for d in order.get("discounts") or []:
        lines.append(f"🎁 {d['name']}: -{order_flow.money(MENU, d['amount'], OWNER_LANG)}")
    lines.append(f"{labels['total']}: {order_flow.money(MENU, total, OWNER_LANG)}")
    customer_lang_name = LANG_NAMES[OWNER_LANG].get(normalize_lang(lang), normalize_lang(lang))
    lines.append(f"{labels['customer_lang']}: {customer_lang_name}")
    lines.append("")
    lines.append(owner_commands.owner_text("help", OWNER_LANG))
    return "\n".join(lines)


def notify_owner(order_id: int, sender: str, order: dict, total: float,
                 lang: str = DEFAULT_LANG) -> bool:
    """
    Tell the restaurant owner about a new order. Returns True if a message went out.

    With OWNER_ORDER_TEMPLATE_SID set, an approved template is sent, which
    WhatsApp delivers even if the owner has not written to the bot in the last
    24 hours. If that fails (or no template is configured) a free-form summary
    is sent, which only arrives inside the 24-hour window.
    """
    if OWNER_ORDER_TEMPLATE_SID:
        if send_whatsapp(OWNER_WHATSAPP_NUMBER, content_sid=OWNER_ORDER_TEMPLATE_SID,
                         content_variables=owner_template_variables(order_id, sender, order, total)):
            return True
        logger.warning("Owner template failed for order %s; trying a free-form message.", order_id)
    return send_whatsapp(OWNER_WHATSAPP_NUMBER,
                         body=owner_summary_text(order_id, sender, order, total, lang))


# ---------------------------------------------------------------------------
# 8) Owner replies: accept / reject
# ---------------------------------------------------------------------------

def _bare_number(number: str) -> str:
    return re.sub(r"[^\d+]", "", (number or "").replace("whatsapp:", ""))


def is_owner(sender: str) -> bool:
    return bool(OWNER_WHATSAPP_NUMBER) and _bare_number(sender) == _bare_number(OWNER_WHATSAPP_NUMBER)


def handle_owner_message(incoming: str) -> str:
    """Apply an accept/reject command from the owner; return the reply for the owner."""
    lang = OWNER_LANG
    command = owner_commands.parse(incoming)
    if command is None:
        return owner_commands.owner_text("help", lang)
    if command["eta"] == "invalid":
        return owner_commands.owner_text("invalid_eta", lang, max=owner_commands.MAX_ETA_MINUTES)

    order_id = command["order_id"]
    if order_id is None:
        pending = db.pending_order_ids()
        if not pending:
            return owner_commands.owner_text("no_pending", lang)
        if len(pending) > 1:
            return owner_commands.owner_text(
                "need_id", lang, ids=", ".join(f"#{i}" for i in pending), first=pending[0])
        order_id = pending[0]

    order = db.get_order(order_id)
    if order is None:
        return owner_commands.owner_text("not_found", lang, id=order_id)

    accept = command["action"] == owner_commands.ACCEPT
    status = db.ORDER_ACCEPTED if accept else db.ORDER_REJECTED
    eta = command["eta"] if accept else None
    if not db.set_order_status(order_id, status, eta):
        current = db.get_order(order_id)["status"]
        return owner_commands.owner_text(
            "already_decided", lang, id=order_id,
            status=owner_commands.owner_text(f"status_{current}", lang))

    # The customer wrote to us minutes ago, so a free-form message is inside the 24h window.
    customer_lang = normalize_lang(order["customer_lang"])
    if accept:
        key = "accepted_eta" if eta else "accepted"
        customer_msg = owner_commands.customer_text(key, customer_lang, id=order_id, eta=eta)
        answer = owner_commands.owner_text(
            "accepted", lang, id=order_id,
            eta=owner_commands.owner_text("eta_suffix", lang, eta=eta) if eta else "")
    else:
        customer_msg = owner_commands.customer_text("rejected", customer_lang, id=order_id)
        answer = owner_commands.owner_text("rejected", lang, id=order_id)

    logger.info("Order %s %s by owner (eta=%s).", order_id, status, eta)
    if not send_whatsapp(order["phone"], body=customer_msg):
        answer += owner_commands.owner_text(
            "customer_unreachable", lang, phone=order["phone"].replace("whatsapp:", ""))
    return answer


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


def is_valid_twilio_request() -> bool:
    """Check X-Twilio-Signature. Fails closed if the auth token is missing."""
    if not TWILIO_SIGNATURE_CHECK:
        return True
    if not TWILIO_AUTH_TOKEN:
        logger.error("TWILIO_AUTH_TOKEN is not set; rejecting webhook request.")
        return False
    signature = request.headers.get("X-Twilio-Signature", "")
    if not signature:
        return False
    validator = RequestValidator(TWILIO_AUTH_TOKEN)
    return validator.validate(webhook_url_for_signature(), request.form.to_dict(), signature)


def twiml(parts: list) -> str:
    """TwiML with one <Message> per part ({"body", "media"}); empty list = no reply."""
    resp = MessagingResponse()
    for part in parts:
        message = resp.message(part.get("body") or "")
        if part.get("media"):
            message.media(part["media"])
    return str(resp)


def reply(text: str) -> str:
    """Build a TwiML response for Twilio."""
    return twiml([{"body": text}])


# ---------------------------------------------------------------------------
# 9) Menu PDF and list messages
# ---------------------------------------------------------------------------

STATIC_MENU_PDF = os.path.join(BASE_DIR, "static", "menu.pdf")


def menu_pdf_url():
    """Public URL of the menu PDF, or None if there is none (see MENU_PDF_URL)."""
    if MENU_PDF_URL:
        return MENU_PDF_URL
    if PUBLIC_WEBHOOK_URL and os.path.isfile(STATIC_MENU_PDF):
        scheme, _, rest = PUBLIC_WEBHOOK_URL.partition("://")
        return f"{scheme}://{rest.split('/')[0]}/static/menu.pdf"
    return None


def welcome_part(lang: str) -> dict:
    """First message of a conversation: greeting, with the menu PDF attached if configured."""
    pdf = menu_pdf_url()
    body = msg("welcome", lang, restaurant=MENU.get("restaurant", ""))
    if pdf:
        body += msg("welcome_pdf", lang)
    return {"body": body, "media": pdf}


def categories_part(lang: str, page: int = 1) -> dict:
    return {"list": menu_lists.category_list(MENU, lang, page), "lang": lang,
            "fallback": order_flow.format_menu(MENU, lang)}


def items_part(category: str, lang: str, page: int = 1) -> dict:
    return {"list": menu_lists.item_list(MENU, category, lang, page), "lang": lang,
            "fallback": menu_lists.category_text(MENU, category, lang)}


def twilio_rest_ready() -> bool:
    return bool(TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_WHATSAPP_NUMBER)


def respond(to: str, parts: list) -> str:
    """
    Deliver the parts of one answer. Plain text and media go back as TwiML.
    List messages can only be sent through the REST API, so when a list is
    involved every part is sent that way, in order; anything that fails falls
    back to text in the TwiML reply (a list becomes its plain-text version).
    """
    if not any("list" in p for p in parts):
        return twiml(parts)
    if not twilio_rest_ready():
        return twiml([{"body": p["fallback"]} if "list" in p else p for p in parts])

    leftovers = []
    for part in parts:
        if "list" in part:
            sid = menu_lists.content_sid(part["list"], part["lang"], TWILIO_ACCOUNT_SID,
                                         TWILIO_AUTH_TOKEN, db.get_content_sid, db.save_content_sid)
            if not (sid and send_whatsapp(to, content_sid=sid)):
                leftovers.append({"body": part["fallback"]})
        elif not send_whatsapp(to, body=part.get("body"), media_url=part.get("media")):
            leftovers.append(part)
    return twiml(leftovers)


def tap_extraction(item_id: int, lang: str) -> dict:
    """A tapped product, in the same shape Claude's interpretation has: add 1."""
    return {"add_items": [{"id": item_id, "quantity": 1}], "remove_items": [], "answer": "none",
            "wants_checkout": False, "wants_menu": False, "off_topic": False, "language": lang}


# ---------------------------------------------------------------------------
# 5) Webhook endpoint
# ---------------------------------------------------------------------------

@app.route("/webhook", methods=["POST"])
def webhook():
    if not is_valid_twilio_request():
        logger.warning("Rejected webhook request with invalid Twilio signature.")
        abort(403)

    incoming = (request.values.get("Body") or "").strip()
    sender = request.values.get("From") or "unknown"

    # Messages from the restaurant owner are accept/reject commands, never orders.
    if is_owner(sender):
        return reply(handle_owner_message(incoming))

    # Roughly guess the customer's language for messages sent before Claude is
    # called (empty/suspicious/cancel/closed/error). Within an order, Claude's
    # detected language is stored in the flow state.
    lang = detect_sender_language(sender, incoming)

    if not incoming:
        return reply(msg("empty", lang))

    # 3) Suspicious-pattern check — respond directly without ever calling Claude.
    if looks_suspicious(incoming):
        logger.info("Suspicious message blocked (%s).", sender)
        return reply(msg("suspicious", lang))

    # "iptal" (cancel) — completely reset this number's cart/conversation history.
    # BEFORE the working-hours check, so the customer can clear the cart even when
    # closed (they cannot start a new order, but cancel always works).
    # The Turkish uppercase "İ" does not lower() to "iptal"; since the phone may
    # auto-capitalize to "İptal", we first normalize İ->I.
    if incoming.replace("İ", "I").strip().lower() == "iptal":
        db.clear_history(sender)
        logger.info("Cart cancelled (%s).", sender)
        return reply(msg("cancelled", lang))

    # Working-hours check — if closed, reject without ever calling Claude.
    if not is_within_working_hours():
        wh = MENU.get("working_hours", {})
        logger.info("Message outside working hours (%s).", sender)
        return reply(msg("closed", lang, open=wh.get("open"), close=wh.get("close")))

    # A new conversation: nothing stored for this number (first contact, after a
    # finished or cancelled order, or after CONVERSATION_TTL of silence).
    # detect_sender_language above already dropped an expired conversation.
    is_new = db.get_flow_state(sender) is None and not db.get_history(sender)
    session = load_session(sender, lang)
    now = datetime.now(RESTAURANT_TZ)  # decides day-based campaigns

    # A tap on a list row (or its exact title typed) is handled without Claude.
    selection = menu_lists.parse_selection(
        MENU, request.values.get("ListId") or request.values.get("ButtonPayload") or "", incoming)
    if selection and selection["kind"] in ("categories", "category"):
        remember_customer_message(sender, incoming)
        db.save_flow_state(sender, session.to_dict())
        parts = [welcome_part(session.lang)] if is_new else []
        if selection["kind"] == "categories":
            parts.append(categories_part(session.lang, selection["page"]))
        else:
            parts.append(items_part(selection["category"], session.lang, selection["page"]))
        return respond(sender, parts)

    if selection:  # a product
        extraction = tap_extraction(selection["id"], session.lang)
    else:
        # Claude only interprets the message (forced tool use -> always valid structure).
        try:
            if anthropic_client is None:
                raise RuntimeError("ANTHROPIC_API_KEY is not set.")
            extraction = order_flow.extract(anthropic_client, CLAUDE_MODEL, MENU, session, incoming)
        except Exception as exc:
            logger.error("Claude extraction error: %s", exc)
            return reply(msg("error", session.lang))

    # The state machine updates the cart and picks the next question.
    answer = order_flow.advance(MENU, session, extraction, now)
    remember_customer_message(sender, incoming)

    if session.stage != order_flow.DONE:
        db.save_flow_state(sender, session.to_dict())
        parts = [welcome_part(session.lang)] if is_new else []
        if extraction.get("wants_menu"):
            if not is_new and menu_pdf_url():
                parts.append({"body": "", "media": menu_pdf_url()})
            parts.append(categories_part(session.lang))
        elif is_new and not session.cart:
            # e.g. "Hallo": greet and show the categories instead of a generic question.
            parts.append(categories_part(session.lang))
        else:
            parts.append({"body": answer})
        return respond(sender, parts)

    # Customer said "yes" to the summary. Defensive re-check in code before saving.
    order = order_flow.order_for_storage(MENU, session, now)
    is_valid, _subtotal, error = validate_order(order)
    total = order["total"]  # after campaign discounts, computed in campaigns.py
    if not is_valid:
        logger.error("Confirmed order failed validation (%s): %s", sender, error)
        db.clear_history(sender)
        return reply(msg("error", session.lang))

    order_id = save_order(sender, order, total, session.lang)
    logger.info("Order %s saved (%s).", order_id, sender)
    if not notify_owner(order_id, sender, order, total, session.lang):
        logger.error("Owner was NOT notified about order %s.", order_id)

    # Order complete: reset this number's conversation and flow state.
    db.clear_history(sender)
    return reply(answer)


@app.route("/", methods=["GET"])
def health():
    return "WhatsApp order bot is running."


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
