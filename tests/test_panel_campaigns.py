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
from test_qa_panel_menu import alert, confirm_id, place, remove, say, summary, tap, toast, undo_last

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
    kept = {k: v for k, v in form(web, number).items() if k in ("key", "seen", "version")}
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
    ("percent", dict(percent="60"), "indirime kadar"), ("bundle", dict(product=["2"], qty=["1"], price="1,30"), "indirime kadar"),
    ("free_item", dict(free=["2"], min="15"), "indirime kadar"),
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
    assert "Pazartesi %10 indirim (Pazartesi) → %15 indirim (Salı, hâlâ kapalı)" in toast(text)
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
    sent = {k: v for k, v in form(web, DRINK).items() if k in ("key", "seen", "version")}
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


# --- campaigns that meet --------------------------------------------------------------------------------------

def percent(n, **more):
    return {"type": "percent", "percent": n, **more}


def test_a_copy_can_neither_be_made_by_a_change_nor_be_switched_on(web):
    only(percent(10, id="a"), percent(20, id="b"), percent(20, id="c", active=False))
    assert "listede zaten var" in alert(save(web, 1, percent="10")[1])
    code, text = act(web, 2, "switch", state="on")
    assert code == 400 and "listede zaten var" in alert(text) and rules()[2]["active"] is False
    code, _ = save(web, "percent", percent="10", start=TOMORROW)  # another one: it starts later
    assert code == 303


def test_campaigns_that_take_more_than_half_together_are_confirmed(web):
    only(percent(40, days=["mon"]), percent(20, days=["mon"], active=False), percent(40, days=["mon"], active=False))
    assert save(web, "percent", percent="40", days=["1"])[0] == 303  # never on the same day
    code, text = save(web, "percent", percent="30", days=["0", "2"])
    assert code == 400 and "%58 indirime kadar" in alert(text)
    tick = re.search(r'name="discount_ok" value="(\w+)"', text).group(1)
    assert save(web, "percent", percent="30", days=["0", "2"], discount_ok=tick)[0] == 303


def test_switching_on_asks_too_when_the_discounts_add_up(web):
    only(percent(40), percent(30, active=False))
    code, text = act(web, 1, "switch", state="on")
    assert code == 400 and "Bu kadar indirim doğru, aç" in text and 'type="checkbox" name="discount_ok"' not in text
    ok = re.search(r'name="discount_ok" value="(\w+)"', text).group(1)
    code, text = act(web, 1, "switch", state="on", discount_ok=ok)
    assert code == 303 and "Kampanya açıldı" in toast(text) and rules()[1]["active"]


def test_double_tap_with_twins_touches_one(web):
    twin = percent(10)
    only({**twin, "name": "Neujahr"}, {**twin, "name": "Stammkunden"}, dict(twin), dict(twin))
    for number, left in ((0, 3), (1, 2)):
        sent = {k: v for k, v in form(web, number).items() if k in ("key", "seen", "version")}
        first, again = (submit(web, f"/campaigns/{number}/remove", sent) for _ in range(2))
        assert first[0] == again[0] == 303 and len(rules()) == left
    assert rules()[0]["name"] == "Stammkunden"


def test_imported_campaign_the_form_would_refuse_can_be_switched_on_again(web):
    only({"type": "free_item", "item_ids": [AYRAN]}, {"type": "bundle", "items": [{"id": AYRAN, "qty": 25}], "price": 60})
    for number in (0, 1):
        act(web, number, "switch", state="off")
        code, text = act(web, number, "switch", state="on")
        if code == 400:  # free without a minimum: can be the whole cart
            ok = re.search(r'name="discount_ok" value="(\w+)"', text).group(1)
            code, _ = act(web, number, "switch", state="on", discount_ok=ok)
        assert code == 303 and rules()[number]["active"]


# --- dates --------------------------------------------------------------------------------------------------------

def test_first_day(web):
    save(web, "percent", percent="10", start=TOMORROW)
    assert rules()[3]["valid_from"] == TOMORROW and "Henüz başlamadı" in page(web, "/campaigns")
    assert "Henüz başlamadı" in page(web, "/campaigns/3")
    save(web, 3, start="")
    assert "valid_from" not in rules()[3]


def test_dates_without_a_valid_day_are_refused(web):
    today = date.today()
    assert "bir gün yok" in alert(save(web, "percent", percent="10", start=str(today + timedelta(9)), until=TOMORROW)[1])
    day = str((today.weekday() + 3) % 7)
    assert "bir gün yok" in alert(save(web, "percent", percent="10", days=[day], until=TOMORROW)[1])
    assert save(web, "percent", percent="10", days=[day], until=str(today + timedelta(3)))[0] == 303


def test_expired_campaign_says_so_when_switched_on(web):
    only(percent(10, valid_until=YESTERDAY))
    code, text = act(web, 0, "switch", state="on")
    assert code == 400 and "geçmişte" in alert(text)


def test_imported_date_without_dashes_stays(web):
    only(percent(10, valid_until="20301231"))
    save(web, 0, percent="15")
    assert rules()[0]["valid_until"] == "2030-12-31"


def test_product_page_shows_the_state(web):
    only({"type": "free_item", "min_subtotal": 25, "item_ids": [AYRAN], "valid_until": YESTERDAY})
    assert "bedava: Ayran (Süresi doldu)" in page(web, f"/menu/{AYRAN}")


def test_own_name_with_the_removed_product_goes(web):
    only({"type": "free_item", "min_subtotal": 25, "item_ids": [AYRAN, KOLA], "name": {"de": "Gratis Ayran"}},
         {"type": "free_item", "min_subtotal": 30, "item_ids": [AYRAN, KOLA], "name": {"de": "Gratis-Getränk"}})
    remove(web, AYRAN)
    assert "name" not in rules()[0] and rules()[1]["name"] == {"de": "Gratis-Getränk"}


def test_currency_of_the_setting_is_in_the_confirmation(web):
    db.update_restaurant(RID, currency="CHF")
    assert "13.00 CHF" in toast(save(web, "bundle", **NEW_BUNDLE)[1])


# --- the lost discount ------------------------------------------------------------------------------------------------

def test_lost_discount_is_told_next_to_a_new_price(client, fake_claude, web):
    say(client, fake_claude, "...", add_items=[{"id": DONER, "quantity": 2, "variant": "Rindfleisch"}, {"id": AYRAN, "quantity": 1}])
    save_product(web, AYRAN, price="2,60")
    act(web, BUNDLE, "remove")
    text = say(client, fake_claude, "fertig", wants_checkout=True)
    assert "Ayran: 2,50 € → 2,60 €, Rabatt: 2,50 € → 0,00 €" in text
    assert "Rabatt: " not in say(client, fake_claude, "Kortumstr. 1", address="Kortumstr. 1").split("Ihre Bestellung")[0]


def test_lower_price_is_no_lost_discount(client, fake_claude, web):
    say(client, fake_claude, "...", add_items=[{"id": DONER, "quantity": 2, "variant": "Rindfleisch"}, {"id": AYRAN, "quantity": 1}])
    save_product(web, AYRAN, price="2")
    assert "Rabatt" not in say(client, fake_claude, "fertig", wants_checkout=True)


def test_lost_discount_is_told_in_the_language_of_the_answer(client, fake_claude, web):
    say(client, fake_claude, "...", add_items=[{"id": DONER, "quantity": 2, "variant": "Rindfleisch"}, {"id": AYRAN, "quantity": 1}])
    act(web, BUNDLE, "remove")
    assert "İndirim: 2,50 € → 0,00 €" in say(client, fake_claude, "tamam bu kadar", language="tr", wants_checkout=True)


# --- the second review ---------------------------------------------------------------------------------------------

def test_two_deletes_at_the_same_moment_both_say_deleted(web, monkeypatch):
    sent = {k: v for k, v in form(web, 0).items() if k in ("key", "seen", "version")}
    real, first = db.change_menu, []

    def together(*args):  # the other tap gets in after the check at the start
        monkeypatch.setattr(db, "change_menu", real)
        first.append(submit(web, "/campaigns/0/remove", sent))
        return real(*args)
    monkeypatch.setattr(db, "change_menu", together)
    code, text = submit(web, "/campaigns/0/remove", sent)
    assert code == first[0][0] == 303 and toast(text) == toast(first[0][1]) and "silindi" in toast(text)
    assert len(rules()) == 2


def test_two_equal_changes_from_two_pages_are_two_changes(web):
    only(percent(10), percent(10), percent(30))
    assert act(web, 0, "remove")[0] == act(web, 0, "remove")[0] == 303
    assert len(rules()) == 1
    only(percent(10), percent(20))
    save(web, 0, percent="15")
    code, text = save(web, 1, percent="15")
    assert code == 400 and "listede zaten var" in alert(text)


def test_confirmation_counts_only_for_the_discount_that_was_shown(web):
    only(percent(40, active=False), percent(30))
    _, text = act(web, 0, "switch", state="on")
    old = re.search(r'name="discount_ok" value="(\w+)"', text).group(1)
    save(web, 1, percent="50")
    code, text = act(web, 0, "switch", state="on", discount_ok=old)
    assert code == 400 and "%70 indirime kadar" in alert(text)


def test_imported_campaign_with_uneven_numbers_can_be_confirmed(web):
    only(percent(40), percent(33.333, active=False))
    _, text = act(web, 1, "switch", state="on")
    ok = re.search(r'name="discount_ok" value="(\w+)"', text).group(1)
    assert act(web, 1, "switch", state="on", discount_ok=ok)[0] == 303
    only(percent(33.333))
    assert save(web, 0, days=["1"])[0] == 303 and rules()[0]["percent"] == 33.33


def test_changes_logged_before_campaigns_could_be_changed_are_still_shown(web):
    db.log_panel_change(RID, "changed", {"id": DONER, "name": "Döner", "fields": {"price": [7.5, 8.0]}, "bundles": [
        {"names": {"de": "Menü", "tr": "Menü", "en": "Menu"}, "price": 15.0, "regular": 18.5, "active": True}]})
    assert "Kampanya: Menü 15,00 € (ayrı ayrı 18,50 €)" in page(web, "/changes")


@pytest.mark.parametrize("name, product, untrue", [
    ('Gratis Cola "XL" ab 25 €', 'Cola "XL"', True), ("Gratis Getränk zum kleinen Preis", "Eis", False),
    ({"de": "Gratis ayran"}, "Ayran", True), (None, "Ayran", False)])
def test_own_name_mentions_a_product(name, product, untrue):
    assert campaigns.names_product({"name": name}, product) == untrue


# --- the pure part ---------------------------------------------------------------------------------------

def test_campaign_edit_never_changes_its_input():
    menu, today = copy.deepcopy(MENU_FILE), date.today()
    values = campaign_edit.values_of(menu["campaigns"][0])
    seen = campaign_edit.key_of(menu["campaigns"][0])
    campaign_edit.save_campaign(menu, 0, {**values, "price": 14.0}, today, seen)
    campaign_edit.save_campaign(menu, None, {**values, "price": 14.0}, today)
    campaign_edit.switch(menu, 0, False, today, seen)
    campaign_edit.remove_campaign(menu, 0, seen)
    assert menu == MENU_FILE


def test_menu_without_campaigns_can_get_one():
    menu = {k: v for k, v in MENU_FILE.items() if k != "campaigns"}
    values = {"type": "percent", "days": [], "valid_from": None, "valid_until": None, "min_subtotal": 0.0, "percent": 10.0}
    assert len(campaign_edit.save_campaign(menu, None, values, date.today())[0]["campaigns"]) == 1
    with pytest.raises(menu_edit.Refused):
        campaign_edit.remove_campaign(menu, 0, "x")
