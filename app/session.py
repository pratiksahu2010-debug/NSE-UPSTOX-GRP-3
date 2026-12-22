"""NSE session clock (timings effective 7 December 2026).

Cash equities trade continuously 09:15-15:30 (the closing auction that follows is
not a tradable 5m candle). Equity derivatives trade 09:15-15:45.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
OPEN = time(9, 15)
CASH_CLOSE = time(15, 30)
FO_CLOSE = time(15, 45)
FIVE = timedelta(minutes=5)


def session_close(instrument_key: str) -> time:
    return FO_CLOSE if instrument_key.startswith("NSE_FO") else CASH_CLOSE


def is_session_bar(instrument_key: str, start: datetime) -> bool:
    local = start.astimezone(IST)
    return (local.weekday() < 5 and not local.minute % 5 and not local.second
            and not local.microsecond and OPEN <= local.time() < session_close(instrument_key))


def at(day: date, value: time) -> datetime:
    return datetime.combine(day, value, tzinfo=IST)


def expected_bars(instrument_key: str, now: datetime, grace_seconds: float = 0) -> int:
    """How many of today's 5m candles should be complete at `now`."""
    local = now.astimezone(IST) - timedelta(seconds=grace_seconds)
    if local.weekday() >= 5:
        return 0
    start = at(local.date(), OPEN)
    end = min(local, at(local.date(), session_close(instrument_key)))
    return max(0, int((end - start) // FIVE))
