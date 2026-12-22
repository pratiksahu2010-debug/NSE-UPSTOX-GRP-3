"""Engine 3A - Opening Range Breakout: acceptance outside the opening range."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from statistics import median

from app.engines.common import Signal, room_in_r, scale, targets
from app.engines.series import Series
from app.session import FIVE


@dataclass(frozen=True)
class OrbParams:
    range_minutes: int = 15
    cutoff: time = time(11, 0)          # latest confirmation-candle close
    buffer_atr: float = 0.10
    min_rvol: float = 1.3
    min_close_location: float = 0.65
    max_extension_atr: float = 1.0
    width_ratio: tuple[float, float] = (0.4, 2.5)  # vs median prior opening range
    min_room_r: float = 1.0


def _opening(s: Series, start: int, count: int):
    """(high, low) when the day's opening window is complete, else None."""
    rows = s.bars[start:start + count]
    if len(rows) < count:
        return None
    first = s.local[start]
    if first.time() != time(9, 15) or s.day[start + count - 1] != s.day[start]:
        return None
    if rows[-1].start - rows[0].start != FIVE * (count - 1):
        return None
    return max(b.high for b in rows), min(b.low for b in rows)


def evaluate(s: Series, i: int, symbol: str, p: OrbParams = OrbParams()) -> list[Signal]:
    count = p.range_minutes // 5
    start = s.day_start[i]
    if i < start + count:
        return []
    close_at = (s.local[i] + FIVE).time()
    if close_at > p.cutoff:
        return []
    opening = _opening(s, start, count)
    if opening is None:
        return []
    high, low = opening
    bar, atr, rvol = s.bars[i], s.atr[i], s.rvol[i]
    if atr <= 0 or rvol is None:
        return []

    # Width against the same window of recent sessions.
    prior, j = [], start
    while j > 0 and len(prior) < 10:
        j = s.day_start[j - 1]
        rng = _opening(s, j, count)
        if rng:
            prior.append(rng[0] - rng[1])
    if len(prior) < 5 or median(prior) <= 0:
        return []
    width = high - low
    ratio = width / median(prior)
    if not p.width_ratio[0] <= ratio <= p.width_ratio[1]:
        return []

    buffer = max(p.buffer_atr * atr, bar.close * 0.0003)
    out = []
    for direction, sign, level in (("LONG", 1, high), ("SHORT", -1, low)):
        trigger = level + sign * buffer
        previous = s.bars[i - 1].close
        # Fresh acceptance: this close is beyond the buffer, the last one was not.
        if not (sign * (bar.close - trigger) > 0 and sign * (previous - trigger) <= 0):
            continue
        location = s.close_location(i) if sign == 1 else 1 - s.close_location(i)
        extension = sign * (bar.close - level) / atr
        if (sign * (bar.close - s.vwap[i]) <= 0 or rvol < p.min_rvol
                or location < p.min_close_location or extension > p.max_extension_atr):
            continue
        # Stop model: inside the range, between 0.5 and 1.0 ATR beyond the broken edge.
        stop = level - sign * max(0.5 * atr, min(width / 2, atr))
        risk = sign * (bar.close - stop)
        levels = s.levels(i)
        room, next_level = room_in_r(bar.close, risk, sign, levels)
        if risk <= 0 or room < p.min_room_r:
            continue

        di = s.pdi[i] - s.mdi[i] if sign == 1 else s.mdi[i] - s.pdi[i]
        vwap_slope = sign * (s.vwap[i] - s.vwap[i - 1]) >= 0
        ema_ok = sign * (s.ema9[i] - s.ema21[i]) > 0
        rising = s.adx[i] > s.adx[i - 1]
        score = (
            15 + scale(location, p.min_close_location, 0.95, 8) + scale(1 - extension, 0, 0.7, 7)
            + (7 if di > 0 else 0) + (4 if rising else 0) + (4 if ema_ok else 0)   # trend 15
            + scale(rvol, 1.0, 2.5, 15)                                            # participation
            + (6 if 0.6 <= ratio <= 1.6 else 3) + (4 if vwap_slope else 0)         # regime 10
            + scale(min(room, 3), 1, 3, 15)                                        # location
            + (15 if close_at <= time(10, 15) else 10)                             # timing
        )
        t1, t2, t3 = targets(bar.close, risk, sign, room, next_level)
        out.append(Signal(
            symbol, "ORB", direction, min(score, 100), bar.start, bar.close, stop, t1, t2, t3,
            event="Opening range breakout", event_key=f"ORB:{s.day[i]}:{direction}",
            event_time=bar.start,
            invalidation=f"5m close back inside the opening range ({'below' if sign == 1 else 'above'} {level:.2f})",
            adx=s.adx[i], rvol=rvol, vwap=s.vwap[i],
            reasons=[
                f"Close {bar.close:.2f} accepted {'above OR high' if sign == 1 else 'below OR low'} {level:.2f}",
                f"OR {low:.2f}-{high:.2f} ({ratio:.1f}x usual width)",
                f"{'Above' if sign == 1 else 'Below'} VWAP {s.vwap[i]:.2f}",
                f"RVOL {rvol:.2f} (same time of day)",
                f"DI {'confirms' if di > 0 else 'not yet confirming'}, ADX {s.adx[i]:.0f}{' rising' if rising else ''}",
            ],
        ))
    return out
