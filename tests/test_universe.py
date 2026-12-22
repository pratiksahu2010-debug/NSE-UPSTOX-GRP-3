from app.config import DEFAULT_WATCHLIST_SYMBOLS, Settings


def test_default_universe_has_exactly_70_unique_symbols():
    assert len(DEFAULT_WATCHLIST_SYMBOLS) == 70
    assert len(set(DEFAULT_WATCHLIST_SYMBOLS)) == 70
    assert "LTM" in DEFAULT_WATCHLIST_SYMBOLS
    assert "LTIM" not in DEFAULT_WATCHLIST_SYMBOLS
    assert "COCHINSHIP" in DEFAULT_WATCHLIST_SYMBOLS
    assert "ACC" not in DEFAULT_WATCHLIST_SYMBOLS
    assert set(("RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN", "INFY", "TCS")) <= set(
        DEFAULT_WATCHLIST_SYMBOLS
    )


def test_settings_default_to_70_symbols():
    cfg = Settings(_env_file=None)
    assert cfg.max_symbols == 70
    assert len(cfg.symbols) == 70


def test_max_symbols_can_deliberately_reduce_universe():
    cfg = Settings(_env_file=None, max_symbols=16)
    assert len(cfg.symbols) == 16


def test_custom_watchlist_is_deduplicated_and_normalized():
    cfg = Settings(
        _env_file=None,
        watchlist_symbols="reliance, HDFCBANK,RELIANCE, infy ",
    )
    assert cfg.symbols == ["HDFCBANK", "INFY", "RELIANCE"]
