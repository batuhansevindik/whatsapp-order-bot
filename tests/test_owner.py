"""Opening hours in Europe/Berlin, EUR formatting, owner template notification,
and owner accept/reject replies."""

import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import app
import db
import order_flow
import owner_commands
from conftest import send

OWNER = "whatsapp:+4915112345678"
CUSTOMER = "whatsapp:+491701234567"


class FakeTwilio:
    """Stands in for twilio.rest.Client; records every messages.create call."""

    sent = []
    fail_when = staticmethod(lambda kwargs: False)

    def __init__(self, sid, token):
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        if FakeTwilio.fail_when(kwargs):
            raise RuntimeError("Twilio error 63016: outside the 24h window")
        FakeTwilio.sent.append(kwargs)
        return SimpleNamespace(sid="SM123")


@pytest.fixture
def twilio(monkeypatch):
    FakeTwilio.sent = []
    FakeTwilio.fail_when = staticmethod(lambda kwargs: False)
    monkeypatch.setattr(app, "TwilioClient", FakeTwilio)
    monkeypatch.setattr(app, "TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setattr(app, "TWILIO_AUTH_TOKEN", "token")
    monkeypatch.setattr(app, "TWILIO_WHATSAPP_NUMBER", "whatsapp:+14155238886")
    monkeypatch.setattr(app, "OWNER_WHATSAPP_NUMBER", OWNER)
    monkeypatch.setattr(app, "OWNER_LANG", "tr")
    monkeypatch.setattr(app, "OWNER_ORDER_TEMPLATE_SID", "")
    return FakeTwilio


def make_order(lang="de", phone=CUSTOMER):
    return db.save_order(
        phone=phone,
        items=[{"menu_item_id": 7, "name": "Döner (Rindfleisch)", "quantity": 2, "unit_price": 7.5}],
        delivery_address="Hauptstr. 1\nBochum", customer_note="ohne Zwiebeln",
        total=15.0, currency="EUR", customer_lang=lang,
    )


ORDER = {"items": [{"id": 7, "name": "Döner (Rindfleisch)", "quantity": 2}],
         "delivery_address": "Hauptstr. 1\nBochum", "customer_note": "", "total": 15.0}


# --- opening hours in the restaurant's time zone ------------------------------

def test_hours_use_berlin_time_not_server_time():
    # Winter: Berlin = UTC+1. Menu hours are 09:00-23:00 Berlin time.
    assert app.is_within_working_hours(datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc))  # 22:30
    assert not app.is_within_working_hours(datetime(2026, 12, 7, 22, 30, tzinfo=timezone.utc))  # 23:30
    assert not app.is_within_working_hours(datetime(2026, 12, 7, 7, 30, tzinfo=timezone.utc))  # 08:30
    # Summer: Berlin = UTC+2. 07:30 UTC is already 09:30 in Berlin.
    assert app.is_within_working_hours(datetime(2026, 7, 7, 7, 30, tzinfo=timezone.utc))


def test_hours_boundaries_and_naive_local_time():
    assert app.is_within_working_hours(datetime(2026, 12, 7, 9, 0))  # opening minute counts
    assert not app.is_within_working_hours(datetime(2026, 12, 7, 23, 0))  # closed at close time


def test_hours_crossing_midnight(monkeypatch):
    monkeypatch.setitem(app.MENU, "working_hours", {"open": "17:00", "close": "02:00"})
    assert app.is_within_working_hours(datetime(2026, 12, 7, 23, 30))
    assert app.is_within_working_hours(datetime(2026, 12, 8, 1, 30))
    assert not app.is_within_working_hours(datetime(2026, 12, 8, 2, 30))
    assert not app.is_within_working_hours(datetime(2026, 12, 8, 12, 0))


# --- EUR ------------------------------------------------------------------------

def test_money_format_per_language():
    menu = {"currency": "EUR"}
    assert order_flow.money(menu, 7.5, "de") == "7,50 €"
    assert order_flow.money(menu, 7.5, "tr") == "7,50 €"
    assert order_flow.money(menu, 7.5, "en") == "€7.50"
    assert order_flow.money({"currency": "CHF"}, 7.5, "de") == "7.50 CHF"


def test_menu_is_in_euro():
    assert app.MENU["currency"] == "EUR"
    assert app.CURRENCY == "EUR"


# --- owner notification ---------------------------------------------------------

def test_notify_without_template_sends_free_form(twilio):
    assert app.notify_owner(12, CUSTOMER, ORDER, 15.0, "de")
    (msg,) = twilio.sent
    assert msg["to"] == OWNER and "content_sid" not in msg
    assert "#12" in msg["body"] and "15,00 €" in msg["body"] and "kabul" in msg["body"]


def test_notify_uses_template_when_configured(twilio, monkeypatch):
    monkeypatch.setattr(app, "OWNER_ORDER_TEMPLATE_SID", "HX123")
    assert app.notify_owner(12, CUSTOMER, ORDER, 15.0, "de")
    (msg,) = twilio.sent
    assert msg["content_sid"] == "HX123" and "body" not in msg
    variables = app.json.loads(msg["content_variables"])
    assert variables == {"1": "12", "2": "2x Döner (Rindfleisch)", "3": "15,00 €",
                         "4": "Hauptstr. 1 Bochum", "5": "-", "6": "+491701234567"}


def test_notify_falls_back_to_free_form_when_template_fails(twilio, monkeypatch):
    monkeypatch.setattr(app, "OWNER_ORDER_TEMPLATE_SID", "HX123")
    twilio.fail_when = staticmethod(lambda kwargs: "content_sid" in kwargs)
    assert app.notify_owner(12, CUSTOMER, ORDER, 15.0, "de")
    (msg,) = twilio.sent
    assert "body" in msg


def test_notify_reports_total_failure(twilio):
    twilio.fail_when = staticmethod(lambda kwargs: True)
    assert not app.notify_owner(12, CUSTOMER, ORDER, 15.0, "de")


def test_template_value_is_whatsapp_safe():
    assert app.template_value("a\n\tb     c") == "a b c"
    assert app.template_value("") == "-"
    assert len(app.template_value("x" * 500)) == 300


# --- parsing owner commands ------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("kabul 12 30", ("accept", 12, 30)),
    ("Kabul #12 30 dk", ("accept", 12, 30)),
    ("annehmen 12 45 Minuten", ("accept", 12, 45)),
    ("accept 3", ("accept", 3, None)),
    ("ok", ("accept", None, None)),
    ("red 12", ("reject", 12, None)),
    ("Reddet 7", ("reject", 7, None)),
    ("ablehnen", ("reject", None, None)),
])
def test_parse_commands(text, expected):
    cmd = owner_commands.parse(text)
    assert (cmd["action"], cmd["order_id"], cmd["eta"]) == expected


def test_parse_rejects_non_commands_and_bad_eta():
    assert owner_commands.parse("merhaba") is None
    assert owner_commands.parse("kabul edildi mi?") is None
    assert owner_commands.parse("redbull 2") is None
    assert owner_commands.parse("kabul 12 999")["eta"] == "invalid"


# --- owner replies through the webhook -------------------------------------------

def test_owner_accepts_with_eta(client, twilio):
    order_id = make_order(lang="de")
    answer = send(client, f"kabul {order_id} 30", sender=OWNER)
    assert f"#{order_id} onaylandı (30 dk)" in answer

    order = db.get_order(order_id)
    assert order["status"] == "accepted" and order["eta_minutes"] == 30
    assert order["status_updated_at"]
    (msg,) = twilio.sent
    assert msg["to"] == CUSTOMER and "30 Minuten" in msg["body"] and f"#{order_id}" in msg["body"]


def test_owner_rejects(client, twilio):
    order_id = make_order(lang="tr")
    answer = send(client, f"red {order_id}", sender=OWNER)
    assert "reddedildi" in answer
    assert db.get_order(order_id)["status"] == "rejected"
    (msg,) = twilio.sent
    assert "kabul edemiyor" in msg["body"]


def test_second_decision_does_not_notify_customer_again(client, twilio):
    order_id = make_order()
    send(client, f"kabul {order_id} 20", sender=OWNER)
    answer = send(client, f"red {order_id}", sender=OWNER)
    assert "zaten onaylanmış" in answer
    assert db.get_order(order_id)["status"] == "accepted"
    assert len(twilio.sent) == 1


def test_owner_without_number_uses_only_pending_order(client, twilio):
    order_id = make_order()
    assert f"#{order_id} onaylandı" in send(client, "kabul", sender=OWNER)


def test_owner_without_number_and_several_pending(client, twilio):
    first, second = make_order(), make_order()
    answer = send(client, "kabul", sender=OWNER)
    assert f"#{first}, #{second}" in answer
    assert db.pending_order_ids() == [first, second]
    assert twilio.sent == []


def test_owner_edge_cases(client, twilio):
    assert "Bekleyen sipariş yok" in send(client, "kabul", sender=OWNER)
    assert "bulunamadı" in send(client, "kabul 999 30", sender=OWNER)
    assert "Komutlar" in send(client, "merhaba", sender=OWNER)
    order_id = make_order()
    assert "1 ile 240" in send(client, f"kabul {order_id} 0", sender=OWNER)
    assert db.get_order(order_id)["status"] == "new"


def test_owner_is_told_when_customer_message_fails(client, twilio):
    order_id = make_order()
    twilio.fail_when = staticmethod(lambda kwargs: True)
    answer = send(client, f"kabul {order_id} 30", sender=OWNER)
    assert "lütfen arayın: +491701234567" in answer
    assert db.get_order(order_id)["status"] == "accepted"


def test_owner_messages_never_reach_order_flow(client, twilio, fake_claude, monkeypatch):
    # Even when closed: the owner can still answer late orders.
    monkeypatch.setattr(app, "is_within_working_hours", lambda now=None: False)
    send(client, "2 Döner", sender="whatsapp:+49 151 12345678")
    assert fake_claude.calls == []


def test_confirmed_order_notifies_owner_with_order_number(client, twilio, fake_claude, open_now):
    from test_app import place_order
    place_order(client, fake_claude)
    fake_claude.queue(answer="yes")
    send(client, "ja")
    order_id = db.pending_order_ids()[0]
    (msg,) = twilio.sent
    assert msg["to"] == OWNER and f"#{order_id}" in msg["body"]


# --- database migration -----------------------------------------------------------

def test_old_database_gets_new_columns(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        phone TEXT NOT NULL, delivery_address TEXT NOT NULL DEFAULT '', customer_note TEXT NOT NULL DEFAULT '',
        total REAL NOT NULL, currency TEXT NOT NULL, customer_lang TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'new')""")
    conn.commit()
    conn.close()
    db.init_db(path)
    order_id = make_order()
    assert db.set_order_status(order_id, "accepted", 25)
    assert db.get_order(order_id)["eta_minutes"] == 25
    # campaign columns (added later) exist too
    assert db.get_order(order_id)["discounts"] == []
    assert db.get_order(order_id)["discount_total"] == 0
