"""
Meta WhatsApp Cloud API: webhook parsing, signature check and outgoing messages.

No Flask, no database: app.py passes in what it needs. Sending is a POST to
https://graph.facebook.com/<version>/<phone_number_id>/messages with a bearer
token (a System User token of the Meta business that holds the numbers).

Limits that Meta enforces and that this module applies before sending, so a
long menu name never makes a message fail:

- list message: body 1024 chars, button 20, at most 10 rows over all sections,
  row title 24, row description 72, row id 200, section title 24
- reply buttons: at most 3, title 20, id 256
- text: 4096 chars
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from typing import Optional

logger = logging.getLogger("whatsapp-bot")

GRAPH_URL = "https://graph.facebook.com"

TEXT_MAX = 4096
BODY_MAX = 1024
BUTTON_MAX = 20
ROW_TITLE_MAX = 24
ROW_DESCRIPTION_MAX = 72
ROW_ID_MAX = 200
MAX_ROWS = 10
MAX_BUTTONS = 3
BUTTON_TITLE_MAX = 20
CAPTION_MAX = 1024

# A message older than this is not answered (a replayed or very late webhook).
MAX_MESSAGE_AGE_SECONDS = 24 * 3600


def cut(value, limit: int) -> str:
    value = " ".join(str(value or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def cut_text(value, limit: int) -> str:
    """Like cut() but keeps line breaks (message bodies)."""
    value = str(value or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def split_text(value, limit: int = TEXT_MAX) -> list:
    """A long text as several messages: cut between lines, or between words of a very long line."""
    rest, chunks = str(value or "").strip(), []
    while len(rest) > limit:
        at = max(rest.rfind("\n", 1, limit + 1), 0) or max(rest.rfind(" ", 1, limit + 1), 0) or limit
        chunks.append(rest[:at].rstrip())
        rest = rest[at:].lstrip()
    return chunks + [rest] if rest else chunks


def wa_id(phone: str) -> str:
    """'+49 170 123' -> '49170123': the recipient format of the Cloud API."""
    return re.sub(r"\D", "", phone or "")


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------

def valid_signature(raw_body: bytes, header: str, app_secret: str) -> bool:
    """
    X-Hub-Signature-256 is "sha256=" + HMAC-SHA256(raw request body, app secret).
    Must be checked on the raw bytes, before any JSON parsing. Fails closed.
    """
    if not (app_secret and header and header.startswith("sha256=")):
        return False
    expected = hmac.new(app_secret.encode(), raw_body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):].strip())


def sign(raw_body: bytes, app_secret: str) -> str:
    """The header value Meta would send (used by tests and local tools)."""
    return "sha256=" + hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()


def parse_messages(payload: dict, now: Optional[float] = None) -> list:
    """
    Incoming customer messages from one webhook POST, oldest first. One POST
    can hold several entries and changes, even for different phone numbers,
    so every message carries its own phone_number_id. Status updates
    (sent/delivered/read) and malformed parts are skipped.

    Each message: {"phone_number_id", "id" (wamid), "from" (+E.164),
    "timestamp" (int), "type", "text", "reply_id"}. For a tap on a list row,
    reply button or template quick-reply button, "reply_id" is its id/payload
    and "text" its title.
    """
    now = time.time() if now is None else now
    found = []
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return found
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            value = (change or {}).get("value") or {}
            phone_number_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
            if not phone_number_id:
                continue
            for message in value.get("messages") or []:
                parsed = _parse_message(message, phone_number_id)
                if parsed is None:
                    continue
                if now - parsed["timestamp"] > MAX_MESSAGE_AGE_SECONDS:
                    logger.info("Ignoring a message older than %s s.", MAX_MESSAGE_AGE_SECONDS)
                    continue
                found.append(parsed)
    found.sort(key=lambda m: m["timestamp"])
    return found


def parse_failed_statuses(payload: dict) -> list:
    """
    "failed" delivery statuses from one webhook POST: {"phone_number_id", "id"
    (the wamid we sent), "to" (+E.164), "code"}. Other statuses (sent,
    delivered, read) are ignored.
    """
    found = []
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return found
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            value = (change or {}).get("value") or {}
            phone_number_id = str((value.get("metadata") or {}).get("phone_number_id") or "")
            for status in value.get("statuses") or []:
                if not phone_number_id or (status or {}).get("status") != "failed" or not status.get("id"):
                    continue
                errors = status.get("errors") or [{}]
                found.append({"phone_number_id": phone_number_id, "id": str(status["id"]),
                              "to": "+" + wa_id(status.get("recipient_id") or ""),
                              "code": (errors[0] or {}).get("code")})
    return found


def _parse_message(message: dict, phone_number_id: str) -> Optional[dict]:
    try:
        wamid = str(message["id"])
        sender = "+" + wa_id(message["from"])
        timestamp = int(message.get("timestamp") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    if not wamid or sender == "+":
        return None
    kind = message.get("type") or ""
    text, reply_id = "", ""
    if kind == "text":
        text = (message.get("text") or {}).get("body") or ""
    elif kind == "interactive":
        interactive = message.get("interactive") or {}
        reply = interactive.get("list_reply") or interactive.get("button_reply") or {}
        reply_id, text = reply.get("id") or "", reply.get("title") or ""
    elif kind == "button":  # quick-reply button of a template
        button = message.get("button") or {}
        reply_id, text = button.get("payload") or "", button.get("text") or ""
    # Other types (image, audio, location, sticker...) arrive with empty text
    # and get the "please type your order" answer.
    return {"phone_number_id": phone_number_id, "id": wamid, "from": sender,
            "timestamp": timestamp, "type": kind, "text": text, "reply_id": reply_id}


# ---------------------------------------------------------------------------
# Outgoing payloads
# ---------------------------------------------------------------------------

def _base(to: str) -> dict:
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": wa_id(to)}


def text_payload(to: str, body: str) -> dict:
    body = cut_text(body, TEXT_MAX)
    return {**_base(to), "type": "text", "text": {"body": body, "preview_url": "https://" in body}}


def document_payload(to: str, link: str, caption: str = "", filename: str = "menu.pdf") -> dict:
    document = {"link": link, "filename": filename}
    if caption:
        document["caption"] = cut_text(caption, CAPTION_MAX)
    return {**_base(to), "type": "document", "document": document}


def list_payload(to: str, spec: dict) -> dict:
    """
    spec: {"body", "button", "sections": [{"title", "rows": [{"id", "title", "description"}]}]}
    or the older {"body", "button", "items": [{"id", "item", "description"}]} (one section).
    Rows beyond MAX_ROWS in total are dropped (the caller paginates).
    """
    sections = spec.get("sections")
    if sections is None:
        sections = [{"title": "", "rows": [{"id": r["id"], "title": r["item"],
                                            "description": r.get("description", "")}
                                           for r in spec.get("items") or []]}]
    out, left = [], MAX_ROWS
    for section in sections:
        rows = []
        for row in section.get("rows") or []:
            if left == 0:
                break
            item = {"id": cut(row["id"], ROW_ID_MAX), "title": cut(row["title"], ROW_TITLE_MAX)}
            if row.get("description"):
                item["description"] = cut(row["description"], ROW_DESCRIPTION_MAX)
            rows.append(item)
            left -= 1
        if rows:
            entry = {"rows": rows}
            if section.get("title") or len(sections) > 1:
                entry["title"] = cut(section.get("title") or "-", ROW_TITLE_MAX)
            out.append(entry)
    return {**_base(to), "type": "interactive", "interactive": {
        "type": "list",
        "body": {"text": cut_text(spec["body"], BODY_MAX)},
        "action": {"button": cut(spec["button"], BUTTON_MAX), "sections": out},
    }}


def buttons_payload(to: str, body: str, buttons: list) -> dict:
    """buttons: [{"id", "title"}], at most 3 are sent."""
    return {**_base(to), "type": "interactive", "interactive": {
        "type": "button",
        "body": {"text": cut_text(body, BODY_MAX)},
        "action": {"buttons": [
            {"type": "reply", "reply": {"id": cut(b["id"], 256), "title": cut(b["title"], BUTTON_TITLE_MAX)}}
            for b in buttons[:MAX_BUTTONS]
        ]},
    }}


def template_payload(to: str, name: str, lang: str, body_params: list) -> dict:
    """An approved template with positional body variables {{1}}..{{n}}."""
    return {**_base(to), "type": "template", "template": {
        "name": name,
        "language": {"code": lang},
        "components": [{"type": "body", "parameters": [
            {"type": "text", "text": str(p)} for p in body_params]}],
    }}


def post(phone_number_id: str, token: str, payload: dict, version: str, http=None) -> Optional[str]:
    """
    Send one message. Returns Meta's message id (wamid) on success, None on
    failure; errors are logged without personal data. Success means Meta
    accepted the message, not that it was delivered: a later delivery failure
    arrives as a "failed" status webhook (see parse_failed_statuses).
    """
    if not (phone_number_id and token):
        logger.warning("Cloud API phone_number_id or token missing; message skipped.")
        return None
    if http is None:
        import requests as http
    try:
        resp = http.post(f"{GRAPH_URL}/{version}/{phone_number_id}/messages", json=payload,
                         headers={"Authorization": f"Bearer {token}"}, timeout=10)
    except Exception as exc:  # network failure must not break the flow
        logger.error("Cloud API send failed: %s", type(exc).__name__)
        return None
    if resp.status_code >= 300:
        # Meta's error body can echo the recipient number: log only code/type.
        try:
            error = (resp.json() or {}).get("error") or {}
        except ValueError:
            error = {}
        logger.error("Cloud API refused a %s message: status=%s code=%s subcode=%s", payload.get("type"),
                     resp.status_code, error.get("code"), error.get("error_subcode"))
        return None
    try:
        return str(((resp.json() or {}).get("messages") or [{}])[0].get("id") or "sent")
    except (ValueError, AttributeError, IndexError):
        return "sent"
