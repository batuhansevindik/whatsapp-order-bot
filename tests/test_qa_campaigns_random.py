"""
QA: random owner actions mixed with customer messages, time running over midnights.
QA_SCALE=20 makes it twenty times longer; QA_SEED moves it.
"""

import copy
import functools
import os
import random
import re
from datetime import datetime, timedelta

import pytest

import app
import campaigns
import db
from conftest import CUSTOMER, MENU_FILE, RID, restaurant
from test_panel import base_url, browser, get, link, log_in  # noqa: F401 (fixture)
from test_panel_campaigns import form
from test_panel_menu import act as post_act, page, save as save_product, submit
from test_qa_campaigns_owner import clock  # noqa: F401 (fixture)
from test_qa_panel_menu import cart, confirm_id, remove, say, tap

SCALE, SEED = int(os.environ.get("QA_SCALE", "1")), int(os.environ.get("QA_SEED", "0"))
TOTAL = {"de": "Gesamt", "tr": "Toplam", "en": "Total"}
IMPORTED = [
    {"type": "bundle", "items": [{"id": "7", "qty": 2}, {"id": 6}], "price": 15, "name": {"tr": "Menü"}},
    {"id": "x", "type": "free_item", "item_ids": ["6", 9], "min_subtotal": 25, "days": ["Monday", "tuesday", "WED"]},
    {"type": "percent", "percent": 10, "valid_from": "2026-12-22", "name": "Happy"},
    {"type": "percent", "percent": 7.5, "min_subtotal": 30, "active": False, "valid_until": "2026-12-23"},
]


def document():
    return db.get_active_menu(RID)[1]


def amounts(text):
    return [float(a.replace(",", ".")) for a in re.findall(r"(\d+[.,]\d\d)", text)]


def own_total(menu, lines, now):
    """The same rules written a second time, without campaigns.py: tries every way to use the cart."""
    price = {int(i["id"]): round(float(i["price"]) * 100) for i in menu["items"]}
    cart = {}
    for i, q in lines:
        cart[i] = cart.get(i, 0) + q
    subtotal = sum(price[i] * q for i, q in cart.items())
    today, short = now.date().isoformat(), ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[now.weekday()]
    rules = [r for r in menu.get("campaigns") or [] if r.get("active") is not False
             and (not r.get("days") or short in {d[:3].lower() for d in r["days"]})
             and (r.get("valid_from") or "") <= today <= (r.get("valid_until") or "9999")
             and subtotal >= round(float(r.get("min_subtotal") or 0) * 100)]
    bundles, ids = [], sorted(cart)
    for r in rules:
        if r["type"] == "bundle":
            need = {}
            for part in r["items"]:
                need[int(part["id"])] = need.get(int(part["id"]), 0) + int(part.get("qty", 1))
            if set(need) <= set(ids):
                bundles.append((need, sum(price[i] * q for i, q in need.items()) - round(float(r["price"]) * 100)))
    free = sorted((sorted({int(i) for i in r["item_ids"]} & set(ids), key=lambda i: (price[i], i))
                   for r in rules if r["type"] == "free_item"), key=lambda choices: (len(choices), choices))

    @functools.lru_cache(maxsize=None)
    def gifts(left, n):
        if n == len(free):
            return 0
        best, have = gifts(left, n + 1), dict(zip(ids, left))
        choice = next((i for i in free[n] if have[i]), None)
        if choice is not None:
            best = max(best, price[choice] + gifts(tuple(q - (i == choice) for i, q in have.items()), n + 1))
        return best

    @functools.lru_cache(maxsize=None)
    def most(left, n):
        """The most that the bundles from number n on, then the free items, save."""
        if n == len(bundles):
            return gifts(left, 0)
        need, saves = bundles[n]
        best = most(left, n + 1)
        rest = tuple(q - need.get(i, 0) for i, q in zip(ids, left))
        return max(best, saves + most(rest, n)) if min(rest) >= 0 else best

    total = subtotal - most(tuple(cart[i] for i in ids), 0) if cart else 0
    for r in rules:
        if r["type"] == "percent":
            total -= int(total * float(r["percent"]) / 100 + 0.5 + 1e-6)
    return total / 100


@pytest.mark.parametrize("round_", range(8 * SCALE))
def test_random_owner_and_customer(client, fake_claude, open_now, clock, round_):
    rng = random.Random(SEED * 100_003 + round_)
    moment = [datetime(2026, 12, 21, 20, 0)]
    clock(2026, 12, 21, 20, 0)
    app.app.config["TESTING"] = True  # an error in a page is raised, not hidden behind a 500
    if round_ % 2:
        db.save_menu(RID, {**copy.deepcopy(MENU_FILE), "campaigns": copy.deepcopy(IMPORTED)})
    web = browser()
    log_in(web, link(client))
    undo_stack, saved, trail, lang = [], {}, [], "de"
    old_forms = []
    quoted = None  # the total the customer read last

    def changed(before, code):
        assert code in (303, 400, 404, 409), (code, trail)
        after = document()
        if after != before:
            assert code == 303, trail
            undo_stack.append(before)

    def owner():
        before, n = document(), len(document().get("campaigns") or [])
        what = rng.choice(["add", "add", "edit", "switch", "switch", "delete", "old", "undo", "undo", "price", "rename", "gone", "back", "sold"])
        trail.append(what)
        ids = [str(int(i["id"])) for i in before["items"]]
        fields = {"price": rng.choice(["5", "9,90", "12.5", "15 €", "3", "x"]), "min": rng.choice(["", "10", "25,00", "30"]),
                  "percent": rng.choice(["5", "%10", "12,5", "33", "100"]),
                  "days": rng.choice([[], ["0"], ["1", "2"], [str(d) for d in range(7)]]),
                  "until": rng.choice(["", "", "2026-12-21", "2026-12-22", "2026-12-30"])}
        if what == "add":
            kind = rng.choice(["bundle", "free_item", "percent"])
            data = {**form(web, kind), **fields, "free": rng.sample(ids, min(len(ids), 2)),
                    "product": [rng.choice(ids), rng.choice(ids + [""]), ""], "qty": [rng.choice("123"), "1", "1"]}
            path = f"/campaigns/new/{kind}"
        elif what in ("edit", "switch", "delete") and n:
            number = rng.randrange(n)
            data = form(web, number)
            old_forms.append((number, dict(data)))
            if what == "edit":
                data.update({k: v for k, v in fields.items() if k in data and rng.random() < 0.5})
            elif what == "switch":
                data["state"] = rng.choice(["on", "off"])
            path = f"/campaigns/{number}" + {"edit": "", "switch": "/switch", "delete": "/remove"}[what]
        elif what == "old" and old_forms:
            number, data = rng.choice(old_forms)
            path = f"/campaigns/{number}" + rng.choice(["", "/remove", "/switch"])
            data = {**data, "state": "on", "days": fields["days"]}
        elif what == "undo":
            latest = next((c for c in db.list_panel_changes(RID) if c["undoable"]), None)
            if latest is None:
                assert not undo_stack, trail
                return
            assert post_act(web, "/undo", change=str(latest["id"]))[0] == 303
            assert document() == undo_stack.pop(), trail
            return
        elif what == "price":
            item, price = rng.choice(ids), rng.choice(["2,50", "7,50", "9", "12,49"])
            changed(before, save_product(web, item, price=price, price_ok=str(float(price.replace(",", "."))))[0])
            return
        elif what == "rename":
            changed(before, save_product(web, rng.choice(ids), name=rng.choice(["Pide", "Kola", "Ayran XL", "Tüm {x} %s"]))[0])
            return
        elif what == "gone":
            changed(before, remove(web, int(rng.choice(ids)))[0])
            return
        elif what == "back":
            changed(before, save_product(web, None, name=rng.choice(["Kola", "Ayran", "Pide", "Şalgam"]), price="3",
                                         category="icecek", allergens=[], none="1", price_ok="3.0")[0])
            return
        elif what == "sold":
            post_act(web, f"/menu/{rng.choice(ids)}/sale", state=rng.choice(["on_sale", "on_sale", "off_open"]))
            return
        else:
            return
        for _ in range(rng.choice([1, 1, 2])):  # a double tap
            before = document()
            changed(before, submit(web, path, data)[0])

    def customer():
        nonlocal lang, quoted
        now, menu = moment[0], restaurant().menu
        orders = len(saved)
        state = db.get_flow_state(RID, CUSTOMER) or {}
        old_menu = db.get_menu(RID, state["menu_version"]) if state.get("menu_version") else None
        old_lines = [(line["id"], line["qty"]) for line in state.get("cart", [])]
        what = rng.choice(["add", "add", "less", "checkout", "yes", "yes", "tap", "tap", "no", "note", "junk"])
        trail.append("c:" + what)
        if rng.random() < 0.1 and what != "tap":
            lang = rng.choice(list(TOTAL))
        ids = [int(i["id"]) for i in menu["items"]]
        variants = {int(i["id"]): (i.get("variants") or [None]) for i in menu["items"]}
        if what == "add":
            some = [rng.choice(ids) for _ in range(rng.choice([1, 2, 3]))]
            text = say(client, fake_claude, "bir tane daha bitte", language=lang, address="Kortumstr. 1", wants_checkout=True, add_items=[
                {"id": i, "quantity": rng.choice([1, 2, 3, 25]), "variant": rng.choice(variants[i])} for i in some])
        elif what == "less":
            text = say(client, fake_claude, "doch weniger", language=lang, remove_items=[{"id": rng.choice(ids), "quantity": 1}])
        elif what == "checkout":
            text = say(client, fake_claude, "fertig", language=lang, wants_checkout=True, address="Kortumstr. 1")
        elif what == "yes":
            text = say(client, fake_claude, rng.choice(["ja", "evet lütfen çabuk", "yes"]), language=lang, answer="yes")
        elif what == "tap":
            try:
                button = confirm_id()
            except IndexError:
                return
            text = tap(client, fake_claude, button, "ok")
        elif what == "no":
            text = say(client, fake_claude, "nein doch", language=lang, answer="no")
        elif what == "note":
            text = say(client, fake_claude, "soğansız", language=lang, note=["soğansız"])
        else:
            text = say(client, fake_claude, "🍕🍕", language=lang, off_topic=True)
        assert "Es ist ein Problem" not in text and "Bir sorun" not in text, (text, trail)

        lost = re.search(r"(?:Rabatt|İndirim|Discount): (\S+?)(?: €)? → (\S+?)(?: €)?[.,]?(?:\s|$)", text)
        if lost:
            was, is_ = (amounts(a)[0] for a in lost.groups())
            index = {int(i["id"]): float(i["price"]) for i in old_menu["items"]}
            sub = sum(index[i] * q for i, q in old_lines)
            assert was == pytest.approx(sub - own_total(old_menu, old_lines, now), abs=0.011), (text, trail)
            index = {int(i["id"]): float(i["price"]) for i in menu["items"]}
            sub = sum(index[i] * q for i, q in old_lines)
            assert is_ == pytest.approx(sub - own_total(menu, old_lines, now), abs=0.011), (text, trail)

        order = db.get_order(RID, orders + 1)
        if order:
            lines = [(i["menu_item_id"], i["quantity"]) for i in order["items"]]
            assert order["total"] == campaigns.compute(menu, [{"id": i, "qty": q} for i, q in lines], now=now)["total"], trail
            assert order["total"] == pytest.approx(own_total(menu, lines, now), abs=0.011), (order, trail)
            assert order["total"] == quoted, (order["total"], quoted, trail)
            assert order["total"] == pytest.approx(order["subtotal"] - order["discount_total"], abs=0.001)
            saved[orders + 1] = copy.deepcopy(order)
            quoted = None
            return
        for word in TOTAL.values():
            for line in re.findall(rf"^{word}: (.*)$", text, re.M):
                quoted = amounts(line)[0]
                assert quoted == pytest.approx(own_total(menu, [(i, q) for i, q, _ in cart()], now), abs=0.011), (text, trail)

    for _ in range(60):
        (owner if rng.random() < 0.45 else customer)()
        if rng.random() < 0.3:
            moment[0] += timedelta(minutes=rng.choice([1, 10, 45]))
            clock(*moment[0].timetuple()[:5])
        problems = campaigns.validate_rules(restaurant().menu)
        assert problems == [], (problems, trail)
        for path in ("/campaigns", "/changes", "/summary", "/menu"):
            assert get(web, "/panel" + path).status_code == 200, trail
        for n, was in saved.items():
            order = db.get_order(RID, n)
            assert all(order[k] == was[k] for k in ("total", "subtotal", "discounts", "items")), trail
    while undo_stack:
        latest = next(c for c in db.list_panel_changes(RID) if c["undoable"])
        assert post_act(web, "/undo", change=str(latest["id"]))[0] == 303
        assert document() == undo_stack.pop(), trail
