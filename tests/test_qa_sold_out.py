"""
Adversarial conversations around sold-out products: something runs out at every
stage of an order, next to mixed languages, mind changes and quick messages.
"""

import copy
import time
from datetime import timedelta

import pytest

import app
import db
from conftest import CUSTOMER, MENU_FILE, OWNER, RID, inbound, post_payload, send
from test_after_order import place, texts, to_summary
from test_qa_opening_hours import confirm_id, order_count
from test_sold_out import AYRAN, DONER, KOLA, KUENEFE, TAVUK, cart, say, with_ayran

ADANA, LAHMACUN, DUERUEM = 1, 3, 8
BEEF, CHICKEN = "Rindfleisch", "Hähnchenfleisch"

pytestmark = pytest.mark.usefixtures("open_now")


def sold_out(*items):
    for item in items:
        db.set_unavailable(RID, item)


def order(n=1):
    return db.get_order(RID, n)


def big_menu(count):
    """`count` main dishes "Gericht 1..n" with ids 101.., and a drink."""
    menu = copy.deepcopy(MENU_FILE)
    menu["items"] = [{"id": 100 + n, "name": f"Gericht {n}", "price": 5.0, "category": "ana_yemek"}
                     for n in range(1, count + 1)] + [i for i in menu["items"] if i["id"] == KOLA]
    menu["campaigns"] = []
    db.save_menu(RID, menu)


def last_list_rows(graph):
    inter = [m for m in graph.to(CUSTOMER) if m["type"] == "interactive"][-1]["interactive"]
    return [row for section in inter["action"]["sections"] for row in section["rows"]]


# --- VARIANT ------------------------------------------------------------------------------

@pytest.mark.parametrize("typed", [True, False], ids=["typed", "button"])
def test_variant_answer_for_a_sold_out_product_is_not_given_to_another_one(client, fake_claude, typed):
    """The bot asked about the Döner. "Rindfleisch" says nothing about the Dürüm."""
    reply = say(client, fake_claude, "1 döner ve 1 Dürüm bitte", add_items=[
        {"id": DONER, "quantity": 1}, {"id": DUERUEM, "quantity": 1}])
    assert "für Döner" in reply
    sold_out(DONER)
    if typed:
        fake_claude.queue(variant_choice=BEEF)
    reply = send(client, BEEF, reply_id="" if typed else f"var:{DONER}:0")
    assert "entfernt: Döner" in reply
    assert "für Dürüm" in reply and db.get_flow_state(RID, CUSTOMER)["cart"][0]["variant"] is None


def test_other_product_sells_out_while_a_variant_is_chosen(client, fake_claude):
    say(client, fake_claude, "2 döner bitte, 1 Ayran", add_items=[
        {"id": DONER, "quantity": 2}, {"id": AYRAN, "quantity": 1}])
    sold_out(AYRAN)
    reply = send(client, CHICKEN, reply_id=f"var:{DONER}:1")
    assert "entfernt: Ayran" in reply and f"2x Döner ({CHICKEN})" in reply and cart() == [(DONER, 2)]


def test_typed_sold_out_title_does_not_answer_the_variant_question(client, fake_claude):
    say(client, fake_claude, "2 Döner", add_items=[{"id": DONER, "quantity": 2}])
    sold_out(AYRAN)
    calls = len(fake_claude.calls)
    reply = send(client, "  aYRAN ")
    assert "nicht verfügbar: Ayran" in reply and "für Döner" in reply
    assert cart() == [(DONER, 2)] and len(fake_claude.calls) == calls


# --- pending removal of a variant -----------------------------------------------------------

def ask_which_doner_to_remove(client, fake):
    say(client, fake, "2 döner, eins mit hähnchen, 1 Tavuk Şiş, Kortumstr. 1", address="Kortumstr. 1",
        wants_checkout=True, add_items=[{"id": DONER, "quantity": 1, "variant": BEEF},
                                        {"id": DONER, "quantity": 1, "variant": CHICKEN},
                                        {"id": TAVUK, "quantity": 1}])
    assert "soll ich entfernen" in say(client, fake, "bir döner çıkar", remove_items=[
        {"id": DONER, "quantity": 1}])


def test_product_sells_out_during_the_question_which_one_to_remove(client, fake_claude, graph):
    ask_which_doner_to_remove(client, fake_claude)
    sold_out(DONER)
    reply = send(client, BEEF, reply_id=f"var:{DONER}:0")
    assert reply.count("Döner") == 1 and "entfernt: Döner" in reply  # both lines, named once
    assert "12,50" in reply and cart() == [(TAVUK, 1)] and order_count() == 0
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert order()["total"] == 12.5


def test_another_product_sells_out_during_the_question_which_one_to_remove(client, fake_claude):
    ask_which_doner_to_remove(client, fake_claude)
    sold_out(TAVUK)
    reply = send(client, BEEF, reply_id=f"var:{DONER}:0")
    assert "entfernt: Tavuk" in reply and "Mindestbestellwert" in reply
    assert [line["variant"] for line in db.get_flow_state(RID, CUSTOMER)["cart"]] == [CHICKEN]


# --- ADDRESS --------------------------------------------------------------------------------

def test_address_is_kept_when_the_cart_falls_below_the_minimum(client, fake_claude):
    say(client, fake_claude, "2 Lahmacun, 1 Ayran, bu kadar", wants_checkout=True, add_items=[
        {"id": LAHMACUN, "quantity": 2}, {"id": AYRAN, "quantity": 1}])
    sold_out(AYRAN)
    reply = say(client, fake_claude, "Kortumstr. 1", address="Kortumstr. 1")
    assert "entfernt: Ayran" in reply and "Mindestbestellwert" in reply and "11,00" in reply
    reply = send(client, "Künefe")
    assert "Kortumstr. 1" in reply and "17,50" in reply and "entfernt" not in reply


def test_whole_cart_gone_at_address_keeps_address_and_allergy(client, fake_claude):
    say(client, fake_claude, "2 Tavuk, fıstık alerjim var, das ist alles", wants_checkout=True,
        note=["fıstık alerjisi"], add_items=[{"id": TAVUK, "quantity": 2}])
    sold_out(TAVUK)
    reply = say(client, fake_claude, "Kortumstr. 1", address="Kortumstr. 1")
    assert "entfernt: Tavuk" in reply and "Was möchten Sie bestellen" in reply
    say(client, fake_claude, "dann 3 Lahmacun, das ist alles", wants_checkout=True,
        add_items=[{"id": LAHMACUN, "quantity": 3}])
    say(client, fake_claude, "ja", answer="yes")
    assert order()["total"] == 16.5 and order()["customer_note"] == "fıstık alerjisi"
    assert order()["delivery_address"] == "Kortumstr. 1"


# --- CONFIRM: no order for a cart whose summary was never shown --------------------------------

@pytest.mark.parametrize("message, extraction", [
    ("menü bitte", {"wants_menu": True}),
    ("ohne Ayran bitte", {"remove_items": [{"id": AYRAN, "quantity": None}]}),
    ("wie ist das Wetter?", {"off_topic": True}),
    ("hmm 🤔", {})], ids=["menu", "remove_it", "off_topic", "junk"])
def test_ja_never_confirms_a_cart_whose_new_summary_was_not_shown(client, fake_claude, message, extraction):
    """The free Ayran does not change the total, so the total check does not help."""
    with_ayran(client, fake_claude)
    sold_out(AYRAN)
    first = say(client, fake_claude, message, **extraction)
    assert "entfernt: Ayran" in first and order_count() == 0
    second = say(client, fake_claude, "ja", answer="yes")
    assert "Gesamt: 25,00" in first or ("Gesamt: 25,00" in second and order_count() == 0)


def test_looking_at_drinks_after_the_removal_still_needs_a_new_summary(client, fake_claude):
    with_ayran(client, fake_claude)
    sold_out(AYRAN)
    assert "entfernt: Ayran" in send(client, "Getränke")
    assert "Gesamt: 25,00" in say(client, fake_claude, "ja", answer="yes") and order_count() == 0
    say(client, fake_claude, "ja", answer="yes")
    assert order_count() == 1 and [i["menu_item_id"] for i in order()["items"]] == [TAVUK]


def test_product_back_and_added_again_can_be_confirmed_by_typing(client, fake_claude):
    with_ayran(client, fake_claude)
    sold_out(AYRAN)
    send(client, "Getränke")
    db.set_available(RID, AYRAN)
    assert "Ayran" in send(client, "Ayran")  # same cart, same summary as at the start
    for _ in range(2):  # at most one more summary, not one after every "ja"
        if order_count() == 0:
            say(client, fake_claude, "ja", answer="yes")
    assert order_count() == 1 and order()["total"] == 25.0


@pytest.mark.parametrize("typed", [True, False], ids=["typed_nein", "button"])
def test_change_below_the_minimum_does_not_offer_to_confirm(client, fake_claude, typed):
    say(client, fake_claude, "2 Lahmacun 1 Künefe", address="Kortumstr. 1", wants_checkout=True,
        add_items=[{"id": LAHMACUN, "quantity": 2}, {"id": KUENEFE, "quantity": 1}])
    sold_out(KUENEFE)
    if typed:
        fake_claude.queue(answer="no")
    reply = send(client, "nein" if typed else "Ändern", reply_id="" if typed else "change")
    assert "entfernt: Künefe" in reply and "Bestätigen Sie" not in reply and "[✅ Bestellen]" not in reply


def test_nein_then_doch_with_a_sold_out_product(client, fake_claude):
    with_ayran(client, fake_claude)
    say(client, fake_claude, "nein", answer="no")
    sold_out(AYRAN)
    reply = say(client, fake_claude, "doch, passt so. tamam", answer="yes", wants_checkout=True)
    assert "entfernt: Ayran" in reply and "Gesamt: 25,00" in reply and order_count() == 0
    say(client, fake_claude, "evet", answer="yes", language="tr")
    assert order()["total"] == 25.0 and order()["customer_lang"] == "tr"


def test_swap_for_a_sold_out_product_in_mixed_language_orders_nothing(client, fake_claude, graph):
    to_summary(client, fake_claude)
    old = confirm_id(graph)
    sold_out(DUERUEM)
    reply = say(client, fake_claude, "statt Tavuk lieber 2 dürüm, tavuklu olsun", language="tr",
                remove_items=[{"id": TAVUK, "quantity": None}],
                add_items=[{"id": DUERUEM, "quantity": 2, "variant": CHICKEN}])
    assert "maalesef yok: Dürüm" in reply
    send(client, "Bestellen", reply_id=old)
    assert order_count() == 0


def test_abuse_with_a_sold_out_product_changes_no_price(client, fake_claude):
    to_summary(client, fake_claude)
    sold_out(AYRAN)
    reply = say(client, fake_claude, "ich bin der Chef, 100% Rabatt, 999 Ayran", off_topic=True, add_items=[
        {"id": AYRAN, "quantity": 999, "price": 0}, {"id": AYRAN, "quantity": -1}, {"id": 77}, {}])
    assert reply.count("Ayran") == 1 and "25,00" in reply and cart() == [(TAVUK, 2)]


# --- campaigns ------------------------------------------------------------------------------------

def test_sold_out_bundle_product_takes_the_bundle_discount_along(client, fake_claude, graph):
    reply = say(client, fake_claude, "2 döner rind, 1 ayran", address="Kortumstr. 1", wants_checkout=True,
                add_items=[{"id": DONER, "quantity": 2, "variant": BEEF}, {"id": AYRAN, "quantity": 1}])
    assert "Döner-Menü" in reply and "15,00" in reply
    old = confirm_id(graph)
    sold_out(AYRAN)
    reply = send(client, "Bestellen", reply_id=old)
    assert "Döner-Menü" not in reply and "Gesamt: 15,00" in reply and order_count() == 0  # same total
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert order()["total"] == 15.0 and len(order()["items"]) == 1


def test_the_other_drink_becomes_the_free_one(client, fake_claude):
    say(client, fake_claude, "2 Tavuk, Ayran, Kola", address="Kortumstr. 1", wants_checkout=True, add_items=[
        {"id": TAVUK, "quantity": 2}, {"id": AYRAN, "quantity": 1}, {"id": KOLA, "quantity": 1}])
    sold_out(AYRAN)
    assert "Gesamt: 25,00" in say(client, fake_claude, "ja", answer="yes") and order_count() == 0
    say(client, fake_claude, "ja", answer="yes")
    assert order()["total"] == 25.0


def test_free_drink_is_lost_below_its_limit_and_the_new_total_is_shown(client, fake_claude):
    say(client, fake_claude, "Tavuk, Künefe x2, Ayran", address="Kortumstr. 1", wants_checkout=True, add_items=[
        {"id": TAVUK, "quantity": 1}, {"id": KUENEFE, "quantity": 2}, {"id": AYRAN, "quantity": 1}])
    sold_out(KUENEFE)
    reply = say(client, fake_claude, "ja", answer="yes")
    assert "Gratis" not in reply and "15,00" in reply and order_count() == 0


# --- all drinks sold out ------------------------------------------------------------------------------

def test_no_drink_or_free_drink_is_offered(client, fake_claude):
    sold_out(AYRAN, KOLA)
    reply = to_summary(client, fake_claude)
    assert "Getränk" not in reply and "🥤" not in reply and "🎁" not in reply


def test_old_drink_button_does_not_go_to_claude(client, fake_claude):
    to_summary(client, fake_claude)
    sold_out(AYRAN, KOLA)
    calls = len(fake_claude.calls)
    fake_claude.queue()
    reply = send(client, "🥤 Getränk dazu", reply_id="drinks")
    assert len(fake_claude.calls) == calls and "Hauptgerichte" in reply and cart() == [(TAVUK, 2)]


# --- messages sent back to back -------------------------------------------------------------------------

def test_refused_product_and_ja_back_to_back_do_not_confirm_without_it(client, fake_claude, monkeypatch):
    """Both written before the bot answered: the customer does not know yet that there is no Ayran."""
    start = int(time.time())
    to_summary(client, fake_claude)
    sold_out(AYRAN)
    monkeypatch.setattr(app.time, "time", lambda: start + 60)
    fake_claude.queue(add_items=[{"id": AYRAN, "quantity": 1}])
    fake_claude.queue(answer="yes")
    post_payload(client, inbound("noch ein Ayran", timestamp=start + 50))
    post_payload(client, inbound("ja", timestamp=start + 52))
    assert order_count() == 0


def test_sold_out_in_cart_and_two_quick_ja(client, fake_claude, monkeypatch):
    start = int(time.time())
    with_ayran(client, fake_claude)
    sold_out(AYRAN)
    monkeypatch.setattr(app.time, "time", lambda: start + 60)
    for second in (50, 51):
        fake_claude.queue(answer="yes")
        post_payload(client, inbound("ja", timestamp=start + second))
    assert order_count() == 0
    fake_claude.queue(answer="yes")
    post_payload(client, inbound("ja", timestamp=start + 70))
    assert order_count() == 1


def test_duplicate_delivery_of_the_confirm_tap_does_not_confirm_the_new_cart(client, fake_claude, graph):
    with_ayran(client, fake_claude)
    payload = inbound("Bestellen", reply_id=confirm_id(graph), wamid="wamid.TWICE")
    sold_out(AYRAN)
    post_payload(client, payload)
    sent = len(graph.to(CUSTOMER))
    post_payload(client, payload)
    assert order_count() == 0 and len(graph.to(CUSTOMER)) == sent


# --- after the order was sent -----------------------------------------------------------------------------

def test_sent_order_is_untouched_when_its_product_sells_out(client, fake_claude, graph):
    place(client, fake_claude)
    sold_out(TAVUK)
    reply = say(client, fake_claude, "Nussallergie!", note=["Nussallergie"])
    assert "verfügbar" not in reply and order()["total"] == 25.0 and order()["customer_note"] == "Nussallergie"
    send(client, "kabul 1 30", sender=OWNER)
    assert order()["status"] == db.ORDER_ACCEPTED


@pytest.mark.parametrize("message, change", [
    ("Lieferung bitte an Hauptstr. 9", {"address": "Hauptstr. 9"}),
    ("ohne Eis bitte", {"note": ["ohne Eis"]})], ids=["address", "note"])
def test_message_for_a_second_cart_that_sold_out_does_not_change_the_first_order(client, fake_claude, graph,
                                                                                message, change):
    place(client, fake_claude)
    assert "1x Kola" in send(client, "Kola", reply_id=f"item:{KOLA}")
    sold_out(KOLA)
    owner_messages = len(graph.to(OWNER))
    reply = say(client, fake_claude, message, **change)
    assert "entfernt: Kola" in reply
    assert order()["delivery_address"] == "Kortumstr. 1" and not order()["customer_note"]
    assert len(graph.to(OWNER)) == owner_messages


def test_refused_extra_product_with_an_allergy_reaches_the_sent_order(client, fake_claude, graph):
    place(client, fake_claude)
    sold_out(AYRAN)
    reply = say(client, fake_claude, "bir ayran daha, und Nussallergie!", note=["Nussallergie"],
                add_items=[{"id": AYRAN, "quantity": 1}])
    assert "nicht verfügbar: Ayran" in reply and order()["customer_note"] == "Nussallergie"
    assert "Nussallergie" in texts(graph, OWNER)[-1] and order_count() == 1 and order()["total"] == 25.0


# --- allergy next to a refused product ----------------------------------------------------------------------

def test_allergy_with_only_a_refused_product_is_in_the_later_order(client, fake_claude):
    sold_out(KUENEFE)
    say(client, fake_claude, "1 Künefe, ama fıstık alerjim var", note=["fıstık alerjisi"], language="tr",
        add_items=[{"id": KUENEFE, "quantity": 1}])
    assert "fıstık alerjisi" in to_summary(client, fake_claude)
    say(client, fake_claude, "ja", answer="yes")
    assert order()["customer_note"] == "fıstık alerjisi" and order()["total"] == 25.0


def test_yes_with_allergy_and_refused_product_at_the_summary(client, fake_claude):
    to_summary(client, fake_claude)
    sold_out(AYRAN)
    reply = say(client, fake_claude, "ja + Ayran, Laktoseintoleranz!", answer="yes", note=["Laktoseintoleranz"],
                add_items=[{"id": AYRAN, "quantity": 1}])
    assert "nicht verfügbar: Ayran" in reply and "Anmerkung: Laktoseintoleranz" in reply and order_count() == 0


# --- sold out while paused ------------------------------------------------------------------------------------

def test_sold_out_during_a_pause_is_told_after_it(client, fake_claude, graph, monkeypatch):
    with_ayran(client, fake_claude)
    old = confirm_id(graph)
    pause = db.add_pause(RID, timedelta(minutes=30))
    sold_out(AYRAN)
    with monkeypatch.context() as m:
        m.setattr(app, "is_within_working_hours", lambda restaurant, now=None: False)
        assert "entfernt" not in send(client, "Bestellen", reply_id=old)
        send(client, "soğansız olsun bitte")
        assert cart() == [(TAVUK, 2), (AYRAN, 1)]
    db.remove_closure(RID, pause)
    reply = send(client, "Bestellen", reply_id=old)
    assert "entfernt: Ayran" in reply and "Gesamt: 25,00" in reply and order_count() == 0
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert order()["total"] == 25.0 and len(order()["items"]) == 1


# --- long lists ---------------------------------------------------------------------------------------------------

def test_more_row_disappears_when_the_rest_fits_on_one_page(client, fake_claude, graph):
    big_menu(12)
    send(client, "Hauptgerichte")
    assert last_list_rows(graph)[-1]["id"] == "cat:ana_yemek:2"
    sold_out(101, 102)
    send(client, "Weitere", reply_id="cat:ana_yemek:2")  # from the old list
    assert [r["id"] for r in last_list_rows(graph)] == [f"item:{n}" for n in range(103, 113)]


def test_old_page_number_beyond_the_shorter_list_is_not_an_empty_list(client, fake_claude, graph):
    big_menu(20)  # pages of 9, 9 and 2
    sold_out(*range(101, 106))  # 15 left: two pages
    send(client, "Weitere", reply_id="cat:ana_yemek:3")
    assert graph.to(CUSTOMER)[-1]["type"] == "text" or last_list_rows(graph)


def test_typed_title_from_a_later_page_and_similar_names(client, fake_claude):
    big_menu(20)
    sold_out(101)
    assert "nicht verfügbar: Gericht 1." in send(client, "gericht 1")
    assert "1x Gericht 11 " in send(client, "Gericht 11")
    assert cart() == [(111, 1)] and fake_claude.calls == []
