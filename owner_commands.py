"""
Restaurant-owner replies: accept or reject an order over WhatsApp.

The owner answers the new-order notification with a short command:

    kabul 12 30     accept order #12, about 30 minutes until delivery
    kabul 12        accept order #12 without an ETA
    kabul           accept the only open order (refused if several are open)
    red 12          reject order #12

German and English words work too (annehmen/accept, ablehnen/reject).
The first number is always the order number, the second the ETA in minutes,
so "kabul 30" means order #30, never "30 minutes".

This module only parses and words the texts. app.py does the database update
and sends the messages.
"""

import re
from typing import Optional

ACCEPT = "accept"
REJECT = "reject"

ACCEPT_WORDS = ("kabul", "onay", "onayla", "accept", "ok", "annehmen", "annahme", "angenommen")
REJECT_WORDS = ("red", "ret", "reddet", "reject", "ablehnen", "abgelehnt")

MAX_ETA_MINUTES = 240

_WORDS_RE = "|".join(sorted(ACCEPT_WORDS + REJECT_WORDS, key=len, reverse=True))
_COMMAND_RE = re.compile(
    rf"^\s*({_WORDS_RE})\b"            # command word
    r"\s*#?\s*(\d+)?"                  # optional order number
    r"\s*(\d+)?"                       # optional ETA
    r"\s*(?:dk|dakika|min|mins|minuten|minutes)?\.?\s*$",
    re.IGNORECASE,
)


def parse(message: str) -> Optional[dict]:
    """
    Return {"action", "order_id", "eta"} for an owner command, or None if the
    message is not a command. order_id / eta are None when not given.
    An ETA outside 1..MAX_ETA_MINUTES is reported as eta="invalid".
    """
    match = _COMMAND_RE.match((message or "").replace("İ", "I"))
    if not match:
        return None
    word, order_id, eta = match.groups()
    action = ACCEPT if word.lower() in ACCEPT_WORDS else REJECT
    result = {"action": action, "order_id": int(order_id) if order_id else None, "eta": None}
    if eta is not None:
        minutes = int(eta)
        result["eta"] = minutes if 1 <= minutes <= MAX_ETA_MINUTES else "invalid"
    return result


# ---------------------------------------------------------------------------
# Texts for the owner (OWNER_LANG)
# ---------------------------------------------------------------------------

OWNER_TEXTS = {
    "help": {
        "tr": "Komutlar:\nkabul <no> <dakika>  → siparişi onayla (örn. kabul 12 30)\n"
              "red <no>  → siparişi reddet",
        "de": "Befehle:\nannehmen <Nr> <Minuten>  → Bestellung annehmen (z.B. annehmen 12 30)\n"
              "ablehnen <Nr>  → Bestellung ablehnen",
        "en": "Commands:\naccept <no> <minutes>  → accept an order (e.g. accept 12 30)\n"
              "reject <no>  → reject an order",
    },
    "accepted": {
        "tr": "✅ #{id} onaylandı{eta}. Müşteriye bildirildi.",
        "de": "✅ #{id} angenommen{eta}. Der Kunde wurde informiert.",
        "en": "✅ #{id} accepted{eta}. The customer has been informed.",
    },
    "eta_suffix": {"tr": " ({eta} dk)", "de": " ({eta} Min.)", "en": " ({eta} min)"},
    "rejected": {
        "tr": "❌ #{id} reddedildi. Müşteriye bildirildi.",
        "de": "❌ #{id} abgelehnt. Der Kunde wurde informiert.",
        "en": "❌ #{id} rejected. The customer has been informed.",
    },
    "customer_unreachable": {
        "tr": "\n⚠️ Müşteriye mesaj gönderilemedi, lütfen arayın: {phone}",
        "de": "\n⚠️ Nachricht an den Kunden fehlgeschlagen, bitte anrufen: {phone}",
        "en": "\n⚠️ Could not message the customer, please call: {phone}",
    },
    "not_found": {
        "tr": "#{id} numaralı sipariş bulunamadı.",
        "de": "Bestellung #{id} wurde nicht gefunden.",
        "en": "Order #{id} was not found.",
    },
    "already_decided": {
        "tr": "#{id} zaten {status}.",
        "de": "#{id} ist bereits {status}.",
        "en": "#{id} is already {status}.",
    },
    "status_accepted": {"tr": "onaylanmış", "de": "angenommen", "en": "accepted"},
    "status_rejected": {"tr": "reddedilmiş", "de": "abgelehnt", "en": "rejected"},
    "status_archived": {"tr": "arşivlenmiş", "de": "archiviert", "en": "archived"},
    "no_pending": {
        "tr": "Bekleyen sipariş yok.",
        "de": "Es gibt keine offenen Bestellungen.",
        "en": "There are no open orders.",
    },
    "need_id": {
        "tr": "Birden fazla bekleyen sipariş var: {ids}. Sipariş numarasını yazın, örn. kabul {first} 30",
        "de": "Mehrere offene Bestellungen: {ids}. Bitte die Nummer angeben, z.B. annehmen {first} 30",
        "en": "Several open orders: {ids}. Please add the order number, e.g. accept {first} 30",
    },
    "invalid_eta": {
        "tr": "Süre 1 ile {max} dakika arasında olmalı.",
        "de": "Die Zeit muss zwischen 1 und {max} Minuten liegen.",
        "en": "The time must be between 1 and {max} minutes.",
    },
}


def owner_text(key: str, lang: str, **fmt) -> str:
    texts = OWNER_TEXTS[key]
    return texts.get(lang, texts["en"]).format(**fmt)


# ---------------------------------------------------------------------------
# Texts for the customer (the language they ordered in)
# ---------------------------------------------------------------------------

CUSTOMER_TEXTS = {
    "accepted_eta": {
        "de": "✅ Ihre Bestellung #{id} wurde vom Restaurant angenommen. "
              "Voraussichtliche Lieferzeit: ca. {eta} Minuten. Guten Appetit!",
        "tr": "✅ #{id} numaralı siparişiniz restoran tarafından onaylandı. "
              "Tahmini teslimat süresi: yaklaşık {eta} dakika. Afiyet olsun!",
        "en": "✅ Your order #{id} has been accepted by the restaurant. "
              "Estimated delivery time: about {eta} minutes. Enjoy your meal!",
    },
    "accepted": {
        "de": "✅ Ihre Bestellung #{id} wurde vom Restaurant angenommen und wird zubereitet.",
        "tr": "✅ #{id} numaralı siparişiniz restoran tarafından onaylandı ve hazırlanıyor.",
        "en": "✅ Your order #{id} has been accepted by the restaurant and is being prepared.",
    },
    "rejected": {
        "de": "❌ Leider kann das Restaurant Ihre Bestellung #{id} gerade nicht annehmen. "
              "Wir bitten um Entschuldigung. Sie können es später gerne erneut versuchen.",
        "tr": "❌ Üzgünüz, restoran #{id} numaralı siparişinizi şu anda kabul edemiyor. "
              "Daha sonra tekrar deneyebilirsiniz.",
        "en": "❌ Sorry, the restaurant cannot accept your order #{id} right now. "
              "You are welcome to try again later.",
    },
}


def customer_text(key: str, lang: str, **fmt) -> str:
    texts = CUSTOMER_TEXTS[key]
    return texts.get(lang, texts["de"]).format(**fmt)
