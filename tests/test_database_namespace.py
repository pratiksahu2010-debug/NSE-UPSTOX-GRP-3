from app.database import DB_SCHEMA, SCHEMA


def test_database_objects_are_isolated_from_shared_public_schema():
    assert DB_SCHEMA == "nse_trend_continuation_hunter"
    assert "CREATE SCHEMA IF NOT EXISTS nse_trend_continuation_hunter" in SCHEMA
    assert "public.signals" not in SCHEMA
    assert "public.candles" not in SCHEMA


def test_bot_tables_and_foreign_key_use_dedicated_schema():
    assert "nse_trend_continuation_hunter.candles" in SCHEMA
    assert "nse_trend_continuation_hunter.signals" in SCHEMA
    assert "nse_trend_continuation_hunter.telegram_outbox" in SCHEMA
    assert "REFERENCES nse_trend_continuation_hunter.signals(id)" in SCHEMA
    assert "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()" in SCHEMA
