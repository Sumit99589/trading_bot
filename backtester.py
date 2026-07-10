"""
backtester.py — Historical backtest engine.

Replays 5-minute OHLCV candles through the exact same indicator and signal
logic used in live trading, producing a realistic trade log and metrics.

Key design decisions:
  - Fills are simulated at the OPEN of the candle AFTER the signal candle
    (avoids look-ahead bias from filling on the signal candle's close).
  - Slippage of BACKTEST_SLIPPAGE_PCT is applied to every fill.
  - The same SignalGenerator + IndicatorEngine classes are reused, so
    strategy changes automatically flow through to backtests.
"""

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, date
from typing import Optional

import matplotlib
matplotlib.use("Agg")  # Non-interactive backend for server environments
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import numpy as np
import pandas as pd

import config
from indicators import IndicatorEngine
from signal_generator import SignalGenerator, Signal

logger = logging.getLogger(__name__)


@dataclass
class BacktestTrade:
    symbol: str
    direction: str
    entry_time: datetime
    entry_price: float
    exit_time: Optional[datetime] = None
    exit_price: Optional[float] = None
    shares: int = 0
    stop_loss: float = 0.0
    take_profit: float = 0.0
    atr_at_entry: float = 0.0
    pnl: float = 0.0
    pnl_pct: float = 0.0
    exit_reason: str = ""


class Backtester:
    """
    Single-symbol backtester.  For multi-symbol use, run one instance per
    symbol and aggregate results externally (or subclass to orchestrate).
    """

    def __init__(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        kite=None,  # Optional Kite client for historical data
    ) -> None:
        self.symbol = symbol
        self.start_date = start_date
        self.end_date = end_date
        self._kite = kite

        # Fresh engine instances isolated from live state
        self.ind = IndicatorEngine()
        self.sig = SignalGenerator()

        self.trades: list[BacktestTrade] = []
        self._equity_curve: list[tuple[datetime, float]] = []
        self._capital = config.CAPITAL

    # ── Main entry point ──────────────────────────────────────────────────────

    def run(self) -> dict:
        """
        Execute the backtest and return a summary dict.
        Also writes trades to a CSV and shows/saves the equity curve plot.
        """
        logger.info(f"Backtest starting: {self.symbol} {self.start_date} to {self.end_date}")

        candles = self._load_data()
        if candles.empty:
            logger.error("No data loaded — aborting backtest.")
            return {}

        self._replay(candles)
        metrics = self._compute_metrics()
        self._print_summary(metrics)
        self._save_trade_log()
        self._plot_equity_curve()
        return metrics

    # ── Data loading ──────────────────────────────────────────────────────────

    def _load_data(self) -> pd.DataFrame:
        """
        Download 5-minute OHLCV data.
        Tries Kite historical API first; falls back to yfinance.
        """
        # Try Kite API
        if self._kite:
            try:
                return self._load_kite()
            except Exception:
                logger.warning("Kite historical data failed — falling back to yfinance.")

        return self._load_yfinance()

    def _load_kite(self) -> pd.DataFrame:
        """Fetch via Kite historical_data endpoint."""
        from kiteconnect import KiteConnect
        instruments = self._kite.instruments("NSE")
        token = next(
            (i["instrument_token"] for i in instruments if i["tradingsymbol"] == self.symbol),
            None,
        )
        if not token:
            raise ValueError(f"Instrument token not found for {self.symbol}")

        data = self._kite.historical_data(
            instrument_token=token,
            from_date=self.start_date,
            to_date=self.end_date,
            interval=config.CANDLE_INTERVAL,
        )
        df = pd.DataFrame(data)
        df.rename(columns={"date": "timestamp"}, inplace=True)
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        return df.set_index("timestamp")

    def _load_yfinance(self) -> pd.DataFrame:
        """Fallback: fetch from Yahoo Finance."""
        import yfinance as yf
        ticker_sym = f"{self.symbol}.NS"
        df = yf.download(
        ticker_sym,
            start=self.start_date,
            end=self.end_date,
            interval="5m",
            progress=False,
            auto_adjust=True,
            group_by="column",   # Forces flat columns instead of MultiIndex
        )
        if df.empty:
            return df

        # Flatten MultiIndex columns that newer yfinance versions return
        # e.g. ('Close', 'RELIANCE.NS') → 'close'
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [col[0].lower() for col in df.columns]
        else:
            df.columns = [c.lower() for c in df.columns]

        df.index = df.index.tz_convert("Asia/Kolkata").tz_localize(None)
        df = df.ffill()
        return df

    # ── Replay engine ─────────────────────────────────────────────────────────

    def _replay(self, candles: pd.DataFrame) -> None:
        """
        Iterate candle-by-candle through history.

        Pending signal: when a signal fires on candle N, we record the
        signal but don't fill until candle N+1's open (next-bar fill).
        """
        pending_signal: Optional[Signal] = None
        pending_candle_ts: Optional[datetime] = None
        open_trade: Optional[BacktestTrade] = None

        candle_list = list(candles.iterrows())

        for i, (ts, row) in enumerate(candle_list):
            ts = ts if isinstance(ts, datetime) else pd.Timestamp(ts).to_pydatetime()

            candle = {
                "timestamp": ts,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
            }

            # ── Fill pending signal at this candle's open ─────────────────
            if pending_signal is not None and ts != pending_candle_ts:
                fill_price = self._apply_slippage(float(row["open"]), pending_signal.type)
                open_trade = BacktestTrade(
                    symbol=self.symbol,
                    direction=pending_signal.type,
                    entry_time=ts,
                    entry_price=fill_price,
                    shares=pending_signal.shares,
                    stop_loss=pending_signal.stop_loss,
                    take_profit=pending_signal.take_profit,
                    atr_at_entry=pending_signal.atr,
                )
                # Re-anchor stop/target to the actual fill price
                if pending_signal.type == "LONG":
                    open_trade.stop_loss = fill_price - config.STOP_LOSS_ATR_MULT * pending_signal.atr
                    open_trade.take_profit = fill_price + config.TAKE_PROFIT_ATR_MULT * pending_signal.atr
                else:
                    open_trade.stop_loss = fill_price + config.STOP_LOSS_ATR_MULT * pending_signal.atr
                    open_trade.take_profit = fill_price - config.TAKE_PROFIT_ATR_MULT * pending_signal.atr

                self.sig.open_position(self.symbol, pending_signal)
                self.sig.open_positions[self.symbol].trade_id = id(open_trade)
                pending_signal = None

            # ── Update indicators ─────────────────────────────────────────
            self.ind.update(self.symbol, candle)
            ind_data = self.ind.get_latest(self.symbol)
            if ind_data is None:
                continue

            # ── Check exits on open trade ────────────────────────────────
            if open_trade is not None:
                exit_reason = self._check_backtest_exit(open_trade, candle, ind_data)
                if exit_reason:
                    exit_price = self._get_exit_price(open_trade, candle, exit_reason)
                    exit_price = self._apply_slippage(exit_price, open_trade.direction, is_exit=True)
                    self._close_trade(open_trade, ts, exit_price, exit_reason)
                    self.sig.close_position(self.symbol)
                    open_trade = None

            # ── Check entry signal ────────────────────────────────────────
            if open_trade is None and pending_signal is None:
                signal = self.sig.check_signals(self.symbol, ind_data)
                if signal:
                    pending_signal = signal
                    pending_candle_ts = ts  # Will fill on the NEXT candle

            # Record equity each candle
            unrealised = 0.0
            if open_trade:
                price = float(row["close"])
                if open_trade.direction == "LONG":
                    unrealised = (price - open_trade.entry_price) * open_trade.shares
                else:
                    unrealised = (open_trade.entry_price - price) * open_trade.shares
            self._equity_curve.append((ts, self._capital + unrealised))

        # Close any still-open trade at the end of the data
        if open_trade is not None:
            last_ts, last_row = candle_list[-1]
            self._close_trade(open_trade, last_ts, float(last_row["close"]), "EOD")
            self.sig.close_position(self.symbol)

    def _check_backtest_exit(self, trade: BacktestTrade, candle: dict, ind_data: dict) -> Optional[str]:

        # Never exit on the same candle we entered — unrealistic
        if candle["timestamp"] == trade.entry_time:
            return None

        """Check EOD, stop, and target conditions for an open backtest trade."""
        from datetime import time as dtime

        ts: datetime = candle["timestamp"]
        close = candle["close"]
        atr = ind_data.get("atr") or trade.atr_at_entry

        # EOD
        eod = dtime(*map(int, config.EOD_SQUARE_OFF.split(":")))
        if ts.time() >= eod:
            return "EOD"

        if trade.direction == "LONG":
            if close <= trade.stop_loss:
                return "STOP_HIT"
            if close >= trade.take_profit:
                return "TARGET_HIT"
            # Trailing stop update
            profit_atr = (close - trade.entry_price) / atr if atr else 0
            if profit_atr >= config.TRAILING_ATR_TRIGGER:
                new_stop = close - config.STOP_LOSS_ATR_MULT * atr
                if new_stop > trade.stop_loss:
                    trade.stop_loss = new_stop
        else:
            if close >= trade.stop_loss:
                return "STOP_HIT"
            if close <= trade.take_profit:
                return "TARGET_HIT"
            profit_atr = (trade.entry_price - close) / atr if atr else 0
            if profit_atr >= config.TRAILING_ATR_TRIGGER:
                new_stop = close + config.STOP_LOSS_ATR_MULT * atr
                if new_stop < trade.stop_loss:
                    trade.stop_loss = new_stop

        return None

    def _get_exit_price(self, trade: BacktestTrade, candle: dict, reason: str) -> float:
        """Return a realistic exit price for a given reason."""
        if reason == "STOP_HIT":
            return trade.stop_loss
        if reason == "TARGET_HIT":
            return trade.take_profit
        return float(candle["close"])  # EOD

    @staticmethod
    def _apply_slippage(price: float, direction: str, is_exit: bool = False) -> float:
        """
        Apply a small adverse slippage to simulate real-world execution.
        Buys fill slightly higher; sells fill slightly lower.
        """
        mult = config.BACKTEST_SLIPPAGE_PCT
        if (direction == "LONG" and not is_exit) or (direction == "SHORT" and is_exit):
            return price * (1 + mult)   # Buy: slightly worse
        else:
            return price * (1 - mult)   # Sell: slightly worse

    def _close_trade(
        self, trade: BacktestTrade, exit_time: datetime, exit_price: float, reason: str
    ) -> None:
        if trade.direction == "LONG":
            pnl = (exit_price - trade.entry_price) * trade.shares
        else:
            pnl = (trade.entry_price - exit_price) * trade.shares

        trade.exit_time = exit_time
        trade.exit_price = exit_price
        trade.pnl = pnl
        trade.pnl_pct = pnl / (trade.entry_price * trade.shares) if trade.entry_price and trade.shares else 0
        trade.exit_reason = reason
        self._capital += pnl
        self.trades.append(trade)
        logger.debug(
            f"[{self.symbol}] {trade.direction} {trade.entry_price:.2f} -> {exit_price:.2f} "
            f"P&L=Rs {pnl:+,.2f} ({reason})"
        )

    # ── Metrics ───────────────────────────────────────────────────────────────

    def _compute_metrics(self) -> dict:
        if not self.trades:
            return {"message": "No trades executed."}

        pnls = [t.pnl for t in self.trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]

        total_trades = len(pnls)
        win_rate = len(wins) / total_trades if total_trades else 0
        profit_factor = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else float("inf")

        # Daily P&L for Sharpe
        daily_pnl = self._daily_pnl_series()
        sharpe = self._sharpe(daily_pnl)

        # Max drawdown from equity curve
        eq = [e for _, e in self._equity_curve]
        max_dd = self._max_drawdown(eq)

        # Best and worst days
        best_day = max(daily_pnl.items(), key=lambda x: x[1], default=(None, 0))
        worst_day = min(daily_pnl.items(), key=lambda x: x[1], default=(None, 0))

        return {
            "total_trades": total_trades,
            "win_rate_pct": round(win_rate * 100, 2),
            "profit_factor": round(profit_factor, 2),
            "sharpe_ratio": round(sharpe, 2),
            "max_drawdown_pct": round(max_dd * 100, 2),
            "total_pnl": round(sum(pnls), 2),
            "avg_win": round(sum(wins) / len(wins), 2) if wins else 0,
            "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0,
            "best_day": best_day,
            "worst_day": worst_day,
            "final_capital": round(self._capital, 2),
        }

    def _daily_pnl_series(self) -> dict[date, float]:
        daily: dict[date, float] = {}
        for t in self.trades:
            d = t.exit_time.date() if t.exit_time else t.entry_time.date()
            daily[d] = daily.get(d, 0) + t.pnl
        return daily

    @staticmethod
    def _sharpe(daily_pnl: dict) -> float:
        values = list(daily_pnl.values())
        if len(values) < 2:
            return 0.0
        arr = np.array(values)
        # Annualised Sharpe using 252 trading days
        return float(arr.mean() / arr.std() * np.sqrt(252)) if arr.std() != 0 else 0.0

    @staticmethod
    def _max_drawdown(equity: list[float]) -> float:
        if not equity:
            return 0.0
        peak = equity[0]
        max_dd = 0.0
        for val in equity:
            if val > peak:
                peak = val
            dd = (peak - val) / peak if peak else 0
            max_dd = max(max_dd, dd)
        return max_dd

    # ── Output ────────────────────────────────────────────────────────────────

    def _print_summary(self, metrics: dict) -> None:
        print("\n" + "=" * 55)
        print(f"  BACKTEST SUMMARY — {self.symbol} {self.start_date} → {self.end_date}")
        print("=" * 55)
        for k, v in metrics.items():
            print(f"  {k:<25} {v}")
        print("=" * 55 + "\n")

    def _save_trade_log(self) -> None:
        if not self.trades:
            return
        rows = [t.__dict__ for t in self.trades]
        df = pd.DataFrame(rows)
        filename = f"backtest_{self.symbol}_{self.start_date}_{self.end_date}.csv"
        df.to_csv(filename, index=False)
        logger.info(f"Trade log saved to {filename}")
        print(f"Trade log saved → {filename}")

    def _plot_equity_curve(self) -> None:
        if len(self._equity_curve) < 2:
            return
        times, equity = zip(*self._equity_curve)

        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(14, 8), sharex=True)
        fig.suptitle(f"Equity Curve — {self.symbol} {self.start_date} → {self.end_date}", fontsize=14)

        # Equity curve
        ax1.plot(times, equity, color="steelblue", linewidth=1.5, label="Portfolio Value")
        ax1.axhline(config.CAPITAL, color="grey", linestyle="--", linewidth=0.8, label="Starting Capital")
        ax1.fill_between(times, config.CAPITAL, equity, where=[e >= config.CAPITAL for e in equity],
                         alpha=0.2, color="green")
        ax1.fill_between(times, config.CAPITAL, equity, where=[e < config.CAPITAL for e in equity],
                         alpha=0.2, color="red")
        ax1.set_ylabel("Portfolio Value (₹)")
        ax1.legend()
        ax1.grid(True, alpha=0.3)

        # Drawdown
        eq_arr = np.array(equity)
        peak_arr = np.maximum.accumulate(eq_arr)
        dd_pct = (peak_arr - eq_arr) / peak_arr * 100
        ax2.fill_between(times, 0, -dd_pct, color="red", alpha=0.5)
        ax2.set_ylabel("Drawdown (%)")
        ax2.set_xlabel("Time")
        ax2.grid(True, alpha=0.3)

        ax2.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
        plt.xticks(rotation=45)
        plt.tight_layout()

        filename = f"equity_curve_{self.symbol}_{self.start_date}_{self.end_date}.png"
        plt.savefig(filename, dpi=150)
        print(f"Equity curve saved → {filename}")
        plt.close()
