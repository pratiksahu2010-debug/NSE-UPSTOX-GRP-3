"""Real websocket-client against a local server: subscribe, decode, drop, reconnect."""
import asyncio
import json

import pytest
import websockets
from upstox_client.feeder.proto import MarketDataFeedV3_pb2 as pb

import app.streamer as streamer_module
from app.streamer import UpstoxAuthorizationError, UpstoxMarketStreamer, get_authorized_redirect_uri


def message():
    response = pb.FeedResponse()
    row = response.feeds["K"].fullFeed.marketFF.marketOHLC.ohlc.add()
    row.interval, row.open, row.high, row.low, row.close = "I1", 100, 101, 99, 100
    row.vol, row.ts = 5, 1797824700000
    return response.SerializeToString()


@pytest.mark.asyncio
async def test_subscribes_delivers_and_reconnects(monkeypatch):
    subscriptions, got, gaps = [], [], []

    async def handler(ws):
        subscriptions.append(json.loads(await ws.recv()))
        await ws.send(message())
        if len(subscriptions) == 1:
            await ws.close(1011)
        else:
            await ws.wait_closed()

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(streamer_module, "get_authorized_redirect_uri",
                            lambda token: f"ws://127.0.0.1:{port}")
        monkeypatch.setattr(streamer_module.random, "uniform", lambda a, b: 0.05)
        client = UpstoxMarketStreamer("t", ["K"], got.extend, lambda: gaps.append(1))
        await client.start()
        for _ in range(100):
            if len(got) >= 2:
                break
            await asyncio.sleep(0.05)
        assert client.connected
        await client.stop()

    assert len(subscriptions) == 2 and len(got) == 2 and gaps and client.reconnects == 1
    assert subscriptions[0]["method"] == "sub" and subscriptions[0]["data"]["mode"] == "full"
    assert not client.connected


def test_authorize_rejection():
    class Client:
        def __init__(self, **_): pass
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def get(self, *_, **__): return type("R", (), {"status_code": 401})()

    with pytest.raises(UpstoxAuthorizationError) as error:
        get_authorized_redirect_uri("secret", Client)
    assert "secret" not in str(error.value)
