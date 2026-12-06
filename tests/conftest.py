"""
Shared test setup. No real API keys are needed: the Anthropic client is
replaced with a fake, Twilio notifications are skipped (no credentials),
and every test gets its own temporary SQLite database.
"""

import os
import sys
import tempfile
from types import SimpleNamespace

import pytest

# Point the app at a throwaway database *before* it is imported, so importing
# app.py never creates data/bot.db in the working tree.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "import.db")
for key in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_WHATSAPP_NUMBER",
            "OWNER_WHATSAPP_NUMBER", "ANTHROPIC_API_KEY"):
    os.environ[key] = ""
# Webhook tests post without a Twilio signature; tests/test_signature.py
# switches the check back on for its own cases.
os.environ["TWILIO_SIGNATURE_CHECK"] = "off"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import db  # noqa: E402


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
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input=data)])


@pytest.fixture(autouse=True)
def fresh_db(tmp_path):
    db.init_db(str(tmp_path / "test.db"))
    yield


@pytest.fixture
def fake_claude(monkeypatch):
    fake = FakeAnthropic()
    monkeypatch.setattr(app_module, "anthropic_client", fake)
    return fake


@pytest.fixture
def open_now(monkeypatch):
    monkeypatch.setattr(app_module, "is_within_working_hours", lambda now=None: True)


@pytest.fixture
def client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def send(client, body, sender="whatsapp:+491701234567"):
    """POST a WhatsApp message to the webhook and return the reply text."""
    resp = client.post("/webhook", data={"Body": body, "From": sender})
    assert resp.status_code == 200
    return resp.get_data(as_text=True)
