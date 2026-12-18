"""Shared IST (India Standard Time) helpers.

IST has no daylight-saving changes, so a fixed +05:30 offset is exact
and needs no tzdata lookup - that's what the rest of the app needs
timezone-aware datetimes for: displaying times the way an operator in
India reads them, and deciding which calendar day a transaction falls
on. Everything is stored in the database as UTC (db.get_connection
pins the session to UTC); conversion to IST happens only here, at the
point of display or day-bucketing.
"""

from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

DATE_FMT = "%Y-%m-%d %H:%M:%S"


def to_ist_str(dt, fmt=DATE_FMT):
    """Format a tz-aware UTC datetime as its IST wall-clock string."""
    return dt.astimezone(IST).strftime(fmt)


def today_ist():
    """Today's calendar date, as seen in IST right now."""
    return datetime.now(timezone.utc).astimezone(IST).date()
