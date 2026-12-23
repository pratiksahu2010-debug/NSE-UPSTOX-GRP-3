from app.trade_monitor import advance_trade
from tests.helpers import TODAY, bar


def pending_trade():
    signal = bar(TODAY, 3, 100, 100.2, 99.8, 100)
    return {
        "signal_time": signal.start, "status": "PENDING_ENTRY",
        "direction": "LONG", "entry": None, "stop": 99.0,
        "target1": 100.75, "target2": 101.50, "entry_time": None,
        "risk": None, "best_favourable": 0.0, "target1_notified": False,
        "symbol": "TEST", "module": "ORB",
    }


def test_trade_enters_next_bar_and_notifies_t1_once():
    state, events = advance_trade(pending_trade(), bar(TODAY, 4, 100, 100.9, 99.8, 100.7))
    assert state["status"] == "OPEN"
    assert state["entry"] == 100
    assert [event for event, _ in events] == ["ENTRY_OPENED", "T1_HIT"]
    state, events = advance_trade(state, bar(TODAY, 5, 100.7, 100.9, 100.4, 100.8))
    assert not events


def test_trade_t2_closes_trade():
    state, _ = advance_trade(pending_trade(), bar(TODAY, 4, 100, 100.2, 99.8, 100.1))
    state, events = advance_trade(state, bar(TODAY, 5, 100.1, 101.6, 100.0, 101.4))
    assert state["status"] == "CLOSED"
    assert state["exit_reason"] == "T2_HIT"
    assert [event for event, _ in events] == ["T1_HIT", "T2_HIT"]


def test_stop_has_priority_when_stop_and_target_hit_same_bar():
    state, events = advance_trade(pending_trade(), bar(TODAY, 4, 100, 101.7, 98.8, 100.5))
    assert state["status"] == "CLOSED"
    assert state["exit_reason"] == "STOP"
    assert state["exit_price"] == 99.0
    assert [event for event, _ in events] == ["ENTRY_OPENED", "STOP"]


def test_no_progress_exit_at_30_minutes():
    state, _ = advance_trade(pending_trade(), bar(TODAY, 4, 100, 100.2, 99.9, 100.1))
    for index in range(5, 10):
        state, events = advance_trade(state, bar(TODAY, index, 100.1, 100.2, 99.9, 100.0))
    assert state["exit_reason"] == "TIME_NO_PROGRESS_30M"
    assert [event for event, _ in events] == ["TIME_NO_PROGRESS_30M"]


def test_hard_time_exit_at_60_minutes_after_progress():
    state, _ = advance_trade(pending_trade(), bar(TODAY, 4, 100, 100.6, 99.9, 100.4))
    for index in range(5, 16):
        state, events = advance_trade(state, bar(TODAY, index, 100.3, 100.5, 100.1, 100.3))
    assert state["exit_reason"] == "TIME_60M"
    assert [event for event, _ in events] == ["TIME_60M"]


def test_missed_next_candle_does_not_create_late_entry():
    state, events = advance_trade(pending_trade(), bar(TODAY, 5, 100, 100.2, 99.8, 100.0))
    assert state["status"] == "MISSED"
    assert not events
