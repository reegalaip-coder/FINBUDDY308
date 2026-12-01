"""
FinBuddy swing engine: pure pandas/numpy, no network, no Telegram.

Everything that decides "is there a trade, where is the entry / stop / targets" lives here so it
can be unit-tested and BACK-TESTED with exactly the same code the live scan uses.

Long-only swing trades (holding days to a few weeks) on daily bars. Three setups:
  * pullback  - established uptrend, price dips to the 20/50 EMA zone and turns back up
  * breakout  - close above the prior 20-day high on strong volume, not over-extended
  * reversal  - oversold dip (RSI / lower Bollinger band) inside a long-term uptrend, bullish bar

Every idea gets a concrete plan:
  entry   buy-stop just above the signal bar's high (confirms follow-through), valid 3 sessions
  stop    below structure (swing low / breakout level) minus a volatility buffer, 0.8-2.5 ATR wide
  T1      +1.5R  (sell half, move stop to breakeven)
  T2      +3R    (sell the rest)
and is only kept if there is room to run (no prior high sitting right on top of the entry).

Information only, not financial advice.
"""
import math
import numpy as np
import pandas as pd

MIN_BARS = 260          # need ~1 year of history for the 200-day average and ranks
MAX_WAIT = 3            # sessions an entry order stays valid
MAX_HOLD = 15           # sessions to hold after entry before exiting at the close (time stop)
T1_R, T2_R = 1.5, 3.0   # profit targets in multiples of risk
CHASE_R = 0.30          # do not chase an entry that gaps more than this many R above the trigger
MIN_STOP_ATR, MAX_STOP_ATR = 0.8, 2.5


# ---------------------------------------------------------------- price helpers (ASX tick sizes)
TICK_SIZE = None   # set by the agent for markets with a flat tick (India: 0.05)


def tick(price):
    if TICK_SIZE:
        return TICK_SIZE
    if price < 0.10:
        return 0.001
    if price < 2.0:
        return 0.005
    return 0.01


def round_up(x):
    t = tick(x)
    return round(math.ceil(x / t - 1e-9) * t, 3)


def round_dn(x):
    t = tick(x)
    return round(math.floor(x / t + 1e-9) * t, 3)


def round_near(x):
    t = tick(x)
    return round(round(x / t) * t, 3)


# ---------------------------------------------------------------- indicators
def _wilder(s, n):
    return s.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def rsi(close, n=14):
    d = close.diff()
    up, dn = _wilder(d.clip(lower=0), n), _wilder((-d).clip(lower=0), n)
    out = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    return out.where(dn != 0, 100.0).where(up.notna())


def atr(h, l, c, n=14):
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return _wilder(tr, n)


def adx(h, l, c, n=14):
    up, dn = h.diff(), -l.diff()
    plus = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=h.index)
    minus = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=h.index)
    a = atr(h, l, c, n)
    pdi, mdi = 100 * _wilder(plus, n) / a, 100 * _wilder(minus, n) / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return _wilder(dx.fillna(0), n), pdi, mdi


def clean_frame(df):
    """OHLCV with a tz-naive daily index, no duplicate days, no empty rows."""
    d = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    if getattr(d.index, "tz", None) is not None:
        d.index = d.index.tz_localize(None)
    d.index = d.index.normalize()
    d = d[~d.index.duplicated(keep="last")].sort_index()
    d = d.dropna(subset=["Open", "High", "Low", "Close"])
    d["Volume"] = d["Volume"].fillna(0)
    return d[(d["High"] >= d["Low"]) & (d["Close"] > 0)]


def add_indicators(df, bench=None):
    """df: OHLCV. bench: optional OHLCV of the index (for relative strength and market regime)."""
    d = clean_frame(df)
    c, h, l, v = d["Close"], d["High"], d["Low"], d["Volume"]
    d["ema20"], d["ema50"] = c.ewm(span=20, adjust=False).mean(), c.ewm(span=50, adjust=False).mean()
    d["sma200"] = c.rolling(200).mean()
    d["rsi"] = rsi(c)
    d["atr"] = atr(h, l, c)
    d["adx"], d["pdi"], d["mdi"] = adx(h, l, c)
    m = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    d["macdh"] = m - m.ewm(span=9, adjust=False).mean()
    d["bb_mid"] = c.rolling(20).mean()
    sd = c.rolling(20).std()
    d["bb_lo"], d["bb_up"] = d["bb_mid"] - 2 * sd, d["bb_mid"] + 2 * sd
    d["bbw_rank"] = ((d["bb_up"] - d["bb_lo"]) / d["bb_mid"]).rolling(120).rank(pct=True)
    d["vol_x"] = v / v.shift(1).rolling(20).mean().replace(0, np.nan)
    d["hh20"] = h.shift(1).rolling(20).max()
    d["obv_up"] = ((np.sign(c.diff()).fillna(0) * v).cumsum().diff(20) > 0).astype(float)

    d["rs63"] = d["rs20"] = np.nan
    d["regime"] = 1.0
    if bench is not None and len(bench):
        b = clean_frame(bench)["Close"].reindex(d.index, method="ffill")
        d["rs63"] = (c / c.shift(63) - 1 - (b / b.shift(63) - 1)) * 100
        d["rs20"] = (c / c.shift(20) - 1 - (b / b.shift(20) - 1)) * 100
        b200, b50 = b.rolling(200).mean(), b.ewm(span=50, adjust=False).mean()
        # 2 = index above 50d and 200d (healthy), 1 = above 200d only (caution), 0 = below 200d (bear)
        d["regime"] = np.where(b > b200, np.where(b > b50, 2.0, 1.0), np.where(b200.notna(), 0.0, 1.0))
    return d


def arrays(d):
    A = {k.lower(): d[k].to_numpy(dtype=float) for k in d.columns}
    A["_dates"] = d.index
    return A


# ---------------------------------------------------------------- setups
def _ok(A, i, *keys):
    return all(not np.isnan(A[k][i]) for k in keys)


def _plan(kind, entry, stop, atr_, struct_target=None):
    """Turn entry/stop into a full plan, or None if the trade does not meet the risk rules."""
    entry, stop = round_up(entry), round_dn(stop)
    risk = entry - stop
    if risk <= 0:
        return None
    if risk < MIN_STOP_ATR * atr_:                       # stop inside normal daily noise: widen it
        stop = round_dn(entry - MIN_STOP_ATR * atr_)
        risk = entry - stop
    if risk > MAX_STOP_ATR * atr_:
        return None                                      # structure too far away: skip, don't force it
    headroom = None
    if struct_target is not None:
        headroom = (struct_target - entry) / risk
        if headroom < T1_R:
            return None                                  # a prior high sits right above: no room to run
    return {
        "kind": kind, "entry": entry, "stop": stop,
        "t1": round_near(entry + T1_R * risk), "t2": round_near(entry + T2_R * risk),
        "max_entry": round_dn(entry + CHASE_R * risk),
        "risk": round(risk, 3), "risk_pct": round(risk / entry * 100, 2),
        "risk_atr": round(risk / atr_, 2), "headroom_r": None if headroom is None else round(headroom, 2),
    }


def detect(A, i):
    """Candidate setups on bar i using only data up to and including bar i (no look-ahead)."""
    if i < MIN_BARS - 1 or not _ok(A, i, "ema20", "ema50", "sma200", "rsi", "atr", "adx", "bb_lo", "hh20"):
        return []
    c, o, h, l = A["close"][i], A["open"][i], A["high"][i], A["low"][i]
    pc = A["close"][i - 1]
    a, r = A["atr"][i], A["rsi"][i]
    rng = h - l
    cpos = (c - l) / rng if rng > 0 else 0.5
    bull = c > o and c > pc and cpos >= 0.5
    out = []

    # 1) trend pullback
    if (A["ema50"][i] > A["sma200"][i] and c > A["sma200"][i] and A["ema50"][i] > A["ema50"][i - 10]
            and A["adx"][i] >= 18 and bull):
        lo3 = A["low"][i - 2:i + 1].min()
        peak = A["close"][i - 20:i + 1].max()
        if (lo3 <= A["ema20"][i] + 0.25 * a and c >= A["ema50"][i] - 0.5 * a
                and (peak - c) / a >= 1.0 and 35 <= r <= 58 and r > A["rsi"][i - 1]):
            p = _plan("pullback", h + tick(h), A["low"][i - 4:i + 1].min() - 0.25 * a, a,
                      struct_target=A["high"][i - 40:i + 1].max())
            if p:
                out.append(p)

    # 2) breakout on volume
    lvl = A["hh20"][i]
    if (c > lvl >= pc and c > A["ema50"][i] > A["sma200"][i] and A["adx"][i] >= 15 and r < 78
            and cpos >= 0.7 and (c - lvl) / a <= 1.2 and _ok(A, i, "vol_x") and A["vol_x"][i] >= 1.4):
        p = _plan("breakout", h + tick(h), min(l, lvl - 0.5 * a) - 0.1 * a, a)
        if p:
            out.append(p)

    # 3) oversold reversal inside a long-term uptrend
    if (c > A["sma200"][i] and bull and r > A["rsi"][i - 1] and c < A["ema20"][i]
            and A["rsi"][i - 2:i + 1].min() <= 33 and A["low"][i - 2:i + 1].min() <= A["bb_lo"][i - 2:i + 1].max() * 1.005):
        p = _plan("reversal", h + tick(h), A["low"][i - 2:i + 1].min() - 0.25 * a, a,
                  struct_target=A["bb_mid"][i])
        if p:
            out.append(p)
    return out


SETUP_NAME = {"pullback": "Trend pullback", "breakout": "Volume breakout", "reversal": "Oversold reversal"}


def score_tech(A, i, p):
    """0-100 technical quality of one candidate. Returns (score, reasons)."""
    c, a = A["close"][i], A["atr"][i]
    s, why = 0, []
    if c > A["sma200"][i]:
        s += 8
    if A["ema20"][i] > A["ema50"][i] > A["sma200"][i]:
        s += 9
        why.append("Trend: 20 EMA > 50 EMA > 200 SMA, price above the 200-day")
    elif A["ema50"][i] > A["sma200"][i]:
        s += 4
        why.append("Trend: 50 EMA above 200 SMA, price above the 200-day")
    adx_, up = A["adx"][i], A["pdi"][i] > A["mdi"][i]
    s += 4 if adx_ >= 25 else 2 if adx_ >= 20 else 0
    s += 4 if up else 0
    if adx_ >= 20:
        why.append(f"Trend strength: ADX {adx_:.0f}" + (" with buyers in control (+DI > -DI)" if up else ""))
    r = A["rsi"][i]
    if A["macdh"][i] > A["macdh"][i - 1]:
        s += 8
        why.append("MACD momentum improving")
    s += 4 if A["macdh"][i] > 0 else 0
    sweet = {"pullback": 40 <= r <= 55, "breakout": 55 <= r <= 72, "reversal": r > A["rsi"][i - 1]}[p["kind"]]
    s += 8 if sweet else 0
    vx = A["vol_x"][i] if _ok(A, i, "vol_x") else 1.0
    s += 10 if vx >= 1.5 else 5 if vx >= 1.0 else 0
    if vx >= 1.3:
        why.append(f"Volume {vx:.1f}x the 20-day average")
    s += 5 if A["obv_up"][i] else 0
    for key, label, pts in (("rs63", "3 months", 8), ("rs20", "1 month", 7)):
        v = A[key][i]
        if np.isnan(v):
            s += pts // 2
        elif v > 0:
            s += pts
            why.append(f"Beating the index over {label} by {v:+.1f} pts")
    s += 8 if p["risk_atr"] <= 1.5 else 4
    s += 7 if p["headroom_r"] is None or p["headroom_r"] >= 3 else 4
    if A["close"][i] > A["ema20"][i]:
        s += 3
    h, l = A["high"][i], A["low"][i]
    if h > l and (c - l) / (h - l) >= 0.8:
        s += 4
        why.append("Strong close near the high of the day")
    if p["kind"] == "breakout" and A["bbw_rank"][i - 1] <= 0.35:
        s += 3
        why.append("Breakout from a volatility squeeze")
    return min(int(s), 100), why


def kind_story(A, i, p):
    r = A["rsi"][i]
    if p["kind"] == "pullback":
        return (f"Pulled back to the 20/50 EMA zone inside an uptrend; RSI {r:.0f} turning up; "
                "bullish reversal bar")
    if p["kind"] == "breakout":
        return (f"Closed above the prior 20-day high ({A['hh20'][i]:.2f}) on strong volume; "
                "not extended from the level")
    return f"Oversold (RSI {A['rsi'][i - 2:i + 1].min():.0f} low) at the lower Bollinger band in an uptrend; bullish bar"


def analyse_at(A, i, regime_adjust=True, kinds=None):
    """Best idea on bar i or None. Includes the market-regime penalty. kinds: optional allowed setups."""
    best = None
    for p in detect(A, i):
        if kinds is not None and p["kind"] not in kinds:
            continue
        sc, why = score_tech(A, i, p)
        reg = A["regime"][i]
        if regime_adjust:
            sc -= 12 if reg == 0 else 5 if reg == 1 else 0
        p = dict(p, score_tech=max(sc, 0), reasons=[kind_story(A, i, p)] + why,
                 atr=round(float(A["atr"][i]), 3), close=round(float(A["close"][i]), 3),
                 signal_idx=int(i), signal_date=str(A["_dates"][i].date()))
        if best is None or p["score_tech"] > best["score_tech"]:
            best = p
    return best


# ---------------------------------------------------------------- trade simulation (live tracker + backtest)
def simulate(A, i, p, max_wait=MAX_WAIT, max_hold=MAX_HOLD, trail=None):
    """
    Walk forward from signal bar i. Conservative rules (a daily bar hides the order of events):
      * entry fills at max(open, trigger); cancelled if it opens above the chase limit, or trades
        through the stop before it triggers, or isn't triggered within max_wait sessions
      * if the stop and a target could both be hit in one bar, the stop is assumed first
      * half is sold at T1 and the stop moves to breakeven; the rest runs to T2, breakeven, or the time stop
    Returns state: pending | cancelled | open | closed (+ r = realised R, r_open = R incl. open part).
    """
    n = len(A["close"])
    entry, stop, t1, t2 = p["entry"], p["stop"], p["t1"], p["t2"]
    fill = None
    last_wait = min(i + max_wait, n - 1)
    for j in range(i + 1, last_wait + 1):
        o, h, l = A["open"][j], A["high"][j], A["low"][j]
        if o > p["max_entry"]:
            return {"state": "cancelled", "why": "gapped above the chase limit"}
        if o <= stop:
            return {"state": "cancelled", "why": "opened below the stop"}
        if h >= entry:
            fill, fj = max(o, entry), j
            break
        if l <= stop:
            return {"state": "cancelled", "why": "hit the stop before the entry triggered"}
    if fill is None:
        if i + max_wait <= n - 1:
            return {"state": "cancelled", "why": "entry not triggered in time"}
        return {"state": "pending", "why": "waiting for the entry trigger"}

    ra = fill - stop                       # actual risk after any gap-up fill
    stage, cur_stop, realised = 0, stop, 0.0
    last_k = min(fj + max_hold, n - 1)
    for k in range(fj, last_k + 1):
        o, h, l, c = A["open"][k], A["high"][k], A["low"][k], A["close"][k]
        if k > fj and o <= cur_stop:                                   # gap through the stop
            return _closed(realised + (1 - 0.5 * stage) * (o - fill) / ra, k, "stopped" if stage == 0 else "breakeven", fill)
        if l <= cur_stop:
            r = realised + (1 - 0.5 * stage) * (cur_stop - fill) / ra
            return _closed(r, k, "stopped" if stage == 0 else "breakeven", fill)
        if stage == 0 and h >= t1:
            realised, stage, cur_stop = 0.5 * (t1 - fill) / ra, 1, fill
            continue                                                   # T2 is checked from the next bar
        if stage == 1 and trail is None and h >= t2:
            return _closed(realised + 0.5 * (t2 - fill) / ra, k, "target2", fill)
        if stage == 1 and trail is not None:             # trailing stop on the second half (no fixed T2)
            cur_stop = max(cur_stop, h - trail * p["atr"])
        if k == last_k and k - fj >= max_hold:
            return _closed(realised + (1 - 0.5 * stage) * (c - fill) / ra, k, "time_exit", fill)
    k = last_k
    c = A["close"][k]
    return {"state": "open", "fill": round(float(fill), 3), "fill_idx": fj, "stage": stage,
            "cur_stop": round(float(cur_stop), 3), "r": round(float(realised), 2),
            "r_open": round(float(realised + (1 - 0.5 * stage) * (c - fill) / ra), 2),
            "last_close": round(float(c), 3), "bars": k - fj}


def _closed(r, k, how, fill):
    return {"state": "closed", "r": round(float(r), 2), "exit_idx": int(k), "how": how, "fill": round(float(fill), 3)}


# ---------------------------------------------------------------- back-test
def backtest(frames, bench=None, min_tech=55, start=MIN_BARS, kinds=None, min_regime=0, need_rs=False,
             t1_r=T1_R, t2_r=T2_R, trail=None, max_hold=MAX_HOLD, cost_pct=0.0):
    """
    frames: {ticker: OHLCV DataFrame}. Replays the live signal + trade rules over history.
    Optional variants: kinds (allowed setups), min_regime (2 = only when the ASX 200 is healthy),
    need_rs (stock must beat the index over 1 and 3 months), t1_r/t2_r (target multiples),
    trail (ATR multiple for a trailing stop on the second half instead of T2), max_hold,
    cost_pct (round-trip brokerage + slippage as % of the entry price, charged in R).
    """
    trades = []
    for t, df in frames.items():
        try:
            A = arrays(add_indicators(df, bench))
        except Exception:
            continue
        n, i = len(A["close"]), start
        while i < n - 1:
            sig = analyse_at(A, i, kinds=kinds)
            ok = sig and sig["score_tech"] >= min_tech and A["regime"][i] >= min_regime
            if ok and need_rs:
                ok = A["rs63"][i] > 0 and A["rs20"][i] > 0
            if ok:
                sig = dict(sig, t1=round_near(sig["entry"] + t1_r * sig["risk"]),
                           t2=round_near(sig["entry"] + t2_r * sig["risk"]))
                res = simulate(A, i, sig, max_hold=max_hold, trail=trail)
                if res["state"] == "closed":
                    net = res["r"] - cost_pct / sig["risk_pct"]
                    trades.append({"ticker": t, "date": sig["signal_date"], "kind": sig["kind"],
                                   "score": sig["score_tech"], "r": round(net, 2), "how": res["how"],
                                   "bars": res["exit_idx"] - (i + 1)})
                    i = res["exit_idx"] + 1
                    continue
                if res["state"] == "open":
                    break
            i += 1
    return sorted(trades, key=lambda x: x["date"])


def _stats(ts):
    if not ts:
        return None
    r = np.array([x["r"] for x in ts])
    wins, loss = r[r > 0], r[r <= 0]
    eq = np.cumsum(r)
    return {"n": len(r), "win_pct": round(100 * len(wins) / len(r), 1), "avg_r": round(float(r.mean()), 2),
            "avg_win": round(float(wins.mean()), 2) if len(wins) else 0.0,
            "avg_loss": round(float(loss.mean()), 2) if len(loss) else 0.0,
            "profit_factor": round(float(wins.sum() / abs(loss.sum())), 2) if loss.sum() < 0 else None,
            "max_dd_r": round(float((np.maximum.accumulate(eq) - eq).max()), 1)}


def summarise_backtest(trades):
    out = {"all": _stats(trades), "by_kind": {}, "by_score": {}}
    for k in sorted({x["kind"] for x in trades}):
        out["by_kind"][k] = _stats([x for x in trades if x["kind"] == k])
    for lo, hi in ((0, 60), (60, 70), (70, 80), (80, 101)):
        s = _stats([x for x in trades if lo <= x["score"] < hi])
        if s:
            out["by_score"][f"{lo}-{min(hi - 1, 100)}"] = s
    return out


# ---------------------------------------------------------------- fundamentals
FINANCIAL = {"Financial Services", "Real Estate"}
CYCLICAL = {"Basic Materials", "Energy"}


def _band(x, bands):
    """bands: [(threshold, score), ...] descending thresholds; first x >= threshold wins."""
    for thr, sc in bands:
        if x >= thr:
            return sc
    return bands[-1][1]


def _num(info, k):
    v = info.get(k)
    return float(v) if isinstance(v, (int, float)) and v == v else None


def score_fundamentals(info, price=None):
    """
    0-100 fundamental quality from Yahoo data, sector-aware, averaged only over what is available.
    Returns (score or None, one-line summary, red_flags list).
    """
    if not info:
        return None, "Fundamentals unavailable", []
    sector = info.get("sector", "")
    fin, cyc = sector in FINANCIAL, sector in CYCLICAL
    comp, wts, flags, bits = [], [], [], []

    roe, pm = _num(info, "returnOnEquity"), _num(info, "profitMargins")
    q = []
    if roe is not None:
        q.append(_band(roe * 100, [(15, 100), (10, 70), (5, 40), (-1e9, 10)]))
        bits.append(f"ROE {roe * 100:.0f}%")
        if roe < 0:
            flags.append("Negative return on equity")
    if pm is not None:
        q.append(_band(pm * 100, [(20, 100), (10, 70), (5, 45), (-1e9, 20)]))
        if pm < 0:
            flags.append("Loss-making (negative profit margin)")
    if q:
        comp.append(sum(q) / len(q)); wts.append(30)

    eg, rg = _num(info, "earningsGrowth"), _num(info, "revenueGrowth")
    g = [_band(x * 100, [(15, 100), (5, 75), (0, 50), (-1e9, 20)]) for x in (eg, rg) if x is not None]
    if g:
        comp.append(sum(g) / len(g)); wts.append(20)
        if eg is not None:
            bits.append(f"earnings growth {eg * 100:+.0f}%")

    fpe, tpe = _num(info, "forwardPE"), _num(info, "trailingPE")
    pe = fpe if fpe and fpe > 0 else (tpe if tpe and tpe > 0 else None)
    if pe:
        v = _band(-pe, [(-15, 90), (-20, 75), (-25, 60), (-35, 40), (-1e9, 20)])
        if fpe and tpe and 0 < fpe < tpe:
            v = min(100, v + 10)
        if cyc:
            v = min(v, 70)       # low P/E on a miner/energy stock often means peak earnings
        comp.append(v); wts.append(20)
        bits.append(f"P/E {tpe:.1f}" + (f" (fwd {fpe:.1f})" if fpe and tpe else "") if tpe else f"fwd P/E {fpe:.1f}")
    elif info.get("trailingEps") is not None and (_num(info, "trailingEps") or 0) < 0:
        flags.append("Negative earnings")

    de = _num(info, "debtToEquity")
    if de is not None and not fin:
        comp.append(_band(-de, [(-50, 100), (-100, 75), (-150, 50), (-1e9, 25)])); wts.append(10)
        if de > 150:
            flags.append(f"High debt (D/E {de:.0f}%)")
    fcf = _num(info, "freeCashflow")
    if fcf is not None and fcf < 0 and not fin:
        flags.append("Negative free cash flow")

    rec, tgt = _num(info, "recommendationMean"), _num(info, "targetMeanPrice")
    an = []
    if rec is not None:
        an.append(_band(-rec, [(-2.0, 100), (-2.5, 80), (-3.0, 55), (-3.5, 35), (-9, 15)]))
        label = "Strong Buy" if rec <= 1.5 else "Buy" if rec <= 2.5 else "Hold" if rec <= 3.5 else "Sell"
        bits.append(f"analysts: {label} ({rec:.1f})")
        if rec > 3.5:
            flags.append("Analyst consensus is Sell")
    if tgt and price:
        up = (tgt / price - 1) * 100
        an.append(_band(up, [(15, 90), (5, 70), (0, 50), (-1e9, 25)]))
        bits.append(f"target {up:+.0f}%")
    if an:
        comp.append(sum(an) / len(an)); wts.append(20)

    rate = _num(info, "dividendRate")
    if rate and price:
        bits.append(f"div yield {rate / price * 100:.1f}%")
        pay = _num(info, "payoutRatio")
        if pay and pay > 1.0 and not fin:
            flags.append(f"Payout ratio {pay * 100:.0f}% (dividend may be strained)")
    if not comp:
        return None, "Fundamentals unavailable", flags
    score = sum(c * w for c, w in zip(comp, wts)) / sum(wts)
    return int(round(score)), " · ".join(bits), flags


def grade(score):
    return "A" if score >= 75 else "B" if score >= 65 else "C" if score >= 55 else "D"
