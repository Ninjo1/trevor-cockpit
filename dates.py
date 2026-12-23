"""Pacific calendar-day math for due dates, waiting age, and overdue counts.

America/Vancouver is the board's home calendar. Date-only values stay on
that calendar date. Timestamps convert into Pacific time before the day is
taken. UTC midnight is never assumed.
"""
import datetime as dt
import re
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Vancouver")
PACIFIC_KEY = "America/Vancouver"
DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


def pacific_now(now=None):
    """Aware datetime in America/Vancouver."""
    if now is None:
        return dt.datetime.now(PACIFIC)
    if getattr(now, "tzinfo", None) is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(PACIFIC)


def pacific_today(now=None):
    """Current calendar date in America/Vancouver."""
    return pacific_now(now).date()


def parse_moment(value, naive_zone=PACIFIC):
    """Parse an ISO-8601 timestamp. Naive values use naive_zone. Else None."""
    if isinstance(value, dt.datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            moment = dt.datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=naive_zone)
    return moment


def calendar_day(value, zone=PACIFIC):
    """Return the calendar date for a date-only string or ISO timestamp.

    YYYY-MM-DD is that date on `zone`'s calendar, not a UTC midnight instant.
    Timestamps convert into `zone` first. Missing or invalid values return None.
    """
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=zone)
        return moment.astimezone(zone).date()
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if DATE_ONLY.fullmatch(text):
        try:
            return dt.date.fromisoformat(text)
        except ValueError:
            return None
    moment = parse_moment(text, naive_zone=zone)
    if moment is None:
        return None
    return moment.astimezone(zone).date()


def day_delta(later, earlier):
    """Whole calendar days from earlier to later, or None if either is missing."""
    if later is None or earlier is None:
        return None
    return (later - earlier).days


def waiting_days(since, today):
    """Days waiting from the sent date to today. None when since is unusable."""
    start = calendar_day(since)
    if start is None or today is None:
        return None
    return (today - start).days


def overdue_days(due, today):
    """Days past due. Negative means still upcoming. None when due is unusable."""
    day = calendar_day(due)
    if day is None or today is None:
        return None
    return (today - day).days


def due_is_valid(value):
    """True when value is empty or a parseable date-only or ISO-8601 stamp."""
    if value in (None, ""):
        return True
    return calendar_day(value) is not None
