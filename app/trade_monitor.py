"""Persistent trade lifecycle rules for 30-60 minute signal-only trades."""
from __future__ import annotations

from datetime import timedelta

from app.session import FIVE


def advance_trade(trade: dict, bar) -> tuple[dict, list[tuple[str, dict]]]:
    """Advance one persisted trade by one completed 5m candle.

    A signal can only enter at the immediately following candle's open.
    Stop wins when stop and target are both touched in one candle.
    """
    state = dict(trade)
    events: list[tuple[str, dict]] = []
    signal_time = state["signal_time"]
    if state["status"] == "PENDING_ENTRY":
        expected = signal_time + FIVE
        if bar.start <= signal_time:
            return state, events
        if bar.start != expected:
            state["status"] = "MISSED"
            return state, events
        state["entry"] = float(bar.open)
        state["entry_time"] = bar.start
        sign = 1 if state["direction"] == "LONG" else -1
        risk = sign * (state["entry"] - state["stop"])
        if risk <= 0:
            state["status"] = "CLOSED"
            state["exit_reason"] = "ENTRY_INVALIDATED"
            state["exit_price"] = state["entry"]
            events.append(("ENTRY_INVALIDATED", state.copy()))
            return state, events
        state["risk"] = risk
        state["status"] = "OPEN"
        events.append(("ENTRY_OPENED", state.copy()))

    if state["status"] != "OPEN":
        return state, events

    sign = 1 if state["direction"] == "LONG" else -1
    entry, risk = float(state["entry"]), float(state["risk"])
    favourable = (bar.high - entry) if sign == 1 else (entry - bar.low)
    state["best_favourable"] = max(float(state.get("best_favourable") or 0), favourable)

    stop_hit = bar.low <= state["stop"] if sign == 1 else bar.high >= state["stop"]
    target1_hit = bar.high >= state["target1"] if sign == 1 else bar.low <= state["target1"]
    target2_hit = bar.high >= state["target2"] if sign == 1 else bar.low <= state["target2"]

    if stop_hit:
        gap = bar.open <= state["stop"] if sign == 1 else bar.open >= state["stop"]
        exit_price = bar.open if gap else state["stop"]
        state.update(status="CLOSED", exit_reason="STOP", exit_price=exit_price)
        events.append(("STOP", state.copy()))
        return state, events

    if target1_hit and not state.get("target1_notified", False):
        state["target1_notified"] = True
        events.append(("T1_HIT", state.copy()))

    if target2_hit:
        gap = bar.open >= state["target2"] if sign == 1 else bar.open <= state["target2"]
        exit_price = bar.open if gap else state["target2"]
        state.update(status="CLOSED", exit_reason="T2_HIT", exit_price=exit_price)
        events.append(("T2_HIT", state.copy()))
        return state, events

    held = (bar.start + FIVE - state["entry_time"]).total_seconds() / 60
    if held >= 30 and state["best_favourable"] < 0.5 * risk:
        state.update(status="CLOSED", exit_reason="TIME_NO_PROGRESS_30M", exit_price=bar.close)
        events.append(("TIME_NO_PROGRESS_30M", state.copy()))
    elif held >= 60:
        state.update(status="CLOSED", exit_reason="TIME_60M", exit_price=bar.close)
        events.append(("TIME_60M", state.copy()))
    return state, events
