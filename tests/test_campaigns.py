import copy
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import campaigns
import order_flow as f

with open(os.path.join(os.path.dirname(__file__), "..", "menu.json"), encoding="utf-8") as fh:
    MENU = json.load(fh)

BERLIN = ZoneInfo("Europe/Berlin")
MONDAY = datetime(2026, 12, 7, 12, 0, tzinfo=BERLIN)
TUESDAY = datetime(2026, 12, 8, 12, 0, tzinfo=BERLIN)


def cart(*pairs):
    return [{"id": i, "qty": q} for i, q in pairs]


def menu_with(*rules):
    menu = copy.deepcopy(MENU)
    menu["campaigns"] = list(rules)
    return menu


def test_shipped_rules_are_valid():
    assert campaigns.validate_rules(MENU) == []


def test_no_campaign_no_discount():
    p = campaigns.compute(MENU, cart((2, 1)), now=TUESDAY)
    assert p == {"subtotal": 12.5, "discounts": [], "discount_total": 0.0, "total": 12.5}


def test_bundle_applies_as_often_as_cart_allows():
    # 2 Döner + Ayran = 15 € instead of 17,50 €
    p = campaigns.compute(MENU, cart((7, 4), (6, 2)), now=TUESDAY)
    assert p["subtotal"] == 35.0 and p["discount_total"] == 5.0 and p["total"] == 30.0
    assert p["discounts"][0]["campaign"] == "doner_menu"


def test_bundle_needs_all_parts():
    p = campaigns.compute(MENU, cart((7, 2)), now=TUESDAY)
    assert p["discounts"] == []


def test_bundle_ignores_variants():
    s = f.Session(cart=[f.CartLine(7, 1, "Rindfleisch"), f.CartLine(7, 1, "Hähnchenfleisch"),
                        f.CartLine(6, 1)])
    assert f.price_cart(MENU, s, TUESDAY)["total"] == 15.0


def test_free_drink_from_minimum_cheapest_first():
    # 2 Adana (29 €) + Kola + Ayran -> cheapest drink (Ayran 2,50) free
    p = campaigns.compute(MENU, cart((1, 2), (9, 1), (6, 1)), now=TUESDAY)
    assert p["subtotal"] == 34.5
    assert [d["campaign"] for d in p["discounts"]] == ["free_drink_25"]
    assert p["discount_total"] == 2.5


def test_free_drink_not_below_minimum():
    p = campaigns.compute(MENU, cart((1, 1), (9, 1)), now=TUESDAY)
    assert p["discounts"] == []


def test_drink_used_by_bundle_is_not_free_twice():
    p = campaigns.compute(MENU, cart((7, 2), (6, 1), (1, 1)), now=TUESDAY)
    assert [d["campaign"] for d in p["discounts"]] == ["doner_menu"]


def test_percent_only_on_its_weekday_in_berlin_time():
    rule = {"id": "mon", "type": "percent", "percent": 10, "days": ["mon"]}
    menu = menu_with(rule)
    assert campaigns.compute(menu, cart((2, 2)), now=MONDAY)["total"] == 22.5
    assert campaigns.compute(menu, cart((2, 2)), now=TUESDAY)["total"] == 25.0
    # Monday 23:30 in Berlin is still Monday, even though it is Monday 22:30 UTC
    late = datetime(2026, 12, 7, 22, 30, tzinfo=ZoneInfo("UTC")).astimezone(BERLIN)
    assert campaigns.compute(menu, cart((2, 2)), now=late)["discount_total"] == 2.5


def test_percent_after_other_discounts():
    menu = menu_with(
        {"id": "b", "type": "bundle", "items": [{"id": 7, "qty": 2}, {"id": 6, "qty": 1}], "price": 15.0},
        {"id": "p", "type": "percent", "percent": 10})
    p = campaigns.compute(menu, cart((7, 2), (6, 1)), now=TUESDAY)
    assert p["total"] == 13.5  # (17,50 - 2,50) * 0,9


def test_inactive_and_date_window():
    rule = {"id": "x", "type": "percent", "percent": 50, "valid_from": "2026-12-08",
            "valid_until": "2026-12-08"}
    menu = menu_with(rule)
    assert campaigns.compute(menu, cart((2, 1)), now=MONDAY)["discounts"] == []
    assert campaigns.compute(menu, cart((2, 1)), now=TUESDAY)["total"] == 6.25
    menu["campaigns"][0]["active"] = False
    assert campaigns.compute(menu, cart((2, 1)), now=TUESDAY)["discounts"] == []


def test_discount_never_exceeds_subtotal():
    menu = menu_with({"id": "a", "type": "percent", "percent": 99},
                     {"id": "b", "type": "free_item", "item_ids": [2]})
    assert campaigns.compute(menu, cart((2, 1)), now=TUESDAY)["total"] >= 0


def test_validate_rules_reports_mistakes():
    menu = menu_with(
        {"type": "bundle", "items": [{"id": 999}], "price": 1},
        {"type": "bundle", "items": [{"id": 6, "qty": 1}], "price": 3.0},
        {"type": "percent", "percent": 150, "days": ["funday"]},
        {"type": "magic"})
    problems = campaigns.validate_rules(menu)
    assert len(problems) == 6


def test_discount_names_follow_language():
    p = campaigns.compute(MENU, cart((7, 2), (6, 1)), lang="tr", now=TUESDAY)
    assert p["discounts"][0]["name"].startswith("Döner menü")


# --- in the order flow ------------------------------------------------------

def ex(**kw):
    base = {"add_items": [], "remove_items": [], "answer": "none", "wants_checkout": False,
            "wants_menu": False, "off_topic": False, "language": "de"}
    base.update(kw)
    return base


def to_summary(menu, now):
    s = f.Session()
    for e in (ex(add_items=[{"id": 7, "quantity": 2, "variant": "Rindfleisch"},
                            {"id": 6, "quantity": 1}], wants_checkout=True),
              ex(address="Hauptstr. 1")):
        f.advance(menu, s, e, now)
    return s, f.advance(menu, s, ex(answer="no"), now)


def test_summary_shows_discount_line_and_total():
    s, summary = to_summary(MENU, TUESDAY)
    assert s.stage == f.CONFIRM
    assert "Döner-Menü" in summary and "-2,50 €" in summary
    assert "Gesamt: 15,00 € (Zwischensumme 17,50 €" in summary
    done = f.advance(MENU, s, ex(answer="yes"), TUESDAY)
    assert s.stage == f.DONE and "15,00 €" in done
    order = f.order_for_storage(MENU, s, TUESDAY)
    assert order["subtotal"] == 17.5 and order["total"] == 15.0 and order["discount_total"] == 2.5


def test_minimum_order_uses_subtotal_before_discount():
    menu = menu_with({"id": "p", "type": "percent", "percent": 50})
    s = f.Session()
    f.advance(menu, s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True), TUESDAY)
    assert s.stage == f.ADDRESS  # 12,50 € subtotal meets the 12 € minimum


def test_changed_price_before_yes_shows_summary_again():
    menu = menu_with({"id": "mon", "type": "percent", "percent": 10, "days": ["mon"]})
    s, summary = to_summary(menu, MONDAY)
    assert "🎁 Rabatt = -1,75 €" in summary  # unnamed rule gets a generic label
    assert s.quoted_total == 15.75
    r = f.advance(menu, s, ex(answer="yes"), TUESDAY)  # discount ended at midnight
    assert s.stage == f.CONFIRM and "geändert" in r and "17,50 €" in r
    f.advance(menu, s, ex(answer="yes"), TUESDAY)
    assert s.stage == f.DONE


def test_drink_question_mentions_free_drink():
    s = f.Session()
    f.advance(MENU, s, ex(add_items=[{"id": 2, "quantity": 2}], wants_checkout=True), TUESDAY)
    r = f.advance(MENU, s, ex(address="Hauptstr. 1"), TUESDAY)
    assert s.stage == f.DRINK and "Gratis-Getränk" in r
