"""Parse Upstox V3 full-feed candles and build closed 5-minute bars."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True, slots=True)
class Candle:
    instrument_key: str
    start: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int


MinuteCandle = Candle


def _timestamp(raw) -> datetime:
    try:
        stamp = float(raw)
        seconds = stamp / 1000 if abs(stamp) >= 1e11 else stamp
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (TypeError, ValueError):
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if value.tzinfo is None:
            raise ValueError("naive timestamp")
        return value.astimezone(timezone.utc)


def make_candle(key: str, start: datetime, o, h, low, close, volume) -> Candle | None:
    """Validate raw values; return None for anything malformed."""
    try:
        o, h, low, close, volume = float(o), float(h), float(low), float(close), float(volume)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(v) for v in (o, h, low, close, volume)):
        return None
    if (min(o, h, low, close) <= 0 or volume < 0 or not volume.is_integer()
            or h < max(o, close, low) or low > min(o, close, h)):
        return None
    return Candle(key, start, o, h, low, close, int(volume))


def extract_minute_candles(instrument_key: str, feed: dict) -> list[Candle]:
    """Every I1 row in the message, oldest first.

    Protobuf-to-dict omits zero values, so a missing `vol` means zero volume.
    Reading every row (not just the newest) keeps the final values of the
    previous minute when one message carries both.
    """
    full = feed.get("fullFeed", feed)
    if not isinstance(full, dict):
        return []
    market = full.get("marketFF") or full.get("indexFF") or full
    if not isinstance(market, dict):
        return []
    ohlc = market.get("marketOHLC")
    rows = ohlc.get("ohlc", []) if isinstance(ohlc, dict) else []
    out: dict[datetime, Candle] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("interval") != "I1":
            continue
        try:
            start = _timestamp(row["ts"])
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if start.second or start.microsecond:
            continue
        candle = make_candle(instrument_key, start, row.get("open"), row.get("high"),
                             row.get("low"), row.get("close"), row.get("vol", 0))
        if candle:
            out[start] = candle
    return [out[k] for k in sorted(out)]


class ClosedFiveMinuteBuilder:
    """Emit a 5m bar only when all five of its I1 minutes were observed.

    Anything incomplete is dropped here and repaired from the intraday REST API.
    """

    def __init__(self):
        self._bucket: dict[str, datetime] = {}
        self._minutes: dict[str, dict[datetime, Candle]] = {}
        self._done: dict[str, datetime] = {}

    def reset(self, key: str | None = None) -> None:
        for store in (self._bucket, self._minutes):
            store.clear() if key is None else store.pop(key, None)

    def on_minute(self, minute: Candle) -> list[Candle]:
        key = minute.instrument_key
        bucket = minute.start.replace(minute=minute.start.minute // 5 * 5, second=0, microsecond=0)
        if key in self._done and bucket <= self._done[key]:
            return []
        out: list[Candle] = []
        active = self._bucket.get(key)
        if active is not None and bucket < active:
            return []
        if active != bucket:
            bar = self._close(key)
            if bar:
                out.append(bar)
            self._bucket[key], self._minutes[key] = bucket, {}
        old = self._minutes[key].get(minute.start)
        if old:  # cumulative snapshots of the same minute
            minute = Candle(key, minute.start, old.open, max(old.high, minute.high),
                            min(old.low, minute.low), minute.close, max(old.volume, minute.volume))
        self._minutes[key][minute.start] = minute
        return out

    def flush(self, now: datetime, grace_seconds: float = 8.0) -> list[Candle]:
        """Close complete bars on the clock instead of waiting for the next tick."""
        out = []
        for key, bucket in list(self._bucket.items()):
            if (len(self._minutes[key]) == 5
                    and now >= bucket + timedelta(minutes=5, seconds=grace_seconds)):
                out.append(self._close(key))
                self.reset(key)
        return out

    def _close(self, key: str) -> Candle | None:
        bucket = self._bucket.get(key)
        minutes = self._minutes.get(key, {})
        if bucket is None or len(minutes) != 5:
            return None
        bars = [minutes[k] for k in sorted(minutes)]
        self._done[key] = bucket
        return Candle(key, bucket, bars[0].open, max(b.high for b in bars),
                      min(b.low for b in bars), bars[-1].close, sum(b.volume for b in bars))
