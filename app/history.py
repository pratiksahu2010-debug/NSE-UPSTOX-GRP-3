"""Upstox V3 candles: past sessions (historical) plus today (intraday).

The historical endpoint does not return the current day, so both are needed.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from app.session import FIVE, IST, is_session_bar
from app.upstox_feed import Candle, _timestamp, make_candle

logger = logging.getLogger(__name__)
HISTORY_URL = "https://api.upstox.com/v3/historical-candle"
RETRYABLE = {429, 500, 502, 503, 504}


def parse_candles(payload: dict, key: str, now: datetime | None = None) -> list[Candle]:
    """Parse [ts,O,H,L,C,V,OI] rows, keeping completed in-session 5m bars."""
    now = now or datetime.now(timezone.utc)
    rows = (payload.get("data") or {}).get("candles", [])
    if not isinstance(rows, list):
        raise ValueError("data.candles must be a list")
    parsed: dict[datetime, Candle] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            start = _timestamp(row[0])
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if start + FIVE > now or not is_session_bar(key, start):
            continue
        candle = make_candle(key, start, *row[1:6])
        if candle:
            parsed[start] = candle
    return [parsed[k] for k in sorted(parsed)]


async def _get(client: httpx.AsyncClient, url: str, token: str, key: str) -> list[Candle]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    for attempt in range(3):
        try:
            response = await client.get(url, headers=headers)
        except httpx.TransportError:
            if attempt == 2:
                raise
            await asyncio.sleep(2 ** attempt)
            continue
        if response.status_code in RETRYABLE and attempt < 2:
            try:
                delay = float(response.headers.get("Retry-After", ""))
            except ValueError:
                delay = 2.0 ** attempt
            await asyncio.sleep(max(0.0, min(delay, 10.0)))
            continue
        response.raise_for_status()
        break
    payload = response.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"Upstox candle API status={payload.get('status')!r}")
    return parse_candles(payload, key)


async def fetch_intraday(client, token: str, key: str) -> list[Candle]:
    url = f"{HISTORY_URL}/intraday/{quote(key, safe='')}/minutes/5"
    return await _get(client, url, token, key)


async def fetch_history(client, token: str, key: str, from_date: date, to_date: date) -> list[Candle]:
    url = (f"{HISTORY_URL}/{quote(key, safe='')}/minutes/5/"
           f"{to_date.isoformat()}/{from_date.isoformat()}")
    return await _get(client, url, token, key)


async def warmup(client, token: str, keys: list[str], lookback_days: int = 24,
                 concurrency: int = 5) -> dict[str, list[Candle]]:
    today = datetime.now(IST).date()
    semaphore = asyncio.Semaphore(concurrency)

    async def one(key: str):
        async with semaphore:
            bars = await fetch_history(client, token, key, today - timedelta(days=lookback_days), today)
            bars += await fetch_intraday(client, token, key)
            return list({bar.start: bar for bar in bars}.values())

    results = await asyncio.gather(*(one(k) for k in keys), return_exceptions=True)
    out = {}
    for key, result in zip(keys, results):
        if isinstance(result, BaseException):
            logger.error("Warm-up failed for %s: %s", key, type(result).__name__)
            out[key] = []
        else:
            out[key] = sorted(result, key=lambda bar: bar.start)
    return out
