"""
main.py — Bot orchestrator and CLI entry point.

Usage:
  python main.py --mode paper                          # Paper trade (default)
  python main.py --mode live                           # Live trading (requires Kite creds)
  python main.py --mode backtest --symbol RELIANCE \\
                 --from 2024-01-01 --to 2024-12-31    # Historical backtest

APScheduler drives timed events (warmup, EOD square-off, daily summary).
Graceful shutdown on CTRL+C closes all open positions before exiting.
"""

import argparse
import logging
import signal
import sys
import time
from datetime import datetime, time as dtime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

import config
from data_feed import DataFeed
from indicators import IndicatorEngine
from notifier import Notifier
from order_executor import OrderExecutor
from risk_manager import RiskManager
from signal_generator import SignalGenerator
from trade_logger import TradeLogger

# ── Logging setup ─────────────────────────────────────────────────────────────
# Two handlers: file (DEBUG) + console (INFO) for operator visibility.

def _configure_logging() -> None:
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    
    # File handler - supports all Unicode
    file_handler = logging.FileHandler(config.LOG_PATH, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(fmt))
    
    # Console handler - safe ASCII only for Windows terminal
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter(fmt))
    # Force UTF-8 on Windows console
    if hasattr(console_handler.stream, 'reconfigure'):
        console_handler.stream.reconfigure(encoding='utf-8')
    
    logging.basicConfig(level=logging.DEBUG, handlers=[file_handler, console_handler])
    
    for noisy in ("urllib3", "websocket", "apscheduler", "yfinance", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


logger = logging.getLogger(__name__)


# ── CLI argument parsing ──────────────────────────────────────────────────────

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="NSE Intraday Trading Bot")
    parser.add_argument(
        "--mode",
        choices=["live", "paper", "backtest"],
        default="paper",
        help="Execution mode (default: paper)",
    )
    parser.add_argument("--symbol", default=None, help="Symbol for backtest mode")
    parser.add_argument("--from", dest="date_from", default="2024-01-01", help="Backtest start date YYYY-MM-DD")
    parser.add_argument("--to", dest="date_to", default="2024-12-31", help="Backtest end date YYYY-MM-DD")
    return parser.parse_args()


# ── Module wiring ─────────────────────────────────────────────────────────────

def _wire_modules():
    """
    Instantiate all modules and inject dependencies.
    Returns (feed, scheduler) — the two long-running objects.
    """
    notifier = Notifier()
    trade_logger = TradeLogger()
    indicator_engine = IndicatorEngine()
    signal_gen = SignalGenerator()
    order_executor = OrderExecutor(trade_logger, notifier)
    risk_manager = RiskManager(signal_gen, notifier)
    data_feed = DataFeed(
        indicator_engine, signal_gen, risk_manager, order_executor, notifier
    )
    return data_feed, trade_logger, signal_gen, risk_manager, notifier


# ── Scheduled jobs ────────────────────────────────────────────────────────────

def _build_scheduler(
    data_feed: DataFeed,
    trade_logger: TradeLogger,
    signal_gen: SignalGenerator,
    risk_manager: RiskManager,
    notifier: Notifier,
) -> BackgroundScheduler:
    """Register all scheduled tasks and return the scheduler."""

    scheduler = BackgroundScheduler(timezone="Asia/Kolkata")

    # 9:10 AM — Warm up indicators with yesterday's data before market open.
    # This ensures EMA/RSI/ATR are properly seeded when the first live candle arrives.
    @scheduler.scheduled_job(CronTrigger(hour=9, minute=10, timezone="Asia/Kolkata"))
    def warmup():
        logger.info("Scheduled: warming up indicators...")
        if hasattr(data_feed, "_warm_up_paper"):
            import yfinance as yf
            for sym in config.INSTRUMENTS:
                data_feed._warm_up_paper(sym, yf)

    # 9:15 AM — Reset daily state (new trading day begins)
    @scheduler.scheduled_job(CronTrigger(hour=9, minute=15, timezone="Asia/Kolkata"))
    def market_open():
        logger.info("Market open — resetting daily state.")
        signal_gen.reset_daily_state()
        risk_manager.reset_daily()

    # 3:10 PM — Force-close all open positions (EOD square-off)
    @scheduler.scheduled_job(CronTrigger(hour=15, minute=10, timezone="Asia/Kolkata"))
    def eod_squareoff():
        logger.info("EOD square-off triggered.")
        for symbol in list(signal_gen.get_open_symbols()):
            pos = signal_gen.open_positions.get(symbol)
            if pos is None:
                continue
            sig = pos.signal
            trade_id = getattr(pos, "trade_id", None)
            data_feed._execute_exit(symbol, sig.entry_price, "EOD")

    # 3:30 PM — Compile and broadcast daily summary
    @scheduler.scheduled_job(CronTrigger(hour=15, minute=30, timezone="Asia/Kolkata"))
    def daily_summary():
        logger.info("Generating daily summary...")
        try:
            trades = trade_logger.get_trades_for_date()
            total = len(trades)
            winning = sum(1 for t in trades if t.get("pnl", 0) > 0)
            total_pnl = sum(t.get("pnl", 0) for t in trades)

            notifier.send_daily_summary(
                total_trades=total,
                winning_trades=winning,
                total_pnl=total_pnl,
                remaining_capital=risk_manager.current_capital,
                max_drawdown_pct=0.0,  # Simplified; track intraday peak separately if needed
            )

            from datetime import date
            trade_logger.upsert_daily_summary(
                for_date=date.today(),
                total_trades=total,
                winning_trades=winning,
                total_pnl=total_pnl,
                max_drawdown=0.0,
            )
        except Exception:
            logger.exception("daily_summary job failed.")

    return scheduler


# ── Graceful shutdown ─────────────────────────────────────────────────────────

def _register_shutdown(data_feed: DataFeed, signal_gen: SignalGenerator, scheduler: BackgroundScheduler):
    """
    Register SIGINT/SIGTERM handlers so CTRL+C closes positions cleanly
    instead of leaving them open in the broker's system.
    """
    def _shutdown(signum, frame):
        logger.info("Shutdown signal received — closing all positions...")
        for symbol in list(signal_gen.get_open_symbols()):
            pos = signal_gen.open_positions.get(symbol)
            if pos:
                data_feed._execute_exit(symbol, pos.signal.entry_price, "MANUAL")
        data_feed.stop()
        scheduler.shutdown(wait=False)
        logger.info("Bot shut down cleanly.")
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    _configure_logging()
    args = _parse_args()

    # Override paper mode based on CLI flag
    if args.mode == "live":
        config.PAPER_MODE = False
        logger.warning("LIVE MODE ACTIVATED — real orders will be placed!")
    else:
        config.PAPER_MODE = True
        logger.info("Paper mode active — no real orders will be placed.")

    # ── Backtest mode ────────────────────────────────────────────────────────
    if args.mode == "backtest":
        from backtester import Backtester
        symbol = args.symbol or config.INSTRUMENTS[0]
        bt = Backtester(symbol=symbol, start_date=args.date_from, end_date=args.date_to)
        bt.run()
        return

    # ── Live / Paper trading mode ────────────────────────────────────────────
    data_feed, trade_logger, signal_gen, risk_manager, notifier = _wire_modules()
    scheduler = _build_scheduler(data_feed, trade_logger, signal_gen, risk_manager, notifier)
    _register_shutdown(data_feed, signal_gen, scheduler)

    try:
        scheduler.start()
        logger.info("Scheduler started.")

        data_feed.start()
        logger.info("Data feed started. Bot is running. Press CTRL+C to exit.")

        # Main thread just keeps alive — all work happens in background threads
        while True:
            time.sleep(5)

    except Exception as exc:
        logger.exception("Unhandled exception in main loop.")
        notifier.send_error("main()", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
