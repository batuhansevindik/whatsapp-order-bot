"""The owner changes the menu while customers have an open cart or an order at the restaurant."""

import pytest

import admin
import app
import db
import menu_lists
from conftest import CUSTOMER, RID, add_restaurant, restaurant, send
from test_panel import BASE, base_url, web  # noqa: F401 (fixtures)
from test_panel_menu import act, fields, page, product, save, submit
from test_qa_panel_menu import cart, confirm_id, place, remove, say, summary, tap, toast, undo_last

SIS, KUNEFE, AYRAN, DONER, DURUM, KOLA = 2, 5, 6, 7, 8, 9


@pytest.fixture(autouse=True)
def _open(open_now):
    pass


def test_renamed_variants_are_asked_with_the_old_name(client, fake_claude, web):
    summary(client, fake_claude, "de", (DONER, 1, "Rindfleisch"), (DONER, 1, "Hähnchenfleisch"))
    save(web, DONER, variants="Rind\nHähnchen")
    assert "Döner (bisher Rindfleisch)" in tap(client, fake_claude, confirm_id(), "ok")
    assert "Döner (bisher Hähnchenfleisch)" in tap(client, fake_claude, "var:7:0", "Rind")
    text = tap(client, fake_claude, "var:7:1", "Hähnchen")
    assert "1x Döner (Rind)" in text and "1x Döner (Hähnchen)" in text and "bisher" not in text


def test_question_which_one_to_remove_survives_renamed_variants(client, fake_claude, web):
    say(client, fake_claude, "...", add_items=[{"id": DONER, "quantity": 1, "variant": "Rindfleisch"},
                                              {"id": DONER, "quantity": 2, "variant": "Hähnchenfleisch"}])
    say(client, fake_claude, "ein Döner weg", remove_items=[{"id": DONER, "quantity": 1}])
    save(web, DONER, variants="Rind\nHuhn")
    tap(client, fake_claude, "var:7:1", "Hähnchenfleisch", variant_choice="Hähnchenfleisch")
    state = db.get_flow_state(RID, CUSTOMER)["cart"]
    assert [(line["qty"], line["was"]) for line in state] == [(1, "Rindfleisch"), (1, "Hähnchenfleisch")]


@pytest.mark.parametrize("lang, words", [("de", "Auf der Speisekarte geändert: Tavuk Şiş: 12,50 € → 14,00 €."),
                                         ("tr", "Menüde değişti: Tavuk Şiş: 12,50 € → 14,00 €."),
                                         ("en", "Changed on the menu: Tavuk Şiş: €12.50 → €14.00.")])
def test_new_price_is_told_before_the_summary_and_once(client, fake_claude, web, lang, words):
    say(client, fake_claude, "...", language=lang, add_items=[{"id": SIS, "quantity": 2}])
    save(web, SIS, price="14")
    assert words in say(client, fake_claude, "...", language=lang, wants_checkout=True)  # asks for the address
    assert words not in say(client, fake_claude, "Kortumstr. 1", language=lang, address="Kortumstr. 1")


def test_product_reused_for_something_else_is_told(client, fake_claude, web):
    say(client, fake_claude, "6 Ayran", add_items=[{"id": AYRAN, "quantity": 6}])
    save(web, AYRAN, name="Şalgam")
    assert "geändert: Ayran → Şalgam." in say(client, fake_claude, "...", wants_checkout=True)
    assert menu_lists.parse_selection(restaurant().menu, "item:6", "Ayran") is None  # the row of an old list
    assert menu_lists.parse_selection(restaurant().menu, "item:6", "Şalgam")["id"] == AYRAN


def test_corrected_allergens_reach_a_customer_at_the_summary(client, fake_claude, web):
    save(web, KUNEFE, allergens=["milk"])
    summary(client, fake_claude, "de", (KUNEFE, 3, None))
    button = confirm_id()
    save(web, KUNEFE, allergens=["milk", "pistachios"])
    text = tap(client, fake_claude, button, "ok")
    assert "Allergen-Angaben geändert:\n• Künefe: Milch, Pistazien" in text and db.get_order(RID, 1) is None
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)


def test_allergens_entered_for_the_first_time_stop_only_a_customer_with_an_allergy(client, fake_claude, web):
    summary(client, fake_claude, "de", (KUNEFE, 3, None))
    say(client, fake_claude, "Nussallergie!", note=["Nussallergie"], states_allergy=True)
    button = confirm_id()
    save(web, KUNEFE, allergens=["pistachios"])
    assert "Künefe enthält: Pistazien" in tap(client, fake_claude, button, "ok") and db.get_order(RID, 1) is None


def test_old_and_new_allergens_count_for_an_order_already_sent(client, fake_claude, web):
    save(web, KUNEFE, allergens=["milk"])
    place(client, fake_claude, "de", (KUNEFE, 3, None))
    save(web, KUNEFE, allergens=["pistachios"])
    text = say(client, fake_claude, "...", note=["Milchallergie", "Pistazienallergie"], states_allergy=True)
    assert "Künefe enthält: Milch, Pistazien" in text


def test_allergens_of_another_product_with_the_same_id_do_not_count(client, fake_claude, web):
    place(client, fake_claude, "de", (KUNEFE, 3, None))
    save(web, KUNEFE, name="Baklava", allergens=["pistachios"])
    text = say(client, fake_claude, "...", note=["Pistazienallergie"], states_allergy=True)
    assert "Keine Allergen-Angaben: Künefe" in text


def test_undone_product_in_a_second_cart_does_not_move_the_first_order(client, fake_claude, web):
    place(client, fake_claude)
    save(web, None, name="Pide", price="9,50", category="ana_yemek", allergens=["wheat"])
    tap(client, fake_claude, "item:10", "Pide")
    undo_last(web)
    assert "entfernt: Pide" in say(client, fake_claude, "Goethestr. 99", address="Goethestr. 99")
    assert db.get_order(RID, 1)["delivery_address"] == "Kortumstr. 1"


def test_second_tap_on_a_variant_does_not_answer_for_the_next_product(client, fake_claude):
    say(client, fake_claude, "...", add_items=[{"id": DONER, "quantity": 1}, {"id": DURUM, "quantity": 1}])
    tap(client, fake_claude, "var:7:0", "Rindfleisch")
    assert "Dürüm" in tap(client, fake_claude, "var:7:0", "Rindfleisch")
    assert cart() == [(DONER, 1, "Rindfleisch"), (DURUM, 1, None)]


def test_ja_confirms_even_if_a_product_is_called_ja(client, fake_claude, web):
    save(web, KOLA, name="Ja")
    summary(client, fake_claude)
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == 25


def test_price_changed_while_the_yes_is_read_is_shown_first(client, fake_claude, web, monkeypatch):
    summary(client, fake_claude)
    real = fake_claude._create

    def slow(**kwargs):
        save(web, SIS, price="14")
        return real(**kwargs)
    monkeypatch.setattr(fake_claude.messages, "create", slow)
    assert "Gesamt: 28,00 €" in say(client, fake_claude, "ja", answer="yes") and db.get_order(RID, 1) is None
    monkeypatch.setattr(fake_claude.messages, "create", real)
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)["total"] == 28


# --- the owner's side --------------------------------------------------------------------

@pytest.mark.parametrize("change", [{"name": "Mandel-Baklava"}, {"variants": "Natur\nPistazie"}])
def test_allergens_are_not_taken_over_unread(web, change):
    save(web, KOLA, none="1")
    code, text = save(web, KOLA, **change)
    assert code == 400 and "Alerjenlere bak" in text and product(KOLA)["name"] == "Kola"
    token = text.split('name="allergens_ok" value="')[1][:16]
    assert save(web, KOLA, **change, allergens_ok="x")[0] == 400
    assert save(web, KOLA, name="Nuss-Eis", allergens_ok=token)[0] == 400  # confirmed for another version
    assert save(web, KOLA, **change, allergens_ok=token)[0] == 303
    assert save(web, KOLA, name="Nusskuchen", allergens=["hazelnuts"], none="")[0] == 303  # looked at them


def test_price_and_allergens_can_both_be_confirmed(web):
    save(web, KOLA, none="1")
    data = {**fields(web, "/menu/9"), "name": "Kuchen", "price": "25"}
    _, text = submit(web, "/menu/9", data)
    data["allergens_ok"] = text.split('name="allergens_ok" value="')[1][:16]
    code, text = submit(web, "/menu/9", data)
    assert code == 400 and "25,00 € doğru" in text and 'name="allergens_ok"' in text and "checked>İşaretli" in text
    assert submit(web, "/menu/9", {**data, "price_ok": "25.0"})[0] == 303 and product(KOLA)["price"] == 25


def test_owner_reads_what_a_bundle_saves_now(web):
    _, text = save(web, DONER, price="9,50")
    assert "Kampanya: Döner menü (2 döner + ayran) 15,00 € (ayrı ayrı 21,50 €)" in toast(text)
    assert "(ayrı ayrı 21,50 €)" in page(web, "/menu/7")
    save(web, DONER, price="6", price_ok="6")
    _, text = save(web, DONER, price="7,50")
    assert "(kapalı)" in toast(text) and "(kapalı)" in page(web, "/menu/7")


def test_new_product_starts_without_a_category(web):
    assert '<option value="">Seç</option>' in page(web, "/menu/new")
    code, text = save(web, None, name="Pide", price="9,50", category="", allergens=["wheat"])
    assert code == 400 and "Kategori seç" in text


def test_huge_form_is_refused(web):
    data = {**fields(web, "/menu/7"), "variants": "x" * 70_000}
    assert web.post("/panel/menu/7", base_url=BASE, data=data).status_code == 413


# --- found by the second review ----------------------------------------------------------

@pytest.mark.parametrize("change", [{"allergens": ["milk", "pistachios"]}, {"name": "Baklava", "allergens": ["milk", "eggs"]}])
def test_second_tap_on_the_old_button_does_not_confirm_the_new_summary(client, fake_claude, web, change):
    save(web, KUNEFE, allergens=["milk"])
    summary(client, fake_claude, "de", (KUNEFE, 3, None))
    old = confirm_id()
    save(web, KUNEFE, **change)
    for _ in range(3):
        tap(client, fake_claude, old, "ok")
    assert db.get_order(RID, 1) is None and confirm_id() != old
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)


def test_allergen_that_a_renamed_product_got_later_is_not_called_checked(client, fake_claude, web):
    save(web, KUNEFE, allergens=["milk"])
    place(client, fake_claude, "de", (KUNEFE, 3, None))
    save(web, KUNEFE, name="Künefe m. Pistazien", allergens=["milk", "pistachios"])
    text = say(client, fake_claude, "...", note=["Pistazienallergie"], states_allergy=True)
    assert "Keine Allergen-Angaben: Künefe" in text
    text = say(client, fake_claude, "...", note=["Milchallergie"], states_allergy=True)  # was entered when they ordered
    assert "Künefe enthält: Milch" in text and "Keine Allergen-Angaben" not in text


def test_none_that_the_owner_took_back_is_missing(client, fake_claude, web):
    save(web, KUNEFE, none="1")
    place(client, fake_claude, "de", (KUNEFE, 3, None))
    undo_last(web)
    text = say(client, fake_claude, "...", note=["Milchallergie"], states_allergy=True)
    assert "Keine Allergen-Angaben: Künefe" in text


@pytest.mark.parametrize("change, words", [("minimum", "Mindestbestellwert"), ("options", "mild / scharf")])
def test_change_while_the_yes_is_read_that_needs_an_answer(client, fake_claude, web, monkeypatch, change, words):
    summary(client, fake_claude)
    real = fake_claude._create

    def slow(**kwargs):
        if change == "minimum":
            db.update_restaurant(RID, min_order=30)
        else:
            save(web, SIS, variants="mild\nscharf")
        return real(**kwargs)
    monkeypatch.setattr(fake_claude.messages, "create", slow)
    assert words in say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1) is None and cart() == [(SIS, 2, None)]


def test_two_open_options_of_one_product_stay_two_questions(client, fake_claude, web):
    summary(client, fake_claude, "de", (DONER, 1, "Rindfleisch"), (DONER, 3, "Hähnchenfleisch"))
    save(web, DONER, variants="Rind\nHuhn")
    tap(client, fake_claude, confirm_id(), "ok")
    assert "(bisher Rindfleisch)" in say(client, fake_claude, "ohne Zwiebeln", note=["ohne Zwiebeln"])
    assert [(i, q) for i, q, _ in cart()] == [(DONER, 1), (DONER, 3)]


def export(tmp_path, capsys, slug):
    capsys.readouterr()
    admin.main(["export-menu", "--slug", slug])
    path = tmp_path / f"{slug}.json"
    path.write_text(capsys.readouterr().out, encoding="utf-8")
    return str(path)


def test_exported_file_only_fits_the_menu_it_came_from(web, tmp_path, capsys):
    add_restaurant(slug="zweites", number="+4915199999999", phone_number_id="200009")
    other = export(tmp_path, capsys, "zweites")
    save(web, SIS, price="14")
    own = export(tmp_path, capsys, "test")
    undo_last(web)
    for path in (other, own):  # another restaurant's, and one with a change that was undone since
        with pytest.raises(SystemExit):
            admin.main(["import-menu", "--slug", "test", "--menu", path])
    assert product(SIS)["price"] == 12.5


def test_import_without_a_number_and_pdf_of_an_older_version(web, tmp_path, capsys):
    db.update_restaurant(RID, pdf_url="https://example.com/menu.pdf")
    save(web, SIS, price="13")  # version 2, the new PDF is made for it
    save(web, SIS, price="14")
    admin.main(["pdf-updated", "--slug", "test", "--menu-version", "2"])
    assert app.menu_pdf_url(restaurant()) is None and "not sent" in capsys.readouterr().out
    undo_last(web)
    assert app.menu_pdf_url(restaurant())
    with pytest.raises(SystemExit):
        admin.main(["pdf-updated", "--slug", "test", "--menu-version", "99"])
    path = export(tmp_path, capsys, "test")
    admin.main(["remove-sender", "--sender", "+14155238886"])
    admin.main(["import-menu", "--slug", "test", "--menu", path])
    assert "is now active" in capsys.readouterr().out
