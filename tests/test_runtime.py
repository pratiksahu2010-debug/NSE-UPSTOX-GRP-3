from datetime import timedelta

import httpx
import pytest

import app.engine as engine
import app.runtime as runtime_module
from app.config import settings
from app.engines import Series, scan
from app.session import FIVE
from app.telegram import TelegramError, format_message, notify
from tests.helpers import KEY, history, orb_day, orb_confirmed_day


@pytest.mark.asyncio
async def test_bar_to_signal_exactly_once(monkeypatch):
    bars = history() + orb_confirmed_day()
    now = bars[-1].start + FIVE + timedelta(seconds=5)
    published = []

    async def publish(signal, key):
        published.append(signal)
        return True

    monkeypatch.setattr(runtime_module, "publish", publish)
    monkeypatch.setattr(runtime_module, "utcnow", lambda: now)
    rt = runtime_module.MarketRuntime()
    rt.symbol_by_key = {KEY: "TEST"}
    rt.bars[KEY] = {b.start: b for b in bars[:-1]}
    await rt.accept([bars[-1]])
    await rt.accept([bars[-1]])
    assert [s.engine for s in published] == ["ORB"]


@pytest.mark.asyncio
async def test_missing_bars_detected(monkeypatch):
    bars = history() + orb_day()
    rt = runtime_module.MarketRuntime()
    rt.bars[KEY] = {b.start: b for b in bars}
    now = bars[-1].start + FIVE + timedelta(seconds=30)
    assert rt.missing_bars(KEY, now) == 0
    assert rt.missing_bars(KEY, now + FIVE) == 1


def test_gap_and_stale_bars_are_blocked():
    bars = history() + orb_confirmed_day()
    now = bars[-1].start + FIVE
    assert engine.evaluate_latest(bars, "T", now) is not None
    assert engine.evaluate_latest(bars, "T", now + timedelta(minutes=10)) is None
    assert engine.evaluate_latest(bars[:-3] + bars[-2:], "T", now) is None


@pytest.mark.asyncio
async def test_telegram_errors_never_contain_the_token(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "123:SECRET")
    monkeypatch.setattr(settings, "telegram_chat_id", "1")
    bars = history() + orb_confirmed_day()
    signal = scan(Series(bars), len(bars) - 1, "TEST")
    assert "ORB | TEST" in format_message(signal, 1)
    transport = httpx.MockTransport(lambda request: httpx.Response(400, json={"ok": False}))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(TelegramError) as error:
            await notify(client, signal, 1)
    assert "SECRET" not in str(error.value)


@pytest.mark.asyncio
async def test_repaired_gap_is_still_evaluated(monkeypatch):
    bars = history() + orb_confirmed_day()
    published = []

    async def publish(signal, key):
        published.append(signal)
        return True

    monkeypatch.setattr(runtime_module, "publish", publish)
    monkeypatch.setattr(runtime_module, "utcnow", lambda: bars[-1].start + FIVE + timedelta(seconds=30))
    rt = runtime_module.MarketRuntime()
    rt.bars[KEY] = {b.start: b for b in bars[:-4]}
    await rt.accept([bars[-1]])          # live bar arrives after a gap
    assert not published
    await rt.accept(bars[-4:])           # REST repair fills it
    assert len(published) == 1
