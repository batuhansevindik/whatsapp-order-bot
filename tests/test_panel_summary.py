"""The owner's panel, summary: accepted orders and the commission saved."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

import admin
import db
import panel_summary
from conftest import RID, restaurant
from test_panel import base_url, get, web  # noqa: F401 (fixtures)
from test_panel_menu import page, submit
from test_qa_panel_menu import alert, toast

BERLIN = ZoneInfo("Europe/Berlin")


def order(total, *when, status="accepted", restaurant_id=RID):
    """An order placed at this local time."""
    n = db.save_order(restaurant_id, f"+49170{total}", [{"menu_item_id": 7, "name": "Döner", "quantity": 1, "unit_price": total}],
                      "x", "", total, "EUR", "de")
    if status != "new":
        db.set_order_status(restaurant_id, n, status, 30)
    with db.connect() as conn:
        conn.execute("UPDATE orders SET created_at = ? WHERE restaurant_id = ? AND order_no = ?",
                     (datetime(*when, tzinfo=BERLIN).astimezone(timezone.utc).isoformat(timespec="seconds"), restaurant_id, n))


@pytest.fixture
def now(monkeypatch):
    def set_time(*parts):
        moment = datetime(*parts, tzinfo=BERLIN)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz)
        monkeypatch.setattr(panel_summary, "datetime", Clock)
    return set_time


def set_rate(web, value):
    key = page(web, "/summary").split('name="key" value="')[1].split('"')[0]
    return submit(web, "/rate", {"key": key, "rate": value})


def test_nothing_yet(web):
    text = page(web, "/summary")
    assert "Henüz kabul edilen sipariş yok." in text and "yaklaşık" not in text


def test_counts_accepted_orders_by_local_month(web, now):
    now(2027, 1, 15, 12)
    order(100, 2027, 1, 1, 0, 0)
    order(50, 2027, 1, 15, 11)
    order(200, 2026, 12, 31, 23, 59)
    order(300, 2026, 12, 1, 0, 0)
    order(999, 2026, 11, 30, 23, 59)
    for status in ("new", "rejected", "cancelled"):
        order(777, 2027, 1, 10, 12, status=status)
    this, last = page(web, "/summary").split("Geçen ay")
    assert "2 kabul edilen sipariş, toplam 150,00 €" in this and "yaklaşık 21 €" in this
    assert "2 kabul edilen sipariş, toplam 500,00 €" in last and "yaklaşık 70 €" in last


@pytest.mark.parametrize("now_, last, this", [
    ((2027, 1, 31, 12), (2026, 12, 1), (2027, 1, 1)), ((2027, 3, 31, 12), (2027, 2, 1), (2027, 3, 1)),
    ((2026, 10, 25, 2, 30), (2026, 9, 1), (2026, 10, 1))])  # the last one: the hour that comes twice
def test_month_starts(now_, last, this):
    starts = panel_summary.month_starts(datetime(*now_, tzinfo=BERLIN).replace(fold=1))
    assert starts == (datetime(*last, tzinfo=BERLIN), datetime(*this, tzinfo=BERLIN))


@pytest.mark.parametrize("lang, words", [("tr", ["1 kabul edilen sipariş, toplam 1.234,50 €", "yaklaşık 173 €"]),
                                         ("de", ["1 angenommene Bestellung, 1.234,50 €", "etwa 173 €"]),
                                         ("en", ["1 accepted order, €1,234.50", "about €173"])])
def test_one_order_in_every_language(web, now, lang, words):
    now(2026, 12, 20, 12)
    order(1234.5, 2026, 12, 19, 12)
    db.update_restaurant(RID, owner_lang=lang)
    text = page(web, "/summary")
    plain = [w.replace("1.234", "1234").replace("1,234", "1234") for w in words]
    assert all(w in text or p in text for w, p in zip(words, plain)), text


def test_rate_is_saved_shown_and_logged(web):
    code, text = set_rate(web, "29,5")
    assert code == 303 and "Oran kaydedildi." in toast(text) and 'value="29,5"' in text
    assert restaurant().commission_rate == 29.5
    assert "Karşılaştırılan komisyon %14 → %29,5" in page(web, "/changes")
    set_rate(web, "29,5")
    assert len(db.list_panel_changes(RID)) == 1
    assert get(web, "/panel/rate").headers["Location"].endswith("/panel/summary")


@pytest.mark.parametrize("value", ["", "0", "0,5", "51", "-14", "abc", "14,555", "1e1", "NaN"])
def test_wrong_rate(web, value):
    code, text = set_rate(web, value)
    assert code == 400 and "1 ile 50" in alert(text) and restaurant().commission_rate == 14


def test_no_customer_data(web, now):
    now(2026, 12, 20, 12)
    order(20, 2026, 12, 19, 12)
    assert "+49170" not in page(web, "/summary")


def test_admin_sets_the_rate(capsys):
    admin.main(["set", "--slug", "test", "commission_rate=30"])
    assert restaurant().commission_rate == 30
    with pytest.raises(SystemExit):
        admin.main(["set", "--slug", "test", "commission_rate=80"])
    assert restaurant().commission_rate == 30


def test_older_database_gets_the_default_rate(tmp_path, monkeypatch):
    with db.connect() as conn:
        conn.execute("ALTER TABLE restaurants DROP COLUMN commission_rate")
        conn.execute("PRAGMA user_version = 8")
    db.init_db()
    assert restaurant().commission_rate == 14
