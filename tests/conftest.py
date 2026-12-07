"""
Shared test setup. No real API keys are needed: the Anthropic client is
replaced with a fake, Twilio notifications are skipped (no credentials),
and every test gets its own temporary SQLite database with one restaurant
("test", created from menu.json) behind the number RESTAURANT_NUMBER.
"""

import json
import os
import sys
import tempfile
from types import SimpleNamespace

import pytest

# Point the app at a throwaway database *before* it is imported, so importing
# app.py never creates data/bot.db in the working tree.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "import.db")
for key in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
    os.environ[key] = ""
# Webhook tests post without a Twilio signature; tests/test_signature.py
# switches the check back on for its own cases.
os.environ["TWILIO_SIGNATURE_CHECK"] = "off"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import db  # noqa: E402
import tenants  # noqa: E402

MENU_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "menu.json")
with open(MENU_PATH, encoding="utf-8") as _fh:
    MENU_FILE = json.load(_fh)

RESTAURANT_NUMBER = "whatsapp:+14155238886"
OWNER = "whatsapp:+4915112345678"
CUSTOMER = "whatsapp:+491701234567"
RID = 1  # id of the "test" restaurant every test starts with


def add_restaurant(slug="test", number=RESTAURANT_NUMBER, owner=OWNER, menu=None, **settings):
    """Create a restaurant like `admin.py add-restaurant` does. Returns its id."""
    menu = menu or MENU_FILE
    hours = menu.get("working_hours") or {}
    fields = {"slug": slug, "name": menu.get("restaurant", slug), "owner_phone": owner,
              "owner_lang": "tr", "timezone": menu.get("timezone", "Europe/Berlin"),
              "currency": menu.get("currency", "EUR"), "min_order": menu.get("minimum_order", 0),
              "open_time": hours.get("open"), "close_time": hours.get("close")}
    fields.update(settings)
    restaurant_id = db.create_restaurant(**fields)
    db.add_sender(restaurant_id, number)
    db.save_menu(restaurant_id, menu)
    return restaurant_id


def restaurant(number=RESTAURANT_NUMBER):
    """The Restaurant object the webhook would resolve for this number (fresh from the DB)."""
    return tenants.for_sender(number)


class FakeAnthropic:
    """
    Returns queued interpret_message tool calls in order and records every request.
    queue(**fields) fills in the extraction defaults, so a test only names what matters.
    """

    DEFAULTS = {"add_items": [], "remove_items": [], "answer": "none", "wants_checkout": False,
                "wants_menu": False, "off_topic": False, "language": "de"}

    def __init__(self):
        self.replies = []
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def queue(self, **fields):
        self.replies.append({**self.DEFAULTS, **fields})

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        data = self.replies.pop(0)
        if isinstance(data, Exception):
            raise data
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=data)],
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20))


@pytest.fixture(autouse=True)
def fresh_db(tmp_path):
    db.init_db(str(tmp_path / "test.db"))
    add_restaurant()
    yield


@pytest.fixture
def fake_claude(monkeypatch):
    fake = FakeAnthropic()
    monkeypatch.setattr(app_module, "anthropic_client", fake)
    return fake


@pytest.fixture
def open_now(monkeypatch):
    monkeypatch.setattr(app_module, "is_within_working_hours", lambda restaurant, now=None: True)


@pytest.fixture
def client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def send(client, body, sender=CUSTOMER, to=RESTAURANT_NUMBER, **extra):
    """POST a WhatsApp message to the webhook and return the reply text."""
    resp = client.post("/webhook", data={"Body": body, "From": sender, "To": to, **extra})
    assert resp.status_code == 200
    return resp.get_data(as_text=True)
