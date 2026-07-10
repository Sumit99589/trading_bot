# NSE Intraday Trading Bot

A production-quality Python trading bot for the Indian NSE market, using
Zerodha Kite Connect for live execution. Implements a 5-condition EMA
crossover strategy with ATR-based stops, trailing stops, and full risk management.

---

## Features

| Feature | Details |
|---|---|
| Strategy | EMA(9/21) crossover + VWAP + RSI + Volume surge |
| Indicators | EMA, VWAP (daily reset), RSI(14), ATR(14), Volume SMA(20) |
| Risk | 1% per trade, 2.5% daily loss limit, 15% peak drawdown alert |
| Position sizing | ATR-based, capped at 20% of capital |
| Exit | ATR stop-loss, ATR take-profit, trailing stop, EOD force-close |
| Paper mode | Full simulation with yfinance data — no Kite account needed |
| Backtester | Next-bar fill, slippage, equity curve, Sharpe, profit factor |
| Alerts | Telegram: entry, exit, daily summary, limit hit, errors |
| Persistence | SQLite trade log with daily summary table |

---

## Prerequisites

- Python 3.11+
- (Optional) Zerodha Kite Connect account for live trading
- (Optional) Telegram bot token for alerts

---

## Installation

```bash
git clone https://github.com/Sumit99589/trading_bot.git
cd trading_bot

# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

---

## Configuration

### 1. Copy the environment template

```bash
cp .env.example .env
```

Edit `.env` with your credentials. The bot runs fine in paper mode with
empty Kite credentials — you only need them for live trading.

### 2. Edit config.py (optional)

`config.py` contains every tunable parameter. The most important ones:

```python
CAPITAL = 500_000           # Your starting capital in INR
INSTRUMENTS = ["RELIANCE", "TCS", "INFY", "HDFCBANK"]
MAX_TRADES_PER_DAY = 3
RISK_PER_TRADE_PCT = 0.01   # 1% per trade
DAILY_LOSS_LIMIT_PCT = 0.025 # 2.5% halt threshold
```

---

## Kite Connect Setup (Live Mode Only)

1. **Create a Kite Connect app** at [developers.kite.trade](https://developers.kite.trade)
2. Note your **API Key** and **API Secret**
3. Set the redirect URL to `http://127.0.0.1`
4. Each morning before market open, generate a fresh access token:

```python
from kiteconnect import KiteConnect

kite = KiteConnect(api_key="YOUR_API_KEY")
print(kite.login_url())   # Open this URL in browser, approve, copy the request_token

data = kite.generate_session("REQUEST_TOKEN_FROM_URL", api_secret="YOUR_SECRET")
print(data["access_token"])  # Paste this into .env as KITE_ACCESS_TOKEN
```

The access token expires at midnight IST — regenerate it each day before running.

---

## Telegram Alerts Setup

1. Message [@BotFather](https://t.me/BotFather) on Telegram: `/newbot`
2. Copy the **bot token** into `.env` as `TELEGRAM_BOT_TOKEN`
3. Message your bot once, then call:
   ```
   https://api.telegram.org/bot<TOKEN>/getUpdates
   ```
   Find your `chat.id` in the response and set it as `TELEGRAM_CHAT_ID`.

---

## Running the Bot

### Paper mode (no Kite account needed)

```bash
python main.py --mode paper
```

Fetches live 5-min data from Yahoo Finance for all configured symbols.
Simulates fills instantly at signal price. Logs to `trades.db`.

### Live mode

```bash
python main.py --mode live
```

> ⚠️ This places real orders. Ensure `.env` credentials are valid and
> the access token is fresh before running.

### Backtest

```bash
python main.py --mode backtest --symbol RELIANCE --from 2023-01-01 --to 2023-12-31
```

Downloads historical 5-min data, replays candle-by-candle, and outputs:
- Console summary (win rate, Sharpe, profit factor, max drawdown)
- CSV trade log: `backtest_RELIANCE_2023-01-01_2023-12-31.csv`
- Equity curve PNG: `equity_curve_RELIANCE_*.png`

---

## Project Structure

```
trading_bot/
├── config.py           All settings (timeframes, thresholds, credentials)
├── data_feed.py        Kite WebSocket ingestion & 5-min candle builder
├── indicators.py       EMA, VWAP, RSI, ATR computation engine (pandas-ta)
├── signal_generator.py Entry/exit signal logic & position state
├── risk_manager.py     Daily loss limit, drawdown protection, P&L tracking
├── order_executor.py   Paper simulation & live Kite order placement
├── trade_logger.py     SQLite persistence (trades + daily_summary tables)
├── notifier.py         Telegram alert dispatcher
├── backtester.py       Historical replay engine with metrics & plots
├── main.py             CLI entry point, scheduler, graceful shutdown
├── requirements.txt    Python dependencies
└── .env.example        Credential template
```

---

## Strategy Logic

### Long Entry (all 5 must be true simultaneously)

1. EMA(9) crosses **above** EMA(21) — *state change, not just comparison*
2. Close price **above** VWAP
3. RSI(14) **> 55**
4. Current candle volume **> 1.5× 20-bar average**
5. Time is between **09:30** and **15:00** IST

### Short Entry (all 5 must be true)

1. EMA(9) crosses **below** EMA(21)
2. Close price **below** VWAP
3. RSI(14) **< 45**
4. Volume surge (same as above)
5. Same time window

### Exit Logic

| Exit type | Long | Short |
|---|---|---|
| Stop Loss | Entry − 1.5 × ATR | Entry + 1.5 × ATR |
| Take Profit | Entry + 2.5 × ATR | Entry − 2.5 × ATR |
| Trailing | Trails up once 1× ATR in profit | Trails down once 1× ATR in profit |
| EOD | Force close at 15:10 IST | Same |

---

## Risk Management

- **Position size**: `floor(capital × 1% / (1.5 × ATR))`, capped at 20% of capital
- **Daily loss limit**: If realised + unrealised P&L < −2.5% of capital → halt all trading
- **Peak drawdown**: If capital < peak × 85% → Telegram alert + pause

---

## Logs

- `bot.log` — Full debug log with timestamps
- `trades.db` — SQLite database; inspect with any SQLite browser

```bash
sqlite3 trades.db "SELECT * FROM trades ORDER BY entry_time DESC LIMIT 10;"
sqlite3 trades.db "SELECT * FROM daily_summary ORDER BY date DESC;"
```

---

## Disclaimer

This software is for **educational and research purposes only**. Trading
in financial markets involves significant risk. Past performance (including
backtest results) does not guarantee future results. Always paper-trade
extensively before risking real capital. The authors are not responsible
for any financial losses.
