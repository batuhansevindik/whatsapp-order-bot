"""
Second QA pass over the owner's panel (PR 18, 6f19536). Only cases that
tests/test_qa_panel.py does not have: the fixes of 3a87ebf, login links and
sessions, and a randomised comparison panel = bot = an oracle of its own.
"""

import dataclasses
import html
import os
import random
import re
import threading
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import admin
import app
import db
import opening_hours
import panel
from conftest import CUSTOMER, OWNER, RID, add_restaurant, restaurant, send
from test_after_order import place, to_summary

BASE = "https://bot.example.com"
B_PNID = "200002"
UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
FRIDAY_NOON = (2026, 12, 11, 11, 0)     # 12:00 in Berlin
FRIDAY_NIGHT = (2026, 12, 12, 0, 0)     # Saturday 01:00 in Berlin


class Clock:
    def set(self, *utc):
        self.at = datetime(*utc, tzinfo=UTC)

    def forward(self, **kw):
        self.at += timedelta(**kw)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    clock = Clock()
    clock.set(*FRIDAY_NOON)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz)

    for module in (panel, app, opening_hours, admin):
        monkeypatch.setattr(module, "datetime", FakeDatetime)
    monkeypatch.setattr(db, "_now", lambda: clock.at)
    monkeypatch.setattr(app, "PUBLIC_BASE_URL", BASE)
    return clock


@pytest.fixture
def b():
    return add_restaurant(slug="b", name="Zweitladen", number="+4930123456", phone_number_id=B_PNID)


def hours(open_time, close_time, restaurant_id=RID):
    db.update_restaurant(restaurant_id, open_time=open_time, close_time=close_time)


def browser():
    return app.app.test_client()


def link(client, **kwargs):
    return re.search(rf"{BASE}(/panel/login/\S+)", send(client, "panel", sender=OWNER, **kwargs)).group(1)


def login(client, phone=None, **kwargs):
    phone = phone or browser()
    path = link(client, **kwargs)
    phone.get(path, base_url=BASE)
    assert phone.post(path, base_url=BASE).status_code == 303
    return phone


@pytest.fixture
def web(client):
    return login(client)


class Page:
    def __init__(self, web, path="/panel/", reply=None):
        self.web, self.path = web, path
        self.reply = reply if reply is not None else web.get(path, base_url=BASE)
        self.status = self.reply.status_code
        self.text = html.unescape(self.reply.text)
        self.key = (re.findall(r'name="key" value="(\w+)"', self.text) or [""])[0]
        self.closures = re.findall(r'name="closure" value="(\d+)"><span>(.*?)</span>', self.text)
        self.state = (re.findall(r"<h1>(.*?)</h1>", self.text) or [""])[0]
        self.detail = (re.findall(r"</h1><p>(.*?)</p>", self.text) or [""])[0]
        self.note = (re.findall(r'role="status">(.*?)</p>', self.text) or [""])[0]
        self.error = (re.findall(r'role="alert">(.*?)</p>', self.text) or [""])[0]
        self.quoted = (re.findall(r'<p class="msg">(.*?)</p>', self.text) or [""])[0]
        self.can_pause = '<button class="wide">1 ' in self.text
        # {"Bugün": (day, can be tapped)}
        self.buttons = {label: (day, not off) for day, off, label in re.findall(
            r'name="first" value="([\d-]+)"><button class="wide"( disabled)?>(\w+)<small>', self.text)}

    def tap(self, path, **data):
        """Submit a form of this page (however old it is) and follow the redirect."""
        reply = self.web.post("/panel" + path, base_url=BASE, data={"key": self.key, **data})
        return Page(self.web, reply.headers["Location"]) if reply.status_code == 303 \
            else Page(self.web, "/panel" + path, reply)

    def tap_day(self, label):
        """What a finger does: hit the button at this place, if it is not disabled."""
        day, active = self.buttons[label]
        return self.tap("/close", first=day) if active else self


def say(client, fake, message, **extraction):
    fake.queue(**extraction)
    return send(client, message)


# --- 1. closing days ------------------------------------------------------------------

def test_slow_second_tap_on_today_after_midnight_closes_only_the_night_shift(web, clock):
    """
    Saturday 01:00, Friday's shift runs. "Today" closes Friday. A second tap at the
    same place, after the page came back, must not close Saturday evening as well.
    """
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    page = Page(web).tap_day("Bugün")
    assert [c["first_day"] for c in db.list_closures(RID)] == ["2026-12-11"]
    page.tap_day("Bugün")
    assert [c["first_day"] for c in db.list_closures(RID)] == ["2026-12-11"]


def test_slow_second_tap_on_tomorrow_closes_only_one_day(web):
    page = Page(web).tap_day("Yarın")
    page.tap_day("Yarın")
    assert [c["first_day"] for c in db.list_closures(RID)] == ["2026-12-12"]


def test_slow_second_tap_on_today_during_the_day_closes_only_one_day(web):
    Page(web).tap_day("Bugün").tap_day("Bugün")
    assert [c["first_day"] for c in db.list_closures(RID)] == ["2026-12-11"]


def test_day_picker_starts_with_the_day_the_tomorrow_button_names(web, clock):
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    page = Page(web)
    picker = re.search(r'type="date" name="first" value="([\d-]+)"', page.text).group(1)
    assert page.buttons["Yarın"][0] == picker


def test_closing_today_again_after_it_was_removed(client, fake_claude, web):
    page = Page(web).tap_day("Bugün")
    page = page.tap("/reopen", closure=page.closures[0][0])
    assert page.state == "Şu an açık" and page.buttons["Bugün"] == ("2026-12-11", True)
    page = page.tap_day("Bugün")
    assert page.state == "Şu an kapalı" and len(page.closures) == 1
    assert "geschlossen" in send(client, "Hallo") and fake_claude.calls == []


def test_same_range_from_eight_phones_at_the_same_moment(client):
    phones, start, results = [login(client) for _ in range(8)], threading.Barrier(8), []
    pages = [Page(p) for p in phones]

    def tap(page):
        start.wait()
        results.append(page.tap("/close", first="2026-12-24", last="2026-12-26").note)

    taps = [threading.Thread(target=tap, args=(p,)) for p in pages]
    [t.start() for t in taps]
    [t.join() for t in taps]
    assert len(db.list_closures(RID)) == 1
    assert results == ["Kapatıldı: Perşembe, 24.12. – Cumartesi, 26.12."] * 8


def test_overlapping_ranges_are_listed_and_undone_one_by_one(client, web):
    page = Page(web)
    for first, last in (("2026-12-11", "2026-12-13"), ("2026-12-12", "2026-12-14"), ("2026-12-13", "2026-12-13")):
        page = page.tap("/close", first=first, last=last)
    assert len(page.closures) == 3
    for left, opens in ((2, "bugün"), (1, "bugün"), (0, "bugün")):
        page = page.tap("/reopen", closure=page.closures[0][0])
        assert len(page.closures) == left and page.state == "Şu an açık"
    assert db.list_closures(RID) == []


def test_last_day_before_first_and_one_day_too_far(web):
    page = Page(web)
    assert page.tap("/close", first="2026-12-13", last="2026-12-12").error
    assert page.tap("/close", first="2027-12-11", last="2027-12-11").status == 200
    assert page.tap("/close", first="2027-12-12", last="2027-12-12").status == 400
    assert len(db.list_closures(RID)) == 1


def test_error_page_of_the_date_form_opened_again(web):
    """A phone reopens the tab whose address is now /panel/close."""
    assert Page(web).tap("/close", first="2020-01-01").status == 400
    assert Page(web, "/panel/close").reply.headers["Location"].endswith("/panel/")


# --- 1. pauses ----------------------------------------------------------------------------

def test_confirmation_names_the_real_length_of_a_longer_pause(client, web):
    """admin.py stopped orders for 5 hours; "1 hour" on the panel does not shorten that."""
    db.add_pause(RID, timedelta(hours=5))
    page = Page(web).tap("/pause")
    assert "Devam: bugün 17:00" == page.detail
    assert "1 saat" not in page.note


def test_two_taps_on_pause_that_overtake_each_other_leave_one_pause(web, monkeypatch, clock):
    """
    The time is read before the write lock is taken: the tap of 12:00:00 waits,
    the one of 12:00:01 is saved first, then the older one adds a second pause.
    """
    real_connect, waited = db.connect, []

    def connect():
        if not waited and overtaken:
            waited.append(1)
            moment = clock.at
            clock.forward(seconds=1)
            db.extend_pause(RID, panel.PAUSE)
            clock.at = moment
        return real_connect()

    overtaken = False
    Page(web)
    monkeypatch.setattr(db, "connect", connect)
    overtaken = True
    db.extend_pause(RID, panel.PAUSE)
    clock.forward(seconds=2)
    rows = [c for c in db.list_closures(RID) if c["starts_at"]]
    assert waited and len(rows) == 1


def test_pause_tapped_for_hours_is_always_one_pause_and_one_tap_ends_it(client, fake_claude, web, clock):
    page = Page(web)
    for _ in range(30):
        page = page.tap("/pause")
        clock.forward(minutes=7, seconds=13)
        assert Page(web).state == "Sipariş durduruldu"
    page = Page(web)
    assert len(page.closures) == 1
    assert page.tap("/reopen", closure=page.closures[0][0]).state == "Şu an açık"
    assert "keine Bestellungen an" not in say(client, fake_claude, "Hallo")


def test_pause_shortly_before_opening(client, web, clock):
    clock.set(2026, 12, 11, 7, 1)  # 08:01, opens at 09:00
    page = Page(web)
    assert page.state == "Şu an kapalı" and page.can_pause
    page = page.tap("/pause")
    assert page.detail == "Açılış: bugün 09:01" and "heute um 09:01 Uhr" in send(client, "Hallo")
    clock.set(2026, 12, 11, 8, 0)  # 09:00
    assert Page(web).state == "Sipariş durduruldu"
    clock.set(2026, 12, 11, 8, 1)
    assert Page(web).state == "Şu an açık"


def test_admin_pause_of_24_hours_does_not_read_as_over(web):
    db.add_pause(RID, timedelta(hours=24))
    (_, label), = Page(web).closures
    assert label != "Şimdi, 12:00 saatine kadar"  # it is 12:00 now


# --- 1. confirmations from the address ---------------------------------------------------------

def test_confirmation_of_a_closure_that_was_removed_is_not_shown(web):
    """Close today, remove it, go back (no-store: the page is loaded again)."""
    closed = Page(web).tap_day("Bugün")
    assert closed.note == "Kapatıldı: Cuma, 11.12."
    closed.tap("/reopen", closure=closed.closures[0][0])
    back = Page(web, closed.path)
    assert back.state == "Şu an açık"
    assert "Kapatıldı" not in back.note


def test_restored_tab_after_the_closed_day_does_not_say_closed(web, clock):
    closed = Page(web).tap_day("Bugün")
    clock.forward(days=1)
    back = Page(web, closed.path)
    assert back.state == "Şu an açık"
    assert "Kapatıldı" not in back.note


def test_address_cannot_make_the_panel_confirm_a_closure_that_never_was(web):
    page = Page(web, "/panel/?done=closed&first=2026-12-24&last=2026-12-31")
    assert db.list_closures(RID) == []
    assert "Kapatıldı" not in page.note


@pytest.mark.parametrize("query", [
    "done=closed", "done=closed&first=x&last=y", "done=closed&first=2026-12-24", "done=<script>", "done=error_dates",
    "done=closed&first=0001-01-01&last=9999-12-31", "done=paused", "done=closed&first=2026-02-30&last=2026-02-30",
    "done=closed&first=<b>&last=<b>", "done=%00", "done=closed&done=paused&first=2026-12-24&first=x"])
def test_garbage_in_the_address_neither_crashes_nor_gets_into_the_page(web, query):
    page = Page(web, "/panel/?" + query)
    assert page.status == 200 and "<script" not in page.text and "<b>" not in page.note
    assert "durum" not in page.error and page.state == "Şu an açık"


# --- 1. weekly hours --------------------------------------------------------------------------------

def test_wrong_hours_on_a_closed_weekday_still_say_that_it_is_closed(web):
    page = Page(web, "/panel/hours/6").tap("/hours/6", closed="1")
    page = Page(web, "/panel/hours/6")
    assert "şu anda kapalı" in page.text and 'name="closed"' not in page.text
    wrong = page.tap("/hours/6", open="12:00", close="12:00")
    assert wrong.status == 400 and db.get_opening_hours(RID) == {6: (None, None)}
    assert "şu anda kapalı" in wrong.text and 'name="closed"' not in wrong.text


def test_weekday_closed_and_opened_again_during_its_night_shift(client, fake_claude, web, clock):
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    page = Page(web, "/panel/hours/4").tap("/hours/4", closed="1")
    assert page.state == "Şu an kapalı" and "heute um 17:00 Uhr" in send(client, "Hallo")
    form = Page(web, "/panel/hours/4")
    page = form.tap("/hours/4", open="17:00", close="02:00")
    assert page.state == "Şu an açık" and page.detail == "Kapanış: bugün 02:00"
    assert "eingegangen" in place(client, fake_claude)
    assert db.get_order(RID, 1)["total"] == 25.0


def test_go_key_of_the_phone_keyboard_saves_and_does_not_close_the_weekday(web):
    """Enter submits a form with its first button."""
    text = Page(web, "/panel/hours/4").text
    assert "closed" not in re.search(r"<button[^>]*>", text).group(0)


# --- 1. closing time over adjoining shifts --------------------------------------------------------------

@pytest.mark.parametrize("weekly, closed, utc, detail", [
    # Friday to 03:00, Saturday from 03:00: one long opening
    ({4: ("17:00", "03:00"), 5: ("03:00", "12:00")}, None, (2026, 12, 11, 20, 0), "Kapanış: yarın 12:00"),
    # Overlapping: Friday to 04:00, Saturday from 00:00 to 02:00
    ({4: ("17:00", "04:00"), 5: ("00:00", "02:00")}, None, (2026, 12, 12, 0, 0), "Kapanış: bugün 04:00"),
    # One minute between the shifts is a gap
    ({4: ("17:00", "02:59"), 5: ("03:00", "12:00")}, None, (2026, 12, 11, 20, 0), "Kapanış: yarın 02:59"),
    # All day every day, a holiday on the 24th
    ({d: ("00:00", "00:00") for d in range(7)}, date(2026, 12, 24), (2026, 12, 11, 20, 0),
     "Kapanış: 24.12. Perşembe 00:00"),
    # The holiday itself would adjoin
    ({4: ("17:00", "03:00"), 5: ("03:00", "12:00")}, date(2026, 12, 12), (2026, 12, 11, 20, 0),
     "Kapanış: yarın 03:00"),
])
def test_closing_time_over_adjoining_shifts(client, web, clock, weekly, closed, utc, detail):
    for weekday, times in weekly.items():
        db.set_opening_hours(RID, weekday, *times)
    if closed:
        db.add_closed_days(RID, closed, closed)
    clock.set(*utc)
    assert Page(web).detail == detail


# --- 2. login and sessions -------------------------------------------------------------------------------

def test_double_tap_on_the_login_button_logs_in(client):
    """
    The second tap goes out before the first answer is back, so it carries no session
    cookie, and the browser drops the first answer with the cookie in it (seen in
    Chromium, see run/drive.js). Only the second answer counts.
    """
    phone, path = browser(), link(client)
    Page(phone, path)
    phone.post(path, base_url=BASE)
    phone.delete_cookie("panel", domain="bot.example.com", path="/panel")
    phone.post(path, base_url=BASE)
    assert Page(phone).status == 200


def test_dead_link_of_the_second_restaurant_does_not_silently_open_the_first(client, fake_claude, web, b, clock):
    """
    One owner, two restaurants. The phone is logged in to the first. The owner asks
    the second for a link, opens it too late and taps "1 hour": the wrong shop stops.
    """
    path = link(client, phone_number_id=B_PNID)
    clock.forward(minutes=11)
    page = Page(web, path)
    if page.status == 303:
        page = Page(web, page.reply.headers["Location"])
        assert page.note or page.error or "artık geçerli değil" in page.text, \
            "the first restaurant's panel opened without a word: " + re.search(r"<header.*?</p>", page.text).group(0)
    assert "artık geçerli değil" in page.text


def test_logout_page_opened_again_is_a_panel_page(web):
    """After logging out the address is /panel/logout; the phone loads it with GET when the tab comes back."""
    assert Page(web).tap("/logout").status == 200
    again = Page(web, "/panel/logout")
    assert again.status in (200, 303, 401), again.text[:120]


def test_logout_on_one_phone_leaves_an_open_link_usable(client, web):
    path = link(client)
    Page(web).tap("/logout")
    assert browser().post(path, base_url=BASE).status_code == 303


def test_logout_on_all_phones_ends_an_open_link_too(client, web):
    path, second = link(client), login(client)
    path = link(client)
    Page(web).tap("/logout", all="1")
    assert Page(second).status == 401 and browser().post(path, base_url=BASE).status_code == 410


def test_logout_twice_and_old_page_after_logout(client, web):
    page = Page(web)
    page.tap("/logout")
    assert page.tap("/logout").status == 401 and page.tap("/pause").status == 401
    login(client, web)  # logged in again, the page is from the old session
    assert page.tap("/pause").status == 403 and db.list_closures(RID) == []
    assert Page(web).tap("/pause").state == "Sipariş durduruldu"


def test_session_lasts_thirty_days_from_the_login_not_from_the_last_visit(client, clock):
    phone = login(client)
    for _ in range(29):
        clock.forward(days=1)
        assert Page(phone).status == 200
    clock.forward(hours=23, minutes=59, seconds=59)
    assert Page(phone).status == 200
    clock.forward(seconds=1)
    assert Page(phone).status == 401
    login(client, phone)
    assert Page(phone).status == 200


def test_link_lasts_ten_minutes_to_the_second(client, clock):
    path = link(client)
    clock.forward(minutes=9, seconds=59)
    assert Page(browser(), path).status == 200
    clock.forward(seconds=1)
    assert Page(browser(), path).status == 410 and browser().post(path, base_url=BASE).status_code == 410


def test_link_shown_before_and_tapped_after_it_expired_or_was_replaced(client, clock):
    phone, path = browser(), link(client)
    assert "Lezzet Durağı" in Page(phone, path).text
    link(client)
    late = phone.post(path, base_url=BASE)
    assert late.status_code == 410 and Page(phone).status == 401


def test_owner_change_in_one_restaurant_leaves_the_other_logged_in(client, web, b):
    phone_b = login(client, phone_number_id=B_PNID)
    path_b = link(client, phone_number_id=B_PNID)
    db.update_restaurant(RID, owner_phone="+4915100000000")
    assert Page(web).status == 401 and "Zweitladen" in Page(phone_b).text
    assert browser().post(path_b, base_url=BASE).status_code == 303
    assert "/panel/login/" not in send(client, "panel", sender=OWNER)  # a customer of the first one now


def test_saving_the_same_owner_number_in_another_spelling_keeps_the_session(web):
    db.update_restaurant(RID, owner_phone=OWNER.replace("+49151", "+49 151 "))
    assert Page(web).status == 200


def test_owner_number_changed_by_admin_and_back_between_opening_and_tapping(client, web):
    page, path = Page(web), link(client)
    for number in ("+4915100000000", OWNER):
        db.update_restaurant(RID, owner_phone=number)
    assert page.tap("/pause").status == 401 and db.list_closures(RID) == []
    assert Page(browser(), path).status == 410
    assert Page(login(client)).status == 200


def test_login_key_is_no_session_and_session_key_is_no_login(client):
    path = link(client)
    phone = browser()
    phone.set_cookie("panel", path.rsplit("/", 1)[1], domain="bot.example.com", path="/panel")
    assert Page(phone).status == 401
    phone = login(client)
    key = phone.get_cookie("panel", "bot.example.com", "/panel").value
    assert Page(browser(), "/panel/login/" + key).status == 410


# --- 3. the customer in the middle of an order ----------------------------------------------------------------

STAGES = {
    "cart": dict(add_items=[{"id": 2, "quantity": 2}]),
    "address": dict(add_items=[{"id": 2, "quantity": 2}], wants_checkout=True),
    "confirm": dict(add_items=[{"id": 2, "quantity": 2}], address="Kortumstr. 1", wants_checkout=True),
}


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("change", ["pause", "today", "weekday"])
def test_owner_stops_and_restarts_during_an_order(client, fake_claude, web, stage, change):
    """The cart survives at every stage and ends in one order with the right total."""
    say(client, fake_claude, "2 Tavuk Şiş", **STAGES[stage])
    if change == "weekday":
        Page(web, "/panel/hours/4").tap("/hours/4", closed="1")
    else:
        Page(web).tap("/pause") if change == "pause" else Page(web).tap_day("Bugün")
    calls = len(fake_claude.calls)
    page, reply = Page(web), send(client, "Kortumstr. 1, das ist alles")
    assert page.state != "Şu an açık" and len(fake_claude.calls) == calls
    assert app.closed_text(restaurant(), "de") in reply
    assert ("Warenkorb bleibt gespeichert" in reply) == (change == "pause")
    assert db.get_order(RID, 1) is None
    if change == "weekday":
        Page(web, "/panel/hours/4").tap("/hours/4", open="09:00", close="23:00")
    else:
        page.tap("/reopen", closure=page.closures[0][0])
    assert "25,00" in say(client, fake_claude, "Kortumstr. 1, das ist alles", address="Kortumstr. 1",
                          wants_checkout=True)
    assert "eingegangen" in say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == 25.0 and db.get_order(RID, 2) is None


def test_minimum_changed_back_and_forth_during_the_summary(client, fake_claude, web):
    to_summary(client, fake_claude)
    Page(web).tap("/min-order", amount="100")
    Page(web).tap("/min-order", amount="12")
    assert "eingegangen" in say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == 25.0


def test_owner_can_still_accept_an_order_after_closing_today(client, fake_claude, web):
    place(client, fake_claude)
    Page(web).tap_day("Bugün")
    assert "onaylandı" in send(client, "kabul 1 30", sender=OWNER)
    assert db.get_order(RID, 1)["status"] == db.ORDER_ACCEPTED


# --- 3. randomised: panel = bot = oracle --------------------------------------------------------------------------

TIMES = ["00:00", "00:30", "01:00", "02:00", "03:00", "04:00", "06:00", "09:00", "11:00", "11:30", "14:00", "17:00",
         "18:15", "22:00", "23:00", "23:59"]
TR_DAYS = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")
DE_DAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
MINUTE = timedelta(minutes=1)
PLANS, SEED = int(os.environ.get("PLANS", 2_000)), int(os.environ.get("SEED", 18))


def first_moment(day, hhmm, tz):
    """The first minute (UTC) at which the clock on the wall has reached this time."""
    wall = datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time())
    at = wall.replace(tzinfo=UTC) - timedelta(hours=4)
    offsets = {(at + timedelta(hours=h)).astimezone(tz).utcoffset() for h in (0, 8)}
    exact = [u for u in ((wall - o).replace(tzinfo=UTC) for o in offsets)
             if u.astimezone(tz).replace(tzinfo=None) == wall]
    if exact:
        return min(exact)
    while at.astimezone(tz).replace(tzinfo=None) < wall:
        at += MINUTE
    return at


class Oracle:
    """Opening times worked out as plain UTC intervals, sharing no code with opening_hours.py."""

    def __init__(self, tz, week, closed, pauses, around, days=30):
        self.tz, self.pauses = tz, pauses
        spans = []
        for n in range(-3, days):
            day = around + timedelta(days=n)
            times = week[day.weekday()]
            if times is None or any(a <= day <= z for a, z in closed):
                continue
            end = day + timedelta(days=1) if times[1] <= times[0] else day
            spans.append((first_moment(day, times[0], tz), first_moment(end, times[1], tz)))
        self.spans = []
        for a, z in sorted(spans):
            if self.spans and a <= self.spans[-1][1]:
                self.spans[-1] = (self.spans[-1][0], max(z, self.spans[-1][1]))
            else:
                self.spans.append((a, z))

    def shop_open_until(self, now):
        return next((z for a, z in self.spans if a <= now < z), None)

    def paused_until(self, now):
        end = max((z for a, z in self.pauses if a <= now < z), default=None)
        return end

    def next_opening(self, now):
        at = now
        while True:
            end = self.paused_until(at)
            if end:
                at = end
                continue
            if self.shop_open_until(at):
                return at
            at = min((a for a, _ in self.spans if a > at), default=None)
            if at is None:
                return None

    def when(self, at, now, lang):
        if at.second:
            at = at.replace(second=0) + MINUTE  # in UTC, so a clock change cannot get in between
        at, today = at.astimezone(self.tz), now.astimezone(self.tz).date()
        days = (at.date() - today).days
        if lang == "tr":
            return {0: f"bugün {at:%H:%M}", 1: f"yarın {at:%H:%M}"}.get(
                days, f"{at:%d.%m.} {TR_DAYS[at.weekday()]} {at:%H:%M}")
        return {0: f"heute um {at:%H:%M} Uhr", 1: f"morgen um {at:%H:%M} Uhr"}.get(
            days, f"am {DE_DAYS[at.weekday()]}, {at:%d.%m.}, um {at:%H:%M} Uhr")

    def expected(self, now):
        """(state, detail on the panel, what a German customer reads or None)"""
        if self.shop_open_until(now) and not self.paused_until(now):
            end = self.shop_open_until(now)
            always = end >= max(z for _, z in self.spans)
            return "Şu an açık", "Her zaman açık" if always else "Kapanış: " + self.when(end, now, "tr"), None
        paused, opens = bool(self.shop_open_until(now)), self.next_opening(now)
        state = "Sipariş durduruldu" if paused else "Şu an kapalı"
        if opens is None:
            return state, "Açılacağı bir gün yok. Haftalık saatleri kontrol et.", "Wir haben derzeit geschlossen."
        if paused:
            return state, "Devam: " + self.when(opens, now, "tr"), \
                f"Wir nehmen gerade keine Bestellungen an. Bestellen können Sie wieder {self.when(opens, now, 'de')}."
        return state, "Açılış: " + self.when(opens, now, "tr"), \
            f"Wir haben derzeit geschlossen. Wir öffnen wieder {self.when(opens, now, 'de')}."


def random_week(rnd, times=TIMES):
    def one():
        kind = rnd.random()
        if kind < .15:
            return None
        if kind < .3:
            return "00:00", "00:00"
        a, z = rnd.sample(times, 2)
        return a, z
    usual = one()
    return [usual if rnd.random() < .5 else one() for _ in range(7)]


def random_plan(rnd, times=TIMES):
    """(tz, week, closed ranges, pauses, a moment): often in the nights the clocks change."""
    tz = ZoneInfo(rnd.choice(["Europe/Berlin"] * 4 + ["Europe/Istanbul", "Europe/London"]))
    around = rnd.choice([date(2026, 3, 29), date(2026, 10, 25), date(2027, 3, 28), date(2026, 12, 31),
                         date(2026, 1, 1) + timedelta(days=rnd.randrange(700))])
    now = datetime(around.year, around.month, around.day, tzinfo=UTC) + timedelta(
        seconds=rnd.randrange(-30 * 3600, 30 * 3600) // rnd.choice([1, 60, 1800]) * rnd.choice([1, 60, 1800]))
    now = max(now, datetime(around.year, around.month, around.day, tzinfo=UTC) - timedelta(days=2))
    now = min(now, datetime(around.year, around.month, around.day, tzinfo=UTC) + timedelta(days=2))
    closed = []
    for _ in range(rnd.choice([0, 0, 1, 1, 2, 3])):
        first = around + timedelta(days=rnd.randrange(-3, 4))
        closed.append((first, first + timedelta(days=rnd.choice([0, 0, 1, 3]))))
    pauses = []
    for _ in range(rnd.choice([0, 0, 1, 2])):
        start = now - timedelta(seconds=rnd.randrange(0, 5400))
        pauses.append((start, start + timedelta(minutes=rnd.choice([60, 60, 90, 300]))))
    return tz, random_week(rnd, times), closed, pauses, now


def rows_of(closed, pauses):
    rows = [{"first_day": a.isoformat(), "last_day": z.isoformat(), "starts_at": None, "ends_at": None}
            for a, z in closed]
    rows += [{"first_day": None, "last_day": None, "starts_at": a.isoformat(timespec="seconds"),
              "ends_at": z.isoformat(timespec="seconds")} for a, z in pauses]
    return [{"id": n + 1, **row} for n, row in enumerate(rows)]


def schedule_of(tz, week, rows):
    return opening_hours.Schedule(tz, None, {d: t or (None, None) for d, t in enumerate(week)}, rows)


def test_random_plans_panel_bot_and_oracle_agree(monkeypatch, clock):
    """Random plans (more with PLANS=, other ones with SEED=) without the web server: state, closing/opening time and the customer's text."""
    shop, rnd = restaurant(), random.Random(SEED)
    wrong = []
    for n in range(PLANS):
        tz, week, closed, pauses, now = plan = random_plan(rnd)
        if any(z.astimezone(tz).utcoffset() != (z + MINUTE).astimezone(tz).utcoffset() for _, z in pauses):
            continue  # test_pause_rounded_up_into_the_clock_change
        clock.at, rows = now, rows_of(closed, pauses)
        shop_now = dataclasses.replace(shop, timezone=tz.key, schedule=schedule_of(tz, week, rows))
        monkeypatch.setattr(db, "list_closures", lambda _: rows)
        view = panel.status_view(shop_now, now.astimezone(tz), "tr", app.closed_text)
        state, detail, customer = Oracle(tz, week, closed, pauses, now.date()).expected(now)
        bot = None if app.is_within_working_hours(shop_now) else app.closed_text(shop_now, "de")
        shown = panel.TEXTS[view["state"]]["tr"]
        if (shown, view["detail"], bot) != (state, detail, customer):
            wrong.append((plan, (shown, view["detail"], bot), (state, detail, customer)))
    assert not wrong, f"{len(wrong)} differ, first: {wrong[0]}"


def moments(schedule, now, days=9):
    """When this schedule takes orders from now on, in steps of 15 minutes."""
    return [schedule.is_open(now + timedelta(minutes=15 * n)) for n in range(days * 96)]


def test_random_plans_disabled_buttons_and_hidden_closures_change_nothing(monkeypatch, clock):
    """
    A disabled button must be one that would do nothing; a closure that is not
    listed must be one whose removal would do nothing.
    """
    shop, rnd, wrong = restaurant(), random.Random(81), []
    for n in range(PLANS // 10):
        tz, week, closed, pauses, now = plan = random_plan(rnd)
        clock.at, rows = now, rows_of(closed, pauses)
        schedule = schedule_of(tz, week, rows)
        monkeypatch.setattr(db, "list_closures", lambda _: rows)
        view = panel.status_view(dataclasses.replace(shop, timezone=tz.key, schedule=schedule),
                                 now.astimezone(tz), "tr", app.closed_text)
        before = moments(schedule, now)

        def same(changed):
            return moments(schedule_of(tz, week, changed), now) == before

        for button in view["days"]:
            day = date.fromisoformat(button["day"])
            if not button["active"] and not same(rows + rows_of([(day, day)], [])):
                wrong.append(("disabled " + button["label"], plan))
        if not view["can_pause"] and not same(rows + rows_of([], [(now, now + panel.PAUSE)])):
            wrong.append(("disabled pause", plan))
        listed = {c["id"] for c in view["closures"]}
        for row in rows:
            if row["id"] not in listed and not same([r for r in rows if r is not row]):
                wrong.append(("hidden closure", row, plan))
    assert not wrong, f"{len(wrong)} wrong, first: {wrong[0]}"


def test_random_owner_over_http_page_and_customer_agree(client, web, clock, fake_claude):
    """
    400 random actions of an owner through the real pages, the time moving on in
    between. After each one the page and a new customer must say what the oracle says.
    """
    rnd, tz = random.Random(2026), BERLIN
    clock.set(2026, 10, 1, 10, 0)
    phone, old = login(client), []
    week = [("09:00", "23:00")] * 7
    for n in range(PLANS // 20):
        clock.forward(minutes=rnd.choice([0, 0, 7, 45, 180, 600]))
        if Page(phone).status == 401:
            login(client, phone)
        page, action = Page(phone), rnd.choice(["pause", "today", "tomorrow", "range", "hours", "remove", "remove"])
        local = clock.at.astimezone(tz).date()
        if action == "pause" and page.can_pause:
            page.tap("/pause")
        elif action in ("today", "tomorrow"):
            page.tap_day("Bugün" if action == "today" else "Yarın")
        elif action == "range":
            first = local + timedelta(days=rnd.randrange(0, 5))
            assert page.tap("/close", first=first, last=first + timedelta(days=rnd.randrange(0, 4))).note
        elif action == "hours":
            weekday, times = rnd.randrange(7), random_week(rnd)[0]
            Page(phone, f"/panel/hours/{weekday}").tap(
                f"/hours/{weekday}", **({"closed": "1"} if times is None else {"open": times[0], "close": times[1]}))
            week[weekday] = times
        elif page.closures:
            page.tap("/reopen", closure=rnd.choice(page.closures)[0])
        rows = db.list_closures(RID)
        closed = [(date.fromisoformat(r["first_day"]), date.fromisoformat(r["last_day"]))
                  for r in rows if r["first_day"]]
        pauses = [(datetime.fromisoformat(r["starts_at"]), datetime.fromisoformat(r["ends_at"]))
                  for r in rows if r["starts_at"]]
        state, detail, customer = Oracle(tz, week, closed, pauses, local).expected(clock.at)
        page = Page(phone)
        assert (page.state, page.detail) == (state, detail), (n, action, clock.at, week, closed, pauses)
        if customer:
            assert send(client, "Hallo", sender=f"+4917000{n:05d}") == customer
        else:
            assert "geschlossen" not in say_from(client, fake_claude, f"+4917000{n:05d}")
    assert db.list_closures(RID)


def say_from(client, fake, sender):
    fake.queue()
    return send(client, "Hallo", sender=sender)


@pytest.mark.parametrize("utc, resumes", [
    ((2026, 3, 28, 23, 59, 30), "bugün 03:00"),     # 00:59:30 + 1 h = 01:59:30, then the clocks jump to 03:00
    ((2026, 10, 24, 23, 59, 30), "bugün 02:00"),    # 01:59:30 summer time + 1 h = 02:59:30, then 02:00 winter time
])
def test_pause_rounded_up_into_the_clock_change(client, clock, utc, resumes):
    hours("17:00", "05:00")
    clock.set(*utc)
    page = Page(login(client)).tap("/pause")
    assert page.detail == "Devam: " + resumes
