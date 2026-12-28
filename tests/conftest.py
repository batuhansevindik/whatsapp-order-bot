"""
Shared test setup. No real API keys are needed: the Anthropic client is
replaced with a fake, every Cloud API send is recorded instead of sent
(FakeGraph), messages are handled inside the webhook request (INBOX_MODE=sync),
and every test gets its own temporary SQLite database with one restaurant
("test", created from menu.json) behind the number RESTAURANT_NUMBER /
phone_number_id RESTAURANT_PNID.
"""

import itertools
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

# Point the app at a throwaway database *before* it is imported, so importing
# app.py never creates data/bot.db in the working tree.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "import.db")
for key in ("META_ACCESS_TOKEN", "META_APP_SECRET", "META_VERIFY_TOKEN", "ANTHROPIC_API_KEY"):
    os.environ[key] = ""
# Webhook tests post without a signature; tests/test_signature.py switches the
# check back on for its own cases. Messages are handled before the response.
os.environ["META_SIGNATURE_CHECK"] = "off"
os.environ["INBOX_MODE"] = "sync"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import db  # noqa: E402
import tenants  # noqa: E402
import whatsapp_cloud  # noqa: E402

MENU_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "menu.json")
with open(MENU_PATH, encoding="utf-8") as _fh:
    MENU_FILE = json.load(_fh)

RESTAURANT_NUMBER = "+14155238886"
RESTAURANT_PNID = "100001"
OWNER = "+4915112345678"
CUSTOMER = "+491701234567"
RID = 1  # id of the "test" restaurant every test starts with


def add_restaurant(slug="test", number=RESTAURANT_NUMBER, owner=OWNER, menu=None,
                   phone_number_id=RESTAURANT_PNID, **settings):
    """
    Create a restaurant like `admin.py add-restaurant` does. Returns its id.
    Cash only: most tests are about something else than cash or card, and a
    single method asks nothing. test_payment_delivery.py has the choice.
    """
    menu = menu or MENU_FILE
    hours = menu.get("working_hours") or {}
    fields = {"slug": slug, "name": menu.get("restaurant", slug), "owner_phone": owner,
              "owner_lang": "tr", "timezone": menu.get("timezone", "Europe/Berlin"),
              "currency": menu.get("currency", "EUR"), "min_order": menu.get("minimum_order", 0),
              "open_time": hours.get("open"), "close_time": hours.get("close"), "payment_methods": "cash"}
    fields.update(settings)
    restaurant_id = db.create_restaurant(**fields)
    db.add_sender(restaurant_id, number, phone_number_id)
    db.save_menu(restaurant_id, menu)
    return restaurant_id


def restaurant(phone_number_id=RESTAURANT_PNID):
    """The Restaurant object the webhook would resolve for this number (fresh from the DB)."""
    return tenants.for_phone_number_id(phone_number_id)


class FakeGraph:
    """Stands in for whatsapp_cloud.post; records every payload with its sending number."""

    def __init__(self):
        self.sent = []          # dicts: {"from": phone_number_id, "token", **payload}
        self.fail_when = lambda payload: False

    def post(self, phone_number_id, token, payload, version, http=None):
        if not (phone_number_id and token):
            return False
        if self.fail_when(payload):
            return False
        self.sent.append({"from": phone_number_id, "token": token, **payload})
        return f"wamid.OUT{len(self.sent)}"

    def to(self, phone):
        return [m for m in self.sent if m["to"] == whatsapp_cloud.wa_id(phone)]


def message_text(payload: dict) -> str:
    """Everything a customer would read in one sent message."""
    kind = payload.get("type")
    if kind == "text":
        return payload["text"]["body"]
    if kind == "document":
        return payload["document"].get("caption", "") + "\n[PDF " + payload["document"]["link"] + "]"
    if kind == "template":
        params = payload["template"]["components"][0]["parameters"]
        return "[template " + payload["template"]["name"] + "] " + " | ".join(p["text"] for p in params)
    if kind == "interactive":
        inter = payload["interactive"]
        lines = [inter["body"]["text"]]
        if inter["type"] == "list":
            lines.append("[" + inter["action"]["button"] + "]")
            for section in inter["action"]["sections"]:
                lines += [row["title"] for row in section["rows"]]
        else:
            lines += ["[" + b["reply"]["title"] + "]" for b in inter["action"]["buttons"]]
        return "\n".join(lines)
    return ""


def system_text(call: dict) -> str:
    """The system prompt of a recorded Claude call as one string."""
    system = call["system"]
    return system if isinstance(system, str) else "\n\n".join(b["text"] for b in system)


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
def graph(monkeypatch):
    """Every test records Cloud API sends instead of calling Meta."""
    fake = FakeGraph()
    monkeypatch.setattr(whatsapp_cloud, "post", fake.post)
    monkeypatch.setattr(app_module, "META_ACCESS_TOKEN", "platform-token")
    return fake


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


_wamids = itertools.count(1)
_last_timestamp = 0


def inbound(body="", sender=CUSTOMER, phone_number_id=RESTAURANT_PNID, reply_id="", wamid=None,
            timestamp=None, kind=None):
    """A Meta webhook payload with one customer message."""
    if timestamp is None:
        # Each message a second after the one before, like a person typing;
        # a "yes" in the same second as a summary would count as stale.
        global _last_timestamp
        _last_timestamp = timestamp = max(int(time.time()) + 1, _last_timestamp + 1)
    message = {"from": whatsapp_cloud.wa_id(sender), "id": wamid or f"wamid.T{next(_wamids)}",
               "timestamp": str(timestamp)}
    if reply_id:
        message["type"] = "interactive"
        message["interactive"] = {"type": "list_reply", "list_reply": {"id": reply_id, "title": body}}
    else:
        message["type"] = kind or "text"
        if message["type"] == "text":
            message["text"] = {"body": body}
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{
        "field": "messages",
        "value": {"messaging_product": "whatsapp",
                  "metadata": {"display_phone_number": "", "phone_number_id": phone_number_id},
                  "contacts": [{"profile": {"name": "Kunde"}, "wa_id": whatsapp_cloud.wa_id(sender)}],
                  "messages": [message]}}]}]}


def post_payload(client, payload, headers=None):
    return client.post("/webhook", data=json.dumps(payload), content_type="application/json",
                       headers=headers or {})


def send(client, body, sender=CUSTOMER, phone_number_id=RESTAURANT_PNID, reply_id="", wamid=None):
    """
    Post one customer message to the webhook and return what the bot sent
    back to that sender in this request, as plain text ('' = no answer).
    """
    graph = app_module.whatsapp_cloud.post.__self__
    before = len(graph.sent)
    resp = post_payload(client, inbound(body, sender, phone_number_id, reply_id, wamid))
    assert resp.status_code == 200
    new = [m for m in graph.sent[before:] if m["to"] == whatsapp_cloud.wa_id(sender)]
    return "\n\n".join(message_text(m) for m in new)
