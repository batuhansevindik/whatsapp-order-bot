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
