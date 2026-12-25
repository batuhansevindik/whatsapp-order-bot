"""The owner's panel, campaigns: list, form, on/off, delete, undo, and what customers get from it."""

import copy
import re
from datetime import date, timedelta

import pytest

import campaign_edit
import campaigns
import db
import menu_edit
import panel
import panel_campaigns
import panel_changes
from conftest import MENU_FILE, RID, add_restaurant, restaurant
from test_panel import base_url, browser, get, web  # noqa: F401 (fixtures)
from test_panel_menu import page, save as save_product, submit
from test_qa_panel_menu import alert, confirm_id, place, remove, summary, tap, toast, undo_last

SIS, KUNEFE, AYRAN, DONER, KOLA = 2, 5, 6, 7, 9
BUNDLE, DRINK, MONDAY = 0, 1, 2  # the places in menu.json; the last one is switched off
TOMORROW, YESTERDAY = (str(date.today() + timedelta(days=n)) for n in (1, -1))


@pytest.fixture(autouse=True)
def _open(open_now):
    pass


def rules():
    return restaurant().menu["campaigns"]


def only(*wanted):
    """Start with these campaigns only."""
    db.save_menu(RID, {**copy.deepcopy(MENU_FILE), "campaigns": list(wanted)})


def form(web, where):
    """What the browser would send for the form on this page. `where`: a place or a type."""
    text = page(web, f"/campaigns/{'new/' if isinstance(where, str) else ''}{where}")
    form = text[text.index('<form class="after"'):]
    form = form[:form.index("</form>")]
    data = {name: value for name, value in re.findall(r'<input[^>]*name="(\w+)"[^>]*? value="([^"]*)"', form)
            if name not in ("days", "free", "qty")}
    for name in ("days", "free"):
        data[name] = re.findall(rf'name="{name}" value="(\d+)" checked', form)
    if data["kind"] == "bundle":
        data["product"] = [(re.findall(r'value="(\d+)" selected', s) or [""])[0]
                           for s in re.findall(r"<select.*?</select>", form, re.S)]
        data["qty"] = re.findall(r'name="qty"[^>]*value="([^"]*)"', form)
    return data


def save(web, where, **changes):
    path = f"/campaigns/{'new/' if isinstance(where, str) else ''}{where}"
    return submit(web, path, {**form(web, where), **changes})


def act(web, number, what, **data):
    kept = {k: v for k, v in form(web, number).items() if k in ("key", "seen")}
    return submit(web, f"/campaigns/{number}/{what}", {**kept, **data})


NEW_BUNDLE = dict(product=["2", "9", ""], qty=["1", "1", "1"], price="13")


# --- the list and the forms ---------------------------------------------------------------

def test_list_shows_name_price_days_and_state(web):
    text = page(web, "/campaigns")
    assert "Döner menü (2 döner + ayran) 15,00 € (ayrı ayrı 17,50 €)" in text and "her gün" in text
    assert "<s>Pazartesi %10 indirim</s><small>Pazartesi</small></span><b class=\"bad\">Kapalı" in text


def test_no_campaigns(web):
    only()
    assert "Henüz kampanya yok." in page(web, "/campaigns")


def test_all_texts_exist_in_every_language():
    assert all(set(t) == {"tr", "de", "en"} for t in {**panel_campaigns.TEXTS, **panel_changes.TEXTS}.values())
    source = open(campaign_edit.__file__).read() + open(panel_campaigns.__file__).read()
    assert set(re.findall(r'Refused\("(\w+)"\)', source)) <= set(panel.TEXTS)


def test_no_text_of_one_screen_overwrites_another():
    names = [name for module in ("panel", "panel_menu", "panel_changes", "panel_campaigns", "panel_summary")
             for name in re.findall(r'^    "(\w+)": \{', open(f"{module}.py").read(), re.M)]
    assert len(names) == len(set(names)) > 100


@pytest.mark.parametrize("lang", ["tr", "de", "en"])
@pytest.mark.parametrize("path", ["", "/new", "/new/bundle", "/new/free_item", "/new/percent", "/0", "/1", "/2"])
def test_every_page_in_every_language(web, lang, path):
    db.update_restaurant(RID, owner_lang=lang)
    assert get(web, "/panel/campaigns" + path).status_code == 200


# --- adding --------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, sent, rule, name", [
    ("bundle", NEW_BUNDLE, dict(items=[{"id": 2, "qty": 1}, {"id": 9, "qty": 1}], price=13.0),
     "1 Tavuk Şiş + 1 Kola, birlikte 13,00 €"),
    ("bundle", dict(product=["7"], qty=["1"], price="6", days=["1"]), dict(items=[{"id": 7, "qty": 1}], price=6.0, days=["tue"]),
     "1 Döner, birlikte 6,00 €"),
    ("bundle", dict(product=["7", "7", "6"], qty=["1", "2", "1"], price="20,50"),
     dict(items=[{"id": 7, "qty": 3}, {"id": 6, "qty": 1}], price=20.5), "3 Döner + 1 Ayran, birlikte 20,50 €"),
    ("free_item", dict(free=["9", "6"], min="25"), dict(item_ids=[6, 9], min_subtotal=25.0),
     "25,00 € ve üzeri bedava: Ayran veya Kola"),
    ("percent", dict(percent="12,5", valid_until="", until=TOMORROW, days=[str(d) for d in range(7)]),
     dict(percent=12.5, min_subtotal=0.0, valid_until=TOMORROW), "%12,5 indirim"),
    ("percent", dict(percent="10 %", min="30"), dict(percent=10.0, min_subtotal=30.0), "%10 indirim, 30,00 € ve üzeri"),
])
def test_added_campaign(web, kind, sent, rule, name):
    only()
    code, text = save(web, kind, **sent)
    assert code == 303 and f"Kampanya eklendi: {name}" in toast(text) and "Geri al" in text
    assert rules() == [{"id": "campaign_1", "type": kind, **rule}]
    assert campaigns.validate_rules(restaurant().menu) == []
    assert name in page(web, "/campaigns/0")
    assert {k: v for k, v in form(web, 0).items() if k != "seen"}  # opens again


def test_added_campaign_counts_for_the_next_customer(client, fake_claude, web):
    save(web, "bundle", **NEW_BUNDLE)
    text = summary(client, fake_claude, "de", (SIS, 1, None), (KOLA, 1, None))
    assert "🎁 1 Tavuk Şiş + 1 Kola für 13,00 € = -2,50 €" in text and "13,00 €" in text


def test_percentages_stay_last(web):
    save(web, MONDAY, percent="20")
    save(web, "bundle", **NEW_BUNDLE)
    assert [r["type"] for r in rules()] == ["bundle", "free_item", "bundle", "percent"]


@pytest.mark.parametrize("kind, sent, message", [
    ("bundle", dict(product=["", ""], qty=["1", "1"], price="5"), "En az bir ürün"),
    ("bundle", dict(product=["99"], qty=["1"], price="5"), "En az bir ürün"),
    ("bundle", dict(product=["x"], qty=["1"], price="5"), "En az bir ürün"),
    ("bundle", dict(product=["7"], qty=["0"], price="5"), "En az bir ürün"),
    ("bundle", dict(product=["7"], qty=[""], price="5"), "En az bir ürün"),
    ("bundle", dict(product=["7"], qty=["21"], price="100"), "En az bir ürün"),
    ("bundle", dict(product=["7", "7"], qty=["-3", "20"], price="100"), "En az bir ürün"),
    ("bundle", dict(product=["7"], qty=["1"], price="7,50"), "ucuz olmalı"),
    ("bundle", dict(product=["7"], qty=["1"], price=""), "Fiyatı"),
    ("bundle", dict(product=["7"], qty=["1"], price="0"), "Fiyatı"),
    ("free_item", dict(free=[], min="25"), "Bedava olabilecek"),
    ("free_item", dict(free=["99"], min="25"), "Bedava olabilecek"),
    ("free_item", dict(free=["6"], min=""), "En az sepet tutarını"),
    ("free_item", dict(free=["6"], min="0"), "En az sepet tutarını"),
    ("percent", dict(percent=""), "1 ile 99"), ("percent", dict(percent="100"), "1 ile 99"),
    ("percent", dict(percent="0"), "1 ile 99"), ("percent", dict(percent="-5"), "1 ile 99"),
    ("percent", dict(percent="10", min="abc"), "En az sepet tutarını"),
    ("percent", dict(percent="10", until=YESTERDAY), "geçmişte"), ("percent", dict(percent="10", until="31.12."), "geçerli bir tarih"),
    ("percent", dict(percent="60"), "Yarıdan fazla"), ("bundle", dict(product=["2"], qty=["1"], price="1,30"), "Yarıdan fazla"),
    ("free_item", dict(free=["2"], min="15"), "Yarıdan fazla"),
])
def test_refused_with_what_was_typed(web, kind, sent, message):
    code, text = save(web, kind, **sent)
    assert code == 400 and message in alert(text) and len(rules()) == 3
    for field in ("price", "min", "percent"):
        assert f'value="{sent[field]}"' in text if sent.get(field) else True


def test_big_discount_needs_a_tick_for_exactly_this_campaign(web):
    _, text = save(web, "percent", percent="60")
    tick = re.search(r'name="discount_ok" value="(\w+)"', text).group(1)
    assert save(web, "percent", percent="90", discount_ok=tick)[0] == 400
    assert save(web, "percent", percent="60", discount_ok=tick)[0] == 303


def test_the_same_campaign_is_not_added_twice(web):
    db.change_menu(RID, lambda m, _: ({**m, "campaigns": m["campaigns"][:2]}, "x", {}))
    sent = {**form(web, "bundle"), **NEW_BUNDLE}
    first, again = (submit(web, "/campaigns/new/bundle", sent) for _ in range(2))
    assert first[0] == again[0] == 303 and toast(first[1]) == toast(again[1]) != ""  # a double tap
    assert len(rules()) == 3
    act(web, 2, "switch", state="off")
    code, text = submit(web, "/campaigns/new/bundle", sent)
    assert code == 400 and "listede zaten var" in alert(text)


def test_not_more_than_20(web):
    only(*({"type": "percent", "percent": n} for n in range(1, 21)))
    assert "En fazla 20" in alert(save(web, "percent", percent="30")[1])


# --- changing -------------------------------------------------------------------------------

def test_unchanged_form_changes_nothing(web):
    for number in (BUNDLE, DRINK, MONDAY):
        code, text = save(web, number)
        assert code == 303 and "Değişiklik yok" in toast(text)
    assert db.list_panel_changes(RID) == []


def test_changed_campaign_keeps_its_id_and_state_but_not_an_untrue_name(web):
    code, text = save(web, MONDAY, percent="15", days=["1"])
    assert code == 303
    assert "Pazartesi %10 indirim (Pazartesi) → %15 indirim (Salı)" in toast(text)
    rule = rules()[MONDAY]
    assert rule["id"] == MENU_FILE["campaigns"][MONDAY]["id"] and rule["active"] is False and "name" not in rule


def test_a_new_last_day_keeps_the_name(web):
    save(web, BUNDLE, until=TOMORROW)
    assert rules()[BUNDLE] == {**MENU_FILE["campaigns"][BUNDLE], "valid_until": TOMORROW}


def test_save_and_undo_leave_the_rest_alone(web):
    before = restaurant().menu
    save(web, BUNDLE, price="14")
    assert rules()[1:] == before["campaigns"][1:]
    _, text = undo_last(web)
    assert "Geri alındı: Kampanya değişti" in toast(text) and "<h1>Kampanya</h1>" in text
    assert restaurant().menu["campaigns"] == before["campaigns"]


def test_an_old_page_changes_the_right_campaign_or_nothing(web):
    old = {**form(web, DRINK), "min": "40"}
    act(web, BUNDLE, "remove")
    assert submit(web, f"/campaigns/{DRINK}", old)[0] == 303  # it is in another place now
    assert rules()[0]["min_subtotal"] == 40 and rules()[1] == MENU_FILE["campaigns"][MONDAY]
    code, text = submit(web, f"/campaigns/{DRINK}", {**old, "min": "50"})  # changed meanwhile
    assert code == 409 and "bu arada değişti" in alert(text) and "Kampanya ekle" in text
    assert rules()[0]["min_subtotal"] == 40


def test_double_tap_on_save_shows_the_first_answer(web):
    sent = {**form(web, BUNDLE), "price": "14"}
    first, again = (submit(web, f"/campaigns/{BUNDLE}", sent) for _ in range(2))
    assert first[0] == again[0] == 303 and toast(first[1]) == toast(again[1]) != ""
    assert len(db.list_panel_changes(RID)) == 1


def test_the_type_cannot_be_changed(web):
    assert submit(web, f"/campaigns/{BUNDLE}", {**form(web, BUNDLE), "kind": "percent", "percent": "10"})[0] == 409
    assert submit(web, f"/campaigns/{BUNDLE}", {**form(web, BUNDLE), "kind": "x"})[0] == 404


# --- on, off, delete ---------------------------------------------------------------------------

def test_switch_off_and_on(client, fake_claude, web):
    code, text = act(web, BUNDLE, "switch", state="off")
    assert code == 303 and "Kampanya kapatıldı: Döner menü" in toast(text) and rules()[BUNDLE]["active"] is False
    assert 'value="off" class="stop" aria-pressed="true"' in text  # the same page, the buttons did not move
    _, again = act(web, BUNDLE, "switch", state="off")
    assert toast(again) == toast(text) and len(db.list_panel_changes(RID)) == 1
    assert "🎁" not in summary(client, fake_claude, "de", (DONER, 2, "Rindfleisch"), (AYRAN, 1, None))
    _, text = act(web, BUNDLE, "switch", state="on")
    assert "Kampanya açıldı" in toast(text) and rules()[BUNDLE]["active"]


def test_campaign_that_cannot_run_is_not_switched_on(web):
    only({"type": "percent", "percent": 10, "valid_until": YESTERDAY, "active": False},
         {"type": "bundle", "items": [{"id": AYRAN, "qty": 1}], "price": 9.0, "active": False})
    code, text = act(web, 0, "switch", state="on")
    assert code == 400 and "geçmişte" in alert(text)
    code, text = act(web, 1, "switch", state="on")
    assert code == 400 and "ucuz olmalı" in alert(text)
    assert all(r["active"] is False for r in rules())


def test_expired_campaign_is_shown_as_expired_and_can_be_renewed(web):
    only({"type": "percent", "percent": 10, "valid_until": YESTERDAY})
    assert "Süresi doldu" in page(web, "/campaigns") and "Süresi doldu" in page(web, "/campaigns/0")
    save(web, 0, until=TOMORROW)
    assert "Süresi doldu" not in page(web, "/campaigns") and rules()[0]["valid_until"] == TOMORROW


def test_delete_twice_and_undo(web):
    sent = {k: v for k, v in form(web, DRINK).items() if k in ("key", "seen")}
    first, again = (submit(web, f"/campaigns/{DRINK}/remove", sent) for _ in range(2))
    assert first[0] == again[0] == 303 and "Kampanya silindi: 25 €" in toast(first[1]) and toast(again[1]) == toast(first[1])
    assert len(rules()) == 2
    undo_last(web)
    assert rules() == MENU_FILE["campaigns"]
    assert submit(web, f"/campaigns/{DRINK}/remove", {**sent, "seen": "x"})[0] == 409


def test_addresses_opened_again(web):
    for path in ("/campaigns/0/switch", "/campaigns/0/remove"):
        assert get(web, "/panel" + path).headers["Location"].endswith("/panel/campaigns")
    assert get(web, "/panel/undo").headers["Location"].endswith("/panel/changes")
    assert get(web, "/panel/campaigns/99").status_code == 404 and get(web, "/panel/campaigns/new/x").status_code == 404


def test_only_logged_in_and_with_the_form_key(client, web):
    stranger = browser()
    for path in ("/campaigns", "/campaigns/0", "/campaigns/new", "/campaigns/new/percent", "/summary"):
        assert get(stranger, "/panel" + path).status_code == 401
    for path in ("/campaigns/0", "/campaigns/new/bundle", "/campaigns/0/switch", "/campaigns/0/remove", "/rate"):
        assert submit(stranger, path, {"key": "x"})[0] in (401, 403)
        assert submit(web, path, {**form(web, 0), "key": "x"})[0] in (400, 403)
    assert rules() == MENU_FILE["campaigns"]


def test_other_restaurant_is_never_touched(client, web):
    other = add_restaurant(slug="b", name="Zweitladen", number="+4930123456", phone_number_id="200002")
    save(web, "bundle", **NEW_BUNDLE)
    act(web, BUNDLE, "remove")
    assert db.get_active_menu(other)[1]["campaigns"] == MENU_FILE["campaigns"] and db.list_panel_changes(other) == []


# --- with the menu screen --------------------------------------------------------------------------

def test_removing_a_product_tells_which_new_campaign_goes(web):
    only()
    save(web, "bundle", **NEW_BUNDLE)
    _, text = remove(web, KOLA)
    assert "Silinen kampanya: 1 Tavuk Şiş + 1 Kola, birlikte 13,00 €" in toast(text) and rules() == []


def test_renamed_product_is_in_the_name_of_the_campaign(web):
    only()
    save(web, "bundle", **NEW_BUNDLE)
    save_product(web, KOLA, name="Cola Zero")
    assert "1 Tavuk Şiş + 1 Cola Zero, birlikte 13,00 €" in page(web, "/campaigns")


# --- customers in the middle of an order --------------------------------------------------------------

ORDER = ((DONER, 2, "Rindfleisch"), (AYRAN, 1, None))


@pytest.mark.parametrize("change", ["off", "removed", "dearer"])
def test_lost_discount_is_shown_before_it_is_ordered(client, fake_claude, web, change):
    assert "15,00 €" in summary(client, fake_claude, "de", *ORDER)
    old = confirm_id()
    if change == "dearer":
        save(web, BUNDLE, price="17")
    else:
        act(web, BUNDLE, "switch" if change == "off" else "remove", state="off")
    text = tap(client, fake_claude, old, "ok")
    assert db.get_order(RID, 1) is None and ("17,00 €" if change == "dearer" else "17,50 €") in text
    tap(client, fake_claude, old, "ok")  # the button of the old summary
    assert db.get_order(RID, 1) is None
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)["total"] == (17 if change == "dearer" else 17.5)


def test_new_discount_reaches_an_open_cart(client, fake_claude, web):
    only()
    assert "17,50 €" in summary(client, fake_claude, "de", *ORDER)
    save(web, "percent", percent="10")
    text = tap(client, fake_claude, confirm_id(), "ok")
    order = db.get_order(RID, 1)
    assert (order["total"] if order else "15,75 €" in text)
    if order is None:
        tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)["total"] == 15.75


def test_sent_order_keeps_its_discount(client, fake_claude, web):
    place(client, fake_claude, "de", *ORDER)
    act(web, BUNDLE, "remove")
    order = db.get_order(RID, 1)
    assert order["total"] == 15 and order["discount_total"] == 2.5


# --- the pure part ---------------------------------------------------------------------------------------

def test_campaign_edit_never_changes_its_input():
    menu, today = copy.deepcopy(MENU_FILE), date.today()
    values = campaign_edit.values_of(menu["campaigns"][0])
    seen = campaign_edit.fingerprint(values)
    campaign_edit.save_campaign(menu, 0, {**values, "price": 14.0}, today, seen)
    campaign_edit.save_campaign(menu, None, {**values, "price": 14.0}, today)
    campaign_edit.switch(menu, 0, False, today, seen)
    campaign_edit.remove_campaign(menu, 0, seen)
    assert menu == MENU_FILE


def test_menu_without_campaigns_can_get_one():
    menu = {k: v for k, v in MENU_FILE.items() if k != "campaigns"}
    values = {"type": "percent", "days": [], "valid_until": None, "min_subtotal": 0.0, "percent": 10.0}
    assert len(campaign_edit.save_campaign(menu, None, values, date.today())[0]["campaigns"]) == 1
    with pytest.raises(menu_edit.Refused):
        campaign_edit.remove_campaign(menu, 0, "x")
