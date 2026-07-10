"""
signal_generator.py — Entry and exit signal logic.

Phase 2: Dual-strategy system with automatic regime routing.

  TRENDING (ADX > 25)   → Strategy A: EMA Crossover (momentum)
  RANGING  (ADX < 20)   → Strategy B: Bollinger Band Mean Reversion
  TRANSITION (20-25)    → No new entries, manage existing positions only

Each strategy has its own entry conditions, exit logic, and position sizing.
The check_signals() method is the single entry point — it detects regime
and routes to the appropriate strategy automatically.
"""

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Optional

import config

logger = logging.getLogger(__name__)


@dataclass
class Signal:
    """Represents a trade entry signal."""
    type: str            # "LONG" or "SHORT"
    symbol: str
    entry_price: float
    stop_loss: float
    take_profit: float
    atr: float
    shares: int
    timestamp: datetime
    strategy: str = "MOMENTUM"   # "MOMENTUM" or "MEAN_REVERSION"
    candles_open: int = 0        # Used by mean reversion time stop


@dataclass
class Position:
    """Tracks an open trade and its trailing-stop state."""
    signal: Signal
    trailing_stop: float
    trail_activated: bool = False
    candles_held: int = 0        # Incremented each candle — for mean reversion time stop


class SignalGenerator:
    """
    Dual-strategy signal generator with automatic regime detection.

    Regime routing:
      ADX > ADX_TREND_THRESHOLD (25) → Momentum / EMA crossover
      ADX < ADX_RANGE_THRESHOLD (20) → Mean reversion / Bollinger Band
      Between 20-25                  → Transition zone, no new trades
    """

    def __init__(self) -> None:
        self.open_positions: dict[str, Optional[Position]] = {}
        self.daily_trade_count: int = 0
        self.trading_halted_today: bool = False

    # ── Session reset ────────────────────────────────────────────────────────

    def reset_daily_state(self) -> None:
        self.daily_trade_count = 0
        self.trading_halted_today = False
        self.open_positions.clear()
        logger.info("SignalGenerator: daily state reset.")

    # ── Main entry point ─────────────────────────────────────────────────────

    def check_signals(self, symbol: str, ind: dict) -> Optional[Signal]:
        """
        Route to the correct strategy based on ADX regime classification.
        This is the only method the data feed needs to call.
        """
        # Universal gates — apply to ALL strategies
        if self.trading_halted_today:
            return None
        if self.daily_trade_count >= config.MAX_TRADES_PER_DAY:
            return None
        if self.open_positions.get(symbol) is not None:
            return None
        if not self._in_entry_window(ind["timestamp"]):
            return None

        adx: float = ind.get("adx") or 0

        # Regime classification and routing
        if adx >= config.ADX_TREND_THRESHOLD:
            # Strong trend detected — use momentum strategy
            logger.debug(f"[{symbol}] ADX={adx:.1f} — TRENDING regime, checking momentum signals")
            return self._check_momentum_signal(symbol, ind)

        elif adx > 0 and adx < config.ADX_RANGE_THRESHOLD:
            # Clear ranging market — use mean reversion strategy
            logger.debug(f"[{symbol}] ADX={adx:.1f} — RANGING regime, checking mean reversion signals")
            return self._check_mean_reversion_signal(symbol, ind)

        elif adx == 0:
            # ADX not yet computed (insufficient history) — skip
            return None

        else:
            # Transition zone (20-25) — sit out, no new trades
            logger.debug(f"[{symbol}] ADX={adx:.1f} — TRANSITION zone, no new trades")
            return None

    # ── Exit evaluation ──────────────────────────────────────────────────────

    def check_exits(self, symbol: str, ind: dict) -> Optional[str]:
        """
        Check exit conditions for an open position.
        Routes to momentum or mean reversion exit logic based on strategy type.
        """
        pos = self.open_positions.get(symbol)
        if pos is None:
            return None

        # Increment candle counter for time-stop tracking
        pos.candles_held += 1

        close = ind.get("close") or 0
        atr = ind.get("atr") or pos.signal.atr
        ts: datetime = ind["timestamp"]

        # EOD exit applies to ALL strategies
        if ts.time() >= time(*map(int, config.EOD_SQUARE_OFF.split(":"))):
            return "EOD"

        if pos.signal.strategy == "MOMENTUM":
            return self._check_momentum_exit(pos, close, atr, symbol)
        else:
            return self._check_mean_reversion_exit(pos, close, ind, symbol)

    # ── Strategy A: Momentum (EMA Crossover) ─────────────────────────────────

    def _check_momentum_signal(self, symbol: str, ind: dict) -> Optional[Signal]:
        """
        Original 5-condition EMA crossover strategy.
        Now only fires when ADX confirms a strong trend.
        """
        ema9      = ind.get("ema9") or 0
        ema21     = ind.get("ema21") or 0
        prev_ema9 = ind.get("prev_ema9") or 0
        prev_ema21= ind.get("prev_ema21") or 0
        vwap      = ind.get("vwap") or 0
        rsi       = ind.get("rsi") or 0
        atr       = ind.get("atr") or 0
        volume    = ind.get("volume") or 0
        volume_avg= ind.get("volume_avg") or 0
        close     = ind.get("close") or 0

        if any(v == 0 for v in [ema9, ema21, vwap, rsi, atr, volume_avg]):
            return None

        ema_cross_up   = (prev_ema9 < prev_ema21) and (ema9 > ema21)
        ema_cross_down = (prev_ema9 > prev_ema21) and (ema9 < ema21)
        volume_surge   = volume > (config.VOLUME_MULTIPLIER * volume_avg)

        if ema_cross_up and close > vwap and rsi > config.RSI_BUY_THRESHOLD and volume_surge:
            logger.info(f"[{symbol}] MOMENTUM LONG signal | close={close:.2f} RSI={rsi:.1f}")
            return self._build_momentum_signal("LONG", symbol, close, atr, ind["timestamp"])

        if ema_cross_down and close < vwap and rsi < config.RSI_SELL_THRESHOLD and volume_surge:
            logger.info(f"[{symbol}] MOMENTUM SHORT signal | close={close:.2f} RSI={rsi:.1f}")
            return self._build_momentum_signal("SHORT", symbol, close, atr, ind["timestamp"])

        return None

    def _check_momentum_exit(self, pos: Position, close: float, atr: float, symbol: str) -> Optional[str]:
        """ATR-based stop, target, and trailing stop for momentum trades."""
        sig = pos.signal

        if sig.type == "LONG":
            profit_atr = (close - sig.entry_price) / atr if atr else 0
            if profit_atr >= config.TRAILING_ATR_TRIGGER:
                new_trail = close - (config.STOP_LOSS_ATR_MULT * atr)
                if new_trail > pos.trailing_stop:
                    pos.trailing_stop = new_trail
                    pos.trail_activated = True
                    logger.debug(f"[{symbol}] Trailing stop raised to {new_trail:.2f}")
            if close <= pos.trailing_stop:
                return "STOP_HIT"
            if close >= sig.take_profit:
                return "TARGET_HIT"
        else:
            profit_atr = (sig.entry_price - close) / atr if atr else 0
            if profit_atr >= config.TRAILING_ATR_TRIGGER:
                new_trail = close + (config.STOP_LOSS_ATR_MULT * atr)
                if new_trail < pos.trailing_stop:
                    pos.trailing_stop = new_trail
                    pos.trail_activated = True
                    logger.debug(f"[{symbol}] Trailing stop lowered to {new_trail:.2f}")
            if close >= pos.trailing_stop:
                return "STOP_HIT"
            if close <= sig.take_profit:
                return "TARGET_HIT"

        return None

    def _build_momentum_signal(
        self, direction: str, symbol: str, close: float, atr: float, ts: datetime
    ) -> Signal:
        if direction == "LONG":
            stop_loss   = close - (config.STOP_LOSS_ATR_MULT * atr)
            take_profit = close + (config.TAKE_PROFIT_ATR_MULT * atr)
        else:
            stop_loss   = close + (config.STOP_LOSS_ATR_MULT * atr)
            take_profit = close - (config.TAKE_PROFIT_ATR_MULT * atr)

        shares = self._size_momentum_position(close, atr)
        return Signal(
            type=direction, symbol=symbol,
            entry_price=close, stop_loss=stop_loss, take_profit=take_profit,
            atr=atr, shares=shares, timestamp=ts, strategy="MOMENTUM",
        )

    # ── Strategy B: Mean Reversion (Bollinger Band) ───────────────────────────

    def _check_mean_reversion_signal(self, symbol: str, ind: dict) -> Optional[Signal]:
        """
        Mean reversion entry when price touches Bollinger Band extremes.

        Long  entry: price at/below lower band + RSI oversold + calm volume
        Short entry: price at/above upper band + RSI overbought + calm volume

        Volume must be CALM (not surging) because high volume at bands
        signals a breakout continuation, not a mean reversion opportunity.

        Price near VWAP confirms the stock is anchored to fair value and
        likely to revert rather than trend away.
        """
        close      = ind.get("close") or 0
        rsi        = ind.get("rsi") or 0
        atr        = ind.get("atr") or 0
        volume     = ind.get("volume") or 0
        volume_avg = ind.get("volume_avg") or 0
        vwap       = ind.get("vwap") or 0
        bb_upper   = ind.get("bb_upper") or 0
        bb_middle  = ind.get("bb_middle") or 0
        bb_lower   = ind.get("bb_lower") or 0
        bb_width   = ind.get("bb_width") or 0

        # Bail if any indicator is unavailable
        if any(v == 0 for v in [close, rsi, atr, volume_avg, bb_upper, bb_middle, bb_lower]):
            return None

        # Volume must be calm — not a breakout
        # High volume at Bollinger Band = breakout, not mean reversion
        volume_calm = volume < (config.BB_VOLUME_MAX_MULT * volume_avg)

        # Price near VWAP confirms stock hasn't broken far from fair value
        # If price is far from VWAP it may be trending, not ranging
        near_vwap = abs(close - vwap) / vwap < config.VWAP_PROXIMITY_PCT if vwap else False

        # Long entry: price at or below lower band, oversold RSI
        if (
            close <= bb_lower                       # At or below lower Bollinger Band
            and rsi < config.BB_RSI_OVERSOLD        # RSI oversold confirming weakness
            and volume_calm                         # Not a breakout move
            and near_vwap                           # Still close to fair value
        ):
            logger.info(
                f"[{symbol}] MEAN REVERSION LONG | close={close:.2f} "
                f"bb_lower={bb_lower:.2f} RSI={rsi:.1f}"
            )
            return self._build_mean_reversion_signal("LONG", symbol, close, atr, bb_middle, bb_lower, ind["timestamp"])

        # Short entry: price at or above upper band, overbought RSI
        if (
            close >= bb_upper                       # At or above upper Bollinger Band
            and rsi > config.BB_RSI_OVERBOUGHT      # RSI overbought confirming strength
            and volume_calm                         # Not a breakout move
            and near_vwap                           # Still close to fair value
        ):
            logger.info(
                f"[{symbol}] MEAN REVERSION SHORT | close={close:.2f} "
                f"bb_upper={bb_upper:.2f} RSI={rsi:.1f}"
            )
            return self._build_mean_reversion_signal("SHORT", symbol, close, atr, bb_middle, bb_upper, ind["timestamp"])

        return None

    def _check_mean_reversion_exit(
        self, pos: Position, close: float, ind: dict, symbol: str
    ) -> Optional[str]:
        """
        Mean reversion exit logic — different from momentum:

        Target: Middle Bollinger Band (price returning to mean)
                NOT an ATR multiple — in ranging markets price reverts to mean
        Stop:   1x ATR from entry — tighter than momentum (0.5% risk)
        Time:   Exit after BB_TIME_STOP_CANDLES if neither target nor stop hit
                Ranging trades should resolve within 30 minutes
        """
        sig = pos.signal
        bb_middle = ind.get("bb_middle") or sig.take_profit  # Fallback to original target

        # Time stop — exit if trade has been open too long without resolving
        # This prevents mean reversion trades from turning into overnight holds
        if pos.candles_held >= config.BB_TIME_STOP_CANDLES:
            logger.info(f"[{symbol}] Mean reversion time stop hit after {pos.candles_held} candles")
            return "TIME_STOP"

        if sig.type == "LONG":
            # Update target dynamically to current middle band
            # (middle band shifts slightly as new candles come in)
            dynamic_target = bb_middle if bb_middle > sig.entry_price else sig.take_profit
            if close >= dynamic_target:
                return "TARGET_HIT"
            if close <= pos.trailing_stop:
                return "STOP_HIT"
        else:
            dynamic_target = bb_middle if bb_middle < sig.entry_price else sig.take_profit
            if close <= dynamic_target:
                return "TARGET_HIT"
            if close >= pos.trailing_stop:
                return "STOP_HIT"

        return None

    def _build_mean_reversion_signal(
        self, direction: str, symbol: str, close: float, atr: float,
        bb_middle: float, band_touched: float, ts: datetime
    ) -> Signal:
        """
        Build a mean reversion signal.

        Stop loss: 1x ATR from entry (tighter than momentum's 1.5x)
        Take profit: Middle Bollinger Band (the mean we expect price to revert to)
        """
        if direction == "LONG":
            stop_loss   = close - (1.0 * atr)   # Tighter stop for range trades
            take_profit = bb_middle              # Target is return to mean
        else:
            stop_loss   = close + (1.0 * atr)
            take_profit = bb_middle

        shares = self._size_mean_reversion_position(close, atr)
        return Signal(
            type=direction, symbol=symbol,
            entry_price=close, stop_loss=stop_loss, take_profit=take_profit,
            atr=atr, shares=shares, timestamp=ts, strategy="MEAN_REVERSION",
        )

    # ── Position lifecycle ───────────────────────────────────────────────────

    def open_position(self, symbol: str, signal: Signal) -> None:
        self.open_positions[symbol] = Position(
            signal=signal,
            trailing_stop=signal.stop_loss,
        )
        self.daily_trade_count += 1
        logger.info(
            f"[{symbol}] Position opened: {signal.strategy} {signal.type} "
            f"@ {signal.entry_price:.2f} | stop={signal.stop_loss:.2f} target={signal.take_profit:.2f}"
        )

    def close_position(self, symbol: str) -> None:
        self.open_positions.pop(symbol, None)
        logger.info(f"[{symbol}] Position closed.")

    def get_open_symbols(self) -> list[str]:
        return [s for s, p in self.open_positions.items() if p is not None]

    # ── Position sizing ──────────────────────────────────────────────────────

    @staticmethod
    def _size_momentum_position(price: float, atr: float) -> int:
        """
        Momentum: risk 1% of capital per trade.
        Larger size because trend trades have higher win rate and bigger targets.
        """
        risk_amount    = config.CAPITAL * config.RISK_PER_TRADE_PCT
        stop_distance  = config.STOP_LOSS_ATR_MULT * atr
        if stop_distance <= 0:
            return 0
        shares = math.floor(risk_amount / stop_distance)
        max_shares = math.floor((config.CAPITAL * config.MAX_POSITION_PCT) / price)
        return max(min(shares, max_shares), 0)

    @staticmethod
    def _size_mean_reversion_position(price: float, atr: float) -> int:
        """
        Mean reversion: risk 0.5% of capital per trade (half of momentum).
        Smaller size because:
          - Ranging markets have more frequent signals (need to spread risk)
          - Stop is tighter (1x ATR vs 1.5x) so shares would be larger otherwise
          - Lower confidence per individual signal
        """
        risk_amount   = config.CAPITAL * config.MEAN_REVERSION_RISK_PCT
        stop_distance = 1.0 * atr  # Mean reversion uses 1x ATR stop
        if stop_distance <= 0:
            return 0
        shares = math.floor(risk_amount / stop_distance)
        max_shares = math.floor((config.CAPITAL * config.MAX_POSITION_PCT) / price)
        return max(min(shares, max_shares), 0)

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _in_entry_window(ts: datetime) -> bool:
        t = ts.time()
        start = time(*map(int, config.SESSION_START.split(":")))
        end   = time(*map(int, config.SESSION_END.split(":")))
        return start <= t < end
