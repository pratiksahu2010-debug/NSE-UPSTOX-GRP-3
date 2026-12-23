"""From a completed candle to a persisted, delivered alert."""
from __future__ import annotations

import logging
from datetime import datetime

import app.database as database
from app.config import settings
from app.engines import Series, Signal, scan
from app.engines.orb import OrbParams
from app.session import FIVE, IST, expected_bars
from app.telegram import TelegramError, notify
from app.upstox_feed import Candle

logger = logging.getLogger(__name__)


def fresh(candle_start: datetime, now: datetime) -> bool:
    age = (now - candle_start - FIVE).total_seconds()
    return -5 <= age <= settings.signal_max_age_seconds


def data_complete(bars: list[Candle]) -> bool:
    """Today's data must be usable: recent bars unbroken and almost no holes.

    A thinly traded 5m slot can be absent at the exchange, so one or two old
    holes are tolerated; a hole in the last six bars is not.
    """
    if not bars:
        return False
    last = bars[-1]
    day = last.start.astimezone(IST).date()
    today = [b for b in bars[-90:] if b.start.astimezone(IST).date() == day]
    due = expected_bars(last.instrument_key, last.start + FIVE)
    recent = today[-6:]
    unbroken = all(b.start - a.start == FIVE for a, b in zip(recent, recent[1:]))
    return unbroken and len(today) >= due - 2


def evaluate_latest(bars: list[Candle], symbol: str, now: datetime) -> Signal | None:
    if len(bars) < 100 or not fresh(bars[-1].start, now) or not data_complete(bars):
        return None
    series = Series(bars)
    return scan(
        series, len(bars) - 1, symbol,
        enable_orb=settings.enable_orb, enable_sweep=settings.enable_liquidity_sweep,
        min_score=settings.min_score,
        orb_params=OrbParams(range_minutes=settings.orb_range_minutes, cutoff=settings.orb_cutoff),
    )


async def publish(signal: Signal, instrument_key: str) -> bool:
    signal_id = await database.insert_signal(signal, instrument_key, settings.cooldown_minutes)
    if signal_id is None:
        return False
    logger.info("Signal id=%s %s %s %s score=%d", signal_id, signal.symbol,
                signal.engine, signal.direction, signal.score)
    return True


async def deliver_pending_alerts(client, on_result=None) -> int:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return 0
    sent = 0
    for item in await database.pending_alerts():
        signal_id = item["signal_id"]
        try:
            await notify(client, Signal.from_payload(item["payload"]), signal_id)
        except (TelegramError, KeyError, TypeError, ValueError) as exc:
            logger.error("Telegram delivery failed for signal %s: %s", signal_id, exc)
            await database.mark_alert_failed(signal_id, exc)
            if on_result:
                on_result("failed")
        else:
            await database.mark_alert_sent(signal_id)
            sent += 1
            if on_result:
                on_result("sent")
    return sent


async def deliver_pending_trade_events(client) -> int:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return 0
    from app.telegram import notify_trade_update
    sent = 0
    for item in await database.pending_trade_events():
        try:
            await notify_trade_update(client, item["event_type"], item["payload"])
        except (TelegramError, KeyError, TypeError, ValueError) as exc:
            logger.error("Trade update delivery failed for event %s: %s", item["id"], exc)
            await database.mark_trade_event_failed(item["id"], exc)
        else:
            await database.mark_trade_event_sent(item["id"])
            sent += 1
    return sent
