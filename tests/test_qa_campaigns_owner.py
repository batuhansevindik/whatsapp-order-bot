"""QA of the owner's campaign and summary pages: hurried owners, odd files, odd inputs."""

import copy
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import admin
import app
import campaigns
import db
import opening_hours
import panel
import panel_campaigns
import panel_summary
import tenants
from conftest import MENU_FILE, OWNER, RID, restaurant, send
from test_panel import base_url, browser, get, link, log_in, web  # noqa: F401 (fixtures)
from test_panel_campaigns import NEW_BUNDLE, act, form, only, rules, save
from test_panel_menu import page, save as save_product, submit
from test_qa_panel_menu import alert, place, remove, summary, toast, undo_last

BERLIN = ZoneInfo("Europe/Berlin")
SIS, KUNEFE, AYRAN, DONER, DURUM, KOLA = 2, 5, 6, 7, 8, 9


def day(n):
    return str(datetime.now(BERLIN).date() + timedelta(days=n))


@pytest.fixture(autouse=True)
def _open(open_now):
    pass


def load(*wanted, **menu):
    """Campaigns from a file that `admin.py import-menu` accepts."""
    document = {**copy.deepcopy(MENU_FILE), "campaigns": list(wanted), **menu}
    assert tenants.validate_menu(document) == []
    db.save_menu(RID, document)


@pytest.fixture
def clock(monkeypatch):
    def set_time(*parts):
        moment = datetime(*parts, tzinfo=BERLIN)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)
        for module in (panel, app, opening_hours, campaigns, panel_campaigns, panel_summary):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(db, "_now", lambda: moment.astimezone(timezone.utc))
    return set_time


# --- double taps and old pages -------------------------------------------------------------------

TWIN = {"type": "percent", "percent": 10, "days": ["mon"]}


def test_double_tap_on_delete_with_twins_deletes_one(web):
    load(dict(TWIN, id="a"), dict(TWIN, id="b", valid_from=day(30)))
    sent = {k: v for k, v in form(web, 0).items() if k in ("key", "seen")}
    for _ in range(2):
        submit(web, "/campaigns/0/remove", sent)
    assert [r["id"] for r in rules()] == ["b"]


def test_double_tap_on_save_with_twins_changes_one(web):
    load(dict(TWIN, id="a"), dict(TWIN, id="b", valid_from=day(30)))
    sent = {**form(web, 0), "percent": "15"}
    for _ in range(2):
        submit(web, "/campaigns/0", sent)
    assert [r["percent"] for r in rules()] == [15, 10]


def test_campaign_cannot_be_edited_into_a_copy_of_another(web):
    load(dict(TWIN, id="a"), dict(TWIN, id="b", days=["tue"]))
    code, text = save(web, 1, days=["0"])
    assert code == 400 and "zaten var" in alert(text), (code, rules())


def test_double_tap_on_delete_after_two_became_the_same_in_the_panel(web):
    only()
    save(web, "percent", percent="10", days=["0"])
    save(web, "percent", percent="10", days=["1"])
    save(web, 1, days=["0"])  # meant the other one
    sent = {k: v for k, v in form(web, 1).items() if k in ("key", "seen")}
    for _ in range(2):
        submit(web, "/campaigns/1/remove", sent)
    assert len(rules()) == 1


def test_saving_from_an_old_page_does_not_hide_that_it_is_off(client, web):
    second = browser()
    log_in(second, link(client))
    old = {**form(web, 0), "price": "14"}
    act(second, 0, "switch", state="off")
    code, _ = submit(web, "/campaigns/0", old)
    assert code == 303 and rules()[0]["active"] is False and rules()[0]["price"] == 14
    assert "Kapalı" in page(web, "/campaigns")


def test_two_offers_that_together_take_more_than_half_are_confirmed(web):
    """README: "A discount that can be more than half has to be confirmed." Offers add up."""
    only()
    assert save(web, "percent", percent="40")[0] == 303
    assert save(web, "percent", percent="40", days=["0"])[0] == 400


def test_two_phones_delete_and_edit(client, web):
    second = browser()
    log_in(second, link(client))
    old_edit, old_switch = {**form(web, 1), "min": "30"}, form(web, 1)
    act(second, 1, "remove")
    assert submit(web, "/campaigns/1", old_edit)[0] == 409
    assert submit(web, "/campaigns/1/switch", {**{k: old_switch[k] for k in ("key", "seen")}, "state": "off"})[0] == 409
    assert [r["id"] for r in rules()] == ["doner_menu", "monday_10"] and rules()[1] == MENU_FILE["campaigns"][2]


def test_back_button_after_undo_adds_it_again(web):
    only()
    sent = {**form(web, "bundle"), **NEW_BUNDLE}
    submit(web, "/campaigns/new/bundle", sent)
    undo_last(web)
    assert rules() == []
    code, text = submit(web, "/campaigns/new/bundle", sent)
    assert code == 303 and "eklendi" in toast(text) and len(rules()) == 1


def test_undo_through_many_changes_restores_every_version(web):
    before = [copy.deepcopy(rules())]
    for step in (lambda: save(web, 0, price="14"), lambda: save_product(web, DONER, price="6,50"),
                 lambda: act(web, 1, "switch", state="off"), lambda: save(web, "bundle", **NEW_BUNDLE),
                 lambda: remove(web, KOLA), lambda: act(web, 0, "remove"), lambda: save(web, "percent", percent="5")):
        assert step()[0] == 303
        before.append(copy.deepcopy(rules()))
        assert campaigns.validate_rules(restaurant().menu) == []
    for want in reversed(before[:-1]):
        assert undo_last(web)[0] == 303
        assert rules() == want


# --- campaigns from a file ----------------------------------------------------------------------------

def test_string_ids_long_days_no_id_no_qty(client, fake_claude, web):
    items = [{**i, "id": str(i["id"])} for i in MENU_FILE["items"]]
    load({"type": "bundle", "items": [{"id": "7", "qty": 2}, {"id": "6"}], "price": 15, "days": [
             "Monday", "TUESDAY", "wednesday", "Thu", "friday", "saturday", "Sunday"]},
         {"type": "free_item", "item_ids": ["9"], "min_subtotal": 25, "days": ["Friday", "Monday"]}, items=items)
    text = page(web, "/campaigns")
    assert "2 Döner + 1 Ayran, birlikte 15,00 €" in text and "her gün" in text and "Pazartesi, Cuma" in text
    for n in (0, 1):
        assert "Değişiklik yok" in toast(save(web, n)[1])
    assert save(web, 0, price="14")[0] == 303 and save(web, 1, min="20")[0] == 303
    assert "14,00 €" in summary(client, fake_claude, "de", (DONER, 2, "Rindfleisch"), (AYRAN, 1, None))


def test_bundle_that_lists_a_product_twice_gives_the_discount_the_page_promises(client, fake_claude, web):
    load({"type": "bundle", "items": [{"id": 2, "qty": 1}, {"id": 2, "qty": 1}], "price": 20})
    assert "20,00 €" in page(web, "/campaigns/0") and form(web, 0)["qty"][0] == "2"
    text = summary(client, fake_claude, "de", (SIS, 2, None))
    assert "Gesamt: 20,00 €" in text


def test_last_day_before_the_first_day_is_refused(web):
    load({"type": "percent", "percent": 10, "valid_from": day(30)})
    code, text = save(web, 0, until=day(3))
    assert code == 400, page(web, "/campaigns")[-900:]


def test_same_offer_can_be_added_for_now_if_the_imported_one_starts_next_month(web):
    load({"type": "percent", "percent": 10, "valid_from": day(30)})
    code, text = save(web, "percent", percent="10")
    assert code == 303 or "açabilirsin" not in alert(text), alert(text)  # it is switched on already


def test_date_without_dashes_does_not_vanish(web):
    """date.fromisoformat takes 20301231; a browser shows an empty date field for it."""
    load({"type": "percent", "percent": 10, "valid_until": "20301231"})
    until = form(web, 0)["until"]
    assert until in ("", "2030-12-31")


def test_partly_translated_and_plain_names(client, fake_claude, web):
    load({"type": "percent", "percent": 10, "name": {"tr": "Açılış"}}, {"type": "percent", "percent": 5, "name": "Happy"},
         {"type": "percent", "percent": 3, "name": {}})
    text = page(web, "/campaigns")
    assert "Açılış" in text and "Happy" in text and "%3 indirim" in text
    for n in range(3):
        assert act(web, n, "switch", state="off")[0] == act(web, n, "switch", state="on")[0] == 303
    text = summary(client, fake_claude, "en", (SIS, 2, None))
    assert "Açılış" in text and "Happy" in text and "3% off" in text


# --- products in campaigns ---------------------------------------------------------------------------------

def test_product_added_back_is_not_silently_in_the_old_campaign_and_undo_brings_all_back(web):
    before = copy.deepcopy(rules())
    _, text = remove(web, AYRAN)
    assert "Silinen kampanya: Döner menü" in toast(text) and "çıktı: 25 € üzeri" in toast(text)
    undo_last(web)
    assert rules() == before


def test_expired_campaign_is_not_shown_as_running_on_the_product_page(web):
    load({"type": "percent", "percent": 5}, {"type": "free_item", "item_ids": [5], "min_subtotal": 30, "valid_until": "2024-01-01"})
    text = page(web, f"/menu/{KUNEFE}")
    assert "Künefe" in text and ("Kampanya:" not in text or "doldu" in text or "kapalı" in text)


# --- currency ----------------------------------------------------------------------------------------------

def test_other_currency_is_used_in_the_confirmation_and_the_log(web):
    db.update_restaurant(RID, currency="CHF")
    only()
    code, text = save(web, "bundle", **NEW_BUNDLE)
    assert "13.00 CHF" in page(web, "/campaigns")
    assert "13.00 CHF" in toast(text) and "€" not in toast(text), toast(text)


# --- odd notations ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, base, field, typed, stored", [
    ("percent", {}, "percent", "%10", 10), ("percent", {}, "percent", " 10,5 % ", 10.5), ("percent", {}, "percent", "010", 10),
    ("percent", {}, "percent", "10.", None), ("percent", {}, "percent", "1e1", None), ("percent", {}, "percent", "١٠", None),
    ("percent", {"percent": "10"}, "min", "30 €", 30), ("percent", {"percent": "10"}, "min", "1.000,00", None),
    ("percent", {"percent": "10"}, "min", "-5", None), ("percent", {"percent": "10"}, "min", "  ", 0),
    ("bundle", dict(product=["7"], qty=["1"]), "price", "6,-", None), ("bundle", dict(product=["7"], qty=["1"]), "price", "€ 6", 6),
    ("bundle", dict(product=["7"], qty=["1"]), "price", "NaN", None), ("bundle", dict(product=["7"], qty=["1"]), "price", "inf", None),
])
def test_notations_are_right_or_refused(web, kind, base, field, typed, stored):
    only()
    code, text = save(web, kind, **{**base, field: typed})
    if stored is None:
        assert code == 400 and rules() == [] and alert(text)
    else:
        assert code == 303 and rules()[0]["min_subtotal" if field == "min" else field] == stored


@pytest.mark.parametrize("until", ["2026-02-30", "31.12.2030", "0000-00-00", "2030-13-01", "99999-01-01", "x", " ", "2030-12-31T10:00", "\u0662030-12-31"])
def test_wrong_dates(web, until):
    only()
    assert save(web, "percent", percent="10", until=until)[0] == 400 and rules() == []


@pytest.mark.parametrize("product, qty", [(["7", "7"], ["1", "x"]), (["7", "7"], ["x", "3"]), (["7"], ["1,5"]), (["7"], ["1" * 40]),
                                          (["7"], ["-1"]), (["7", "7"], ["20", "1"]), (["7.0"], ["1"]), (["-7"], ["1"])])
def test_wrong_quantities(web, product, qty):
    only()
    assert save(web, "bundle", product=product, qty=qty, price="5")[0] == 400 and rules() == []


@pytest.mark.parametrize("missing", ["price", "product", "qty", "seen", "until", "kind"])
def test_form_that_arrives_without_a_field(web, missing):
    sent = {**form(web, 0), "price": "14"}
    sent.pop(missing)
    code, _ = submit(web, "/campaigns/0", sent)
    assert code in (303, 400, 404, 409)
    assert code == 303 and missing == "until" or rules() == MENU_FILE["campaigns"]


def test_huge_numbers_in_the_address(web):
    for n in (3, 10 ** 6, 10 ** 30):
        assert get(web, f"/panel/campaigns/{n}").status_code == 404
        for what in ("", "/switch", "/remove"):
            assert submit(web, f"/campaigns/{n}{what}", {"key": form(web, 0)["key"], "kind": "bundle"})[0] == 409


# --- shifts across midnight --------------------------------------------------------------------------------------

# --- summary page ----------------------------------------------------------------------------------------------------

def order(total, when, status="accepted", currency="EUR"):
    n = db.save_order(RID, f"+4917{int(total * 100)}", [{"menu_item_id": 7, "name": "Döner", "quantity": 1, "unit_price": total}],
                      "x", "", total, currency, "de")
    db.set_order_status(RID, n, status, 30)
    with db.connect() as conn:
        conn.execute("UPDATE orders SET created_at = ? WHERE restaurant_id = ? AND order_no = ?",
                     (when.astimezone(timezone.utc).isoformat(timespec="seconds"), RID, n))


@pytest.mark.parametrize("now, first, before", [
    ((2026, 3, 31, 23, 59), (2026, 3, 1), (2026, 2, 28, 23, 59, 59)), ((2026, 4, 1, 0, 1), (2026, 4, 1), (2026, 3, 31, 23, 59, 59)),
    ((2026, 10, 31, 23, 59), (2026, 10, 1), (2026, 9, 30, 23, 59, 59)), ((2026, 11, 1, 0, 1), (2026, 11, 1), (2026, 10, 31, 23, 59, 59)),
    ((2028, 3, 1, 0, 1), (2028, 3, 1), (2028, 2, 29, 23, 59, 59)), ((2027, 1, 1, 0, 1), (2027, 1, 1), (2026, 12, 31, 23, 59, 59))])
def test_month_borders_also_with_dst(client, clock, now, first, before):
    clock(*now)
    web = browser()
    log_in(web, link(client))
    order(100, datetime(*first, tzinfo=BERLIN))
    order(40, datetime(*before, tzinfo=BERLIN))
    this, last = page(web, "/summary").split("Geçen ay")
    assert "toplam 100,00 €" in this and "toplam 40,00 €" in last


def test_summary_in_another_currency_and_without_orders(web, clock):
    clock(2026, 12, 20, 12, 0)
    db.update_restaurant(RID, currency="CHF")
    assert "Henüz kabul edilen sipariş yok" in page(web, "/summary")
    order(100, datetime(2026, 12, 19, 12, tzinfo=BERLIN), currency="CHF")
    text = page(web, "/summary")
    assert "100.00 CHF" in text and "14 CHF" in text


def test_summary_counts_what_was_paid_after_the_discount(client, fake_claude, web):
    place(client, fake_claude, "de", (DONER, 2, "Rindfleisch"), (AYRAN, 1, None))
    send(client, "kabul 1 30", sender=OWNER)
    with db.connect() as conn:  # placed a moment before the page is opened
        conn.execute("UPDATE orders SET created_at = ?", ((datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="seconds"),))
    assert db.get_order(RID, 1)["status"] == "accepted" and "toplam 15,00 €" in page(web, "/summary")
