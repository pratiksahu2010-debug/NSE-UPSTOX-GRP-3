from __future__ import annotations

import httpx

from app.config import settings
from app.engines.common import Signal
from app.session import FIVE, IST


class TelegramError(RuntimeError):
    """Carries no URL, so the bot token cannot reach logs or the database."""


def format_message(s: Signal, signal_id) -> str:
    side = "🟩 LONG (CALL bias)" if s.direction == "LONG" else "🟥 SHORT (PUT bias)"
    closed = (s.candle_time + FIVE).astimezone(IST)
    risk = abs(s.entry - s.stop)
    rr = abs(s.target2 - s.entry) / risk if risk else 0
    lines = [
        f"{s.engine} | {s.symbol} | {side} | 5M | {closed:%d-%b %H:%M} IST",
        f"Grade {s.grade} ({s.score}/100)",
        f"Entry ref {s.entry:.2f} | SL {s.stop:.2f}",
        f"T1 {s.target1:.2f} | T2 {s.target2:.2f} | T3 {s.target3:.2f} | RR to T2 {rr:.1f}",
        f"Event: {s.event}",
        *[f"• {reason}" for reason in s.reasons],
        f"Invalidation: {s.invalidation}",
    ]
    if s.secondary:
        lines.append(f"Also qualified: {s.secondary}")
    lines.append(f"ID {signal_id}. Underlying signal only, no option contract selected. "
                 "No orders. No guaranteed outcome.")
    return "\n".join(lines)


async def notify(client: httpx.AsyncClient, signal: Signal, signal_id) -> None:
    """Send one alert or raise TelegramError."""
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    try:
        response = await client.post(url, json={
            "chat_id": settings.telegram_chat_id, "text": format_message(signal, signal_id)})
        ok = response.status_code == 200 and response.json().get("ok") is True
    except (httpx.HTTPError, ValueError) as exc:
        raise TelegramError(type(exc).__name__) from None
    if not ok:
        raise TelegramError(f"HTTP {response.status_code}")


def format_trade_update(event_type: str, payload: dict) -> str:
    side = "LONG" if payload.get("direction") == "LONG" else "SHORT"
    symbol = payload.get("symbol", "UNKNOWN")
    module = payload.get("module", "SIGNAL")
    entry = payload.get("entry")
    stop = payload.get("stop")
    exit_price = payload.get("exit_price")
    lines = [f"TRADE UPDATE | {module} | {symbol} | {side}"]
    if event_type == "ENTRY_OPENED":
        lines.append(f"Next 5m candle entry confirmed at: {entry:.2f}")
        lines.append(f"Initial stop: {stop:.2f} | T1 {payload.get('target1', 0):.2f} | T2 {payload.get('target2', 0):.2f}")
    elif event_type == "T1_HIT":
        lines.append(f"Target 1 reached: {payload.get('target1', 0):.2f}")
        lines.append("Trade remains open; original stop is unchanged.")
    elif event_type == "T2_HIT":
        lines.append(f"Target 2 reached: {payload.get('target2', 0):.2f}")
        lines.append(f"Monitor exit reference: {exit_price:.2f}")
    elif event_type == "STOP":
        lines.append(f"Stop triggered. Exit reference: {exit_price:.2f}")
    elif event_type == "TIME_NO_PROGRESS_30M":
        lines.append(f"30-minute no-progress exit reference: {exit_price:.2f}")
    elif event_type == "TIME_60M":
        lines.append(f"60-minute time exit reference: {exit_price:.2f}")
    elif event_type == "ENTRY_INVALIDATED":
        lines.append(f"Next-candle entry invalidated. No trade opened at {entry:.2f}.")
    lines.append(f"Entry {entry:.2f} | Original SL {stop:.2f}")
    lines.append(f"Signal ID {payload.get('signal_id')}. Signal monitoring only; no orders placed.")
    return "\n".join(lines)


async def notify_trade_update(client: httpx.AsyncClient, event_type: str, payload: dict) -> None:
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    try:
        response = await client.post(url, json={
            "chat_id": settings.telegram_chat_id,
            "text": format_trade_update(event_type, payload),
        })
        ok = response.status_code == 200 and response.json().get("ok") is True
    except (httpx.HTTPError, ValueError) as exc:
        raise TelegramError(type(exc).__name__) from None
    if not ok:
        raise TelegramError(f"HTTP {response.status_code}")
