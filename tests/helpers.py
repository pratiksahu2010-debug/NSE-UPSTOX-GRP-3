from datetime import date, datetime, timedelta

from app.session import IST
from app.upstox_feed import Candle

KEY = "NSE_EQ|TEST"


def sessions(n: int, end: date = date(2026, 12, 21)) -> list[date]:
    days, d = [], end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return days[::-1]


def bar(day: date, index: int, o, h, low, c, v=1000, key=KEY) -> Candle:
    start = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST) + timedelta(minutes=5 * index)
    return Candle(key, start, o, h, low, c, v)


def quiet_day(day: date, key=KEY) -> list[Candle]:
    """A flat 100-102 range day of 75 bars."""
    out = []
    for i in range(75):
        base = 101 + (0.6 if i % 4 < 2 else -0.6)
        out.append(bar(day, i, base, base + 0.4, base - 0.4, base, key=key))
    return out


def history(n=12, key=KEY) -> list[Candle]:
    return [b for d in sessions(n, date(2026, 12, 18)) for b in quiet_day(d, key)]


TODAY = date(2026, 12, 21)


def orb_day(volume=3000) -> list[Candle]:
    return [
        bar(TODAY, 0, 101.0, 101.8, 100.6, 101.4),
        bar(TODAY, 1, 101.4, 101.9, 100.8, 101.2),
        bar(TODAY, 2, 101.2, 101.7, 100.7, 101.5),
        bar(TODAY, 3, 101.5, 102.4, 101.4, 102.35, volume),
    ]


def orb_confirmed_day(volume=3000):
    return orb_day(volume) + [bar(TODAY, 4, 102.35, 102.75, 102.20, 102.60, 2600)]


def sweep_day(reclaim_close=101.6, volume=2500) -> list[Candle]:
    """Previous day high is 102.0: poke above it, close back, then break down."""
    return [
        bar(TODAY, 0, 101.2, 101.6, 100.9, 101.3),
        bar(TODAY, 1, 101.3, 101.7, 101.0, 101.4),
        bar(TODAY, 2, 101.4, 101.8, 101.1, 101.5),
        bar(TODAY, 3, 101.5, 101.9, 101.2, 101.7),
        bar(TODAY, 4, 101.7, 102.6, 101.45, reclaim_close, volume),
        bar(TODAY, 5, 101.6, 101.65, 101.0, 101.1, 1500),
    ]


def wide_history(n=12) -> list[Candle]:
    """Same resistance at 102, but support far below so shorts have room."""
    out = []
    for d in sessions(n, date(2026, 12, 18)):
        rows = quiet_day(d)
        rows[0] = bar(d, 0, 101.0, 101.4, 95.0, 101.0)
        out += rows
    return out
