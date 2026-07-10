"""
config.py — Central configuration for the NSE intraday trading bot.
All settings live here so operators can tune the bot without touching logic files.
Secrets (API keys) are loaded from .env so they are never hardcoded in source.
"""

import os
from dotenv import load_dotenv

# Load .env file from the project root (silently ignored if absent)
load_dotenv()

# ─── Paper / Live toggle ────────────────────────────────────────────────────
# Always start in PAPER_MODE. Switching to live requires --mode live CLI flag
# AND valid Kite credentials. This is a safety default.
PAPER_MODE: bool = True

# ─── Capital & Risk ─────────────────────────────────────────────────────────
CAPITAL: float = 500_000          # Starting capital in INR
RISK_PER_TRADE_PCT: float = 0.01  # 1% of capital risked per trade
DAILY_LOSS_LIMIT_PCT: float = 0.025  # Halt trading if day P&L < -2.5%
MAX_TRADES_PER_DAY: int = 3       # Hard cap on entries per calendar day
MAX_POSITION_PCT: float = 0.20    # Never put >20% of capital in one stock

# ─── Instruments ────────────────────────────────────────────────────────────
# NSE stock symbols (without -EQ suffix; added at order time)
INSTRUMENTS: list[str] = ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK",
    "SBIN", "WIPRO", "AXISBANK", "KOTAKBANK", "LT",
    "SUNPHARMA", "MARUTI", "BAJFINANCE", "TITAN", "NTPC"]
EXCHANGE: str = "NSE"

# ─── Indicator Parameters ───────────────────────────────────────────────────
EMA_FAST: int = 9
EMA_SLOW: int = 21
RSI_PERIOD: int = 14
RSI_BUY_THRESHOLD: float = 55    # RSI must be above this for LONG
RSI_SELL_THRESHOLD: float = 45   # RSI must be below this for SHORT
ATR_PERIOD: int = 14
VOLUME_MULTIPLIER: float = 1.5   # Current vol must exceed avg vol × this
VOLUME_AVG_PERIOD: int = 20      # Period for volume SMA baseline

# ─── Exit Parameters ────────────────────────────────────────────────────────
STOP_LOSS_ATR_MULT: float = 1.5   # Stop = entry ± 1.5 × ATR
TAKE_PROFIT_ATR_MULT: float = 2.5 # Target = entry ± 2.5 × ATR
TRAILING_ATR_TRIGGER: float = 1.0 # Trail once profit ≥ 1.0 × ATR

# ─── Session Times (IST, 24-hour) ──────────────────────────────────────────
SESSION_START: str = "09:30"     # Begin scanning for signals after this
SESSION_END: str = "15:00"       # Stop new entries after this
EOD_SQUARE_OFF: str = "15:10"    # Force-close all positions
MARKET_OPEN: str = "09:15"       # Used for VWAP reset timing
DAILY_SUMMARY_TIME: str = "15:30"
WARMUP_TIME: str = "09:10"       # Pre-market indicator warmup

# ─── Kite Connect credentials (from .env) ───────────────────────────────────
KITE_API_KEY: str = os.getenv("KITE_API_KEY", "")
KITE_API_SECRET: str = os.getenv("KITE_API_SECRET", "")
KITE_ACCESS_TOKEN: str = os.getenv("KITE_ACCESS_TOKEN", "")

# ─── Telegram (from .env) ───────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "")

# ─── Storage ────────────────────────────────────────────────────────────────
DB_PATH: str = "trades.db"
LOG_PATH: str = "bot.log"

# ─── Phase 1: ADX Regime Filter ─────────────────────────────────────────────
ADX_PERIOD: int = 14
ADX_TREND_THRESHOLD: float = 25.0   # Above = trending → use EMA crossover
ADX_RANGE_THRESHOLD: float = 20.0   # Below = ranging  → use mean reversion
# Between 20-25 = transition zone → no new trades

# ─── Phase 2: Mean Reversion (Bollinger Band) Strategy ──────────────────────
BB_PERIOD: int = 20                  # Bollinger Band lookback period
BB_STD_DEV: float = 2.0             # Standard deviations for upper/lower bands
BB_RSI_OVERSOLD: float = 30.0       # RSI below this → long entry in range
BB_RSI_OVERBOUGHT: float = 70.0     # RSI above this → short entry in range
BB_TIME_STOP_CANDLES: int = 6       # Exit after 6 candles (30 min) if no target/stop
BB_VOLUME_MAX_MULT: float = 1.2     # Volume must be BELOW avg×this (high vol = breakout not range)
MEAN_REVERSION_RISK_PCT: float = 0.003  # 0.3% risk per mean reversion trade (half of momentum)
VWAP_PROXIMITY_PCT: float = 0.005    # Price must be within 1% of VWAP for range entry

# ─── WebSocket reconnection ─────────────────────────────────────────────────
MAX_RECONNECT_ATTEMPTS: int = 5
RECONNECT_BASE_DELAY: float = 2.0   # seconds; doubled on each retry

# ─── Backtester ─────────────────────────────────────────────────────────────
# Slippage model: assume fill 0.05% worse than signal close price
BACKTEST_SLIPPAGE_PCT: float = 0.0005
CANDLE_INTERVAL: str = "5minute"    # Kite historical_data interval string
