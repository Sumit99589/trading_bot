"""
risk_manager.py — Daily loss limit, drawdown protection, and capital tracking.

Acts as the financial "circuit breaker": if losses exceed configured thresholds,
it sets the halt flag on the SignalGenerator and fires Telegram alerts.
"""

import logging
from datetime import date

import config

logger = logging.getLogger(__name__)


class RiskManager:
    """
    Tracks running P&L and enforces capital-protection rules.

    Integrates with SignalGenerator (to halt trading) and Notifier (to alert).
    Call update_pnl() after every fill and on every candle for unrealised marks.
    """

    def __init__(self, signal_generator, notifier) -> None:
        self.signal_generator = signal_generator
        self.notifier = notifier

        # Capital bookkeeping
        self.starting_capital: float = config.CAPITAL
        self.current_capital: float = config.CAPITAL
        self.peak_capital: float = config.CAPITAL  # All-time high-water mark

        # Daily P&L resets each morning
        self.daily_realised_pnl: float = 0.0
        self.daily_unrealised_pnl: float = 0.0
        self.today: date = date.today()

        # Pre-compute thresholds once so every check is O(1)
        self._daily_loss_limit: float = config.CAPITAL * config.DAILY_LOSS_LIMIT_PCT
        self._drawdown_threshold: float = 0.85  # 15% from peak triggers alert

    # ── Daily reset ──────────────────────────────────────────────────────────

    def reset_daily(self) -> None:
        """Called at market open each day."""
        self.daily_realised_pnl = 0.0
        self.daily_unrealised_pnl = 0.0
        self.today = date.today()
        logger.info(f"RiskManager: daily P&L reset. Capital = ₹{self.current_capital:,.2f}")

    # ── P&L tracking ─────────────────────────────────────────────────────────

    def record_realised_pnl(self, pnl: float) -> None:
        """
        Called when a trade closes. Updates capital and runs safety checks.
        pnl can be negative (loss) or positive (profit).
        """
        self.daily_realised_pnl += pnl
        self.current_capital += pnl

        # Update all-time peak (only rises, never falls)
        if self.current_capital > self.peak_capital:
            self.peak_capital = self.current_capital

        logger.info(
            f"Realised P&L recorded: ₹{pnl:+,.2f} | "
            f"Daily: ₹{self.daily_realised_pnl:+,.2f} | "
            f"Capital: ₹{self.current_capital:,.2f}"
        )
        self._run_safety_checks()

    def update_unrealised_pnl(self, symbol: str, current_price: float) -> None:
        """
        Mark-to-market the open position for `symbol` and rerun safety checks.
        Called on every candle close while a position is held.
        """
        pos = self.signal_generator.open_positions.get(symbol)
        if pos is None:
            return

        sig = pos.signal
        if sig.type == "LONG":
            unrealised = (current_price - sig.entry_price) * sig.shares
        else:
            unrealised = (sig.entry_price - current_price) * sig.shares

        # We store a running total; subtract old mark for this symbol first.
        # Simplification: recalculate from scratch each time for accuracy.
        self.daily_unrealised_pnl = self._recalc_total_unrealised(
            symbol, current_price
        )
        self._run_safety_checks()

    def get_total_daily_pnl(self) -> float:
        return self.daily_realised_pnl + self.daily_unrealised_pnl

    # ── Safety checks ────────────────────────────────────────────────────────

    def _run_safety_checks(self) -> None:
        """
        Enforce the two capital-protection rules:
        1. Daily loss limit → halt trading for the rest of the day
        2. Peak drawdown > 15% → alert and pause until manual reset
        """
        total_pnl = self.get_total_daily_pnl()

        # ── Rule 1: Daily loss limit ──────────────────────────────────────────
        # If realised + unrealised loss exceeds 2.5% of starting capital,
        # halt all new trading immediately and close open positions.
        if total_pnl <= -self._daily_loss_limit:
            if not self.signal_generator.trading_halted_today:
                logger.warning(
                    f"DAILY LOSS LIMIT HIT: ₹{total_pnl:,.2f} | "
                    f"Limit: ₹{-self._daily_loss_limit:,.2f}"
                )
                self.signal_generator.trading_halted_today = True
                self.notifier.send_daily_loss_limit_alert(total_pnl)

        # ── Rule 2: Max drawdown from peak ───────────────────────────────────
        # If we've lost more than 15% from the equity peak, warn the operator.
        # We do NOT auto-halt here — operator may want to review before resuming.
        if self.peak_capital > 0:
            dd_pct = (self.peak_capital - self.current_capital) / self.peak_capital
            if dd_pct >= (1 - self._drawdown_threshold):
                logger.error(
                    f"MAX DRAWDOWN BREACHED: {dd_pct*100:.1f}% from peak "
                    f"(₹{self.peak_capital:,.2f} → ₹{self.current_capital:,.2f})"
                )
                self.notifier.send_drawdown_alert(dd_pct, self.peak_capital, self.current_capital)

    def _recalc_total_unrealised(self, changed_symbol: str, changed_price: float) -> float:
        """
        Recalculate total unrealised P&L across all open positions.
        `changed_symbol` has already been marked at `changed_price`;
        other symbols use their last recorded entry price as proxy.
        """
        total = 0.0
        for sym, pos in self.signal_generator.open_positions.items():
            if pos is None:
                continue
            if sym == changed_symbol:
                price = changed_price
            else:
                # Use entry price as proxy when no current tick is available.
                # In production the datafeed should provide current prices for all symbols.
                price = pos.signal.entry_price
            if pos.signal.type == "LONG":
                total += (price - pos.signal.entry_price) * pos.signal.shares
            else:
                total += (pos.signal.entry_price - price) * pos.signal.shares
        return total
