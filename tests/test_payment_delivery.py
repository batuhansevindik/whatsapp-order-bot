"""
Cash or card, delivery area and fee, pickup, the number to call, and the
allergy line for the owner.
"""

import pytest

import admin
import app
import db
import delivery
import order_flow
from conftest import CUSTOMER, OWNER, RID, message_text, restaurant, send
from test_after_order import texts, to_summary

SISH = {"id": 2, "quantity": 2}  # 25,00 €
PLACE = "Kortumstr. 5, 44787 Bochum"
PHONE = "+4923412345"


@pytest.fixture
def both():
    db.update_restaurant(RID, payment_methods="cash,card")


@pytest.fixture
def area():
    db.set_delivery_zone(RID, "44787", 1.5)
    db.set_delivery_zone(RID, "44801", 3, 30)


@pytest.fixture
def pickup():
    db.update_restaurant(RID, pickup_address="Bermudadreieck 3, Bochum")


def ids(graph):
    """The button and row ids of the last message."""
    action = graph.sent[-1].get("interactive", {}).get("action", {})
    return [b["reply"]["id"] for b in action.get("buttons", [])] + \
        [r["id"] for s in action.get("sections", []) for r in s["rows"]]


def confirm_id(graph, method):
    return next(i for i in ids(graph) if i.startswith("confirm:") and i.endswith(":" + method))


def start(client, fake, address=PLACE, items=(SISH,), **more):
    fake.queue(add_items=list(items), address=address, wants_checkout=True, **more)
    return send(client, "Bestellung")


# --- cash or card ------------------------------------------------------------------

@pytest.mark.parametrize("method, customer, owner", [
    ("cash", "bar bei Lieferung", "kapıda nakit"), ("card", "mit Karte bei Lieferung", "kapıda kartla")])
def test_the_confirm_button_is_the_choice(client, fake_claude, open_now, graph, both, method, customer, owner):
    summary = to_summary(client, fake_claude)
    assert "Bar oder mit Karte?" in summary and "Zahlung:" not in summary
    calls = len(fake_claude.calls)
    done = send(client, "tap", reply_id=confirm_id(graph, method))
    assert "eingegangen" in done and customer in done
    assert db.get_order(RID, 1)["payment"] == method
    assert f"Ödeme: {owner}" in texts(graph, OWNER)[0]
    assert len(fake_claude.calls) == calls  # no model call


def test_typed_method_orders_without_the_model(client, fake_claude, open_now, both):
    to_summary(client, fake_claude)
    calls = len(fake_claude.calls)
    assert "mit Karte bei Lieferung" in send(client, "Mit Karte bitte")
    assert db.get_order(RID, 1)["payment"] == "card" and len(fake_claude.calls) == calls


def test_typed_yes_asks_once_for_the_method(client, fake_claude, open_now, both, graph):
    to_summary(client, fake_claude)
    fake_claude.queue(answer="yes")
    assert "Zahlen Sie bar oder mit Karte?" in send(client, "ja")
    assert db.get_order(RID, 1) is None and confirm_id(graph, "cash")
    fake_claude.queue(payment="cash")
    assert "eingegangen" in send(client, "dann lieber Bargeld, hab ich da")
    assert db.get_order(RID, 1)["payment"] == "cash"


def test_talking_about_a_method_is_no_order(client, fake_claude, open_now, both):
    to_summary(client, fake_claude)
    fake_claude.queue(payment="card")
    reply = send(client, "ginge bei euch auch Karte?")
    assert "Zahlung: mit Karte bei Lieferung" in reply and "(ja/nein)" in reply
    assert db.get_order(RID, 1) is None
    fake_claude.queue(answer="yes")
    send(client, "ja")
    assert db.get_order(RID, 1)["payment"] == "card"


def test_method_named_early_is_kept(client, fake_claude, open_now, both, graph):
    assert "Zahlung: bar" in start(client, fake_claude, payment="cash")
    assert len([i for i in ids(graph) if i.startswith("confirm:")]) == 1


def test_a_change_after_yes_needs_a_new_yes(client, fake_claude, open_now, both):
    to_summary(client, fake_claude)
    fake_claude.queue(answer="yes")
    send(client, "ja")
    fake_claude.queue(note=["ohne Zwiebeln"], payment="card")
    assert "ohne Zwiebeln" in send(client, "Karte, und ohne Zwiebeln")
    assert db.get_order(RID, 1) is None


def test_method_taken_away_meanwhile(client, fake_claude, open_now, both, graph):
    to_summary(client, fake_claude)
    old = confirm_id(graph, "card")
    db.update_restaurant(RID, payment_methods="cash")
    assert "Zahlung: bar" in send(client, "tap", reply_id=old)
    assert db.get_order(RID, 1) is None


def test_typed_yes_after_the_chosen_method_was_taken_away(client, fake_claude, open_now, both):
    start(client, fake_claude, payment="card")
    db.update_restaurant(RID, payment_methods="cash")
    fake_claude.queue(answer="yes")
    assert "geändert" in send(client, "ja") and db.get_order(RID, 1) is None


def test_cash_only_says_so(client, fake_claude, open_now, graph):
    assert "Zahlung: bar bei Lieferung" in to_summary(client, fake_claude)
    fake_claude.queue(answer="yes", payment="card")
    reply = send(client, "ja, mit Karte")
    assert "nur bar bei Lieferung" in reply and db.get_order(RID, 1) is None


@pytest.mark.parametrize("message, method", [
    ("bar", "cash"), ("Bar bitte!", "cash"), ("EC-Karte", "card"), ("nakit", "cash"), ("Kredi kartı", "card"),
    ("KART", "card"), ("card please", "card"), ("bar oder Karte", ""), ("Karte?", ""), ("ja", ""), ("nicht bar", ""),
    ("Barbecue", ""), ("", "")])
def test_parse_method(message, method):
    assert delivery.parse_method(message) == method


def test_method_of_a_sent_order_can_change(client, fake_claude, open_now, both, graph):
    to_summary(client, fake_claude)
    send(client, "tap", reply_id=confirm_id(graph, "cash"))
    fake_claude.queue(payment="card")
    assert "Zahlung: mit Karte" in send(client, "doch lieber mit Karte")
    assert db.get_order(RID, 1)["payment"] == "card"
    assert "DEĞİŞTİ" in texts(graph, OWNER)[1] and "kartla" in texts(graph, OWNER)[1]


# --- delivery area and fee -----------------------------------------------------------

def test_fee_is_part_of_the_total(client, fake_claude, open_now, area, graph):
    summary = start(client, fake_claude)
    assert "Lieferung: 1,50 €" in summary and "Gesamt: 26,50 € (Zwischensumme 25,00 €, +1,50 €)" in summary
    fake_claude.queue(answer="yes")
    send(client, "ja")
    order = db.get_order(RID, 1)
    assert (order["total"], order["subtotal"], order["delivery_fee"]) == (26.5, 25.0, 1.5)
    assert "Teslimat ücreti: 1,50 €" in texts(graph, OWNER)[0]


def test_outside_the_area_no_order(client, fake_claude, open_now, area):
    reply = start(client, fake_claude, "Bahnhofstr. 1, 44623 Herne")
    assert "Nach 44623 liefern wir leider nicht" in reply and "44787, 44801" in reply
    fake_claude.queue(answer="yes")
    assert "44623" in send(client, "ja") and db.get_order(RID, 1) is None
    fake_claude.queue(address=PLACE)
    assert "Gesamt: 26,50 €" in send(client, PLACE)


def test_missing_postal_code_is_asked_and_completed(client, fake_claude, open_now, area):
    assert "Postleitzahl" in start(client, fake_claude, "Kortumstr. 5, 2. Stock")
    fake_claude.queue()  # the model does not call "44787" an address
    assert "Adresse: Kortumstr. 5, 2. Stock, 44787" in send(client, "44787")


def test_postal_code_with_its_own_minimum(client, fake_claude, open_now, area):
    reply = start(client, fake_claude, "Querenburger Höhe 1, 44801 Bochum")
    assert "Mindestbestellwert beträgt 30,00 €" in reply
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    assert "Lieferung: 3,00 €" in send(client, "noch ein Tavuk Şiş")


def test_fee_changed_at_the_summary(client, fake_claude, open_now, area):
    start(client, fake_claude)
    db.set_delivery_zone(RID, "44787", 2.5)
    fake_claude.queue(answer="yes")
    assert "27,50 €" in send(client, "ja") and db.get_order(RID, 1) is None


def test_area_changed_at_the_summary(client, fake_claude, open_now, area, graph):
    start(client, fake_claude)
    button = ids(graph)[0]
    db.remove_delivery_zone(RID, "44787")
    assert "Nach 44787 liefern wir leider nicht" in send(client, "tap", reply_id=button)
    assert db.get_order(RID, 1) is None


def test_fee_changed_while_the_model_reads_the_yes(client, fake_claude, open_now, area, monkeypatch):
    start(client, fake_claude)
    fake_claude.queue(answer="yes")
    create = fake_claude.messages.create

    def slow(**kwargs):
        db.set_delivery_zone(RID, "44787", 2.5)
        return create(**kwargs)
    fake_claude.messages.create = slow
    assert "27,50 €" in send(client, "ja") and db.get_order(RID, 1) is None


@pytest.mark.parametrize("old, given, merged", [
    ("", "Weg 1", "Weg 1"), ("Weg 1", "Ring 2", "Ring 2"), ("Weg 1", "44787 Bochum", "Weg 1, 44787 Bochum"),
    ("Weg 1, 44623 Herne", "44787 Bochum", "44787 Bochum"),  # not a street in Bochum nobody wrote
    ("44787", "Weg 1", "Weg 1, 44787"),
    ("Weg 1, 44787", "Ring 2, 44801 Bochum", "Ring 2, 44801 Bochum")])
def test_merge_address(old, given, merged):
    assert delivery.merge_address(old, given) == merged


def test_sent_order_does_not_move_out_of_its_area(client, fake_claude, open_now, area, graph):
    start(client, fake_claude)
    fake_claude.queue(answer="yes")
    send(client, "ja")
    db.update_restaurant(RID, contact_phone=PHONE)
    for elsewhere in ("Weg 1, 44623 Herne", "Weg 1, 44801 Bochum"):  # not delivered to, another fee
        fake_claude.queue(address=elsewhere)
        reply = send(client, elsewhere)
        assert "kann ich bei einer gesendeten Bestellung" in reply and PHONE in reply and PLACE in reply
    assert db.get_order(RID, 1)["delivery_address"] == PLACE and len(texts(graph, OWNER)) == 1
    fake_claude.queue(address="Ring 2, 44787 Bochum")
    send(client, "Ring 2, 44787 Bochum")
    assert db.get_order(RID, 1)["delivery_address"].startswith("Ring 2, 44787 Bochum (")


def test_sent_order_needs_a_complete_new_address(client, fake_claude, open_now, area):
    start(client, fake_claude)
    fake_claude.queue(answer="yes")
    send(client, "ja")
    fake_claude.queue(address="Bahnhofstr. 1, Herne")
    assert "nicht übernommen" in send(client, "doch zur Bahnhofstr. 1 in Herne")
    assert db.get_order(RID, 1)["delivery_address"] == PLACE


def test_only_a_code_after_a_refused_address_asks_for_the_street(client, fake_claude, open_now, area):
    start(client, fake_claude, "Bahnhofstr. 1, 44623 Herne")
    fake_claude.queue(address="44787")
    reply = send(client, "44787")
    assert "Hausnummer" in reply and "Bahnhofstr" not in reply


def test_a_place_without_a_house_number_passes_when_insisted(client, fake_claude, open_now, area):
    assert "Hausnummer" in start(client, fake_claude, "44787 Bochum Hauptbahnhof")
    fake_claude.queue(address="44787 Bochum Hauptbahnhof")
    assert "Gesamt: 26,50 €" in send(client, "44787 Bochum Hauptbahnhof, Haupteingang")


def test_yes_with_the_same_address_or_pickup_orders(client, fake_claude, open_now, area, pickup):
    start(client, fake_claude)
    fake_claude.queue(answer="yes", address=PLACE)
    assert "eingegangen" in send(client, "ja, Kortumstr. 5 stimmt")
    start(client, fake_claude, None, pickup=True, new_order=True)
    fake_claude.queue(answer="yes", pickup=True)
    assert "eingegangen" in send(client, "ja, ich hole es ab")


def test_pickup_said_first_still_shows_the_cart(client, fake_claude, open_now, pickup):
    fake_claude.queue(pickup=True)
    send(client, "Hallo, ich möchte etwas zum Abholen bestellen")
    fake_claude.queue(add_items=[SISH])
    assert "Ihr Warenkorb" in send(client, "2 Tavuk Şiş")


# --- pickup ------------------------------------------------------------------------

def test_pickup_by_button(client, fake_claude, open_now, area, pickup, graph):
    assert "Bermudadreieck 3" in start(client, fake_claude, None)
    assert ids(graph) == ["pickup"]
    summary = send(client, "tap", reply_id="pickup")
    assert "Selbstabholung: Bermudadreieck 3, Bochum" in summary and "Gesamt: 25,00 €" in summary
    done = send(client, "tap", reply_id=ids(graph)[0])
    assert "abholen" in done and "bar bei Abholung" in done
    order = db.get_order(RID, 1)
    assert order["pickup"] == 1 and order["delivery_address"] == "" and order["delivery_fee"] == 0
    assert "GEL-AL" in texts(graph, OWNER)[0] and "Adres" not in texts(graph, OWNER)[0]
    send(client, "tap", sender=OWNER, reply_id="acc:1:30")
    assert "Abholbereit in ca. 30 Minuten: Bermudadreieck 3" in texts(graph, CUSTOMER)[-1]


def test_no_minimum_for_pickup(client, fake_claude, open_now, pickup, graph):
    reply = start(client, fake_claude, None, items=[{"id": 7, "quantity": 1, "variant": "Rindfleisch"}])
    assert "Mindestbestellwert" in reply and "selbst ab" in reply and "pickup" in ids(graph)
    assert "Gesamt: 7,50 €" in send(client, "tap", reply_id="pickup")
    send(client, "tap", reply_id=ids(graph)[0])
    assert db.get_order(RID, 1)["total"] == 7.5


def test_back_to_delivery(client, fake_claude, open_now, area, pickup):
    assert "Selbstabholung" in start(client, fake_claude, None, pickup=True)
    fake_claude.queue(pickup=False)
    assert "Lieferadresse" in send(client, "doch lieber liefern")
    fake_claude.queue(address=PLACE)
    assert "Lieferung: 1,50 €" in send(client, PLACE)


def test_pickup_not_offered(client, fake_claude, open_now, graph):
    reply = start(client, fake_claude, None, pickup=True)
    assert "Selbstabholung kann ich hier leider nicht aufnehmen" in reply and "Lieferadresse" in reply
    assert ids(graph) == []


def test_yes_with_a_change_to_pickup_shows_a_new_summary(client, fake_claude, open_now, area, pickup):
    start(client, fake_claude)
    fake_claude.queue(answer="yes", pickup=True)
    assert "Selbstabholung" in send(client, "ja, aber ich hole ab") and db.get_order(RID, 1) is None


def test_sent_order_stays_delivery_or_pickup(client, fake_claude, open_now, pickup, graph):
    start(client, fake_claude, None, pickup=True)
    send(client, "tap", reply_id=ids(graph)[0])
    fake_claude.queue(address=PLACE)
    assert "Wechsel zwischen Lieferung und Abholung" in send(client, "bringt es doch zu " + PLACE)
    order = db.get_order(RID, 1)
    assert order["pickup"] == 1 and order["delivery_address"] == ""


# --- the number to call --------------------------------------------------------------

def test_phone_wherever_the_customer_is_told_to_call(client, fake_claude, open_now, graph):
    db.update_restaurant(RID, contact_phone=PHONE)
    assert PHONE in send(client, "Allergene")
    to_summary(client, fake_claude)
    fake_claude.queue(off_topic=True)
    assert PHONE in send(client, "Habt ihr Parkplätze?")
    fake_claude.queue(note=["Nussallergie"])
    assert send(client, "Nussallergie").count(PHONE) == 1
    fake_claude.queue(answer="yes")
    send(client, "ja")
    send(client, "kabul 1 30", sender=OWNER)
    assert PHONE in send(client, "stornieren")
    fake_claude.queue(note=["Milchallergie"])
    assert send(client, "auch Milchallergie").count(PHONE) == 1
    fake_claude.queue(remove_items=[{"id": 2}])
    assert PHONE in send(client, "ohne Tavuk")


def test_without_a_number_nothing_is_made_up(client, fake_claude, open_now):
    assert "📞" not in send(client, "Allergene")
    assert OWNER not in send(client, "Allergene")  # the owner's own number is private


# --- the allergy line for the owner -----------------------------------------------------

def test_allergy_stands_first_in_the_owners_language(client, fake_claude, open_now, graph):
    to_summary(client, fake_claude)
    fake_claude.queue(note=["Ich habe eine Nussallergie", "ohne Zwiebeln"])
    send(client, "Ich habe eine Nussallergie, ohne Zwiebeln")
    fake_claude.queue(answer="yes")
    send(client, "ja")
    lines = texts(graph, OWNER)[0].splitlines()
    assert lines[1] == '*⚠️ ALERJİ: "Ich habe eine Nussallergie"*'
    assert lines[2] == "(Otomatik çeviri, eksik olabilir: sert kabuklu yemişler, yer fıstığı)"
    assert "Not: ohne Zwiebeln" in lines


@pytest.mark.parametrize("note, parts", [
    ("Ich vertrage keine Erdbeeren; klingeln", ("Ich vertrage keine Erdbeeren", "", "klingeln")),
    ("ohne Zwiebeln", ("", "", "ohne Zwiebeln")), ("", ("", "", "")),
    ("extra Sesam", ("", "extra Sesam", "")), ("Fıstık alerjim yok", ("", "Fıstık alerjim yok", "")),
    ("keine Nüsse, Allergie!", ("keine Nüsse, Allergie!", "", "")), ("fıstık alerjim var", ("fıstık alerjim var", "", "")),
    ("keine Milchallergie, aber Nussallergie", ("keine Milchallergie, aber Nussallergie", "", ""))])
def test_split_note(note, parts):
    assert app.split_note(note) == parts


def test_a_denied_allergy_is_not_translated_but_still_read():
    assert app.allergy_lines("keine Nussallergie", "tr") == (['❗ LÜTFEN OKU: "keine Nussallergie"'], "")


def test_an_allergy_only_the_model_noticed_is_marked():
    noticed = order_flow.with_stated_allergy({"states_allergy": True, "note": ["keine Nüsse", "klingeln"]}, "")
    assert noticed["note"] == ["Allergie: keine Nüsse", "klingeln"]


def test_template_carries_allergy_pickup_and_payment():
    order = {"items": [{"name": "Döner", "quantity": 1}], "pickup": True, "payment": "card",
             "customer_note": "Nussallergie; ohne Zwiebeln"}
    values = app.owner_template_variables(restaurant(), 1, CUSTOMER, order, 7.5)
    assert len(values) == 6  # the template approved by Meta has six
    assert values[2] == "7,50 € (teslim alırken kartla)" and values[3].startswith("🏃 GEL-AL")
    assert values[4].startswith('⚠️ ALERJİ: "Nussallergie" ohne Zwiebeln (')


# --- settings and old data ------------------------------------------------------------

def test_admin_sets_the_area(capsys):
    admin.main(["set-delivery", "--slug", "test", "44787=0", "44801=2.50:20", "44795=1"])
    admin.main(["set-delivery", "--slug", "test", "44795=off"])
    assert db.get_delivery_zones(RID) == {"44787": {"fee": 0, "min_order": None}, "44801": {"fee": 2.5, "min_order": 20}}
    admin.main(["set", "--slug", "test", "contact_phone=+49 234 12345", "payment_methods=cash,card", "pickup_address=Weg 1"])
    assert restaurant().contact_phone == PHONE
    admin.main(["set", "--slug", "test", "pickup_address=", "contact_phone="])
    assert restaurant().contact_phone is None


@pytest.mark.parametrize("args", [
    ["set-delivery", "44787=150"], ["set-delivery", "4478=1"], ["set-delivery", "44787=nan"], ["set-delivery", "44787"],
    ["set-delivery", "44787=1:x"], ["set", "payment_methods=paypal"], ["set", "payment_methods="],
    ["set", "contact_phone=0234 123"]])
def test_admin_refuses_bad_values(args):
    with pytest.raises(SystemExit):
        admin.main([args[0], "--slug", "test", *args[1:]])
    assert db.get_delivery_zones(RID) == {}


def test_a_menu_file_cannot_set_payment_or_area():
    menu = {**db.get_active_menu(RID)[1], "payment_methods": ["card"], "delivery_zones": {}, "contact_phone": "x"}
    db.save_menu(RID, menu)
    assert delivery.methods(restaurant().menu) == ["cash"] and restaurant().menu["contact_phone"] is None
    assert restaurant().menu_at(restaurant().menu_version)["contact_phone"] is None


def test_the_last_postal_code_is_not_removed_by_accident(area):
    with pytest.raises(SystemExit):
        admin.main(["set-delivery", "--slug", "test", "44787=off", "44801=off"])
    assert len(db.get_delivery_zones(RID)) == 2
    admin.main(["set-delivery", "--slug", "test", "44787=off", "44801=off", "--everywhere"])
    assert db.get_delivery_zones(RID) == {}


def test_restaurants_from_before_the_choice_stay_with_cash(tmp_path):
    with db.connect() as conn:
        for name in ("payment_methods", "pickup_address", "contact_phone"):
            conn.execute(f"ALTER TABLE restaurants DROP COLUMN {name}")
        for name in ("payment", "pickup", "delivery_fee"):
            conn.execute(f"ALTER TABLE orders DROP COLUMN {name}")
        conn.execute("DROP TABLE delivery_zones")
    db.init_db()
    assert restaurant().menu["payment_methods"] == ["cash"]
    db.update_restaurant(RID, payment_methods="cash,card")
    db.init_db()  # every start: only the first one decides
    assert delivery.methods(restaurant().menu) == ["cash", "card"]


def test_new_restaurants_offer_both():
    rid = db.create_restaurant(slug="neu", name="Neu", owner_phone="+4915100000")
    assert db.get_restaurant(rid)["payment_methods"] == "cash,card"


def test_savings_do_not_count_the_delivery_fee(client, fake_claude, open_now, area):
    from datetime import datetime, timedelta, timezone
    start(client, fake_claude)
    fake_claude.queue(answer="yes")
    send(client, "ja")
    send(client, "kabul 1 30", sender=OWNER)
    now = datetime.now(timezone.utc)
    assert db.accepted_orders(RID, now - timedelta(hours=1), now + timedelta(hours=1)) == (1, 25.0)
