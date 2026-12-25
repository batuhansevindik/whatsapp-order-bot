"""Sold-out products: hidden, refused, and taken out of open carts."""

import copy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import admin
import db
import menu_lists
import order_flow
from conftest import CUSTOMER, MENU_FILE, RID, restaurant, send
from opening_hours import Schedule
from test_after_order import place, to_summary
from test_qa_opening_hours import confirm_id, order_count

BERLIN = ZoneInfo("Europe/Berlin")
DONER, AYRAN, KOLA, TAVUK, KUENEFE = 7, 6, 9, 2, 5

pytestmark = pytest.mark.usefixtures("open_now")


def say(client, fake, message, **extraction):
    fake.queue(**extraction)
    return send(client, message)


def cart():
    return [(line["id"], line["qty"]) for line in db.get_flow_state(RID, CUSTOMER)["cart"]]


# --- what is offered ------------------------------------------------------------------

def test_lists_leave_it_out_and_an_empty_category_disappears(client, fake_claude):
    db.set_unavailable(RID, AYRAN)
    db.set_unavailable(RID, KUENEFE)  # the only dessert
    menu = restaurant().menu
    assert "Ayran" not in order_flow.format_menu(menu, "de") and "Kola" in order_flow.format_menu(menu, "de")
    assert "Ayran" not in menu_lists.category_text(menu, "icecek", "de")
    drinks = send(client, "Getränke", reply_id="cat:icecek")
    assert "Kola" in drinks and "Ayran" not in drinks
    categories = send(client, "Desserts", reply_id="cat:tatli")  # tapped in an old list
    assert "Getränke" in categories and "Desserts" not in categories and fake_claude.calls == []


def test_prompt_stays_the_same_so_the_cache_is_kept():
    before = order_flow.build_menu_prompt(restaurant().menu)
    db.set_unavailable(RID, AYRAN)
    assert order_flow.build_menu_prompt(restaurant().menu) == before


def test_summary_offers_only_drinks_that_are_there(client, fake_claude):
    db.set_unavailable(RID, AYRAN)
    reply = to_summary(client, fake_claude)
    assert "Kola" in reply and "Ayran" not in reply
    db.set_unavailable(RID, KOLA)
    assert not order_flow.offers_drink(restaurant().menu, order_flow.Session())


# --- asking for it ----------------------------------------------------------------------

@pytest.mark.parametrize("item_id", [AYRAN, str(AYRAN)])
def test_typed_product_is_refused_and_the_rest_is_added(client, fake_claude, item_id):
    db.set_unavailable(RID, AYRAN)
    reply = say(client, fake_claude, "2 Tavuk und 1 Ayran", add_items=[
        {"id": TAVUK, "quantity": 2}, {"id": item_id, "quantity": 1}])
    assert reply.startswith("Im Moment leider nicht verfügbar: Ayran.") and "2x Tavuk" in reply
    assert cart() == [(TAVUK, 2)]


def test_tap_in_an_old_list_is_refused_without_claude(client, fake_claude):
    db.set_unavailable(RID, AYRAN)
    assert "nicht verfügbar: Ayran" in send(client, "Ayran", reply_id=f"item:{AYRAN}")
    assert cart() == [] and fake_claude.calls == []


@pytest.mark.parametrize("lang, words", [("tr", "Şu an maalesef yok: Ayran"), ("en", "not available right now: Ayran")])
def test_notice_in_the_customers_language(client, fake_claude, lang, words):
    db.set_unavailable(RID, AYRAN)
    assert words in say(client, fake_claude, "1 ayran + ?", add_items=[{"id": AYRAN, "quantity": 1}], language=lang)


def test_yes_and_a_sold_out_drink_does_not_confirm(client, fake_claude):
    to_summary(client, fake_claude)
    db.set_unavailable(RID, AYRAN)
    reply = say(client, fake_claude, "ja, und noch ein Ayran", answer="yes",
                add_items=[{"id": AYRAN, "quantity": 1}])
    assert "nicht verfügbar: Ayran" in reply and "25,00" in reply and order_count() == 0
    say(client, fake_claude, "ja", answer="yes")
    assert order_count() == 1


# --- it sells out while it is in the cart ---------------------------------------------------

def with_ayran(client, fake):
    return say(client, fake, "2 Tavuk, 1 Ayran, Kortumstr. 1, das ist alles", address="Kortumstr. 1",
               add_items=[{"id": TAVUK, "quantity": 2}, {"id": AYRAN, "quantity": 1}], wants_checkout=True)


@pytest.mark.parametrize("typed", [True, False], ids=["typed_ja", "button"])
def test_confirming_shows_a_new_summary_first(client, fake_claude, graph, typed):
    assert "27,50" in with_ayran(client, fake_claude)
    button = confirm_id(graph)
    db.set_unavailable(RID, AYRAN)
    if typed:
        fake_claude.queue(answer="yes")
    reply = send(client, "ja" if typed else "Bestellen", reply_id="" if typed else button)
    assert reply.startswith("Nicht mehr verfügbar und aus dem Warenkorb entfernt: Ayran.")
    assert "25,00" in reply and order_count() == 0
    reply = send(client, "Bestellen", reply_id=confirm_id(graph))
    assert "entfernt" not in reply and db.get_order(RID, 1)["total"] == 25.0


def test_a_note_in_that_message_is_kept(client, fake_claude):
    with_ayran(client, fake_claude)
    db.set_unavailable(RID, AYRAN)
    reply = say(client, fake_claude, "Achtung, Nussallergie!", note=["Nussallergie"])
    assert "entfernt: Ayran" in reply and "Anmerkung: Nussallergie" in reply
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["customer_note"] == "Nussallergie"


def test_a_failed_message_tells_it_again_next_time(client, fake_claude):
    with_ayran(client, fake_claude)
    db.set_unavailable(RID, AYRAN)
    fake_claude.replies.append(RuntimeError("down"))
    send(client, "ja")
    assert "entfernt: Ayran" in say(client, fake_claude, "ja", answer="yes") and order_count() == 0


@pytest.mark.parametrize("typed", [True, False], ids=["typed_ja", "button"])
def test_the_whole_cart_sold_out(client, fake_claude, graph, typed):
    to_summary(client, fake_claude)
    button = confirm_id(graph)
    db.set_unavailable(RID, TAVUK)
    if typed:
        fake_claude.queue(answer="yes")
    reply = send(client, "ja" if typed else "Bestellen", reply_id="" if typed else button)
    assert "entfernt: Tavuk" in reply and "Was möchten Sie bestellen" in reply and "bestätigen" not in reply
    assert cart() == [] and order_count() == 0


def test_below_the_minimum_afterwards(client, fake_claude, graph):
    say(client, fake_claude, "1 Tavuk 1 Künefe", address="Kortumstr. 1", wants_checkout=True,
        add_items=[{"id": KUENEFE, "quantity": 1}, {"id": 3, "quantity": 2}])
    button = confirm_id(graph)
    db.set_unavailable(RID, KUENEFE)
    reply = send(client, "Bestellen", reply_id=button)
    assert "entfernt: Künefe" in reply and "Mindestbestellwert" in reply and "geändert" not in reply


def test_waiting_for_a_variant_of_it(client, fake_claude):
    say(client, fake_claude, "2 Döner", add_items=[{"id": DONER, "quantity": 2}])
    db.set_unavailable(RID, DONER)
    assert "entfernt: Döner" in send(client, "Rindfleisch", reply_id=f"var:{DONER}:0") and cart() == []


def test_sold_out_while_claude_reads_the_ja(client, fake_claude, monkeypatch):
    """Marked between loading the menu and saving the order."""
    import app
    with_ayran(client, fake_claude)
    interpret = app.interpret

    def slow(*args):
        db.set_unavailable(RID, AYRAN)
        return interpret(*args)
    monkeypatch.setattr(app, "interpret", slow)
    reply = say(client, fake_claude, "ja", answer="yes")
    assert "entfernt: Ayran" in reply and "Gesamt: 25,00" in reply and order_count() == 0
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == 25.0


@pytest.mark.parametrize("change, column, value", [
    ({"address": "Hauptstr. 9"}, "delivery_address", "Hauptstr. 9"),
    ({"note": ["bei Müller klingeln"]}, "customer_note", "bei Müller klingeln")])
def test_change_of_the_sent_order_next_to_a_refused_product(client, fake_claude, change, column, value):
    place(client, fake_claude)
    db.set_unavailable(RID, AYRAN)
    reply = say(client, fake_claude, "please change it, and one more ayran", language="en",
                add_items=[{"id": AYRAN, "quantity": 1}], **change)
    assert reply.startswith("Sorry, not available right now: Ayran.")
    assert value in db.get_order(RID, 1)[column]


def test_allergy_next_to_a_refused_product_is_for_both_orders(client, fake_claude):
    place(client, fake_claude)
    db.set_unavailable(RID, AYRAN)
    say(client, fake_claude, "noch ein Ayran, Nussallergie!", note=["Nussallergie"],
        add_items=[{"id": AYRAN, "quantity": 1}])
    assert db.get_order(RID, 1)["customer_note"] == "Nussallergie"
    assert "Nussallergie" in send(client, "Kola", reply_id=f"item:{KOLA}")


def test_everything_sold_out_sends_no_empty_list(client, fake_claude, graph):
    for item in MENU_FILE["items"]:
        db.set_unavailable(RID, item["id"])
    assert "alles ausverkauft" in say(client, fake_claude, "Hallo", wants_menu=True)
    assert graph.to(CUSTOMER)[-1]["type"] == "text"


def test_back_on_sale(client, fake_claude):
    db.set_unavailable(RID, AYRAN, datetime.now(timezone.utc) - timedelta(seconds=1))
    assert db.get_unavailable(RID) == {}
    assert "Ayran" in send(client, "Ayran", reply_id=f"item:{AYRAN}") and cart() == [(AYRAN, 1)]


def test_long_cart_keeps_its_text_and_the_notice_goes_first():
    import app
    long = {"list": {"body": "x" * 1000, "button": "b", "items": []}, "fallback": "x" * 1000}
    parts = app.add_notice([long], "Nicht verfügbar: Ayran, Kola, Künefe.\n")
    assert parts == [{"body": "Nicht verfügbar: Ayran, Kola, Künefe."}, long]
    assert app.add_notice([], "x") == [] and app.add_notice([long], "") == [long]


# --- how long "today" is, storage, CLI ----------------------------------------------------------

@pytest.mark.parametrize("now, end", [
    (datetime(2026, 12, 11, 12, 0), datetime(2026, 12, 12, 2, 0)),    # before Friday's shift
    (datetime(2026, 12, 12, 1, 0), datetime(2026, 12, 12, 2, 0)),     # in Friday's shift, on Saturday
    (datetime(2026, 12, 12, 3, 0), datetime(2026, 12, 13, 2, 0)),     # Saturday, before the next shift
    (datetime(2026, 12, 14, 12, 0), datetime(2026, 12, 15, 0, 0))])   # Monday, closed
def test_end_of_day(now, end):
    schedule = Schedule(BERLIN, ("17:00", "02:00"), {0: (None, None)})
    assert schedule.end_of_day(now) == end.replace(tzinfo=BERLIN)


def test_end_of_day_after_closing():
    assert Schedule(BERLIN, ("11:00", "22:00")).end_of_day(datetime(2026, 12, 11, 23, 0)) \
        == datetime(2026, 12, 12, tzinfo=BERLIN)


def test_new_menu_without_the_product_drops_the_mark():
    menu = copy.deepcopy(MENU_FILE)
    db.set_unavailable(RID, AYRAN)
    db.set_unavailable(RID, KOLA)
    menu["items"] = [i for i in menu["items"] if i["id"] != AYRAN]
    menu["campaigns"] = []
    db.save_menu(RID, menu)
    assert db.get_unavailable(RID) == {KOLA: None}


def test_admin_commands(capsys):
    admin.main(["sold-out", "--slug", "test", "--item", "6"])
    assert db.get_unavailable(RID)[6] > datetime.now(timezone.utc)
    admin.main(["sold-out", "--slug", "test", "--item", "6", "--until-back"])
    assert db.get_unavailable(RID) == {6: None}
    capsys.readouterr()
    admin.main(["items", "--slug", "test"])
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if "sold out" in line] == [line for line in lines if "Ayran" in line]
    admin.main(["available", "--slug", "test", "--item", "6"])
    assert db.get_unavailable(RID) == {}
    for argv in (["available", "--item", "6"], ["sold-out", "--item", "99"]):
        with pytest.raises(SystemExit):
            admin.main([argv[0], "--slug", "test", *argv[1:]])
