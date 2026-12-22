from __future__ import annotations

from datetime import time
from urllib.parse import parse_qs, urlsplit

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# Curated liquid NSE F&O stock universe. The daily NSE/Upstox instrument master
# remains authoritative: symbols without a current cash instrument and active
# futures underlying are rejected by the resolver at startup.
DEFAULT_WATCHLIST_SYMBOLS = (
    "RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN", "INFY", "TCS", "AXISBANK", "KOTAKBANK", "INDUSINDBK", "BAJFINANCE", "BAJAJFINSV", "SHRIRAMFIN", "CHOLAFIN", "MUTHOOTFIN", "PFC", "RECLTD", "BHARTIARTL", "LT", "ADANIENT", "ADANIPORTS", "ADANIPOWER", "NTPC", "POWERGRID", "ONGC", "COALINDIA", "ITC", "HINDUNILVR", "NESTLEIND", "BRITANNIA", "TATACONSUM", "TITAN", "TRENT", "ASIANPAINT", "ULTRACEMCO", "GRASIM", "MARUTI", "M&M", "TMPV", "BAJAJ-AUTO", "EICHERMOT", "HEROMOTOCO", "TVSMOTOR", "ASHOKLEY", "SUNPHARMA", "DRREDDY", "CIPLA", "DIVISLAB", "APOLLOHOSP", "TATASTEEL", "JSWSTEEL", "HINDALCO", "VEDL", "JINDALSTEL", "BEL", "HAL", "BHEL", "SIEMENS", "ABB", "POLYCAB", "WIPRO", "TECHM", "HCLTECH", "LTM", "PERSISTENT", "CUMMINSIND", "AMBUJACEM", "COCHINSHIP", "BHARATFORG", "DLF", "GODREJCP"
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    database_url: str = ""
    upstox_access_token: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    watchlist_symbols: str = ",".join(DEFAULT_WATCHLIST_SYMBOLS)
    signal_only: bool = True
    orders_enabled: bool = False
    timezone: str = "Asia/Kolkata"
    min_score: int = Field(default=65, ge=65, le=95)
    enable_orb: bool = True
    enable_liquidity_sweep: bool = True
    orb_range_minutes: int = Field(default=15, ge=5, le=60, multiple_of=5)
    orb_cutoff: time = time(11, 0)
    feed_stale_seconds: int = Field(default=90, ge=30, le=600)
    signal_max_age_seconds: int = Field(default=120, ge=30, le=280)
    cooldown_minutes: int = Field(default=30, ge=5, le=240)
    max_symbols: int = Field(default=70, ge=1, le=100)

    @property
    def symbols(self) -> list[str]:
        return sorted({
            symbol.strip().upper()
            for symbol in self.watchlist_symbols.split(",")
            if symbol.strip()
        })[: self.max_symbols]

    def validate_runtime(self) -> None:
        if self.orders_enabled or not self.signal_only:
            raise RuntimeError(
                "Safety lock: this application is signal-only; orders must remain disabled."
            )
        if not (self.enable_orb or self.enable_liquidity_sweep):
            raise RuntimeError("At least one Group 3 engine must be enabled.")

        if self.app_env.strip().lower() != "production":
            return

        required = {
            "DATABASE_URL": self.database_url,
            "UPSTOX_ACCESS_TOKEN": self.upstox_access_token,
            "TELEGRAM_BOT_TOKEN": self.telegram_bot_token,
            "TELEGRAM_CHAT_ID": self.telegram_chat_id,
            "WATCHLIST_SYMBOLS": ",".join(self.symbols),
        }
        missing = [name for name, value in required.items() if not value.strip()]
        if missing:
            raise RuntimeError(
                "Production startup blocked; missing required settings: "
                + ", ".join(missing)
            )

        query = parse_qs(urlsplit(self.database_url).query)
        sslmode = (query.get("sslmode") or [""])[0].lower()
        if sslmode not in {"require", "verify-ca", "verify-full"}:
            raise RuntimeError(
                "Production DATABASE_URL must specify sslmode=require or stronger."
            )


settings = Settings()
settings.validate_runtime()
