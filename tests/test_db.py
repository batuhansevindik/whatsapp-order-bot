from datetime import timedelta

import db
from conftest import RID


def test_history_roundtrip():
    msgs = [{"role": "user", "content": "2 Döner"}, {"role": "assistant", "content": "{}"}]
    db.save_history(RID, "p1", msgs)
    assert db.get_history(RID, "p1") == msgs
    assert db.get_history(RID, "unknown") == []


def test_history_expires_after_max_age(monkeypatch):
    db.save_history(RID, "p1", [{"role": "user", "content": "hi"}])
    later = db._now() + timedelta(hours=3)
    monkeypatch.setattr(db, "_now", lambda: later)
    assert db.get_history(RID, "p1", max_age=timedelta(hours=2)) == []
    # The abandoned row is deleted, not just hidden.
    assert db.get_history(RID, "p1") == []


def test_clear_history_also_clears_flow_state():
    db.save_history(RID, "p1", [{"role": "user", "content": "hi"}])
    db.save_flow_state(RID, "p1", {"step": "ADDRESS"})
    assert db.get_flow_state(RID, "p1") == {"step": "ADDRESS"}
    db.clear_history(RID, "p1")
    assert db.get_history(RID, "p1") == []
    assert db.get_flow_state(RID, "p1") is None


def test_flow_state_does_not_touch_history():
    msgs = [{"role": "user", "content": "hi"}]
    db.save_history(RID, "p1", msgs)
    db.save_flow_state(RID, "p1", {"step": "NOTE"})
    assert db.get_history(RID, "p1") == msgs
    db.save_history(RID, "p1", msgs + [{"role": "assistant", "content": "x"}])
    assert db.get_flow_state(RID, "p1") == {"step": "NOTE"}


def test_save_and_get_order():
    order_no = db.save_order(
        RID,
        phone="p1",
        items=[{"menu_item_id": 7, "name": "Döner (Rindfleisch)", "quantity": 2, "unit_price": 150.0}],
        delivery_address="Hauptstr. 1",
        customer_note="ohne Zwiebeln",
        total=300.0,
        currency="EUR",
        customer_lang="de",
    )
    assert order_no == 1
    order = db.get_order(RID, order_no)
    assert order["total"] == 300.0
    assert order["status"] == "new"
    assert order["items"] == [
        {"menu_item_id": 7, "name": "Döner (Rindfleisch)", "quantity": 2, "unit_price": 150.0}
    ]
