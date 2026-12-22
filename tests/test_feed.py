from datetime import datetime, timedelta, timezone

import upstox_client
from upstox_client.feeder.proto import MarketDataFeedV3_pb2 as pb

from app.history import parse_candles
from app.session import is_session_bar
from app.streamer import UpstoxMarketStreamer
from app.upstox_feed import Candle, ClosedFiveMinuteBuilder, extract_minute_candles

START = datetime(2026, 12, 21, 3, 45, tzinfo=timezone.utc)  # 09:15 IST


def minute(i, volume=10):
    return Candle("K", START + timedelta(minutes=i), 100, 101, 99, 100.5, volume)


def test_builder_emits_on_next_bucket():
    b = ClosedFiveMinuteBuilder()
    for i in range(5):
        assert b.on_minute(minute(i)) == []
    (out,) = b.on_minute(minute(5))
    assert (out.start, out.volume) == (START, 50)


def test_builder_flushes_on_clock_once():
    b = ClosedFiveMinuteBuilder()
    for i in range(5):
        b.on_minute(minute(i))
    assert b.flush(START + timedelta(minutes=5, seconds=2)) == []
    assert len(b.flush(START + timedelta(minutes=5, seconds=9))) == 1
    assert b.on_minute(minute(4)) == [] and b.on_minute(minute(5)) == []


def test_builder_drops_incomplete_bar():
    b = ClosedFiveMinuteBuilder()
    for i in (0, 1, 3, 4):
        b.on_minute(minute(i))
    assert b.on_minute(minute(5)) == []


def test_official_decoder_and_zero_volume():
    response = pb.FeedResponse()
    market = response.feeds["K"].fullFeed.marketFF
    for i, volume in ((1, 0), (0, 25)):
        row = market.marketOHLC.ohlc.add()
        row.interval, row.open, row.high, row.low, row.close = "I1", 100, 101, 99, 100.5
        row.vol, row.ts = volume, int((START + timedelta(minutes=i)).timestamp() * 1000)

    got = []
    streamer = UpstoxMarketStreamer("t", ["K"], got.extend)
    sdk = upstox_client.MarketDataStreamerV3(upstox_client.ApiClient(), ["K"], "full")
    sdk.on("message", streamer._on_message)
    sdk.handle_message(None, response.SerializeToString())
    assert [(c.start, c.volume) for c in got] == [(START, 25), (START + timedelta(minutes=1), 0)]


def test_bad_rows_rejected():
    row = {"interval": "I1", "ts": "x", "open": 1, "high": 1, "low": 1, "close": 1}
    assert extract_minute_candles("K", {"fullFeed": {"marketFF": {"marketOHLC": {"ohlc": [row]}}}}) == []


def test_futures_session_is_longer_than_cash():
    late = datetime(2026, 12, 21, 10, 5, tzinfo=timezone.utc)  # 15:35 IST
    assert is_session_bar("NSE_FO|1", late) and not is_session_bar("NSE_EQ|1", late)


def test_history_keeps_completed_session_bars():
    payload = {"data": {"candles": [
        ["2026-12-21T09:15:00+05:30", 1, 2, 1, 2, 10, 0],
        ["2026-12-21T15:30:00+05:30", 1, 2, 1, 2, 10, 0],  # auction
        ["2026-12-21T09:20:00+05:30", 1, 2, 1, 2, 10.5, 0],  # bad volume
    ]}}
    assert len(parse_candles(payload, "NSE_EQ|1", datetime(2026, 12, 22, tzinfo=timezone.utc))) == 1
