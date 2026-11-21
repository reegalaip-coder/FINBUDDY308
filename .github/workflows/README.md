# FinBuddy

A Telegram bot that watches one shared watchlist and tells everyone subscribed when
something notable happens. Runs free on GitHub Actions.

- **Daily update** (`agent.py`, Mon-Fri morning Sydney): big moves, unusual volume, new
  52-week highs/lows, 50/200-day average crosses, overbought/oversold (RSI) and upcoming
  earnings, with a short Gemini summary.
- **Hourly alerts** (`alerts.py`): a message when something moves 2% or more since the
  previous close, then again only if the move grows or flips direction.
- **Subscribe / unsubscribe:** anyone who presses **Start** on the bot is added, and
  **/stop** removes them. New subscribers are picked up on the next hourly run.
- **One watchlist for everyone:** edit `watchlist.txt` (one ticker per line or separated by
  spaces). ASX tickers need `.AX` (e.g. `CBA.AX`); crypto looks like `BTC-USD`;
  `GOLD-INR`, `SILVER-INR`, `GOLD-AUD`, `SILVER-AUD` are built in (see `marketdata.py`).
- **On-demand analysis:** Actions → *Daily financial update* → *Run workflow* → type tickers.
  The result is sent only to the owner.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Open your bot in Telegram and press **Start**, then find your chat ID (for example by
   messaging @userinfobot). This is the owner and always receives everything.
3. Get a Gemini API key from Google AI Studio.
4. In the repo: **Settings → Secrets and variables → Actions → New repository secret**:
   `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY`.
5. **Make the repository private** (Settings → General → Danger Zone). It stores subscribers'
   Telegram chat IDs in `state/subscribers.json`.
6. Workflows live in `.github/workflows/` (`daily.yml`, `hourly.yml`). Run each once manually
   to check it works.

## How it works

`notify.py` is shared by both jobs. On every run it asks Telegram for new messages
(`/start` adds a subscriber, `/stop` removes one), then sends to the owner plus all
subscribers. People who block the bot are removed automatically. Both workflows share one
`concurrency` group so they never write the subscriber file at the same time.

If you ever set a webhook on the bot, `getUpdates` stops working; remove it with
`https://api.telegram.org/bot<TOKEN>/deleteWebhook`.

## Disclaimer

Information only, not financial advice. Prices come from Yahoo Finance via `yfinance`,
which is intended for personal use, and may be delayed or wrong.
