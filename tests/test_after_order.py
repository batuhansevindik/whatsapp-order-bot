"""
What happens to an order around and after the customer's "yes": nothing gets
lost when saving fails or the process dies, an undecided order is followed up,
and the customer can ask about it or cancel it.
"""

import sqlite3
from datetime import timedelta

import pytest

import app
import db
import owner_commands
from conftest import (CUSTOMER, OWNER, RESTAURANT_PNID, RID, add_restaurant, inbound, message_text,
                      post_payload, send)

B_PNID = "200002"


def to_summary(client, fake, **kw):
    fake.queue(add_items=[{"id": 2, "quantity": 2}], address="Kortumstr. 1", wants_checkout=True)
    return send(client, "2 Tavuk Şiş, Kortumstr. 1, das ist alles", **kw)


def place(client, fake, **kw):
    to_summary(client, fake, **kw)
    fake.queue(answer="yes")
    return send(client, "ja", **kw)


def make_due(age: timedelta = None):
    """Let the next follow-up be due now; `age` also makes the orders that old."""
    past = (db._now() - timedelta(seconds=1)).isoformat(timespec="seconds")
    with db.connect() as conn:
        conn.execute("UPDATE orders SET followup_at = ? WHERE followup_at IS NOT NULL", (past,))
        if age:
            conn.execute("UPDATE orders SET created_at = ?",
                         ((db._now() - age).isoformat(timespec="seconds"),))


def texts(graph, phone):
    return [message_text(m) for m in graph.to(phone)]


# --- saving ----------------------------------------------------------------------

@pytest.mark.parametrize("broken", ["before", "during"])
def test_error_while_saving_keeps_the_cart_and_the_retry_saves(client, fake_claude, open_now, graph,
                                                               monkeypatch, broken):
    to_summary(client, fake_claude)
    real, calls = db.save_order, []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            if broken == "during":  # fails after the conversation was deleted in the transaction
                return real(*args, **{**kwargs, "items": [{"menu_item_id": 2, "name": None,
                                                           "quantity": 1, "unit_price": 1}]})
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(db, "save_order", fails_once)
    fake_claude.queue(answer="yes")
    fake_claude.queue(answer="yes")  # the retry interprets the message again
    assert "eingegangen" in send(client, "ja")
    assert len(calls) == 2
    assert db.get_order(RID, 1)["total"] == 25.0 and db.get_order(RID, 2) is None
    assert len(graph.to(OWNER)) == 1


def test_crash_before_telling_the_owner_is_made_good(client, fake_claude, open_now, graph, monkeypatch):
    class Killed(BaseException):
        pass

    def die(*args, **kwargs):
        raise Killed

    to_summary(client, fake_claude)
    fake_claude.queue(answer="yes")
    with monkeypatch.context() as m:
        m.setattr(app, "notify_owner", die)
        with pytest.raises(Killed):
            send(client, "ja")
    assert db.get_order(RID, 1)["status"] == "new" and graph.to(OWNER) == []
    assert app.run_followups() == 0  # not due yet: the order may still be in work
    make_due()
    assert app.run_followups() == 1
    (note,) = texts(graph, OWNER)
    assert "Yeni sipariş #1" in note and "Kortumstr. 1" in note
    # The interrupted "ja" itself is handled again: the customer learns that the order exists.
    with db.connect() as conn:
        conn.execute("UPDATE inbox SET updated_at = '2000-01-01T00:00:00+00:00' WHERE status = 'working'")
    fake_claude.queue(answer="yes")
    app.drain_inbox()
    assert "#1" in texts(graph, CUSTOMER)[-1] and "Willkommen" not in texts(graph, CUSTOMER)[-1]


# --- nobody decides -----------------------------------------------------------------

def test_undecided_order_reminds_owner_once_then_tells_customer(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    assert app.run_followups() == 0
    make_due()
    app.run_followups()
    assert len(graph.to(OWNER)) == 2 and "Hâlâ bekliyor" in texts(graph, OWNER)[-1]
    before = len(graph.to(CUSTOMER))
    make_due()
    app.run_followups()
    assert len(graph.to(CUSTOMER)) == before + 1 and "noch nicht bestätigt" in texts(graph, CUSTOMER)[-1]
    make_due()
    assert app.run_followups() == 0
    assert "onaylandı" in send(client, "kabul 1 30", sender=OWNER)  # still open for the owner


def test_decided_order_is_not_followed_up(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    send(client, "kabul 1 30", sender=OWNER)
    make_due()
    assert app.run_followups() == 0


def test_after_a_long_outage_the_customer_is_told_not_the_owner(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    make_due(age=timedelta(hours=2))
    app.run_followups()
    assert len(graph.to(OWNER)) == 1 and "noch nicht bestätigt" in texts(graph, CUSTOMER)[-1]


def test_followup_is_taken_by_one_worker_and_comes_back_after_a_crash(client, fake_claude, open_now):
    place(client, fake_claude)
    make_due()
    assert db.claim_followup() == (RID, 1, db.FOLLOWUP_REMIND_OWNER)
    assert db.claim_followup() is None  # leased
    make_due()                          # lease over, nothing was finished
    assert db.claim_followup() == (RID, 1, db.FOLLOWUP_REMIND_OWNER)


def test_followup_goes_out_through_the_orders_own_restaurant(client, fake_claude, open_now, graph):
    add_restaurant(slug="b", number="+4923400002", owner="+4915100002", phone_number_id=B_PNID)
    place(client, fake_claude, phone_number_id=B_PNID)
    make_due()
    app.run_followups()
    assert [m["from"] for m in graph.to("+4915100002")] == [B_PNID] * 2
    assert graph.to(OWNER) == []


def test_old_database_gets_followup_columns_without_reminding_old_orders(tmp_path):
    path = str(tmp_path / "v2.db")
    db.init_db(path)
    add_restaurant()
    db.save_order(RID, phone=CUSTOMER, items=[], delivery_address="", customer_note="", total=1,
                  currency="EUR", customer_lang="de")
    with db.connect() as conn:  # back to the schema before the follow-ups
        conn.execute("DROP INDEX idx_orders_followup")
        conn.execute("ALTER TABLE orders DROP COLUMN followup_at")
        conn.execute("ALTER TABLE orders DROP COLUMN followup_step")
        conn.execute("DROP INDEX idx_orders_update_due")
        for name in ("update_kind", "update_due", "update_wamid", "update_notice"):
            conn.execute(f"ALTER TABLE orders DROP COLUMN {name}")
    db.init_db(path)
    assert db.get_order(RID, 1)["followup_at"] is None and db.claim_followup() is None
    assert db.claim_owner_update() is None


# --- "where is my food?" -------------------------------------------------------------

def test_question_after_the_order_gets_its_status(client, fake_claude, open_now):
    place(client, fake_claude)
    fake_claude.queue(off_topic=True)
    assert "#1" in (r := send(client, "Wo bleibt mein Essen?")) and "noch nicht bestätigt" in r
    send(client, "kabul 1 30", sender=OWNER)
    fake_claude.queue(off_topic=True)
    assert "ca. 30 Minuten" in send(client, "Wo bleibt mein Essen?")
    fake_claude.queue(add_items=[{"id": 6, "quantity": 1}])  # a second order still works
    assert "1x Ayran" in send(client, "noch ein Ayran")


def test_status_is_also_given_after_closing(client, fake_claude, open_now, monkeypatch):
    place(client, fake_claude)
    monkeypatch.setattr(app, "is_within_working_hours", lambda restaurant, now=None: False)
    fake_claude.queue(off_topic=True)
    reply = send(client, "Wo bleibt mein Essen?")
    assert "#1" in reply and "geschlossen" in reply


# --- cancelling ------------------------------------------------------------------------

@pytest.mark.parametrize("message, lang", [
    ("stornieren", "de"), ("Bitte stornieren!", "de"), ("Ich möchte meine Bestellung stornieren", "de"),
    ("Abbrechen", "de"), ("iptal", "tr"), ("İptal", "tr"), ("Siparişimi iptal etmek istiyorum", "tr"),
    ("cancel", "en"), ("Please cancel my order.", "en"),
    ("Döner stornieren", None), ("nicht stornieren", None), ("iptal etme", None),
    ("don't cancel", None), ("cancel the Ayran", None), ("meine Bestellung", None), ("", None),
])
def test_parse_cancel(message, lang):
    assert owner_commands.parse_cancel(message) == lang


@pytest.mark.parametrize("word", ["stornieren", "cancel", "iptal"])
def test_cancel_empties_the_cart_in_the_customers_language(client, fake_claude, open_now, word):
    to_summary(client, fake_claude)
    calls = len(fake_claude.calls)
    assert "Warenkorb geleert" in send(client, word)
    assert db.get_flow_state(RID, CUSTOMER) is None and len(fake_claude.calls) == calls


def test_cancelling_a_sent_order_tells_the_owner(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    assert "#1 wurde storniert" in send(client, "stornieren")
    assert db.get_order(RID, 1)["status"] == "cancelled"
    assert "iptal etti" in texts(graph, OWNER)[-1]
    assert "müşteri tarafından iptal" in send(client, "kabul 1 30", sender=OWNER)
    make_due()
    assert app.run_followups() == 0


def test_accepted_order_is_not_reported_as_cancelled(client, fake_claude, open_now):
    place(client, fake_claude)
    send(client, "kabul 1 30", sender=OWNER)
    assert "bereits angenommen" in send(client, "stornieren")
    assert db.get_order(RID, 1)["status"] == "accepted"


def test_cancel_with_an_open_cart_leaves_the_sent_order(client, fake_claude, open_now):
    place(client, fake_claude)
    to_summary(client, fake_claude)
    assert "#1 bleibt bestehen" in send(client, "stornieren")
    assert db.get_order(RID, 1)["status"] == "new"
    assert "#1 wurde storniert" in send(client, "stornieren")


def test_cancel_only_touches_this_restaurant(client, fake_claude, open_now):
    b = add_restaurant(slug="b", number="+4923400002", owner="+4915100002", phone_number_id=B_PNID)
    place(client, fake_claude, phone_number_id=B_PNID)
    send(client, "stornieren")
    assert db.get_order(b, 1)["status"] == "new"


def test_late_failed_status_does_not_resend_a_cancelled_order(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    wamid = db.get_order(RID, 1)["owner_wamid"]
    send(client, "stornieren")
    before = len(graph.to(OWNER))
    payload = inbound(phone_number_id=RESTAURANT_PNID)
    value = payload["entry"][0]["changes"][0]["value"]
    del value["messages"]
    value["statuses"] = [{"id": wamid, "status": "failed", "recipient_id": OWNER[1:]}]
    post_payload(client, payload)
    assert len(graph.to(OWNER)) == before


# --- which variant to remove, as buttons ---------------------------------------------------

def test_unclear_removal_is_asked_with_buttons(client, fake_claude, open_now, graph):
    fake_claude.queue(add_items=[{"id": 7, "quantity": 1, "variant": "Rindfleisch"},
                                 {"id": 7, "quantity": 1, "variant": "Hähnchenfleisch"}])
    send(client, "ein Döner Rind, ein Döner Hähnchen")
    fake_claude.queue(remove_items=[{"id": 7, "quantity": 1}])
    assert "Welche Variante" in send(client, "doch nur einen Döner")
    ids = [b["reply"]["id"] for b in graph.to(CUSTOMER)[-1]["interactive"]["action"]["buttons"]]
    assert ids == ["var:7:0", "var:7:1"]
    reply = send(client, "Hähnchenfleisch", reply_id="var:7:1")
    assert "1x Döner (Rindfleisch)" in reply and "(Hähnchenfleisch)" not in reply


# --- a note or address after the "yes" ------------------------------------------------------

def failed_status(client, wamid):
    payload = inbound(phone_number_id=RESTAURANT_PNID)
    value = payload["entry"][0]["changes"][0]["value"]
    del value["messages"]
    value["statuses"] = [{"id": wamid, "status": "failed", "recipient_id": OWNER[1:]}]
    post_payload(client, payload)


def test_note_after_the_order_reaches_the_kitchen(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    fake_claude.queue(note=["Nussallergie"])
    reply = send(client, "Nussallergie!")
    assert "#1" in reply and "Nussallergie" in reply and "Willkommen" not in reply
    assert db.get_order(RID, 1)["customer_note"] == "Nussallergie"
    told = texts(graph, OWNER)
    assert len(told) == 2 and "DEĞİŞTİ" in told[1] and "ALERJİ: sert kabuklu yemişler" in told[1]
    fake_claude.queue(add_items=[{"id": 2, "quantity": 2}])  # and does not stick to the next cart
    assert "Nussallergie" not in send(client, "noch 2 Tavuk Şiş")


def test_address_after_the_order_keeps_the_old_one_readable(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    for new in ("Kortumstr. 12", "Kortumstr. 13"):
        fake_claude.queue(address=new)
        assert new in send(client, "falsche Hausnummer")
    assert "Adres: Kortumstr. 13 (önceki: Kortumstr. 12)" in texts(graph, OWNER)[-1]
    assert '"Kortumstr. 12"' in fake_claude.calls[-1]["system"][1]["text"]  # shown to Claude for part corrections


def test_change_after_accepting_warns_the_customer(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    send(client, "kabul 1 30", sender=OWNER)
    fake_claude.queue(note=["ohne Zwiebeln"])
    assert "schon in Arbeit" in send(client, "ohne Zwiebeln")
    assert graph.to(OWNER)[-1]["type"] == "text"  # no accept buttons any more


@pytest.mark.parametrize("decision", ["red 1", None])
def test_note_after_a_rejected_or_cancelled_order_is_for_a_new_one(client, fake_claude, open_now, graph, decision):
    place(client, fake_claude)
    send(client, decision, sender=OWNER) if decision else send(client, "stornieren")
    before = len(graph.to(OWNER))
    fake_claude.queue(note=["ohne Zwiebeln"])
    send(client, "ohne Zwiebeln")
    assert db.get_order(RID, 1)["customer_note"] == "" and len(graph.to(OWNER)) == before


def test_same_note_again_costs_no_message(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    for _ in range(2):
        fake_claude.queue(note=["Nussallergie"])
        reply = send(client, "Nussallergie")
    assert "unverändert" in reply and len(graph.to(OWNER)) == 2


def test_note_just_after_closing_reaches_the_kitchen(client, fake_claude, open_now, graph, monkeypatch):
    place(client, fake_claude)
    monkeypatch.setattr(app, "is_within_working_hours", lambda restaurant, now=None: False)
    fake_claude.queue(note=["Nussallergie"])
    assert "#1" in send(client, "Nussallergie!")
    assert "Nussallergie" in texts(graph, OWNER)[-1]


def test_item_and_note_after_the_order_start_a_new_cart(client, fake_claude, open_now, graph):
    place(client, fake_claude)
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}], note=["scharf"], remove_notes=[1])
    assert "Anmerkung: scharf" in send(client, "noch ein Tavuk Şiş, scharf")
    assert db.get_order(RID, 1)["customer_note"] == "" and len(graph.to(OWNER)) == 1


# --- the owner hears about it outside the 24 h window too --------------------------------------

@pytest.fixture
def template(monkeypatch):
    db.update_restaurant(RID, owner_template_name="new_order")


def test_closed_window_cancel_reminder_and_change_are_marked_in_the_template(client, fake_claude, open_now,
                                                                             graph, template):
    place(client, fake_claude)
    make_due()
    app.run_followups()
    fake_claude.queue(note=["Nussallergie"])
    send(client, "Nussallergie")
    send(client, "stornieren")
    told = texts(graph, OWNER)
    assert [m["type"] for m in graph.to(OWNER)] == ["template"] * 4
    assert "HATIRLATMA" not in told[0] and "HATIRLATMA" in told[1]
    assert "DEĞİŞTİ" in told[2] and "Nussallergie" in told[2]
    assert "İPTAL EDİLDİ, hazırlamayın: 2x" in told[3]


def test_failed_cancel_message_is_retried_then_the_customer_is_told(client, fake_claude, open_now, graph, template):
    send(client, "?", sender=OWNER)  # opens the window
    place(client, fake_claude)
    send(client, "stornieren")
    assert graph.to(OWNER)[-1]["type"] == "text"
    failed_status(client, db.get_order(RID, 1)["update_wamid"])
    assert "İPTAL EDİLDİ" in texts(graph, OWNER)[-1]
    before = len(graph.to(CUSTOMER))
    wamid = db.get_order(RID, 1)["update_wamid"]
    failed_status(client, wamid)
    failed_status(client, wamid)  # reported twice, told once
    assert len(graph.to(CUSTOMER)) == before + 1 and "nicht erreicht" in texts(graph, CUSTOMER)[-1]


def test_customer_knows_at_once_when_the_cancel_message_cannot_be_sent(client, fake_claude, open_now, graph,
                                                                       template):
    place(client, fake_claude)
    owner_id = graph.to(OWNER)[0]["to"]
    graph.fail_when = lambda payload: payload["to"] == owner_id
    reply = send(client, "stornieren")
    assert "wurde storniert" in reply and "nicht erreicht" in reply


@pytest.mark.parametrize("message, extraction, mark", [
    ("stornieren", None, "iptal etti"), ("Nussallergie", {"note": ["Nussallergie"]}, "Nussallergie")])
def test_crash_before_telling_the_owner_of_an_update_is_made_good(client, fake_claude, open_now, graph,
                                                                  monkeypatch, message, extraction, mark):
    class Killed(BaseException):
        pass

    def die(*args):
        raise Killed

    place(client, fake_claude)
    with monkeypatch.context() as m:
        m.setattr(app, "tell_owner_update", die)
        if extraction:
            fake_claude.queue(**extraction)
        with pytest.raises(Killed):
            send(client, message)
    assert len(graph.to(OWNER)) == 1 and app.run_followups() == 0
    with db.connect() as conn:
        conn.execute("UPDATE orders SET update_due = ?", ((db._now() - timedelta(seconds=1)).isoformat(),))
    assert app.run_followups() == 1 and app.run_followups() == 0
    assert mark in texts(graph, OWNER)[-1]
