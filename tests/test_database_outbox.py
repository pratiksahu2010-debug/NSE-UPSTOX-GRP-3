import pytest

from app import database


class FakeConnection:
    def __init__(self):
        self.query = None
        self.args = None

    async def fetch(self, query, *args):
        self.query = query
        self.args = args
        return []


class FakeAcquire:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakePool:
    def __init__(self):
        self.connection = FakeConnection()

    def acquire(self):
        return FakeAcquire(self.connection)


@pytest.mark.asyncio
async def test_pending_alert_freshness_is_measured_from_completed_candle_close(monkeypatch):
    pool = FakePool()
    monkeypatch.setattr(database, "pool", pool)

    assert await database.pending_alerts() == []

    query = pool.connection.query
    assert "s.candle_time + INTERVAL '5 minutes' >= NOW()-INTERVAL '5 minutes'" in query
    assert "s.candle_time + INTERVAL '5 minutes' <= NOW()" in query
    assert pool.connection.args == (50,)
