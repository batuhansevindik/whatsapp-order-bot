"""
Adversarial cases for the owner's panel: a clumsy owner (double taps, the back
button, yesterday's page, garbage), midnight and the DST nights, closures on top
of each other, and what a customer in the middle of an order reads after each change.
"""

import html
import re
import threading
from datetime import date, datetime, timedelta, timezone

import pytest

import app
import db
import opening_hours
import panel
from conftest import (CUSTOMER, OWNER, RESTAURANT_NUMBER, RESTAURANT_PNID, RID, add_restaurant, inbound,
                      message_text, post_payload, restaurant, send)
from test_after_order import place, to_summary

BASE = "https://bot.example.com"
B_PNID = "200002"
UTC = timezone.utc
# 2026-12-11 is a Friday; Berlin is UTC+1 then. Moments are given in UTC, which is
# the only unambiguous way to name a time in the night the clocks go back.
FRIDAY_NOON = (2026, 12, 11, 11, 0)
FRIDAY_NIGHT = (2026, 12, 12, 0, 0)     # Saturday 01:00 in Berlin, Friday's shift


class Clock:
    def set(self, *utc):
        self.at = datetime(*utc, tzinfo=UTC)

    def forward(self, **kw):
        self.at += timedelta(**kw)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The time panel, bot and database see. Friday 2026-12-11, 12:00 in Berlin."""
    clock = Clock()
    clock.set(*FRIDAY_NOON)

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at.astimezone(tz)

    for module in (panel, app, opening_hours):
        monkeypatch.setattr(module, "datetime", FakeDatetime)
    monkeypatch.setattr(db, "_now", lambda: clock.at)
    monkeypatch.setattr(app, "PUBLIC_BASE_URL", BASE)
    return clock


def hours(open_time, close_time, restaurant_id=RID):
    db.update_restaurant(restaurant_id, open_time=open_time, close_time=close_time)


def link(client, **kwargs):
    return re.search(rf"{BASE}(/panel/login/\S+)", send(client, "panel", sender=OWNER, **kwargs)).group(1)


def login(client, phone=None, **kwargs):
    phone = phone or app.app.test_client()
    path = link(client, **kwargs)
    phone.get(path, base_url=BASE)
    assert phone.post(path, base_url=BASE).status_code == 303
    return phone


@pytest.fixture
def web(client):
    return login(client)


class Page:
    """One rendered page. It keeps its forms, so a test can tap a button of an old one."""

    def __init__(self, web, path="/panel/"):
        self.web, self.reply = web, web.get(path, base_url=BASE)
        self.text = html.unescape(self.reply.text)
        self.key = (re.findall(r'name="key" value="(\w+)"', self.text) or [""])[0]
        self.closures = re.findall(r'name="closure" value="(\d+)"><span>(.*?)</span>', self.text)
        self.days = dict(re.findall(r'name="first" value="([\d-]+)"><button class="wide">(\w+)', self.text))
        self.note = (re.findall(r'role="status">(.*?)</p>', self.text) or [""])[0]

    def tap(self, path, **data):
        """Submit a form of this page and follow the redirect, like a browser."""
        reply = self.web.post("/panel" + path, base_url=BASE, data={"key": self.key, **data})
        return Page(self.web, reply.headers["Location"]) if reply.status_code == 303 else reply


def say(client, fake, message, **extraction):
    fake.queue(**extraction)
    return send(client, message)


def confirm_button(graph):
    last = [m for m in graph.to(CUSTOMER) if m["type"] == "interactive"
            and m["interactive"]["type"] == "button"][-1]
    return last["interactive"]["action"]["buttons"][0]["reply"]["id"]


def order_count():
    with db.connect() as conn:
        return conn.execute("SELECT count(*) FROM orders").fetchone()[0]


# --- a clumsy owner -----------------------------------------------------------------------

def test_double_tap_on_today_after_midnight_does_not_claim_nothing_was_saved(web, clock):
    """The first tap ends Friday's shift, so for the second one "today" is already Saturday."""
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    page = Page(web)
    assert page.days["2026-12-11"] == "Bugün"
    page.tap("/close", first="2026-12-11")
    second = page.tap("/close", first="2026-12-11")
    assert len(db.list_closures(RID)) == 1
    assert "Kaydedilmedi" not in second.text


def test_double_tap_on_close_at_the_same_moment_leaves_one_closure(web, monkeypatch):
    """Two rows would mean: the owner removes the closure and the restaurant stays closed."""
    page, both = Page(web), threading.Barrier(2, timeout=1)
    real = db.add_closed_days

    def slow(*args):
        try:
            both.wait()  # both requests have looked for an equal closure by now
        except threading.BrokenBarrierError:
            pass
        return real(*args)

    monkeypatch.setattr(db, "add_closed_days", slow)
    cookie = web.get_cookie("panel", "bot.example.com", "/panel").value

    def tap():
        phone = app.app.test_client()
        phone.set_cookie("panel", cookie, domain="bot.example.com", path="/panel")
        phone.post("/panel/close", base_url=BASE, data={"key": page.key, "first": "2026-12-24"})

    taps = [threading.Thread(target=tap) for _ in range(2)]
    [t.start() for t in taps]
    [t.join() for t in taps]
    assert len(db.list_closures(RID)) == 1


def test_remove_on_an_old_page_does_not_claim_success_while_still_paused(web, clock):
    """Pause, pause again later, back button, "remove" the first one: it no longer exists."""
    old = Page(web).tap("/pause")
    clock.forward(minutes=20)
    old.tap("/pause")
    after = old.tap("/reopen", closure=old.closures[0][0])
    assert "Sipariş durduruldu" in after.text and len(after.closures) == 1
    assert "kaldırıldı" not in after.note


def test_remove_tapped_twice_removes_only_that_closure(web):
    db.add_closed_days(RID, date(2026, 12, 24), date(2026, 12, 26))
    page = Page(web).tap("/pause")
    pause_id = next(i for i, label in page.closures if "saatine kadar" in label)
    for _ in range(2):
        after = page.tap("/reopen", closure=pause_id)
    assert [label for _, label in after.closures] == ["Perşembe, 24.12. – Cumartesi, 26.12."]


def test_id_of_a_removed_closure_is_never_used_again(web):
    old = Page(web).tap("/pause")
    old.tap("/reopen", closure=old.closures[0][0])
    Page(web).tap("/close", first="2026-12-24")
    old.tap("/reopen", closure=old.closures[0][0])  # back button
    assert [c["first_day"] for c in db.list_closures(RID)] == ["2026-12-24"]


def test_tab_restored_the_next_day_does_not_repeat_the_old_message(web, clock):
    """A phone reloads /panel/?done=paused when the owner returns to the tab."""
    assert "13:00 saatine kadar" in Page(web).tap("/pause").note
    clock.forward(days=1)
    page = Page(web, "/panel/?done=paused")
    assert "Şu an açık" in page.text
    assert "sipariş alınmayacak" not in page.note


def test_yesterdays_page_never_closes_another_day_than_it_names(web, clock):
    page = Page(web)
    assert page.days == {"2026-12-11": "Bugün", "2026-12-12": "Yarın"}
    clock.forward(days=1)
    assert page.tap("/close", first="2026-12-11").status_code == 400
    assert db.list_closures(RID) == []
    assert "Şu an kapalı" in page.tap("/close", first="2026-12-12").text  # "Yarın" is today now
    assert [c["last_day"] for c in db.list_closures(RID)] == ["2026-12-12"]


def test_old_hours_page_sent_again_changes_only_its_weekday(web):
    page = Page(web, "/panel/hours/4")
    page.tap("/hours/4", open="12:00", close="20:00")
    Page(web, "/panel/hours/5").tap("/hours/5", closed="1")
    page.tap("/hours/4", open="12:00", close="21:00")
    assert db.get_opening_hours(RID) == {4: ("12:00", "21:00"), 5: (None, None)}


@pytest.mark.parametrize("path, data", [
    *[("/min-order", {"amount": v}) for v in ("12.", ",5", "12 50", "+5", "€", "12,5,0", "１５", "∞", "9" * 5000)],
    *[("/hours/2", {"open": v, "close": "22:00"}) for v in ("11.00", "1100", "9:00", "24:00", "11:00:00",
                                                             "11:00 ", "１１:00", "x" * 5000)],
    *[("/close", {"first": "2026-12-20", "last": v}) for v in ("2027-02-29", "20.12.2026", "2027-12-12", "0")],
    ("/close", {}), ("/hours/2", {}), ("/min-order", {})])
def test_garbage_is_refused_and_changes_nothing(web, path, data):
    reply = Page(web).tap(path, **data)
    assert reply.status_code == 400 and "Kaydedilmedi" in reply.text
    assert db.list_closures(RID) == [] and db.get_opening_hours(RID) == {} and restaurant().min_order == 12


@pytest.mark.parametrize("closure", ["", "-1", "abc", "1 OR 1=1", "¹", "9" * 15, "9" * 400])
def test_garbage_closure_removes_nothing(web, closure):
    db.add_closed_days(RID, date(2026, 12, 24), date(2026, 12, 24))
    assert Page(web).tap("/reopen", closure=closure).reply.status_code == 200
    assert len(db.list_closures(RID)) == 1


@pytest.mark.parametrize("path", ["/panel/hours/-1", "/panel/hours/x", "/panel/hours/" + "9" * 30])
def test_garbage_weekday_in_the_address(web, path):
    assert Page(web, path).reply.status_code == 404


# --- midnight and the DST nights -------------------------------------------------------------

@pytest.mark.parametrize("minutes_later", [0, 10, 59])
def test_pause_in_the_night_the_clocks_go_back_can_be_removed(client, clock, minutes_later):
    """02:30 summer time plus one hour is 02:30 winter time."""
    hours("17:00", "05:00")
    clock.set(2026, 10, 25, 0, 30)
    phone = login(client)
    Page(phone).tap("/pause")
    clock.forward(minutes=minutes_later)
    page = Page(phone)
    assert "Sipariş durduruldu" in page.text
    assert len(page.closures) == 1


@pytest.mark.parametrize("start, still, over", [
    ((2026, 10, 25, 0, 30), (2026, 10, 25, 1, 29), (2026, 10, 25, 1, 30)),   # clocks go back
    ((2026, 3, 29, 0, 30), (2026, 3, 29, 1, 29), (2026, 3, 29, 1, 30)),      # clocks go forward
    ((2026, 12, 31, 22, 30), (2026, 12, 31, 23, 29), (2026, 12, 31, 23, 30))])  # New Year
def test_pause_lasts_sixty_real_minutes_for_the_customer(client, fake_claude, clock, start, still, over):
    hours(None, None)
    clock.set(*start)
    Page(login(client)).tap("/pause")
    clock.set(*still)
    assert "keine Bestellungen an" in send(client, "Hallo") and fake_claude.calls == []
    clock.set(*over)
    assert "keine Bestellungen an" not in say(client, fake_claude, "3 Lahmacun", add_items=[{"id": 3, "quantity": 3}])


def test_pause_in_the_night_the_clocks_go_forward_names_the_new_time(client, clock):
    hours("17:00", "05:00")
    clock.set(2026, 3, 29, 0, 30)  # 01:30, clocks jump at 02:00
    page = Page(login(client)).tap("/pause")
    assert "Devam: bugün 03:30" in page.text
    assert [label for _, label in page.closures] == ["Şimdi, 03:30 saatine kadar"]


def test_pause_over_closing_time_opens_with_the_next_shift(client, web, clock):
    clock.set(2026, 12, 11, 21, 30)  # 22:30, closes at 23:00
    page = Page(web).tap("/pause")
    assert "Sipariş durduruldu" in page.text and "Devam: yarın 09:00" in page.text
    clock.set(2026, 12, 11, 22, 10)  # 23:10: closed anyway, the pause still runs
    page = Page(web)
    assert "Şu an kapalı" in page.text and "Açılış: yarın 09:00" in page.text
    assert "geschlossen" in send(client, "Hallo")


def test_removing_a_range_past_midnight_reopens_the_running_night_shift(client, fake_claude, web, clock):
    hours("17:00", "02:00")
    page = Page(web).tap("/close", first="2026-12-11", last="2026-12-11")
    clock.set(*FRIDAY_NIGHT)
    assert "geschlossen" in send(client, "Hallo")
    page = Page(web)
    assert [label for _, label in page.closures] == ["Cuma, 11.12."]
    assert "Kapanış: bugün 02:00" in page.tap("/reopen", closure=page.closures[0][0]).text
    assert "geschlossen" not in say(client, fake_claude, "3 Lahmacun", add_items=[{"id": 3, "quantity": 3}])
    clock.set(2026, 12, 12, 1, 0)  # 02:00, the shift is over
    assert "2026-12-11" not in Page(web).days


def test_closing_tomorrow_during_the_night_shift_keeps_tonight_open(client, fake_claude, web, clock):
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    page = Page(web)
    assert page.days == {"2026-12-11": "Bugün", "2026-12-12": "Yarın"}
    assert "Şu an açık" in page.tap("/close", first="2026-12-12").text
    assert "eingegangen" in place(client, fake_claude)
    clock.set(2026, 12, 12, 17, 0)  # Saturday 18:00
    assert "morgen um 17:00 Uhr" in send(client, "Hallo")


@pytest.mark.parametrize("weekly", [
    {4: ("17:00", "00:00"), 5: ("00:00", "03:00")},                     # one night entered as two days
    {**{d: ("00:00", "00:00") for d in range(6)}, 6: (None, None)},     # all day, but closed on Sundays
], ids=["night_split_at_midnight", "all_day_except_sunday"])
def test_restaurant_that_closes_is_not_called_always_open(web, clock, weekly):
    for weekday, times in weekly.items():
        db.set_opening_hours(RID, weekday, *times)
    clock.set(2026, 12, 11, 18, 0)
    page = Page(web)
    assert "Şu an açık" in page.text
    assert "Her zaman açık" not in page.text


def test_restaurant_in_another_time_zone_has_its_own_today(client, clock):
    db.update_restaurant(RID, timezone="Europe/Istanbul", open_time=None, close_time=None)
    clock.set(2026, 12, 11, 21, 30)  # 22:30 in Berlin, Saturday 00:30 in Istanbul
    page = Page(login(client))
    assert page.days == {"2026-12-12": "Bugün", "2026-12-13": "Yarın"}
    page.tap("/close", first="2026-12-12")
    assert "morgen um 00:00 Uhr" in send(client, "Hallo")


# --- open 24 hours ----------------------------------------------------------------------------

def test_all_day_restaurant_closing_tomorrow_closes_at_midnight(client, fake_claude, web, clock):
    hours(None, None)
    assert "Her zaman açık" in Page(web).text
    page = Page(web).tap("/close", first="2026-12-12")
    assert "Kapanış: yarın 00:00" in page.text
    clock.set(2026, 12, 11, 22, 59)  # 23:59
    to_summary(client, fake_claude)
    clock.set(2026, 12, 11, 23, 0)
    assert "morgen um 00:00 Uhr" in send(client, "ja") and order_count() == 0
    assert "Açılış: yarın 00:00" in Page(web).text


def test_all_day_restaurant_paused_over_midnight(web, clock):
    hours(None, None)
    clock.set(2026, 12, 11, 22, 30)
    assert "Devam: yarın 00:30" in Page(web).tap("/pause").text
    clock.set(2026, 12, 11, 23, 10)
    page = Page(web)
    assert "Devam: bugün 00:30" in page.text and len(page.closures) == 1
    assert page.days["2026-12-12"] == "Bugün"


def test_saving_the_prefilled_hours_of_an_all_day_restaurant_changes_nothing(web):
    hours(None, None)
    page = Page(web, "/panel/hours/4")
    times = dict(re.findall(r'name="(open|close)" value="([\d:]+)"', page.text))
    assert "Her zaman açık" in page.tap("/hours/4", **times).text
    assert " checked" not in Page(web, "/panel/hours/4").text


# --- closures on top of each other -----------------------------------------------------------------

def test_friday_closed_twice_opens_only_after_both_are_undone(client, fake_claude, web):
    """Closed in the weekly hours and as a day: removing one must not promise "open"."""
    Page(web, "/panel/hours/4").tap("/hours/4", closed="1")
    page = Page(web)
    assert "2026-12-11" not in page.days  # nothing left to close today
    page = page.tap("/close", first="2026-12-11", last="2026-12-11")
    page = page.tap("/reopen", closure=page.closures[0][0])
    assert "Şu an kapalı" in page.text and "Açılış: yarın 09:00" in page.text
    assert "morgen um 09:00 Uhr" in send(client, "Hallo")
    Page(web, "/panel/hours/4").tap("/hours/4", open="09:00", close="23:00")
    assert "Şu an açık" in Page(web).text
    assert "geschlossen" not in say(client, fake_claude, "Hallo")


def test_day_inside_a_holiday_stays_closed_until_both_are_removed(client, web):
    Page(web).tap("/close", first="2026-12-11", last="2026-12-13")
    page = Page(web).tap("/close", first="2026-12-11")
    assert len(page.closures) == 2
    holiday = next(i for i, label in page.closures if "–" in label)
    page = page.tap("/reopen", closure=holiday)
    assert "Şu an kapalı" in page.text and "Açılış: yarın 09:00" in page.text
    assert "morgen um 09:00 Uhr" in send(client, "Hallo")
    assert "Şu an açık" in page.tap("/reopen", closure=page.closures[0][0]).text


def test_removing_the_pause_on_a_closed_day_stays_closed(client, web):
    page = Page(web).tap("/pause").tap("/close", first="2026-12-11")
    assert "Şu an kapalı" in page.text and len(page.closures) == 2
    pause_id = next(i for i, label in page.closures if "saatine kadar" in label)
    page = page.tap("/reopen", closure=pause_id)
    assert "Şu an kapalı" in page.text and "Açılış: yarın 09:00" in page.text
    assert "geschlossen" in send(client, "Hallo")


def test_closed_for_a_whole_year_still_names_an_opening(client, web):
    page = Page(web).tap("/close", first="2026-12-11", last="2027-12-11")
    assert "Açılış: 12.12. Pazar 09:00" in page.text
    assert "Sonntag, 12.12., um 09:00 Uhr" in send(client, "Hallo")


# --- what the customer in the middle of an order gets ------------------------------------------------

@pytest.mark.parametrize("utc", [
    (2026, 12, 11, 11, 0), (2026, 12, 11, 23, 30), (2026, 12, 12, 1, 0), (2026, 10, 25, 0, 45),
    (2026, 10, 25, 1, 45), (2026, 3, 29, 0, 59), (2026, 12, 31, 23, 5)])
@pytest.mark.parametrize("change", ["/pause", "/close", "/hours"])
def test_page_quotes_exactly_what_the_customer_receives(client, clock, utc, change):
    db.update_restaurant(RID, owner_lang="de", open_time="17:00", close_time="02:00")
    clock.set(*utc)
    page = Page(login(client))
    if change == "/hours":
        for weekday in range(7):
            page.tap(f"/hours/{weekday}", closed="1")
    elif change == "/close" and page.days:
        page.tap("/close", first=min(page.days))
    else:
        page.tap("/pause")
    quoted = re.search(r'<p class="msg">(.*?)</p>', Page(page.web).text).group(1)
    assert send(client, "Hallo") == quoted


def test_shorter_hours_while_open_close_at_once_and_keep_the_cart(client, fake_claude, web, clock, graph):
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    to_summary(client, fake_claude)
    button = confirm_button(graph)
    page = Page(web, "/panel/hours/4").tap("/hours/4", open="17:00", close="00:00")
    assert "Şu an kapalı" in page.text and "Açılış: bugün 17:00" in page.text
    assert "heute um 17:00 Uhr" in send(client, "Bestellen", reply_id=button)
    assert order_count() == 0 and graph.to(OWNER)[1:] == []
    Page(web, "/panel/hours/4").tap("/hours/4", open="17:00", close="02:00")  # it was a mistake
    assert "eingegangen" in send(client, "Bestellen", reply_id=button)
    assert db.get_order(RID, 1)["total"] == 25.0


def test_longer_friday_hours_saved_after_midnight_count_for_the_running_shift(client, fake_claude, web, clock):
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    Page(web, "/panel/hours/4").tap("/hours/4", open="17:00", close="04:00")
    clock.set(2026, 12, 12, 2, 30)  # 03:30
    assert "Kapanış: bugün 04:00" in Page(web).text
    assert "eingegangen" in place(client, fake_claude)


def test_changing_saturday_after_midnight_does_not_touch_fridays_shift(client, fake_claude, web, clock):
    hours("17:00", "02:00")
    clock.set(*FRIDAY_NIGHT)
    assert "Şu an açık" in Page(web, "/panel/hours/5").tap("/hours/5", closed="1").text
    assert "eingegangen" in place(client, fake_claude)


@pytest.mark.parametrize("tapped", [True, False], ids=["button", "typed_ja"])
def test_minimum_raised_after_the_summary_stops_the_order(client, fake_claude, web, graph, tapped):
    to_summary(client, fake_claude)  # 25.00
    button = confirm_button(graph) if tapped else ""
    Page(web).tap("/min-order", amount="30")
    if not tapped:
        fake_claude.queue(answer="yes")
    reply = send(client, "Bestellen" if tapped else "ja", reply_id=button)
    assert "30,00" in reply and "25,00" in reply and order_count() == 0
    reply = say(client, fake_claude, "noch ein Lahmacun", add_items=[{"id": 3, "quantity": 1}])
    assert "30,50" in reply
    say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == 30.5


def test_minimum_lowered_lets_the_waiting_cart_through(client, fake_claude, web):
    reply = say(client, fake_claude, "ein Lahmacun, Kortumstr. 1, das ist alles", add_items=[{"id": 3, "quantity": 1}],
                address="Kortumstr. 1", wants_checkout=True)
    assert "12,00" in reply
    Page(web).tap("/min-order", amount="5,50")
    assert "Kortumstr. 1" in say(client, fake_claude, "das ist alles", wants_checkout=True)
    assert "eingegangen" in say(client, fake_claude, "ja", answer="yes")
    assert db.get_order(RID, 1)["total"] == 5.5


def test_minimum_raised_after_the_order_leaves_it_alone(client, fake_claude, web):
    place(client, fake_claude)
    Page(web).tap("/min-order", amount="200")
    say(client, fake_claude, "Achtung, Nussallergie!", note=["Nussallergie"])
    order = db.get_order(RID, 1)
    assert order["total"] == 25.0 and order["customer_note"] == "Nussallergie"
    assert "onaylandı" in send(client, "kabul 1 30", sender=OWNER)


# --- one owner, two restaurants -------------------------------------------------------------------

@pytest.fixture
def b():
    return add_restaurant(slug="b", name="Zweitladen", number="+4930123456", phone_number_id=B_PNID)


def test_links_of_two_restaurants_with_one_owner_do_not_replace_each_other(client, b):
    first, second = link(client), link(client, phone_number_id=B_PNID)
    for path, name in ((first, "Lezzet Durağı"), (second, "Zweitladen")):
        phone = app.app.test_client()
        phone.get(path, base_url=BASE)
        assert phone.post(path, base_url=BASE).status_code == 303
        assert name in Page(phone).text


def test_old_tab_of_the_first_restaurant_never_changes_the_second(client, web, b):
    """One phone, one cookie: after logging in to B, the tab of A is stale."""
    tab_a = Page(web)
    login(client, web, phone_number_id=B_PNID)
    assert "Zweitladen" in Page(web).text
    for path, data in (("/pause", {}), ("/close", {"first": "2026-12-11"}), ("/hours/4", {"closed": "1"}),
                       ("/min-order", {"amount": "99"}), ("/logout", {"all": "1"})):
        assert tab_a.tap(path, **data).status_code == 403
    for restaurant_id in (RID, b):
        assert db.list_closures(restaurant_id) == [] and db.get_opening_hours(restaurant_id) == {}
        assert db.get_restaurant(restaurant_id)["min_order"] == 12
    assert "Zweitladen" in Page(web).text


def test_pause_and_logout_everywhere_stay_in_one_restaurant(client, fake_claude, web, b):
    phone_b = login(client, phone_number_id=B_PNID)
    page = Page(phone_b).tap("/pause")
    assert "keine Bestellungen an" in send(client, "Hallo", phone_number_id=B_PNID)
    assert "keine Bestellungen an" not in say(client, fake_claude, "Hallo")
    assert page.tap("/logout", all="1").status_code == 200
    assert Page(phone_b).reply.status_code == 401 and "Lezzet Durağı" in Page(web).text


# --- login and sessions -------------------------------------------------------------------------------

def test_many_phones_redeem_one_link_at_the_same_moment(client):
    path, start, results = link(client), threading.Barrier(8), []

    def tap():
        phone = app.app.test_client()
        phone.get(path, base_url=BASE)
        start.wait()
        results.append((phone.post(path, base_url=BASE).status_code, Page(phone).reply.status_code))

    taps = [threading.Thread(target=tap) for _ in range(8)]
    [t.start() for t in taps]
    [t.join() for t in taps]
    assert sorted(results) == [(303, 200)] + [(410, 401)] * 7


def test_changing_the_owner_number_and_back_does_not_revive_old_sessions(client, web):
    """The phone was lost: the README says changing owner_phone ends all sessions."""
    path = link(client)
    db.update_restaurant(RID, owner_phone="+4915100000000")
    assert Page(web).reply.status_code == 401
    db.update_restaurant(RID, owner_phone=OWNER)  # new SIM card, same number
    assert Page(web).reply.status_code == 401
    assert app.app.test_client().post(path, base_url=BASE).status_code == 410


def test_panel_message_delivered_twice_gives_one_link_that_works(client, graph):
    payload = inbound("panel", sender=OWNER)
    for _ in range(2):
        post_payload(client, payload)
    (answer,) = [message_text(m) for m in graph.to(OWNER)]
    path = re.search(r"/panel/login/\S+", answer).group(0)
    assert app.app.test_client().post(path, base_url=BASE).status_code == 303


def test_link_comes_also_while_closed_paused_and_switched_off(client, clock):
    db.add_pause(RID, timedelta(hours=1))
    db.add_closed_days(RID, date(2026, 12, 11), date(2026, 12, 11))
    db.update_restaurant(RID, active=0)
    page = Page(login(client))
    assert "Bot kapalı" in page.text and len(page.closures) == 2


def test_page_left_open_until_the_session_ends_changes_nothing(web, clock):
    page = Page(web)
    clock.forward(days=30)
    assert page.tap("/min-order", amount="50").status_code == 401 and restaurant().min_order == 12


@pytest.mark.parametrize("cookie", ["x", "%00", "ü", "a" * 4000, "' OR 1=1 --"])
def test_garbage_cookie_is_not_a_session(web, cookie):
    phone = app.app.test_client()
    assert phone.get("/panel/", base_url=BASE, headers={"Cookie": f"panel={cookie}"}).status_code == 401


# --- a restaurant without number or menu -----------------------------------------------------------------

@pytest.mark.parametrize("missing", ["number", "menu"])
def test_restaurant_without_number_or_menu(client, web, missing):
    """No crash, no change; the session works again once it is complete."""
    page, path = Page(web), link(client)
    if missing == "number":
        db.deactivate_sender(RESTAURANT_NUMBER)
    else:
        with db.connect() as conn:
            conn.execute("UPDATE menus SET is_active = 0")
    assert send(client, "panel", sender=OWNER) == ""
    assert Page(web).reply.status_code == 401 and page.tap("/pause").status_code == 401
    phone = app.app.test_client()
    assert phone.post(path, base_url=BASE).status_code in (303, 410) and Page(phone).reply.status_code == 401
    assert db.list_closures(RID) == []
    if missing == "number":
        db.add_sender(RID, RESTAURANT_NUMBER, RESTAURANT_PNID)
    else:
        with db.connect() as conn:
            conn.execute("UPDATE menus SET is_active = 1")
    assert Page(web).reply.status_code == 200


def test_session_survives_moving_to_a_new_bot_number(client, web):
    db.add_sender(RID, "+4930999999", "300003")
    db.deactivate_sender(RESTAURANT_NUMBER)
    Page(web).tap("/pause")
    assert "keine Bestellungen an" in send(client, "Hallo", phone_number_id="300003")
