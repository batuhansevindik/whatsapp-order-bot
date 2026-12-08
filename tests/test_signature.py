"""Webhook security: X-Hub-Signature-256 on POST, verify token on GET, payload parsing."""
import json
import time

import pytest

import app as bot
import whatsapp_cloud
from conftest import CUSTOMER, RESTAURANT_PNID, inbound, send

SECRET = "test-app-secret"


@pytest.fixture
def signed_client(monkeypatch):
    monkeypatch.setattr(bot, "META_APP_SECRET", SECRET)
    monkeypatch.setattr(bot, "META_SIGNATURE_CHECK", True)
    return bot.app.test_client()


def post(client, raw: bytes, signature=None):
    headers = {"X-Hub-Signature-256": signature} if signature is not None else {}
    return client.post("/webhook", data=raw, content_type="application/json", headers=headers)


def body(text=""):  # empty text -> no Claude call
    return json.dumps(inbound(text)).encode()


def test_valid_signature_accepted(signed_client, graph):
    raw = body()
    assert post(signed_client, raw, whatsapp_cloud.sign(raw, SECRET)).status_code == 200
    assert graph.to(CUSTOMER)  # the message was handled


def test_missing_signature_rejected(signed_client):
    assert post(signed_client, body()).status_code == 403


def test_wrong_secret_rejected(signed_client):
    raw = body()
    assert post(signed_client, raw, whatsapp_cloud.sign(raw, "other-secret")).status_code == 403


def test_tampered_body_rejected(signed_client, graph):
    raw = body()
    signature = whatsapp_cloud.sign(raw, SECRET)
    tampered = raw.replace(b"491701234567", b"491709999999")
    assert post(signed_client, tampered, signature).status_code == 403
    assert graph.sent == []


def test_missing_app_secret_fails_closed(signed_client, monkeypatch):
    monkeypatch.setattr(bot, "META_APP_SECRET", "")
    raw = body()
    assert post(signed_client, raw, whatsapp_cloud.sign(raw, "")).status_code == 403


def test_check_disabled_allows_unsigned(client):
    assert post(client, body()).status_code == 200


# --- GET subscription check ---------------------------------------------------------

def test_verify_token_echoes_challenge(client, monkeypatch):
    monkeypatch.setattr(bot, "META_VERIFY_TOKEN", "verify-me")
    r = client.get("/webhook?hub.mode=subscribe&hub.verify_token=verify-me&hub.challenge=12345")
    assert r.status_code == 200 and r.get_data(as_text=True) == "12345"


def test_wrong_or_unset_verify_token_rejected(client, monkeypatch):
    monkeypatch.setattr(bot, "META_VERIFY_TOKEN", "verify-me")
    assert client.get("/webhook?hub.mode=subscribe&hub.verify_token=no&hub.challenge=1").status_code == 403
    monkeypatch.setattr(bot, "META_VERIFY_TOKEN", "")
    assert client.get("/webhook?hub.mode=subscribe&hub.verify_token=&hub.challenge=1").status_code == 403


# --- what Meta sends ----------------------------------------------------------------

def test_status_updates_are_ignored(client, graph):
    payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": RESTAURANT_PNID},
        "statuses": [{"id": "wamid.X", "status": "delivered", "recipient_id": "491701234567"}]}}]}]}
    assert client.post("/webhook", json=payload).status_code == 200
    assert graph.sent == []


def test_unknown_number_gets_200_and_no_answer(client, graph):
    """Meta retries anything but 200 for days, so unknown numbers are acknowledged and dropped."""
    assert client.post("/webhook", json=inbound("Hallo", phone_number_id="999")).status_code == 200
    assert graph.sent == []


def test_invalid_json_is_rejected(client):
    assert client.post("/webhook", data=b"not json", content_type="application/json").status_code == 400


def test_old_messages_are_not_answered(client, graph):
    payload = inbound("", timestamp=int(time.time()) - 2 * 24 * 3600)
    assert client.post("/webhook", json=payload).status_code == 200
    assert graph.sent == []


def test_retried_message_is_handled_once(client, graph):
    send(client, "", wamid="wamid.SAME")
    assert send(client, "", wamid="wamid.SAME") == ""
    assert len(graph.to(CUSTOMER)) == 1


def test_parse_interactive_and_template_button_replies():
    now = time.time()
    base = {"from": "491701234567", "timestamp": str(int(now))}
    payload = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "1"},
        "messages": [
            {**base, "id": "a", "type": "interactive",
             "interactive": {"type": "button_reply", "button_reply": {"id": "acc:1", "title": "OK"}}},
            {**base, "id": "b", "type": "button", "button": {"payload": "p", "text": "Kabul"}},
            {**base, "id": "c", "type": "image", "image": {"id": "m"}},
        ]}}]}]}
    a, b, c = whatsapp_cloud.parse_messages(payload, now=now)
    assert (a["reply_id"], a["text"], a["from"]) == ("acc:1", "OK", "+491701234567")
    assert (b["reply_id"], b["text"]) == ("p", "Kabul")
    assert (c["type"], c["text"], c["reply_id"]) == ("image", "", "")


def test_parse_ignores_other_objects_and_malformed_parts():
    assert whatsapp_cloud.parse_messages({"object": "page"}) == []
    assert whatsapp_cloud.parse_messages({"object": "whatsapp_business_account",
                                          "entry": [{"changes": [{"value": {}}]}]}) == []
    broken = {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "1"}, "messages": [{"type": "text"}]}}]}]}
    assert whatsapp_cloud.parse_messages(broken) == []
