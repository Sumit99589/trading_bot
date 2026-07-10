"""
trade_logger.py — SQLite persistence for trades and daily summaries.

Schema:
  trades        — one row per trade (entry through exit)
  daily_summary — one row per calendar day, updated at session end

All DB access goes through this module so the rest of the codebase stays
decoupled from the storage layer.
"""

import logging
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Generator, Optional

import config

logger = logging.getLogger(__name__)


# ── Schema DDL ────────────────────────────────────────────────────────────────

_CREATE_TRADES = """
CREATE TABLE IF NOT EXISTS trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol       TEXT    NOT NULL,
    direction    TEXT    NOT NULL,      -- LONG or SHORT
    entry_time   TEXT    NOT NULL,
    entry_price  REAL    NOT NULL,
    exit_time    TEXT,
    exit_price   REAL,
    shares       INTEGER NOT NULL,
    stop_loss    REAL    NOT NULL,
    take_profit  REAL    NOT NULL,
    pnl          REAL,
    pnl_pct      REAL,
    exit_reason  TEXT,                 -- STOP_HIT | TARGET_HIT | EOD | DAILY_LIMIT | TIME_STOP | MANUAL
    strategy     TEXT    NOT NULL DEFAULT 'MOMENTUM'  -- MOMENTUM | MEAN_REVERSION
    atr_at_entry REAL,
    status       TEXT    NOT NULL DEFAULT 'OPEN'  -- OPEN | CLOSED
);
"""

_CREATE_DAILY = """
CREATE TABLE IF NOT EXISTS daily_summary (
    date            TEXT PRIMARY KEY,
    total_trades    INTEGER DEFAULT 0,
    winning_trades  INTEGER DEFAULT 0,
    total_pnl       REAL    DEFAULT 0.0,
    max_drawdown    REAL    DEFAULT 0.0,
    win_rate        REAL    DEFAULT 0.0
);
"""


class TradeLogger:
    """
    Thin wrapper around SQLite.  All writes use parameterised queries to
    prevent SQL injection and ensure type safety.
    """

    def __init__(self, db_path: str = config.DB_PATH) -> None:
        self.db_path = db_path
        self._init_db()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(_CREATE_TRADES)
            conn.execute(_CREATE_DAILY)
        logger.info(f"TradeLogger: database initialised at {self.db_path}")

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager that commits on success, rolls back on exception."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row  # Allow dict-like access to rows
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            logger.exception("TradeLogger: database error — rolled back.")
            raise
        finally:
            conn.close()

    # ── Trade CRUD ────────────────────────────────────────────────────────────

    def log_trade(
        self,
        symbol: str,
        direction: str,
        entry_time: datetime,
        entry_price: float,
        shares: int,
        stop_loss: float,
        take_profit: float,
        atr_at_entry: float,
        strategy: str = "MOMENTUM",
    ) -> int:
        """
        Insert a new OPEN trade record and return its auto-assigned id.
        Called immediately on order fill / paper fill.
        strategy: "MOMENTUM" or "MEAN_REVERSION"
        """
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO trades
                    (symbol, direction, entry_time, entry_price, shares,
                     stop_loss, take_profit, atr_at_entry, strategy, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
                """,
                (
                    symbol,
                    direction,
                    entry_time.isoformat(),
                    entry_price,
                    shares,
                    stop_loss,
                    take_profit,
                    atr_at_entry,
                    strategy,
                ),
            )
        trade_id = cursor.lastrowid
        logger.info(f"TradeLogger: logged trade id={trade_id} {direction} {symbol}")
        return trade_id

    def update_trade(
        self,
        trade_id: int,
        exit_time: datetime,
        exit_price: float,
        pnl: float,
        pnl_pct: float,
        exit_reason: str,
    ) -> None:
        """
        Update a trade record when the position is closed.
        """
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE trades
                SET exit_time  = ?,
                    exit_price = ?,
                    pnl        = ?,
                    pnl_pct    = ?,
                    exit_reason= ?,
                    status     = 'CLOSED'
                WHERE id = ?
                """,
                (
                    exit_time.isoformat(),
                    exit_price,
                    pnl,
                    pnl_pct,
                    exit_reason,
                    trade_id,
                ),
            )
        logger.info(
            f"TradeLogger: closed trade id={trade_id} | "
            f"P&L ₹{pnl:+,.2f} ({pnl_pct:+.2%}) | reason={exit_reason}"
        )

    # ── Queries ───────────────────────────────────────────────────────────────

    def get_daily_pnl(self, for_date: Optional[date] = None) -> float:
        """Return total realised P&L for a calendar day (default: today)."""
        day = (for_date or date.today()).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(pnl), 0) FROM trades WHERE DATE(entry_time) = ? AND status='CLOSED'",
                (day,),
            ).fetchone()
        return float(row[0]) if row else 0.0

    def get_open_positions(self) -> list[dict]:
        """Return all currently open trade records."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trades WHERE status = 'OPEN'"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_trades_for_date(self, for_date: Optional[date] = None) -> list[dict]:
        """Return all closed trades for a given day."""
        day = (for_date or date.today()).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM trades WHERE DATE(entry_time) = ? AND status='CLOSED'",
                (day,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ── Daily summary ─────────────────────────────────────────────────────────

    def upsert_daily_summary(
        self,
        for_date: date,
        total_trades: int,
        winning_trades: int,
        total_pnl: float,
        max_drawdown: float,
    ) -> None:
        """
        Persist (or overwrite) the day's summary.  Called at 3:30 PM.
        win_rate is derived here to avoid passing redundant data.
        """
        win_rate = (winning_trades / total_trades) if total_trades else 0.0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_summary
                    (date, total_trades, winning_trades, total_pnl, max_drawdown, win_rate)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    total_trades   = excluded.total_trades,
                    winning_trades = excluded.winning_trades,
                    total_pnl      = excluded.total_pnl,
                    max_drawdown   = excluded.max_drawdown,
                    win_rate       = excluded.win_rate
                """,
                (for_date.isoformat(), total_trades, winning_trades, total_pnl, max_drawdown, win_rate),
            )
        logger.info(f"TradeLogger: daily summary saved for {for_date}")
