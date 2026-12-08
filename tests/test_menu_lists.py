import copy
import json
import os

import pytest

import app
import db
import menu_lists as ml
import whatsapp_cloud
from conftest import OWNER, RID, message_text, restaurant, send

with open(os.path.join(os.path.dirname(__file__), "..", "menu.json"), encoding="utf-8") as fh:
    MENU = json.load(fh)

SENDER = "+491701234567"


# --- building lists -----------------------------------------------------------

def test_category_list_rows():
    spec = ml.category_list(MENU, "de")
    assert [r["id"] for r in spec["items"]] == ["cat:ana_yemek", "cat:tatli", "cat:icecek"]
    assert spec["items"][0]["item"] == "Hauptgerichte"
    assert spec["items"][2]["description"] == "2 Artikel, ab 2,50 €"
    assert spec["button"] == "Speisekarte"


def test_item_list_shows_price_and_variants():
    spec = ml.item_list(MENU, "ana_yemek", "tr")
    doner = next(r for r in spec["items"] if r["id"] == "item:7")
    assert doner["item"] == "Döner"
    assert doner["description"] == "7,50 € · Rindfleisch / Hähnchenfleisch"
    assert ml.item_list(MENU, "nope", "de") is None


def test_whatsapp_limits_and_paging():
    menu = copy.deepcopy(MENU)
    menu["items"] = [{"id": n, "name": f"Sehr langer Produktname Nummer {n}", "price": 5.0,
                      "category": "ana_yemek"} for n in range(1, 24)]
    page1 = ml.item_list(menu, "ana_yemek", "de")["items"]
    assert len(page1) == 10 and page1[-1]["id"] == "cat:ana_yemek:2"
    assert all(len(r["item"]) <= 24 and len(r["description"]) <= 72 for r in page1)
    page3 = ml.item_list(menu, "ana_yemek", "de", page=3)["items"]
    assert [r["id"] for r in page3] == [f"item:{n}" for n in range(19, 24)]
    assert ml.parse_selection(menu, "cat:ana_yemek:2") == {"kind": "category", "category": "ana_yemek", "page": 2}


def test_parse_selection_by_id_and_by_title():
    assert ml.parse_selection(MENU, "item:6") == {"kind": "item", "id": 6}
    assert ml.parse_selection(MENU, "item:999") is None
    assert ml.parse_selection(MENU, "cat:tatli")["category"] == "tatli"
    assert ml.parse_selection(MENU, "", "İçecekler")["category"] == "icecek"
    assert ml.parse_selection(MENU, "", "  ayran ") == {"kind": "item", "id": 6}
    assert ml.parse_selection(MENU, "", "2 Ayran bitte") is None


def test_cloud_list_payload_respects_limits():
    spec = {"body": "x" * 2000, "button": "A very long button label", "items": [
        {"id": f"item:{n}", "item": "Extraordinarily long product name", "description": "d" * 100}
        for n in range(12)]}
    payload = whatsapp_cloud.list_payload("+491701234567", spec)
    inter = payload["interactive"]
    rows = inter["action"]["sections"][0]["rows"]
    assert payload["to"] == "491701234567"
    assert len(rows) == 10
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)
    assert len(inter["action"]["button"]) <= 20 and len(inter["body"]["text"]) <= 1024


def test_category_list_converts_to_cloud_payload():
    payload = whatsapp_cloud.list_payload("+49170", ml.category_list(MENU, "de"))
    rows = payload["interactive"]["action"]["sections"][0]["rows"]
    assert [r["id"] for r in rows] == ["cat:ana_yemek", "cat:tatli", "cat:icecek"]
    assert rows[0]["title"] == "Hauptgerichte"


# --- webhook --------------------------------------------------------------------

@pytest.fixture
def pdf():
    db.update_restaurant(RID, pdf_url="https://bot.example.com/static/menu.pdf")


def test_first_message_sends_pdf_and_categories(client, fake_claude, open_now, pdf, graph):
    fake_claude.queue(off_topic=True)  # "Hallo"
    send(client, "Hallo")
    first, second = graph.to(SENDER)
    assert first["type"] == "document"
    assert first["document"]["link"] == "https://bot.example.com/static/menu.pdf"
    assert "Willkommen bei Lezzet Durağı" in first["document"]["caption"]
    assert "PDF" in first["document"]["caption"]
    assert second["interactive"]["type"] == "list"
    assert second["interactive"]["action"]["sections"][0]["rows"][0]["id"] == "cat:ana_yemek"


def test_pdf_only_in_first_message(client, fake_claude, open_now, pdf):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    first = send(client, "1 Tavuk Şiş")
    assert "[PDF https://bot.example.com/static/menu.pdf]" in first
    assert "Tavuk Şiş" in first  # the order itself is still answered
    fake_claude.queue(add_items=[{"id": 6, "quantity": 1}])
    assert "[PDF" not in send(client, "1 Ayran")


def test_pdf_again_after_finished_conversation(client, fake_claude, open_now, pdf):
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    send(client, "1 Tavuk Şiş")
    send(client, "iptal")
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    assert "[PDF" in send(client, "1 Tavuk Şiş")


def test_no_pdf_configured_is_skipped(client, fake_claude, open_now, monkeypatch):
    monkeypatch.setattr(app, "PUBLIC_BASE_URL", "")
    fake_claude.queue(add_items=[{"id": 2, "quantity": 1}])
    r = send(client, "1 Tavuk Şiş")
    assert "[PDF" not in r and "Willkommen" in r and "PDF" not in r


def test_static_pdf_url_from_public_base_url(monkeypatch, tmp_path):
    (tmp_path / "test.pdf").write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(app, "STATIC_MENU_DIR", str(tmp_path))
    monkeypatch.setattr(app, "PUBLIC_BASE_URL", "https://bot.example.com")
    assert app.menu_pdf_url(restaurant()) == "https://bot.example.com/static/menus/test.pdf"
    # another restaurant never gets this restaurant's PDF
    from conftest import add_restaurant
    add_restaurant(slug="other", number="+4930111", owner="+4915199", phone_number_id="200002")
    assert app.menu_pdf_url(restaurant("200002")) is None


def test_menu_is_sent_as_list(client, fake_claude, open_now, graph):
    fake_claude.queue(wants_menu=True)
    r = send(client, "menu")
    assert graph.to(SENDER)[-1]["interactive"]["type"] == "list"
    assert "Hauptgerichte" in r


def test_tap_category_sends_item_list_without_claude(client, fake_claude, open_now, graph):
    send(client, "Getränke", reply_id="cat:icecek")
    assert fake_claude.calls == []
    rows = graph.to(SENDER)[-1]["interactive"]["action"]["sections"][0]["rows"]
    assert rows[0]["id"] == "item:6"


def test_tap_item_adds_to_cart_without_claude(client, fake_claude, open_now):
    r = send(client, "Tavuk Şiş", reply_id="item:2")
    assert fake_claude.calls == []
    assert db.get_flow_state(RID, SENDER)["cart"] == [{"id": 2, "qty": 1, "variant": None}]
    assert "Tavuk Şiş" in r
    # free text keeps working afterwards
    fake_claude.queue(add_items=[{"id": 6, "quantity": 2}])
    send(client, "und 2 Ayran")
    assert len(db.get_flow_state(RID, SENDER)["cart"]) == 2


def test_typed_title_counts_as_tap(client, fake_claude, open_now):
    send(client, "Tatlılar")
    assert fake_claude.calls == []
    send(client, "Künefe")
    assert db.get_flow_state(RID, SENDER)["cart"][0]["id"] == 5


def test_failed_list_send_falls_back_to_text(client, fake_claude, open_now, graph):
    graph.fail_when = lambda payload: payload["type"] == "interactive"
    fake_claude.queue(wants_menu=True)
    r = send(client, "menu")
    assert "Döner - 7,50 €" in r


def test_discounted_order_is_stored_with_discount(client, fake_claude, open_now, graph):
    fake_claude.queue(add_items=[{"id": 7, "quantity": 2, "variant": "Rindfleisch"},
                                 {"id": 6, "quantity": 1}], wants_checkout=True)
    send(client, "2 Döner Rind und ein Ayran, das ist alles")
    fake_claude.queue(address="Hauptstr. 1")
    send(client, "Hauptstr. 1")
    fake_claude.queue(answer="no")
    summary = send(client, "nein")
    assert "Döner-Menü" in summary
    fake_claude.queue(answer="yes")
    db.update_restaurant(RID, owner_lang="en")
    send(client, "ja")
    with db.connect() as conn:
        order_no = conn.execute("SELECT order_no FROM orders").fetchone()["order_no"]
    order = db.get_order(RID, order_no)
    assert order["total"] == 15.0 and order["subtotal"] == 17.5 and order["discount_total"] == 2.5
    assert order["discounts"][0]["campaign"] == "doner_menu"
    owner_msg = message_text(graph.to(OWNER)[0])
    assert "-€2.50" in owner_msg and "€15.00" in owner_msg
