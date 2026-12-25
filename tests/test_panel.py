"""The owner's panel: login link, session, status page and its forms."""

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import app
import db
import opening_hours
import panel
from conftest import CUSTOMER, OWNER, RID, add_restaurant, restaurant, send

BASE = "https://bot.example.com"
BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture(autouse=True)
def base_url(monkeypatch):
    monkeypatch.setattr(app, "PUBLIC_BASE_URL", BASE)


def browser():
    return app.app.test_client()


def get(web, path="/panel/", **kwargs):
    return web.get(path, base_url=BASE, **kwargs)


def link(client, sender=OWNER, **kwargs):
    """The path of the link the owner gets for writing "panel"."""
    return re.search(rf"{BASE}(/panel/login/\S+)", send(client, "panel", sender=sender, **kwargs)).group(1)


@pytest.fixture
def web(client):
    """A phone that is logged in."""
    phone = browser()
    assert phone.post(link(client), base_url=BASE).status_code == 303
    return phone


def post(web, path, key=None, **data):
    if key is None:
        key = re.search(r'name="key" value="(\w+)"', get(web).text).group(1)
    return web.post("/panel" + path, base_url=BASE, data={"key": key, **data})


@pytest.fixture
def at(monkeypatch):
    """Set the time the panel and the bot's texts see."""
    def set_time(*parts):
        moment = datetime(*parts, tzinfo=BERLIN)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)
        for module in (panel, app, opening_hours):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(db, "_now", lambda: moment.astimezone(timezone.utc))
    return set_time


# --- login --------------------------------------------------------------------------

def test_only_the_owner_gets_a_link(client, fake_claude, open_now):
    assert "10 dakika" in send(client, " Panel! ", sender=OWNER)
    fake_claude.queue(off_topic=True)
    assert "/panel/login/" not in send(client, "panel", sender=CUSTOMER)


def test_opening_the_link_does_not_use_it_up_but_the_button_does(client):
    path, phone = link(client), browser()
    for _ in range(3):  # WhatsApp's preview, then the owner
        page = get(phone, path)
        assert page.status_code == 200 and "<button" in page.text and "Set-Cookie" not in page.headers
    login = phone.post(path, base_url=BASE)
    cookie = login.headers["Set-Cookie"]
    assert all(part in cookie for part in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/panel"))
    assert "Lezzet Durağı" in get(phone).text
    other = browser()
    assert other.post(path, base_url=BASE).status_code == 410 and get(other, path).status_code == 410


def test_a_new_link_replaces_the_old_one(client):
    old, new = link(client), link(client)
    assert browser().post(old, base_url=BASE).status_code == 410
    assert browser().post(new, base_url=BASE).status_code == 303


def test_link_and_session_expire(client, web, monkeypatch):
    path = link(client)
    now = db._now()
    monkeypatch.setattr(db, "_now", lambda: now + timedelta(minutes=11))
    assert browser().post(path, base_url=BASE).status_code == 410 and get(web).status_code == 200
    monkeypatch.setattr(db, "_now", lambda: now + timedelta(days=31))
    assert get(web).status_code == 401


def test_new_owner_number_ends_sessions_and_links(client, web):
    path = link(client)
    db.update_restaurant(RID, owner_phone="+4915100000000")
    assert get(web).status_code == 401 and browser().post(path, base_url=BASE).status_code == 410


def test_only_hashes_are_stored(client, web):
    key = link(client).rsplit("/", 1)[1]
    with db.connect() as conn:
        stored = " ".join(str(tuple(r)) for r in conn.execute("SELECT * FROM panel_sessions"))
    assert key not in stored and web.get_cookie("panel", "bot.example.com", "/panel").value not in stored


@pytest.mark.parametrize("url, usable", [
    (BASE, True), ("http://localhost:5000", True), ("http://bot.example.com", False), ("", False), ("https://", False)])
def test_link_needs_a_safe_address(client, monkeypatch, url, usable):
    monkeypatch.setattr(app, "PUBLIC_BASE_URL", url)
    assert ("/panel/login/" in send(client, "panel", sender=OWNER)) == usable


def test_logout_here_and_everywhere(client, web):
    second, third = browser(), browser()
    second.post(link(client), base_url=BASE)
    third.post(link(client), base_url=BASE)
    assert post(web, "/logout").status_code == 200
    assert [get(w).status_code for w in (web, second, third)] == [401, 200, 200]
    post(second, "/logout", all="1")
    assert [get(w).status_code for w in (second, third)] == [401, 401]


# --- protection -----------------------------------------------------------------------

FORMS = ["/pause", "/close", "/reopen", "/hours/0", "/min-order", "/logout"]


@pytest.mark.parametrize("path", FORMS)
def test_forms_need_a_session_and_its_form_key(client, web, path):
    before = (db.list_closures(RID), db.get_opening_hours(RID), restaurant().min_order)
    data = {"first": "2099-01-01", "closed": "1", "amount": "5", "closure": "1"}
    assert post(browser(), path, key="x", **data).status_code == 401
    for key in ("", "x", "ü"):
        assert post(web, path, key=key, **data).status_code == 403
    assert (db.list_closures(RID), db.get_opening_hours(RID), restaurant().min_order) == before
    assert get(web).status_code == 200


@pytest.mark.parametrize("path", FORMS[:3] + ["/min-order"])
def test_changes_are_never_made_by_a_link(web, path):
    assert get(web, "/panel" + path + "?key=x&first=2099-01-01&amount=5").status_code == 303
    assert db.list_closures(RID) == [] and restaurant().min_order == 12


def test_every_page_has_the_protecting_headers(client, web):
    for page in (get(web), get(web, "/panel/hours/0"), get(browser()), get(browser(), "/panel/login/x")):
        assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
        assert page.headers["Cache-Control"] == "no-store" and "<script" not in page.text


def test_page_shows_no_customer_data(client, web):
    db.save_order(RID, phone=CUSTOMER, items=[{"menu_item_id": 7, "name": "Döner", "quantity": 2, "unit_price": 7.5}],
                  delivery_address="Kortumstr. 1", customer_note="", total=15.0, currency="EUR", customer_lang="de")
    assert "Kortumstr" not in get(web).text and CUSTOMER[3:] not in get(web).text


def test_session_changes_only_its_own_restaurant(client, web):
    other = add_restaurant(slug="b", number="+4930123456", owner="+4915199999999", phone_number_id="200002")
    theirs = db.add_pause(other, timedelta(hours=1))
    post(web, "/reopen", closure=str(theirs), restaurant_id=str(other))
    post(web, "/hours/0", closed="1", restaurant_id=str(other))
    post(web, "/min-order", amount="99", restaurant_id=str(other))
    assert [c["id"] for c in db.list_closures(other)] == [theirs]
    assert db.get_opening_hours(other) == {} and db.get_restaurant(other)["min_order"] == 12
    assert db.get_opening_hours(RID) == {0: (None, None)}


def test_restaurant_name_is_escaped(client, web):
    db.update_restaurant(RID, name="<script>x</script>")
    assert "&lt;script&gt;" in get(web).text and "<script" not in get(web).text


# --- the status page ---------------------------------------------------------------------

def test_open(client, at):
    at(2026, 12, 11, 12, 0)
    phone = browser()
    phone.post(link(client), base_url=BASE)
    page = get(phone).text
    assert "Şu an açık" in page and "Kapanış: bugün 23:00" in page and "Müşteri şimdi yazarsa" not in page
    assert "Cuma, 11.12." in page and "Cumartesi, 12.12." in page
    post(phone, "/pause")
    page = get(phone, "/panel/?done=paused").text
    assert "Sipariş durduruldu" in page and "Devam: bugün 13:00" in page and "1 saat sipariş alınmayacak" in page
    assert "Şu anda sipariş alamıyoruz" in page and "Şimdi, 13:00 saatine kadar" in page
    post(phone, "/pause")  # again: still one pause to remove
    (row,) = db.list_closures(RID)
    post(phone, "/reopen", closure=str(row["id"]))
    assert "Şu an açık" in get(phone).text


def test_after_midnight_today_is_the_running_shift(client, at):
    db.update_restaurant(RID, open_time="17:00", close_time="02:00")
    at(2026, 12, 12, 1, 0)  # Saturday, Friday's shift is running
    phone = browser()
    phone.post(link(client), base_url=BASE)
    page = get(phone).text
    assert "Cuma, 11.12." in page and "Cumartesi, 12.12." in page and "Pazar, 13.12." not in page
    post(phone, "/close", first="2026-12-11")
    page = get(phone).text
    assert "Şu an kapalı" in page and "Açılış: bugün 17:00" in page
    assert page.count("Cuma, 11.12.") == 2  # still listed (text and button label), so it can be undone


def test_after_closing_only_tomorrow_can_be_closed(client, at):
    at(2026, 12, 11, 23, 30)
    phone = browser()
    phone.post(link(client), base_url=BASE)
    page = get(phone).text
    assert "disabled>1 saat" in page and "disabled>Bugün" in page and "wide\">Yarın" in page


def test_closing_today_keeps_the_buttons_in_place_and_names_the_day(client, at):
    at(2026, 12, 11, 12, 0)
    phone = browser()
    phone.post(link(client), base_url=BASE)
    reply = post(phone, "/close", first="2026-12-11")
    page = get(phone, reply.headers["Location"]).text
    assert "Kapatıldı: Cuma, 11.12.<" in page and "disabled>Bugün<small>Kapalı" in page and "wide\">Yarın" in page


def test_pause_does_not_shorten_a_longer_one(web):
    db.add_pause(RID, timedelta(hours=5))
    before = db.list_closures(RID)[0]["ends_at"]
    post(web, "/pause")
    assert [c["ends_at"] for c in db.list_closures(RID)] == [before]


def test_used_link_leads_a_logged_in_phone_to_the_panel(client):
    path, phone = link(client), browser()
    assert "Lezzet Durağı" in get(phone, path).text
    phone.post(path, base_url=BASE)
    for reply in (get(phone, path), phone.post(path, base_url=BASE)):
        assert reply.status_code == 303 and reply.headers["Location"].endswith("/panel/")


def test_page_from_before_the_last_login_explains_itself(client, web):
    reply = post(web, "/pause", key="old")
    assert reply.status_code == 403 and 'href="/panel/"' in reply.text


def test_end_across_shifts_without_a_gap(client, web, at):
    db.set_opening_hours(RID, 4, "17:00", "00:00")
    db.set_opening_hours(RID, 5, "00:00", "03:00")
    at(2026, 12, 11, 18, 0)
    phone = browser()
    phone.post(link(client), base_url=BASE)
    assert "Kapanış: yarın 03:00" in get(phone).text
    for day in range(7):
        db.set_opening_hours(RID, day, "00:00", "00:00")
    assert "Her zaman açık" in get(phone).text


def test_close_a_range_and_tap_twice(web):
    first, last = date.today() + timedelta(days=3), date.today() + timedelta(days=5)
    for _ in range(2):
        assert post(web, "/close", first=first.isoformat(), last=last.isoformat()).status_code == 303
    (row,) = db.list_closures(RID)
    assert (row["first_day"], row["last_day"]) == (first.isoformat(), last.isoformat())


@pytest.mark.parametrize("first, last", [
    ("2020-01-01", ""), ("2099-01-01", ""), ("", ""), ("morgen", ""), ("2026-13-45", ""), ("٢٠٢٦-١٢-٣١", ""),
    ((date.today() + timedelta(days=5)).isoformat(), (date.today() + timedelta(days=4)).isoformat())])
def test_impossible_days_are_refused(web, first, last):
    reply = post(web, "/close", first=first, last=last)
    assert reply.status_code == 400 and "Kaydedilmedi" in reply.text and db.list_closures(RID) == []


def test_weekly_hours(web):
    page = get(web, "/panel/hours/4").text
    assert "Cuma" in page and 'value="09:00"' in page
    assert post(web, "/hours/4", open="17:00", close="02:00").status_code == 303
    assert "17:00 – 02:00" in get(web).text
    post(web, "/hours/4", closed="1", open="", close="")
    assert db.get_opening_hours(RID) == {4: (None, None)}
    page = get(web, "/panel/hours/4").text
    assert "şu anda kapalı" in page and 'name="closed"' not in page  # entering hours opens it again
    post(web, "/hours/4", open="12:00", close="21:00")
    assert db.get_opening_hours(RID) == {4: ("12:00", "21:00")}


@pytest.mark.parametrize("times", [("", ""), ("11:00", ""), ("11:00", "11:00"), ("25:00", "10:00"), ("<b>", "10:00")])
def test_wrong_hours_are_refused_and_kept_in_the_form(web, times):
    reply = post(web, "/hours/4", open=times[0], close=times[1])
    assert reply.status_code == 400 and "Kaydedilmedi" in reply.text and "<b>\"" not in reply.text
    assert db.get_opening_hours(RID) == {}


def test_unknown_weekday(web):
    assert get(web, "/panel/hours/7").status_code == 404 and post(web, "/hours/7", closed="1").status_code == 404


@pytest.mark.parametrize("value, stored", [("15", 15), ("12,50", 12.5), (" 12.5 € ", 12.5), ("0", 0), ("200", 200)])
def test_minimum_order(web, value, stored):
    assert post(web, "/min-order", amount=value).status_code == 303
    assert restaurant().min_order == stored


@pytest.mark.parametrize("value", ["", "-1", "1500", "200,01", "1.500,00", "abc", "nan", "1e2", "١٢"])
def test_wrong_minimum_order(web, value):
    assert post(web, "/min-order", amount=value).status_code == 400 and restaurant().min_order == 12


def test_all_weekdays_closed_and_switched_off(web):
    for day in range(7):
        db.set_opening_hours(RID, day)
    assert "Açılacağı bir gün yok" in get(web).text
    db.update_restaurant(RID, active=0)
    assert "Bot kapalı" in get(web).text


@pytest.mark.parametrize("lang, word", [("de", "Wochenzeiten"), ("en", "Weekly hours")])
def test_owner_language(client, web, lang, word):
    db.update_restaurant(RID, owner_lang=lang)
    assert word in get(web).text


def test_texts_exist_in_all_languages():
    assert all(set(texts) == {"tr", "de", "en"} for texts in panel.TEXTS.values())
    assert all("done_" + what in panel.TEXTS for what in panel.DONE)
