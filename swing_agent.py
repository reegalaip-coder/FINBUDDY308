"""
FinBuddy swing agent: scans the ASX 20 after the close and Telegrams YOU (the owner, nobody else)
any long swing setups, each with entry, stop-loss and two targets.

  python swing_agent.py              daily scan (what the GitHub Action runs, Mon-Fri evening Sydney)
  python swing_agent.py --backtest   replays the same rules over ~5 years and reports win rate / R
  python swing_agent.py --experiment tests rule variants, with costs, on unseen data (see run_experiment)

How an idea is built
  1. Technical engine (swing_engine.py): trend pullback, volume breakout, oversold reversal.
     Each has a buy-stop entry, a structure-based stop, +1.5R / +3R targets, and a 0-100 score
     that weighs trend, momentum, volume, strength versus the ASX 200 and reward/risk.
  2. Fundamentals (Yahoo, cached 7 days): quality, growth, valuation, balance sheet, analysts.
  3. Market regime: scores are cut when the ASX 200 is below its 50/200-day averages.
  4. Event risk: earnings or ex-dividend within a few days are flagged; earnings blocks an idea.
  5. Final score = 70% technical + 30% fundamental. Only ideas >= MIN_SCORE are sent.
  6. Ideas already sent are tracked (state/swing_signals.json) and you get follow-ups:
     entry triggered, T1 hit (move stop to breakeven), T2 hit, stopped out, expired.
  7. Optional Gemini note per idea. It only sees the facts above and cannot change any price.

Settings (GitHub Actions env vars or edit below): MIN_SCORE, MAX_IDEAS, ACCOUNT_SIZE, RISK_PCT.
Information only, not financial advice. Swing trading can lose money.
"""
import os, sys, json, time, datetime, warnings
import pandas as pd
import yfinance as yf
from zoneinfo import ZoneInfo

import swing_engine as se
import marketdata as market
import notify
import agent  # re-uses read helpers + the Gemini caller

warnings.filterwarnings("ignore")

MARKETS = {
    "AU": dict(name="ASX 20", universe="asx20.txt", bench=["^AXJO", "A200.AX"], bench_name="ASX 200",
               tz="Australia/Sydney", close=(16, 20), cur="A$", suffix=".AX", cost=0.5, tick=None,
               state="state/swing_signals.json", out="data/swing"),
    "IN": dict(name="Nifty 50", universe="nifty50.txt", bench=["^NSEI", "NIFTYBEES.NS"], bench_name="Nifty 50",
               tz="Asia/Kolkata", close=(15, 50), cur="₹", suffix=".NS", cost=0.4, tick=0.05,
               state="state/swing_in_signals.json", out="data/swing_in"),
}
MARKET = (os.environ.get("MARKET") or "AU").strip().upper()
if MARKET not in MARKETS:
    raise SystemExit(f"MARKET must be one of {', '.join(MARKETS)}")
M = MARKETS[MARKET]
se.TICK_SIZE = M["tick"]                       # India quotes in 5 paise steps; ASX uses its own ladder
CUR = M["cur"]
UNIVERSE_FILE = M["universe"]
BENCH = M["bench"]
STATE_SIGNALS = M["state"]
STATE_FUND = "state/fundamentals.json"
OUT_DIR = M["out"]
TZ = ZoneInfo(M["tz"])

MIN_SCORE = int(os.environ.get("MIN_SCORE") or 60)
MAX_IDEAS = int(os.environ.get("MAX_IDEAS") or 5)
ACCOUNT_SIZE = float(os.environ.get("ACCOUNT_SIZE") or 0)     # A$, 0 = don't show position sizes
RISK_PCT = float(os.environ.get("RISK_PCT") or 1.0)           # % of account risked per trade
TECH_WEIGHT = 0.7
FUND_MAX_AGE_DAYS = 7
EARNINGS_BLOCK_DAYS = 5                                       # no new idea this close to results
EXDIV_WARN_DAYS = 5
COOLDOWN_SESSIONS = 5                                         # don't repeat a ticker this soon
SEND_WHEN_QUIET = True


def now_sydney():
    return datetime.datetime.now(TZ)


def read_universe():
    override = os.environ.get("TICKERS", "").strip()
    items = override.replace(",", " ").split() if override else []
    if not items and os.path.exists(UNIVERSE_FILE):
        for line in open(UNIVERSE_FILE, encoding="utf-8"):
            items += line.split("#")[0].replace(",", " ").split()
    seen, out = set(), []
    for t in items:
        t = t.upper() if "." in t or t.startswith("^") else t.upper() + M["suffix"]
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)


# ---------------------------------------------------------------- data
def drop_partial_bar(df):
    """If the scan runs during the market session, the last bar is incomplete: remove it."""
    if len(df) < 2:
        return df
    n = now_sydney()
    if df.index[-1].date() == n.date() and (n.hour, n.minute) < M["close"] and n.weekday() < 5:
        return df.iloc[:-1]
    return df


def fetch(t, period="3y"):
    for attempt in range(3):
        try:
            h = market.history(t, period)
            if h is not None and len(h) >= 30:
                return h
        except Exception as e:
            print(f"  {t}: fetch failed ({type(e).__name__}: {e})", flush=True)
        time.sleep(2 * (attempt + 1))
    return None


def fetch_bench(period="3y"):
    for b in BENCH:
        h = fetch(b, period)
        if h is not None and len(h) > 250:
            return h
    return None


def fundamentals(tickers):
    """Yahoo fundamentals, cached for a week (they barely change day to day)."""
    cache = load_json(STATE_FUND, {})
    today = now_sydney().date()
    keep = ("sector", "industry", "returnOnEquity", "profitMargins", "earningsGrowth", "revenueGrowth",
            "forwardPE", "trailingPE", "trailingEps", "debtToEquity", "freeCashflow", "recommendationMean",
            "targetMeanPrice", "numberOfAnalystOpinions", "dividendRate", "payoutRatio", "shortName")
    for t in tickers:
        rec = cache.get(t)
        if rec:
            age = (today - datetime.date.fromisoformat(rec["fetched"])).days
            if age < FUND_MAX_AGE_DAYS:
                continue
        try:
            info = yf.Ticker(t).info or {}
            data = {k: info[k] for k in keep if info.get(k) is not None}
            if data:
                cache[t] = {"fetched": today.isoformat(), "info": data}
                print(f"  fundamentals refreshed: {t}", flush=True)
        except Exception as e:
            print(f"  fundamentals for {t} failed ({type(e).__name__}); using cache if any", flush=True)
    save_json(STATE_FUND, cache)
    return {t: cache[t]["info"] for t in tickers if t in cache}


def events(t, today):
    """(days_to_earnings, days_to_ex_dividend); None when unknown."""
    e = x = None
    try:
        cal = yf.Ticker(t).calendar
        if isinstance(cal, dict):
            for key, name in (("Earnings Date", "e"), ("Ex-Dividend Date", "x")):
                vals = cal.get(key)
                vals = vals if isinstance(vals, (list, tuple)) else [vals]
                days = []
                for d in vals:
                    if isinstance(d, datetime.datetime):
                        d = d.date()
                    if isinstance(d, datetime.date) and (d - today).days >= 0:
                        days.append((d - today).days)
                if days:
                    if name == "e":
                        e = min(days)
                    else:
                        x = min(days)
    except Exception as ex:
        print(f"  calendar for {t} failed ({type(ex).__name__})", flush=True)
    return e, x


# ---------------------------------------------------------------- scan
def regime_text(bench_ind):
    row = bench_ind.iloc[-1]
    c, e50, s200 = row["Close"], row["ema50"], row["sma200"]
    if c > s200 and c > e50:
        return 2, "healthy uptrend (above 50-day and 200-day)"
    if c > s200:
        return 1, "above the 200-day but below the 50-day: caution"
    return 0, "below the 200-day: bearish, longs get a score penalty"


def scan(tickers, bench, today):
    funds = fundamentals(tickers)
    ideas, notes, failed, last_bar = [], [], [], None
    for t in tickers:
        raw = fetch(t)
        if raw is None:
            failed.append(t)
            continue
        df = drop_partial_bar(se.clean_frame(raw))
        if len(df) < se.MIN_BARS:
            failed.append(t)
            continue
        ind = se.add_indicators(df, bench)
        A = se.arrays(ind)
        i = len(df) - 1
        last_bar = max(filter(None, [last_bar, ind.index[-1]]))
        sig = se.analyse_at(A, i)
        if not sig:
            continue
        info = funds.get(t, {})
        fs, ftxt, flags = se.score_fundamentals(info, sig["close"])
        e_days, x_days = events(t, today)
        warn = list(flags)
        blocked = False
        if e_days is not None and e_days <= EARNINGS_BLOCK_DAYS:
            blocked = True
            warn.append(f"Earnings in {e_days} day(s): event risk, no new entry")
        if x_days is not None and x_days <= EXDIV_WARN_DAYS:
            warn.append(f"Ex-dividend in {x_days} day(s): price drops by the dividend")
        final = sig["score_tech"] if fs is None else round(TECH_WEIGHT * sig["score_tech"] + (1 - TECH_WEIGHT) * fs)
        if fs is not None and fs < 40:
            final -= 5
        sig.update(ticker=t, name=market.display(t), fund_score=fs, fund_text=ftxt, warnings=warn,
                   score=int(final), grade=se.grade(final), blocked=blocked,
                   sector=info.get("sector", ""), earnings_days=e_days)
        ideas.append(sig)
    ideas.sort(key=lambda s: s["score"], reverse=True)
    return ideas, failed, last_bar


# ---------------------------------------------------------------- tracking of ideas already sent
def update_tracked(signals, frames_ind):
    """Advance every active idea with the bars since it was issued. Returns (signals, messages)."""
    msgs = []
    for s in signals:
        if s["status"] in ("closed", "cancelled"):
            continue
        d = frames_ind.get(s["ticker"])
        if d is None:
            continue
        A = se.arrays(d)
        try:
            i = int(d.index.get_loc(pd.Timestamp(s["signal_date"])))
        except KeyError:
            continue
        res = se.simulate(A, i, s)
        label = f"{s['ticker']} {s['name']}"
        prev = s.get("stage_sent", "")
        if res["state"] == "pending":
            s["status"] = "pending"
        elif res["state"] == "cancelled":
            s["status"], s["result"] = "cancelled", res["why"]
            msgs.append(f"⚪ {label}: idea cancelled ({res['why']}). No trade.")
        elif res["state"] == "open":
            s["status"] = "open"
            if prev == "":
                msgs.append(f"🟦 {label}: ENTRY TRIGGERED at about {CUR}{res['fill']:.2f}. "
                            f"Stop {CUR}{s['stop']:.2f}, T1 {CUR}{s['t1']:.2f}, T2 {CUR}{s['t2']:.2f}.")
            if res["stage"] == 1 and prev != "t1":
                msgs.append(f"🟩 {label}: TARGET 1 HIT ({CUR}{s['t1']:.2f}). Sell half, move the stop to "
                            f"breakeven {CUR}{res['fill']:.2f}. Last close {CUR}{res['last_close']:.2f}.")
                s["stage_sent"] = "t1"
            elif prev == "":
                s["stage_sent"] = "open"
            s["open_r"] = res["r_open"]
        elif res["state"] == "closed":
            if prev == "":
                msgs.append(f"🟦 {label}: entry triggered at about {CUR}{res['fill']:.2f}.")
            outcome = {"stopped": "🟥 STOPPED OUT", "breakeven": "⬜ CLOSED at breakeven after T1",
                       "target2": "🏆 TARGET 2 HIT: trade complete", "time_exit": "⏱ TIME EXIT (15 sessions)"}[res["how"]]
            msgs.append(f"{outcome}: {label}. Result {res['r']:+.2f}R (R = your planned risk).")
            s["status"], s["result"], s["r"] = "closed", res["how"], res["r"]
    return signals, msgs


# ---------------------------------------------------------------- formatting
def money(x):
    return f"{CUR}{x:,.2f}"


def sizing_line(s):
    if ACCOUNT_SIZE <= 0:
        return None
    risk_dollars = ACCOUNT_SIZE * RISK_PCT / 100
    qty = int(risk_dollars // s["risk"])
    if qty <= 0:
        return None
    cap = ""
    if qty * s["entry"] > ACCOUNT_SIZE * 0.25:         # never size a single idea above 25% of the account
        qty = int(ACCOUNT_SIZE * 0.25 // s["entry"])
        cap = ", capped at 25% of the account"
        if qty <= 0:
            return None
    cost, actual_risk = qty * s["entry"], qty * s["risk"]
    return (f"Size: {qty} shares, about {money(cost)}; if stopped out you lose about "
            f"{money(actual_risk)} ({actual_risk / ACCOUNT_SIZE * 100:.2f}% of the account){cap}")


def fmt_idea(rank, s):
    e, st = s["entry"], s["stop"]
    lines = [
        f"#{rank} {s['ticker']} {s['name']}  LONG  {se.SETUP_NAME[s['kind']]}",
        f"Score {s['score']} ({s['grade']})  tech {s['score_tech']}  fundamentals "
        + (f"{s['fund_score']} ({se.grade(s['fund_score'])})" if s["fund_score"] is not None else "n/a"),
        f"Last close {money(s['close'])}  ({s['signal_date']})",
        f"ENTRY  buy above {money(e)}  (order good for {se.MAX_WAIT} sessions; skip if it opens above {money(s['max_entry'])})",
        f"STOP   {money(st)}  ({-s['risk_pct']:.1f}%, {s['risk_atr']:.1f} ATR)",
        f"T1     {money(s['t1'])}  (+{(s['t1'] / e - 1) * 100:.1f}%, 1.5R): sell half, stop to breakeven",
        f"T2     {money(s['t2'])}  (+{(s['t2'] / e - 1) * 100:.1f}%, 3R): sell the rest",
        f"Time stop: exit at the close after {se.MAX_HOLD} sessions if neither target nor stop is hit",
    ]
    z = sizing_line(s)
    if z:
        lines.append(z)
    lines.append("Why: " + "; ".join(s["reasons"][:5]))
    lines.append("Fundamentals: " + s["fund_text"])
    for w in s["warnings"]:
        lines.append("⚠️ " + w)
    if s.get("note"):
        lines.append("🧠 " + s["note"])
    return "\n".join(lines)


def ai_notes(ideas):
    """One short, grounded comment per idea. Prices come only from the engine; Gemini can't change them."""
    if not ideas:
        return {}
    facts = []
    for s in ideas:
        news = agent.get_news(s["ticker"])
        s["_news"] = news
        facts.append({"ticker": s["ticker"], "setup": s["kind"], "score": s["score"], "why": s["reasons"][:5],
                      "fundamentals": s["fund_text"], "warnings": s["warnings"], "headlines": news})
    prompt = (
        f"You are a disciplined swing-trading analyst reviewing long setups on {M['name']} shares. For EACH item "
        "below write ONE line in the form `TICKER: ...` (max 35 words): the single biggest risk to the trade "
        "or what would invalidate it, using only the data given (technicals, fundamentals, warnings, "
        "headlines). Do not invent news, do not quote or change any price, do not predict prices. "
        "If headlines are empty, say nothing about news.\n" + json.dumps(facts))
    try:
        text = agent.ask_gemini(prompt) or ""
    except Exception as e:
        print(f"Gemini failed: {e}", flush=True)
        return {}
    out = {}
    for line in text.splitlines():
        line = line.strip().lstrip("-*• ").replace("**", "")
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip().upper() in {s["ticker"] for s in ideas}:
                out[k.strip().upper()] = v.strip()
    return out


# ---------------------------------------------------------------- main daily scan
def main():
    notify.require_env("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID")
    manual = bool(os.environ.get("TICKERS", "").strip())
    force = os.environ.get("FORCE", "").strip().lower() in ("1", "true", "yes")
    tickers = read_universe()
    today = now_sydney().date()
    print(f"Swing scan {today}: {len(tickers)} stocks, min score {MIN_SCORE}", flush=True)

    bench_raw = fetch_bench()
    if bench_raw is None:
        notify.broadcast(f"⚠️ Swing scan could not download the {M['bench_name']} benchmark, so it did not run. "
                         "It will try again next session.", owner_only=True)
        return 1
    bench = se.clean_frame(bench_raw)
    bench = drop_partial_bar(bench)
    bench_ind = se.add_indicators(bench)
    reg, reg_txt = regime_text(bench_ind)
    bar_date = bench.index[-1].date().isoformat()

    state = load_json(STATE_SIGNALS, {"last_bar": "", "signals": []})
    if state.get("last_bar") == bar_date and not (manual or force):
        print(f"Bar {bar_date} already scanned (market closed today, or a re-run). Nothing to do.", flush=True)
        return 0

    ideas, failed, last_bar = scan(tickers, bench, today)

    # 1) follow-ups on ideas already sent (uses fresh indicator frames for those tickers)
    active = [s for s in state["signals"] if s["status"] in ("pending", "open", "new")]
    frames = {}
    for t in {s["ticker"] for s in active}:
        raw = fetch(t)
        if raw is not None:
            frames[t] = se.add_indicators(drop_partial_bar(se.clean_frame(raw)), bench)
    state["signals"], follow = update_tracked(state["signals"], frames)

    # 2) new ideas: good enough, not blocked, not already active, not recently sent
    recent = {s["ticker"] for s in state["signals"]
              if s["status"] in ("pending", "open", "new") or
              (datetime.date.fromisoformat(s["signal_date"]) >= today - datetime.timedelta(days=COOLDOWN_SESSIONS * 7 // 5 + 1))}
    fresh = [s for s in ideas if s["score"] >= MIN_SCORE and not s["blocked"]]
    if not (manual or force):
        fresh = [s for s in fresh if s["ticker"] not in recent]
    fresh = fresh[:MAX_IDEAS]
    notes = ai_notes(fresh)
    for s in fresh:
        s["note"] = notes.get(s["ticker"], "")

    # 3) message
    head = (f"🎯 {M['name']} swing scan, {today.strftime('%a %d %b %Y')} (data to {last_bar.date() if last_bar is not None else bar_date})\n"
            f"Market: {M['bench_name']} {bench_ind['Close'].iloc[-1]:,.0f}, {reg_txt}")
    parts = [head]
    if fresh:
        parts.append(f"{len(fresh)} new idea(s) from {len(tickers) - len(failed)} stocks scanned (best first). "
                     "Place orders at the open; every order is a buy-stop, so nothing fills unless price confirms.")
        parts += [fmt_idea(k + 1, s) for k, s in enumerate(fresh)]
    else:
        near = [s for s in ideas if s["score"] < MIN_SCORE or s["blocked"]][:3]
        txt = f"No trade meets the bar today (score >= {MIN_SCORE}). Standing aside is a position."
        if near:
            txt += "\nFiltered out: " + "; ".join(
                f"{s['ticker']} {s['kind']} score {s['score']}" + (" (earnings soon)" if s["blocked"] else "") for s in near)
        parts.append(txt)
    if follow:
        parts.append("📋 Updates on earlier ideas\n" + "\n".join(follow))
    openers = [s for s in state["signals"] if s["status"] in ("pending", "open")]
    if openers:
        lines = ["📌 Active ideas"]
        for s in openers:
            if s["status"] == "pending":
                lines.append(f"  {s['ticker']}: waiting for entry above {money(s['entry'])} (stop {money(s['stop'])})")
            else:
                lines.append(f"  {s['ticker']}: in trade, {s.get('open_r', 0):+.1f}R, stop "
                             f"{money(s['entry'] if s.get('stage_sent') == 't1' else s['stop'])}, T1 {money(s['t1'])}, T2 {money(s['t2'])}")
        parts.append("\n".join(lines))
    if failed:
        parts.append("⚠️ No data for: " + ", ".join(failed))

    if fresh or follow or openers or failed or SEND_WHEN_QUIET or manual:
        notify.broadcast("\n\n".join(parts), owner_only=True)      # ONLY you, never subscribers

    # 4) save
    for s in fresh:
        rec = {k: v for k, v in s.items() if not k.startswith("_") and k != "note"}
        rec["status"] = "pending"
        rec["stage_sent"] = ""
        state["signals"].append(rec)
    state["signals"] = [s for s in state["signals"]
                        if s["status"] in ("pending", "open") or
                        datetime.date.fromisoformat(s["signal_date"]) >= today - datetime.timedelta(days=120)]
    if not manual:
        state["last_bar"] = bar_date
    save_json(STATE_SIGNALS, state)
    os.makedirs(OUT_DIR, exist_ok=True)
    save_json(f"{OUT_DIR}/{today.isoformat()}.json",
              {"regime": reg_txt, "ideas": [{k: v for k, v in s.items() if not k.startswith("_")} for s in ideas],
               "failed": failed})
    return 0


# ---------------------------------------------------------------- back-test
def run_backtest():
    notify.require_env("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID")
    tickers = read_universe()
    print(f"Back-testing {len(tickers)} stocks over about 5 years...", flush=True)
    bench = fetch_bench("6y")
    frames = {}
    for t in tickers:
        h = fetch(t, "6y")
        if h is not None:
            frames[t] = h
    trades = se.backtest(frames, bench, min_tech=50)
    S = se.summarise_backtest(trades)
    if not S["all"]:
        notify.broadcast("Back-test produced no trades (not enough data).", owner_only=True)
        return 1

    def row(name, s):
        pf = "n/a" if s["profit_factor"] is None else f"{s['profit_factor']:.2f}"
        return (f"{name}: {s['n']} trades, win {s['win_pct']:.0f}%, avg {s['avg_r']:+.2f}R "
                f"(win {s['avg_win']:+.2f} / loss {s['avg_loss']:+.2f}), PF {pf}, max drawdown {s['max_dd_r']:.1f}R")

    lines = [f"🧪 Swing back-test: {len(frames)} {M['name']} stocks, about 5 years, same rules as the live scan",
             row("ALL (tech score >= 50)", S["all"]), "", "By setup:"]
    lines += [row(f"  {k}", v) for k, v in S["by_kind"].items()]
    lines += ["", "By technical score (higher should be better; if it is not, don't trust the score):"]
    lines += [row(f"  {k}", v) for k, v in S["by_score"].items()]
    lines += ["", "How to read: R = your planned risk per trade. avg +0.20R means you make 20% of what you risk, "
              "on average, per trade. PF = gross profit / gross loss. Costs and "
              "slippage are NOT included, today's index list is used for all years (survivorship bias), and "
              "fundamentals are not back-tested (no point-in-time data). Treat as an upper bound."]
    print("\n".join(lines), flush=True)
    os.makedirs(OUT_DIR, exist_ok=True)
    save_json(f"{OUT_DIR}/backtest.json", {"summary": S, "trades": trades})
    notify.broadcast("\n".join(lines), owner_only=True)
    return 0


# ---------------------------------------------------------------- experiment (variants, honest split)
COST_PCT = M["cost"]   # round trip % of trade value. AU: ~A$20 brokerage on ~A$5k + slippage. IN: delivery STT 0.1% each way + charges + slippage
VARIANTS = {
    "A  baseline (as live)":                    dict(),
    "B  only when the index is healthy":              dict(min_regime=2),
    "C  B + stock beats index":                 dict(min_regime=2, need_rs=True),
    "D  C, no reversal setup":                  dict(min_regime=2, need_rs=True, kinds={"pullback", "breakout"}),
    "E  C + trailing stop (3 ATR) after T1":    dict(min_regime=2, need_rs=True, trail=3.0, max_hold=30),
    "F  C with 2R/4R targets, 25 day hold":     dict(min_regime=2, need_rs=True, t1_r=2.0, t2_r=4.0, max_hold=25),
    "G  C, tight 1R/2R targets":                dict(min_regime=2, need_rs=True, t1_r=1.0, t2_r=2.0),
    "H  pullback only, healthy + beats index":  dict(min_regime=2, need_rs=True, kinds={"pullback"}),
    "I  breakout only, healthy + beats index":  dict(min_regime=2, need_rs=True, kinds={"breakout"}),
}
PASS_IS, PASS_OOS, PASS_OOS_N = 0.10, 0.05, 20     # avg R needed in-sample / out-of-sample, min OOS trades


def run_experiment():
    notify.require_env("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID")
    tickers = read_universe()
    bench = fetch_bench("6y")
    frames = {t: h for t in tickers if (h := fetch(t, "6y")) is not None}
    if not frames or bench is None:
        notify.broadcast("Experiment could not download data.", owner_only=True)
        return 1
    dates = se.clean_frame(next(iter(frames.values()))).index[se.MIN_BARS:]
    cut = str(dates[int(len(dates) * 0.6)].date())
    print(f"In-sample: before {cut}. Out-of-sample: {cut} onward (never used to choose anything).", flush=True)

    def cell(ts):
        s = se._stats(ts)
        if not s:
            return "   - "
        pf = "n/a" if s["profit_factor"] is None else f"{s['profit_factor']:.2f}"
        return f"n{s['n']:>3} {s['avg_r']:+.2f}R PF{pf}"

    lines = [f"🧬 {M['name']} swing experiment: {len(frames)} stocks, ~5 yrs. Costs of {COST_PCT}% per round trip INCLUDED.",
             f"Variants were tuned on data before {cut} and judged on data after it.",
             "Pass = in-sample > +%.2fR AND out-of-sample > +%.2fR with at least %d trades, both profit factors > 1.15."
             % (PASS_IS, PASS_OOS, PASS_OOS_N), ""]
    winners, out = [], {}
    for name, kw in VARIANTS.items():
        trades = se.backtest(frames, bench, min_tech=60, cost_pct=COST_PCT, **kw)
        a = [t for t in trades if t["date"] < cut]
        b = [t for t in trades if t["date"] >= cut]
        sa_, sb = se._stats(a), se._stats(b)
        ok = bool(sa_ and sb and sa_["avg_r"] > PASS_IS and sb["avg_r"] > PASS_OOS and sb["n"] >= PASS_OOS_N
                  and (sa_["profit_factor"] or 0) > 1.15 and (sb["profit_factor"] or 0) > 1.15)
        if ok:
            winners.append(name)
        out[name] = {"in_sample": sa_, "out_of_sample": sb, "pass": ok}
        lines.append(f"{'✅' if ok else '❌'} {name}\n     IN  {cell(a)}\n     OUT {cell(b)}")
    lines.append("")
    if winners:
        lines.append(f"{len(winners)} of {len(VARIANTS)} variants passed: " + "; ".join(w.split('  ')[0] for w in winners) +
                     ". Even so, {0} variants were tried, so one passing can be luck. Paper trade it for a few months "
                     "before risking money.".format(len(VARIANTS)))
    else:
        lines.append(f"No variant passed. On this evidence the approach has no reliable edge on the {M['name']} after costs. "
                     "Do not trade it; try a different universe or idea instead of loosening the pass rule.")
    lines.append("R = planned risk per trade. Survivorship bias (today's index list) and no fundamentals test still apply.")
    print("\n".join(lines), flush=True)
    os.makedirs(OUT_DIR, exist_ok=True)
    save_json(f"{OUT_DIR}/experiment.json", {"cut": cut, "variants": out})
    notify.broadcast("\n".join(lines), owner_only=True)
    return 0


if __name__ == "__main__":
    code = (run_backtest() if "--backtest" in sys.argv else
            run_experiment() if "--experiment" in sys.argv else main())
    sys.exit(code or 0)
