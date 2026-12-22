import json

import asyncpg
from app.config import settings

pool = None

# This bot shares a Neon project with other NSE applications. Keep every
# object in a dedicated schema so its tables never collide with another bot's
# public.signals / public.alert_outbox tables.
DB_SCHEMA = "nse_trend_continuation_hunter"

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS nse_trend_continuation_hunter;

CREATE TABLE IF NOT EXISTS nse_trend_continuation_hunter.candles(
 instrument_key TEXT NOT NULL, candle_start TIMESTAMPTZ NOT NULL,
 open DOUBLE PRECISION NOT NULL, high DOUBLE PRECISION NOT NULL,
 low DOUBLE PRECISION NOT NULL, close DOUBLE PRECISION NOT NULL,
 volume DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(instrument_key,candle_start));

CREATE TABLE IF NOT EXISTS nse_trend_continuation_hunter.signals(
 id BIGSERIAL PRIMARY KEY, instrument_key TEXT NOT NULL, module TEXT NOT NULL,
 direction TEXT NOT NULL, score INTEGER NOT NULL, candle_time TIMESTAMPTZ NOT NULL,
 payload JSONB NOT NULL, status TEXT NOT NULL DEFAULT 'DETECTED',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 UNIQUE(instrument_key,module,direction,candle_time));

CREATE INDEX IF NOT EXISTS signals_created_idx
 ON nse_trend_continuation_hunter.signals(created_at DESC);
CREATE INDEX IF NOT EXISTS signals_symbol_cooldown_idx
 ON nse_trend_continuation_hunter.signals(instrument_key,module,direction,created_at DESC);

CREATE TABLE IF NOT EXISTS nse_trend_continuation_hunter.telegram_outbox(
 signal_id BIGINT PRIMARY KEY
   REFERENCES nse_trend_continuation_hunter.signals(id) ON DELETE CASCADE,
 status TEXT NOT NULL DEFAULT 'PENDING',
 attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 last_error TEXT,
 sent_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS telegram_outbox_pending_idx
 ON nse_trend_continuation_hunter.telegram_outbox(status,next_attempt);

-- Group 3: one alert per underlying and market event, across restarts.
ALTER TABLE nse_trend_continuation_hunter.signals ADD COLUMN IF NOT EXISTS event_key TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS signals_event_idx
 ON nse_trend_continuation_hunter.signals(instrument_key,event_key);
"""


async def init_db():
    global pool
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL missing")
    pool = await asyncpg.create_pool(
        settings.database_url,
        min_size=1,
        max_size=3,
        command_timeout=15,
        # Neon's pooled (PgBouncer) endpoint cannot reuse prepared statements.
        statement_cache_size=0,
        server_settings={"application_name": "nse_trend_continuation_hunter"},
    )
    try:
        async with pool.acquire() as connection:
            await connection.execute(SCHEMA)
    except Exception:
        await pool.close()
        pool = None
        raise


async def close_db():
    global pool
    if pool:
        await pool.close()
        pool = None


async def upsert_candles(candles):
    """Batched upsert; REST-repaired bars overwrite earlier live ones."""
    rows = [(c.instrument_key, c.start, c.open, c.high, c.low, c.close, c.volume) for c in candles]
    if not rows:
        return
    async with pool.acquire() as connection:
        await connection.executemany(
            """INSERT INTO nse_trend_continuation_hunter.candles
            (instrument_key,candle_start,open,high,low,close,volume)
            VALUES($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT(instrument_key,candle_start) DO UPDATE SET
              open=EXCLUDED.open,high=EXCLUDED.high,low=EXCLUDED.low,
              close=EXCLUDED.close,volume=EXCLUDED.volume""",
            rows,
        )


async def prune(days=60):
    """Keep a free-tier database from filling up."""
    async with pool.acquire() as connection:
        await connection.execute(
            "DELETE FROM nse_trend_continuation_hunter.candles "
            "WHERE candle_start < NOW() - make_interval(days => $1)", days)


async def insert_signal(signal, instrument_key, cooldown_minutes):
    """Persist a signal and its outbox row; None for duplicates and cooldown."""
    async with pool.acquire() as connection:
        async with connection.transaction():
            recent = await connection.fetchval(
                """SELECT EXISTS(
                    SELECT 1 FROM nse_trend_continuation_hunter.signals
                    WHERE instrument_key=$1 AND direction=$2
                    AND created_at > NOW()-($3 * INTERVAL '1 minute')
                )""",
                instrument_key, signal.direction, cooldown_minutes,
            )
            if recent:
                return None
            row = await connection.fetchrow(
                """INSERT INTO nse_trend_continuation_hunter.signals
                (instrument_key,module,direction,score,candle_time,payload,event_key)
                VALUES($1,$2,$3,$4,$5,$6::jsonb,$7)
                ON CONFLICT DO NOTHING RETURNING id""",
                instrument_key, signal.engine, signal.direction, signal.score,
                signal.candle_time, json.dumps(signal.payload()), signal.event_key,
            )
            if not row:
                return None
            signal_id = int(row["id"])
            await connection.execute(
                """INSERT INTO nse_trend_continuation_hunter.telegram_outbox(signal_id)
                VALUES($1) ON CONFLICT DO NOTHING""",
                signal_id,
            )
            return signal_id


async def pending_alerts(limit=50):
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """SELECT o.signal_id,s.payload,o.attempts
            FROM nse_trend_continuation_hunter.telegram_outbox o
            JOIN nse_trend_continuation_hunter.signals s ON s.id=o.signal_id
            WHERE o.status='PENDING' AND o.next_attempt<=NOW()
              -- candle_time is the 5m candle START; freshness must be measured
              -- from its close, otherwise every newly completed candle is already
              -- five minutes old and gets excluded before Telegram can send it.
              AND s.candle_time + INTERVAL '5 minutes' >= NOW()-INTERVAL '5 minutes'
              AND s.candle_time + INTERVAL '5 minutes' <= NOW()
            ORDER BY o.next_attempt,o.signal_id LIMIT $1""",
            limit,
        )
    return [
        {
            "signal_id": int(row["signal_id"]),
            "payload": row["payload"] if isinstance(row["payload"], dict)
                       else json.loads(row["payload"]),
            "attempts": row["attempts"],
        }
        for row in rows
    ]


async def mark_alert_sent(signal_id):
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute(
                """UPDATE nse_trend_continuation_hunter.telegram_outbox
                SET status='SENT',sent_at=NOW(),last_error=NULL WHERE signal_id=$1""",
                signal_id,
            )
            await connection.execute(
                """UPDATE nse_trend_continuation_hunter.signals
                SET status='ALERT_SENT' WHERE id=$1""",
                signal_id,
            )


async def mark_alert_failed(signal_id, error):
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute(
                """UPDATE nse_trend_continuation_hunter.telegram_outbox
                SET attempts=attempts+1,
                    next_attempt=NOW()+make_interval(
                      secs => LEAST(300.0,5.0*power(2,attempts))::double precision
                    ),
                    last_error=$2
                WHERE signal_id=$1 AND status='PENDING'""",
                signal_id, str(error)[:1000],
            )
            await connection.execute(
                """UPDATE nse_trend_continuation_hunter.signals
                SET status='ALERT_PENDING' WHERE id=$1""",
                signal_id,
            )
