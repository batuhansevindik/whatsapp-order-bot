"""
Fixed commands: the owner's accept/reject over WhatsApp, the customer's cancel.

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

# A customer's "cancel everything" is recognised in code, without the model:
# one cancel word plus filler words only. "Döner stornieren" or "nicht
# stornieren" contain other words and go to Claude like any message.
CANCEL_WORDS = {
    "de": {"stornieren", "storniere", "storno", "abbrechen"},
    "tr": {"iptal"},
    "en": {"cancel"},
}
_CANCEL_FILLERS = set(
    "ich möchte will würde gerne bitte meine die alles ganze komplette bestellung wieder "
    "sipariş siparişi siparişimi lütfen et edin eder misiniz etmek istiyorum hepsini "
    "i want to would like please my the whole order everything".split())


def parse_cancel(message: str) -> Optional[str]:
    """The language of the cancel word if the whole message is a cancel command, else None."""
    words = re.findall(r"\w+", (message or "").replace("İ", "I").lower())
    for lang, cancel_words in CANCEL_WORDS.items():
        rest = [w for w in words if w not in cancel_words]
        if len(rest) < len(words) and all(w in _CANCEL_FILLERS for w in rest):
            return lang
    return None

_WORDS_RE = "|".join(sorted(ACCEPT_WORDS + REJECT_WORDS, key=len, reverse=True))
_COMMAND_RE = re.compile(
    rf"^\s*({_WORDS_RE})\b"            # command word
    r"\s*#?\s*(\d+)?"                  # optional order number
    r"\s*(\d+)?"                       # optional ETA
    r"\s*(?:dk|dakika|min|mins|minuten|minutes)?\.?\s*$",
    re.IGNORECASE,
)


def is_panel(message: str) -> bool:
    """Did the owner ask for the panel link?"""
    return re.findall(r"\w+", (message or "").lower()) == ["panel"]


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
              "red <no>  → siparişi reddet\n"
              "panel  → açılış saatleri, kapalı günler, minimum tutar",
        "de": "Befehle:\nannehmen <Nr> <Minuten>  → Bestellung annehmen (z.B. annehmen 12 30)\n"
              "ablehnen <Nr>  → Bestellung ablehnen\n"
              "panel  → Öffnungszeiten, geschlossene Tage, Mindestbestellwert",
        "en": "Commands:\naccept <no> <minutes>  → accept an order (e.g. accept 12 30)\n"
              "reject <no>  → reject an order\n"
              "panel  → opening hours, closed days, minimum order",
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
    "status_cancelled": {"tr": "müşteri tarafından iptal edilmiş", "de": "vom Kunden storniert",
                         "en": "cancelled by the customer"},
    "customer_cancelled": {
        "tr": "🚫 Müşteri #{id} numaralı siparişi iptal etti. Lütfen hazırlamayın.",
        "de": "🚫 Der Kunde hat Bestellung #{id} storniert. Bitte nicht zubereiten.",
        "en": "🚫 The customer cancelled order #{id}. Please do not prepare it.",
    },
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
    "ready_eta": {
        "de": "✅ Ihre Bestellung #{id} wurde vom Restaurant angenommen. "
              "Abholbereit in ca. {eta} Minuten: {place}",
        "tr": "✅ #{id} numaralı siparişiniz restoran tarafından onaylandı. "
              "Yaklaşık {eta} dakika sonra teslim alabilirsiniz: {place}",
        "en": "✅ Your order #{id} has been accepted by the restaurant. "
              "Ready for pickup in about {eta} minutes: {place}",
    },
    # Answers about an order that was already sent to the restaurant.
    "status_new": {
        "de": "Ihre Bestellung #{id} liegt dem Restaurant vor, ist aber noch nicht bestätigt. "
              "Zum Stornieren schreiben Sie 'stornieren'.",
        "tr": "#{id} numaralı siparişiniz restorana iletildi ama henüz onaylanmadı. "
              "İptal etmek için 'iptal' yazın.",
        "en": "Your order #{id} is with the restaurant but not confirmed yet. "
              "To cancel it, type 'cancel'.",
    },
    "status_accepted_eta": {
        "de": "Ihre Bestellung #{id} wurde um {time} Uhr angenommen, Lieferzeit ca. {eta} Minuten.",
        "tr": "#{id} numaralı siparişiniz saat {time} itibarıyla onaylandı, teslimat yaklaşık {eta} dakika.",
        "en": "Your order #{id} was accepted at {time}, delivery takes about {eta} minutes.",
    },
    "status_ready_eta": {
        "de": "Ihre Bestellung #{id} wurde um {time} Uhr angenommen, abholbereit nach ca. {eta} Minuten.",
        "tr": "#{id} numaralı siparişiniz saat {time} itibarıyla onaylandı, yaklaşık {eta} dakikada hazır olur.",
        "en": "Your order #{id} was accepted at {time}, ready for pickup after about {eta} minutes.",
    },
    "new_order_hint": {
        "de": "\nNeue Bestellung? Schreiben Sie 'menu'.",
        "tr": "\nYeni sipariş için 'menü' yazın.",
        "en": "\nNew order? Type 'menu'.",
    },
    "still_open": {
        "de": "⏳ Das Restaurant hat Ihre Bestellung #{id} noch nicht bestätigt. "
              "Sie können weiter warten oder mit 'stornieren' absagen.",
        "tr": "⏳ Restoran #{id} numaralı siparişinizi henüz onaylamadı. "
              "Bekleyebilir ya da 'iptal' yazarak vazgeçebilirsiniz.",
        "en": "⏳ The restaurant has not confirmed your order #{id} yet. "
              "You can keep waiting or type 'cancel' to call it off.",
    },
    "order_cancelled": {
        "de": "Ihre Bestellung #{id} wurde storniert.",
        "tr": "#{id} numaralı siparişiniz iptal edildi.",
        "en": "Your order #{id} has been cancelled.",
    },
    "too_late_to_cancel": {
        "de": "Ihre Bestellung #{id} wurde bereits angenommen und kann hier nicht mehr storniert "
              "werden. Bitte wenden Sie sich direkt an das Restaurant.",
        "tr": "#{id} numaralı siparişiniz onaylandığı için buradan iptal edilemiyor. "
              "Lütfen doğrudan restoranla iletişime geçin.",
        "en": "Your order #{id} has already been accepted and can no longer be cancelled here. "
              "Please contact the restaurant directly.",
    },
    # A note or address sent after the order; {details} = address and note as they now stand.
    "change_sent": {
        "de": "✏️ Ihre Änderung zu Bestellung #{id} geht an das Restaurant.\n{details}",
        "tr": "✏️ #{id} numaralı siparişinizdeki değişiklik restorana iletiliyor.\n{details}",
        "en": "✏️ Your change to order #{id} is being sent to the restaurant.\n{details}",
    },
    "change_none": {
        "de": "Ihre Bestellung #{id} ist unverändert.\n{details}",
        "tr": "#{id} numaralı siparişinizde değişiklik yok.\n{details}",
        "en": "Your order #{id} is unchanged.\n{details}",
    },
    "change_late": {
        "de": "\nDie Bestellung ist schon in Arbeit. Wenn es wichtig ist (z.B. Allergie), rufen Sie bitte "
              "direkt im Restaurant an.",
        "tr": "\nSiparişiniz hazırlanıyor. Önemliyse (örn. alerji) lütfen doğrudan restoranı arayın.",
        "en": "\nThe order is already being prepared. If it is important (e.g. an allergy), please call the "
              "restaurant directly.",
    },
    "items_fixed": {
        "de": "Artikel einer gesendeten Bestellung (#{id}) kann ich nicht ändern. "
              "Bitte rufen Sie dafür direkt im Restaurant an.",
        "tr": "Gönderilmiş siparişteki (#{id}) ürünleri değiştiremiyorum. Bunun için lütfen restoranı arayın.",
        "en": "I cannot change the items of an order already sent (#{id}). Please call the restaurant for that.",
    },
    # Another address can mean another fee, or no delivery at all: only the restaurant can decide that.
    "place_fixed": {
        "de": "\nLieferadresse außerhalb des bisherigen Liefergebiets oder ein Wechsel zwischen Lieferung und "
              "Abholung: Das kann ich bei einer gesendeten Bestellung (#{id}) nicht ändern. Bitte rufen Sie dafür "
              "direkt im Restaurant an.",
        "tr": "\nGönderilmiş siparişte (#{id}) başka bir teslimat bölgesine geçemiyorum, teslimat ile gel-al "
              "arasında da değişiklik yapamıyorum. Bunun için lütfen restoranı arayın.",
        "en": "\nFor an order already sent (#{id}) I cannot switch to another delivery area, or between delivery "
              "and pickup. Please call the restaurant for that.",
    },
    "address_incomplete": {
        "de": "\nDie neue Adresse habe ich nicht übernommen: Bitte schreiben Sie sie vollständig, mit Straße, "
              "Hausnummer und Postleitzahl.",
        "tr": "\nYeni adresi kaydetmedim: Lütfen sokak, kapı numarası ve posta koduyla tam olarak yazın.",
        "en": "\nI did not take over the new address: please write it in full, with street, house number and "
              "postal code.",
    },
    "note_cut": {
        "de": "\nDie Anmerkung ist zu lang und wurde gekürzt. Für den Rest rufen Sie bitte im Restaurant an.",
        "tr": "\nNot çok uzun olduğu için kısaltıldı. Kalanı için lütfen restoranı arayın.",
        "en": "\nThe note is too long and was shortened. Please call the restaurant about the rest.",
    },
    "owner_not_reached": {
        "de": "⚠️ Ihre Nachricht zu Bestellung #{id} hat das Restaurant nicht erreicht. "
              "Bitte rufen Sie direkt dort an.",
        "tr": "⚠️ #{id} numaralı siparişle ilgili mesajınız restorana ulaşmadı. "
              "Lütfen doğrudan restoranı arayın.",
        "en": "⚠️ Your message about order #{id} did not reach the restaurant. Please call them directly.",
    },
    "other_order_open": {
        "de": "\nIhre bereits gesendete Bestellung #{id} bleibt bestehen. Um auch sie zu stornieren, "
              "schreiben Sie noch einmal 'stornieren'.",
        "tr": "\nDaha önce gönderdiğiniz #{id} numaralı sipariş duruyor. Onu da iptal etmek için "
              "tekrar 'iptal' yazın.",
        "en": "\nYour order #{id}, already sent, still stands. To cancel it too, type 'cancel' again.",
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
