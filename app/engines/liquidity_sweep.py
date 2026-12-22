"""Engine 3B - Liquidity Sweep Reversal.

Event sequence, rebuilt from closed candles on every call (so it survives
restarts): SWEEP of a known level -> RECLAIM (same or next bar) -> TRIGGER
(first later close beyond the reclaim candle, within `trigger_bars`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time

from app.engines.common import MAJOR_LEVELS, Signal, room_in_r, scale, targets
from app.engines.series import Series
from app.session import FIVE


@dataclass(frozen=True)
class SweepParams:
    earliest: time = time(9, 30)
    latest: time = time(14, 30)
    min_depth_atr: float = 0.10
    max_depth_atr: float = 1.5
    trigger_bars: int = 3
    min_rvol: float = 1.0
    stop_buffer_atr: float = 0.15
    max_risk_atr: float = 2.5
    min_room_r: float = 1.2
    strong_adx: float = 35.0


# Which level wins when one candle sweeps several.
PRIORITY = {"PWH": 5, "PWL": 5, "PDH": 4, "PDL": 4, "PDC": 3, "DAY_OPEN": 2,
            "SWING_HIGH": 1, "SWING_LOW": 1}
HIGH_ONLY, LOW_ONLY = {"PDH", "PWH", "SWING_HIGH"}, {"PDL", "PWL", "SWING_LOW"}


def _candidates(s: Series, i: int, sign: int):
    """Levels sweepable for a trade in direction `sign` (LONG sweeps support)."""
    excluded = HIGH_ONLY if sign == 1 else LOW_ONLY
    for name, price in s.levels(i).items():
        if name not in excluded:
            # The day open only counts as a level once the first 15 minutes are done.
            yield name, price, s.day_start[i] + (2 if name == "DAY_OPEN" else -1)
    wanted = "SWING_LOW" if sign == 1 else "SWING_HIGH"
    for kind, price, confirmed in s.swings(i):
        if kind == wanted:
            yield kind, price, confirmed


def _sequence(s: Series, i: int, sweep: int, price: float, sign: int, p: SweepParams):
    """Return (reclaim_index, extreme) if bar i is the first valid trigger."""
    bars = s.bars
    atr = s.atr[sweep - 1]  # the sweep bar must not inflate its own yardstick
    far = (lambda b: b.low) if sign == 1 else (lambda b: b.high)
    previous = bars[sweep - 1].close
    depth = sign * (price - far(bars[sweep]))
    if sign * (previous - price) <= 0 or depth < max(p.min_depth_atr * atr, price * 0.0003):
        return None
    if sign * (bars[sweep].close - price) > 0:
        reclaim = sweep
    elif sweep + 1 <= i and sign * (bars[sweep + 1].close - price) > 0:
        reclaim = sweep + 1
    else:
        return None  # accepted beyond the level: not a failed break
    if reclaim >= i or i - reclaim > p.trigger_bars:
        return None
    window = bars[sweep:reclaim + 1]
    extreme = min(far(b) for b in window) if sign == 1 else max(far(b) for b in window)
    if sign * (price - extreme) > p.max_depth_atr * atr:
        return None
    mark = bars[reclaim].high if sign == 1 else bars[reclaim].low
    for k in range(reclaim + 1, i + 1):
        if sign * (far(bars[k]) - extreme) < 0:
            return None  # new extreme: the sweep failed
        if sign * (bars[k].close - price) < 0:
            return None  # lost the level again
        if sign * (bars[k].close - mark) > 0:
            return (reclaim, extreme) if k == i else None
    return None


def evaluate(s: Series, i: int, symbol: str, p: SweepParams = SweepParams()) -> list[Signal]:
    start = s.day_start[i]
    close_at = (s.local[i] + FIVE).time()
    if i < start + 2 or not p.earliest <= close_at <= p.latest:
        return []
    bar, atr = s.bars[i], s.atr[i]
    if atr <= 0:
        return []
    out = []
    for direction, sign in (("LONG", 1), ("SHORT", -1)):
        best = None
        first_sweep = max(start + 1, i - p.trigger_bars - 1)
        for name, price, known_at in _candidates(s, i, sign):
            for sweep in range(max(first_sweep, known_at + 1), i):
                # The level must be fresh: never accepted beyond before the sweep.
                if any(sign * (s.bars[k].close - price) < 0 for k in range(max(start, known_at + 1), sweep)):
                    continue
                found = _sequence(s, i, sweep, price, sign, p)
                if found and (best is None or PRIORITY[name] > PRIORITY[best[0]]):
                    best = (name, price, sweep, *found)
        if best is None:
            continue
        name, price, sweep, reclaim, extreme = best
        rvols = [s.rvol[k] for k in range(sweep, reclaim + 1) if s.rvol[k] is not None]
        if not rvols or max(rvols) < p.min_rvol:
            continue
        rvol = max(rvols)
        location = s.close_location(reclaim) if sign == 1 else 1 - s.close_location(reclaim)
        against = s.mdi[i] - s.pdi[i] if sign == 1 else s.pdi[i] - s.mdi[i]
        if s.adx[i] >= p.strong_adx and against > 0 and location < 0.7:
            continue  # strong opposing trend without convincing failure
        stop = extreme - sign * p.stop_buffer_atr * atr
        risk = sign * (bar.close - stop)
        if not 0 < risk <= p.max_risk_atr * atr:
            continue
        levels = s.levels(i)
        room, next_level = room_in_r(bar.close, risk, sign, {k: v for k, v in levels.items() if k != name})
        if room < p.min_room_r:
            continue

        # RSI divergence: price made a new extreme, momentum did not.
        lookback = range(start, sweep)
        ref = (min(lookback, key=lambda k: s.bars[k].low) if sign == 1
               else max(lookback, key=lambda k: s.bars[k].high))
        divergence = sign * (s.rsi[sweep] - s.rsi[ref]) > 0
        recovering = sign * (s.rsi[i] - s.rsi[sweep]) > 0
        depth = sign * (price - extreme) / s.atr[sweep - 1]
        vwap_room = sign * (s.vwap[i] - bar.close) / risk
        score = (
            {5: 18, 4: 17, 3: 13, 2: 12, 1: 10}[PRIORITY[name]] + scale(location, 0.5, 0.9, 12)  # structure 30
            + (5 if recovering else 0) + (5 if divergence else 0) + (5 if s.adx[i] < 25 else 2)  # momentum 15
            + scale(rvol, 0.8, 2.0, 15)                                                           # participation
            + (10 if 0.2 <= depth <= 1.0 else 6)                                                  # volatility
            + scale(min(room, 3), 1, 3, 10) + (5 if vwap_room >= 1 or vwap_room <= 0 else 2)      # location
            + (15 if reclaim == sweep else 11)                                                    # timing
        )
        t1, t2, t3 = targets(bar.close, risk, sign, room, next_level)
        side = "sell-side (support)" if sign == 1 else "buy-side (resistance)"
        out.append(Signal(
            symbol, "LIQUIDITY_SWEEP", direction, min(score, 100), bar.start, bar.close,
            stop, t1, t2, t3, event=f"{name} {side} sweep", major=name in MAJOR_LEVELS,
            event_key=f"SWEEP:{s.day[i]}:{direction}:{name}:{s.bars[sweep].start.isoformat()}",
            event_time=s.bars[sweep].start,
            invalidation=f"Price trades {'below' if sign == 1 else 'above'} the sweep extreme {extreme:.2f}",
            adx=s.adx[i], rvol=rvol, vwap=s.vwap[i],
            reasons=[
                f"Swept {name} {price:.2f} to {extreme:.2f} ({depth:.2f} ATR)",
                f"Reclaimed {'on the same candle' if reclaim == sweep else 'on the next candle'}",
                f"Close broke the reclaim candle {'high' if sign == 1 else 'low'}",
                f"Sweep RVOL {rvol:.2f}",
                ("RSI divergence" if divergence else "RSI recovering" if recovering else "No RSI support"),
                f"VWAP {s.vwap[i]:.2f}",
            ],
        ))
    return out
