import asyncio
import threading
import time

import pytest

import app.main as main


class FakeRuntime:
    def __init__(self):
        self.initializing = False
        self.startup_error = None
        self.started = False
        self.start_calls = 0
        self.stop_calls = 0

    async def start(self):
        self.start_calls += 1

    async def stop(self):
        self.stop_calls += 1


@pytest.mark.asyncio
async def test_lifespan_binds_http_before_slow_database_initialization(monkeypatch):
    entered = asyncio.Event()
    runtime = FakeRuntime()

    async def slow_init_db():
        entered.set()
        await asyncio.Event().wait()

    async def close_database():
        return None

    monkeypatch.setattr(main.settings.__class__, "validate_runtime", lambda self: None)
    monkeypatch.setattr(main, "_build_runtime", lambda: runtime)
    monkeypatch.setattr(main.database, "init_db", slow_init_db)
    monkeypatch.setattr(main.database, "close_db", close_database)

    async with main.lifespan(main.app):
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert runtime.initializing is False
        assert runtime.start_calls == 0

    assert runtime.start_calls == 0
    assert runtime.stop_calls == 1


@pytest.mark.asyncio
async def test_runtime_initialization_failure_is_captured_without_crashing_lifespan(monkeypatch):
    runtime = FakeRuntime()

    async def fail_init_db():
        raise RuntimeError("database unavailable")

    async def close_database():
        return None

    monkeypatch.setattr(main.settings.__class__, "validate_runtime", lambda self: None)
    monkeypatch.setattr(main, "_build_runtime", lambda: runtime)
    monkeypatch.setattr(main.database, "init_db", fail_init_db)
    monkeypatch.setattr(main.database, "close_db", close_database)

    async with main.lifespan(main.app):
        for _ in range(10):
            if runtime.startup_error:
                break
            await asyncio.sleep(0)
        assert runtime.startup_error == "RuntimeError"
        assert runtime.initializing is False

    assert runtime.stop_calls >= 1


def test_root_supports_head_health_probe():
    assert any(
        route.path == "/" and "HEAD" in route.methods
        for route in main.app.routes
    )


@pytest.mark.asyncio
async def test_runtime_import_runs_off_event_loop(monkeypatch):
    runtime = FakeRuntime()
    build_finished = threading.Event()

    def slow_build_runtime():
        time.sleep(0.25)
        build_finished.set()
        return runtime

    async def init_database():
        return None

    async def close_database():
        return None

    monkeypatch.setattr(main.settings.__class__, "validate_runtime", lambda self: None)
    monkeypatch.setattr(main, "_build_runtime", slow_build_runtime)
    monkeypatch.setattr(main.database, "init_db", init_database)
    monkeypatch.setattr(main.database, "close_db", close_database)

    async with main.lifespan(main.app):
        await asyncio.sleep(0.01)
        assert not build_finished.is_set()
        await asyncio.wait_for(asyncio.to_thread(build_finished.wait), timeout=1)
        for _ in range(10):
            if runtime.start_calls:
                break
            await asyncio.sleep(0)

    assert runtime.start_calls == 1
    assert runtime.stop_calls == 1


@pytest.mark.asyncio
async def test_ping_returns_empty_204_response():
    response = await main.ping()
    assert response.status_code == 204
    assert response.body == b""
