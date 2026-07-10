"""
order_executor.py — Order placement layer.

In PAPER_MODE: simulates fills instantly at the signal price, logs to DB,
               and tracks virtual P&L.
In LIVE_MODE:  places MIS limit orders via Kite Connect, polls for fills,
               then places a stop-loss SL-M order immediately after fill.

Keeps the rest of the system decoupled from order mechanics: callers just
call execute_entry() / execute_exit() and get back a fill price.
"""

import logging
import time
from datetime import datetime
from typing import Optional

import config
from signal_generator import Signal
from trade_logger import TradeLogger

logger = logging.getLogger(__name__)

# How long to wait between order-status polls in live mode
_POLL_INTERVAL_SECONDS = 30
_MAX_POLL_ATTEMPTS = 10  # 5 minutes total before giving up


class OrderExecutor:
    """
    Bridges signal decisions to actual (or simulated) market orders.
    """

    def __init__(self, trade_logger: TradeLogger, notifier) -> None:
        self.trade_logger = trade_logger
        self.notifier = notifier
        self._kite = None  # Lazy-initialised in live mode

        if not config.PAPER_MODE:
            self._init_kite()

    # ── Public interface ──────────────────────────────────────────────────────

    def execute_entry(self, signal: Signal) -> Optional[int]:
        """
        Place an entry order for the given signal.

        Returns the trade_id (DB row id) on success, None on failure.
        The fill price is the signal.entry_price (limit) in both modes.
        """
        try:
            if config.PAPER_MODE:
                return self._paper_entry(signal)
            else:
                return self._live_entry(signal)
        except Exception as exc:
            logger.exception(f"[{signal.symbol}] execute_entry failed.")
            self.notifier.send_error(f"execute_entry:{signal.symbol}", exc)
            return None

    def execute_exit(
        self,
        trade_id: int,
        symbol: str,
        direction: str,
        shares: int,
        entry_price: float,
        exit_price: float,
        exit_reason: str,
    ) -> float:
        """
        Close an open position.

        Returns the actual fill price (may differ from exit_price in live mode).
        """
        try:
            if config.PAPER_MODE:
                fill_price = exit_price  # Perfect fill in paper mode
            else:
                fill_price = self._live_exit(symbol, direction, shares, exit_price)

            # Calculate P&L
            if direction == "LONG":
                pnl = (fill_price - entry_price) * shares
            else:
                pnl = (entry_price - fill_price) * shares
            pnl_pct = pnl / (entry_price * shares) if entry_price and shares else 0.0

            self.trade_logger.update_trade(
                trade_id=trade_id,
                exit_time=datetime.now(),
                exit_price=fill_price,
                pnl=pnl,
                pnl_pct=pnl_pct,
                exit_reason=exit_reason,
            )
            logger.info(
                f"[{symbol}] Exit executed | fill={fill_price:.2f} "
                f"P&L=₹{pnl:+,.2f} reason={exit_reason}"
            )
            return fill_price

        except Exception as exc:
            logger.exception(f"[{symbol}] execute_exit failed.")
            self.notifier.send_error(f"execute_exit:{symbol}", exc)
            return exit_price  # Return the target price as best estimate

    # ── Paper mode ────────────────────────────────────────────────────────────

    def _paper_entry(self, signal: Signal) -> int:
        """
        Simulate an instant fill at signal.entry_price and persist to DB.
        No Kite API call is made.
        """
        logger.info(
            f"[PAPER] ENTRY {signal.type} {signal.symbol} "
            f"x{signal.shares} @ ₹{signal.entry_price:.2f}"
        )
        trade_id = self.trade_logger.log_trade(
            symbol=signal.symbol,
            direction=signal.type,
            entry_time=signal.timestamp,
            entry_price=signal.entry_price,
            shares=signal.shares,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            atr_at_entry=signal.atr,
        )
        return trade_id

    # ── Live mode (Kite Connect) ──────────────────────────────────────────────

    def _init_kite(self) -> None:
        """Initialise the Kite Connect client with stored credentials."""
        try:
            from kiteconnect import KiteConnect
            self._kite = KiteConnect(api_key=config.KITE_API_KEY)
            self._kite.set_access_token(config.KITE_ACCESS_TOKEN)
            logger.info("OrderExecutor: Kite Connect initialised.")
        except Exception:
            logger.exception("OrderExecutor: Failed to initialise Kite Connect.")
            raise

    def _live_entry(self, signal: Signal) -> Optional[int]:
        """
        Place a MIS limit order on NSE via Kite Connect.
        After confirming fill, place a stop-loss SL-M order.
        """
        kite = self._kite
        tradingsymbol = signal.symbol

        # Buy for LONG, Sell for SHORT
        transaction_type = kite.TRANSACTION_TYPE_BUY if signal.type == "LONG" else kite.TRANSACTION_TYPE_SELL

        try:
            # Entry limit order
            order_id = kite.place_order(
                variety=kite.VARIETY_REGULAR,
                exchange=config.EXCHANGE,
                tradingsymbol=tradingsymbol,
                transaction_type=transaction_type,
                quantity=signal.shares,
                product=kite.PRODUCT_MIS,       # Intraday; auto-squared off by broker
                order_type=kite.ORDER_TYPE_LIMIT,
                price=signal.entry_price,
            )
            logger.info(f"[{signal.symbol}] Entry order placed: id={order_id}")

        except Exception as exc:
            logger.error(f"[{signal.symbol}] Order placement failed: {exc}")
            self.notifier.send_error(f"live_entry:{signal.symbol}", exc)
            return None

        # Poll until fill or timeout
        fill_price = self._poll_order_fill(order_id, signal.symbol)
        if fill_price is None:
            logger.error(f"[{signal.symbol}] Order {order_id} never filled — cancelling.")
            self._cancel_order(order_id)
            return None

        # Persist the trade
        trade_id = self.trade_logger.log_trade(
            symbol=signal.symbol,
            direction=signal.type,
            entry_time=datetime.now(),
            entry_price=fill_price,
            shares=signal.shares,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            atr_at_entry=signal.atr,
        )

        # Immediately place a stop-loss order to protect the position
        self._place_stop_loss_order(signal, fill_price)

        return trade_id

    def _live_exit(
        self,
        symbol: str,
        direction: str,
        shares: int,
        exit_price: float,
    ) -> float:
        """
        Place a closing MIS market order and return the fill price.
        Using MARKET type to ensure the exit always executes (especially for EOD).
        """
        kite = self._kite
        # To close a LONG, we SELL; to close a SHORT, we BUY
        transaction_type = (
            kite.TRANSACTION_TYPE_SELL if direction == "LONG" else kite.TRANSACTION_TYPE_BUY
        )
        try:
            order_id = kite.place_order(
                variety=kite.VARIETY_REGULAR,
                exchange=config.EXCHANGE,
                tradingsymbol=symbol,
                transaction_type=transaction_type,
                quantity=shares,
                product=kite.PRODUCT_MIS,
                order_type=kite.ORDER_TYPE_MARKET,
            )
            logger.info(f"[{symbol}] Exit order placed: id={order_id}")
            fill_price = self._poll_order_fill(order_id, symbol)
            return fill_price if fill_price else exit_price
        except Exception as exc:
            logger.error(f"[{symbol}] Exit order failed: {exc}")
            self.notifier.send_error(f"live_exit:{symbol}", exc)
            return exit_price

    def _place_stop_loss_order(self, signal: Signal, fill_price: float) -> None:
        """
        Place a SL-M (Stop Loss Market) order immediately after entry fill.
        This is the safety net if the bot process crashes or disconnects.
        """
        kite = self._kite
        # For LONG: trigger price is the stop loss level, sell SL-M
        # For SHORT: trigger price is the stop loss level, buy SL-M
        transaction_type = (
            kite.TRANSACTION_TYPE_SELL if signal.type == "LONG" else kite.TRANSACTION_TYPE_BUY
        )
        try:
            order_id = kite.place_order(
                variety=kite.VARIETY_REGULAR,
                exchange=config.EXCHANGE,
                tradingsymbol=signal.symbol,
                transaction_type=transaction_type,
                quantity=signal.shares,
                product=kite.PRODUCT_MIS,
                order_type=kite.ORDER_TYPE_SLM,
                trigger_price=round(signal.stop_loss, 2),
            )
            logger.info(f"[{signal.symbol}] Stop-loss SL-M order placed: id={order_id}")
        except Exception as exc:
            logger.error(f"[{signal.symbol}] Failed to place stop-loss order: {exc}")
            self.notifier.send_error(f"stop_loss_order:{signal.symbol}", exc)

    def _poll_order_fill(self, order_id: str, symbol: str) -> Optional[float]:
        """
        Poll Kite API every 30 s until the order is COMPLETE or we give up.
        Returns average fill price or None if timed out / rejected.
        """
        for attempt in range(_MAX_POLL_ATTEMPTS):
            try:
                orders = self._kite.orders()
                for order in orders:
                    if str(order["order_id"]) == str(order_id):
                        status = order["status"]
                        if status == "COMPLETE":
                            fill_price = float(order["average_price"])
                            logger.info(f"[{symbol}] Order {order_id} filled @ ₹{fill_price:.2f}")
                            return fill_price
                        elif status in ("REJECTED", "CANCELLED"):
                            logger.error(
                                f"[{symbol}] Order {order_id} {status}: "
                                f"{order.get('status_message', '')}"
                            )
                            return None
                        # Still open/pending — wait and retry
                        break
            except Exception:
                logger.exception(f"[{symbol}] Error polling order status.")

            logger.debug(f"[{symbol}] Order {order_id} pending (attempt {attempt+1}/{_MAX_POLL_ATTEMPTS})")
            time.sleep(_POLL_INTERVAL_SECONDS)

        logger.warning(f"[{symbol}] Order {order_id} poll timed out.")
        return None

    def _cancel_order(self, order_id: str) -> None:
        """Attempt to cancel an unfilled order."""
        try:
            self._kite.cancel_order(variety=self._kite.VARIETY_REGULAR, order_id=order_id)
            logger.info(f"Order {order_id} cancelled.")
        except Exception:
            logger.exception(f"Failed to cancel order {order_id}.")
