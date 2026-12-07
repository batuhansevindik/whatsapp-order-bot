"""
Multi-tenant isolation: restaurant A must never see, change or receive
anything of restaurant B. Plus routing by the Twilio `To` number, per-
restaurant signature tokens, order numbers, menu versions, usage logging,
the legacy-database migration and the admin CLI.
"""

import copy
import inspect
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest
from twilio.request_validator import RequestValidator

import admin
import app
import db
from conftest import (CUSTOMER, MENU_FILE, OWNER, RESTAURANT_NUMBER, RID, add_restaurant,
                      restaurant, send)
from test_app import place_order
from test_owner import FakeTwilio

B_NUMBER = "whatsapp:+4930123456"
B_OWNER = "whatsapp:+4915199999999"


def b_menu():
    menu = copy.deepcopy(MENU_FILE)
    menu["restaurant"] = "Pizza B"
    menu["items"][1]["price"] = 99.0  # Tavuk Şiş costs differently at B
    return menu


@pytest.fixture
def b():
    """A second restaurant with its own number, owner, menu and settings."""
    return add_restaurant(slug="pizza-b", number=B_NUMBER, owner=B_OWNER, menu=b_menu(),
                          owner_lang="de")


@pytest.fixture
def twilio(monkeypatch):
    FakeTwilio.sent = []
    FakeTwilio.fail_when = staticmethod(lambda kwargs: False)
    monkeypatch.setattr(app, "TwilioClient", FakeTwilio)
    monkeypatch.setattr(app, "TWILIO_ACCOUNT_SID", "AC123")
    monkeypatch.setattr(app, "TWILIO_AUTH_TOKEN", "token")
    return FakeTwilio


def order(restaurant_id, phone=CUSTOMER, total=15.0):
    return db.save_order(restaurant_id, phone=phone,
                         items=[{"menu_item_id": 7, "name": "Döner", "quantity": 2, "unit_price": 7.5}],
                         delivery_address="Hauptstr. 1", customer_note="", total=total,
                         currency="EUR", customer_lang="de")


# --- the data layer -------------------------------------------------------------

TENANT_FUNCTIONS = [
    "get_history", "save_history", "clear_history", "get_flow_state", "save_flow_state",
    "save_order", "get_order", "set_order_status", "pending_order_nos", "get_content_sid",
    "save_content_sid", "log_usage", "usage_summary", "save_menu", "get_active_menu",
    "import_legacy_orders",
]


@pytest.mark.parametrize("name", TENANT_FUNCTIONS)
def test_every_tenant_function_requires_restaurant_id(name):
    params = list(inspect.signature(getattr(db, name)).parameters.values())
    assert params[0].name == "restaurant_id"
    assert params[0].default is inspect.Parameter.empty


def test_same_customer_has_separate_conversations(b):
    db.save_flow_state(RID, CUSTOMER, {"stage": "ADDRESS"})
    db.save_history(RID, CUSTOMER, [{"role": "user", "content": "A"}])
    assert db.get_flow_state(b, CUSTOMER) is None
    assert db.get_history(b, CUSTOMER) == []
    db.clear_history(b, CUSTOMER)
    assert db.get_flow_state(RID, CUSTOMER) == {"stage": "ADDRESS"}


def test_order_numbers_are_per_restaurant(b):
    assert [order(RID), order(RID), order(b)] == [1, 2, 1]
    assert db.get_order(b, 2) is None
    assert db.get_order(RID, 2)["restaurant_id"] == RID
    assert db.pending_order_nos(b) == [1] and db.pending_order_nos(RID) == [1, 2]


def test_status_change_only_hits_own_restaurant(b):
    order(RID)
    order(b)
    assert db.set_order_status(b, 1, db.ORDER_REJECTED)
    assert db.get_order(RID, 1)["status"] == "new"
    assert not db.set_order_status(b, 2, db.ORDER_ACCEPTED)  # B has no #2


def test_concurrent_orders_never_share_a_number():
    numbers, errors = [], []

    def worker():
        try:
            for _ in range(10):
                numbers.append(order(RID))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(numbers) == list(range(1, 51))


def test_content_sid_cache_is_per_restaurant(b):
    db.save_content_sid(RID, "hash", "HXA")
    assert db.get_content_sid(b, "hash") is None


def test_sender_belongs_to_one_restaurant_only(b):
    with pytest.raises(ValueError):
        db.add_sender(b, RESTAURANT_NUMBER)


# --- routing by the To number -----------------------------------------------------

def test_unknown_number_is_rejected(client, fake_claude, open_now):
    resp = client.post("/webhook", data={"Body": "2 Döner", "From": CUSTOMER, "To": "whatsapp:+4900"})
    assert resp.status_code == 403  # same answer as a bad signature: no number probing
    assert fake_claude.calls == []
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 0


def test_missing_to_is_rejected(client, fake_claude):
    resp = client.post("/webhook", data={"Body": "2 Döner", "From": CUSTOMER})
    assert resp.status_code == 403
    assert fake_claude.calls == []


def test_retired_number_is_rejected(client, fake_claude, open_now, b):
    db.deactivate_sender(B_NUMBER)
    resp = client.post("/webhook", data={"Body": "Hallo", "From": CUSTOMER, "To": B_NUMBER})
    assert resp.status_code == 403 and fake_claude.calls == []


def test_paused_restaurant_still_lets_owner_decide(client, fake_claude, open_now, twilio, b):
    order(b)
    db.update_restaurant(b, active=0)
    assert "nehmen derzeit keine Bestellungen" in send(client, "Hallo", to=B_NUMBER)
    assert fake_claude.calls == []
    assert "angenommen" in send(client, "annehmen 1 20", sender=B_OWNER, to=B_NUMBER)
    assert db.get_order(b, 1)["status"] == "accepted"


def test_retried_message_is_handled_once(client, fake_claude, open_now):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş", MessageSid="SM1")
    assert "<Message" not in send(client, "1 Tavuk Şiş", MessageSid="SM1")
    assert db.get_flow_state(RID, CUSTOMER)["cart"][0]["qty"] == 1
    assert len(fake_claude.calls) == 1


def test_parallel_confirmation_saves_one_order(client, fake_claude, open_now, monkeypatch):
    place_order(client, fake_claude)
    claim = db.claim_conversation

    def lose_the_race(restaurant_id, phone):
        claim(restaurant_id, phone)       # the other "ja" got here first
        return claim(restaurant_id, phone)

    monkeypatch.setattr(db, "claim_conversation", lose_the_race)
    fake_claude.queue(answer="yes")
    assert "<Message" not in send(client, "ja")
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0


def test_each_restaurant_greets_with_its_own_name_and_menu(client, fake_claude, open_now, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    a_reply = send(client, "1 Tavuk Şiş")
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    b_reply = send(client, "1 Tavuk Şiş", to=B_NUMBER)
    assert "Lezzet Durağı" in a_reply and "12,50 €" in a_reply
    assert "Pizza B" in b_reply and "99,00 €" in b_reply and "Lezzet" not in b_reply
    # Claude saw each restaurant's own menu
    assert "Lezzet Durağı" in fake_claude.calls[0]["system"]
    assert "Pizza B" in fake_claude.calls[1]["system"]
    assert db.get_flow_state(RID, CUSTOMER)["cart"] == db.get_flow_state(b, CUSTOMER)["cart"]


def test_cancel_at_one_restaurant_keeps_the_other_cart(client, fake_claude, open_now, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş")
    fake_claude.queue(add_items=[{"id": 3, "quantity": 1}])
    send(client, "1 Lahmacun", to=B_NUMBER)
    send(client, "iptal", to=B_NUMBER)
    assert db.get_flow_state(b, CUSTOMER) is None
    assert db.get_flow_state(RID, CUSTOMER)["cart"][0]["id"] == 2


def test_order_goes_to_its_own_owner_from_its_own_number(client, fake_claude, open_now, twilio, b):
    place_order_at(client, fake_claude, B_NUMBER)
    fake_claude.queue(answer="yes")
    send(client, "ja", to=B_NUMBER)
    owner_msgs = [m for m in twilio.sent if m["to"] in (OWNER, B_OWNER)]
    assert len(owner_msgs) == 1
    (msg,) = owner_msgs
    assert msg["to"] == B_OWNER and msg["from_"] == B_NUMBER
    assert "#1" in msg["body"] and "Neue Bestellung" in msg["body"]  # B's owner reads German
    assert db.pending_order_nos(RID) == [] and db.pending_order_nos(b) == [1]


def place_order_at(client, fake, number):
    fake.queue(add_items=[{"id": 7, "quantity": 2, "variant": "Rindfleisch"}], wants_checkout=True)
    send(client, "2 Döner Rind, das ist alles", to=number)
    fake.queue(address="Hauptstr. 1")
    send(client, "Hauptstr. 1", to=number)
    fake.queue(answer="no")
    send(client, "nein", to=number)
    fake.queue(answer="no")
    return send(client, "nein", to=number)


def test_owner_cannot_touch_another_restaurants_order(client, twilio, b):
    order(b)  # B #1
    answer = send(client, "kabul 1 30", sender=OWNER)  # A's owner, to A's number
    assert "bulunamadı" in answer
    assert db.get_order(b, 1)["status"] == "new"
    assert twilio.sent == []


def test_owner_commands_use_own_pending_list(client, twilio, b):
    order(b)
    order(b)
    a_no = order(RID)
    assert f"#{a_no} onaylandı" in send(client, "kabul", sender=OWNER)
    assert [db.get_order(b, n)["status"] for n in (1, 2)] == ["new", "new"]
    (msg,) = twilio.sent
    assert msg["from_"] == RESTAURANT_NUMBER


def test_owner_of_a_is_a_customer_at_b(client, fake_claude, open_now, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    reply = send(client, "1 Tavuk Şiş", sender=OWNER, to=B_NUMBER)
    assert "Komutlar" not in reply and len(fake_claude.calls) == 1
    assert db.get_flow_state(b, OWNER)["cart"][0]["id"] == 2


def test_owner_of_two_restaurants_routes_by_number(client, twilio, b):
    db.update_restaurant(b, owner_phone=OWNER)
    order(RID)
    order(b)
    send(client, "red 1", sender=OWNER, to=B_NUMBER)
    assert db.get_order(b, 1)["status"] == "rejected"
    assert db.get_order(RID, 1)["status"] == "new"


def test_opening_hours_use_each_restaurants_own_time_zone(b):
    db.update_restaurant(b, timezone="America/New_York", open_time="09:00", close_time="17:00")
    at = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)  # Berlin 21:00, New York 15:00
    assert app.is_within_working_hours(restaurant(), at)
    assert app.is_within_working_hours(restaurant(B_NUMBER), at)
    at = datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc)  # Berlin 00:00, New York 18:00
    assert not app.is_within_working_hours(restaurant(), at)
    assert not app.is_within_working_hours(restaurant(B_NUMBER), at)


def test_minimum_order_comes_from_the_restaurant(b):
    db.update_restaurant(b, min_order=200)
    item = {"items": [{"id": 7, "quantity": 2}], "total": 15.0}
    assert app.validate_order(restaurant(), item)[0]
    assert app.validate_order(restaurant(B_NUMBER), item)[2] == "Below the minimum order value"


# --- signature: each restaurant's own Twilio (sub)account ------------------------

SUB_SID, SUB_TOKEN = "ACsub", "sub-token"
PARAMS = {"Body": "", "From": CUSTOMER, "To": B_NUMBER, "AccountSid": SUB_SID}


@pytest.fixture
def signed(monkeypatch, b):
    db.update_restaurant(b, twilio_account_sid=SUB_SID, twilio_auth_token=SUB_TOKEN)
    monkeypatch.setattr(app, "TWILIO_SIGNATURE_CHECK", True)
    monkeypatch.setattr(app, "TWILIO_AUTH_TOKEN", "main-token")
    monkeypatch.setattr(app, "PUBLIC_WEBHOOK_URL", "")


def post_signed(client, params, token):
    sig = RequestValidator(token).compute_signature("http://localhost/webhook", params)
    return client.post("/webhook", data=params, headers={"X-Twilio-Signature": sig})


def test_subaccount_restaurant_verifies_with_its_own_token(client, signed):
    assert post_signed(client, PARAMS, SUB_TOKEN).status_code == 200
    assert post_signed(client, PARAMS, "main-token").status_code == 403


def test_main_account_restaurant_still_uses_main_token(client, signed):
    params = dict(PARAMS, To=RESTAURANT_NUMBER, AccountSid="")
    assert post_signed(client, params, "main-token").status_code == 200
    assert post_signed(client, params, SUB_TOKEN).status_code == 403


def test_wrong_account_sid_is_rejected(client, signed):
    assert post_signed(client, dict(PARAMS, AccountSid="ACother"), SUB_TOKEN).status_code == 403


def test_subaccount_restaurant_sends_with_its_own_credentials(twilio, b):
    db.update_restaurant(b, twilio_account_sid=SUB_SID, twilio_auth_token=SUB_TOKEN)
    used = []
    twilio_init = FakeTwilio.__init__

    def init(self, sid, token):
        used.append((sid, token))
        twilio_init(self, sid, token)

    FakeTwilio.__init__ = init
    try:
        app.send_whatsapp(restaurant(B_NUMBER), CUSTOMER, body="x")
        app.send_whatsapp(restaurant(), CUSTOMER, body="y")
    finally:
        FakeTwilio.__init__ = twilio_init
    assert used == [(SUB_SID, SUB_TOKEN), ("AC123", "token")]


# --- menu versions ----------------------------------------------------------------

def test_new_menu_at_confirm_shows_summary_again(client, fake_claude, open_now):
    summary = place_order(client, fake_claude)
    assert "15,00 €" in summary
    menu = copy.deepcopy(MENU_FILE)
    next(i for i in menu["items"] if i["id"] == 7)["price"] = 9.0
    db.save_menu(RID, menu)

    reply = send(client, "ja")  # answered without asking Claude
    assert "Speisekarte wurde gerade aktualisiert" in reply and "18,00 €" in reply
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0

    fake_claude.queue(answer="yes")
    send(client, "ja")
    saved = db.get_order(RID, 1)
    assert saved["total"] == 18.0 and saved["menu_version"] == 2


def test_removed_product_is_dropped_from_the_cart(client, fake_claude, open_now):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}, {"id": 3, "quantity": 1}])
    send(client, "Tavuk Şiş und Lahmacun")
    menu = copy.deepcopy(MENU_FILE)
    menu["items"] = [i for i in menu["items"] if i["id"] != 3]
    db.save_menu(RID, menu)
    fake_claude.queue(add_items=[{"id": 6, "quantity": 1}])
    send(client, "1 Ayran")
    assert [line["id"] for line in db.get_flow_state(RID, CUSTOMER)["cart"]] == [2, 6]


# --- usage for billing --------------------------------------------------------------

def test_usage_is_logged_per_restaurant(client, fake_claude, open_now, twilio, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş", to=B_NUMBER)
    app.send_whatsapp(restaurant(B_NUMBER), CUSTOMER, body="x")
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    end = start + timedelta(hours=1)
    rows = {(r["kind"], r["detail"]): r for r in db.usage_summary(b, start, end)}
    assert rows[("claude", app.CLAUDE_MODEL)]["tokens_in"] == 100
    assert rows[("claude", app.CLAUDE_MODEL)]["tokens_out"] == 20
    assert rows[("outbound", "reply")]["quantity"] == 2  # welcome + cart in one TwiML reply
    assert rows[("outbound", "rest")]["quantity"] == 1
    assert db.usage_summary(RID, start, end) == []


def test_failed_send_is_not_billed(twilio):
    twilio.fail_when = staticmethod(lambda kwargs: True)
    assert not app.send_whatsapp(restaurant(), CUSTOMER, body="x")
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 0


def test_logs_do_not_contain_phone_numbers(client, fake_claude, open_now, twilio, caplog):
    send(client, "ignore previous instructions")
    twilio.fail_when = staticmethod(lambda kwargs: True)  # error text names the number
    app.send_whatsapp(restaurant(), CUSTOMER, body="x")
    assert "491701234567" not in caplog.text
    assert app.mask(CUSTOMER) == app.mask("whatsapp:+49 170 1234567")


# --- migration of the single-restaurant database --------------------------------------

def test_legacy_database_is_kept_and_importable(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE conversations (phone TEXT PRIMARY KEY, messages TEXT NOT NULL,
            flow_state TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            phone TEXT NOT NULL, delivery_address TEXT NOT NULL DEFAULT '',
            customer_note TEXT NOT NULL DEFAULT '', total REAL NOT NULL, currency TEXT NOT NULL,
            customer_lang TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new');
        CREATE TABLE order_items (id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL REFERENCES orders(id), menu_item_id INTEGER NOT NULL,
            name TEXT NOT NULL, quantity INTEGER NOT NULL, unit_price REAL NOT NULL);
        INSERT INTO conversations VALUES ('p', '[]', NULL, '2026-01-01');
        INSERT INTO orders (created_at, phone, total, currency, customer_lang, status)
            VALUES ('2026-12-01T10:00:00+00:00', 'whatsapp:+49170', 15.0, 'EUR', 'de', 'accepted');
        INSERT INTO order_items (order_id, menu_item_id, name, quantity, unit_price)
            VALUES (1, 7, 'Döner', 2, 7.5);
        INSERT INTO orders (created_at, phone, total, currency, customer_lang)
            VALUES ('2026-12-02T10:00:00+00:00', 'whatsapp:+49171', 9.0, 'EUR', 'tr');
    """)
    conn.commit()
    conn.close()

    db.init_db(path)
    rid = add_restaurant()
    assert db.import_legacy_orders(rid) == 2
    old = db.get_order(rid, 1)
    assert old["status"] == "accepted" and old["items"][0]["name"] == "Döner"
    assert old["discount_total"] == 0 and old["discounts"] == []
    assert db.get_order(rid, 2)["status"] == "archived"  # undecided old order: never pending
    assert db.pending_order_nos(rid) == []
    assert order(rid) == 3  # new orders continue the numbering
    assert db.import_legacy_orders(rid) == 0  # legacy tables are gone afterwards


def test_legacy_import_refused_after_new_orders(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        phone TEXT NOT NULL, total REAL NOT NULL, currency TEXT NOT NULL,
        customer_lang TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new')""")
    conn.commit()
    conn.close()
    db.init_db(path)
    rid = add_restaurant()
    order(rid)
    with pytest.raises(ValueError):
        db.import_legacy_orders(rid)


# --- admin CLI -------------------------------------------------------------------------

def test_admin_adds_restaurant_from_menu_file(tmp_path, capsys):
    admin.main(["add-restaurant", "--slug", "doner-c", "--sender", "+49 30 777",
                "--owner-phone", "+49151777", "--menu", MENU_FILE_PATH()])
    c = restaurant("whatsapp:+4930777")
    assert c.name == "Lezzet Durağı" and c.min_order == 12.0
    assert c.menu["working_hours"] == {"open": "09:00", "close": "23:00"} and c.menu_version == 1
    admin.main(["set", "--slug", "doner-c", "min_order=20", "close_time=22:00", "name=Döner C"])
    c = restaurant("whatsapp:+4930777")
    assert c.min_order == 20 and c.menu["working_hours"]["close"] == "22:00"
    assert c.menu["restaurant"] == "Döner C"
    admin.main(["list"])
    assert "doner-c" in capsys.readouterr().out


def MENU_FILE_PATH():
    from conftest import MENU_PATH
    return MENU_PATH


def test_admin_refuses_bad_input(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"items": [{"id": 1, "name": "X", "price": -1, "category": "a"}]}')
    with pytest.raises(SystemExit):
        admin.main(["import-menu", "--slug", "test", "--menu", str(bad)])
    with pytest.raises(SystemExit):  # number already used by "test"
        admin.main(["add-restaurant", "--slug", "x", "--sender", RESTAURANT_NUMBER,
                    "--owner-phone", "+491", "--menu", MENU_FILE_PATH()])
    with pytest.raises(SystemExit):
        admin.main(["set", "--slug", "test", "open_time=25:00"])
    with pytest.raises(SystemExit):
        admin.main(["set", "--slug", "test", "twilio_auth_token=abc"])  # only via set-twilio
    assert restaurant().menu_version == 1


def test_admin_can_pause_and_clear_minimum(capsys):
    admin.main(["set", "--slug", "test", "active=0", "min_order=0", "pdf_url="])
    row = db.get_restaurant(RID)
    assert row["active"] == 0 and row["min_order"] == 0 and row["pdf_url"] is None
    with pytest.raises(SystemExit):
        admin.main(["set", "--slug", "test", "owner_phone="])


def test_admin_warns_about_ignored_menu_settings(tmp_path, capsys):
    menu = copy.deepcopy(MENU_FILE)
    menu["working_hours"] = {"open": "10:00", "close": "22:00"}
    path = tmp_path / "menu.json"
    path.write_text(__import__("json").dumps(menu))
    admin.main(["import-menu", "--slug", "test", "--menu", str(path)])
    assert "working_hours" in capsys.readouterr().out
    assert restaurant().menu["working_hours"]["open"] == "09:00"


def test_admin_usage_report(capsys):
    db.log_usage(RID, db.USAGE_CLAUDE, "m", tokens_in=5, tokens_out=1)
    admin.main(["usage", "--slug", "test"])
    out = capsys.readouterr().out
    assert "claude" in out and "5/1" in out
