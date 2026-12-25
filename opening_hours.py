"""
When a restaurant takes orders: hours per weekday, closed days, short pauses.

Pure date logic, no Flask/HTTP/DB. The rows come from db.py through
tenants.Restaurant; app.py asks is_open() and next_opening().

A shift belongs to the day it STARTS on. With hours 17:00-02:00, Friday's
shift runs until Saturday 02:00, and closing Saturday does not cut it short;
it removes the shift that starts on Saturday. A pause (`starts_at`/`ends_at`)
is different: it stops orders at once, whatever the shift.

All comparisons are made in UTC: Python compares two datetimes of the same
zone by wall clock, which is wrong in the nights the clocks change.
"""

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# Index = date.weekday()
DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SEARCH_DAYS = 400           # how far ahead next_opening() looks
MAX_PAUSE = timedelta(hours=24)

_TIME_RE = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def check_times(open_time: Optional[str], close_time: Optional[str]) -> None:
    """
    ValueError unless both are HH:MM, or both None. Closing at or before
    opening means the next day; equal times are refused as a likely typo,
    except 00:00-00:00 = all day.
    """
    if open_time is None and close_time is None:
        return
    for value in (open_time, close_time):
        if not _TIME_RE.fullmatch(value or ""):
            raise ValueError(f"time must be HH:MM, got {value!r}")
    if open_time == close_time != "00:00":
        raise ValueError("opening and closing time are equal (use 00:00-00:00 for all day)")


def _at(day: date, hhmm: str, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time.fromisoformat(hhmm), tz).astimezone(timezone.utc)


class Schedule:
    """
    `default`:  (open, close) for days without their own row, or None = open all day.
    `weekly`:   {weekday: (open, close)}, (None, None) = closed on that weekday.
    `closures`: rows of the closures table: closed days (first_day..last_day,
                local dates, both included) or a pause (starts_at..ends_at, UTC).
    """

    def __init__(self, tz: ZoneInfo, default=None, weekly=None, closures=()):
        self.tz = tz
        self.default = default
        self.weekly = weekly or {}
        self.closed_days = [(date.fromisoformat(c["first_day"]), date.fromisoformat(c["last_day"]))
                            for c in closures if c["first_day"]]
        self.pauses = [(datetime.fromisoformat(c["starts_at"]), datetime.fromisoformat(c["ends_at"]))
                       for c in closures if c["starts_at"]]

    def _utc(self, now: Optional[datetime]) -> datetime:
        """An aware time as it is, a naive one as restaurant-local, None = now."""
        if now is None:
            return datetime.now(timezone.utc)
        return (now if now.tzinfo else now.replace(tzinfo=self.tz)).astimezone(timezone.utc)

    def hours(self, weekday: int):
        """(open, close) of this weekday, or None if it is closed."""
        times = self.weekly.get(weekday) or self.default or ("00:00", "00:00")
        return None if times[0] is None else times

    def shift(self, day: date):
        """(start, end) in UTC of the shift that starts on this local day, or None."""
        if any(first <= day <= last for first, last in self.closed_days):
            return None
        return self._regular_shift(day)

    def business_day(self, now: datetime) -> date:
        """
        The day the owner calls "today": at 01:00, in the night of Friday's shift,
        still Friday, also when that shift was closed.
        """
        today = now.astimezone(self.tz).date()
        for day in (today, today - timedelta(days=1)):
            shift = self._regular_shift(day)
            if shift and shift[0] <= now < shift[1]:
                return day
        return today

    def regular_end(self, day: date) -> datetime:
        """When this day's shift would end (UTC) if no closed day removed it; its start of day without one."""
        shift = self._regular_shift(day)
        return shift[1] if shift else _at(day, "00:00", self.tz)

    def _regular_shift(self, day: date):
        times = self.hours(day.weekday())
        if times is None:
            return None
        open_time, close_time = times
        # Closing at or before opening means the next day (see check_times).
        end_day = day if close_time > open_time else day + timedelta(days=1)
        return _at(day, open_time, self.tz), _at(end_day, close_time, self.tz)

    def current_shift(self, now: datetime = None):
        """The shift running now (today's, or yesterday's past midnight), ignoring pauses."""
        now = self._utc(now)
        today = now.astimezone(self.tz).date()
        for day in (today, today - timedelta(days=1)):
            shift = self.shift(day)
            if shift and shift[0] <= now < shift[1]:
                return shift
        return None

    def end_of_day(self, now: datetime = None) -> datetime:
        """
        When "sold out today" ends (UTC): with the shift running now, else with
        the one that starts today, else at midnight. Never in the past.
        """
        now = self._utc(now)
        today = now.astimezone(self.tz).date()
        shift = self.current_shift(now) or self.shift(today)
        if shift and shift[1] > now:
            return shift[1]
        return _at(today + timedelta(days=1), "00:00", self.tz)

    def open_until(self, now: datetime = None) -> Optional[datetime]:
        """
        The end (UTC) of the time that is open now, across shifts that follow
        each other without a gap; ignores pauses. None if closed now, or if no
        end is in sight (SEARCH_DAYS).
        """
        now = self._utc(now)
        shift, end = self.current_shift(now), None
        while shift and shift[1] < now + timedelta(days=SEARCH_DAYS):
            end = shift[1]
            shift = self.current_shift(end)
        return None if shift else end

    def is_paused(self, now: datetime = None) -> bool:
        now = self._utc(now)
        return any(start <= now < end for start, end in self.pauses)

    def is_open(self, now: datetime = None) -> bool:
        now = self._utc(now)
        return not self.is_paused(now) and self.current_shift(now) is not None

    def next_opening(self, now: datetime = None) -> Optional[datetime]:
        """
        The first moment from now on when orders are taken, in local time.
        None if there is none within SEARCH_DAYS.
        """
        at = self._utc(now)
        limit = at + timedelta(days=SEARCH_DAYS)
        while at < limit:
            pause_end = max((end for start, end in self.pauses if start <= at < end), default=None)
            if pause_end:
                at = pause_end
            elif self.current_shift(at):
                return at.astimezone(self.tz)
            else:
                at = self._next_start(at, limit)
                if at is None:
                    return None
        return None

    def _next_start(self, at: datetime, limit: datetime) -> Optional[datetime]:
        day = at.astimezone(self.tz).date()
        while day <= limit.date():
            shift = self.shift(day)
            if shift and shift[0] > at:
                return shift[0]
            day += timedelta(days=1)
        return None


# ---------------------------------------------------------------------------
# Wording ("tomorrow at 11:00") for the customer
# ---------------------------------------------------------------------------

_WEEKDAYS = {
    "de": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
    "tr": ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"),
    "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
}
_EN_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_WHEN = {
    "today": {"de": "heute um {t} Uhr", "tr": "bugün {t}", "en": "today at {t}"},
    "tomorrow": {"de": "morgen um {t} Uhr", "tr": "yarın {t}", "en": "tomorrow at {t}"},
    "later": {"de": "am {w}, {d:02d}.{m:02d}., um {t} Uhr", "tr": "{d:02d}.{m:02d}. {w} {t}",
              "en": "on {w}, {d} {month}, at {t}"},
}


def weekday_name(weekday: int, lang: str) -> str:
    return _WEEKDAYS[lang][weekday]


def round_up(at: datetime) -> datetime:
    """The next full minute: a pause ending at 17:12:30 reads 17:13, never too early. In UTC: the clocks may change."""
    late = (at.astimezone(timezone.utc) + timedelta(seconds=59, microseconds=999999)).astimezone(at.tzinfo)
    return late.replace(second=0, microsecond=0)


def when_text(at: datetime, now: datetime, lang: str) -> str:
    """`at` (local time) as seen from `now`."""
    at = round_up(at)
    days = (at.date() - now.astimezone(at.tzinfo).date()).days
    key = {0: "today", 1: "tomorrow"}.get(days, "later")
    return _WHEN[key][lang].format(t=at.strftime("%H:%M"), w=_WEEKDAYS[lang][at.weekday()],
                                   d=at.day, m=at.month, month=_EN_MONTHS[at.month - 1])
