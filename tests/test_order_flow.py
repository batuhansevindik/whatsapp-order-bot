import json
import os

import pytest

import order_flow as f
from conftest import system_text

MENU_PATH = os.path.join(os.path.dirname(__file__), "..", "menu.json")
with open(MENU_PATH, encoding="utf-8") as fh:
    MENU = json.load(fh)


def ex(**kw):
    base = {"add_items": [], "remove_items": [], "answer": "none", "wants_checkout": False,
            "wants_menu": False, "off_topic": False, "language": "tr"}
    base.update(kw)
    return base


def run(session, *extractions):
    reply = None
    for e in extractions:
        reply = f.advance(MENU, session, e)
    return reply


def test_happy_path_full_order():
    s = f.Session()
    r = run(s, ex(add_items=[{"id": 2, "quantity": 1}]))
    assert s.stage == f.CART and "Tavuk Şiş" in r and "iptal" in r

    r = run(s, ex(wants_checkout=True))
    assert s.stage == f.ADDRESS

    r = run(s, ex(address="Musterstr. 1, Bochum"))
    # Straight to the summary: drink offer and note hint are part of it.
    assert s.stage == f.CONFIRM and "Ayran" in r and "soğansız" in r

    r = run(s, ex(note="soğansız"))
    assert s.stage == f.CONFIRM and "Not: soğansız" in r and "Mutfağa not" not in r

    r = run(s, ex(answer="yes"))
    assert s.stage == f.DONE
    order = f.order_for_storage(MENU, s)
    assert order["total"] == 12.5 and order["customer_note"] == "soğansız"


def test_no_drink_offer_when_cart_has_drink():
    s = f.Session()
    r = run(s, ex(add_items=[{"id": 2, "quantity": 1}, {"id": 6, "quantity": 1}], wants_checkout=True),
            ex(address="X 1"))
    assert s.stage == f.CONFIRM and "🥤" not in r and not f.offers_drink(MENU, s)


def test_drink_added_at_summary_shows_summary_again_without_confirming():
    s = f.Session()
    run(s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True), ex(address="X 1"))
    r = run(s, ex(add_items=[{"id": 9, "quantity": 2}], answer="yes"))
    assert s.stage == f.CONFIRM and "2x Kola" in r and "Siparişiniz" in r
    assert f.cart_total(MENU, s) == 12.5 + 6.0


def test_note_needs_no_extra_question_and_later_notes_are_added():
    s = f.Session()
    run(s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True), ex(address="X 1"))
    run(s, ex(note="acılı"))
    r = run(s, ex(note="soğansız"))
    assert s.note == "acılı; soğansız" and "Not: acılı; soğansız" in r and s.stage == f.CONFIRM
    r = run(s, ex(note=["az acılı"], remove_notes=[1, 2]))  # the customer corrects it
    assert s.note == "az acılı" and s.stage == f.CONFIRM
    r = run(s, ex(remove_notes=[1]))
    assert s.note == "" and "Siparişiniz" in r and s.stage == f.CONFIRM


@pytest.mark.parametrize("first", [
    {"add_items": [{"id": 7, "quantity": 2, "variant": "Rindfleisch"}]},   # -> CART
    {"add_items": [{"id": 7, "quantity": 2}]},                             # -> VARIANT
    {"add_items": [{"id": 7, "quantity": 2, "variant": "Rindfleisch"}], "wants_checkout": True},  # -> ADDRESS
    {},                                                                    # nothing ordered yet
    {"add_items": [{"id": 7, "quantity": 2, "variant": "Rindfleisch"}], "wants_menu": True},
])
def test_note_is_kept_whatever_the_bot_was_asking(first):
    s = f.Session()
    run(s, ex(note="Nussallergie", **first))
    run(s, ex(variant_choice="Rindfleisch"), ex(note="2. Stock klingeln"),
        ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True))
    r = run(s, ex(address="Kortumstr. 1"))
    assert s.stage == f.CONFIRM and "Nussallergie; 2. Stock klingeln" in r
    assert f.order_for_storage(MENU, s)["customer_note"] == "Nussallergie; 2. Stock klingeln"


def test_products_named_together_with_a_menu_request_are_kept():
    s = f.Session()
    r = run(s, ex(add_items=[{"id": 2, "quantity": 2}], wants_menu=True))
    assert "2x Tavuk Şiş" in r


# --- removing one of several variants --------------------------------------------

def two_doner(**state):
    return f.Session(lang="tr", cart=[f.CartLine(7, 1, "Rindfleisch"), f.CartLine(7, 1, "Hähnchenfleisch")],
                     **state)


def test_remove_takes_the_named_variant():
    s = two_doner()
    run(s, ex(remove_items=[{"id": 7, "quantity": 1, "variant": "Hähnchenfleisch"}]))
    assert [(l.variant, l.qty) for l in s.cart] == [("Rindfleisch", 1)]
    # A variant that is not in the cart removes nothing.
    run(s, ex(remove_items=[{"id": 7, "quantity": None, "variant": "Hähnchenfleisch"}]))
    assert len(s.cart) == 1


def test_remove_all_of_a_product_takes_every_variant():
    s = two_doner()
    run(s, ex(remove_items=[{"id": 7, "quantity": None}]))
    assert s.cart == []


def test_unclear_removal_asks_and_never_confirms_meanwhile():
    s = two_doner(stage=f.CONFIRM, checkout_requested=True, address="X 1")
    r = run(s, ex(remove_items=[{"id": 7, "quantity": 1}]))
    assert "hangi" in r and len(s.cart) == 2
    s = f.Session.from_dict(json.loads(json.dumps(s.to_dict())))  # survives storage
    assert "REMOVED" in f.build_pending_prompt(MENU, s)
    run(s, ex(answer="yes"))  # not an answer to the question: summary again, not DONE
    assert s.stage == f.CONFIRM and s.pending_remove is None
    run(s, ex(remove_items=[{"id": 7, "quantity": 1}]), ex(variant_choice="Hähnchenfleisch"))
    assert [(l.variant, l.qty) for l in s.cart] == [("Rindfleisch", 1)]


def test_swapping_a_variant_removes_the_old_one():
    s = f.Session(cart=[f.CartLine(7, 1, "Rindfleisch")])
    run(s, ex(remove_items=[{"id": 7, "quantity": 1}],
              add_items=[{"id": 7, "quantity": 1, "variant": "Hähnchenfleisch"}]))
    assert [(l.variant, l.qty) for l in s.cart] == [("Hähnchenfleisch", 1)]


def test_stored_session_of_old_flow_continues_to_summary():
    old = {"stage": "NOTE", "cart": [{"id": 2, "qty": 1, "variant": None}], "address": "X 1",
           "drink_offered": True, "note_answered": False, "lang": "de"}
    s = f.Session.from_dict(old)
    r = f.advance(MENU, s, ex(answer="no", language="de"))
    assert s.stage == f.CONFIRM and "Ihre Bestellung" in r


def test_old_flow_yes_shows_summary_before_saving():
    # "ja" to the old drink question must not confirm an order never summarised.
    old = {"stage": "DRINK", "cart": [{"id": 2, "qty": 1, "variant": None}], "address": "X 1",
           "lang": "de"}
    s = f.Session.from_dict(old)
    r = f.advance(MENU, s, ex(answer="yes", language="de"))
    assert s.stage == f.CONFIRM and "Ihre Bestellung" in r
    f.advance(MENU, s, ex(answer="yes", language="de"))
    assert s.stage == f.DONE


def test_old_flow_note_is_kept():
    old = {"stage": "NOTE", "cart": [{"id": 2, "qty": 1, "variant": None}], "address": "X 1",
           "lang": "de"}
    s = f.Session.from_dict(old)
    r = f.advance(MENU, s, ex(note="ohne Zwiebeln", language="de"))
    assert s.note == "ohne Zwiebeln" and "ohne Zwiebeln" in r and s.stage == f.CONFIRM


def test_long_summary_keeps_total_and_drops_hints():
    s = f.Session(stage=f.CONFIRM, checkout_requested=True, address="Straße " * 40, lang="de",
                  cart=[f.CartLine(id=i["id"], qty=2, variant=(i.get("variants") or [None])[0])
                        for i in MENU["items"] if i.get("category") != f.DRINK_CATEGORY][:12])
    r = f.advance(MENU, s, ex(note="x" * 300, language="de"))
    assert "Gesamt:" in r and len(r) <= 1024


def test_summary_token_changes_with_what_the_summary_shows():
    s = f.Session()
    run(s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True), ex(address="X 1"))
    token = f.summary_token(MENU, s)
    assert token == f.summary_token(MENU, s)
    run(s, ex(add_items=[{"id": 6, "quantity": 1}]))
    assert f.summary_token(MENU, s) != token
    r = f.stale_confirm(MENU, s)
    assert s.stage == f.CONFIRM and "güncel" in r


def test_variant_is_asked_and_validated_against_menu():
    s = f.Session()
    r = run(s, ex(add_items=[{"id": 7, "quantity": 1}]))
    assert s.stage == f.VARIANT and "Rindfleisch" in r

    run(s, ex(variant_choice="Lamm"))  # not on menu -> ask again
    assert s.stage == f.VARIANT

    run(s, ex(variant_choice="hähnchenfleisch"))
    assert s.stage == f.CART
    assert f.line_name(MENU, s.cart[0]) == "Döner (Hähnchenfleisch)"


def test_variant_given_upfront_skips_question():
    s = f.Session()
    run(s, ex(add_items=[{"id": 7, "quantity": 1, "variant": "Rindfleisch"}]))
    assert s.stage == f.CART


def test_minimum_order_blocks_checkout():
    s = f.Session()
    r = run(s, ex(add_items=[{"id": 6, "quantity": 1}], wants_checkout=True))
    assert s.stage == f.CART and "12,00 €" in r
    run(s, ex(add_items=[{"id": 2, "quantity": 1}]))
    assert s.stage == f.ADDRESS  # checkout intent remembered


def test_unknown_item_and_quantity_limit():
    s = f.Session()
    run(s, ex(add_items=[{"id": 999, "quantity": 1}]))
    assert s.cart == []
    run(s, ex(add_items=[{"id": 3, "quantity": 1000}]))
    assert s.cart[0].qty == f.MAX_QTY_PER_LINE


def test_confirm_no_goes_back_and_reconfirms():
    s = f.Session()
    run(s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True), ex(address="A 1"),
    )
    assert s.stage == f.CONFIRM
    run(s, ex(answer="no"))
    assert s.stage == f.CART
    run(s, ex(add_items=[{"id": 5, "quantity": 1}], wants_checkout=True))
    assert s.stage == f.CONFIRM  # the address is already known
    run(s, ex(answer="yes"))
    assert s.stage == f.DONE and f.cart_total(MENU, s) == 19.0


def test_confirm_requires_explicit_yes():
    s = f.Session()
    run(s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True), ex(address="A 1"))
    r = run(s, ex())
    assert s.stage == f.CONFIRM and "evet" in r


def test_address_change_at_confirm_reshows_summary():
    s = f.Session()
    run(s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True), ex(address="A 1"))
    r = run(s, ex(address="B 2"))
    assert s.stage == f.CONFIRM and "B 2" in r


def test_off_topic_does_not_change_state():
    s = f.Session()
    run(s, ex(add_items=[{"id": 2, "quantity": 1}], wants_checkout=True))
    r = run(s, ex(off_topic=True))
    assert s.stage == f.ADDRESS and "yardımcı olamam" in r


def test_menu_request():
    s = f.Session()
    r = run(s, ex(wants_menu=True, language="de"))
    assert r.startswith("Unsere Speisekarte") and "Kola" in r


def test_remove_items():
    s = f.Session()
    run(s, ex(add_items=[{"id": 3, "quantity": 3}]))
    run(s, ex(remove_items=[{"id": 3, "quantity": 1}]))
    assert s.cart[0].qty == 2
    run(s, ex(remove_items=[{"id": 3, "quantity": None}]))
    assert s.cart == []


def test_session_roundtrip_dict():
    s = f.Session()
    run(s, ex(add_items=[{"id": 7, "quantity": 2, "variant": "Rindfleisch"}]))
    s2 = f.Session.from_dict(json.loads(json.dumps(s.to_dict())))
    assert s2 == s


class _Block:
    type = "tool_use"
    def __init__(self, data):
        self.input = data


class _FakeClient:
    def __init__(self, data):
        self.data, self.calls = data, []
        self.messages = self
    def create(self, **kw):
        self.calls.append(kw)
        return type("R", (), {"content": [_Block(self.data)]})()


def test_extract_forces_tool_use_and_sends_pending_question():
    client = _FakeClient(ex(add_items=[{"id": 1, "quantity": 1}]))
    s = f.Session(stage=f.ADDRESS)
    out = f.extract(client, "m", MENU, s, "Musterstr 1")
    call = client.calls[0]
    assert call["tool_choice"] == {"type": "tool", "name": "interpret_message"}
    assert "delivery address" in system_text(call)
    assert out["add_items"][0]["id"] == 1


def test_cached_prefix_is_the_same_for_every_stage():
    """Only the menu block carries cache_control, and it never contains per-message data."""
    blocks = {stage: f.extraction_system(MENU, f.Session(stage=stage, cart=[f.CartLine(7, 1)]))
              for stage in (f.CART, f.VARIANT, f.ADDRESS, f.CONFIRM)}
    cached = {b[0]["text"] for b in blocks.values()}
    assert len(cached) == 1
    for system in blocks.values():
        assert system[0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in system[1]
        assert "pending question" in system[1]["text"]
        assert "pending question" not in system[0]["text"]


# --- correcting one note must not lose another ------------------------------------------------

@pytest.mark.parametrize("message, removed, left", [
    ("doch mit Zwiebeln", [2], "Nussallergie; mit Zwiebeln"),
    ("doch mit Zwiebeln", [1, 2], "Nussallergie; mit Zwiebeln"),   # the model wrongly drops the allergy
    ("keine Nussallergie, war ein Irrtum", [1], "ohne Zwiebeln; mit Zwiebeln"),
    ("doch mit Zwiebeln", [0, 7, "x", None], "Nussallergie; ohne Zwiebeln; mit Zwiebeln"),
])
def test_correcting_a_note_keeps_the_others(message, removed, left):
    s = f.Session(cart=[f.CartLine(2, 1)], note="Nussallergie; ohne Zwiebeln")
    f.advance(MENU, s, ex(note=["mit Zwiebeln"], remove_notes=removed), message=message)
    assert s.note == left


def test_claude_sees_the_numbered_notes():
    prompt = f.build_pending_prompt(MENU, f.Session(note="Nussallergie; ohne Zwiebeln"))
    assert '1. "Nussallergie"\n2. "ohne Zwiebeln"' in prompt
    assert "NOTES" not in f.build_pending_prompt(MENU, f.Session())
