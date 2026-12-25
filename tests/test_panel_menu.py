"""The owner's panel, menu screen: products, sold out, changes and undo, and what customers get from it."""

import copy
import html
import json
import re
import threading

import pytest

import admin
import app
import db
import menu_edit
import menu_lists
import panel_menu
from conftest import MENU_FILE, OWNER, RID, add_restaurant, restaurant, send
from test_after_order import to_summary
from test_panel import BASE, base_url, browser, get, link, log_in, web  # noqa: F401 (fixtures)

DONER, AYRAN, KUNEFE = 7, 6, 5


def page(web, path="/menu"):
    return html.unescape(get(web, "/panel" + path).text)


def fields(web, path):
    """What the browser would send for the product form on this page."""
    text = page(web, path)
    form = text[text.index('name="seen"'):]
    return {"key": re.search(r'name="key" value="(\w+)"', text).group(1),
            "seen": re.search(r'value="(\w*)"', form).group(1),
            "name": re.search(r'name="name"[^>]* value="([^"]*)"', form).group(1),
            "price": re.search(r'name="price"[^>]* value="([^"]*)"', form).group(1),
            "category": (re.findall(r'<option value="(\w+)" selected', form) or ["ana_yemek"])[0],
            "variants": re.search(r"<textarea[^>]*>\n(.*?)</textarea>", form, re.S).group(1),
            "allergens": re.findall(r'name="allergens" value="(\w+)" checked', form),
            **({"none": "1"} if 'name="none" value="1" checked' in form else {})}


def save(web, item_id, **changes):
    """Open the form, change fields, save. Returns the page the owner lands on (code, text)."""
    path = f"/menu/{item_id or 'new'}"
    return submit(web, path, {**fields(web, path), **changes})


def submit(web, path, data):
    reply = web.post("/panel" + path, base_url=BASE, data=data)
    if reply.status_code == 303:
        return 303, html.unescape(get(web, reply.headers["Location"]).text)
    return reply.status_code, html.unescape(reply.text)


def act(web, path, **data):
    return submit(web, path, {"key": fields(web, "/menu/new")["key"], **data})


def product(item_id):
    return restaurant().menu_by_id.get(item_id)


NEW = dict(name="Pide", price="9,50", category="ana_yemek", allergens=["wheat", "milk"])


# --- changing a product ---------------------------------------------------------------

def test_list_shows_products_prices_and_missing_allergens(web):
    text = page(web)
    assert text.index("Ana yemekler") < text.index("Döner") < text.index("Tatlılar") < text.index("Künefe")
    assert "7,50 €" in text and "Alerjen bilgisi eksik" in text


def test_new_price_counts_from_the_next_message(web):
    code, text = save(web, DONER, price="8,50")
    assert code == 303 and "Döner: fiyat 7,50 € → 8,50 €" in text and "Geri al" in text
    assert product(DONER)["price"] == 8.5 and product(DONER)["variants"] == ["Rindfleisch", "Hähnchenfleisch"]
    assert "Geri al" not in page(web)  # the confirmation is shown once


def test_customer_at_the_summary_sees_the_new_price_before_ordering(client, fake_claude, web):
    assert "25,00" in to_summary(client, fake_claude)
    save(web, 2, price="13,50")
    fake_claude.queue(answer="yes")
    assert "27,00" in send(client, "ja") and db.get_order(RID, 1) is None


@pytest.mark.parametrize("price, saved", [("9,75", True), ("9,80", False), ("75", False), ("5,25", True), ("0,75", False)])
def test_price_change_over_30_percent_must_be_confirmed(web, price, saved):
    code, text = save(web, DONER, price=price)
    assert (code == 303) == saved and (product(DONER)["price"] != 7.5) == saved
    if not saved:
        assert code == 400 and 'name="price_ok"' in text


def test_confirmation_counts_only_for_the_price_that_was_shown(web):
    _, text = save(web, DONER, price="10")
    assert "10,00 € doğru, böyle kaydet (şu an 7,50 €)" in text
    assert re.search(r'name="price_ok" value="10.0"', text)
    assert save(web, DONER, price="100", price_ok="10.0")[0] == 400
    assert save(web, DONER, price="10", price_ok="10.0")[0] == 303
    assert product(DONER)["price"] == 10


@pytest.mark.parametrize("change, message", [
    (dict(price=""), "Fiyatı"), (dict(price="0"), "Fiyatı"), (dict(price="501"), "Fiyatı"), (dict(price="-3"), "Fiyatı"),
    (dict(price="7,505"), "Fiyatı"), (dict(name=" "), "adını yaz"), (dict(name="-!"), "adını yaz"),
    (dict(name="x" * 25), "24 harf"), (dict(name="ayran"), "zaten var"), (dict(category="pizza"), "Kategori seç"),
    (dict(variants="Dana"), "2 ile 10"), (dict(variants="Dana\ndana"), "2 ile 10"), (dict(variants="a\n" + "b" * 21), "2 ile 10"),
    (dict(variants="\n".join(map(str, range(11)))), "2 ile 10"), (dict(allergens=["milk"], none="1"), "Hem alerjen"),
    (dict(allergens=["gluten"]), "Alerjenleri işaretle"),
])
def test_wrong_values_are_refused_and_kept_in_the_form(web, change, message):
    before = db.get_active_menu(RID)
    code, text = save(web, DONER, **change)
    assert code == 400 and message in re.search(r'role="alert">(.*?)</p>', text).group(1)
    assert db.get_active_menu(RID) == before and db.list_panel_changes(RID) == []
    if change.get("name", "").strip():
        assert f'value="{change["name"]}"' in text


def test_names_are_cleaned_and_escaped(client, web):
    code, text = save(web, DONER, name="<b>Döner\n\x00 *1*")
    assert code == 303 and "<b>Döner *1*" in text  # unescaped by the test
    assert product(DONER)["name"] == "<b>Döner *1*"
    assert "<b>Döner" not in get(web, "/panel/menu").text and "&lt;b&gt;Döner" in get(web, "/panel/menu").text


def test_imported_name_that_is_too_long_does_not_block_a_new_price(web):
    menu = copy.deepcopy(MENU_FILE)
    menu["items"][6]["name"] = "Döner im Fladenbrot mit allem"
    db.save_menu(RID, menu)
    assert save(web, DONER, price="8")[0] == 303 and product(DONER)["price"] == 8


def test_allergens_reach_the_customer(client, web):
    code, text = save(web, KUNEFE, allergens=["wheat", "milk", "pistachios"])
    assert code == 303 and "alerjenler bilinmiyor → buğday (gluten), süt, Antep fıstığı" in text
    assert "Künefe: buğday (gluten), süt, Antep fıstığı" in send(client, "alerjen")
    assert save(web, KUNEFE, allergens=[])[0] == 400  # not "none" by accident
    assert save(web, KUNEFE, allergens=[], none="1")[0] == 303 and product(KUNEFE)["allergens"] == []


def test_missing_allergens_stay_missing_when_only_the_price_changes(web):
    assert save(web, KUNEFE, price="7")[0] == 303
    assert product(KUNEFE).get("allergens") is None and product(KUNEFE)["price"] == 7


def test_nothing_changed_makes_no_new_version(web):
    version = db.get_active_menu(RID)[0]
    assert save(web, DONER)[0] == 303
    assert db.get_active_menu(RID)[0] == version and db.list_panel_changes(RID) == []


# --- adding and removing ---------------------------------------------------------------

def test_new_product_can_be_ordered(client, fake_claude, web):
    code, text = save(web, None, **NEW)
    assert code == 303 and "Pide eklendi, 9,50 €" in text
    assert product(10) == {"id": 10, "name": "Pide", "price": 9.5, "category": "ana_yemek", "allergens": ["wheat", "milk"]}
    fake_claude.queue(add_items=[{"id": 10, "quantity": 2}])
    assert "19,00" in send(client, "2 Pide")


def test_new_product_needs_allergens_and_a_plausible_price(web):
    assert "Alerjenleri işaretle" in save(web, None, **{**NEW, "allergens": []})[1]
    assert save(web, None, **{**NEW, "price": "95"})[0] == 400
    assert save(web, None, **{**NEW, "price": "95", "price_ok": "95.0"})[0] == 303


def test_double_tap_on_save_adds_one_product(web):
    data = {**fields(web, "/menu/new"), **NEW}
    assert [submit(web, "/menu/new", data)[0] for _ in range(2)] == [303, 303]
    assert len([i for i in restaurant().menu["items"] if i["name"] == "Pide"]) == 1


def test_ids_are_never_used_again(web):
    save(web, None, **NEW)
    seen = fields(web, "/menu/10")["seen"]
    act(web, "/menu/10/remove", seen=seen)
    save(web, None, **{**NEW, "name": "Mantı"})
    assert product(10) is None and product(11)["name"] == "Mantı"
    act(web, "/undo", change=str(db.list_panel_changes(RID)[0]["id"]))
    save(web, None, **{**NEW, "name": "Pilav"})
    assert product(11) is None and product(12)["name"] == "Pilav"


def test_removing_a_product_takes_it_out_of_its_campaigns(web):
    text = page(web, f"/menu/{AYRAN}")
    assert "Döner menü (2 döner + ayran)" in text and "25 € üzeri içecek bedava" in text
    code, text = act(web, f"/menu/{AYRAN}/remove", seen=fields(web, f"/menu/{AYRAN}")["seen"])
    assert code == 303 and "Ayran kaldırıldı. Silinen kampanya: Döner menü (2 döner + ayran)" in text
    rules = {r["id"]: r for r in restaurant().menu["campaigns"]}
    assert "doner_menu" not in rules and rules["free_drink_25"]["item_ids"] == [9]
    assert admin.tenants.validate_menu(db.get_active_menu(RID)[1]) == []


def test_removed_product_leaves_an_open_cart(client, fake_claude, web):
    to_summary(client, fake_claude)
    act(web, "/menu/2/remove", seen=fields(web, "/menu/2")["seen"])
    fake_claude.queue(answer="yes")
    reply = send(client, "ja")
    assert "aus dem Warenkorb entfernt: Tavuk Şiş" in reply and "Gesamt" not in reply and db.get_order(RID, 1) is None


def test_last_product_stays(web):
    db.save_menu(RID, {"items": [{"id": 1, "name": "Döner", "price": 7, "category": "x"}]})
    code, text = act(web, "/menu/1/remove", seen=fields(web, "/menu/1")["seen"])
    assert code == 400 and "en az bir ürün" in text and product(1)


def test_bundle_that_is_no_longer_cheaper_is_switched_off(web):
    _, text = save(web, DONER, price="6")  # 2 x 6 + 2.50 = 14.50, the bundle costs 15
    assert "kapanan kampanya: Döner menü" in text
    rule = restaurant().menu["campaigns"][0]
    assert rule["active"] is False
    assert admin.tenants.validate_menu(db.get_active_menu(RID)[1]) == []  # still importable
    act(web, "/undo", change=str(db.list_panel_changes(RID)[0]["id"]))
    assert restaurant().menu["campaigns"][0].get("active") is not False


# --- old pages, two phones --------------------------------------------------------------

def test_old_page_does_not_overwrite_a_newer_change(web):
    old = {**fields(web, "/menu/7"), "price": "7"}
    save(web, DONER, price="9")
    code, text = submit(web, "/menu/7", old)
    assert code == 400 and "bu arada değişti" in text and 'value="9,00"' in text and product(DONER)["price"] == 9
    assert act(web, "/menu/7/remove", seen=old["seen"])[0] == 400 and product(DONER)
    assert submit(web, "/menu/7", {**old, "price": "9"})[0] == 303  # what they wanted is already so


def test_two_phones_change_two_products_at_the_same_moment(client, web):
    second = browser()
    log_in(second, link(client))
    forms = [(p, i, {**fields(p, f"/menu/{i}"), "price": price}) for p, i, price in ((web, 7, "8"), (second, 6, "3"))]
    start = threading.Barrier(2)

    def tap(phone, item_id, data):
        start.wait()
        phone.post(f"/panel/menu/{item_id}", base_url=BASE, data=data)
    taps = [threading.Thread(target=tap, args=f) for f in forms]
    [t.start() for t in taps]
    [t.join() for t in taps]
    assert product(7)["price"] == 8 and product(6)["price"] == 3


def test_product_that_is_gone(web):
    data = fields(web, "/menu/5")
    act(web, "/menu/5/remove", seen=data["seen"])
    for path in ("/menu/5", "/menu/5/sale"):
        code, text = submit(web, path, data)
        assert code == 404 and "artık menüde yok" in text
    code, text = submit(web, "/menu/5/remove", data)  # the second tap of a double tap
    assert code == 303 and "Künefe kaldırıldı" in text and "Geri al" in text
    save(web, DONER, price="8")
    code, text = submit(web, "/menu/5/remove", data)
    assert code == 404 and "artık menüde yok" in text
    assert get(web, "/panel/menu/5").status_code == 404 and get(web, "/panel/menu/" + "9" * 30).status_code == 404


# --- sold out ----------------------------------------------------------------------------

def test_sold_out_today_and_until_changed(client, web):
    _, text = act(web, f"/menu/{KUNEFE}/sale", state="off_today")
    assert 'class="stop" aria-pressed="true">Bugün yok' in text
    assert db.get_unavailable(RID)[KUNEFE] is not None and "Bugün yok." in page(web)
    act(web, f"/menu/{KUNEFE}/sale", state="off_open")
    assert db.get_unavailable(RID) == {KUNEFE: None} and "Ben açana kadar yok." in page(web)
    act(web, f"/menu/{KUNEFE}/sale", state="whatever")
    assert db.get_unavailable(RID) == {KUNEFE: None}
    act(web, f"/menu/{KUNEFE}/sale", state="on_sale")
    assert db.get_unavailable(RID) == {}


def test_sold_out_survives_a_price_change_and_a_removal_with_undo(web):
    db.set_unavailable(RID, KUNEFE)
    save(web, KUNEFE, price="7")
    act(web, "/menu/5/remove", seen=fields(web, "/menu/5")["seen"])
    act(web, "/undo", change=str(db.list_panel_changes(RID)[0]["id"]))
    assert product(KUNEFE)["price"] == 7 and restaurant().menu["unavailable"] == [KUNEFE]


# --- the list of changes, undo --------------------------------------------------------------

def test_undo_goes_back_step_by_step(web):
    original = db.get_active_menu(RID)
    save(web, DONER, price="8")
    save(web, AYRAN, price="3")
    ayran, doner = db.list_panel_changes(RID)
    assert (ayran["undoable"], doner["undoable"]) == (True, False)
    act(web, "/undo", change=str(doner["id"]))  # not the latest one
    assert product(DONER)["price"] == 8
    _, text = act(web, "/undo", change=str(ayran["id"]))
    assert "Geri alındı: Ayran" in text and product(AYRAN)["price"] == 2.5 and product(DONER)["price"] == 8
    act(web, "/undo", change=str(ayran["id"]))  # double tap
    assert product(DONER)["price"] == 8
    act(web, "/undo", change=str(doner["id"]))
    assert db.get_active_menu(RID) == original
    assert page(web, "/changes").count("Geri alındı") == 2


def test_change_after_an_undo_can_be_undone_too(web):
    save(web, DONER, price="8")
    act(web, "/undo", change="1")
    save(web, DONER, price="9")
    assert [c["undoable"] for c in db.list_panel_changes(RID)] == [True, False]
    act(web, "/undo", change="2")
    assert product(DONER)["price"] == 7.5


def test_import_ends_undo(web):
    save(web, DONER, price="8")
    db.save_menu(RID, MENU_FILE)
    act(web, "/undo", change="1")
    assert product(DONER)["price"] == 7.5 and "Geri al<" not in page(web, "/changes")


def test_settings_are_listed_but_not_undoable(web):
    act(web, "/min-order", amount="15")
    act(web, "/min-order", amount="15")
    act(web, "/hours/4", closed="1")
    text = page(web, "/changes")
    assert text.count("Minimum tutar 12,00 € → 15,00 €") == 1 and "Cuma: 09:00 – 23:00 → kapalı" in text
    assert "Geri al<" not in text


def test_garbage_in_the_undo_form_and_the_note(web):
    save(web, DONER, price="8")
    for change in ("", "x", "9" * 40, "-1", "²"):
        code, text = act(web, "/undo", change=change)
        assert code == 400 and "Geri alınmadı" in text
    assert product(DONER)["price"] == 8
    for note in ("change", "change|x", "undone|99", "change|1|2|3"):
        web.set_cookie("panel_note", note, domain="bot.example.com", path="/panel")
        assert get(web, "/panel/menu").status_code == 200


@pytest.mark.parametrize("path", ["/menu/7/remove", "/menu/7/sale", "/undo"])
def test_form_addresses_opened_again_lead_to_the_menu(web, path):
    assert get(web, "/panel" + path).headers["Location"] == "/panel/menu"


@pytest.mark.parametrize("path", ["/menu/new", "/menu/7", "/menu/7/remove", "/menu/7/sale", "/undo"])
def test_every_form_needs_the_session_and_its_key(web, path):
    data = {**fields(web, "/menu/7"), "price": "8", "state": "off_open", "change": "1"}
    before = db.get_active_menu(RID)
    assert browser().post("/panel" + path, base_url=BASE, data=data).status_code == 401
    assert web.post("/panel" + path, base_url=BASE, data={**data, "key": "x"}).status_code == 403
    assert db.get_active_menu(RID) == before and db.get_unavailable(RID) == {}


# --- PDF, admin, old buttons -------------------------------------------------------------------

def test_pdf_with_the_old_menu_is_not_sent(client, web):
    db.update_restaurant(RID, pdf_url="https://example.com/menu.pdf")
    save(web, KUNEFE, allergens=["milk"])
    assert app.menu_pdf_url(restaurant()) and "PDF" not in page(web)  # prices in it are still right
    save(web, DONER, price="8")
    assert app.menu_pdf_url(restaurant()) is None and "artık gönderilmiyor" in page(web)
    save(web, KUNEFE, allergens=["milk", "wheat"])
    assert app.menu_pdf_url(restaurant()) is None
    act(web, "/undo", change="3")
    act(web, "/undo", change="2")
    assert app.menu_pdf_url(restaurant())
    save(web, DONER, price="8")
    admin.main(["set", "--slug", "test", "pdf_url=https://example.com/new.pdf"])
    assert app.menu_pdf_url(restaurant()) == "https://example.com/new.pdf"
    save(web, DONER, price="9")
    admin.main(["pdf-updated", "--slug", "test"])
    assert app.menu_pdf_url(restaurant())


def test_no_word_about_a_pdf_that_does_not_exist(web):
    save(web, DONER, price="8")
    assert "PDF" not in page(web)


def test_menu_file_does_not_overwrite_the_owners_changes(web, tmp_path, capsys):
    save(web, DONER, price="8")
    path = tmp_path / "menu.json"
    path.write_text(json.dumps(MENU_FILE), encoding="utf-8")
    with pytest.raises(SystemExit):
        admin.main(["import-menu", "--slug", "test", "--menu", str(path)])
    assert product(DONER)["price"] == 8
    capsys.readouterr()
    admin.main(["export-menu", "--slug", "test"])
    exported = capsys.readouterr().out
    version, menu = db.get_active_menu(RID)
    assert json.loads(exported) == {"exported_from": f"test, version {version}", **menu}
    path.write_text(exported, encoding="utf-8")
    admin.main(["import-menu", "--slug", "test", "--menu", str(path)])  # nothing changed since the export
    assert db.get_active_menu(RID)[1] == menu
    save(web, DONER, price="8,50")
    with pytest.raises(SystemExit):
        admin.main(["import-menu", "--slug", "test", "--menu", str(path)])
    path.write_text(json.dumps(MENU_FILE), encoding="utf-8")
    admin.main(["import-menu", "--slug", "test", "--menu", str(path), "--force"])
    assert product(DONER)["price"] == 7.5
    admin.main(["import-menu", "--slug", "test", "--menu", str(path)])  # the file is current now


def test_old_variant_button_means_what_was_written_on_it(web):
    save(web, DONER, variants="Hähnchenfleisch\nRindfleisch\nSeitan")
    menu = restaurant().menu
    assert menu_lists.parse_selection(menu, "var:7:0", "Rindfleisch")["variant"] == "Rindfleisch"
    save(web, DONER, variants="Hähnchenfleisch\nSeitan")
    assert menu_lists.parse_selection(restaurant().menu, "var:7:0", "Rindfleisch") is None


# --- languages, tenants ----------------------------------------------------------------------------

@pytest.mark.parametrize("lang, words", [("de", "Preis 7,50 € → 8,00 €"), ("en", "price €7.50 → €8.00")])
def test_pages_speak_the_owners_language(web, lang, words):
    db.update_restaurant(RID, owner_lang=lang)
    _, text = save(web, DONER, price="8,00")
    assert words in text and "Kaydet" not in page(web, "/menu/7")


def test_all_texts_exist_in_every_language():
    assert all(set(texts) == {"tr", "de", "en"} for texts in panel_menu.TEXTS.values())
    refused = set(re.findall(r'Refused\("(\w+)"\)', open(menu_edit.__file__).read()))
    assert refused <= set(panel_menu.TEXTS)


def test_the_other_restaurant_is_never_touched(client, web):
    other = add_restaurant(slug="b", name="Zweitladen", number="+4930123456", phone_number_id="200002")
    before = db.get_active_menu(other)
    phone_b = browser()
    log_in(phone_b, link(client, phone_number_id="200002"))
    save(web, DONER, price="8")
    act(web, "/menu/5/sale", state="off_open")
    assert db.get_active_menu(other) == before and db.get_unavailable(other) == {}
    act(phone_b, "/undo", change="1")
    assert product(DONER)["price"] == 8 and "Döner" not in page(phone_b, "/changes")
