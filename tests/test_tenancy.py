"""
Multi-tenant isolation: restaurant A must never see, change or receive
anything of restaurant B. Plus routing by the Meta phone_number_id, the
inbox, per-restaurant tokens, order numbers, menu versions, usage logging,
the legacy-database migration and the admin CLI.
"""

import copy
import inspect
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest
import admin
import app
import db
from conftest import (CUSTOMER, MENU_FILE, OWNER, RESTAURANT_NUMBER, RESTAURANT_PNID, RID,
                      add_restaurant, inbound, message_text, restaurant, send, system_text)
from test_app import place_order

B_NUMBER = "+4930123456"
B_PNID = "200002"
B_OWNER = "+4915199999999"


def b_menu():
    menu = copy.deepcopy(MENU_FILE)
    menu["restaurant"] = "Pizza B"
    menu["items"][1]["price"] = 99.0  # Tavuk Şiş costs differently at B
    return menu


@pytest.fixture
def b():
    """A second restaurant with its own number, owner, menu and settings."""
    return add_restaurant(slug="pizza-b", number=B_NUMBER, owner=B_OWNER, menu=b_menu(),
                          owner_lang="de", phone_number_id=B_PNID)


def order(restaurant_id, phone=CUSTOMER, total=15.0):
    return db.save_order(restaurant_id, phone=phone,
                         items=[{"menu_item_id": 7, "name": "Döner", "quantity": 2, "unit_price": 7.5}],
                         delivery_address="Hauptstr. 1", customer_note="", total=total,
                         currency="EUR", customer_lang="de")


# --- the data layer -------------------------------------------------------------

TENANT_FUNCTIONS = [
    "get_history", "save_history", "clear_history", "get_flow_state", "save_flow_state",
    "save_order", "get_order", "set_order_status", "pending_order_nos", "log_usage",
    "usage_summary", "save_menu", "get_active_menu", "import_legacy_orders", "enqueue_inbound",
    "finish_inbound", "inbox_counts", "primary_sender", "latest_order", "schedule_followup",
    "restaurant_row_for_sending", "amend_order", "set_update_notice", "order_for_update_wamid",
    "set_opening_hours", "clear_opening_hours", "get_opening_hours", "add_closed_days", "add_pause",
    "list_closures", "remove_closure", "set_unavailable", "set_available", "get_unavailable",
    "extend_pause", "create_panel_login", "end_panel_sessions",
    "change_menu", "log_panel_change", "list_panel_changes", "undo_menu_change", "menu_edited_in_panel",
    "get_menu", "accepted_orders", "set_pdf_version",
    "set_delivery_zone", "remove_delivery_zone", "get_delivery_zones",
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


def test_inbox_is_per_restaurant(b):
    assert db.enqueue_inbound(RID, "wamid.1", RESTAURANT_PNID, CUSTOMER, {"text": "a"})
    assert db.enqueue_inbound(b, "wamid.1", B_PNID, CUSTOMER, {"text": "a"})  # own dedupe space
    assert not db.enqueue_inbound(RID, "wamid.1", RESTAURANT_PNID, CUSTOMER, {"text": "a"})
    item = db.claim_inbound()
    assert not db.finish_inbound(b, item["id"], item["claim"])  # B cannot finish A's message
    assert db.inbox_counts(RID) == {"working": 1} and db.inbox_counts(b) == {"pending": 1}
    assert db.finish_inbound(RID, item["id"], item["claim"])
    assert db.inbox_counts(RID) == {"done": 1}


def test_inbox_keeps_one_customer_in_order(b):
    db.enqueue_inbound(RID, "w1", RESTAURANT_PNID, CUSTOMER, {})
    db.enqueue_inbound(RID, "w2", RESTAURANT_PNID, CUSTOMER, {})
    db.enqueue_inbound(b, "w3", B_PNID, CUSTOMER, {})
    other = db.claim_inbound()  # fewer messages waiting, so it goes ahead
    first = db.claim_inbound()  # A's second message waits for this one
    assert (other["wamid"], first["wamid"]) == ("w3", "w1")
    assert db.claim_inbound() is None
    db.finish_inbound(RID, first["id"], first["claim"])
    assert db.claim_inbound()["wamid"] == "w2"


def test_inbox_erases_handled_message_content():
    db.enqueue_inbound(RID, "w1", RESTAURANT_PNID, CUSTOMER, {"text": "Hauptstr. 1"})
    item = db.claim_inbound()
    db.finish_inbound(RID, item["id"], item["claim"])
    with db.connect() as conn:
        row = conn.execute("SELECT payload, phone FROM inbox").fetchone()
        assert row["payload"] == "" and row["phone"] == ""


def test_crashed_message_is_handled_again(client, fake_claude, open_now, monkeypatch):
    """A message stored but never finished (process died) is picked up later."""
    monkeypatch.setattr(app, "INBOX_MODE", "thread")
    monkeypatch.setattr(app, "ensure_worker", lambda: None)  # the "dead" worker
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    client.post("/webhook", json=inbound("1 Tavuk Şiş"))
    assert db.get_flow_state(RID, CUSTOMER) is None
    item = db.claim_inbound()  # the worker took it ... and crashed
    with db.connect() as conn:
        conn.execute("UPDATE inbox SET updated_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                     (item["id"],))
    assert app.drain_inbox() == 1  # the next worker run
    assert db.get_flow_state(RID, CUSTOMER)["cart"][0]["id"] == 2


def test_sender_belongs_to_one_restaurant_only(b):
    with pytest.raises(ValueError):
        db.add_sender(b, RESTAURANT_NUMBER, "300003")
    with pytest.raises(ValueError):  # the same Meta number id cannot route to two numbers
        db.add_sender(b, "+4930999", RESTAURANT_PNID)


# --- routing by phone_number_id -----------------------------------------------------

def test_unknown_number_is_acknowledged_and_dropped(client, fake_claude, open_now, graph):
    resp = client.post("/webhook", json=inbound("2 Döner", phone_number_id="999"))
    assert resp.status_code == 200  # Meta would retry anything else for days
    assert fake_claude.calls == [] and graph.sent == []
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM inbox").fetchone()[0] == 0


def test_retired_number_is_dropped(client, fake_claude, open_now, graph, b):
    db.deactivate_sender(B_NUMBER)
    client.post("/webhook", json=inbound("Hallo", phone_number_id=B_PNID))
    assert fake_claude.calls == [] and graph.sent == []


def test_one_post_with_messages_for_two_restaurants(client, fake_claude, open_now, graph, b):
    payload = inbound("1 Tavuk Şiş")
    other = inbound("1 Lahmacun", phone_number_id=B_PNID)
    payload["entry"].append(other["entry"][0])
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    fake_claude.queue(add_items=[{"id": 3, "quantity": 1}])
    assert client.post("/webhook", json=payload).status_code == 200
    assert db.get_flow_state(RID, CUSTOMER)["cart"][0]["id"] == 2
    assert db.get_flow_state(b, CUSTOMER)["cart"][0]["id"] == 3
    senders = {m["from"] for m in graph.to(CUSTOMER)}
    assert senders == {RESTAURANT_PNID, B_PNID}


def test_paused_restaurant_still_lets_owner_decide(client, fake_claude, open_now, b):
    order(b)
    db.update_restaurant(b, active=0)
    assert "nehmen derzeit keine Bestellungen" in send(client, "Hallo", phone_number_id=B_PNID)
    assert fake_claude.calls == []
    assert "angenommen" in send(client, "annehmen 1 20", sender=B_OWNER, phone_number_id=B_PNID)
    assert db.get_order(b, 1)["status"] == "accepted"


def test_retried_message_is_handled_once(client, fake_claude, open_now):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş", wamid="wamid.SAME")
    assert send(client, "1 Tavuk Şiş", wamid="wamid.SAME") == ""
    assert db.get_flow_state(RID, CUSTOMER)["cart"][0]["qty"] == 1
    assert len(fake_claude.calls) == 1


def test_parallel_confirmation_saves_one_order(client, fake_claude, open_now, monkeypatch):
    place_order(client, fake_claude)
    save = db.save_order

    def lose_the_race(restaurant_id, phone, **kwargs):
        db.clear_history(restaurant_id, phone)  # the other "ja" got here first
        return save(restaurant_id, phone=phone, **kwargs)

    monkeypatch.setattr(db, "save_order", lose_the_race)
    fake_claude.queue(answer="yes")
    assert send(client, "ja") == ""
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0
    assert db.get_restaurant(RID)["next_order_no"] == 1  # no number is burned


def test_each_restaurant_greets_with_its_own_name_and_menu(client, fake_claude, open_now, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    a_reply = send(client, "1 Tavuk Şiş")
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    b_reply = send(client, "1 Tavuk Şiş", phone_number_id=B_PNID)
    assert "Lezzet Durağı" in a_reply and "12,50 €" in a_reply
    assert "Pizza B" in b_reply and "99,00 €" in b_reply and "Lezzet" not in b_reply
    # Claude saw each restaurant's own menu
    assert "Lezzet Durağı" in system_text(fake_claude.calls[0])
    assert "Pizza B" in system_text(fake_claude.calls[1])
    assert db.get_flow_state(RID, CUSTOMER)["cart"] == db.get_flow_state(b, CUSTOMER)["cart"]


def test_cancel_at_one_restaurant_keeps_the_other_cart(client, fake_claude, open_now, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş")
    fake_claude.queue(add_items=[{"id": 3, "quantity": 1}])
    send(client, "1 Lahmacun", phone_number_id=B_PNID)
    send(client, "iptal", phone_number_id=B_PNID)
    assert db.get_flow_state(b, CUSTOMER) is None
    assert db.get_flow_state(RID, CUSTOMER)["cart"][0]["id"] == 2


def test_order_goes_to_its_own_owner_from_its_own_number(client, fake_claude, open_now, graph, b):
    place_order_at(client, fake_claude, B_PNID)
    fake_claude.queue(answer="yes")
    send(client, "ja", phone_number_id=B_PNID)
    assert graph.to(OWNER) == []
    (msg,) = graph.to(B_OWNER)
    assert msg["from"] == B_PNID
    assert "#1" in message_text(msg) and "Neue Bestellung" in message_text(msg)  # B's owner reads German
    assert db.pending_order_nos(RID) == [] and db.pending_order_nos(b) == [1]


def place_order_at(client, fake, phone_number_id):
    fake.queue(add_items=[{"id": 7, "quantity": 2, "variant": "Rindfleisch"}], wants_checkout=True)
    send(client, "2 Döner Rind, das ist alles", phone_number_id=phone_number_id)
    fake.queue(address="Hauptstr. 1")
    return send(client, "Hauptstr. 1", phone_number_id=phone_number_id)


def test_owner_cannot_touch_another_restaurants_order(client, graph, b):
    order(b)  # B #1
    answer = send(client, "kabul 1 30", sender=OWNER)  # A's owner, to A's number
    assert "bulunamadı" in answer
    assert db.get_order(b, 1)["status"] == "new"
    assert graph.to(CUSTOMER) == []


def test_owner_commands_use_own_pending_list(client, graph, b):
    order(b)
    order(b)
    a_no = order(RID)
    assert f"#{a_no} onaylandı" in send(client, "kabul", sender=OWNER)
    assert [db.get_order(b, n)["status"] for n in (1, 2)] == ["new", "new"]
    (msg,) = graph.to(CUSTOMER)
    assert msg["from"] == RESTAURANT_PNID


def test_owner_of_a_is_a_customer_at_b(client, fake_claude, open_now, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    reply = send(client, "1 Tavuk Şiş", sender=OWNER, phone_number_id=B_PNID)
    assert "Komutlar" not in reply and len(fake_claude.calls) == 1
    assert db.get_flow_state(b, OWNER)["cart"][0]["id"] == 2


def test_owner_of_two_restaurants_routes_by_number(client, b):
    db.update_restaurant(b, owner_phone=OWNER)
    order(RID)
    order(b)
    send(client, "red 1", sender=OWNER, phone_number_id=B_PNID)
    assert db.get_order(b, 1)["status"] == "rejected"
    assert db.get_order(RID, 1)["status"] == "new"


def test_opening_hours_use_each_restaurants_own_time_zone(b):
    db.update_restaurant(b, timezone="America/New_York", open_time="09:00", close_time="17:00")
    at = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)  # Berlin 21:00, New York 15:00
    assert app.is_within_working_hours(restaurant(), at)
    assert app.is_within_working_hours(restaurant(B_PNID), at)
    at = datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc)  # Berlin 00:00, New York 18:00
    assert not app.is_within_working_hours(restaurant(), at)
    assert not app.is_within_working_hours(restaurant(B_PNID), at)


def test_closures_and_weekday_hours_are_per_restaurant(b):
    monday = datetime(2026, 12, 7, 12, 0)
    closure = db.add_closed_days(b, monday.date(), monday.date())
    assert restaurant().schedule.is_open(monday) and not restaurant(B_PNID).schedule.is_open(monday)
    assert db.list_closures(RID) == [] and not db.remove_closure(RID, closure)
    assert db.remove_closure(b, closure) and restaurant(B_PNID).schedule.is_open(monday)

    db.set_opening_hours(b, 0)  # closed on Mondays
    db.clear_opening_hours(RID, 0)
    assert db.get_opening_hours(RID) == {} and db.get_opening_hours(b) == {0: (None, None)}
    assert restaurant().schedule.is_open(monday) and not restaurant(B_PNID).schedule.is_open(monday)
    db.add_pause(b, timedelta(minutes=30))
    assert restaurant().schedule.pauses == [] and len(restaurant(B_PNID).schedule.pauses) == 1


def test_sold_out_products_are_per_restaurant(b):
    db.set_unavailable(b, 6)
    assert db.get_unavailable(RID) == {} and restaurant().menu["unavailable"] == []
    assert db.get_unavailable(b) == {6: None} and restaurant(B_PNID).menu["unavailable"] == [6]
    assert not db.set_available(RID, 6) and db.get_unavailable(b)
    db.save_menu(RID, {**copy.deepcopy(MENU_FILE), "items": MENU_FILE["items"][:1], "campaigns": []})
    assert db.get_unavailable(b) == {6: None}  # a new menu at A drops only A's marks
    assert db.set_available(b, 6) and db.get_unavailable(b) == {}


def test_delivery_settings_are_per_restaurant(b):
    db.set_delivery_zone(RID, "44787", 1.5)
    db.set_delivery_zone(b, "44787", 3, 20)
    db.update_restaurant(RID, contact_phone="+49234111", pickup_address="A-Str. 1")
    assert restaurant().menu["delivery_zones"] == {"44787": {"fee": 1.5, "min_order": None}}
    other = restaurant(B_PNID)
    assert other.menu["delivery_zones"] == {"44787": {"fee": 3, "min_order": 20}}
    assert other.contact_phone is None and other.menu["pickup_address"] is None
    assert not db.remove_delivery_zone(b, "44789")
    assert db.remove_delivery_zone(b, "44787") and db.get_delivery_zones(RID)


def test_panel_changes_are_per_restaurant(b):
    def dearer(menu, new_id):
        menu["items"][0]["price"] += 1
        return menu, "changed", {"name": "x", "fields": {}, "new_id": new_id}

    with db.connect() as conn:  # ids are counted per restaurant
        conn.execute("UPDATE menus SET json = replace(json, '\"id\": 9,', '\"id\": 90,') WHERE restaurant_id = ?", (b,))
    before = db.get_active_menu(b)
    change = db.change_menu(RID, dearer)
    assert db.list_panel_changes(RID)[0]["details"]["new_id"] == 10
    assert db.get_active_menu(b) == before and db.list_panel_changes(b) == []
    assert db.menu_edited_in_panel(RID) and not db.menu_edited_in_panel(b)
    assert db.get_menu(RID, 2) and db.get_menu(b, 2) is None and db.get_menu(b, 1) == before[1]
    one, other = (admin.tenants.for_id(i) for i in (RID, b))
    assert one.pdf_stale and not other.pdf_stale and other.menu_at(2) is None
    db.set_pdf_version(b, 1)
    assert admin.tenants.for_id(RID).pdf_stale
    assert not db.undo_menu_change(b, change) and db.menu_edited_in_panel(RID)
    db.log_panel_change(b, "min_order", {"old": 1, "new": 2})
    assert len(db.list_panel_changes(RID)) == 1


def test_accepted_orders_are_per_restaurant(b):
    now = db._now()
    for restaurant_id, total in ((RID, 10), (b, 20), (b, 30)):
        n = db.save_order(restaurant_id, "+49170", [{"menu_item_id": 1, "name": "x", "quantity": 1, "unit_price": total}],
                          "x", "", total, "EUR", "de")
        db.set_order_status(restaurant_id, n, db.ORDER_ACCEPTED, 30)
    span = (now - timedelta(minutes=1), now + timedelta(minutes=1))
    assert db.accepted_orders(RID, *span) == (1, 10) and db.accepted_orders(b, *span) == (2, 50)


def test_panel_logins_and_sessions_are_per_restaurant(b):
    hour = timedelta(hours=1)
    for restaurant_id, name in ((RID, "a"), (b, "b")):
        db.create_panel_login(restaurant_id, name + "-used", hour, db.get_restaurant(restaurant_id)["owner_phone"])
        assert db.redeem_panel_login(name + "-used", name, hour) == restaurant_id
        db.create_panel_login(restaurant_id, name + "-link", hour, db.get_restaurant(restaurant_id)["owner_phone"])
    assert (db.panel_session("a"), db.panel_session("b")) == (RID, b)
    db.end_panel_sessions(RID, "b")  # another restaurant's session
    assert db.panel_session("b") == b
    db.end_panel_sessions(RID)
    assert db.panel_session("a") is None and not db.panel_login("a-link")
    assert db.panel_session("b") == b and db.panel_login("b-link")


def test_replacing_a_pause_leaves_other_restaurants_and_closed_days(b):
    theirs = db.add_pause(b, timedelta(hours=1))
    day = db.add_closed_days(RID, datetime(2099, 1, 1).date(), datetime(2099, 1, 1).date())
    db.add_pause(RID, timedelta(hours=2))
    mine = db.extend_pause(RID, timedelta(hours=3))
    assert {c["id"] for c in db.list_closures(RID)} == {day, mine}
    assert [c["id"] for c in db.list_closures(b)] == [theirs]


def test_minimum_order_comes_from_the_restaurant(b):
    db.update_restaurant(b, min_order=200)
    item = {"items": [{"id": 7, "quantity": 2}], "total": 15.0}
    assert app.validate_order(restaurant(), item)[0]
    assert app.validate_order(restaurant(B_PNID), item)[2] == "Below the minimum order value"


# --- tokens: platform token, or the restaurant's own --------------------------------

def test_restaurant_with_own_token_sends_with_it(graph, b):
    db.update_restaurant(b, meta_access_token="b-own-token")
    app.send_text(restaurant(B_PNID), CUSTOMER, "x")
    app.send_text(restaurant(), CUSTOMER, "y")
    assert [(m["from"], m["token"]) for m in graph.sent] == [
        (B_PNID, "b-own-token"), (RESTAURANT_PNID, "platform-token")]


def test_no_token_means_no_send(graph, monkeypatch):
    monkeypatch.setattr(app, "META_ACCESS_TOKEN", "")
    assert not app.send_text(restaurant(), CUSTOMER, "x")
    assert graph.sent == []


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

def test_usage_is_logged_per_restaurant(client, fake_claude, open_now, b):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş", phone_number_id=B_PNID)
    app.send_text(restaurant(B_PNID), CUSTOMER, "x")
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    end = start + timedelta(hours=1)
    rows = {(r["kind"], r["detail"]): r for r in db.usage_summary(b, start, end)}
    assert rows[("claude", app.CLAUDE_MODEL)]["tokens_in"] == 100
    assert rows[("claude", app.CLAUDE_MODEL)]["tokens_out"] == 20
    assert rows[("outbound", "list")]["quantity"] == 1  # greeting + cart + menu in one list
    assert rows[("outbound", "text")]["quantity"] == 1  # "x"
    assert db.usage_summary(RID, start, end) == []


def test_failed_send_is_not_billed(graph):
    graph.fail_when = lambda payload: True
    assert not app.send_text(restaurant(), CUSTOMER, "x")
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 0


def test_logs_do_not_contain_phone_numbers(client, fake_claude, open_now, graph, caplog):
    send(client, "ignore previous instructions")
    graph.fail_when = lambda payload: True
    app.send_text(restaurant(), CUSTOMER, "x")
    fake_claude.queue(address="Hauptstr. 1")
    send(client, "Hauptstr. 1")
    assert "491701234567" not in caplog.text
    assert app.mask(CUSTOMER) == app.mask("+49 170 1234567")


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
            VALUES ('2026-12-01T10:00:00+00:00', '+49170', 15.0, 'EUR', 'de', 'accepted');
        INSERT INTO order_items (order_id, menu_item_id, name, quantity, unit_price)
            VALUES (1, 7, 'Döner', 2, 7.5);
        INSERT INTO orders (created_at, phone, total, currency, customer_lang)
            VALUES ('2026-12-02T10:00:00+00:00', '+49171', 9.0, 'EUR', 'tr');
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
                "--phone-number-id", "777", "--owner-phone", "+49151777", "--menu", MENU_FILE_PATH()])
    c = restaurant("777")
    assert c.sender == "+4930777"
    assert c.name == "Lezzet Durağı" and c.min_order == 12.0
    assert c.menu["working_hours"] == {"open": "09:00", "close": "23:00"} and c.menu_version == 1
    admin.main(["set", "--slug", "doner-c", "min_order=20", "close_time=22:00", "name=Döner C"])
    c = restaurant("777")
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
                    "--phone-number-id", "555", "--owner-phone", "+491", "--menu", MENU_FILE_PATH()])
    with pytest.raises(SystemExit):
        admin.main(["set", "--slug", "test", "open_time=25:00"])
    with pytest.raises(SystemExit):
        admin.main(["set", "--slug", "test", "meta_access_token=abc"])  # only via set-token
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


def test_twilio_era_database_gets_cloud_api_columns(tmp_path):
    """A database from the Twilio version (schema 1) keeps its data and gains the new columns."""
    path = str(tmp_path / "v1.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE restaurants (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, owner_phone TEXT NOT NULL, owner_lang TEXT NOT NULL DEFAULT 'de',
            timezone TEXT NOT NULL DEFAULT 'Europe/Berlin', currency TEXT NOT NULL DEFAULT 'EUR',
            min_order REAL NOT NULL DEFAULT 0, open_time TEXT, close_time TEXT, pdf_url TEXT,
            owner_template_sid TEXT, twilio_account_sid TEXT, twilio_auth_token TEXT,
            active INTEGER NOT NULL DEFAULT 1, next_order_no INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL);
        CREATE TABLE restaurant_senders (sender TEXT PRIMARY KEY,
            restaurant_id INTEGER NOT NULL REFERENCES restaurants(id),
            active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
        INSERT INTO restaurants (slug, name, owner_phone, created_at)
            VALUES ('old', 'Old Döner', '+4915100', '2026-12-01');
        INSERT INTO restaurant_senders VALUES ('+4923400', 1, 1, '2026-12-01');
    """)
    conn.commit()
    conn.close()

    db.init_db(path)
    db.add_sender(1, "+4923400", "424242")  # an admin attaches the Meta id afterwards
    row = db.restaurant_for_phone_number_id("424242")
    assert row["slug"] == "old" and row["sender"] == "+4923400"
    assert row["owner_template_name"] is None and row["meta_access_token"] is None
    db.init_db(path)  # running the migration twice is harmless


def test_stale_worker_cannot_finish_a_taken_over_message():
    db.enqueue_inbound(RID, "w1", RESTAURANT_PNID, CUSTOMER, {})
    slow = db.claim_inbound()
    with db.connect() as conn:
        conn.execute("UPDATE inbox SET updated_at = '2000-01-01T00:00:00+00:00'")
    fresh = db.claim_inbound()  # another worker takes it over after INBOX_STALE
    assert fresh["id"] == slow["id"] and fresh["claim"] != slow["claim"]
    assert not db.finish_inbound(RID, slow["id"], slow["claim"])
    assert db.finish_inbound(RID, fresh["id"], fresh["claim"])


def test_failing_message_is_retried_then_answered_with_error(client, fake_claude, open_now, graph,
                                                             monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("database is locked")

    monkeypatch.setattr(app, "handle_message", boom)
    reply = send(client, "1 Tavuk Şiş")
    assert len(calls) == app.MAX_ATTEMPTS
    assert "Bir sorun oluştu" in reply  # the customer is not left without an answer
    assert db.inbox_counts(RID) == {"failed": 1}


def test_inbox_prune_forgets_old_handled_rows():
    db.enqueue_inbound(RID, "w1", RESTAURANT_PNID, CUSTOMER, {})
    item = db.claim_inbound()
    db.finish_inbound(RID, item["id"], item["claim"])
    with db.connect() as conn:
        conn.execute("UPDATE inbox SET received_at = '2000-01-01T00:00:00+00:00'")
    db.prune_inbox()
    assert db.inbox_counts(RID) == {}


@pytest.mark.parametrize("number", ["0170 1234567", "0049170123456", "+0170", "123"])
def test_national_or_bogus_numbers_are_refused(number):
    with pytest.raises(ValueError):
        db.check_international(number)
    with pytest.raises(ValueError):
        db.update_restaurant(RID, owner_phone=number)


def test_international_numbers_are_accepted():
    assert db.check_international("+49 170 123-4567") == "+491701234567"
    assert db.check_international("49 170 1234567") == "+491701234567"


def test_claude_cache_tokens_are_logged(client, fake_claude, open_now, monkeypatch):
    from types import SimpleNamespace
    original = fake_claude._create

    def with_cache(**kwargs):
        response = original(**kwargs)
        response.usage = SimpleNamespace(input_tokens=40, output_tokens=20,
                                         cache_read_input_tokens=900, cache_creation_input_tokens=0)
        return response

    monkeypatch.setattr(fake_claude.messages, "create", with_cache)
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş")
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    (row,) = [r for r in db.usage_summary(RID, start, start + timedelta(hours=1)) if r["kind"] == "claude"]
    assert (row["tokens_in"], row["cache_read"], row["cache_write"]) == (40, 900, 0)


def test_order_changes_only_hit_own_restaurant(b):
    order(RID)
    order(b)
    assert db.amend_order(b, 1, "Nussallergie", "Neu 1")
    db.set_update_notice(b, 1, db.UPDATE_CHANGED, "text", "wamid.B")
    assert db.get_order(RID, 1)["customer_note"] == "" and db.get_order(RID, 1)["update_kind"] is None
    assert db.order_for_update_wamid(RID, "wamid.B") is None
    assert db.order_for_update_wamid(b, "wamid.B")["restaurant_id"] == b
