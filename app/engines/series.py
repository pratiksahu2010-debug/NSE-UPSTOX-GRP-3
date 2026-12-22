"""Causal indicators and session levels shared by live scanning and backtest.

Every value at index i uses only bars 0..i, so one precomputed Series gives the
same answer in a backtest as it would have live.
"""
from __future__ import annotations

from datetime import time

from app.session import IST
from app.upstox_feed import Candle


def _ema(values: list[float], alpha: float) -> list[float]:
    out, prev = [], None
    for value in values:
        prev = value if prev is None else prev + alpha * (value - prev)
        out.append(prev)
    return out


class Series:
    def __init__(self, bars: list[Candle]):
        self.bars = bars
        self.local = [b.start.astimezone(IST) for b in bars]
        self.day = [x.date() for x in self.local]
        self.slot = [x.time() for x in self.local]
        closes = [b.close for b in bars]
        self.ema9 = _ema(closes, 2 / 10)
        self.ema21 = _ema(closes, 2 / 22)

        tr, pdm, mdm, gain, loss = [], [], [], [], []
        for i, b in enumerate(bars):
            prev = bars[i - 1] if i else b
            tr.append(max(b.high - b.low, abs(b.high - prev.close), abs(b.low - prev.close)))
            up, down = b.high - prev.high, prev.low - b.low
            pdm.append(up if up > down and up > 0 else 0.0)
            mdm.append(down if down > up and down > 0 else 0.0)
            gain.append(max(b.close - prev.close, 0.0))
            loss.append(max(prev.close - b.close, 0.0))
        self.atr = _ema(tr, 1 / 14)
        sp, sm = _ema(pdm, 1 / 14), _ema(mdm, 1 / 14)
        self.pdi = [100 * p / a if a else 0.0 for p, a in zip(sp, self.atr)]
        self.mdi = [100 * m / a if a else 0.0 for m, a in zip(sm, self.atr)]
        self.adx = _ema([100 * abs(p - m) / (p + m) if p + m else 0.0
                         for p, m in zip(self.pdi, self.mdi)], 1 / 14)
        ag, al = _ema(gain, 1 / 14), _ema(loss, 1 / 14)
        self.rsi = [100 - 100 / (1 + g / l) if l else (100.0 if g else 50.0) for g, l in zip(ag, al)]

        self.vwap: list[float] = []
        self.day_start: list[int] = []
        self.rvol: list[float | None] = []
        history: dict[time, list[int]] = {}
        pv = vol = 0.0
        start = 0
        for i, b in enumerate(bars):
            if i == 0 or self.day[i] != self.day[i - 1]:
                pv = vol = 0.0
                start = i
            self.day_start.append(start)
            pv += (b.high + b.low + b.close) / 3 * b.volume
            vol += b.volume
            self.vwap.append(pv / vol if vol else b.close)
            # Same clock slot over up to 10 prior sessions; at least 5 needed.
            past = history.setdefault(self.slot[i], [])
            base = sum(past[-10:]) / len(past[-10:]) if len(past) >= 5 else 0
            self.rvol.append(b.volume / base if base else None)
            past.append(b.volume)

        # Previous day / previous ISO week levels.
        self.levels_by_day: dict = {}
        days: dict = {}
        for b, d in zip(bars, self.day):
            row = days.setdefault(d, [b.high, b.low, b.close, 0])
            row[0], row[1], row[2], row[3] = max(row[0], b.high), min(row[1], b.low), b.close, row[3] + 1
        ordered = sorted(days)
        for pos, d in enumerate(ordered):
            levels = {}
            if pos and days[ordered[pos - 1]][3] >= 60:  # previous session must be complete
                high, low, close, _ = days[ordered[pos - 1]]
                levels.update(PDH=high, PDL=low, PDC=close)
            week = d.isocalendar()[:2]
            prior = [x for x in ordered[:pos] if x.isocalendar()[:2] < week]
            if prior:
                last_week = prior[-1].isocalendar()[:2]
                members = [x for x in prior if x.isocalendar()[:2] == last_week]
                # Skip a week truncated by the start of the data window.
                if members[0] != ordered[0]:
                    levels["PWH"] = max(days[x][0] for x in members)
                    levels["PWL"] = min(days[x][1] for x in members)
            self.levels_by_day[d] = levels

    def swings(self, i: int, wing: int = 2) -> list[tuple[str, float, int]]:
        """Today's fractal swings confirmed by bar i: (kind, price, confirmed_at)."""
        out = []
        start = self.day_start[i]
        for p in range(start + wing, i - wing + 1):
            window = self.bars[p - wing:p + wing + 1]
            bar = self.bars[p]
            if all(bar.high > w.high for w in window if w is not bar):
                out.append(("SWING_HIGH", bar.high, p + wing))
            if all(bar.low < w.low for w in window if w is not bar):
                out.append(("SWING_LOW", bar.low, p + wing))
        return out

    def levels(self, i: int) -> dict[str, float]:
        """Higher-timeframe levels known at bar i."""
        out = dict(self.levels_by_day[self.day[i]])
        out["DAY_OPEN"] = self.bars[self.day_start[i]].open
        return out

    def close_location(self, i: int) -> float:
        b = self.bars[i]
        return (b.close - b.low) / (b.high - b.low) if b.high > b.low else 0.5
