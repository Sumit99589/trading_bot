"""
notifier.py — Telegram notification module.

Sends structured alerts for trade events, daily summaries, and errors.
Uses the python-telegram-bot sync API (requests-based) so it works from
any thread without requiring an async event loop.
"""

import logging
import traceback
from datetime import datetime

import requests

import config

logger = logging.getLogger(__name__)

# Telegram's sendMessage endpoint
_TG_URL = f"https://api.telegram.org/bot{{}}/sendMessage"


class Notifier:
    """
    Thin wrapper around the Telegram Bot API.

    All methods are fire-and-forget: they log on failure but never raise,
    so a Telegram outage cannot bring down the trading bot.
    """

    def __init__(self) -> None:
        self._token = config.TELEGRAM_BOT_TOKEN
        self._chat_id = config.TELEGRAM_CHAT_ID
        self._enabled = bool(self._token and self._chat_id)
        if not self._enabled:
            logger.warning("Notifier: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set — alerts disabled.")

    # ── Public alert methods ──────────────────────────────────────────────────

    def send_trade_entry(self, signal, capital_at_risk: float) -> None:
        """Alert when a new position is opened."""
        direction_emoji = "🟢 LONG" if signal.type == "LONG" else "🔴 SHORT"
        msg = (
            f"*Trade Entry* {direction_emoji}\n"
            f"📌 Symbol: `{signal.symbol}`\n"
            f"💰 Entry: ₹{signal.entry_price:,.2f}\n"
            f"🛑 Stop Loss: ₹{signal.stop_loss:,.2f}\n"
            f"🎯 Take Profit: ₹{signal.take_profit:,.2f}\n"
            f"📦 Shares: {signal.shares}\n"
            f"⚠️ Capital at Risk: ₹{capital_at_risk:,.2f}\n"
            f"🕐 Time: {signal.timestamp.strftime('%H:%M:%S')}"
        )
        self._send(msg)

    def send_trade_exit(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        exit_price: float,
        pnl: float,
        pnl_pct: float,
        exit_reason: str,
        shares: int,
    ) -> None:
        """Alert when a position is closed."""
        pnl_emoji = "✅" if pnl >= 0 else "❌"
        msg = (
            f"*Trade Exit* {pnl_emoji}\n"
            f"📌 Symbol: `{symbol}` ({direction})\n"
            f"📥 Entry: ₹{entry_price:,.2f} → Exit: ₹{exit_price:,.2f}\n"
            f"📊 P&L: ₹{pnl:+,.2f} ({pnl_pct:+.2%})\n"
            f"📦 Shares: {shares}\n"
            f"🏷️ Reason: {exit_reason}\n"
            f"🕐 Time: {datetime.now().strftime('%H:%M:%S')}"
        )
        self._send(msg)

    def send_daily_summary(
        self,
        total_trades: int,
        winning_trades: int,
        total_pnl: float,
        remaining_capital: float,
        max_drawdown_pct: float,
    ) -> None:
        """End-of-day summary message."""
        win_rate = (winning_trades / total_trades * 100) if total_trades else 0
        pnl_emoji = "📈" if total_pnl >= 0 else "📉"
        msg = (
            f"*Daily Summary* {pnl_emoji} {datetime.now().strftime('%d %b %Y')}\n"
            f"────────────────────\n"
            f"🔢 Total Trades: {total_trades}\n"
            f"✅ Winning Trades: {winning_trades} ({win_rate:.1f}%)\n"
            f"💰 Total P&L: ₹{total_pnl:+,.2f}\n"
            f"🏦 Remaining Capital: ₹{remaining_capital:,.2f}\n"
            f"📉 Max Drawdown Today: {max_drawdown_pct:.2f}%"
        )
        self._send(msg)

    def send_daily_loss_limit_alert(self, total_pnl: float) -> None:
        """Urgent alert when daily loss limit is breached."""
        msg = (
            f"🚨 *DAILY LOSS LIMIT HIT* 🚨\n"
            f"Total P&L: ₹{total_pnl:+,.2f}\n"
            f"Limit: -{config.DAILY_LOSS_LIMIT_PCT*100:.1f}% of capital\n"
            f"*All new trading halted for today.*"
        )
        self._send(msg)

    def send_drawdown_alert(
        self, drawdown_pct: float, peak_capital: float, current_capital: float
    ) -> None:
        """Alert when the account drawdown from peak exceeds 15%."""
        msg = (
            f"⚠️ *MAX DRAWDOWN BREACHED* ⚠️\n"
            f"Drawdown: {drawdown_pct*100:.1f}% from peak\n"
            f"Peak: ₹{peak_capital:,.2f} → Current: ₹{current_capital:,.2f}\n"
            f"Please review and reset manually."
        )
        self._send(msg)

    def send_error(self, context: str, exc: Exception) -> None:
        """Send a crash/error report with the traceback summary."""
        tb = traceback.format_exc()[-800:]  # Keep last 800 chars to stay within TG limit
        msg = (
            f"🔥 *Bot Error* in `{context}`\n"
            f"```\n{type(exc).__name__}: {exc}\n\n{tb}\n```"
        )
        self._send(msg)

    def send_message(self, text: str) -> None:
        """Generic message sender for ad-hoc alerts."""
        self._send(text)

    # ── Internal ─────────────────────────────────────────────────────────────

    def _send(self, text: str) -> None:
        """
        Post a Markdown-formatted message to the configured Telegram chat.
        Silently swallows all errors so Telegram issues never affect trading.
        """
        if not self._enabled:
            logger.debug(f"[Notifier disabled] {text}")
            return

        url = _TG_URL.format(self._token)
        payload = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        }
        try:
            resp = requests.post(url, json=payload, timeout=10)
            if not resp.ok:
                logger.warning(f"Telegram API error {resp.status_code}: {resp.text[:200]}")
        except Exception:
            logger.exception("Notifier: failed to send Telegram message.")
