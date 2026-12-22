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
