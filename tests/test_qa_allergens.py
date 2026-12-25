"""
Adversarial conversations around allergens: an allergy typed at every stage,
taken back, asked about next to something else, menus that change meanwhile,
long carts and menus, conversations stored before allergens existed.
"""

import copy

import pytest

import allergens
import app
import db
import menu_lists
import order_flow
from conftest import MENU_FILE, CUSTOMER, OWNER, RID, restaurant, send
from test_after_order import place, texts, to_summary
from test_allergens import DATA, menu_with
from test_qa_opening_hours import confirm_id, order_count
from test_sold_out import AYRAN, DONER, KOLA, KUENEFE, TAVUK, cart, say

BEEF, CHICKEN = "Rindfleisch", "Hähnchenfleisch"


@pytest.fixture(autouse=True)
def with_data(open_now):
    db.save_menu(RID, menu_with(DATA))


def state():
    return db.get_flow_state(RID, CUSTOMER)


def close(monkeypatch, closed=True):
    monkeypatch.setattr(app, "is_within_working_hours", lambda restaurant, now=None: not closed)


def big_menu(count, name="Gericht Nummer {n} vom Holzkohlegrill", **fields):
    """A menu with `count` products of one category."""
    menu = copy.deepcopy(menu_with({}))
    menu["campaigns"] = []
    menu["items"] = [{"id": n, "name": name.format(n=n), "price": 10, "category": "ana_yemek", **fields}
                     for n in range(1, count + 1)]
    return menu


# --- an allergy at every stage -----------------------------------------------------------

def test_allergy_as_first_message_is_warned_about_in_the_later_summary(client, fake_claude, graph):
    say(client, fake_claude, "Merhaba, fıstık alerjim var", note=["fıstık alerjisi"], language="tr")
    reply = say(client, fake_claude, "3 Künefe, Kortumstr. 1, bu kadar", language="tr", wants_checkout=True,
                address="Kortumstr. 1", add_items=[{"id": KUENEFE, "quantity": 3}])
    assert "Not: fıstık alerjisi" in reply and "Künefe içeriği: Antep fıstığı" in reply
    assert "19,50 €" in reply
    send(client, "Onayla", reply_id=confirm_id(graph))
    order = db.get_order(RID, 1)
    assert order["customer_note"] == "fıstık alerjisi" and order["total"] == 19.5


def test_allergy_at_the_cart_stage(client, fake_claude):
    say(client, fake_claude, "2 Tavuk", add_items=[{"id": TAVUK, "quantity": 2}])
    assert "Sesamallergie" in say(client, fake_claude, "habe Sesamallergie", note=["Sesamallergie"])
    reply = say(client, fake_claude, "das ist alles, Kortumstr. 1", wants_checkout=True, address="Kortumstr. 1")
    assert "Tavuk Şiş enthält: Sesam" in reply and "25,00 €" in reply


def test_allergy_instead_of_the_variant_asks_again_and_warns_later(client, fake_claude):
    say(client, fake_claude, "2 Döner", add_items=[{"id": DONER, "quantity": 2}])
    reply = say(client, fake_claude, "süt alerjim var!", note=["süt alerjisi"], language="tr")
    assert BEEF in reply and state()["stage"] == order_flow.VARIANT
    reply = say(client, fake_claude, "eins mit Hähnchen, Kortumstr. 1, bu kadar", language="tr",
                variant_choice=CHICKEN, wants_checkout=True, address="Kortumstr. 1")
    assert "süt alerjisi" in reply and "Alerjen bilgisi girilmemiş: Döner." in reply
    assert "15,00 €" in reply


def test_allergy_instead_of_the_address_asks_again_and_is_not_the_address(client, fake_claude):
    say(client, fake_claude, "2 Tavuk, das ist alles", add_items=[{"id": TAVUK, "quantity": 2}],
        wants_checkout=True)
    assert "Lieferadresse" in say(client, fake_claude, "Milchallergie", note=["Milchallergie"])
    assert state()["address"] == "" and state()["note"] == "Milchallergie"
    assert "Tavuk Şiş enthält: Milch" in say(client, fake_claude, "Kortumstr. 1", address="Kortumstr. 1")


def test_yes_with_an_allergy_shows_the_warning_before_anything_is_saved(client, fake_claude, graph):
    to_summary(client, fake_claude)
    old_button = confirm_id(graph)
    reply = say(client, fake_claude, "ja aber susam alerjim var", answer="yes", note=["susam alerjisi"])
    assert "Tavuk Şiş enthält: Sesam" in reply and order_count() == 0
    assert "geändert" in send(client, "Bestellen", reply_id=old_button) and order_count() == 0
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert db.get_order(RID, 1)["customer_note"] == "susam alerjisi"


def test_allergy_after_the_order_was_accepted(client, fake_claude, graph):
    place(client, fake_claude)
    send(client, "kabul 1 30", sender=OWNER)
    reply = say(client, fake_claude, "sesame allergy!!", note=["sesame allergy"], language="en")
    assert "already being prepared" in reply and "Tavuk Şiş contains: sesame" in reply
    assert "sesame allergy" in texts(graph, OWNER)[-1]


def test_allergy_about_a_sent_order_while_closed(client, fake_claude, graph, monkeypatch):
    place(client, fake_claude)
    close(monkeypatch)
    reply = say(client, fake_claude, "ich habe Sesamallergie", note=["Sesamallergie"])
    assert "Tavuk Şiş enthält: Sesam" in reply and "Sesamallergie" in texts(graph, OWNER)[-1]


def test_allergy_with_an_open_cart_while_closed_is_warned_about_after_opening(client, fake_claude, graph,
                                                                              monkeypatch):
    to_summary(client, fake_claude)
    old_button = confirm_id(graph)
    close(monkeypatch)
    send(client, "ich habe Sesamallergie")
    assert "Tavuk" in send(client, "Allergene")
    close(monkeypatch, False)
    send(client, "Bestellen", reply_id=old_button)
    assert order_count() == 0
    reply = say(client, fake_claude, "Sesamallergie!", note=["Sesamallergie"])
    assert "Tavuk Şiş enthält: Sesam" in reply


# --- what counts as an allergy, and what it is about ------------------------------------------

@pytest.mark.parametrize("note", [
    "Milch vertrage ich nicht", "süt bana dokunuyor", "süt içemiyorum, hasta oluyorum",
    "bin gegen Milcheiweiß empfindlich", "Eier vertrage ich nicht", "yumurta bana dokunuyor"])
def test_allergy_in_everyday_words_is_warned_about(client, fake_claude, note):
    to_summary(client, fake_claude)
    assert "⚠️ Zu Ihrer Allergie:" in say(client, fake_claude, note, note=[note])


@pytest.mark.parametrize("note, unknown", [("Milch- und Erdbeerallergie", "Erdbeer"),
                                           ("süt ve çilek alerjisi", "çilek")])
def test_half_recognised_allergy_says_what_was_not_checked(client, fake_claude, note, unknown):
    to_summary(client, fake_claude)
    reply = say(client, fake_claude, note, note=[note])
    assert "enthält: Milch" in reply
    assert "Geprüft nur auf: Milch. Anderes habe ich nicht geprüft." in reply and unknown in reply


@pytest.mark.parametrize("note, codes", [
    ("Erd- und Haselnussallergie", {"peanuts", "hazelnuts"}),
    ("Wal- oder Haselnüsse", {"walnuts", "hazelnuts"}),
    ("Ei- und Milchallergie", {"eggs", "milk"}),
    ("süt, yumurta ve FINDIK", {"milk", "eggs", "hazelnuts"}),
    ("Weizen- und Sojaallergie", {"wheat", "spelt", "khorasan", "soy"})])
def test_several_allergies_in_one_note(note, codes):
    assert allergens.mentioned(note) >= codes


def test_allergy_at_the_end_of_a_very_long_note_is_still_checked(client, fake_claude):
    to_summary(client, fake_claude)
    note = "Allergie: " + "bitte unbedingt in der Küche weitersagen, es ist sehr ernst, " * 5 + "gegen Sesam"
    assert len(note) > order_flow.NOTE_MAX
    assert "Tavuk Şiş enthält: Sesam" in say(client, fake_claude, note, note=[note])


# --- taking an allergy back --------------------------------------------------------------------

@pytest.mark.parametrize("message", ["yok, alerjim yok, yanlış yazdım", "doch keine Allergie, sorry"])
def test_allergy_taken_back_removes_note_and_warning(client, fake_claude, graph, message):
    to_summary(client, fake_claude)
    say(client, fake_claude, "Sesamallergie", note=["Sesamallergie"])
    old_button = confirm_id(graph)
    reply = say(client, fake_claude, message, remove_notes=[1])
    assert "Sesam" not in reply and "⚠️" not in reply and "25,00 €" in reply
    send(client, "Bestellen", reply_id=old_button)  # the summary with the allergy
    assert order_count() == 0
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert not db.get_order(RID, 1)["customer_note"]


def test_nein_doch_with_an_allergy_keeps_it(client, fake_claude):
    to_summary(client, fake_claude)
    say(client, fake_claude, "Sesamallergie", note=["Sesamallergie"])
    say(client, fake_claude, "nein", answer="no")
    # The model wrongly drops the note; the message does not mention an allergy.
    say(client, fake_claude, "doch, passt so", remove_notes=[1], wants_checkout=True)
    assert state()["note"] == "Sesamallergie"
    assert "Tavuk Şiş enthält: Sesam" in say(client, fake_claude, "das ist alles", wants_checkout=True,
                                              address="Kortumstr. 2")


def test_allergy_corrected_to_another_one(client, fake_claude):
    to_summary(client, fake_claude)
    say(client, fake_claude, "Sesamallergie", note=["Sesamallergie"])
    reply = say(client, fake_claude, "nicht Sesam, Fischallergie meinte ich", remove_notes=[1],
                note=["Fischallergie"])
    assert "Fischallergie" in reply and "enthält" not in reply and "Spuren" in reply


def test_allergy_taken_back_after_ordering_tells_the_owner_without_a_warning(client, fake_claude, graph):
    place(client, fake_claude)
    say(client, fake_claude, "Milchallergie", note=["Milchallergie"])
    reply = say(client, fake_claude, "alerjim yokmuş, sorry", remove_notes=[1])
    assert "⚠️" not in reply and not db.get_order(RID, 1)["customer_note"]
    assert "Milchallergie" not in texts(graph, OWNER)[-1]


# --- the keyword at every stage ------------------------------------------------------------------

def at_variant(client, fake):
    say(client, fake, "1 Döner", add_items=[{"id": DONER, "quantity": 1}])


def at_address(client, fake):
    say(client, fake, "2 Tavuk, fertig", add_items=[{"id": TAVUK, "quantity": 2}], wants_checkout=True)


def at_removal(client, fake):
    say(client, fake, "2 Rind, 2 Hähnchen", add_items=[
        {"id": DONER, "quantity": 2, "variant": BEEF}, {"id": DONER, "quantity": 2, "variant": CHICKEN}],
        address="Kortumstr. 1", wants_checkout=True)
    assert "entfernen" in say(client, fake, "einen Döner weg", remove_items=[{"id": DONER, "quantity": 1}])


@pytest.mark.parametrize("prepare, answer, expected", [
    (at_variant, {"variant_choice": BEEF}, "1x Döner (Rindfleisch)"),
    (at_address, {"address": "Kortumstr. 1"}, "Adresse: Kortumstr. 1"),
    (at_removal, {"variant_choice": BEEF}, "1x Döner (Rindfleisch)")])
@pytest.mark.parametrize("asked", ["keyword", "question"])
def test_pending_question_survives_the_allergen_list(client, fake_claude, prepare, answer, expected, asked):
    prepare(client, fake_claude)
    before = state()
    if asked == "keyword":
        reply = send(client, "alerjenler")
        assert "Alerjenler" in reply
    else:
        reply = say(client, fake_claude, "ist im Ayran Milch?", allergen_question=[AYRAN])
        assert "Ayran: Milch" in reply
    assert state() == before
    assert expected in say(client, fake_claude, "die Antwort", **answer)


def test_keyword_after_sending_changes_no_order(client, fake_claude, graph):
    place(client, fake_claude)
    owner_messages = len(graph.to(OWNER))
    assert "Allergene (Angaben" in send(client, "Allergene")
    assert len(graph.to(OWNER)) == owner_messages and db.get_order(RID, 1)["status"] == "new"
    assert "#1" in say(client, fake_claude, "danke", off_topic=True)


# --- questions next to something else ----------------------------------------------------------------

def test_question_as_first_message_gets_greeting_and_answer(client, fake_claude):
    reply = say(client, fake_claude, "Ist im Ayran Milch?", allergen_question=[AYRAN])
    assert reply.startswith("Willkommen") and "„Allergene“" in reply and "Ayran: Milch" in reply
    assert "Willkommen" not in say(client, fake_claude, "Hallo", wants_menu=True)


def test_question_with_an_address_moves_on_to_the_summary(client, fake_claude):
    at_address(client, fake_claude)
    reply = say(client, fake_claude, "Kortumstr. 1, ayranda süt var mı?", address="Kortumstr. 1",
                allergen_question=[AYRAN], language="tr")
    assert "Ayran: süt" in reply and "Adres: Kortumstr. 1" in reply and "25,00 €" in reply


def test_question_and_allergy_at_the_summary_answer_and_warn(client, fake_claude):
    to_summary(client, fake_claude)
    reply = say(client, fake_claude, "ja, Sesamallergie, ist im Künefe Sesam?", answer="yes",
                note=["Sesamallergie"], allergen_question=[KUENEFE])
    assert "• Künefe: Weizen (Gluten), Milch, Pistazien" in reply
    assert "Tavuk Şiş enthält: Sesam" in reply and order_count() == 0


def test_question_with_no_and_a_removal(client, fake_claude):
    to_summary(client, fake_claude)
    reply = say(client, fake_claude, "nein, nur 1 Tavuk, ist da Milch drin?", answer="no",
                remove_items=[{"id": TAVUK, "quantity": 1}], allergen_question=[TAVUK])
    assert "Tavuk Şiş: Milch, Sesam" in reply and "12,50 €" in reply
    assert cart() == [(TAVUK, 1)] and order_count() == 0


def test_question_yes_and_a_sold_out_drink_do_not_confirm(client, fake_claude):
    to_summary(client, fake_claude)
    db.set_unavailable(RID, AYRAN)
    reply = say(client, fake_claude, "ja und 1 Ayran, içinde süt var mı?", answer="yes",
                add_items=[{"id": AYRAN, "quantity": 1}], allergen_question=[AYRAN])
    assert "nicht verfügbar: Ayran" in reply and "Ayran: Milch" in reply
    assert order_count() == 0 and cart() == [(TAVUK, 2)]


def test_cart_product_sells_out_right_before_a_question(client, fake_claude):
    to_summary(client, fake_claude)
    say(client, fake_claude, "noch 1 Künefe", add_items=[{"id": KUENEFE, "quantity": 1}])
    db.set_unavailable(RID, KUENEFE)
    reply = say(client, fake_claude, "Nüsse im Künefe?", allergen_question=[KUENEFE])
    assert "entfernt: Künefe" in reply and "Künefe: Weizen" in reply
    # The summary with the Künefe must not be confirmed by a typed "ja".
    assert "25,00 €" in say(client, fake_claude, "ja", answer="yes") and order_count() == 0


@pytest.mark.parametrize("asked", [[{"id": AYRAN}], [[AYRAN]]])
def test_malformed_question_from_the_model_is_answered(client, fake_claude, asked):
    for _ in range(3):  # the inbox may try again
        fake_claude.queue(allergen_question=asked)
    assert "Ayran: Milch" in send(client, "ist im Ayran Milch?")


def test_question_about_a_sent_order_while_closed_is_answered(client, fake_claude, monkeypatch):
    place(client, fake_claude)
    close(monkeypatch)
    reply = say(client, fake_claude, "war im Tavuk eigentlich Sesam?", allergen_question=[TAVUK])
    assert "Tavuk Şiş: Milch, Sesam" in reply


# --- the menu changes during the summary -----------------------------------------------------------------

def test_new_allergens_at_the_summary_must_be_seen_before_confirming(client, fake_claude, graph):
    to_summary(client, fake_claude)
    assert "enthält" not in say(client, fake_claude, "Fischallergie", note=["Fischallergie"])
    button = confirm_id(graph)
    db.save_menu(RID, menu_with({**DATA, TAVUK: ["fish"]}))
    reply = send(client, "Bestellen", reply_id=button)
    assert "aktualisiert" in reply and "Tavuk Şiş enthält: Fisch" in reply and order_count() == 0
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert db.get_order(RID, 1)["total"] == 25.0


def test_allergens_taken_out_of_the_menu_are_missing_not_none(client, fake_claude, graph):
    to_summary(client, fake_claude)
    say(client, fake_claude, "Sesamallergie", note=["Sesamallergie"])
    db.save_menu(RID, menu_with({AYRAN: ["milk"]}))
    reply = send(client, "Bestellen", reply_id=confirm_id(graph))
    assert "Keine Allergen-Angaben: Tavuk Şiş." in reply and "enthält" not in reply and order_count() == 0


def test_allergy_typed_right_after_a_menu_import_is_not_lost(client, fake_claude, graph):
    to_summary(client, fake_claude)
    db.save_menu(RID, menu_with({**DATA, KOLA: ["sulphites"]}))
    fake_claude.queue(note=["Sesamallergie"])
    send(client, "Ich habe eine Sesamallergie!")
    send(client, "Bestellen", reply_id=confirm_id(graph))
    order = db.get_order(RID, 1)
    assert order is None or "Sesamallergie" in (order["customer_note"] or "")


def test_question_typed_right_after_a_menu_import_is_answered(client, fake_claude):
    to_summary(client, fake_claude)
    db.save_menu(RID, menu_with({**DATA, KOLA: ["sulphites"]}))
    assert "Ayran: Milch" in say(client, fake_claude, "ist im Ayran Milch?", allergen_question=[AYRAN])


# --- WhatsApp's length limits ----------------------------------------------------------------------------------

def order_everything(client, fake, count, **extraction):
    return say(client, fake, "von allem eins, Kortumstr. 1, fertig", wants_checkout=True, address="Kortumstr. 1",
               add_items=[{"id": n, "quantity": 1} for n in range(1, count + 1)], **extraction)


def test_summary_over_1024_characters_is_complete_and_can_be_confirmed(client, fake_claude):
    db.save_menu(RID, big_menu(12, allergens=["pistachios", "milk"]))
    reply = order_everything(client, fake_claude, 12, note=["Nussallergie"])
    assert len(reply) > 1024 and "Gesamt: 120,00 €" in reply and "(ja/nein)" in reply
    assert all(f"Nummer {n} vom Holzkohlegrill enthält: Pistazien" in reply for n in range(1, 13))
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == 120.0


def test_summary_over_4096_characters_keeps_total_and_question(client, fake_claude):
    db.save_menu(RID, big_menu(45, allergens=["pistachios", "milk"]))
    reply = order_everything(client, fake_claude, 45, note=["Nussallergie"])
    assert "Gesamt: 450,00 €" in reply and "(ja/nein)" in reply


def test_long_list_next_to_a_plain_text_answer_keeps_the_answer(client, fake_claude):
    menu = big_menu(62, allergens=["wheat", "milk"])
    db.save_menu(RID, menu)
    whole = menu_lists.allergen_text(restaurant().menu, "de")
    assert 4050 < len(whole) <= 4096  # fits alone, but not with anything behind it
    reply = say(client, fake_claude, "2x Nummer 1, fertig. was ist ohne Milch?", wants_checkout=True,
                add_items=[{"id": 1, "quantity": 2}], allergen_question=[])
    assert "Nummer 62 vom" in reply and "Lieferadresse" in reply


def test_many_products_without_data_are_all_named(client, fake_claude):
    menu = big_menu(150)
    menu["items"][0]["allergens"] = ["milk"]
    db.save_menu(RID, menu)
    reply = send(client, "Allergene")
    assert all(f"Nummer {n} vom" in reply for n in range(1, 151)) and "Spuren" in reply


# --- conversations stored before allergens existed ----------------------------------------------------------------

def old_state(**fields):
    """What the version before allergens stored, without its newest fields."""
    version = restaurant().menu_version
    db.save_flow_state(RID, CUSTOMER, {
        "stage": "CONFIRM", "cart": [{"id": TAVUK, "qty": 2, "variant": None}], "address": "Kortumstr. 1",
        "note": "Sesamallergie", "checkout_requested": True, "cancel_hint_shown": True, "lang": "de",
        "quoted_total": 25.0, "menu_version": version, **fields})


def test_old_conversation_answers_questions_and_warns_after_the_import(client, fake_claude, graph):
    db.save_menu(RID, MENU_FILE)  # nobody had entered allergens yet
    old_state()
    db.save_menu(RID, menu_with(DATA))
    assert "Ayran: Milch" in send(client, "Allergene")
    reply = say(client, fake_claude, "ja", answer="yes")
    assert "Tavuk Şiş enthält: Sesam" in reply and order_count() == 0
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert db.get_order(RID, 1)["customer_note"] == "Sesamallergie"


@pytest.mark.parametrize("stage", order_flow.LEGACY_STAGES)
def test_question_in_an_old_stage_does_not_make_ja_an_order(client, fake_claude, stage):
    old_state(stage=stage)
    assert "Ayran: Milch" in say(client, fake_claude, "ja, Ayran mit Milch?", answer="yes",
                                 allergen_question=[AYRAN])
    reply = say(client, fake_claude, "ja", answer="yes")
    assert "Tavuk Şiş enthält: Sesam" in reply and order_count() == 0


# --- next to a second order -------------------------------------------------------------------------------------------

def test_allergy_during_a_second_order_warns_about_both(client, fake_claude, graph):
    place(client, fake_claude)
    say(client, fake_claude, "nochmal bestellen: 2 Künefe", new_order=True, wants_checkout=True,
        address="Kortumstr. 1", add_items=[{"id": KUENEFE, "quantity": 2}])
    reply = say(client, fake_claude, "ayrıca süt alerjim var", note=["süt alerjisi"])
    first, second = reply.split("Ihre Bestellung:")
    assert "Tavuk Şiş enthält: Milch" in first and "Künefe" not in first
    assert "Künefe enthält: Milch" in second and "Tavuk" not in second
    assert "süt alerjisi" in db.get_order(RID, 1)["customer_note"]
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert db.get_order(RID, 2)["customer_note"] == "süt alerjisi" and db.get_order(RID, 2)["total"] == 13.0


def test_question_during_a_second_order_touches_neither(client, fake_claude, graph):
    place(client, fake_claude)
    say(client, fake_claude, "noch 1 Künefe", new_order=True, add_items=[{"id": KUENEFE, "quantity": 1}])
    owner_messages = len(graph.to(OWNER))
    assert "Tavuk Şiş: Milch, Sesam" in say(client, fake_claude, "Tavuk'ta ne var?", allergen_question=[TAVUK])
    assert cart() == [(KUENEFE, 1)] and not db.get_order(RID, 1)["customer_note"]
    assert len(graph.to(OWNER)) == owner_messages
