from app.engines import Series, scan
from app.engines import liquidity_sweep, orb
from tests.helpers import history, orb_day, orb_confirmed_day, sweep_day, wide_history


def last(bars):
    series = Series(bars)
    return series, len(bars) - 1


def test_orb_requires_second_candle_acceptance():
    signals = orb.evaluate(*last(history() + orb_confirmed_day()), "T")
    assert [s.direction for s in signals] == ["LONG"]
    s = signals[0]
    assert s.stop < s.entry < s.target1 < s.target2 < s.target3
    risk = s.entry - s.stop
    assert round((s.target1 - s.entry) / risk, 2) == 0.75
    assert round((s.target2 - s.entry) / risk, 2) == 1.50
    assert round((s.target3 - s.entry) / risk, 2) == 2.00
    assert s.event_key == "ORB:2026-12-21:LONG"
    assert "hold" in s.event


def test_orb_rejects_weak_volume():
    assert orb.evaluate(*last(history() + orb_confirmed_day(volume=900)), "T") == []


def test_orb_rejects_failed_acceptance():
    from tests.helpers import TODAY, bar
    bars = history() + orb_day() + [bar(TODAY, 4, 102.30, 102.35, 101.65, 101.80, 2600)]
    assert orb.evaluate(*last(bars), "T") == []


def test_orb_rejects_wick_only_breakout():
    from tests.helpers import TODAY, bar
    opening = orb_day()
    opening[3] = bar(TODAY, 3, 101.50, 102.70, 101.40, 101.85, 4000)
    bars = history() + opening + [bar(TODAY, 4, 101.85, 102.0, 101.70, 101.90, 2600)]
    assert orb.evaluate(*last(bars), "T") == []


def test_orb_fires_once_not_on_continuation():
    from tests.helpers import TODAY, bar
    bars = history() + orb_confirmed_day() + [bar(TODAY, 5, 102.60, 103.0, 102.5, 102.9, 3000)]
    assert orb.evaluate(*last(bars), "T") == []


def test_sweep_short_after_previous_day_high():
    signals = liquidity_sweep.evaluate(*last(wide_history() + sweep_day()), "T")
    assert [s.direction for s in signals] == ["SHORT"]
    s = signals[0]
    assert "PWH" in s.event or "PDH" in s.event
    assert s.stop > 102.6 > s.entry > s.target1 > s.target2 > s.target3


def test_sweep_needs_reclaim():
    bars = wide_history() + sweep_day(reclaim_close=102.5)
    assert liquidity_sweep.evaluate(*last(bars), "T") == []


def test_sweep_waits_for_trigger():
    assert liquidity_sweep.evaluate(*last((wide_history() + sweep_day())[:-1]), "T") == []


def test_no_lookahead():
    """Backtest (full series) and live (truncated series) must agree."""
    bars = wide_history() + sweep_day()
    full = Series(bars + orb_day())
    i = len(bars) - 1
    live = scan(Series(bars), i, "T")
    replay = scan(full, i, "T")
    assert live is not None and replay is not None
    assert (live.event_key, live.score, live.stop) == (replay.event_key, replay.score, replay.stop)


def test_quiet_market_is_silent():
    bars = history(14)
    series = Series(bars)
    assert all(scan(series, i, "T") is None for i in range(500, len(bars)))


def test_payload_round_trip():
    s = scan(*last(history() + orb_confirmed_day()), "T")
    assert type(s).from_payload(s.payload()) == s


def test_backtest_replays_engines():
    from app.backtest import report, run
    from tests.helpers import TODAY, bar
    bars = history() + orb_confirmed_day() + [bar(TODAY, i, 103.0, 105.0, 102.8, 104.8) for i in range(5, 8)]
    trades = run({"T": bars})
    assert [t["reason"] for t in trades] == ["TARGET2"]
    assert report(trades)["all"]["trades"] == 1


def test_backtest_enforces_short_holding_window():
    from app.backtest import simulate
    from tests.helpers import TODAY, bar
    signal = orb.evaluate(*last(history() + orb_confirmed_day()), "T")[0]
    prefix = history() + orb_confirmed_day()
    flat = [bar(TODAY, i, 102.60, 102.70, 102.50, 102.60, 1000) for i in range(5, 18)]
    series = Series(prefix + flat)
    result = simulate(signal, series, len(prefix) - 1, cost_bps=0)
    assert result is not None
    trade, _ = result
    assert trade["reason"] == "TIME_NO_PROGRESS_30M"
    assert trade["hold_minutes"] == 30


def test_backtest_hard_exits_by_60_minutes():
    from app.backtest import simulate
    from tests.helpers import TODAY, bar
    signal = orb.evaluate(*last(history() + orb_confirmed_day()), "T")[0]
    prefix = history() + orb_confirmed_day()
    flat = [bar(TODAY, i, 102.60, 102.70, 102.50, 102.60, 1000) for i in range(5, 20)]
    series = Series(prefix + flat)
    result = simulate(signal, series, len(prefix) - 1, cost_bps=0, min_progress_r=0)
    assert result is not None
    trade, _ = result
    assert trade["reason"] == "TIME_60M"
    assert trade["hold_minutes"] == 60