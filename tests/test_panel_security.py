"""Attacks on every page of the panel at once: a new route is covered without a new test."""

import copy
import io
import re

import pytest

import app
import db
from conftest import MENU_FILE, RID, add_restaurant
from test_panel import BASE, base_url, browser, get, link, log_in, web  # noqa: F401 (fixtures)

HUGE = "9" * 25  # larger than any integer of SQLite
JUNK = ["", "x", HUGE, "-1", "1e400", "NaN", "\x00", "\u202e", "٣", "<script>", "a" * 5000, "{0.__class__}", "%s", "';--"]
FIELDS = ["first", "last", "closure", "open", "close", "amount", "name", "price", "category", "variants", "allergens", "none",
          "seen", "state", "change", "kind", "product", "qty", "free", "min", "percent", "days", "start", "until", "rate",
          "version", "discount_ok", "price_ok", "allergens_ok"]


def routes(method, *values):
    """The addresses of all panel pages with this method, their placeholders filled in."""
    for rule in app.app.url_map.iter_rules():
        if rule.rule.startswith("/panel") and method in rule.methods:
            for value in values if "<" in rule.rule else values[:1]:
                yield re.sub(r"<int:\w+>", value if value.isdigit() else "0", re.sub(r"<\w+>", value, rule.rule))


@pytest.fixture
def real_errors(monkeypatch):
    """A crash is a 500, as on the server."""
    monkeypatch.setitem(app.app.config, "TESTING", False)
    monkeypatch.setitem(app.app.config, "PROPAGATE_EXCEPTIONS", False)


def test_odd_values_never_crash_a_page(web, real_errors):
    key = re.search(r'name="key" value="(\w+)"', get(web).text).group(1)
    for path in set(routes("GET", "0", "7", HUGE, "bundle", "percent")):
        assert get(web, path).status_code < 500, path
    for path in set(routes("POST", "0", "7", HUGE, "bundle", "free_item", "percent")):
        if path.endswith("/logout") or "/login/" in path:
            continue
        for junk in JUNK:
            for real in ({}, {"kind": "percent"}, {"kind": "bundle", "product": "7"}):
                data = {**dict.fromkeys(FIELDS, junk), **real, "key": key}
                assert web.post(path, base_url=BASE, data=data).status_code < 500, (path, junk, real)


def test_without_a_session_no_page_shows_or_changes_anything(web):
    before, name = db.get_active_menu(RID), db.get_restaurant(RID)["name"]
    for method in ("GET", "POST"):
        for path in routes(method, "0", "bundle"):
            reply = browser().open(path, base_url=BASE, method=method)
            assert reply.status_code in (303, 401, 410), (method, path)
            assert name not in reply.text, path
    assert db.get_active_menu(RID) == before and db.list_panel_changes(RID) == []


def test_every_form_needs_the_key_of_this_session(client, web):
    add_restaurant(slug="b", name="Zweitladen", number="+4930123456", phone_number_id="200002")
    other = browser()
    log_in(other, link(client, phone_number_id="200002"))
    others_key = re.search(r'name="key" value="(\w+)"', get(other).text).group(1)
    for path in routes("POST", "0", "bundle"):
        if "/login/" not in path:
            for data in ({}, {"key": others_key}):
                assert web.post(path, base_url=BASE, data=data).status_code == 403, path


def test_every_page_escapes_what_the_owner_or_a_file_wrote(client, web):
    menu, attack = copy.deepcopy(MENU_FILE), '"><img src=x onerror=1>'
    menu["items"][0]["name"] = attack
    next(i for i in menu["items"] if i.get("variants"))["variants"] = [attack, "b"]
    menu["campaigns"][0]["name"] = {"de": attack, "tr": attack}
    db.save_menu(RID, menu)
    db.update_restaurant(RID, name=attack)
    pages = [get(web, path).text for path in routes("GET", "0", "1", "7", "bundle")] \
        + [get(browser(), link(client)).text]
    assert sum("&lt;img" in page for page in pages) > 5
    assert not any("<img" in page or "<script" in page for page in pages)


class Body(io.BytesIO):
    """Counts what the server really reads."""
    taken = 0

    def readinto(self, buffer):
        count = super().readinto(buffer)
        Body.taken += count
        return count


def without_length(client, path, size, **kwargs):
    """A body sent in chunks: no Content-Length says how much will come."""
    return client.post(path, base_url=BASE, input_stream=Body(b"key=" + b"a" * size), headers={"Transfer-Encoding": "chunked"},
                       environ_overrides={"wsgi.input_terminated": True}, content_type="application/x-www-form-urlencoded", **kwargs)


def test_large_bodies_are_refused_with_and_without_a_length(client, web, monkeypatch):
    # Without a length, reading stops at the limit; the rest is cut off, so key or signature cannot be right.
    assert without_length(web, "/panel/min-order", 70_000).status_code in (403, 413)
    monkeypatch.setattr(app, "META_SIGNATURE_CHECK", True)
    assert client.post("/webhook", data=b"a" * 5_000_000).status_code == 413
    assert without_length(client, "/webhook", 5_000_000).status_code in (403, 413)
    assert 0 < Body.taken < 4.5 * 1024 * 1024
    assert client.post("/webhook", data=b"a" * 3_000_000).status_code == 403  # read, then no valid signature


def test_webhook_check_cannot_run_a_script_on_the_address_of_the_panel(client, monkeypatch):
    monkeypatch.setattr(app, "META_VERIFY_TOKEN", "secret")
    query = {"hub.mode": "subscribe", "hub.verify_token": "secret", "hub.challenge": "<script>alert(1)</script>"}
    reply = client.get("/webhook", query_string=query)
    assert reply.status_code == 200 and reply.text == query["hub.challenge"]
    assert reply.mimetype == "text/plain" and reply.headers["X-Content-Type-Options"] == "nosniff"
    for token in ("", "secre", "ş"):
        assert client.get("/webhook", query_string={**query, "hub.verify_token": token}).status_code == 403


def test_no_page_outside_the_panel_may_run_scripts(client, web):
    for path in ("/", "/webhook", "/nothing/here", "/panel/nothing"):
        reply = client.get(path)
        assert reply.headers["Content-Security-Policy"].startswith("default-src 'none'"), path
    assert "form-action 'self'" in get(web).headers["Content-Security-Policy"]  # the panel's own rules stay


def test_a_phone_number_in_the_log_cannot_be_found_by_trying(monkeypatch):
    first = app.mask("+491701234567")
    assert first == app.mask("+491701234567") != app.mask("+491701234568")
    monkeypatch.setattr(app, "_MASK_KEY", b"another start")
    assert app.mask("+491701234567") != first


def test_a_flood_at_one_restaurant_does_not_hold_up_the_others(client):
    other = add_restaurant(slug="b", name="Zweitladen", number="+4930123456", phone_number_id="200002")

    def write(restaurant_id, phone, number):
        db.enqueue_inbound(restaurant_id, f"{phone}-{number}", "1", phone, {"text": str(number)})

    def handle():
        item = db.claim_inbound()
        db.finish_inbound(item["restaurant_id"], item["id"], item["claim"])
        return item["restaurant_id"], item["phone"], item["payload"]["text"]
    for n in range(30):
        write(RID, "+491", n)
    assert [handle()[2] for _ in range(3)] == ["0", "1", "2"]  # one customer's messages stay in order
    write(RID, "+492", 0)
    write(other, "+493", 0)
    assert handle()[:2] == (other, "+493")
    assert handle()[:2] == (RID, "+492")
    assert [handle()[2] for _ in range(27)] == [str(n) for n in range(3, 30)] and db.claim_inbound() is None


def test_followups_are_not_put_off_by_a_flood(monkeypatch):
    order = []
    monkeypatch.setattr(app, "drain_inbox", lambda limit: order.append(limit) or limit)
    monkeypatch.setattr(app, "run_followups", lambda: order.append("followups"))

    class Stop(BaseException):
        pass

    def wait(timeout):
        assert app._wakeup.is_set()  # go on at once
        raise Stop
    monkeypatch.setattr(app._wakeup, "wait", wait)
    with pytest.raises(Stop):
        app._worker_loop()
    app._wakeup.clear()
    assert order[1:] == ["followups"]
