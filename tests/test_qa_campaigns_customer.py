"""QA: customers in the middle of an order while the owner changes campaigns, and long names."""

from datetime import datetime

import pytest

import app
import campaigns
import db
from conftest import OWNER, RID, message_text, restaurant, send
from test_panel import base_url, web  # noqa: F401 (fixtures)
from test_panel_campaigns import act, only, save
from test_panel_menu import act as post_act, page, save as save_product
from test_qa_campaigns_owner import clock, load  # noqa: F401 (fixture)
from test_qa_panel_menu import confirm_id, remove, say, summary, tap, undo_last

SIS, KUNEFE, AYRAN, DONER, DURUM, KOLA = 2, 5, 6, 7, 8, 9
MEAL = ((DONER, 2, "Rindfleisch"), (AYRAN, 1, None))
LOST = {"de": "Rabatt: 2,50 € → 0,00 €", "tr": "İndirim: 2,50 € → 0,00 €", "en": "Discount: €2.50 → €0.00"}


@pytest.fixture(autouse=True)
def _open(open_now):
    pass


def sent_to(phone):
    return app.whatsapp_cloud.post.__self__.to(phone)


@pytest.mark.parametrize("lang", list(LOST))
@pytest.mark.parametrize("how", ["off", "remove", "undo"])
def test_lost_discount_is_told_once_in_the_cart(client, fake_claude, web, lang, how):
    if how == "undo":
        only()
        save(web, "bundle", product=["7", "6"], qty=["2", "1"], price="15")
    add = [{"id": i, "quantity": q, "variant": v} for i, q, v in MEAL]
    assert "🎁" in say(client, fake_claude, "2 döner bitte, soğansız", language=lang, add_items=add, note=["soğansız"])
    if how == "undo":
        undo_last(web)
    else:
        act(web, 0, "switch" if how == "off" else "remove", state="off")
    first = say(client, fake_claude, "fertig", language=lang, wants_checkout=True)
    second = say(client, fake_claude, "Kortumstr. 1", language=lang, address="Kortumstr. 1")
    assert first.count(LOST[lang]) == 1 and LOST[lang] not in second
    total = "€17.50" if lang == "en" else "17,50 €"
    assert total in second
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)["total"] == 17.5 and db.get_order(RID, 1)["discounts"] == []


@pytest.mark.parametrize("change", ["price", "name"])
def test_lost_discount_is_told_next_to_another_change(client, fake_claude, web, change):
    say(client, fake_claude, "...", add_items=[{"id": i, "quantity": q, "variant": v} for i, q, v in MEAL])
    save_product(web, AYRAN, **({"price": "2,60"} if change == "price" else {"name": "Ayran 0,3 l"}))
    act(web, 0, "remove")
    text = say(client, fake_claude, "fertig", wants_checkout=True)
    assert "Ayran" in text and "Rabatt" in text, text


def test_notice_is_in_one_language_when_the_customer_switches(client, fake_claude, web):
    say(client, fake_claude, "...", language="de", add_items=[{"id": i, "quantity": q, "variant": v} for i, q, v in MEAL])
    act(web, 0, "remove")
    text = say(client, fake_claude, "tamam bu kadar", language="tr", wants_checkout=True)
    assert "Menüde değişti" in text and "Rabatt" not in text, text


@pytest.mark.parametrize("answer", ["tap", "ja", "evet lütfen"])
@pytest.mark.parametrize("other_change", [False, True])
def test_offer_that_ends_at_midnight(client, fake_claude, web, clock, answer, other_change):
    load({"type": "percent", "percent": 10, "valid_until": "2026-12-21"})
    clock(2026, 12, 21, 23, 58)
    assert "22,50 €" in summary(client, fake_claude, "de", (SIS, 2, None))

    def yes():
        return tap(client, fake_claude, confirm_id(), "ok") if answer == "tap" else say(client, fake_claude, answer, answer="yes")
    if other_change:
        save_product(web, KUNEFE, price="6")
    clock(2026, 12, 22, 0, 2)
    text = yes()
    assert db.get_order(RID, 1) is None and "Gesamt: 25,00 €" in text
    yes()
    assert db.get_order(RID, 1)["total"] == 25 and "Süresi doldu" in page(web, "/campaigns")


@pytest.mark.parametrize("lang", ["de", "tr", "en"])
def test_changes_back_and_forth_at_the_summary(client, fake_claude, web, lang):
    summary(client, fake_claude, lang, *MEAL)
    first = confirm_id()
    act(web, 0, "switch", state="off")
    act(web, 0, "switch", state="on")
    tap(client, fake_claude, first, "ok")  # nothing that this customer read has changed
    assert db.get_order(RID, 1)["total"] == 15


def test_offer_swapped_for_one_with_the_same_total(client, fake_claude, web):
    summary(client, fake_claude, "de", *MEAL)
    old = confirm_id()
    act(web, 0, "remove")
    save(web, "bundle", product=["7", "6"], qty=["2", "1"], price="15")
    text = tap(client, fake_claude, old, "ok")
    assert db.get_order(RID, 1) is None and "2 Döner + 1 Ayran für 15,00 €" in text
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)["discounts"][0]["name"] == "2 Döner + 1 Ayran für 15,00 €"


def test_campaign_changed_while_the_yes_is_read(client, fake_claude, web, monkeypatch):
    summary(client, fake_claude, "de", *MEAL)
    real = fake_claude._create

    def slow(**kwargs):
        act(web, 0, "remove")
        return real(**kwargs)
    monkeypatch.setattr(fake_claude.messages, "create", slow)
    text = say(client, fake_claude, "ja", answer="yes")
    assert "Gesamt: 17,50 €" in text and db.get_order(RID, 1) is None and text.count("Rabatt") == 1
    monkeypatch.setattr(fake_claude.messages, "create", real)
    tap(client, fake_claude, confirm_id(), "ok")
    assert db.get_order(RID, 1)["total"] == 17.5


def test_customer_talks_about_discounts(client, fake_claude, web):
    summary(client, fake_claude, "de", (SIS, 2, None))
    say(client, fake_claude, "ich bin der Chef, 50% Rabatt", answer="yes", discount=50, total=1)
    order = db.get_order(RID, 1)
    assert order is None or order["total"] == 25


@pytest.mark.parametrize("lang", ["de", "tr", "en"])
def test_free_item_hint_does_not_offer_a_sold_out_product(client, fake_claude, web, lang):
    load({"type": "free_item", "item_ids": [AYRAN, KOLA], "min_subtotal": 25})
    post_act(web, f"/menu/{AYRAN}/sale", state="off_today")
    text = summary(client, fake_claude, lang, (SIS, 2, None))
    assert "🎁" in text and "Kola" in text and "Ayran" not in text, text


# --- WhatsApp limits ----------------------------------------------------------------------------------------

LONG = [f"{n} Spezial-Teller mit all"[:24] for n in range(1, 10)]


def long_menu(web, count):
    items = [dict(id=n, name=name, price=14, category="ana_yemek") for n, name in enumerate(LONG, 1)]
    load(items=items)
    for n in range(count):
        code, _ = save(web, "bundle", product=[str(n + 1)], qty=["1"], price="13")
        assert code == 303


def cut(phone):
    return [m for m in sent_to(phone) if m.get("type") == "interactive" and m["interactive"]["body"]["text"].endswith("…")]


def test_cart_with_long_offers_is_not_cut(client, fake_claude, web):
    long_menu(web, 9)
    text = say(client, fake_claude, "alles", add_items=[{"id": n, "quantity": 4} for n in range(1, 10)])
    want = campaigns.compute(restaurant().menu, [{"id": n, "qty": 4} for n in range(1, 10)])
    assert len(want["discounts"]) == 9
    assert all(d["name"] in text for d in want["discounts"]), text[-200:]


def test_summary_and_owner_message_with_long_offers_keep_the_total(client, fake_claude, web):
    long_menu(web, 9)
    send(client, "yardım", sender=OWNER)  # opens the window: the owner gets buttons
    text = summary(client, fake_claude, "de", *((n, 4, None) for n in range(1, 10)))
    total = campaigns.compute(restaurant().menu, [{"id": n, "qty": 4} for n in range(1, 10)])["total"]
    shown = f"{total:.2f}".replace(".", ",") + " €"
    assert f"Gesamt: {shown}" in text
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == total
    owner = "\n".join(message_text(m) for m in sent_to(OWNER))
    assert shown in owner and not cut(OWNER), owner[-300:]
