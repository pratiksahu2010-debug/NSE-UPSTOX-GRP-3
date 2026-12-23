"""Engine 3A - Opening Range Breakout with causal breakout acceptance.

The engine deliberately waits for a second closed candle after the initial
range break. A setup is reconstructed from candles on every evaluation, so
confirmation survives process restarts and behaves identically in replay.
"""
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
    cutoff: time = time(11, 0)
    buffer_atr: float = 0.12
    min_rvol: float = 1.5
    min_close_location: float = 0.75
    min_body_ratio: float = 0.55
    max_extension_atr: float = 0.80
    width_ratio: tuple[float, float] = (0.6, 1.8)
    min_range_atr: float = 0.5
    max_range_atr: float = 1.5
    max_confirm_bars: int = 3
    max_retest_depth_atr: float = 0.20
    min_adx: float = 14.0
    min_di_gap: float = 0.0
    min_room_r: float = 1.5


def _opening(s: Series, start: int, count: int):
    """Return the completed opening range, otherwise None."""
    rows = s.bars[start:start + count]
    if len(rows) < count:
        return None
    if s.local[start].time() != time(9, 15) or s.day[start + count - 1] != s.day[start]:
        return None
    if rows[-1].start - rows[0].start != FIVE * (count - 1):
        return None
    return max(b.high for b in rows), min(b.low for b in rows)


def _body_ratio(bar) -> float:
    span = bar.high - bar.low
    return abs(bar.close - bar.open) / span if span > 0 else 0.0


def _directional_location(s: Series, i: int, sign: int) -> float:
    location = s.close_location(i)
    return location if sign == 1 else 1.0 - location


def _acceptance(s: Series, breakout: int, confirm: int, level: float,
                trigger: float, sign: int, atr: float, p: OrbParams) -> tuple[bool, str]:
    """A second close must hold outside the range without a material reclaim."""
    bars = s.bars
    current = bars[confirm]
    if sign * (current.close - trigger) <= 0:
        return False, ""
    if sign * (current.close - current.open) <= 0:
        return False, ""
    # Any close back through the range after the initial break invalidates it.
    if any(sign * (bars[k].close - level) <= 0 for k in range(breakout + 1, confirm)):
        return False, ""
    adverse = (level - current.low) if sign == 1 else (current.high - level)
    if adverse > p.max_retest_depth_atr * atr:
        return False, ""
    touched = (current.low <= level + 1.5 * (trigger - level) if sign == 1
               else current.high >= level - 1.5 * (level - trigger))
    return True, "retest hold" if touched else "continuation hold"


def evaluate(s: Series, i: int, symbol: str, p: OrbParams = OrbParams()) -> list[Signal]:
    count = p.range_minutes // 5
    start = s.day_start[i]
    if i < start + count + 1:
        return []
    close_at = (s.local[i] + FIVE).time()
    if close_at > p.cutoff:
        return []

    opening = _opening(s, start, count)
    if opening is None:
        return []
    high, low = opening
    width = high - low
    atr = s.atr[i]
    if atr <= 0 or width <= 0:
        return []
    range_atr = width / atr
    if not p.min_range_atr <= range_atr <= p.max_range_atr:
        return []

    prior, j = [], start
    while j > 0 and len(prior) < 10:
        j = s.day_start[j - 1]
        rng = _opening(s, j, count)
        if rng:
            prior.append(rng[0] - rng[1])
    if len(prior) < 5:
        return []
    ratio = width / median(prior)
    if not p.width_ratio[0] <= ratio <= p.width_ratio[1]:
        return []

    bar = s.bars[i]
    out: list[Signal] = []
    first = max(start + count, i - p.max_confirm_bars)
    # Search only earlier candles for the initial break; current candle is the
    # first confirmation candle. Earlier accepted confirmations suppress repeats.
    for direction, sign, level in (("LONG", 1, high), ("SHORT", -1, low)):
        trigger_buffer = max(p.buffer_atr * atr, bar.close * 0.0003)
        trigger = level + sign * trigger_buffer
        candidate = None
        for breakout in range(first, i):
            b = s.bars[breakout]
            prior_close = s.bars[breakout - 1].close
            if not (sign * (b.close - trigger) > 0 and sign * (prior_close - trigger) <= 0):
                continue
            rvol = s.rvol[breakout]
            if rvol is None or rvol < p.min_rvol:
                continue
            location = _directional_location(s, breakout, sign)
            if location < p.min_close_location or _body_ratio(b) < p.min_body_ratio:
                continue
            extension = sign * (b.close - level) / s.atr[breakout]
            if s.atr[breakout] <= 0 or extension > p.max_extension_atr:
                continue
            if candidate is None or breakout > candidate[0]:
                candidate = (breakout, rvol, location, extension)
        if candidate is None:
            continue

        breakout, rvol, location, extension = candidate
        accepted, acceptance_type = _acceptance(
            s, breakout, i, level, trigger, sign, atr, p
        )
        if not accepted:
            continue
        # Do not emit a delayed duplicate if an earlier candle already accepted.
        if any(_acceptance(s, breakout, k, level, trigger, sign, s.atr[k], p)[0]
               for k in range(breakout + 1, i)):
            continue

        vwap_ok = sign * (bar.close - s.vwap[i]) > 0
        ema_ok = sign * (s.ema9[i] - s.ema21[i]) > 0
        di_gap = (s.pdi[i] - s.mdi[i]) if sign == 1 else (s.mdi[i] - s.pdi[i])
        adx_rising = s.adx[i] > s.adx[i - 1]
        if not (vwap_ok and ema_ok and di_gap > p.min_di_gap):
            continue
        if s.adx[i] < p.min_adx and not (adx_rising and s.adx[i] >= 12):
            continue

        # Structural stop sits beyond the broken edge; retests use their
        # confirmed rejection extreme when that produces a tighter valid stop.
        stop_distance = max(0.25 * atr, min(width * 0.5, 0.75 * atr))
        stop = level - sign * stop_distance
        risk = sign * (bar.close - stop)
        if risk <= 0:
            continue
        room, next_level = room_in_r(bar.close, risk, sign, s.levels(i))
        if room < p.min_room_r:
            continue

        # Six transparent components: structure, participation, trend, candle,
        # regime and available room. Hard failures above cannot be offset by score.
        structure = 15 + scale(location, p.min_close_location, 0.95, 10)
        participation = scale(rvol, p.min_rvol, 2.5, 20)
        trend = (7 if ema_ok else 0) + (7 if di_gap >= 5 else 4) + (6 if adx_rising else 3)
        candle = scale(_body_ratio(s.bars[breakout]), p.min_body_ratio, 0.9, 8)
        candle += scale(_directional_location(s, i, sign), 0.6, 0.95, 7)
        regime = (6 if 0.75 <= ratio <= 1.5 else 3) + (4 if range_atr <= 1.2 else 2)
        location_score = scale(min(room, 3), 1.5, 3, 10)
        score = min(100, structure + participation + trend + candle + regime + location_score)
        t1, t2, t3 = targets(bar.close, risk, sign, room, next_level)
        out.append(Signal(
            symbol, "ORB", direction, score, bar.start, bar.close, stop, t1, t2, t3,
            event=f"Opening range breakout ({acceptance_type})",
            event_key=f"ORB:{s.day[i]}:{direction}",
            event_time=s.bars[breakout].start,
            invalidation=f"5m close back inside opening range ({'below' if sign == 1 else 'above'} {level:.2f})",
            adx=s.adx[i], rvol=rvol, vwap=s.vwap[i],
            reasons=[
                f"Initial close accepted {'above OR high' if sign == 1 else 'below OR low'} {level:.2f}",
                f"Second closed candle confirmed {acceptance_type}",
                f"OR width {width:.2f} ({range_atr:.2f} ATR; {ratio:.2f}x recent median)",
                f"Breakout RVOL {rvol:.2f}; body ratio {_body_ratio(s.bars[breakout]):.2f}",
                f"EMA9/21 and DI aligned; ADX {s.adx[i]:.1f}{' rising' if adx_rising else ''}",
                f"VWAP {s.vwap[i]:.2f}; available room {room:.2f}R",
            ],
        ))
    return out
