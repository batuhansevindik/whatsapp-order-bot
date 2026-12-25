"""
QA of the menu page in the owner's panel: hurried owners, customers in the
middle of an order while the menu changes, a random comparison with a small
independent model, and the truth of the texts.

QA_SCALE=20 makes the random part twenty times longer; QA_SEED moves it.
"""

import copy
import html
import json
import os
import random
import re

import pytest

import admin
import app
import db
import menu_edit
import menu_lists
import panel_menu
import tenants
from conftest import CUSTOMER, MENU_FILE, OWNER, RID, message_text, restaurant, send
from test_panel import BASE, base_url, browser, get, link, log_in, web  # noqa: F401 (fixtures)
from test_panel_menu import act, fields, page, product, save, submit

SCALE = int(os.environ.get("QA_SCALE", "1"))
SEED = int(os.environ.get("QA_SEED", "0"))
ADANA, SIS, LAHMACUN, CORBA, KUNEFE, AYRAN, DONER, DURUM, KOLA = range(1, 10)
NEW = dict(name="Pide", price="9,50", category="ana_yemek", allergens=["wheat", "milk"])


def import_items(*items, **menu):
    """Activate a menu file with these products, checked like `admin.py import-menu` does."""
    document = {**{k: v for k, v in MENU_FILE.items() if k not in ("items", "campaigns")}, "items": list(items), **menu}
    assert tenants.validate_menu(document) == []
    db.save_menu(RID, document)


def remove(web, item_id):
    return act(web, f"/menu/{item_id}/remove", seen=fields(web, f"/menu/{item_id}")["seen"])


def undo_last(web):
    return act(web, "/undo", change=str(next(c["id"] for c in db.list_panel_changes(RID) if c["undoable"])))


def alert(text):
    found = re.search(r'role="alert">(.*?)</p>', text)
    return found.group(1) if found else ""


def toast(text):
    found = re.search(r'role="status">(.*?)</p>', text, re.S)
    return found.group(1) if found else ""


def tap(client, fake, reply_id, title="", **said):
    """A tap. If the bot has to ask Claude about it, the model answers `said`."""
    fake.replies[:] = []
    fake.queue(**said)
    answer = send(client, title, reply_id=reply_id)
    fake.replies[:] = []
    return answer


def say(client, fake, words, **said):
    return tap(client, fake, "", words, **said)


def confirm_id():
    """The id of the confirm button the customer saw last."""
    sent = app.whatsapp_cloud.post.__self__.to(CUSTOMER)
    ids = [b["reply"]["id"] for m in sent if m.get("type") == "interactive"
           for b in m["interactive"]["action"].get("buttons", [])]
    return [i for i in ids if i.startswith("confirm:")][-1]


def cart():
    state = db.get_flow_state(RID, CUSTOMER) or {}
    return [(line["id"], line["qty"], line["variant"]) for line in state.get("cart", [])]


# ==========================================================================================
# 1. A hurried owner
# ==========================================================================================

def test_price_notations_are_right_or_refused_never_guessed(web):
    data = fields(web, "/menu/7")
    for typed, stored in (("8", 8), ("8,5", 8.5), ("8.50", 8.5), ("08,50", 8.5), (" 8,50 € ", 8.5), ("€8.50", 8.5), ("8,50\u00a0€", 8.5)):
        assert submit(web, "/menu/7", {**data, "price": typed})[0] == 303 and product(DONER)["price"] == stored, typed
        undo_last(web)
    for typed in ("8,", ",50", "8,-", "8,50 EUR", "1.000,00", "8,50,00", "8:50", "+8", "8e0", "٨", "８", "nan", "inf", "8 50", "0", "0,00"):
        code, text = submit(web, "/menu/7", {**data, "price": typed})
        assert code == 400 and "Fiyatı 7,50 gibi yaz" in alert(text) and product(DONER)["price"] == 7.5, typed


def test_odd_names_reach_owner_and_customer_unchanged(client, fake_claude, open_now, web):
    names = {"  Pide \t mit  Käse ": "Pide mit Käse", "Pide\u00a0Käse": "Pide Käse", "Pide 🧀": "Pide 🧀", "🍕 Pizza": "🍕 Pizza",
             "Pide 👨‍🍳": "Pide 👨‍🍳", "\u202ePide\u202c": "Pide", "\ufeffLahm": "Lahm", "Pide {price} %s": "Pide {price} %s",
             "{{ 7*7 }}": "{{ 7*7 }}", 'Pide "XL" & <i>': 'Pide "XL" & <i>', "بيتزا": "بيتزا", "5": "5"}
    data = {**fields(web, "/menu/new"), **NEW}
    for item_id, (typed, stored) in enumerate(names.items(), 10):
        code, text = submit(web, "/menu/new", {**data, "name": typed})
        assert code == 303 and f"{stored} eklendi, 9,50 €" in toast(text), typed
        assert stored in page(web, f"/menu/{item_id}")
        assert f"- 1x {stored} = " in tap(client, fake_claude, f"item:{item_id}", stored), typed
    assert all(n in page(web) and n in page(web, "/changes") for n in names.values())


def test_names_without_a_letter_or_digit_are_refused(web):
    data = {**fields(web, "/menu/new"), **NEW}
    for name in ("🍕🍕", "\u200b", "...", "\u202e", "€", ""):
        code, text = submit(web, "/menu/new", {**data, "name": name})
        assert code == 400 and "adını yaz" in alert(text) and len(restaurant().menu["items"]) == 9, name


def test_invisible_characters_of_a_pasted_name_do_not_split_the_word(web):
    save(web, None, **{**NEW, "name": "Hähn\u00adchen\u200bpfanne"})  # soft hyphen (PDF, Word), zero width space (web)
    assert product(10)["name"] == "Hähnchenpfanne"


def test_variant_pasted_from_a_mac_can_be_chosen_by_typing(client, fake_claude, open_now, web):
    save(web, SIS, variants="Ha\u0308hnchen\nPute")  # "ä" as two characters, looks the same
    tap(client, fake_claude, f"item:{SIS}", "Tavuk Şiş")
    say(client, fake_claude, "Hähnchen", variant_choice="Hähnchen")
    assert cart()[0][2] is not None


def test_same_name_in_another_encoding_is_taken(web):
    code, _ = save(web, None, **{**NEW, "name": "Do\u0308ner"})
    assert code == 400


def test_variants_with_blank_lines_and_spaces(web):
    save(web, SIS, variants="\n\n  mit   Reis \r\n\r\n\tmit Pommes\n   \n")
    assert product(SIS)["variants"] == ["mit Reis", "mit Pommes"]


@pytest.mark.parametrize("variants", ["Rind\nrind", "Rind\n Rind ", "Rind", "Rind, Huhn"])
def test_doubtful_variants_are_refused_and_kept(web, variants):
    code, text = save(web, SIS, variants=variants)
    assert code == 400 and "2 ile 10" in alert(text) and variants in text and "variants" not in product(SIS)


@pytest.mark.parametrize("missing", ["name", "price", "category", "variants", "allergens", "seen"])
def test_form_that_arrives_without_a_field(web, missing):
    data = {**fields(web, "/menu/7"), "price": "8"}
    data.pop(missing, None)
    before = copy.deepcopy(product(DONER))
    code, _ = submit(web, "/menu/7", data)
    if missing == "variants":  # an empty field: the same as clearing it
        assert code == 303 and "variants" not in product(DONER)
    elif missing == "allergens":
        assert code == 303 and product(DONER).get("allergens") is None
    else:
        assert code == 400 and product(DONER) == before


def test_three_taps_on_save_change_once(web):
    data = {**fields(web, "/menu/7"), "price": "8"}
    assert [submit(web, "/menu/7", data)[0] for _ in range(3)] == [303] * 3
    assert len(db.list_panel_changes(RID)) == 1


def test_second_tap_on_save_still_says_what_was_saved(web):
    data = {**fields(web, "/menu/7"), "price": "8"}
    web.post("/panel/menu/7", base_url=BASE, data=data)
    web.delete_cookie("panel_note", domain="bot.example.com", path="/panel")  # the phone dropped the first answer
    code, text = submit(web, "/menu/7", data)
    assert code == 303 and toast(text)


def test_second_tap_on_remove_does_not_say_nothing_was_changed(web):
    data = {**fields(web, "/menu/5")}
    web.post("/panel/menu/5/remove", base_url=BASE, data=data)
    web.delete_cookie("panel_note", domain="bot.example.com", path="/panel")
    _, text = submit(web, "/menu/5/remove", data)
    assert product(KUNEFE) is None and "hiçbir şey değişmedi" not in text


def test_undo_that_came_too_late_says_so(client, web):
    second = browser()
    log_in(second, link(client))
    _, text = save(web, DONER, price="8")
    change = re.search(r'name="change" value="(\d+)"', text).group(1)
    save(second, AYRAN, price="3")
    _, text = act(web, "/undo", change=change)
    assert product(DONER)["price"] == 8 and (toast(text) or alert(text))


def test_old_new_product_page_after_back(web):
    data = {**fields(web, "/menu/new"), **NEW}
    submit(web, "/menu/new", data)
    code, text = submit(web, "/menu/new", {**data, "price": "10,50"})
    assert code == 400 and "zaten var" in alert(text) and product(10)["price"] == 9.5
    remove(web, 10)
    assert submit(web, "/menu/new", data)[0] == 303 and product(11)["price"] == 9.5


def test_two_phones_rename_two_products_to_the_same_name(client, web):
    second = browser()
    log_in(second, link(client))
    one, two = ({**fields(p, f"/menu/{i}"), "name": "Spezial"} for p, i in ((web, 2), (second, 3)))
    assert submit(web, "/menu/2", one)[0] == 303
    assert submit(second, "/menu/3", two)[0] == 400 and product(3)["name"] == "Lahmacun"


def test_old_form_after_change_and_undo_is_valid_again(web):
    old = {**fields(web, "/menu/7"), "price": "8,50"}
    save(web, DONER, price="8")
    undo_last(web)
    assert submit(web, "/menu/7", old)[0] == 303 and product(DONER)["price"] == 8.5


# --- unusual imported data -------------------------------------------------------------------

UNUSUAL = [
    dict(id="12", name="Text-ID", price="6.50", category="tatli"),
    dict(id=0, name="ID null", price=6.5, category="tatli"),
    dict(id=13, name="Gratis Brot", price=0, category="tatli"),
    dict(id=14, name="Catering für 40 Personen mit allem", price=890, category="tatli"),
    dict(id=15, name="Nur eine Variante", price=6.5, category="tatli", variants=["Rind"]),
    dict(id=16, name="Lange Varianten", price=6.5, category="tatli", variants=["Rindfleisch mit Käse und Zwiebeln groß"] * 2),
    dict(id=17, name="Leere Felder", price=6.5, category="tatli", variants=None, allergens=None),
    dict(id=18, name="Doppelt", price=6.5, category="tatli", variants=[]),
    dict(id=19, name="Doppelt", price=8.5, category="tatli", allergens=["milk", "milk", "eggs"]),
    dict(id=20, name="Ohne Liste", price=6.5, category="geheim"),
    dict(id=21, name="Extra Feld", price=6.5, category="tatli", image="x.png"),
    dict(id=22, name="Zwölf", price=6.5, category="tatli", variants=[f"Sorte {n}" for n in range(12)]),
]


def test_unusual_imported_products_can_get_a_new_price_and_be_removed(web):
    import_items(*copy.deepcopy(UNUSUAL))
    for item in UNUSUAL[:: 1 if SCALE > 1 else 2] + UNUSUAL[1:2]:
        new_price_remove_undo(web, item)


def new_price_remove_undo(web, item):
    item_id, old = int(item["id"]), float(item["price"])
    new = old * 1.1 if 0 < old <= 400 else 7 if old == 0 else 490
    typed = f"{new:.2f}".replace(".", ",")
    path = f"/menu/{item_id}"
    code, text = submit(web, path, {**fields(web, path), "price": typed, "price_ok": str(round(new, 2))})
    assert code == 303 and product(item_id)["price"] == round(new, 2), alert(text)
    rest = {k: v for k, v in product(item_id).items() if k != "price"}
    expected = {k: v for k, v in item.items() if k != "price" and v not in (None, [])}
    if "allergens" in expected:
        expected["allergens"] = ["eggs", "milk"]
    assert rest == expected
    assert remove(web, item_id)[0] == 303 and product(item_id) is None
    for _ in range(2):
        undo_last(web)
    assert db.get_active_menu(RID)[1]["items"] == UNUSUAL


def test_stray_spaces_in_an_imported_long_name_do_not_block_a_new_price(web):
    codes = {}
    for extra in (dict(name="Döner  im Fladenbrot mit allem"), dict(name="Döner im Fladenbrot mit allem "),
                  dict(name="Pute", variants=["Rindfleisch mit Käse  und Zwiebeln", "Huhn"])):
        import_items(dict(id=1, price=7.5, category="ana_yemek", **extra))
        codes[str(extra)] = save(web, 1, price="8")[0]
    assert set(codes.values()) == {303}, codes


def test_imported_price_above_the_limit_can_stay_while_the_name_changes(web):
    import_items(dict(id=1, name="Catering", price=1200, category="ana_yemek"))
    assert save(web, 1, name="Catering groß")[0] == 303 and product(1)["price"] == 1200


def test_long_menu_with_many_categories(client, fake_claude, open_now, web):
    categories = [{"id": f"c{n}", "name": {"de": f"Kategorie {n}", "tr": f"Kategori {n}"}} for n in range(25)]
    import_items(*(dict(id=n, name=f"Produkt {n}", price=5 + n % 9, category=f"c{n % 25}") for n in range(1, 301)),
                 categories=categories)
    text = page(web)
    assert text.count('class="row"') == 300 and text.count("<h2>") == 25
    save(web, None, **{**NEW, "category": "c24"})
    assert product(301)["category"] == "c24"
    save(web, 299, category="c3")
    assert product(299)["category"] == "c3" and get(web, "/panel/changes").status_code == 200
    assert "kategori Kategori 24 → Kategori 3" in page(web, "/changes")


def test_campaign_with_days_and_dates_survives_edits_and_counts_the_bundle_check(web):
    rules = [dict(id="mi", type="bundle", items=[{"id": "1", "qty": 2}], price=13, days=["wed"], valid_from="2026-01-01",
                  valid_until="2027-12-31", name="Mittwoch"),
             dict(id="gratis", type="free_item", min_subtotal=20, item_ids=["2"], days=["Friday"]),
             dict(id="alles", type="percent", percent=5, valid_until="2020-01-01")]
    import_items(dict(id="1", name="Pizza", price=7.5, category="x"), dict(id="2", name="Cola", price=2, category="x"),
                 campaigns=rules)
    _, text = save(web, 1, price="7")
    assert "kampanya" not in toast(text) and restaurant().menu["campaigns"] == rules
    _, text = save(web, 1, price="6,50")  # 2 x 6.50 = 13
    assert "kapanan kampanya: Mittwoch" in toast(text)
    _, text = remove(web, 2)
    assert "Silinen kampanya: 20,00 € ve üzeri bedava: Cola" in toast(text)
    assert [r["id"] for r in restaurant().menu["campaigns"]] == ["mi", "alles"]
    for _ in range(3):
        undo_last(web)
    assert restaurant().menu["campaigns"] == rules


# --- PDF, import, export ------------------------------------------------------------------------

PDF = "https://example.com/menu.pdf"


def test_undo_after_a_new_pdf_stops_the_pdf_again(web):
    db.update_restaurant(RID, pdf_url="https://example.com/old.pdf")
    save(web, DONER, price="8")
    admin.main(["set", "--slug", "test", f"pdf_url={PDF}"])  # made with 8,00
    undo_last(web)
    assert product(DONER)["price"] == 7.5 and app.menu_pdf_url(restaurant()) != PDF


def test_importing_the_exported_menu_does_not_send_the_old_pdf_again(web, tmp_path, capsys):
    db.update_restaurant(RID, pdf_url=PDF)  # made with 7,50
    save(web, DONER, price="8")
    capsys.readouterr()
    admin.main(["export-menu", "--slug", "test"])
    path = tmp_path / "menu.json"
    path.write_text(capsys.readouterr().out, encoding="utf-8")
    admin.main(["import-menu", "--slug", "test", "--menu", str(path), "--force"])
    assert product(DONER)["price"] == 8 and app.menu_pdf_url(restaurant()) is None


def test_export_change_import_works_as_the_error_message_says(web, tmp_path, capsys):
    save(web, DONER, price="8")
    capsys.readouterr()
    admin.main(["export-menu", "--slug", "test"])
    path = tmp_path / "menu.json"
    path.write_text(capsys.readouterr().out, encoding="utf-8")
    admin.main(["import-menu", "--slug", "test", "--menu", str(path)])


def test_new_product_in_a_file_is_not_born_sold_out(web):
    save(web, None, **NEW)  # id 10
    act(web, "/menu/10/sale", state="off_open")
    remove(web, 10)
    exported = copy.deepcopy(db.get_active_menu(RID)[1])  # ids 1 to 9: the next free one looks like 10
    exported["items"].append(dict(id=10, name="Baklava", price=4, category="tatli"))
    db.save_menu(RID, exported)
    assert 10 not in restaurant().menu["unavailable"]


# ==========================================================================================
# 2. Customers in the middle of an order
# ==========================================================================================

LANGS = {"de": ("Gesamt", "Speisekarte wurde gerade aktualisiert"), "tr": ("Toplam", "Menümüz az önce güncellendi"),
         "en": ("Total", "menu was just updated")}


def euro(amount, lang):
    return f"€{amount:.2f}" if lang == "en" else f"{amount:.2f} €".replace(".", ",")


def summary(client, fake, lang="de", *items):
    """Order `items` [(id, qty, variant)] up to the summary."""
    items = items or ((SIS, 2, None),)
    return say(client, fake, "Bestellung", language=lang, address="Kortumstr. 1", wants_checkout=True,
               add_items=[{"id": i, "quantity": q, "variant": v} for i, q, v in items])


def place(client, fake, lang="de", *items):
    summary(client, fake, lang, *items)
    return tap(client, fake, confirm_id(), "ok")


@pytest.mark.parametrize("lang, answer", [("de", "tap"), ("tr", "tap"), ("en", "tap"), ("de", "typed"), ("en", "typed"), ("tr", "long yes")])
def test_new_price_at_the_summary_is_shown_before_it_is_ordered(client, fake_claude, open_now, web, lang, answer):
    total, changed = LANGS[lang]

    def yes():
        if answer == "tap":
            return tap(client, fake_claude, button, "ok")
        words = "evet" if answer == "typed" else "evet lütfen, çabuk olsun"
        return say(client, fake_claude, words, language=lang, answer="yes")

    assert f"{total}: {euro(25, lang)}" in summary(client, fake_claude, lang)
    button = confirm_id()
    save(web, SIS, price="13,50")
    text = yes()
    assert changed in text and f"{total}: {euro(27, lang)}" in text and db.get_order(RID, 1) is None
    button = confirm_id()
    undo_last(web)
    text = yes()
    assert changed in text and f"{total}: {euro(25, lang)}" in text and db.get_order(RID, 1) is None
    button = confirm_id()
    assert euro(25, lang) in yes() and db.get_order(RID, 1)["total"] == 25


@pytest.mark.parametrize("change", ["rename", "swap prices"])
def test_change_with_the_same_total_is_shown_too(client, fake_claude, open_now, web, change):
    summary(client, fake_claude, "de", (SIS, 1, None), (KUNEFE, 1, None))  # 12.50 + 6.50
    old = confirm_id()
    if change == "rename":
        save(web, SIS, name="Tofu-Spieß")
    else:
        save(web, SIS, price="6,50", price_ok="6.5")
        save(web, KUNEFE, price="12,50", price_ok="12.5")
    # A question in between must not make the old button valid.
    say(client, fake_claude, "Ist da Milch drin?", allergen_question=[KUNEFE])
    text = tap(client, fake_claude, old, "ok")
    assert db.get_order(RID, 1) is None and ("Tofu-Spieß" in text or "Künefe = 12,50 €" in text)


def test_note_typed_after_a_menu_change_is_kept_and_seen(client, fake_claude, open_now, web):
    summary(client, fake_claude)
    save(web, SIS, price="13,50")
    text = say(client, fake_claude, "Nussallergie!", note=["Nussallergie"], answer="yes")
    assert "Nussallergie" in text and "27,00 €" in text and db.get_order(RID, 1) is None


def test_removed_product_at_the_summary_below_the_minimum_now(client, fake_claude, open_now, web):
    summary(client, fake_claude, "de", (SIS, 1, None), (AYRAN, 1, None))
    remove(web, SIS)
    text = tap(client, fake_claude, confirm_id(), "ok")
    assert "Mindestbestellwert" in text and "2,50 €" in text and db.get_order(RID, 1) is None


def test_product_that_got_variants_is_asked_for(client, fake_claude, open_now, web):
    summary(client, fake_claude)
    save(web, SIS, variants="Reis\nPommes")
    assert "Reis / Pommes" in tap(client, fake_claude, confirm_id(), "ok")
    text = tap(client, fake_claude, f"var:{SIS}:1", "Pommes")
    assert "2x Tavuk Şiş (Pommes) = 25,00 €" in text
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)["items"][0]["name"] == "Tavuk Şiş (Pommes)"


def test_renamed_variant_is_asked_again(client, fake_claude, open_now, web):
    summary(client, fake_claude, "de", (DONER, 1, "Rindfleisch"), (DONER, 2, "Hähnchenfleisch"))
    save(web, DONER, variants="Rind\nHähnchenfleisch")
    assert "Rind / Hähnchenfleisch" in tap(client, fake_claude, confirm_id(), "ok")
    text = tap(client, fake_claude, f"var:{DONER}:0", "Rind")
    assert "1x Döner (Rind)" in text and "2x Döner (Hähnchenfleisch)" in text and "22,50 €" in text


@pytest.mark.parametrize("how", ["product removed", "variants removed", "added product undone"])
def test_answer_for_a_product_that_is_gone_is_not_used_for_the_next_one(client, fake_claude, open_now, web, how):
    first = DONER
    if how == "added product undone":
        save(web, None, **{**NEW, "variants": "Rindfleisch\nTofu"})
        first = 10
    text = say(client, fake_claude, "Döner und Dürüm", add_items=[{"id": first, "quantity": 1}, {"id": DURUM, "quantity": 1}])
    assert ("Pide" if first == 10 else "Döner") in text and "Dürüm" not in text
    if how == "product removed":
        remove(web, DONER)
    elif how == "variants removed":
        save(web, DONER, variants="")
    else:
        undo_last(web)
    text = tap(client, fake_claude, f"var:{first}:0", "Rindfleisch", variant_choice="Rindfleisch")
    assert (DURUM, 1, "Rindfleisch") not in cart(), text


def test_same_with_sold_out_asks_for_the_next_product(client, fake_claude, open_now, web):
    say(client, fake_claude, "Döner und Dürüm", add_items=[{"id": DONER, "quantity": 1}, {"id": DURUM, "quantity": 1}])
    act(web, f"/menu/{DONER}/sale", state="off_today")
    text = tap(client, fake_claude, f"var:{DONER}:0", "Rindfleisch", variant_choice="Rindfleisch")
    assert cart() == [(DURUM, 1, None)] and "Dürüm" in text


def test_sold_out_product_that_is_then_removed_is_named(client, fake_claude, open_now, web):
    texts = []
    for lang in LANGS:
        summary(client, fake_claude, lang, (SIS, 1, None), (KUNEFE, 1, None))
        act(web, f"/menu/{KUNEFE}/sale", state="off_open")
        remove(web, KUNEFE)
        texts.append(tap(client, fake_claude, confirm_id(), "ok").split("\n")[0])
        undo_last(web)
        act(web, f"/menu/{KUNEFE}/sale", state="on_sale")
        db.clear_history(RID, CUSTOMER)
    assert all("Künefe" in t for t in texts), texts


def test_customer_is_told_that_a_product_left_the_cart(client, fake_claude, open_now, web):
    say(client, fake_claude, "...", add_items=[{"id": SIS, "quantity": 1}, {"id": KUNEFE, "quantity": 1}])
    remove(web, KUNEFE)
    text = say(client, fake_claude, "ein Ayran", add_items=[{"id": AYRAN, "quantity": 1}])
    assert "Künefe" in text or LANGS["de"][1] in text, (text, cart())


def test_removing_units_after_the_variants_are_gone(client, fake_claude, open_now, web):
    say(client, fake_claude, "3 Döner", add_items=[{"id": DONER, "quantity": 1, "variant": "Rindfleisch"},
                                                  {"id": DONER, "quantity": 2, "variant": "Hähnchenfleisch"}])
    save(web, DONER, variants="")
    text = say(client, fake_claude, "2 Döner weg", remove_items=[{"id": DONER, "quantity": 2}])
    assert sum(q for _, q, _ in cart()) == 1, text


@pytest.mark.parametrize("change", ["remove", "rename variants", "no variants"])
def test_which_one_should_i_remove_while_the_product_changes(client, fake_claude, open_now, web, change):
    say(client, fake_claude, "3 Döner", add_items=[{"id": DONER, "quantity": 1, "variant": "Rindfleisch"},
                                                  {"id": DONER, "quantity": 2, "variant": "Hähnchenfleisch"},
                                                  {"id": AYRAN, "quantity": 1}])
    assert "Welche Variante" in say(client, fake_claude, "ein Döner weg", remove_items=[{"id": DONER, "quantity": 1}])
    if change == "remove":
        remove(web, DONER)
    else:
        save(web, DONER, variants="Rind\nHuhn" if change == "rename variants" else "")
    text = tap(client, fake_claude, f"var:{DONER}:1", "Hähnchenfleisch", variant_choice="Hähnchenfleisch")
    assert text and "Es ist ein Problem" not in text
    assert sum(q for i, q, _ in cart() if i == DONER) == (0 if change == "remove" else 2)


def test_old_rows_and_buttons_of_a_changed_menu(client, fake_claude, open_now, web):
    save(web, None, **NEW)
    tap(client, fake_claude, "item:2", "Tavuk Şiş")
    save(web, SIS, price="13,50")
    assert "2x Tavuk Şiş = 27,00 €" in tap(client, fake_claude, "item:2", "Tavuk Şiş")
    undo_last(web)
    undo_last(web)
    tap(client, fake_claude, "item:10", "Pide")
    assert cart() == [(SIS, 2, None)]


def test_sent_order_keeps_what_was_ordered(client, fake_claude, open_now, web):
    place(client, fake_claude, "de", (SIS, 2, None))
    before = db.get_order(RID, 1)
    remove(web, SIS)
    text = say(client, fake_claude, "Hausnummer 12", address="Kortumstr. 12")
    after = db.get_order(RID, 1)
    assert "Kortumstr. 12" in text and after["items"] == before["items"] and after["total"] == 25
    assert "2x Tavuk Şiş" in message_text(app.whatsapp_cloud.post.__self__.to(OWNER)[-1])


@pytest.mark.parametrize("other_change", [False, True], ids=["no change", "another product changed"])
def test_allergy_after_the_order_still_finds_the_allergen(client, fake_claude, open_now, web, other_change):
    save(web, KUNEFE, allergens=["pistachios", "milk"])
    place(client, fake_claude, "de", (KUNEFE, 3, None))
    if other_change:
        save(web, DONER, price="8")
    text = say(client, fake_claude, "Ich habe eine Pistazienallergie!", note=["Pistazienallergie"], states_allergy=True)
    assert "Pistazienallergie" in db.get_order(RID, 1)["customer_note"]
    assert "Künefe enthält: Pistazien" in text, text


@pytest.mark.parametrize("how", ["sold out", "removed"])
def test_new_address_for_an_emptied_second_cart_does_not_move_the_sent_order(client, fake_claude, open_now, web, how):
    place(client, fake_claude)
    tap(client, fake_claude, f"item:{KUNEFE}", "Künefe")
    if how == "removed":
        remove(web, KUNEFE)
    else:
        act(web, f"/menu/{KUNEFE}/sale", state="off_today")
    say(client, fake_claude, "bu kadar", wants_checkout=True)
    say(client, fake_claude, "Bahnhofstr. 9", address="Bahnhofstr. 9")
    assert db.get_order(RID, 1)["delivery_address"] == "Kortumstr. 1"


def test_allergy_just_after_closing_reaches_the_kitchen_although_a_product_is_gone(client, fake_claude, monkeypatch, web):
    monkeypatch.setattr(app, "is_within_working_hours", lambda *a, **k: True)
    place(client, fake_claude)
    tap(client, fake_claude, f"item:{DONER}", "Döner")  # a second order: the bot asks which meat
    remove(web, DONER)
    monkeypatch.setattr(app, "is_within_working_hours", lambda *a, **k: False)
    text = say(client, fake_claude, "Ich habe eine Nussallergie!", note=["Nussallergie"], states_allergy=True)
    assert "Nussallergie" in db.get_order(RID, 1)["customer_note"], text


def test_variant_typed_that_is_also_a_product(client, fake_claude, open_now, web):
    save(web, None, **{**NEW, "name": "Pommes"})
    save(web, SIS, variants="Reis\nPommes")
    assert "Reis / Pommes" in tap(client, fake_claude, f"item:{SIS}", "Tavuk Şiş")
    say(client, fake_claude, "Pommes", variant_choice="Pommes")
    assert cart() == [(SIS, 1, "Pommes")]


def test_product_removed_while_the_yes_is_read_is_not_ordered(client, fake_claude, open_now, web, monkeypatch):
    summary(client, fake_claude)
    real = fake_claude._create

    def slow(**kwargs):
        remove(web, SIS)
        return real(**kwargs)
    monkeypatch.setattr(fake_claude.messages, "create", slow)
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1) is None


def test_change_of_another_product_does_not_stop_a_confirmation(client, fake_claude, open_now, web):
    summary(client, fake_claude)
    save(web, KUNEFE, allergens=["milk"])
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1) is not None


# ==========================================================================================
# 4. What the owner reads
# ==========================================================================================

def test_campaign_that_is_switched_off_is_not_called_a_campaign_of_the_product(web):
    save(web, DONER, price="6")  # a slip: the bundle is switched off
    _, text = save(web, DONER, price="7,50")  # corrected by hand, not with undo
    assert restaurant().menu["campaigns"][0]["active"] is False and "kampanya" not in toast(text)
    assert "Bu ürün şu kampanyada: Döner menü" not in page(web, f"/menu/{DONER}")


def test_owner_is_told_that_a_removed_product_left_a_campaign_that_stays(web):
    _, text = remove(web, KOLA)  # README: "A removed product leaves its campaigns. The owner is told both."
    assert restaurant().menu["campaigns"][1]["item_ids"] == [AYRAN] and "içecek bedava" in toast(text)


def test_first_undo_button_is_found_after_many_other_entries(web):
    save(web, DONER, price="8")
    for n in range(55):
        db.log_panel_change(RID, "min_order", {"old": n, "new": n + 1})
    assert 'name="change" value="1"' in page(web, "/changes")


def test_undo_all_of_many_changes(web):
    for n in range(55):
        db.change_menu(RID, lambda m, _, n=n: (m, "changed", {"name": "Döner", "fields": {"price": [n, n + 1]}}))
    for change in range(55, 5, -1):
        assert db.undo_menu_change(RID, change)
    assert 'name="change" value="5"' in page(web, "/changes")


def test_unchanged_product_with_spaces_makes_no_entry(web):
    import_items(dict(id=1, name="Döner ", price=7.5, category="ana_yemek"))
    save(web, 1)
    assert db.list_panel_changes(RID) == []


@pytest.mark.parametrize("lang, words", [
    ("tr", ["ad Döner → Dönerteller", "fiyat 7,50 € → 8,00 €", "kategori Ana yemekler → Tatlılar",
            "seçenekler Rindfleisch / Hähnchenfleisch → yok", "alerjenler bilinmiyor → yok"]),
    ("de", ["Name Döner → Dönerteller", "Preis 7,50 € → 8,00 €", "Kategorie Hauptgerichte → Desserts",
            "Varianten Rindfleisch / Hähnchenfleisch → keine", "Allergene unbekannt → keine"]),
    ("en", ["name Döner → Dönerteller", "price €7.50 → €8.00", "category Main dishes → Desserts",
            "options Rindfleisch / Hähnchenfleisch → none", "allergens unknown → none"])])
def test_message_names_every_changed_field(web, lang, words):
    db.update_restaurant(RID, owner_lang=lang)
    _, text = save(web, DONER, name="Dönerteller", price="8.00", category="tatli", variants="", none="1")
    assert all(w in toast(text) for w in words)
    _, text = undo_last(web)
    assert all(w in toast(text) for w in words) and page(web, "/changes").count("<s>") == 1


def test_removal_message_and_the_form_agree(web):
    before = page(web, f"/menu/{AYRAN}")
    assert "Yalnızca bu ürünle çalışan kampanya da silinir" in before
    assert "kampanya" not in page(web, f"/menu/{KUNEFE}").split("<main>")[1].lower()


def test_error_page_never_carries_the_success_of_another_change(web):
    save(web, DONER, price="8")
    code, text = save(web, DONER, price="abc")
    assert code == 400 and not toast(text)


# ==========================================================================================
# 3. Random sequences against an independent model
# ==========================================================================================

class Model:
    """What the menu should be, kept as plain data and written without looking at menu_edit."""

    def __init__(self, document):
        self.items = {int(i["id"]): self.norm(i) for i in document["items"]}
        self.rules = copy.deepcopy(document["campaigns"])
        self.undo, self.log, self.top, self.off = [], 0, max(self.items), {}
        self.printed = copy.deepcopy(self.items)

    @staticmethod
    def norm(item):
        codes = item.get("allergens")
        return dict(name=item["name"], price=float(item["price"]), category=item["category"],
                    variants=list(item.get("variants") or []), allergens=None if codes is None else frozenset(codes))

    def snapshot(self):
        return copy.deepcopy((self.items, self.rules))

    @property
    def stale(self):
        """Does the PDF, made for the first menu, show anything else?"""
        def paper(items):
            return {i: {k: v for k, v in item.items() if self.printed.get(i, item)[k] is not None} for i, item in items.items()}
        return paper(self.items) != paper(self.printed)

    def did(self, before):
        self.undo.append(before)
        self.log += 1
        for rule in self.rules:
            if rule["type"] == "bundle" and rule.get("active", True):
                full = sum(round(self.items[p["id"]]["price"] * 100) * p["qty"] for p in rule["items"])
                if round(rule["price"] * 100) >= full:
                    rule["active"] = False

    def drop(self, item_id):
        del self.items[item_id]
        for rule in self.rules:
            if rule["type"] == "free_item":
                rule["item_ids"] = [i for i in rule["item_ids"] if i != item_id]
        self.rules = [r for r in self.rules if r["type"] == "percent" or r.get("item_ids")
                      or r["type"] == "bundle" and all(p["id"] != item_id for p in r["items"])]


def random_values(rng, model):
    codes = rng.sample(["milk", "eggs", "wheat", "sesame", "walnuts"], rng.randint(0, 3))
    return dict(name=f"{rng.choice(['Pide', 'Börek', 'Çay', 'Wrap 🌯', 'Köfte'])} {rng.randint(1, 5)}",
                price=rng.choice([1, 2.5, 3.05, 4.99, 7.5, 9.9, 14.35, 60]), category=rng.choice(["ana_yemek", "tatli", "icecek"]),
                variants=rng.choice([[], [], ["klein", "groß"], ["Rind", "Huhn", "Tofu", "Käse"]]), allergens=frozenset(codes))


def as_form(form, values):
    codes = values["allergens"]
    form = {**form, "name": values["name"], "price": f"{values['price']:.2f}".replace(".", ","),
            "category": values["category"], "variants": "\r\n".join(values["variants"]), "allergens": sorted(codes or [])}
    form.pop("none", None)
    return {**form, "none": "1"} if codes == frozenset() else form


@pytest.mark.parametrize("seed", range(SEED, SEED + 3 * SCALE))
def test_random_edits_match_the_model(web, tmp_path, capsys, seed):
    rng = random.Random(seed)
    document = copy.deepcopy(MENU_FILE)
    document["campaigns"].append(dict(id="suppe", type="bundle", items=[{"id": 4, "qty": 1}, {"id": 9, "qty": 2}], price=9.0,
                                      days=["tue"], valid_until="2030-01-01"))
    db.save_menu(RID, document)
    model, path = Model(document), tmp_path / "menu.json"
    forms = {None: fields(web, "/menu/new")}  # pages still open on the other phone, maybe outdated
    key = forms[None]["key"]
    for step in range(13):
        op = rng.choices(["edit", "price", "add", "remove", "undo", "sale", "old form", "import"], [5, 5, 4, 4, 5, 3, 2, 1])[0]
        item_id, before = rng.choice(list(model.items)), model.snapshot()
        where = f"seed {seed} step {step}: {op} {item_id}"
        if op in ("edit", "price", "add", "old form"):
            target = None if op == "add" else item_id
            old = model.items.get(target)
            if op == "old form" and forms.get(item_id):
                form = forms[item_id]
            else:
                form = forms[target] = fields(web, f"/menu/{target or 'new'}")
            values = {**old, "price": round(old["price"] * rng.uniform(.6, 1.4), 2)} if op == "price" else random_values(rng, model)
            confirmed = rng.random() < .8
            data = {**as_form(form, values), **({"price_ok": str(values["price"])} if confirmed else {})}
            code, _ = submit(web, f"/menu/{target or 'new'}", data)
            taken = any(i != target and v["name"].casefold() == values["name"].casefold() for i, v in model.items.items())
            current = None if old is None else fields(web, f"/menu/{target}")["seen"]
            if old is None:
                prices = [v["price"] for v in model.items.values()]
                odd = not min(prices) / 3 <= values["price"] <= max(prices) * 2
            else:
                odd = values["price"] != old["price"] and not old["price"] * .7 <= values["price"] <= old["price"] * 1.3
            unread = old is not None and old["allergens"] is not None and values["allergens"] == old["allergens"] \
                and (values["name"] != old["name"] or set(values["variants"]) - set(old["variants"]))
            if values == old or old is None and values in model.items.values():
                assert code == 303, where
            elif code == 303:
                assert not taken and not unread and (confirmed or not odd), where
                if old is None:
                    model.top += 1
                    target = model.top
                    model.items[target] = values
                else:
                    model.items[target] = values
                model.did(before)
            else:
                assert taken or unread or odd and not confirmed or form["seen"] != current or op == "old form", where
        elif op == "remove":
            code, _ = submit(web, f"/menu/{item_id}/remove", {"key": key, "seen": fields(web, f"/menu/{item_id}")["seen"]})
            assert (code == 303) == (len(model.items) > 1), where
            if code == 303:
                model.drop(item_id)
                model.did(before)
        elif op == "undo":
            rows = db.list_panel_changes(RID, 500)
            open_ = [c["id"] for c in rows if c["undoable"]]
            assert len(open_) == bool(model.undo), where
            wrong = [c["id"] for c in rows if not c["undoable"]]
            if wrong:
                submit(web, "/undo", {"key": key, "change": str(rng.choice(wrong))})
            for change in open_ * 2:  # a double tap
                submit(web, "/undo", {"key": key, "change": str(change)})
            if open_:
                model.items, model.rules = model.undo.pop()
        elif op == "sale":
            state = rng.choice(["on_sale", "off_open", "off_today"])
            submit(web, f"/menu/{item_id}/sale", {"key": key, "state": state})
            model.off.pop(item_id, None)
            if state != "on_sale":
                model.off[item_id] = state
        else:
            exported = copy.deepcopy(db.get_active_menu(RID)[1])
            model.top += 1
            exported["items"].append(dict(id=str(model.top), name=f"Import {model.top}", price=5, category="extra"))
            path.write_text(json.dumps(exported), encoding="utf-8")
            command = ["import-menu", "--slug", "test", "--menu", str(path)]
            if model.undo:
                with pytest.raises(SystemExit):
                    admin.main(command)
                command.append("--force")
            admin.main(command)
            model.items[model.top] = dict(name=f"Import {model.top}", price=5.0, category="extra", variants=[], allergens=None)
            model.undo = []
            model.off = {i: s for i, s in model.off.items() if i in model.items}

        document = db.get_active_menu(RID)[1]
        assert tenants.validate_menu(document) == [], where
        assert {int(i["id"]): Model.norm(i) for i in document["items"]} == model.items, where
        assert list(model.items) == [int(i["id"]) for i in document["items"]], where
        assert document["campaigns"] == model.rules, where
        assert restaurant().pdf_stale == model.stale and db.menu_edited_in_panel(RID) == bool(model.undo), where
        assert {i: "off_today" if t else "off_open" for i, t in db.get_unavailable(RID).items()} == model.off, where
        text, log = page(web), page(web, "/changes")
        assert text.count('class="row"') == len(model.items) and log.count('name="change"') == bool(model.undo), where
        assert all(v["name"] in text and euro(v["price"], "tr") in text for v in model.items.values()), where
        assert log.count('class="row"') == min(model.log, 50), where
        assert get(web, f"/panel/menu/{rng.choice(list(model.items))}").status_code == 200, where


def expected_total(document, lines):
    """Independent of campaigns.py: in cents, for the two active rules of menu.json."""
    price = {int(i["id"]): round(float(i["price"]) * 100) for i in document["items"]}
    left = {}
    for item_id, qty in lines:
        left[item_id] = left.get(item_id, 0) + qty
    subtotal = total = sum(price[i] * q for i, q in left.items())
    for rule in document["campaigns"]:
        if rule.get("active") is False:
            continue
        if rule["type"] == "bundle":
            times = min(left.get(p["id"], 0) // p["qty"] for p in rule["items"])
            total -= times * (sum(price[p["id"]] * p["qty"] for p in rule["items"]) - round(rule["price"] * 100))
            for p in rule["items"]:
                left[p["id"]] = left.get(p["id"], 0) - times * p["qty"]
        elif subtotal >= rule["min_subtotal"] * 100:
            total -= min((price[i] for i in rule["item_ids"] if left.get(i, 0) > 0), default=0)
    return total / 100


@pytest.mark.parametrize("seed", range(SEED, SEED + 3 * SCALE))
def test_random_customer_never_orders_what_was_not_shown(client, fake_claude, open_now, web, graph, seed):
    rng, orders = random.Random(seed), 0
    db.update_restaurant(RID, min_order=0)
    lang = ("de", "tr", "en")[seed % 3]
    key, old_buttons, shown = fields(web, "/menu/new")["key"], [], ""
    new_name = 0
    for step in range(30):
        items = restaurant().menu["items"]
        where = f"seed {seed} step {step}"
        if rng.random() < .3:
            in_cart = [i for i in items if i["id"] in [line[0] for line in cart()]]
            item = rng.choice(in_cart if in_cart and rng.random() < .6 else items)
            item_id, form = item["id"], fields(web, f"/menu/{item['id']}")
            what = rng.choice(["price", "price", "name", "name", "variants", "remove", "undo", "undo", "sale", "sale"])
            if what == "price" and item["price"] > 1:
                price = round(item["price"] * rng.uniform(.8, 1.25), 2)
                submit(web, f"/menu/{item_id}", {**form, "price": f"{price:.2f}"})
            elif what == "name":
                new_name += 1
                submit(web, f"/menu/{item_id}", {**form, "name": f"Neu {new_name}"})
            elif what == "variants":
                submit(web, f"/menu/{item_id}", {**form, "variants": rng.choice(["", "Rindfleisch\nTofu", "Tofu\nHähnchenfleisch\nMild"])})
            elif what == "remove" and len(items) > 4:
                submit(web, f"/menu/{item_id}/remove", form)
            elif what == "undo":
                for change in db.list_panel_changes(RID):
                    if change["undoable"]:
                        submit(web, "/undo", {"key": key, "change": str(change["id"])})
            elif what == "sale":
                submit(web, f"/menu/{item_id}/sale", {"key": key, "state": rng.choice(["on_sale", "on_sale", "off_today"])})
            continue
        before, menu = len(graph.to(CUSTOMER)), db.get_active_menu(RID)[1]
        state = db.get_flow_state(RID, CUSTOMER) or {}
        usual = {"VARIANT": "variant", "ADDRESS": "address", "CONFIRM": "confirm"}.get(state.get("stage"),
                                                                                       "checkout" if state.get("cart") else "item")
        move = usual if rng.random() < .7 else rng.choice(
            ["item", "item", "checkout", "variant", "confirm", "old", "yes", "remove", "address", "change"])
        any_id = rng.randint(1, 9)
        line = rng.choice(cart() or [(any_id, 1, None)])
        variants = next((i.get("variants") or [] for i in items if i["id"] == line[0]), []) or ["Rindfleisch"]
        n = rng.randrange(len(variants))
        if move == "item":
            name = next((i["name"] for i in items if i["id"] == any_id), "x")
            tap(client, fake_claude, f"item:{any_id}", name, language=lang)
        elif move == "checkout":
            tap(client, fake_claude, "checkout", "x", language=lang)
        elif move == "variant":
            tap(client, fake_claude, f"var:{line[0]}:{n}", variants[n], language=lang, variant_choice=variants[n])
        elif move in ("confirm", "old") and old_buttons:
            tap(client, fake_claude, old_buttons[-1] if move == "confirm" else rng.choice(old_buttons), "ok", language=lang)
        elif move == "yes":
            say(client, fake_claude, "ja", language=lang, answer="yes")
        elif move == "remove":
            say(client, fake_claude, "eins weg", language=lang, remove_items=[{"id": line[0], "quantity": 1}])
        elif move == "address":
            say(client, fake_claude, "Kortumstr. 1", language=lang, address="Kortumstr. 1")
        elif move == "change":
            tap(client, fake_claude, "change", "x", language=lang)
        texts = [message_text(m) for m in graph.to(CUSTOMER)[before:]]
        assert len(texts) <= 2 and not any("Es ist ein Problem" in t or "went wrong" in t or "Bir sorun" in t for t in texts), (where, texts)
        order = db.get_order(RID, orders + 1)
        if order:
            orders += 1
            assert f"{LANGS[lang][0]}: {euro(order['total'], lang)}" in shown, (where, shown, order)
            for i in order["items"]:
                assert f"- {i['quantity']}x {i['name']} = {euro(i['unit_price'] * i['quantity'], lang)}" in shown, (where, shown)
            assert shown.count("\n- ") == len(order["items"]), where
            assert order["total"] == expected_total(menu, [(i["menu_item_id"], i["quantity"]) for i in order["items"]]), where
            off = set(db.get_unavailable(RID))
            assert not off & {i["menu_item_id"] for i in order["items"]}, where
            app.db.set_order_status(RID, orders, db.ORDER_REJECTED)
            old_buttons, shown = [], ""
        for text in texts:
            if f"{LANGS[lang][0]}: " in text and not order:
                shown = text
                if len(graph.sent) and "confirm:" in json.dumps(graph.to(CUSTOMER)[-1]):
                    old_buttons.append(confirm_id())
    RESULTS.append(orders)


RESULTS = []


def test_random_customers_did_order_something():
    assert not RESULTS or sum(RESULTS) >= len(RESULTS)
