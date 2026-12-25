"""Allergens: stored per product, listed on request, warned about before ordering."""

import copy
import json

import pytest

import admin
import allergens
import db
import menu_lists
import order_flow
import tenants
import whatsapp_cloud
from conftest import CUSTOMER, MENU_FILE, OWNER, RID, restaurant, send
from test_after_order import place, texts, to_summary
from test_qa_opening_hours import confirm_id, order_count
from test_sold_out import AYRAN, DONER, KOLA, KUENEFE, TAVUK, cart, say

DATA = {AYRAN: ["milk"], KOLA: [], KUENEFE: ["wheat", "milk", "pistachios"], TAVUK: ["milk", "sesame"]}


def menu_with(data):
    menu = copy.deepcopy(MENU_FILE)
    for item in menu["items"]:
        if item["id"] in data:
            item["allergens"] = data[item["id"]]
    return menu


@pytest.fixture(autouse=True)
def with_data(open_now):
    db.save_menu(RID, menu_with(DATA))


# --- storage --------------------------------------------------------------------------

@pytest.mark.parametrize("value, problem", [
    (["gluten"], "name the kind: wheat"), (["nuts"], "name the kind: almonds"), (["Milch"], "unknown allergen"),
    ("milk", "must be a list"), ([1], "unknown allergen"), ([["milk"]], "unknown allergen")])
def test_import_refuses_wrong_values(value, problem):
    assert any("item 6" in p and problem in p for p in tenants.validate_menu(menu_with({AYRAN: value})))


@pytest.mark.parametrize("value", [None, [], ["milk", "wheat"]])
def test_import_accepts(value):
    assert tenants.validate_menu(menu_with({AYRAN: value})) == []


def test_every_code_and_text_exists_in_all_languages():
    assert set(allergens.GLUTEN + allergens.NUTS) <= set(allergens.NAMES)
    assert len(allergens.NAMES) - len(allergens.GLUTEN + allergens.NUTS) + 2 == 14
    for texts_ in (*allergens.NAMES.values(), *allergens.TEXTS.values()):
        assert set(texts_) == set(order_flow.SUPPORTED_LANGS)


def test_admin_warns_about_missing_data(tmp_path, capsys):
    path = tmp_path / "menu.json"
    path.write_text(json.dumps(menu_with(DATA)), encoding="utf-8")
    admin.main(["import-menu", "--slug", "test", "--menu", str(path)])
    assert "no allergens entered for 5 of 9 products" in capsys.readouterr().out
    admin.main(["items", "--slug", "test"])
    lines = {line.split()[0]: line for line in capsys.readouterr().out.splitlines()}
    assert "milk" in lines["6"] and "no allergens" in lines["9"] and "allergens missing" in lines["7"]


# --- the keyword --------------------------------------------------------------------------

@pytest.mark.parametrize("lang, hint", [("de", "„Allergene“"), ("tr", '"alerjen"'), ("en", '"allergens"')])
def test_first_message_names_the_keyword_once(client, fake_claude, lang, hint):
    fake_claude.queue(wants_menu=True, language=lang)
    assert hint in send(client, "?? 1")
    fake_claude.queue(wants_menu=True, language=lang)
    assert hint not in send(client, "?? 2")


@pytest.mark.parametrize("word, header", [
    ("Allergene", "Allergene (Angaben"), (" „ALLERGENE“. ", "Allergene (Angaben"), ("alerjen", "Alerjenler (rest"),
    ("ALERJENLER", "Alerjenler (rest"), ("Allergens?", "Allergens (as")])
def test_keyword_sends_the_whole_menu_without_claude(client, fake_claude, graph, word, header):
    reply = send(client, word)
    assert header in reply and "Ayran: " in reply and "Döner" in reply and fake_claude.calls == []
    assert len(graph.to(CUSTOMER)) == 1


def test_list_says_what_is_known_none_and_missing(client, fake_claude):
    reply = send(client, "allergene")
    assert "• Künefe: Weizen (Gluten), Milch, Pistazien" in reply
    assert "• Kola: keine der 14" in reply
    missing = next(line for line in reply.splitlines() if line.startswith("Keine Allergen-Angaben"))
    assert "Döner" in missing and "Ayran" not in missing and "Spuren" in reply


def test_menu_without_any_data(client, fake_claude):
    db.save_menu(RID, MENU_FILE)
    reply = send(client, "allergene")
    assert "noch keine Allergen-Angaben" in reply and "keine der 14" not in reply


@pytest.mark.parametrize("message", ["Nussallergie", "Allergie", "alerjim var", "allergene egal", ""])
def test_notes_are_not_the_keyword(message):
    assert allergens.parse_keyword(message) is None


def test_keyword_leaves_the_summary_as_it_is(client, fake_claude, graph):
    to_summary(client, fake_claude)
    button, state = confirm_id(graph), db.get_flow_state(RID, CUSTOMER)
    send(client, "allergene")
    assert db.get_flow_state(RID, CUSTOMER) == state
    send(client, "Bestellen", reply_id=button)
    assert order_count() == 1


def test_keyword_while_closed_and_first_message_still_greets(client, fake_claude, monkeypatch):
    import app
    monkeypatch.setattr(app, "is_within_working_hours", lambda restaurant, now=None: False)
    assert "Ayran: Milch" in send(client, "allergene")
    monkeypatch.setattr(app, "is_within_working_hours", lambda restaurant, now=None: True)
    assert "Willkommen" in say(client, fake_claude, "Hallo", wants_menu=True)


def test_sold_out_products_are_not_listed(client, fake_claude):
    db.set_unavailable(RID, AYRAN)
    assert "Ayran" not in send(client, "allergene")


def test_long_menu_is_split_and_nothing_is_lost():
    menu = {"items": [{"id": n, "name": f"Gericht Nummer {n}", "price": 5, "category": "c",
                       "allergens": ["wheat", "milk", "sulphites"]} for n in range(1, 121)]}
    found = whatsapp_cloud.split_text(menu_lists.allergen_text(menu, "de"))
    assert 1 < len(found) <= 3 and all(len(t) <= 4096 for t in found)
    assert all(f"Nummer {n}:" in "\n".join(found) for n in range(1, 121))


# --- questions in free text ------------------------------------------------------------------

def test_question_is_answered_from_the_data(client, fake_claude):
    to_summary(client, fake_claude)
    state = db.get_flow_state(RID, CUSTOMER)
    reply = say(client, fake_claude, "ja, ist im Ayran Milch?", answer="yes", off_topic=True,
                allergen_question=[AYRAN])
    assert "• Ayran: Milch" in reply and "Künefe" not in reply and order_count() == 0
    assert db.get_flow_state(RID, CUSTOMER) == state


def test_question_about_a_product_without_data(client, fake_claude):
    reply = say(client, fake_claude, "Döner nuts?", allergen_question=[DONER], language="en")
    assert "No allergen information: Döner" in reply and "none" not in reply


@pytest.mark.parametrize("asked", [[], [99], ["6"]])
def test_question_without_a_known_product_lists_the_menu(client, fake_claude, asked):
    assert "Künefe" in say(client, fake_claude, "was ist ohne Milch?", allergen_question=asked)


def test_question_next_to_an_order_is_answered_too(client, fake_claude, graph):
    reply = say(client, fake_claude, "1 Ayran, ist da Milch drin?", allergen_question=[AYRAN],
                add_items=[{"id": AYRAN, "quantity": 1}])
    assert "• Ayran: Milch" in reply and "1x Ayran" in reply and cart() == [(AYRAN, 1)]
    assert len(graph.to(CUSTOMER)) == 1


def test_question_about_a_sold_out_product_that_was_just_refused(client, fake_claude):
    db.set_unavailable(RID, AYRAN)
    reply = say(client, fake_claude, "1 Ayran, Milch drin?", allergen_question=[AYRAN],
                add_items=[{"id": AYRAN, "quantity": 1}])
    assert "nicht verfügbar: Ayran" in reply and "• Ayran: Milch" in reply


# --- the warning -----------------------------------------------------------------------------------

def test_summary_warns_and_the_order_is_still_possible(client, fake_claude, graph):
    assert "Allergie" not in to_summary(client, fake_claude)
    reply = say(client, fake_claude, "Sesamallergie!", note=["Sesamallergie"])
    assert "Tavuk Şiş enthält: Sesam\n" in reply and "Spuren" in reply and order_count() == 0
    send(client, "Bestellen", reply_id=confirm_id(graph))
    assert db.get_order(RID, 1)["customer_note"] == "Sesamallergie"


def test_warning_covers_products_added_later_and_those_without_data(client, fake_claude):
    to_summary(client, fake_claude)
    assert "enthält" not in say(client, fake_claude, "Nussallergie", note=["Nussallergie"])
    reply = say(client, fake_claude, "noch 1 Künefe und 1 Dürüm", add_items=[
        {"id": KUENEFE, "quantity": 1}, {"id": 8, "quantity": 1, "variant": "Rindfleisch"}])
    assert "Künefe enthält: Pistazien" in reply and "Keine Allergen-Angaben: Dürüm" in reply


def test_unknown_allergy_is_said_to_be_unchecked(client, fake_claude):
    to_summary(client, fake_claude)
    reply = say(client, fake_claude, "çilek alerjim var", note=["çilek alerjisi"], language="tr")
    assert "otomatik kontrol edemiyorum: çilek alerjisi" in reply


def test_warning_says_what_was_checked(client, fake_claude):
    to_summary(client, fake_claude)
    reply = say(client, fake_claude, "Nuss- und Erdbeerallergie", note=["Nuss- und Erdbeerallergie"])
    assert "Geprüft nur auf: Schalenfrüchte, Erdnüsse. Anderes habe ich nicht geprüft." in reply


@pytest.mark.parametrize("notes", [[], ["yumurtaya karsi alrjm var"]])
def test_allergy_only_the_model_recognises_is_kept_for_kitchen_and_warning(client, fake_claude, notes):
    to_summary(client, fake_claude)
    reply = say(client, fake_claude, "yumurtaya karsi alrjm var", note=notes, states_allergy=True)
    assert "Geprüft nur auf: Eier." in reply
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["customer_note"] == "Allergie: yumurtaya karsi alrjm var"


def test_allergy_about_an_order_is_checked_against_the_menu_it_was_ordered_from(client, fake_claude):
    place(client, fake_claude)
    db.save_menu(RID, menu_with({**DATA, TAVUK: []}))
    reply = say(client, fake_claude, "Milchallergie", note=["Milchallergie"])
    assert "Tavuk Şiş enthält: " in reply and "Milch" in reply


def test_keyword_when_everything_is_sold_out(client, fake_claude):
    for item in MENU_FILE["items"]:
        db.set_unavailable(RID, item["id"])
    assert "Ayran: Milch" in send(client, "allergene")


@pytest.mark.parametrize("note", [
    "Eier vertrage ich nicht", "Ich bin alergisch gegen Fisch", "yumurta alergim var", "allerjim var yumurtaya",
    "colyak hastasiyim", "sut dokunuyor", "Zoeliakie", "I can't have eggs", "kann keinen Fisch essen",
    "Milcheiweiß", "süt içemiyorum"])
def test_everyday_wording_is_an_allergy(note):
    assert allergens.is_allergy(note) and allergens.mentioned(note)


@pytest.mark.parametrize("note", ["ohne Zwiebeln", "soğansız olsun", "2. Etage klingeln", "extra scharf", "kein Eis"])
def test_ordinary_notes_are_no_allergy(note):
    assert not allergens.is_allergy(note)


def test_split_text_keeps_every_word():
    text = "\n".join(["kurz"] * 5 + ["wort " * 2000 + "ende", "x" * 9000])
    chunks = whatsapp_cloud.split_text(text)
    assert all(0 < len(c) <= 4096 for c in chunks) and "".join(text.split()) == "".join("".join(chunks).split())
    assert whatsapp_cloud.split_text("") == []


def test_allergy_after_ordering_names_the_products_of_the_sent_order(client, fake_claude, graph):
    place(client, fake_claude)
    reply = say(client, fake_claude, "ich habe eine Milchallergie", note=["Milchallergie"])
    assert "Tavuk Şiş enthält: Milch" in reply and "Milchallergie" in texts(graph, OWNER)[-1]


@pytest.mark.parametrize("note, codes", [
    ("Nussallergie", {*allergens.NUTS, "peanuts"}), ("FISTIK alerjim var", {*allergens.NUTS, "peanuts"}),
    ("fistik alerjisi", {*allergens.NUTS, "peanuts"}), ("nut allergy", {*allergens.NUTS, "peanuts"}),
    ("Erdnussallergie", {"peanuts"}), ("yer fıstığı", {"peanuts"}), ("Antep fıstığı", {"pistachios"}),
    ("sert kabuklu yemiş", {*allergens.NUTS, "peanuts"}), ("Allergie gegen Erdnuesse", {"peanuts"}),
    ("Fisch und Scampi", {"fish", "crustaceans"}), ("Milch- und Krabbenallergie", {"milk", "crustaceans"}),
    ("milk and soybeans", {"milk", "soy"}), ("treenuts", {*allergens.NUTS, "peanuts"}),
    ("crayfish", {"crustaceans"}), ("cuttlefish", {"molluscs"}),
    ("Haselnüsse", {"hazelnuts"}), ("fındık", {"hazelnuts"}), ("Kokosnussallergie", set()),
    ("Laktoseintoleranz", {"milk"}), ("laktoz", {"milk"}), ("SÜT alerjisi", {"milk"}), ("milk", {"milk"}),
    ("Zöliakie", set(allergens.GLUTEN)), ("çölyak", set(allergens.GLUTEN)), ("Weizen", {"wheat", "spelt", "khorasan"}),
    ("Eiallergie", {"eggs"}), ("Eier", {"eggs"}), ("yumurta alerjisi", {"eggs"}), ("kein Eis", set()),
    ("shellfish allergy", {"crustaceans", "molluscs"}), ("Fischallergie", {"fish"}), ("balık", {"fish"}),
    ("Sojamilch", {"soy"}), ("susam", {"sesame"}), ("Erdbeerallergie", set()),
    ("Milch und Sellerie", {"milk", "celery"})])
def test_what_a_note_is_about(note, codes):
    assert allergens.mentioned(note) == codes
