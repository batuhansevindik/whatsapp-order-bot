"""
Shared test setup. No real API keys are needed: the Anthropic client is
replaced with a fake, Twilio notifications are skipped (no credentials),
and every test gets its own temporary SQLite database.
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
for key in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_WHATSAPP_NUMBER",
            "OWNER_WHATSAPP_NUMBER", "ANTHROPIC_API_KEY"):
    os.environ[key] = ""

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import db  # noqa: E402


class FakeAnthropic:
    """Returns queued JSON answers in order and records every request."""

    def __init__(self):
        self.replies = []
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def queue(self, **order):
        self.replies.append(json.dumps(order, ensure_ascii=False))

    def _create(self, **kwargs):
        # Copy the list: the app keeps mutating its own history afterwards.
        self.calls.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        text = self.replies.pop(0)
        return SimpleNamespace(content=[SimpleNamespace(text=text)])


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
