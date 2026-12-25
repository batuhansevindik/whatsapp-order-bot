"""Hours per weekday, closed days and pauses (opening_hours.py), and what the customer reads."""

import sqlite3
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import admin
import app
import db
from conftest import CUSTOMER, RID, restaurant, send
from opening_hours import Schedule, when_text

BERLIN = ZoneInfo("Europe/Berlin")
NIGHT = ("17:00", "02:00")


def days(first, last=None):
    return {"first_day": first, "last_day": last or first, "starts_at": None, "ends_at": None}


def pause(start, end):
    return {"first_day": None, "last_day": None, "starts_at": start, "ends_at": end}


def local(*args):
    return datetime(*args, tzinfo=BERLIN)


# 2026-12-11 is a Friday.

def test_closed_day_removes_the_shift_that_starts_on_it():
    s = Schedule(BERLIN, NIGHT, closures=[days("2026-12-12")])
    assert s.is_open(datetime(2026, 12, 12, 1, 30))       # Friday's shift still runs
    assert not s.is_open(datetime(2026, 12, 12, 18, 0))
    assert not s.is_open(datetime(2026, 12, 13, 1, 30))   # Saturday's shift never started
    assert s.is_open(datetime(2026, 12, 13, 18, 0))


def test_weekday_hours_override_the_general_ones():
    s = Schedule(BERLIN, ("11:00", "22:00"), {0: (None, None), 4: ("11:00", "02:00")})
    assert not s.is_open(datetime(2026, 12, 14, 12, 0))   # Monday
    assert s.is_open(datetime(2026, 12, 12, 1, 0))        # Friday's shift after midnight
    assert not s.is_open(datetime(2026, 12, 13, 1, 0))    # Saturday closes at 22:00
    assert s.next_opening(datetime(2026, 12, 13, 23, 0)) == local(2026, 12, 15, 11, 0)


def test_pause_stops_a_running_shift_at_once():
    s = Schedule(BERLIN, ("11:00", "22:00"), closures=[pause("2026-12-11T17:00:00+00:00",
                                                            "2026-12-11T18:00:00+00:00")])
    assert s.is_open(datetime(2026, 12, 11, 17, 59))
    assert not s.is_open(datetime(2026, 12, 11, 18, 30))
    assert s.next_opening(datetime(2026, 12, 11, 18, 30)) == local(2026, 12, 11, 19, 0)
    assert s.is_open(datetime(2026, 12, 11, 19, 0))


def test_pause_longer_than_the_shift_opens_the_next_day():
    s = Schedule(BERLIN, ("11:00", "22:00"), closures=[pause("2026-12-11T20:30:00+00:00",
                                                            "2026-12-11T21:30:00+00:00")])
    assert s.next_opening(datetime(2026, 12, 11, 21, 45)) == local(2026, 12, 12, 11, 0)


def test_overlapping_pauses_and_holidays():
    s = Schedule(BERLIN, ("11:00", "22:00"), closures=[
        pause("2026-12-11T12:00:00+00:00", "2026-12-11T13:00:00+00:00"),
        pause("2026-12-11T12:30:00+00:00", "2026-12-11T14:00:00+00:00"),
        days("2026-12-12", "2026-12-14"), days("2026-12-14", "2026-12-20")])
    assert s.next_opening(datetime(2026, 12, 11, 13, 45)) == local(2026, 12, 11, 15, 0)
    assert s.next_opening(datetime(2026, 12, 11, 23, 0)) == local(2026, 12, 21, 11, 0)


def test_no_hours_means_open_all_day_but_closed_days_count():
    s = Schedule(BERLIN, closures=[days("2026-12-12")])
    assert s.is_open(datetime(2026, 12, 11, 3, 0)) and s.is_open(datetime(2026, 12, 11, 23, 59))
    assert not s.is_open(datetime(2026, 12, 12, 0, 0))
    assert s.next_opening(datetime(2026, 12, 12, 5, 0)) == local(2026, 12, 13, 0, 0)


def test_closed_on_every_weekday_has_no_next_opening():
    s = Schedule(BERLIN, NIGHT, {d: (None, None) for d in range(7)})
    assert not s.is_open(datetime(2026, 12, 11, 18, 0))
    assert s.next_opening(datetime(2026, 12, 11, 18, 0)) is None


def test_nights_when_the_clocks_change():
    s = Schedule(BERLIN, ("17:00", "03:00"))
    # 2026-10-25: 03:00 CEST becomes 02:00 CET, so 02:30 exists twice; both are before closing.
    assert s.is_open(datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc))
    assert s.is_open(datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc))
    assert not s.is_open(datetime(2026, 10, 25, 2, 0, tzinfo=timezone.utc))
    # 2026-03-29: 02:00 CET becomes 03:00 CEST.
    assert s.is_open(datetime(2026, 3, 29, 0, 59, tzinfo=timezone.utc))
    assert not s.is_open(datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc))


def test_wording():
    now = local(2026, 12, 11, 18, 0)
    assert when_text(local(2026, 12, 11, 19, 12, 30), now, "de") == "heute um 19:13 Uhr"
    assert when_text(local(2026, 12, 12, 11, 0), now, "tr") == "yarın 11:00"
    assert when_text(local(2026, 12, 14, 11, 0), now, "de") == "am Montag, 14.12., um 11:00 Uhr"
    assert when_text(local(2026, 12, 14, 11, 0), now, "tr") == "14.12. Pazartesi 11:00"
    assert when_text(local(2027, 1, 2, 11, 0), now, "en") == "on Saturday, 2 Jan, at 11:00"


# --- stored, and seen by the customer ---------------------------------------------

def always_open():
    db.update_restaurant(RID, open_time=None, close_time=None)


def test_paused_restaurant_says_when_it_opens_and_never_calls_claude(client, fake_claude):
    always_open()
    closure = db.add_pause(RID, timedelta(minutes=60))
    reply = send(client, "Hallo, zwei Döner bitte")
    assert "keine Bestellungen an" in reply and "geschlossen" not in reply and fake_claude.calls == []
    db.remove_closure(RID, closure)
    fake_claude.queue(add_items=[{"id": 3, "quantity": 3}])
    assert "keine Bestellungen an" not in send(client, "drei Lahmacun")


def test_cancel_works_while_closed(client, fake_claude):
    always_open()
    order_no = db.save_order(RID, CUSTOMER, [{"menu_item_id": 7, "name": "Döner", "quantity": 2,
                                              "unit_price": 7.5}], "Hauptstr. 1", "", 15.0, "EUR", "de")
    db.add_pause(RID, timedelta(minutes=60))
    assert "storniert" in send(client, "stornieren")
    assert db.get_order(RID, order_no)["status"] == db.ORDER_CANCELLED


def test_closed_for_good_names_no_date(client, fake_claude):
    for weekday in range(7):
        db.set_opening_hours(RID, weekday)
    assert send(client, "Hallo") == "Wir haben derzeit geschlossen."


def test_bad_rows_are_refused():
    with pytest.raises(ValueError):
        db.add_closed_days(RID, date(2026, 12, 12), date(2026, 12, 11))
    for minutes in (0, -5, 24 * 60 + 1):
        with pytest.raises(ValueError):
            db.add_pause(RID, timedelta(minutes=minutes))
    for times in (("11:00", None), ("9:00", "17:00"), ("11:00", "24:00"), ("11:00\n", "17:00"),
                  ("1١:00", "17:00"), ("11:00", "11:00")):
        with pytest.raises(ValueError):
            db.set_opening_hours(RID, 0, *times)
        with pytest.raises(ValueError):
            db.update_restaurant(RID, open_time=times[0], close_time=times[1])
    with pytest.raises(ValueError):
        db.add_closed_days(RID, datetime(2026, 12, 12), datetime(2026, 12, 12))
    with pytest.raises(sqlite3.IntegrityError):
        db.set_opening_hours(RID, 7, "11:00", "12:00")


@pytest.mark.parametrize("row", [
    ("2026-12-31", None, None, None), ("2026-12-31T00:00:00", "2026-12-31T00:00:00", None, None),
    ("2026-02-31", "2026-02-31", None, None), (None, None, "2026-12-31T10:00:00+00:00", None),
    (None, None, None, None)])
def test_database_refuses_unreadable_closures(row):
    """One row the schedule cannot read would stop the whole restaurant."""
    with pytest.raises(sqlite3.IntegrityError), db.connect() as conn:
        conn.execute("INSERT INTO closures (restaurant_id, first_day, last_day, starts_at, ends_at, "
                     "created_at) VALUES (1, ?, ?, ?, ?, '')", row)


def test_admin_commands(capsys):
    admin.main(["set-hours", "--slug", "test", "mon=closed", "fri=11:00-02:00"])
    assert db.get_opening_hours(RID) == {0: (None, None), 4: ("11:00", "02:00")}
    admin.main(["set-hours", "--slug", "test", "mon=default"])
    assert db.get_opening_hours(RID) == {4: ("11:00", "02:00")}

    tomorrow = datetime.now(BERLIN).date() + timedelta(days=1)
    admin.main(["close", "--slug", "test", "--from", tomorrow.isoformat()])
    admin.main(["close", "--slug", "test", "--minutes", "45"])
    db.add_closed_days(RID, date(2020, 1, 1), date(2020, 1, 1))
    capsys.readouterr()
    admin.main(["closures", "--slug", "test"])
    out = capsys.readouterr().out
    assert tomorrow.isoformat() in out and "paused until" in out and "2020" not in out
    for closure in db.list_closures(RID):
        admin.main(["reopen", "--slug", "test", "--id", str(closure["id"])])
    assert db.list_closures(RID) == []


@pytest.mark.parametrize("argv", [
    ["close"], ["close", "--minutes", "10", "--from", "2099-01-01"], ["close", "--to", "2099-01-01"],
    ["close", "--from", "2020-01-01"], ["close", "--from", "31.12.2099"], ["close", "--minutes", "0"],
    ["close", "--minutes", "999999999999999"],
    ["close", "--from", "2099-01-02", "--to", "2099-01-01"],
    ["set-hours", "tue=11:00-22:00", "mon=25:00-26:00"], ["set-hours", "montag=closed"],
    ["reopen", "--id", "99"]])
def test_admin_refuses_bad_input(argv):
    with pytest.raises(SystemExit):
        admin.main([argv[0], "--slug", "test", *argv[1:]])
    assert db.list_closures(RID) == [] and db.get_opening_hours(RID) == {}


def test_existing_database_gets_the_new_tables(tmp_path):
    with db.connect() as conn:
        conn.execute("DROP TABLE opening_hours")
        conn.execute("DROP TABLE closures")
        conn.execute("PRAGMA user_version = 4")
    db.init_db()
    assert restaurant().schedule.is_open(datetime(2026, 12, 11, 12, 0))
    assert not app.is_within_working_hours(restaurant(), datetime(2026, 12, 11, 23, 30))
