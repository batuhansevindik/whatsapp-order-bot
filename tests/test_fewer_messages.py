"""
Fewer messages per order: every answer is one message with the taps that fit
(cart list with "complete order", variant buttons, summary buttons), and the
owner decides with one tap. Each outgoing message costs money once a number
is past Meta's 1,000 free service messages per month.
"""

import copy

import pytest

import app
import db
import menu_lists
import order_flow
from conftest import (CUSTOMER, MENU_FILE, OWNER, RESTAURANT_PNID, RID, add_restaurant,
                      message_text, restaurant, send)


def rows(payload):
    return [r for section in payload["interactive"]["action"]["sections"] for r in section["rows"]]


def button_ids(payload):
    return [b["reply"]["id"] for b in payload["interactive"]["action"]["buttons"]]


def last_to(graph, phone=CUSTOMER):
    return graph.to(phone)[-1]


def confirm_id(graph):
    return next(i for i in button_ids(last_to(graph)) if i.startswith("confirm:"))


def test_tap_only_order_needs_six_customer_messages_and_one_claude_call(
        client, fake_claude, open_now, graph):
    fake_claude.queue(off_topic=True)
    send(client, "Hallo")                                   # 1: greeting + categories
    send(client, "Hauptgerichte", reply_id="cat:ana_yemek")  # 2: products
    send(client, "Tavuk Şiş", reply_id="item:2")             # 3: cart + checkout + categories
    cart = last_to(graph)
    assert rows(cart)[0]["id"] == "checkout" and "Tavuk Şiş" in cart["interactive"]["body"]["text"]
    send(client, "✅", reply_id="checkout")                  # 4: address question
    assert "Lieferadresse" in message_text(last_to(graph))
    fake_claude.queue(address="Hauptstr. 1")
    send(client, "Hauptstr. 1")                              # 5: summary with buttons
    assert button_ids(last_to(graph))[1:] == ["drinks", "change"]
    send(client, "✅", reply_id=confirm_id(graph))           # 6: thank you
    assert db.get_order(RID, 1)["total"] == 12.5
    assert len(graph.to(CUSTOMER)) == 6
    assert len(fake_claude.calls) == 2  # "Hallo" and the address; every tap skips Claude
    assert len(graph.to(OWNER)) == 1


def test_variant_is_chosen_with_a_button(client, fake_claude, open_now, graph):
    send(client, "Döner", reply_id="item:7")
    question = last_to(graph)
    assert question["interactive"]["type"] == "button"
    assert button_ids(question) == ["var:7:0", "var:7:1"]
    send(client, "Hähnchenfleisch", reply_id="var:7:1")
    assert db.get_flow_state(RID, CUSTOMER)["cart"] == [{"id": 7, "qty": 1, "variant": "Hähnchenfleisch", "was": None}]
    assert fake_claude.calls == []


def test_unknown_variant_tap_is_ignored(client, fake_claude, open_now):
    send(client, "Döner", reply_id="item:7")
    assert menu_lists.parse_selection(restaurant().menu, "var:7:9") is None
    assert menu_lists.parse_selection(restaurant().menu, "var:x") is None


def to_summary(client, fake_claude):
    send(client, "Tavuk Şiş", reply_id="item:2")
    send(client, "✅", reply_id="checkout")
    fake_claude.queue(address="Hauptstr. 1")
    send(client, "Hauptstr. 1")


def test_old_confirm_button_never_confirms_a_changed_cart(client, fake_claude, open_now, graph):
    to_summary(client, fake_claude)
    old_confirm = confirm_id(graph)
    send(client, "🥤", reply_id="drinks")                    # drinks list
    assert rows(last_to(graph))[0]["id"] == "item:6"
    send(client, "Ayran", reply_id="item:6")                 # summary again, new total
    assert "15,00 €" in message_text(last_to(graph))
    new_confirm = confirm_id(graph)
    assert new_confirm != old_confirm

    reply = send(client, "✅", reply_id=old_confirm)         # stale tap
    assert "geändert" in reply and "15,00 €" in reply
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0

    send(client, "✅", reply_id=confirm_id(graph))
    assert db.get_order(RID, 1)["total"] == 15.0


def test_change_button_goes_back(client, fake_claude, open_now, graph):
    to_summary(client, fake_claude)
    assert "ändern" in send(client, "✏️", reply_id="change")
    assert db.get_flow_state(RID, CUSTOMER)["stage"] == "CART"


def test_note_typed_at_summary_is_added(client, fake_claude, open_now, graph):
    to_summary(client, fake_claude)
    fake_claude.queue(note="ohne Zwiebeln")
    reply = send(client, "ohne Zwiebeln bitte")
    assert "Anmerkung: ohne Zwiebeln" in reply
    assert last_to(graph)["interactive"]["type"] == "button"
    assert "note for the kitchen" in fake_claude.calls[-1]["system"][1]["text"]
    send(client, "✅", reply_id=confirm_id(graph))
    assert db.get_order(RID, 1)["customer_note"] == "ohne Zwiebeln"


def test_no_drink_button_when_cart_has_a_drink(client, fake_claude, open_now, graph):
    send(client, "Tavuk Şiş", reply_id="item:2")
    send(client, "Ayran", reply_id="item:6")
    send(client, "✅", reply_id="checkout")
    fake_claude.queue(address="Hauptstr. 1")
    send(client, "Hauptstr. 1")
    assert "drinks" not in button_ids(last_to(graph))


def test_cart_list_stays_within_ten_rows():
    menu = copy.deepcopy(MENU_FILE)
    menu["items"] += [{"id": 100 + n, "name": f"X{n}", "price": 1, "category": f"c{n}"}
                      for n in range(12)]
    spec = menu_lists.category_list(menu, "de", body="Warenkorb", checkout=True)
    total = sum(len(s["rows"]) for s in spec["sections"])
    assert total <= 10
    assert spec["sections"][0]["rows"][0]["id"] == "checkout"
    assert spec["sections"][1]["rows"][-1]["id"] == "cats:2"  # the rest on the next page


# --- owner ------------------------------------------------------------------------

def confirm_order(client, fake_claude, graph):
    to_summary(client, fake_claude)
    send(client, "✅", reply_id=confirm_id(graph))
    return db.pending_order_nos(RID)[-1]


def test_owner_gets_buttons_inside_the_24h_window(client, fake_claude, open_now, graph):
    send(client, "merhaba", sender=OWNER)   # the owner wrote today
    order_no = confirm_order(client, fake_claude, graph)
    note = last_to(graph, OWNER)
    assert note["type"] == "interactive"
    assert button_ids(note) == [f"acc:{order_no}:30", f"acc:{order_no}:45", f"rej:{order_no}"]
    assert db.get_order(RID, order_no)["owner_notice"] == "text"

    answer = send(client, "✅ Kabul 30 dk", sender=OWNER, reply_id=f"acc:{order_no}:30")
    assert answer == ""  # the tap itself shows in the chat: no extra message
    order = db.get_order(RID, order_no)
    assert order["status"] == "accepted" and order["eta_minutes"] == 30
    assert "30 Minuten" in message_text(last_to(graph))


def test_owner_reject_button(client, fake_claude, open_now, graph):
    send(client, "merhaba", sender=OWNER)
    order_no = confirm_order(client, fake_claude, graph)
    send(client, "❌", sender=OWNER, reply_id=f"rej:{order_no}")
    assert db.get_order(RID, order_no)["status"] == "rejected"


def test_template_outside_the_window(client, fake_claude, open_now, graph):
    db.update_restaurant(RID, owner_template_name="new_order")
    order_no = confirm_order(client, fake_claude, graph)
    assert last_to(graph, OWNER)["type"] == "template"
    assert db.get_order(RID, order_no)["owner_notice"] == "template"


def test_window_expires(monkeypatch):
    from datetime import datetime, timedelta, timezone
    db.touch_owner(RID)
    r = restaurant()
    assert app.owner_window_open(r)
    later = datetime.now(timezone.utc) + timedelta(hours=23, minutes=45)
    assert not app.owner_window_open(r, now=later)


def test_failed_buttons_message_falls_back_to_template(client, fake_claude, open_now, graph):
    from test_owner import failed_status
    db.update_restaurant(RID, owner_template_name="new_order")
    send(client, "merhaba", sender=OWNER)
    order_no = confirm_order(client, fake_claude, graph)
    client.post("/webhook", json=failed_status(db.get_order(RID, order_no)["owner_wamid"]))
    assert last_to(graph, OWNER)["type"] == "template"
    assert db.get_order(RID, order_no)["owner_notice"] == "template_retry"


def test_panel_setting_still_notifies_owner_until_a_panel_exists(client, fake_claude, open_now,
                                                                  graph):
    db.update_restaurant(RID, owner_notify="panel")  # e.g. set by hand in the DB
    order_no = confirm_order(client, fake_claude, graph)
    assert graph.to(OWNER) != []
    assert db.get_order(RID, order_no)["owner_notice"] in ("text", "template")


def test_owner_button_of_another_restaurant_does_nothing(client, graph):
    b = add_restaurant(slug="b", number="+4930123456", owner="+4915199999999",
                       phone_number_id="200002")
    db.save_order(b, phone=CUSTOMER, items=[], delivery_address="", customer_note="", total=1,
                  currency="EUR", customer_lang="de")
    answer = send(client, "✅", sender=OWNER, reply_id="acc:1:30")  # A's owner, A's chat
    assert "bulunamadı" in answer
    assert db.get_order(b, 1)["status"] == "new"


def test_admin_owner_notify_setting():
    import admin
    admin.main(["set", "--slug", "test", "owner_notify=whatsapp"])
    assert restaurant().owner_notify == "whatsapp"
    with pytest.raises(SystemExit):  # no panel yet: orders would go unseen
        admin.main(["set", "--slug", "test", "owner_notify=panel"])
    with pytest.raises(SystemExit):
        admin.main(["set", "--slug", "test", "owner_notify=sms"])


# --- red-team review fixes -------------------------------------------------

def test_typed_yes_sent_before_the_new_summary_does_not_confirm(client, fake_claude, open_now,
                                                                graph):
    import time
    from conftest import inbound, post_payload
    to_summary(client, fake_claude)
    # "noch eine Tavuk Şiş" and "ja" typed back to back, before the new summary arrived.
    now = int(time.time())
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    post_payload(client, inbound("noch eine Tavuk Şiş", timestamp=now))
    fake_claude.queue(answer="yes")
    post_payload(client, inbound("ja", timestamp=now))
    assert db.get_order(RID, 1) is None
    assert "Ihre Bestellung" in message_text(last_to(graph))
    # A "ja" written after the new summary confirms it, with both lines.
    fake_claude.queue(answer="yes")
    send(client, "ja")
    assert db.get_order(RID, 1)["total"] == 25.0


def test_typed_yes_after_the_summary_confirms(client, fake_claude, open_now, graph):
    to_summary(client, fake_claude)
    fake_claude.queue(answer="yes")
    send(client, "ja")
    assert db.get_order(RID, 1) is not None


def test_long_summary_drops_hints_but_keeps_buttons_and_total(client, fake_claude, open_now,
                                                              graph):
    to_summary(client, fake_claude)
    fake_claude.queue(address="Hauptstraße 1, Hinterhaus, " + "sehr lange Wegbeschreibung " * 30)
    send(client, "neue Adresse")
    body = last_to(graph)["interactive"]["body"]["text"]
    assert "Gesamt:" in body and not body.endswith("…")


def test_too_long_summary_is_sent_as_text_with_the_total(client, fake_claude, open_now, graph):
    to_summary(client, fake_claude)
    fake_claude.queue(address="Hauptstraße 1, Hinterhaus, " + "sehr lange Wegbeschreibung " * 40)
    send(client, "neue Adresse")
    summary = last_to(graph)
    assert summary["type"] == "text" and "Gesamt:" in summary["text"]["body"]


def test_variant_titles_are_cut_and_unique():
    menu = {"items": [{"id": 1, "name": "X", "price": 5, "category": "a",
                       "variants": ["Hähnchen mit Käse groß", "Hähnchen mit Käse klein"]}]}
    choice = menu_lists.variant_choice(menu, 1, "Welche?", "de")
    titles = [b["title"] for b in choice["buttons"]]
    assert len(set(titles)) == 2 and all(len(t) <= menu_lists.BUTTON_MAX for t in titles)
    menu["items"][0]["variants"] = [f"V{n}" for n in range(12)]
    assert menu_lists.variant_choice(menu, 1, "Welche?", "de") == {"body": "Welche?"}


def test_text_fallback_of_the_cart_says_how_to_check_out(client, fake_claude, open_now, graph):
    graph.fail_when = lambda payload: payload["type"] == "interactive"
    send(client, "Tavuk Şiş", reply_id="item:2")
    assert "bu kadar" in message_text(last_to(graph))  # first tap: language guess is TR


def test_category_pages_keep_the_checkout_row_when_the_cart_has_items(client, fake_claude,
                                                                      open_now, graph):
    send(client, "Tavuk Şiş", reply_id="item:2")
    send(client, "Menü", reply_id="cats:1")
    assert rows(last_to(graph))[0]["id"] == "checkout"


def test_owner_tap_gets_no_extra_message_but_errors_do(client, fake_claude, open_now, graph):
    send(client, "merhaba", sender=OWNER)
    order_no = confirm_order(client, fake_claude, graph)
    before = len(graph.to(OWNER))
    send(client, "❌", sender=OWNER, reply_id=f"rej:{order_no}")
    assert len(graph.to(OWNER)) == before
    answer = send(client, "❌", sender=OWNER, reply_id=f"rej:{order_no}")
    assert answer  # already decided: the owner is told
