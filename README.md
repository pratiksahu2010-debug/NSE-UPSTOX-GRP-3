# NSE Group 3 Hunter (signal only)

Opening Discovery and Liquidity Reversal on closed 5-minute candles. No order placement.

## Engines
**ORB** - the first close beyond the 09:15-09:30 range (plus an ATR buffer), up to 11:00. Requires VWAP side, same-time-of-day RVOL >= 1.3, a close near the extreme, extension <= 1 ATR, a normal range width and >= 1R of room.

**Liquidity Sweep** (09:30-14:30) - price runs PDH/PDL, PWH/PWL, prior close, day open or a confirmed swing, reclaims it on the same or next candle, then closes beyond the reclaim candle within 3 bars. Requires >= 1.2R of room to the next PDH/PDL/PWH/PWL.

Score 0-100: B 65-79, A 80-89, A+ 90+. One alert per symbol per candle and per market event. If the engines disagree on direction, nothing is sent.

Thresholds live in `app/engines/orb.py` and `liquidity_sweep.py`. They are starting hypotheses from the Group 3 specification and have not been validated on real data.

## Data path
Upstox V3 websocket -> I1 minutes -> closed 5m bars -> engines -> Postgres outbox -> Telegram.
Anything the socket misses is refetched from the intraday candle API about 15 s after the bar closes. Warm-up loads 24 days of history plus today. The bot rebuilds itself at 08:45 IST each weekday.

Session times follow the NSE timings in force from 7 December 2026: cash 09:15-15:30, derivatives to 15:45.

## Deploy
1. Generate an **Analytics Token** (Upstox Developer Apps -> Analytics). It lasts a year and is read-only.
2. Set the variables in `.env.example` in Render. `DATABASE_URL` needs `sslmode=require`.
3. Deploy. The database upgrade is automatic and only adds a column and an index.
4. Check `/health`: `service` should be `ready` and `warmed_instruments` should match `resolved_instruments`.

Updating from the previous release: replace the whole repository contents (old files must be deleted), remove `ENABLE_MODULE_*` variables and set `MIN_SCORE=65`.

Render's free plan can sleep or restart, which loses live coverage. An always-on instance is recommended.

## Test
```bash
pip install -r requirements-dev.txt
pytest -q
```

## Backtest
Export candles (psql):
```sql
\copy (SELECT instrument_key AS symbol, candle_start AS start, open,high,low,close,volume FROM nse_trend_continuation_hunter.candles ORDER BY 1,2) TO 'candles.csv' CSV HEADER
```
```bash
python -m app.backtest candles.csv --cost-bps 10
```
Underlying only: no option premium, spread or slippage beyond the cost setting. The database holds about 60 days, so use a longer export for a meaningful test and paper trade first.

## Not included
Option contract selection (the spec allows publishing the underlying signal only) and an exchange holiday calendar (holidays are detected from the feed's market status).
