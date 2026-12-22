"""Supervised Upstox Market Data Feed V3 socket on top of the official SDK.

Differences from the stock SDK streamer, all deliberate:
* uses the V3 authorize endpoint and verifies TLS (the SDK feeder disables it);
* sends websocket pings so half-open connections are detected;
* reconnects forever with jittered backoff (the SDK stops after 5 attempts);
* restarts a socket that is open but silent during market hours;
* ignores late callbacks from sockets it has already replaced.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import ssl
import threading
import time as clock
from collections.abc import Callable
from datetime import datetime, time, timezone
from typing import Any

import httpx
import upstox_client
import websocket
from upstox_client.feeder.market_data_feeder_v3 import MarketDataFeederV3

from app.session import IST
from app.upstox_feed import Candle, extract_minute_candles

logger = logging.getLogger(__name__)
AUTHORIZE_URL = "https://api.upstox.com/v3/feed/market-data-feed/authorize"
PING_INTERVAL, PING_TIMEOUT = 20, 10
SILENCE_SECONDS = 45


class UpstoxAuthorizationError(RuntimeError):
    def __init__(self, status_code: int | None, reason: str):
        self.status_code = status_code
        super().__init__(reason)


def get_authorized_redirect_uri(access_token: str, client_factory: Callable = httpx.Client) -> str:
    """Fresh single-use socket URL. Never log it."""
    with client_factory(timeout=httpx.Timeout(10.0, connect=5.0)) as client:
        response = client.get(AUTHORIZE_URL, headers={
            "Accept": "application/json", "Authorization": f"Bearer {access_token}"})
    if response.status_code != 200:
        raise UpstoxAuthorizationError(
            response.status_code,
            f"Upstox V3 authorize endpoint returned HTTP {response.status_code}")
    try:
        payload = response.json()
        uri = payload["data"]["authorized_redirect_uri"]
        valid = payload.get("status") == "success" and uri.startswith("wss://")
    except (ValueError, KeyError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise UpstoxAuthorizationError(response.status_code, "Upstox authorize response was malformed")
    return uri


class _Feeder(MarketDataFeederV3):
    def __init__(self, *args, uri: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.uri = uri

    def connect(self):
        self.ws = websocket.WebSocketApp(
            self.uri, on_open=self.on_open, on_message=self.on_message,
            on_error=self.on_error, on_close=self.on_close)
        threading.Thread(
            target=self.ws.run_forever, daemon=True, name="upstox-v3-websocket",
            kwargs={"sslopt": {"cert_reqs": ssl.CERT_REQUIRED, "check_hostname": True},
                    "ping_interval": PING_INTERVAL, "ping_timeout": PING_TIMEOUT},
        ).start()


class _Streamer(upstox_client.MarketDataStreamerV3):
    """Official decoder and subscription logic; only the transport is replaced."""

    def __init__(self, api_client, uri: str, keys: list[str]):
        super().__init__(api_client, keys, "full")
        self.uri = uri

    def connect(self):
        self.feeder = _Feeder(
            api_client=self.api_client, instrumentKeys=self.instrumentKeys, mode=self.mode,
            on_open=self.handle_open, on_message=self.handle_message,
            on_error=self.handle_error, on_close=self.handle_close, uri=self.uri)
        self.feeder.connect()


def safe_error(error: Any) -> str:
    """Status-only diagnostic: raw errors can contain the authorized URL."""
    match = re.search(r"\b(401|403|404|429|5\d\d)\b", str(error))
    return f"websocket_http_{match.group(1)}" if match else f"websocket_error_{type(error).__name__}"


class UpstoxMarketStreamer:
    def __init__(self, access_token: str, instrument_keys: list[str],
                 on_minutes: Callable[[list[Candle]], None],
                 on_gap: Callable[[], None] | None = None):
        if not access_token:
            raise ValueError("UPSTOX_ACCESS_TOKEN is required")
        keys = list(dict.fromkeys(instrument_keys))
        if not keys or len(keys) > 2000:
            raise ValueError("Between 1 and 2000 instrument keys are required")
        self.access_token = access_token
        self.instrument_keys = keys
        self._keyset = frozenset(keys)
        self.on_minutes = on_minutes
        self.on_gap = on_gap
        self.streamer = None
        self.connected = False
        self.reconnects = 0
        self.messages = 0
        self.segment_status: dict[str, str] = {}
        self._generation = 0
        self._last_message = 0.0
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._restart: asyncio.Event | None = None
        self._stopping = False
        self._auth_state = "not_checked"
        self._auth_http: int | None = None
        self._auth_at: str | None = None
        self._last_error: str | None = None

    # ---- socket callbacks (websocket thread) ---------------------------------
    def _wake(self):
        if self._loop and self._restart and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._restart.set)

    def _new_streamer(self, uri: str):
        self._generation += 1
        generation = self._generation
        config = upstox_client.Configuration()
        config.access_token = self.access_token
        streamer = _Streamer(upstox_client.ApiClient(config), uri, self.instrument_keys)
        streamer.auto_reconnect(False)

        def current(handler):
            return lambda *args: handler(*args) if generation == self._generation else None

        streamer.on("open", current(self._on_open))
        streamer.on("message", current(self._on_message))
        streamer.on("error", current(self._on_error))
        streamer.on("close", current(self._on_close))
        return streamer

    def _on_open(self, *args):
        self.connected = True
        self._last_message = clock.monotonic()
        self._last_error = None
        logger.info("Upstox V3 feed connected; subscribed=%d", len(self.instrument_keys))

    def _on_message(self, payload):
        try:
            self._last_message = clock.monotonic()
            self.messages += 1
            if not isinstance(payload, dict):
                return
            status = (payload.get("marketInfo") or {}).get("segmentStatus")
            if status:
                self.segment_status.update(status)
            minutes: list[Candle] = []
            for key, feed in (payload.get("feeds") or {}).items():
                if key in self._keyset and isinstance(feed, dict):
                    minutes.extend(extract_minute_candles(key, feed))
            if minutes:
                self.on_minutes(minutes)
        except Exception:
            logger.exception("Rejected malformed Upstox V3 market message")

    def _on_error(self, error, *args):
        self.connected = False
        self._last_error = safe_error(error)
        logger.error("Upstox V3 feed error: %s", self._last_error)
        self._wake()

    def _on_close(self, *args):
        self.connected = False
        logger.warning("Upstox V3 feed closed")
        self._wake()

    # ---- supervisor ----------------------------------------------------------
    def silent(self, now: datetime | None = None) -> bool:
        local = (now or datetime.now(timezone.utc)).astimezone(IST)
        if local.weekday() >= 5 or not time(9, 16) <= local.time() <= time(15, 29):
            return False
        status = self.segment_status.get("NSE_EQ")
        if status and status != "NORMAL_OPEN":
            return False  # holiday / halt: silence is expected
        return self.connected and clock.monotonic() - self._last_message > SILENCE_SECONDS

    async def _run_once(self) -> None:
        self._auth_state = "checking"
        uri = await asyncio.to_thread(get_authorized_redirect_uri, self.access_token)
        self._auth_state, self._auth_http = "authorized", 200
        self._auth_at = datetime.now(timezone.utc).isoformat()
        self._restart.clear()
        self.streamer = self._new_streamer(uri)
        started = clock.monotonic()
        self.streamer.connect()
        while not self._stopping and not self._restart.is_set():
            try:
                await asyncio.wait_for(self._restart.wait(), timeout=5)
            except asyncio.TimeoutError:
                if not self.connected and clock.monotonic() - started > 30:
                    self._last_error = "connect_timeout"
                    return
                if self.silent():
                    self._last_error = "silent_feed"
                    logger.error("No feed messages for %ds in market hours; reconnecting", SILENCE_SECONDS)
                    return

    def _close_socket(self):
        self._generation += 1  # mute callbacks from the old socket
        self.connected = False
        streamer, self.streamer = self.streamer, None
        if streamer and streamer.feeder and streamer.feeder.ws:
            try:
                streamer.disconnect_valid = True
                streamer.feeder.ws.close()
            except Exception:
                logger.debug("Socket close failed", exc_info=True)

    async def _supervise(self) -> None:
        delay = 2.0
        while not self._stopping:
            started = clock.monotonic()
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except UpstoxAuthorizationError as exc:
                rejected = exc.status_code in (401, 403)
                self._auth_state = "rejected" if rejected else "error"
                self._auth_http = exc.status_code
                self._auth_at = datetime.now(timezone.utc).isoformat()
                self._last_error = f"authorize_http_{exc.status_code}"
                logger.error("Upstox authorization failed: %s%s", self._last_error,
                             " (token expired or invalid)" if rejected else "")
                if rejected:
                    delay = 300.0
            except Exception as exc:
                self._last_error = f"connection_setup_{type(exc).__name__}"
                logger.error("Upstox connection setup failed: %s", self._last_error)
            self._close_socket()
            if self._stopping:
                break
            if self.on_gap:
                self.on_gap()
            if clock.monotonic() - started > 60:
                delay = 2.0
            self.reconnects += 1
            wait = delay * random.uniform(0.8, 1.2)
            logger.warning("Upstox reconnect in %.0fs", wait)
            await asyncio.sleep(wait)
            delay = min(delay * 2, 300.0 if self._auth_state == "rejected" else 60.0)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._loop = asyncio.get_running_loop()
        self._restart = asyncio.Event()
        self._task = asyncio.create_task(self._supervise(), name="upstox-v3-supervisor")

    async def stop(self) -> None:
        self._stopping = True
        self._close_socket()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def diagnostics(self) -> dict:
        return {"authorization_status": self._auth_state,
                "authorization_http_status": self._auth_http,
                "authorization_checked_at": self._auth_at,
                "last_connection_error": self._last_error,
                "reconnects": self.reconnects, "messages": self.messages,
                "segment_status": self.segment_status.get("NSE_EQ")}
