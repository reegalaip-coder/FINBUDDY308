# ASX 20 swing scanner

Scans the ASX 20 every weekday evening (about 6 pm Sydney, after the close) and Telegrams
**only you** (`TELEGRAM_CHAT_ID`) any long swing setups with entry, stop-loss and two targets.
Subscribers to the FinBuddy bot never receive these messages. The existing daily and hourly
jobs are untouched.

## Files added

| File | What it is |
|---|---|
| `swing_engine.py` | All the logic: indicators, 3 setups, trade plan, scoring, trade simulator, back-test, fundamentals scoring. No network. |
| `swing_agent.py` | The agent: downloads data, fundamentals, event risk, tracks ideas, optional Gemini note, sends to you. `--backtest` replays the rules. |
| `asx20.txt` | The universe. **Check it against the current index** (S&P reviews it each quarter) and edit on GitHub. |
| `.github/workflows/swing.yml` | The schedule (Mon-Fri 07:00 UTC) and a manual run with `scan` / `backtest`. |
| `tests/test_swing_engine.py` | 12 tests: no look-ahead, trade rules, gaps, stops, fundamentals. Run `python tests/test_swing_engine.py`. |

No new secrets or packages. It uses the same `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, optional `GEMINI_API_KEY`.

## What counts as an idea

Long only. Daily bars. One of:

* **Trend pullback**: 50 EMA above 200 SMA, price above the 200-day, dips to the 20/50 EMA zone, RSI 35-58 turning up, bullish bar.
* **Volume breakout**: closes above the prior 20-day high on at least 1.4x volume, strong close, not more than 1.2 ATR past the level.
* **Oversold reversal**: RSI at or below 33 at the lower Bollinger band while above the 200-day, bullish bar.

Every idea gets:

* **Entry**: buy-stop one tick above the signal bar's high. Good for 3 sessions. Skip if it opens more than 0.3R above the trigger (no chasing).
* **Stop**: below the swing low (or breakout level) minus an ATR buffer. Between 0.8 and 2.5 ATR wide; otherwise the idea is dropped.
* **T1** at +1.5R: sell half and move the stop to breakeven. **T2** at +3R: sell the rest.
* **Time stop**: exit at the close after 15 sessions.
* Rejected if a prior high sits within 1.5R above the entry (no room to run).

## Score (0-100)

`final = 70% technical + 30% fundamental`, then an ASX 200 regime penalty (−5 below the 50-day, −12 below the 200-day).

* Technical: trend, momentum, volume, strength versus the ASX 200, reward/risk, bar quality.
* Fundamental (Yahoo, cached 7 days, sector-aware): ROE and margins, growth, P/E, debt (skipped for banks and property), analyst view and target.
* Earnings within 5 days blocks a new idea. Ex-dividend within 5 days is flagged.
* Only ideas at or above `MIN_SCORE` (default 60) are sent, best first, at most `MAX_IDEAS` (default 5).

## Follow-ups

Sent ideas are remembered in `state/swing_signals.json`. Each evening you also get: entry triggered, T1 hit (move stop to breakeven), T2 hit, stopped out, cancelled (gapped / never triggered) and the list of active ideas.

## Settings (in `swing.yml`)

`MIN_SCORE`, `MAX_IDEAS`, `ACCOUNT_SIZE` (A$, adds a share count per idea), `RISK_PCT` (default 1% of the account per trade; a single idea is capped at 25% of the account).

## First steps

1. Copy these files into the repo (same paths), commit.
2. **Actions → ASX 20 swing scan → Run workflow → `backtest`.** Read the result before trusting any signal (see below).
3. Run it once as `scan`. If today's bar is already done, tick **force**.

## Be honest about the limits

* **No edge is guaranteed.** The back-test replays the same rules on Yahoo history; it ignores brokerage and slippage, uses today's ASX 20 for all years (survivorship bias) and cannot test fundamentals. Treat its numbers as an upper bound. If higher scores do not do better in the back-test, don't rely on the score.
* Yahoo data is free and sometimes late or wrong; fundamentals fields are the flakiest. Missing data degrades the score instead of crashing the run.
* Daily bars cannot show the order of events inside a day. The simulator assumes the stop is hit first when both are possible.
* Information only, not financial advice. You make and own every trade.

## Experiment mode (testing rule changes honestly)

Actions → ASX 20 swing scan → Run workflow → mode `experiment`. It tests 9 rule variants (only trade
when the ASX 200 is healthy, only stocks beating the index, no reversals, trailing stop, other targets)
with **brokerage and slippage included**, tuned on the first 60% of the history and judged on the
last 40% that no rule was chosen from. A variant passes only if it is profitable in both halves.
If none pass, don't trade the system, and don't loosen the pass rule.

## India (Nifty 50)

Same engine, same honest tests, separate files: `nifty50.txt`, `.github/workflows/swing-india.yml`,
`state/swing_in_signals.json`, `data/swing_in/`. It is selected with the `MARKET=IN` setting. Differences:
Nifty 50 is the benchmark, prices are in rupees with a 5 paise tick, costs are assumed at 0.4% per round
trip (delivery STT 0.1% each way plus charges and slippage), and the workflow is **manual only** until a
variant passes `experiment`. `nifty50.txt` is from memory (NSE rebalances in March and September): check it.
Bad tickers show up as "No data for: ..." in the message.
