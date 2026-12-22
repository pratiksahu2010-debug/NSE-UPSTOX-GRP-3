from __future__ import annotations

import asyncio
import gzip
import json
import logging
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)
NSE_BOD_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"

# Use the corresponding actively traded futures contract for index signals.
# Index spot feeds generally do not provide meaningful traded volume for RVOL.
INDEX_FUTURE_ALIASES = {
    "NIFTY 50": "NIFTY",
    "NIFTY": "NIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "BANK NIFTY": "BANKNIFTY",
    "BANKNIFTY": "BANKNIFTY",
    "NIFTY FIN SERVICE": "FINNIFTY",
    "NIFTY FINANCIAL SERVICES": "FINNIFTY",
    "FINNIFTY": "FINNIFTY",
    "NIFTY MID SELECT": "MIDCPNIFTY",
    "MIDCPNIFTY": "MIDCPNIFTY",
}


def decode_master_payload(raw: bytes) -> list[dict]:
    """Decode plain JSON or the official gzip-compressed instrument master."""
    if raw[:2] == bytes((0x1F, 0x8B)):
        raw = gzip.decompress(raw)
    return _rows(json.loads(raw))


def _rows(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "instruments", "records"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
    raise ValueError("Unrecognized Upstox instrument-master JSON structure")


def resolve_watchlist(rows: list[dict], symbols: list[str], today=None) -> tuple[dict[str, str], list[str]]:
    """Resolve F&O equities to cash keys and indices to active futures keys."""
    today = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    wanted = {s.strip().upper() for s in symbols if s.strip()}
    equities: dict[str, dict] = {}
    futures: dict[str, list[tuple[datetime.date, str]]] = {}

    for row in rows:
        segment = str(row.get("segment", "")).upper()
        kind = str(row.get("instrument_type", "")).upper()
        symbol = str(row.get("trading_symbol") or "").upper()
        key = row.get("instrument_key")
        if not key:
            continue
        if segment == "NSE_EQ" and kind == "EQ" and symbol:
            equities[symbol] = row
        elif segment == "NSE_FO" and kind == "FUT":
            underlying = str(row.get("underlying_symbol") or "").upper()
            expiry = row.get("expiry")
            try:
                exp_date = datetime.fromtimestamp(float(expiry) / 1000, tz=timezone.utc).date()
            except (TypeError, ValueError, OSError):
                continue
            if underlying and exp_date >= today:
                futures.setdefault(underlying, []).append((exp_date, str(key)))

    # Nearest non-expired contract avoids subscribing to expired or distant expiries.
    nearest_future = {
        underlying: sorted(contracts, key=lambda item: item[0])[0][1]
        for underlying, contracts in futures.items()
    }

    resolved: dict[str, str] = {}
    missing: list[str] = []
    for symbol in sorted(wanted):
        future_underlying = INDEX_FUTURE_ALIASES.get(symbol, symbol)
        if future_underlying in nearest_future and (
            symbol in INDEX_FUTURE_ALIASES or symbol not in equities
        ):
            resolved[symbol] = nearest_future[future_underlying]
        elif symbol in equities and symbol in nearest_future:
            # Use the cash underlying for stocks; its volume is the relevant spot-market RVOL.
            resolved[symbol] = str(equities[symbol]["instrument_key"])
        else:
            missing.append(symbol)
    return resolved, missing


async def load_nse_instruments(url: str = NSE_BOD_URL) -> list[dict]:
    """Download and parse the official daily NSE BOD master."""
    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = None
        for attempt in range(3):
            try:
                response = await client.get(url, headers={"Accept": "application/json"})
            except httpx.TransportError:
                if attempt == 2:
                    raise
                await asyncio.sleep(float(2 ** attempt))
                continue
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 2:
                raw_delay = response.headers.get("Retry-After", "")
                try:
                    delay = max(0.0, min(float(raw_delay), 10.0))
                except (TypeError, ValueError):
                    delay = float(2 ** attempt)
                await asyncio.sleep(delay)
                continue
            response.raise_for_status()
            break
        if response is None:
            raise RuntimeError("Instrument-master request failed without a response")
        raw = response.content
    return decode_master_payload(raw)
    
    
async def resolve_symbols(symbols: list[str]) -> tuple[dict[str, str], list[str]]:
    rows = await load_nse_instruments()
    resolved, missing = resolve_watchlist(rows, symbols)
    logger.info("Upstox BOD resolution: %d resolved, %d unresolved", len(resolved), len(missing))
    if missing:
        logger.warning("Unresolved or non-F&O watchlist symbols: %s", ", ".join(missing))
    return resolved, missing
