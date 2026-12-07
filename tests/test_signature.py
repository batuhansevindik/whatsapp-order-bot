"""Tests for X-Twilio-Signature validation on /webhook."""
import os
import sys

import pytest
from twilio.request_validator import RequestValidator

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as bot  # noqa: E402

TOKEN = "test-auth-token"
PARAMS = {"Body": "", "From": "whatsapp:+491701234567",  # empty body -> no Claude call
          "To": "whatsapp:+14155238886"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(bot, "TWILIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(bot, "TWILIO_SIGNATURE_CHECK", True)
    monkeypatch.setattr(bot, "PUBLIC_WEBHOOK_URL", "")
    return bot.app.test_client()


def sign(url, params=PARAMS, token=TOKEN):
    return RequestValidator(token).compute_signature(url, params)


def test_valid_signature_accepted(client):
    sig = sign("http://localhost/webhook")
    r = client.post("/webhook", data=PARAMS, headers={"X-Twilio-Signature": sig})
    assert r.status_code == 200


def test_missing_signature_rejected(client):
    assert client.post("/webhook", data=PARAMS).status_code == 403


def test_wrong_token_rejected(client):
    sig = sign("http://localhost/webhook", token="other-token")
    r = client.post("/webhook", data=PARAMS, headers={"X-Twilio-Signature": sig})
    assert r.status_code == 403


def test_tampered_params_rejected(client):
    sig = sign("http://localhost/webhook")
    tampered = dict(PARAMS, From="whatsapp:+10000000000")
    r = client.post("/webhook", data=tampered, headers={"X-Twilio-Signature": sig})
    assert r.status_code == 403


def test_forwarded_proto_https(client):
    sig = sign("https://localhost/webhook")
    r = client.post("/webhook", data=PARAMS, headers={
        "X-Twilio-Signature": sig, "X-Forwarded-Proto": "https"})
    assert r.status_code == 200


def test_public_webhook_url(client, monkeypatch):
    url = "https://bot.example.com/webhook"
    monkeypatch.setattr(bot, "PUBLIC_WEBHOOK_URL", url)
    r = client.post("/webhook", data=PARAMS, headers={"X-Twilio-Signature": sign(url)})
    assert r.status_code == 200


def test_missing_auth_token_fails_closed(client, monkeypatch):
    monkeypatch.setattr(bot, "TWILIO_AUTH_TOKEN", None)
    sig = sign("http://localhost/webhook")
    r = client.post("/webhook", data=PARAMS, headers={"X-Twilio-Signature": sig})
    assert r.status_code == 403


def test_check_disabled_allows_unsigned(client, monkeypatch):
    monkeypatch.setattr(bot, "TWILIO_SIGNATURE_CHECK", False)
    assert client.post("/webhook", data=PARAMS).status_code == 200
