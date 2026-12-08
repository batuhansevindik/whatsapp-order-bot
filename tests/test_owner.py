"""Opening hours in Europe/Berlin, EUR formatting, owner template notification,
and owner accept/reject replies. `graph` (conftest) records every Cloud API send."""

from datetime import datetime, timezone
import pytest

import app
import db
import order_flow
import owner_commands
from conftest import CUSTOMER, OWNER, RID, message_text, restaurant, send


def make_order(lang="de", phone=CUSTOMER):
    return db.save_order(
        RID,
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
    assert app.is_within_working_hours(restaurant(), datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc))  # 22:30
    assert not app.is_within_working_hours(restaurant(), datetime(2026, 12, 7, 22, 30, tzinfo=timezone.utc))  # 23:30
    assert not app.is_within_working_hours(restaurant(), datetime(2026, 12, 7, 7, 30, tzinfo=timezone.utc))  # 08:30
    # Summer: Berlin = UTC+2. 07:30 UTC is already 09:30 in Berlin.
    assert app.is_within_working_hours(restaurant(), datetime(2026, 7, 7, 7, 30, tzinfo=timezone.utc))


def test_hours_boundaries_and_naive_local_time():
    assert app.is_within_working_hours(restaurant(), datetime(2026, 12, 7, 9, 0))  # opening minute counts
    assert not app.is_within_working_hours(restaurant(), datetime(2026, 12, 7, 23, 0))  # closed at close time


def test_hours_crossing_midnight(monkeypatch):
    db.update_restaurant(RID, open_time="17:00", close_time="02:00")
    assert app.is_within_working_hours(restaurant(), datetime(2026, 12, 7, 23, 30))
    assert app.is_within_working_hours(restaurant(), datetime(2026, 12, 8, 1, 30))
    assert not app.is_within_working_hours(restaurant(), datetime(2026, 12, 8, 2, 30))
    assert not app.is_within_working_hours(restaurant(), datetime(2026, 12, 8, 12, 0))


# --- EUR ------------------------------------------------------------------------

def test_money_format_per_language():
    menu = {"currency": "EUR"}
    assert order_flow.money(menu, 7.5, "de") == "7,50 €"
    assert order_flow.money(menu, 7.5, "tr") == "7,50 €"
    assert order_flow.money(menu, 7.5, "en") == "€7.50"
    assert order_flow.money({"currency": "CHF"}, 7.5, "de") == "7.50 CHF"


def test_menu_is_in_euro():
    assert restaurant().menu["currency"] == "EUR"
    assert restaurant().currency == "EUR"


# --- owner notification ---------------------------------------------------------

def test_notify_without_template_sends_free_form(graph):
    assert app.notify_owner(restaurant(), 12, CUSTOMER, ORDER, 15.0, "de")
    (msg,) = graph.sent
    assert msg["to"] == "4915112345678" and msg["from"] == "100001" and msg["type"] == "text"
    body = msg["text"]["body"]
    assert "#12" in body and "15,00 €" in body and "kabul" in body


def test_notify_uses_template_when_configured(graph):
    db.update_restaurant(RID, owner_template_name="new_order", owner_template_lang="tr")
    assert app.notify_owner(restaurant(), 12, CUSTOMER, ORDER, 15.0, "de")
    (msg,) = graph.sent
    assert msg["type"] == "template"
    assert msg["template"]["name"] == "new_order" and msg["template"]["language"] == {"code": "tr"}
    params = [p["text"] for p in msg["template"]["components"][0]["parameters"]]
    assert params == ["12", "2x Döner (Rindfleisch)", "15,00 €", "Hauptstr. 1 Bochum", "-",
                      "+491701234567"]


def test_template_language_defaults_to_owner_language(graph):
    db.update_restaurant(RID, owner_template_name="new_order")
    app.notify_owner(restaurant(), 12, CUSTOMER, ORDER, 15.0, "de")
    assert graph.sent[0]["template"]["language"] == {"code": "tr"}  # owner_lang of the test restaurant


def test_notify_falls_back_to_free_form_when_template_fails(graph):
    db.update_restaurant(RID, owner_template_name="new_order")
    graph.fail_when = lambda payload: payload["type"] == "template"
    assert app.notify_owner(restaurant(), 12, CUSTOMER, ORDER, 15.0, "de")
    (msg,) = graph.sent
    assert msg["type"] == "text"


def test_notify_reports_total_failure(graph):
    graph.fail_when = lambda payload: True
    assert not app.notify_owner(restaurant(), 12, CUSTOMER, ORDER, 15.0, "de")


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

def test_owner_accepts_with_eta(client, graph):
    order_id = make_order(lang="de")
    answer = send(client, f"kabul {order_id} 30", sender=OWNER)
    assert f"#{order_id} onaylandı (30 dk)" in answer

    order = db.get_order(RID, order_id)
    assert order["status"] == "accepted" and order["eta_minutes"] == 30
    assert order["status_updated_at"]
    (msg,) = graph.to(CUSTOMER)
    assert "30 Minuten" in message_text(msg) and f"#{order_id}" in message_text(msg)


def test_owner_rejects(client, graph):
    order_id = make_order(lang="tr")
    answer = send(client, f"red {order_id}", sender=OWNER)
    assert "reddedildi" in answer
    assert db.get_order(RID, order_id)["status"] == "rejected"
    (msg,) = graph.to(CUSTOMER)
    assert "kabul edemiyor" in message_text(msg)


def test_second_decision_does_not_notify_customer_again(client, graph):
    order_id = make_order()
    send(client, f"kabul {order_id} 20", sender=OWNER)
    answer = send(client, f"red {order_id}", sender=OWNER)
    assert "zaten onaylanmış" in answer
    assert db.get_order(RID, order_id)["status"] == "accepted"
    assert len(graph.to(CUSTOMER)) == 1


def test_owner_without_number_uses_only_pending_order(client, graph):
    order_id = make_order()
    assert f"#{order_id} onaylandı" in send(client, "kabul", sender=OWNER)


def test_owner_without_number_and_several_pending(client, graph):
    first, second = make_order(), make_order()
    answer = send(client, "kabul", sender=OWNER)
    assert f"#{first}, #{second}" in answer
    assert db.pending_order_nos(RID) == [first, second]
    assert graph.to(CUSTOMER) == []


def test_owner_edge_cases(client, graph):
    assert "Bekleyen sipariş yok" in send(client, "kabul", sender=OWNER)
    assert "bulunamadı" in send(client, "kabul 999 30", sender=OWNER)
    assert "Komutlar" in send(client, "merhaba", sender=OWNER)
    order_id = make_order()
    assert "1 ile 240" in send(client, f"kabul {order_id} 0", sender=OWNER)
    assert db.get_order(RID, order_id)["status"] == "new"


def test_owner_is_told_when_customer_message_fails(client, graph):
    order_id = make_order()
    graph.fail_when = lambda payload: payload["to"] == "491701234567"
    answer = send(client, f"kabul {order_id} 30", sender=OWNER)
    assert "lütfen arayın: +491701234567" in answer
    assert db.get_order(RID, order_id)["status"] == "accepted"


def test_owner_messages_never_reach_order_flow(client, graph, fake_claude, monkeypatch):
    # Even when closed: the owner can still answer late orders.
    monkeypatch.setattr(app, "is_within_working_hours", lambda restaurant, now=None: False)
    send(client, "2 Döner", sender="+49 151 12345678")
    assert fake_claude.calls == []


def test_confirmed_order_notifies_owner_with_order_number(client, graph, fake_claude, open_now):
    from test_app import place_order
    place_order(client, fake_claude)
    fake_claude.queue(answer="yes")
    send(client, "ja")
    order_id = db.pending_order_nos(RID)[0]
    (msg,) = graph.to(OWNER)
    assert f"#{order_id}" in message_text(msg)


# --- owner notification accepted by Meta but not delivered --------------------------

def failed_status(wamid, to=OWNER, code=131047):
    from conftest import RESTAURANT_PNID
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": RESTAURANT_PNID},
        "statuses": [{"id": wamid, "status": "failed", "recipient_id": to.lstrip("+"),
                      "errors": [{"code": code}]}]}}]}]}


def test_failed_template_falls_back_to_free_form(client, graph):
    db.update_restaurant(RID, owner_template_name="new_order")
    order_no = make_order()
    assert app.notify_owner(restaurant(), order_no, CUSTOMER, ORDER, 15.0, "de")
    template_wamid = db.get_order(RID, order_no)["owner_wamid"]
    assert db.get_order(RID, order_no)["owner_notice"] == "template"

    client.post("/webhook", json=failed_status(template_wamid))
    last = graph.to(OWNER)[-1]
    assert last["type"] == "text" and f"#{order_no}" in last["text"]["body"]
    assert "ohne Zwiebeln" in last["text"]["body"]
    assert db.get_order(RID, order_no)["owner_notice"] == "text_retry"
    # the same status webhook again changes nothing
    client.post("/webhook", json=failed_status(template_wamid))
    assert len(graph.to(OWNER)) == 2


def test_failed_free_form_marks_owner_unreached(client, graph, caplog):
    order_no = make_order()
    app.notify_owner(restaurant(), order_no, CUSTOMER, ORDER, 15.0, "de")
    wamid = db.get_order(RID, order_no)["owner_wamid"]
    client.post("/webhook", json=failed_status(wamid))
    assert db.get_order(RID, order_no)["owner_notice"] == "failed"
    assert "NOT reached" in caplog.text
    assert len(graph.to(OWNER)) == 1


def test_failed_status_for_customers_and_other_numbers_is_ignored(client, graph):
    client.post("/webhook", json=failed_status("wamid.X", to=CUSTOMER))
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM inbox").fetchone()[0] == 0
