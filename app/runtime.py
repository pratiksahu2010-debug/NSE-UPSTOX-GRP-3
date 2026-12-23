"""Live pipeline: feed -> 5m bars (memory) -> Group 3 engines -> alerts.

The feed is the fast path. A reconcile loop repairs anything it missed
(reconnects, restarts, dropped packets) from the intraday REST API, so one gap
no longer silences a symbol for the rest of the day.
"""
from __future__ import annotations

import asyncio
import logging
import time as clock
from datetime import datetime, timezone

import httpx

import app.database as database
from app.config import settings
from app.engine import data_complete, deliver_pending_alerts, deliver_pending_trade_events, evaluate_latest, fresh, publish
from app.history import fetch_intraday, warmup
from app.instruments import resolve_symbols
from app.session import IST, expected_bars, is_session_bar
from app.streamer import UpstoxMarketStreamer
from app.upstox_feed import Candle, ClosedFiveMinuteBuilder

logger = logging.getLogger(__name__)
MIN_HISTORY = 500          # about a week of 5m bars
KEEP_BARS = 1600
REPAIR_DELAY = 15          # seconds after bar close before using REST
REPAIR_ATTEMPTS = 3


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MarketRuntime:
    def __init__(self):
        self.bars: dict[str, dict[datetime, Candle]] = {}
        self.builder = ClosedFiveMinuteBuilder()
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=5000)
        self.writes: asyncio.Queue = asyncio.Queue(maxsize=20000)
        self.alert_ready = asyncio.Event()
        self.streamer: UpstoxMarketStreamer | None = None
        self.client: httpx.AsyncClient | None = None
        self.tasks: list[asyncio.Task] = []
        self.symbol_by_key: dict[str, str] = {}
        self.unresolved: list[str] = []
        self.last_minute_at: dict[str, datetime] = {}
        self._evaluated: dict[str, datetime] = {}
        self._repairs: dict[str, tuple[int, int, float]] = {}
        self.started = False
        self.initializing = True
        self.startup_error: str | None = None
        self.last_completed_candle_at: datetime | None = None
        self.counters = dict.fromkeys((
            "minute_updates", "queue_drops", "live_bars", "repaired_bars", "repair_failures",
            "evaluations", "signals_created", "strategy_failures", "persistence_failures",
            "telegram_sent", "telegram_failed", "trade_events_created", "trade_monitor_failures"), 0)

    async def start(self) -> None:
        production = settings.app_env.strip().lower() == "production"
        if not (settings.database_url and settings.upstox_access_token and settings.symbols):
            if production:
                raise RuntimeError("Production requires DATABASE_URL, UPSTOX_ACCESS_TOKEN and a watchlist")
            logger.warning("Market ingestion disabled: incomplete configuration")
            return
        resolved, self.unresolved = await resolve_symbols(settings.symbols)
        if not resolved:
            raise RuntimeError("No watchlist instruments resolved")
        self.symbol_by_key = {key: symbol for symbol, key in resolved.items()}
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0),
                                        limits=httpx.Limits(max_connections=8))

        history = await warmup(self.client, settings.upstox_access_token, list(self.symbol_by_key))
        for key, rows in history.items():
            self.bars[key] = {bar.start: bar for bar in rows[-KEEP_BARS:]}
        warmed = self.warmed()
        if warmed < 0.8 * len(self.symbol_by_key):
            raise RuntimeError(f"Warm-up incomplete: {warmed}/{len(self.symbol_by_key)} instruments")

        try:
            await database.prune()
            await database.upsert_candles([b for rows in history.values() for b in rows])
        except Exception:
            logger.exception("Could not persist warm-up candles; continuing from memory")

        loop = asyncio.get_running_loop()
        self.streamer = UpstoxMarketStreamer(
            settings.upstox_access_token, list(self.symbol_by_key),
            on_minutes=lambda batch: loop.call_soon_threadsafe(self.enqueue, batch),
            on_gap=self.builder.reset)
        self.tasks = [asyncio.create_task(job(), name=job.__name__) for job in
                      (self._consume, self._reconcile, self._write, self._alerts)]
        await self.streamer.start()
        self.started = True
        logger.info("Runtime started: %d instruments, %d warmed", len(resolved), warmed)

    async def stop(self) -> None:
        if self.streamer:
            await self.streamer.stop()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []
        if self.client:
            await self.client.aclose()
        self.started = False

    def warmed(self) -> int:
        return sum(1 for rows in self.bars.values() if len(rows) >= MIN_HISTORY)

    # ---- ingestion -----------------------------------------------------------
    def enqueue(self, batch: list[Candle]) -> None:
        try:
            self.queue.put_nowait(batch)
        except asyncio.QueueFull:
            self.counters["queue_drops"] += 1
            for key in {m.instrument_key for m in batch}:
                self.builder.reset(key)  # the reconcile loop refetches the bar

    async def _consume(self) -> None:
        while True:
            try:
                batch = await asyncio.wait_for(self.queue.get(), timeout=1)
            except asyncio.TimeoutError:
                batch = []
            done: list[Candle] = []
            for minute in batch:
                if not is_session_bar(minute.instrument_key, minute.start.replace(
                        minute=minute.start.minute // 5 * 5)):
                    continue  # pre-open and closing-auction prints
                self.counters["minute_updates"] += 1
                self.last_minute_at[minute.instrument_key] = utcnow()
                done += self.builder.on_minute(minute)
            done += self.builder.flush(utcnow())
            for bar in done:
                self.counters["live_bars"] += 1
                await self.accept([bar])

    async def accept(self, rows: list[Candle]) -> None:
        """Store bars for one instrument and evaluate its newest, once."""
        key = rows[0].instrument_key
        store = self.bars.setdefault(key, {})
        changed = [bar for bar in rows if store.get(bar.start) != bar]
        for bar in changed:
            store[bar.start] = bar
            try:
                self.writes.put_nowait(bar)
            except asyncio.QueueFull:
                self.counters["persistence_failures"] += 1
        if not changed:
            return
        # Advance persisted trade lifecycles on every newly accepted completed bar.
        # Process repaired bars chronologically so a restart/gap cannot reorder events.
        if database.pool is not None:
            for completed in sorted(changed, key=lambda item: item.start):
                try:
                    emitted = await database.advance_trade_bar(key, completed)
                    self.counters["trade_events_created"] += emitted
                    if emitted:
                        self.alert_ready.set()
                except Exception:
                    self.counters["trade_monitor_failures"] += 1
                    logger.exception("Trade monitor failed for %s", key)
        ordered = sorted(store)
        for stale in ordered[:-KEEP_BARS]:
            del store[stale]
        newest = ordered[-1]
        self.last_completed_candle_at = max(newest, self.last_completed_candle_at or newest)
        if self._evaluated.get(key) == newest or not fresh(newest, utcnow()):
            return
        try:
            bars = [store[s] for s in ordered[-KEEP_BARS:]]
            if not data_complete(bars):
                return  # evaluate again once the repair fills the hole
            signal = evaluate_latest(bars, self.symbol_by_key.get(key, key), utcnow())
            self.counters["evaluations"] += 1
            if signal and await publish(signal, key):
                self.counters["signals_created"] += 1
                self.alert_ready.set()
            self._evaluated[key] = newest
        except Exception:
            self.counters["strategy_failures"] += 1
            logger.exception("Evaluation failed for %s", key)

    # ---- repair --------------------------------------------------------------
    def missing_bars(self, key: str, now: datetime) -> int:
        due = expected_bars(key, now, REPAIR_DELAY)
        midnight = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        have = sum(1 for start in self.bars.get(key, ()) if start >= midnight)
        return max(0, due - have)

    async def _reconcile(self) -> None:
        semaphore = asyncio.Semaphore(4)

        async def repair(key: str):
            async with semaphore:
                try:
                    rows = await fetch_intraday(self.client, settings.upstox_access_token, key)
                except Exception as exc:
                    self.counters["repair_failures"] += 1
                    logger.warning("Repair failed for %s: %s", key, type(exc).__name__)
                    return
                if rows:
                    before = len(self.bars.get(key, {}))
                    await self.accept(rows)
                    self.counters["repaired_bars"] += len(self.bars[key]) - before

        while True:
            await asyncio.sleep(5)
            now = utcnow()
            # Holidays/weekends return no candles; stop after a few tries per bar.
            due_jobs = []
            for key in self.symbol_by_key:
                if not self.missing_bars(key, now):
                    continue
                due = expected_bars(key, now, REPAIR_DELAY)
                seen, tries, at = self._repairs.get(key, (0, 0, 0.0))
                if seen != due:
                    tries, at = 0, 0.0
                if tries >= REPAIR_ATTEMPTS or clock.monotonic() - at < 20:
                    continue
                self._repairs[key] = (due, tries + 1, clock.monotonic())
                due_jobs.append(repair(key))
            if due_jobs:
                await asyncio.gather(*due_jobs)

    # ---- outputs -------------------------------------------------------------
    async def _write(self) -> None:
        while True:
            batch = [await self.writes.get()]
            await asyncio.sleep(1)
            while not self.writes.empty() and len(batch) < 2000:
                batch.append(self.writes.get_nowait())
            try:
                await database.upsert_candles(batch)
            except Exception as exc:
                self.counters["persistence_failures"] += 1
                logger.error("Candle persistence failed: %s", type(exc).__name__)

    def _record_alert(self, result: str) -> None:
        self.counters["telegram_sent" if result == "sent" else "telegram_failed"] += 1

    async def _alerts(self) -> None:
        while True:
            try:
                await deliver_pending_alerts(self.client, self._record_alert)
                await deliver_pending_trade_events(self.client)
            except Exception:
                logger.exception("Telegram outbox worker failed; will retry")
            try:
                await asyncio.wait_for(self.alert_ready.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            self.alert_ready.clear()

    # ---- diagnostics ---------------------------------------------------------
    def healthy(self) -> bool:
        return bool(self.started and self.streamer and self.streamer.connected
                    and self.tasks and not any(t.done() for t in self.tasks)
                    and not self.stale_symbols())

    def stale_symbols(self) -> list[str]:
        """Instruments silent in market hours (none outside them)."""
        now = utcnow()
        local = now.astimezone(IST).time()
        status = self.streamer.segment_status.get("NSE_EQ") if self.streamer else None
        if not (expected_bars("NSE_EQ", now) and local.hour * 60 + local.minute < 15 * 60 + 30) \
                or (status and status != "NORMAL_OPEN"):
            return []
        stale = [symbol for key, symbol in self.symbol_by_key.items()
                 if key not in self.last_minute_at
                 or (now - self.last_minute_at[key]).total_seconds() > settings.feed_stale_seconds]
        # A few quiet names are normal; a large share means the feed is unwell.
        return sorted(stale) if len(stale) > max(2, len(self.symbol_by_key) // 5) else []

    def health(self) -> dict:
        return {
            "feed_started": self.started,
            "initializing": self.initializing,
            "startup_error": self.startup_error,
            "websocket_connected": bool(self.streamer and self.streamer.connected),
            "upstox": self.streamer.diagnostics() if self.streamer else None,
            "resolved_instruments": len(self.symbol_by_key),
            "warmed_instruments": self.warmed(),
            "unresolved_symbols": self.unresolved,
            "stale_instruments": self.stale_symbols(),
            "workers_running": sum(not t.done() for t in self.tasks),
            "queue_depth": self.queue.qsize(),
            "last_completed_candle_utc": self.last_completed_candle_at.isoformat()
            if self.last_completed_candle_at else None,
            "counters": self.counters,
        }
