"""
indicators.py — Technical indicator computation engine.

Maintains a rolling window of the last 100 candles per symbol and
recomputes all indicators on every new candle using pandas-ta.
VWAP is reset each trading day at market open (9:15 AM IST).

Phase 2 addition: Bollinger Bands for mean reversion strategy.
"""

import logging
from collections import defaultdict
from datetime import date, datetime

import numpy as np
import pandas as pd
from ta.trend import EMAIndicator, ADXIndicator
from ta.momentum import RSIIndicator
from ta.volatility import AverageTrueRange, BollingerBands  # Added BollingerBands

import config

logger = logging.getLogger(__name__)

# How many candles to keep in the rolling window.
# 100 gives enough history for ATR(14) / RSI(14) / EMA(21) / VolumeAvg(20)
# to be well-initialised without consuming excessive memory.
ROLLING_WINDOW = 100


class IndicatorEngine:
    """
    Manages per-symbol OHLCV DataFrames and computes indicators on demand.

    Thread-safety note: in production use a threading.Lock per symbol or
    route all updates through a single event loop (asyncio queue) to avoid
    race conditions when ticks arrive faster than processing.
    """

    def __init__(self) -> None:
        # symbol → pd.DataFrame with columns [open, high, low, close, volume, timestamp]
        self._candles: dict[str, pd.DataFrame] = defaultdict(self._empty_df)

        # Track the last candle date per symbol so we know when to reset VWAP.
        self._last_date: dict[str, date] = {}

        # Store the previous bar's EMA values for crossover detection.
        # Without the previous value we cannot detect the moment of crossover.
        self._prev_ema: dict[str, dict] = defaultdict(lambda: {"ema9": None, "ema21": None})

    # ── Public API ───────────────────────────────────────────────────────────

    def update(self, symbol: str, candle: dict) -> None:
        """
        Append a new closed 5-minute candle and recompute all indicators.

        candle must have keys: open, high, low, close, volume, timestamp (datetime)
        """
        try:
            df = self._candles[symbol]
            new_row = pd.DataFrame([candle]).set_index("timestamp")

            # Detect a new trading day → reset the cumulative VWAP columns.
            candle_date = candle["timestamp"].date()
            if self._last_date.get(symbol) != candle_date:
                logger.info(f"[{symbol}] New trading day {candle_date} - resetting VWAP accumulators.")
                # Drop the daily VWAP carry columns; they will be recreated below.
                for col in ("_tp_vol", "_cum_vol"):
                    if col in df.columns:
                        df.drop(columns=[col], inplace=True)
                self._last_date[symbol] = candle_date

            # Concat and keep only the last ROLLING_WINDOW rows to bound memory.
            df = pd.concat([df, new_row]).tail(ROLLING_WINDOW)
            self._candles[symbol] = df

            # Compute derived columns in-place.
            self._compute_indicators(symbol)

        except Exception:
            logger.exception(f"[{symbol}] Error in IndicatorEngine.update()")

    def get_latest(self, symbol: str) -> dict | None:
        """
        Return the most recent indicator snapshot for a symbol.

        Returns None if there are insufficient candles to compute indicators
        (typically during the first few bars at market open).
        """
        df = self._candles.get(symbol)
        if df is None or len(df) < max(config.EMA_SLOW, config.RSI_PERIOD, config.ATR_PERIOD) + 1:
            return None

        last = df.iloc[-1]
        prev = df.iloc[-2] if len(df) >= 2 else last

        # Package prev EMA values so signal_generator can do crossover detection
        # without needing direct access to the DataFrame.
        return {
            "symbol": symbol,
            "timestamp": df.index[-1],
            "open": last["open"],
            "high": last["high"],
            "low": last["low"],
            "close": last["close"],
            "volume": last["volume"],
            "ema9": last.get("ema9"),
            "ema21": last.get("ema21"),
            "prev_ema9": prev.get("ema9"),
            "prev_ema21": prev.get("ema21"),
            "vwap": last.get("vwap"),
            "rsi": last.get("rsi"),
            "atr": last.get("atr"),
            "adx": last.get("adx"),
            "volume_avg": last.get("volume_avg"),
            # ── Phase 2: Bollinger Band values for mean reversion ─────────────
            "bb_upper": last.get("bb_upper"),
            "bb_middle": last.get("bb_middle"),   # 20-SMA = mean reversion target
            "bb_lower": last.get("bb_lower"),
            "bb_width": last.get("bb_width"),     # Narrow = range, wide = breakout
        }

    # ── Internal helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _empty_df() -> pd.DataFrame:
        return pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"],
            dtype=float,
        )

    def _compute_indicators(self, symbol: str) -> None:
        """
        Compute all indicators on the current rolling window for `symbol`.
        Uses pandas-ta for EMA, RSI, ATR; manual vectorised ops for VWAP.
        """
        df = self._candles[symbol]

        # ── EMA ──────────────────────────────────────────────────────────────
        # pandas-ta returns a Series; we attach it as a column for easy access.
        if len(df) >= config.EMA_SLOW:
            df["ema9"]  = EMAIndicator(df["close"], window=config.EMA_FAST).ema_indicator()
            df["ema21"] = EMAIndicator(df["close"], window=config.EMA_SLOW).ema_indicator()
        else:
            df["ema9"] = float("nan")
            df["ema21"] = float("nan")

        # ── RSI ───────────────────────────────────────────────────────────────
        if len(df) >= config.RSI_PERIOD + 1:
            df["rsi"] = RSIIndicator(df["close"], window=config.RSI_PERIOD).rsi()
        else:
            df["rsi"] = float("nan")

        # ── ATR ───────────────────────────────────────────────────────────────
        # ATR handles the True Range calculation internally.
        if len(df) >= config.ATR_PERIOD + 1:
            df["atr"] = AverageTrueRange(
                df["high"], df["low"], df["close"], window=config.ATR_PERIOD
            ).average_true_range()
        else:
            df["atr"] = float("nan")

        # ── ADX ───────────────────────────────────────────────────────────────
        # ADX measures trend STRENGTH, not direction.
        # Above 25 = strong trend exists, below 20 = ranging market.
        # We need at least 2x the period to compute reliably.
        if len(df) >= config.ADX_PERIOD * 2:
            adx_indicator = ADXIndicator(
                df["high"], df["low"], df["close"], window=config.ADX_PERIOD
            )
            df["adx"] = adx_indicator.adx()
        else:
            df["adx"] = float("nan")

        # ── Bollinger Bands ───────────────────────────────────────────────────
        # Used by the mean reversion strategy when ADX < 20 (ranging market).
        # Upper band touch + overbought RSI = short entry
        # Lower band touch + oversold RSI  = long entry
        # Middle band (20 SMA)             = take-profit target
        # Band width narrow                = price compressed, good for mean reversion
        # Band width wide                  = breakout happening, avoid mean reversion
        if len(df) >= config.BB_PERIOD:
            bb = BollingerBands(
                df["close"],
                window=config.BB_PERIOD,
                window_dev=config.BB_STD_DEV,
            )
            df["bb_upper"]  = bb.bollinger_hband()
            df["bb_middle"] = bb.bollinger_mavg()
            df["bb_lower"]  = bb.bollinger_lband()
            # Width as % of middle band — helps confirm range vs breakout
            df["bb_width"]  = (df["bb_upper"] - df["bb_lower"]) / df["bb_middle"]
        else:
            df["bb_upper"]  = float("nan")
            df["bb_middle"] = float("nan")
            df["bb_lower"]  = float("nan")
            df["bb_width"]  = float("nan")

        # ── Volume average (SMA) ──────────────────────────────────────────────
        df["volume_avg"] = df["volume"].rolling(config.VOLUME_AVG_PERIOD).mean()

        # ── VWAP (daily, cumulative) ──────────────────────────────────────────
        # VWAP must accumulate only within the current trading day.
        # We isolate today's rows, compute cumulative sums, then write back.
        today = self._last_date.get(symbol)
        if today is not None:
            mask = df.index.date == today  # type: ignore[attr-defined]
            today_df = df.loc[mask].copy()

            typical_price = (today_df["high"] + today_df["low"] + today_df["close"]) / 3
            tp_vol = typical_price * today_df["volume"]

            cum_tp_vol = tp_vol.cumsum()
            cum_vol = today_df["volume"].cumsum()

            # Avoid division-by-zero on zero-volume candles (e.g., auction ticks)
            vwap_today = np.where(cum_vol > 0, cum_tp_vol / cum_vol, np.nan)
            df.loc[mask, "vwap"] = vwap_today

        # Persist updated df
        self._candles[symbol] = df