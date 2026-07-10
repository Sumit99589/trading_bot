"""
data_feed.py — Market data ingestion and 5-minute candle aggregation.

Live mode:  Connects to Zerodha Kite WebSocket (KiteTicker), aggregates
            ticks into 5-min OHLCV candles, calls indicators + signals on close.

Paper mode: Falls back to yfinance for historical replay or EOD data when
            no Kite credentials are available.

Reconnection: Exponential back-off up to MAX_RECONNECT_ATTEMPTS retries.
"""

import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Callable, Optional

import pandas as pd

import config

logger = logging.getLogger(__name__)

# ── Candle state ──────────────────────────────────────────────────────────────

class _CandleBuilder:
    """
    Accumulates ticks within a 5-minute window into a single OHLCV candle.

    When a tick arrives in a new 5-minute bucket we:
      1. Emit the completed previous candle.
      2. Start a fresh bucket with the new tick.
    """

    def __init__(self) -> None:
        self._buckets: dict[str, dict] = {}

    def add_tick(self, symbol: str, tick: dict, on_close: Callable) -> None:
        """
        tick must have: last_price, timestamp (datetime), volume (cumulative daily)
        on_close is called with (symbol, ohlcv_dict) when a candle completes.
        """
        price: float = tick["last_price"]
        ts: datetime = tick.get("timestamp", datetime.now())
        volume: float = tick.get("volume_traded", 0)

        # Snap timestamp to the current 5-minute bucket
        bucket_ts = self._bucket_start(ts)

        existing = self._buckets.get(symbol)

        if existing is None:
            # First tick ever for this symbol
            self._buckets[symbol] = self._new_bucket(bucket_ts, price, volume)
            return

        if bucket_ts != existing["timestamp"]:
            # New bucket → emit the completed candle first
            completed = existing.copy()
            on_close(symbol, completed)
            # Start fresh
            self._buckets[symbol] = self._new_bucket(bucket_ts, price, volume)
        else:
            # Same bucket → update OHLCV
            existing["high"] = max(existing["high"], price)
            existing["low"] = min(existing["low"], price)
            existing["close"] = price
            # Volume field from Kite is cumulative for the day.
            # Candle volume = current cumulative − cumulative at bucket start.
            existing["volume"] = max(volume - existing.get("_vol_start", 0), 0)

    @staticmethod
    def _bucket_start(ts: datetime) -> datetime:
        """Round down to the nearest 5-minute boundary."""
        minutes = (ts.minute // 5) * 5
        return ts.replace(minute=minutes, second=0, microsecond=0)

    @staticmethod
    def _new_bucket(bucket_ts: datetime, price: float, cumulative_vol: float) -> dict:
        return {
            "timestamp": bucket_ts,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 0,              # Will be updated on next tick
            "_vol_start": cumulative_vol,  # Baseline for delta calculation
        }


# ── Token lookup helpers ──────────────────────────────────────────────────────

def _fetch_instrument_tokens(kite, symbols: list[str]) -> dict[str, int]:
    """
    Resolve NSE equity symbols → Kite instrument tokens.
    Tokens are required for WebSocket subscription.
    Results are cached to avoid repeated API calls.
    """
    try:
        instruments = kite.instruments("NSE")
        token_map: dict[str, int] = {}
        for row in instruments:
            if row["tradingsymbol"] in symbols:
                token_map[row["tradingsymbol"]] = row["instrument_token"]
        logger.info(f"Resolved tokens: {token_map}")
        return token_map
    except Exception:
        logger.exception("Failed to fetch instrument tokens.")
        return {}


# ── Main DataFeed class ───────────────────────────────────────────────────────

class DataFeed:
    """
    Manages the live WebSocket connection or paper-mode data replay.

    Usage:
        feed = DataFeed(indicator_engine, signal_generator, risk_manager,
                        order_executor, notifier)
        feed.start()   # blocks (runs in background thread)
        feed.stop()
    """

    def __init__(
        self,
        indicator_engine,
        signal_generator,
        risk_manager,
        order_executor,
        notifier,
    ) -> None:
        self.ind = indicator_engine
        self.sig = signal_generator
        self.risk = risk_manager
        self.exe = order_executor
        self.notifier = notifier

        self._candle_builder = _CandleBuilder()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._reconnect_count = 0

        # Used in paper mode to map synthetic ticks
        self._paper_data: dict[str, pd.DataFrame] = {}

    # ── Public interface ──────────────────────────────────────────────────────

    def start(self) -> None:
        self._running = True
        if config.PAPER_MODE or not all([config.KITE_API_KEY, config.KITE_ACCESS_TOKEN]):
            logger.info("DataFeed: starting in PAPER / yfinance mode.")
            self._thread = threading.Thread(target=self._paper_loop, daemon=True)
        else:
            logger.info("DataFeed: starting Kite WebSocket feed.")
            self._thread = threading.Thread(target=self._live_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        logger.info("DataFeed: stop requested.")

    # ── Candle close handler (shared by live and paper modes) ─────────────────

    def _on_candle_close(self, symbol: str, candle: dict) -> None:
        """
        Called every time a 5-minute candle completes.

        Order of operations:
          1. Update indicators (appends candle, recomputes all signals)
          2. Check exits on any open positions
          3. Check new entry signals
        """
        try:
            # Strip internal tracking keys before passing to indicators
            clean = {k: v for k, v in candle.items() if not k.startswith("_")}
            self.ind.update(symbol, clean)
            ind_data = self.ind.get_latest(symbol)
            if ind_data is None:
                return  # Not enough history yet

            # ── Check exits first (priority over new entries) ──────────────
            exit_reason = self.sig.check_exits(symbol, ind_data)
            if exit_reason:
                self._execute_exit(symbol, ind_data["close"], exit_reason)

            # ── Update unrealised P&L for risk monitoring ──────────────────
            self.risk.update_unrealised_pnl(symbol, ind_data["close"])

            # ── Check for new entry signal ─────────────────────────────────
            signal = self.sig.check_signals(symbol, ind_data)
            if signal:
                self._execute_entry(signal, ind_data)

        except Exception as exc:
            logger.exception(f"[{symbol}] Error in _on_candle_close.")
            self.notifier.send_error(f"_on_candle_close:{symbol}", exc)

    def _execute_entry(self, signal, ind_data: dict) -> None:
        """Submit entry order, update positions, send alert."""
        trade_id = self.exe.execute_entry(signal)
        if trade_id is not None:
            self.sig.open_position(signal.symbol, signal)
            # Store trade_id on the Position for exit lookup
            self.sig.open_positions[signal.symbol].trade_id = trade_id
            capital_at_risk = signal.shares * signal.atr * config.STOP_LOSS_ATR_MULT
            self.notifier.send_trade_entry(signal, capital_at_risk)

    def _execute_exit(self, symbol: str, close_price: float, exit_reason: str) -> None:
        """Submit exit order, close position, record P&L, send alert."""
        pos = self.sig.open_positions.get(symbol)
        if pos is None:
            return

        trade_id = getattr(pos, "trade_id", None)
        sig = pos.signal

        fill_price = self.exe.execute_exit(
            trade_id=trade_id,
            symbol=symbol,
            direction=sig.type,
            shares=sig.shares,
            entry_price=sig.entry_price,
            exit_price=close_price,
            exit_reason=exit_reason,
        )
        # Calculate and record realised P&L
        if sig.type == "LONG":
            pnl = (fill_price - sig.entry_price) * sig.shares
        else:
            pnl = (sig.entry_price - fill_price) * sig.shares
        pnl_pct = pnl / (sig.entry_price * sig.shares) if sig.entry_price and sig.shares else 0

        self.risk.record_realised_pnl(pnl)
        self.sig.close_position(symbol)

        self.notifier.send_trade_exit(
            symbol=symbol,
            direction=sig.type,
            entry_price=sig.entry_price,
            exit_price=fill_price,
            pnl=pnl,
            pnl_pct=pnl_pct,
            exit_reason=exit_reason,
            shares=sig.shares,
        )

    # ── Live WebSocket loop ───────────────────────────────────────────────────

    def _live_loop(self) -> None:
        """
        Connects to KiteTicker, subscribes to configured instruments,
        and pumps ticks into the candle builder.
        """
        from kiteconnect import KiteConnect, KiteTicker

        kite = KiteConnect(api_key=config.KITE_API_KEY)
        kite.set_access_token(config.KITE_ACCESS_TOKEN)

        token_map = _fetch_instrument_tokens(kite, config.INSTRUMENTS)
        rev_map = {v: k for k, v in token_map.items()}  # token → symbol
        tokens = list(token_map.values())

        def on_ticks(ws, ticks):
            for tick in ticks:
                symbol = rev_map.get(tick["instrument_token"])
                if symbol:
                    self._candle_builder.add_tick(symbol, tick, self._on_candle_close)

        def on_connect(ws, response):
            logger.info("KiteTicker connected. Subscribing...")
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)
            self._reconnect_count = 0  # Reset on successful connect

        def on_close(ws, code, reason):
            logger.warning(f"KiteTicker disconnected: {code} {reason}")
            self._handle_reconnect(ws)

        def on_error(ws, code, reason):
            logger.error(f"KiteTicker error: {code} {reason}")

        ticker = KiteTicker(config.KITE_API_KEY, config.KITE_ACCESS_TOKEN)
        ticker.on_ticks = on_ticks
        ticker.on_connect = on_connect
        ticker.on_close = on_close
        ticker.on_error = on_error

        # reconnect=True enables KiteTicker's own reconnect; we also add ours
        ticker.connect(threaded=True, reconnect=True)

        # Keep this thread alive until stop() is called
        while self._running:
            time.sleep(1)

        ticker.close()

    def _handle_reconnect(self, ws) -> None:
        """
        Exponential back-off reconnection.
        After MAX_RECONNECT_ATTEMPTS, alerts operator and gives up.
        """
        if self._reconnect_count >= config.MAX_RECONNECT_ATTEMPTS:
            logger.critical("Max reconnection attempts reached. Giving up.")
            self.notifier.send_message("🚨 WebSocket max reconnection attempts reached. Manual restart needed.")
            return

        delay = config.RECONNECT_BASE_DELAY ** (self._reconnect_count + 1)
        self._reconnect_count += 1
        logger.info(f"Reconnecting in {delay:.0f}s (attempt {self._reconnect_count})...")
        time.sleep(delay)
        # KiteTicker handles the actual reconnect internally when reconnect=True

    # ── Paper mode (yfinance replay) ──────────────────────────────────────────

    def _paper_loop(self) -> None:
        """
        Fetches recent 5-minute OHLCV data from yfinance and replays
        candle-by-candle at a compressed rate so the whole engine exercises.

        In true paper trading (live market hours) this loop fetches the
        latest intraday bars every 5 minutes and processes any new candles.
        """
        import yfinance as yf

        # On startup, warm up indicators with the last 5 days of 5-min data
        logger.info("Paper mode: warming up indicators from yfinance...")
        for symbol in config.INSTRUMENTS:
            self._warm_up_paper(symbol, yf)

        # Now enter the live polling loop: every 5 min, fetch and process new data
        last_processed: dict[str, datetime] = {}

        while self._running:
            for symbol in config.INSTRUMENTS:
                try:
                    self._paper_poll_symbol(symbol, yf, last_processed)
                except Exception:
                    logger.exception(f"[{symbol}] Paper loop error.")
            # Sleep until the next 5-minute mark
            time.sleep(60)  # Poll every 60s; de-dup via last_processed

    def _warm_up_paper(self, symbol: str, yf) -> None:
        """
        Download 5 days of 5-minute history and replay through indicators.
        This ensures EMA/RSI/ATR are properly initialised before live signals.
        """
        ticker_sym = f"{symbol}.NS"
        try:
            df = yf.download(
                ticker_sym, period="5d", interval="5m", progress=False,
                auto_adjust=True, group_by="column"
            )
            if df.empty:
                logger.warning(f"[{symbol}] yfinance returned no warmup data.")
                return

            # Forward-fill gaps (illiquid / auction periods)
            df = df.ffill()
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = [col[0].lower() for col in df.columns]
            else:
                df.columns = [c.lower() for c in df.columns]

            for ts, row in df.iterrows():
                # Convert timezone-aware index to IST naive datetime
                ts_naive = ts.tz_convert("Asia/Kolkata").tz_localize(None) if ts.tzinfo else ts
                candle = {
                    "timestamp": ts_naive,
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                }
                clean = {k: v for k, v in candle.items() if not k.startswith("_")}
                self.ind.update(symbol, clean)
            logger.info(f"[{symbol}] Warmup complete ({len(df)} candles loaded).")
        except Exception:
            logger.exception(f"[{symbol}] Warmup failed.")

    def _paper_poll_symbol(self, symbol: str, yf, last_processed: dict) -> None:
        """
        Fetch the latest 1-day 5-min bars for a symbol and process any
        candles that are newer than the last processed timestamp.
        """
        ticker_sym = f"{symbol}.NS"
        df = yf.download(
            ticker_sym, period="2d", interval="5m", progress=False,
            auto_adjust=True, group_by="column"
        )
        if df.empty:
            return

        df = df.ffill()
        # Flatten MultiIndex columns from newer yfinance versions
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [col[0].lower() for col in df.columns]
        else:
            df.columns = [c.lower() for c in df.columns]
        last_ts = last_processed.get(symbol, datetime.min)

        for ts, row in df.iterrows():
            ts_naive = ts.tz_convert("Asia/Kolkata").tz_localize(None) if ts.tzinfo else ts
            # Skip already-processed candles
            if ts_naive <= last_ts:
                continue
            # Only process fully closed candles (candle start + 5 min < now)
            if ts_naive + timedelta(minutes=5) > datetime.now():
                continue

            candle = {
                "timestamp": ts_naive,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
            }
            self._on_candle_close(symbol, candle)
            last_processed[symbol] = ts_naive
