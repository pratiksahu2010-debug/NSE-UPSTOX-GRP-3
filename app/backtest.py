"""Replay the Group 3 engines over 5m candles (underlying only).

CSV columns: symbol,start,open,high,low,close,volume (timezone-aware starts).
Entry is the next bar's open, a bar touching stop and target counts as a stop,
exit is T2, the stop, or 15:15, and one position per symbol is open at a time.
"""
from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from datetime import time
from pathlib import Path

from app.engines import Series, Signal, scan
from app.session import FIVE, is_session_bar
from app.upstox_feed import Candle, _timestamp, make_candle

SQUARE_OFF = time(15, 15)


def load_csv(path: Path) -> dict[str, list[Candle]]:
    data: dict[str, dict] = defaultdict(dict)
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                start = _timestamp(row["start"])
            except (KeyError, ValueError):
                continue
            key = row["symbol"]
            bar = make_candle(key, start, row["open"], row["high"], row["low"],
                              row["close"], row["volume"])
            if bar and is_session_bar(key, start):
                data[key][start] = bar
    return {k: [v[s] for s in sorted(v)] for k, v in data.items()}


def simulate(signal: Signal, series: Series, i: int, cost_bps: float,
             max_hold_minutes: int = 60, no_progress_minutes: int = 30,
             min_progress_r: float = 0.5) -> tuple[dict, int] | None:
    """Replay a short-term trade with a 30m progress check and 60m time stop."""
    bars = series.bars
    j = i + 1
    if j >= len(bars) or bars[j].start != bars[i].start + FIVE or series.day[j] != series.day[i]:
        return None
    sign = 1 if signal.direction == "LONG" else -1
    entry, stop, target = bars[j].open, signal.stop, signal.target2
    risk = sign * (entry - stop)
    if risk <= 0 or sign * (target - entry) <= 0:
        return None
    max_bars = max(1, max_hold_minutes // 5)
    progress_bars = max(1, no_progress_minutes // 5)
    last = min(len(bars) - 1, j + max_bars - 1)
    exit_price, reason, k = bars[j].close, "TIME_60M", j
    best_favourable = 0.0
    worst_adverse = 0.0
    for k in range(j, last + 1):
        bar = bars[k]
        if series.day[k] != series.day[i]:
            k -= 1
            break
        favourable = sign * ((bar.high if sign == 1 else bar.low) - entry)
        adverse = sign * ((bar.low if sign == 1 else bar.high) - entry)
        best_favourable = max(best_favourable, favourable)
        worst_adverse = min(worst_adverse, adverse)
        # Conservative intrabar ordering: if stop and target both trade, stop wins.
        if sign * ((bar.low if sign == 1 else bar.high) - stop) <= 0:
            exit_price = min(bar.open, stop) if sign == 1 else max(bar.open, stop)
            reason = "STOP"
            break
        if sign * ((bar.high if sign == 1 else bar.low) - target) >= 0:
            exit_price, reason = target, "TARGET2"
            break
        exit_price = bar.close
        held = k - j + 1
        if held >= progress_bars and best_favourable < min_progress_r * risk:
            reason = "TIME_NO_PROGRESS_30M"
            break
        if held >= max_bars or (series.local[k] + FIVE).time() >= SQUARE_OFF:
            reason = "TIME_60M"
            break
    net = sign * (exit_price - entry) - entry * cost_bps / 10000
    held_minutes = max(5, (k - j + 1) * 5)
    return {"symbol": signal.symbol, "engine": signal.engine, "direction": signal.direction,
            "score": signal.score, "signal_time": signal.candle_time.isoformat(),
            "entry": entry, "exit": exit_price, "reason": reason, "net_r": net / risk,
            "hold_minutes": held_minutes, "mfe_r": round(best_favourable / risk, 3),
            "mae_r": round(abs(worst_adverse) / risk, 3)}, k

def run(data: dict[str, list[Candle]], cost_bps: float = 10.0, min_score: int = 65) -> list[dict]:
    trades = []
    for symbol, bars in sorted(data.items()):
        series, busy_until, seen = Series(bars), -1, set()
        for i in range(100, len(bars) - 1):
            signal = scan(series, i, symbol, min_score=min_score)
            if not signal or signal.event_key in seen or i <= busy_until:
                continue
            result = simulate(signal, series, i, cost_bps)
            if result:
                trade, busy_until = result
                seen.add(signal.event_key)
                trades.append(trade)
    return trades


def summarize(trades: list[dict]) -> dict:
    ordered = sorted(trades, key=lambda t: t["signal_time"])
    rs = [t["net_r"] for t in ordered]
    if not rs:
        return {"trades": 0}
    wins, losses = sum(r for r in rs if r > 0), -sum(r for r in rs if r < 0)
    equity = peak = drawdown = 0.0
    for r in rs:
        equity += r
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {"trades": len(rs), "win_rate_pct": round(100 * sum(r > 0 for r in rs) / len(rs), 1),
            "expectancy_r": round(sum(rs) / len(rs), 3), "total_r": round(sum(rs), 2),
            "profit_factor": round(wins / losses, 2) if losses else None,
            "max_drawdown_r": round(drawdown, 2)}


def report(trades: list[dict]) -> dict:
    ordered = sorted(trades, key=lambda t: t["signal_time"])
    cut = int(len(ordered) * 0.7)
    return {"all": summarize(ordered), "first_70pct": summarize(ordered[:cut]),
            "last_30pct": summarize(ordered[cut:]),
            "by_engine": {e: summarize([t for t in ordered if t["engine"] == e])
                          for e in sorted({t["engine"] for t in ordered})}}


def main() -> None:
    parser = argparse.ArgumentParser(description="Group 3 replay")
    parser.add_argument("csv", type=Path)
    parser.add_argument("--cost-bps", type=float, default=10.0)
    parser.add_argument("--min-score", type=int, default=65)
    parser.add_argument("--output", type=Path, default=Path("backtest_results.json"))
    args = parser.parse_args()
    trades = run(load_csv(args.csv), args.cost_bps, args.min_score)
    result = report(trades)
    args.output.write_text(json.dumps({**result, "trades": trades}, indent=2))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
