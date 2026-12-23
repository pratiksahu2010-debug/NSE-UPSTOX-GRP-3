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

CREATE TABLE IF NOT EXISTS nse_trend_continuation_hunter.trade_monitor(
 signal_id BIGINT PRIMARY KEY REFERENCES nse_trend_continuation_hunter.signals(id) ON DELETE CASCADE,
 instrument_key TEXT NOT NULL, symbol TEXT NOT NULL, module TEXT NOT NULL,
 direction TEXT NOT NULL, signal_time TIMESTAMPTZ NOT NULL,
 status TEXT NOT NULL DEFAULT 'PENDING_ENTRY',
 entry DOUBLE PRECISION, stop DOUBLE PRECISION NOT NULL,
 target1 DOUBLE PRECISION NOT NULL, target2 DOUBLE PRECISION NOT NULL,
 risk DOUBLE PRECISION, entry_time TIMESTAMPTZ,
 best_favourable DOUBLE PRECISION NOT NULL DEFAULT 0,
 target1_notified BOOLEAN NOT NULL DEFAULT FALSE,
 exit_reason TEXT, exit_price DOUBLE PRECISION,
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS trade_monitor_active_idx
 ON nse_trend_continuation_hunter.trade_monitor(instrument_key,status,signal_time);

CREATE TABLE IF NOT EXISTS nse_trend_continuation_hunter.trade_events(
 id BIGSERIAL PRIMARY KEY,
 signal_id BIGINT NOT NULL REFERENCES nse_trend_continuation_hunter.signals(id) ON DELETE CASCADE,
 event_type TEXT NOT NULL, payload JSONB NOT NULL,
 status TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt TIMESTAMPTZ NOT NULL DEFAULT NOW(), last_error TEXT,
 sent_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 UNIQUE(signal_id,event_type)
);
CREATE INDEX IF NOT EXISTS trade_events_pending_idx
 ON nse_trend_continuation_hunter.trade_events(status,next_attempt,id);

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
            await connection.execute(
                """INSERT INTO nse_trend_continuation_hunter.trade_monitor
                (signal_id,instrument_key,symbol,module,direction,signal_time,stop,target1,target2)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)
                ON CONFLICT(signal_id) DO NOTHING""",
                signal_id, instrument_key, signal.symbol, signal.engine, signal.direction,
                signal.candle_time, signal.stop, signal.target1, signal.target2,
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



async def advance_trade_bar(instrument_key, bar):
    """Advance active trades transactionally; persist state and deduplicated events."""
    from app.trade_monitor import advance_trade

    emitted = 0
    async with pool.acquire() as connection:
        async with connection.transaction():
            rows = await connection.fetch(
                """SELECT * FROM nse_trend_continuation_hunter.trade_monitor
                WHERE instrument_key=$1 AND status IN ('PENDING_ENTRY','OPEN')
                  AND signal_time < $2
                ORDER BY signal_time FOR UPDATE""",
                instrument_key, bar.start,
            )
            for row in rows:
                state, events = advance_trade(dict(row), bar)
                await connection.execute(
                    """UPDATE nse_trend_continuation_hunter.trade_monitor SET
                    status=$2,entry=$3,entry_time=$4,risk=$5,best_favourable=$6,
                    target1_notified=$7,exit_reason=$8,exit_price=$9,updated_at=NOW()
                    WHERE signal_id=$1""",
                    row["signal_id"], state["status"], state.get("entry"),
                    state.get("entry_time"), state.get("risk"),
                    state.get("best_favourable", 0), state.get("target1_notified", False),
                    state.get("exit_reason"), state.get("exit_price"),
                )
                for event_type, payload in events:
                    safe_payload = {
                        "signal_id": int(row["signal_id"]), "symbol": row["symbol"],
                        "module": row["module"], "direction": row["direction"],
                        "entry": state.get("entry"), "stop": state.get("stop"),
                        "target1": state.get("target1"), "target2": state.get("target2"),
                        "exit_price": payload.get("exit_price"),
                        "exit_reason": payload.get("exit_reason"),
                        "best_favourable": payload.get("best_favourable", 0),
                    }
                    await connection.execute(
                        """INSERT INTO nse_trend_continuation_hunter.trade_events
                        (signal_id,event_type,payload) VALUES($1,$2,$3::jsonb)
                        ON CONFLICT(signal_id,event_type) DO NOTHING""",
                        row["signal_id"], event_type, json.dumps(safe_payload),
                    )
                    emitted += 1
    return emitted


async def pending_trade_events(limit=50):
    async with pool.acquire() as connection:
        rows = await connection.fetch(
            """SELECT id,signal_id,event_type,payload,attempts
            FROM nse_trend_continuation_hunter.trade_events
            WHERE status='PENDING' AND next_attempt<=NOW()
            ORDER BY next_attempt,id LIMIT $1""", limit,
        )
    return [{
        "id": int(row["id"]), "signal_id": int(row["signal_id"]),
        "event_type": row["event_type"],
        "payload": row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"]),
        "attempts": row["attempts"],
    } for row in rows]


async def mark_trade_event_sent(event_id):
    async with pool.acquire() as connection:
        await connection.execute(
            """UPDATE nse_trend_continuation_hunter.trade_events
            SET status='SENT',sent_at=NOW(),last_error=NULL WHERE id=$1""", event_id)


async def mark_trade_event_failed(event_id, error):
    async with pool.acquire() as connection:
        await connection.execute(
            """UPDATE nse_trend_continuation_hunter.trade_events
            SET attempts=attempts+1,
                next_attempt=NOW()+make_interval(secs => LEAST(300.0,5.0*power(2,attempts))::double precision),
                last_error=$2 WHERE id=$1 AND status='PENDING'""",
            event_id, str(error)[:1000],
        )
