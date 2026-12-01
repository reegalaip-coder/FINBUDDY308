"""Run:  python tests/test_swing_engine.py   (or pytest)"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import numpy as np, pandas as pd
import swing_engine as se


def make(n=700, seed=1, drift=0.0006, vol=0.011, start=50.0):
    rng = np.random.default_rng(seed)
    ret = rng.normal(drift, vol, n)
    close = start * np.exp(np.cumsum(ret))
    op = np.r_[start, close[:-1]] * (1 + rng.normal(0, 0.003, n))
    hi = np.maximum(op, close) * (1 + np.abs(rng.normal(0, 0.005, n)))
    lo = np.minimum(op, close) * (1 - np.abs(rng.normal(0, 0.005, n)))
    vol_ = rng.integers(800_000, 1_500_000, n).astype(float)
    idx = pd.bdate_range("2023-01-02", periods=n)
    return pd.DataFrame({"Open": op, "High": hi, "Low": lo, "Close": close, "Volume": vol_}, index=idx)


def test_tick_rounding():
    assert se.round_up(10.001) == 10.01 and se.round_dn(10.019) == 10.01
    assert se.tick(1.5) == 0.005 and se.tick(150) == 0.01


def test_indicator_sanity():
    d = se.add_indicators(make())
    assert d["rsi"].dropna().between(0, 100).all()
    assert (d["atr"].dropna() > 0).all()
    assert d["adx"].dropna().between(0, 100).all()
    # no look-ahead: indicators on a truncated frame equal those on the full frame
    full, cut = d, se.add_indicators(make().iloc[:500])
    for col in ("ema20", "sma200", "rsi", "atr", "adx", "macdh", "hh20", "vol_x"):
        assert abs(full[col].iloc[499] - cut[col].iloc[499]) < 1e-9, col


def test_plan_rules():
    p = se._plan("pullback", 100.0, 97.0, 2.0)
    assert p["entry"] == 100.0 and p["stop"] == 97.0 and p["t1"] == 104.5 and p["t2"] == 109.0
    assert se._plan("pullback", 100.0, 90.0, 2.0) is None            # stop 5 ATR away: rejected
    assert se._plan("pullback", 100.0, 99.9, 2.0)["risk"] >= 1.6      # tiny stop widened to 0.8 ATR
    assert se._plan("pullback", 100.0, 97.0, 2.0, struct_target=102.0) is None   # no room to run
    assert se._plan("pullback", 100.0, 97.0, 2.0, struct_target=106.0) is not None


def bars(rows):
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
    A = {k: df[k].to_numpy() for k in df.columns}
    return A


PLAN = {"entry": 100.0, "stop": 97.0, "t1": 104.5, "t2": 109.0, "max_entry": 100.9}


def test_sim_full_winner():
    A = bars([(99, 99.5, 98, 99), (99.5, 100.5, 99, 100.2),     # signal, trigger+fill
              (100.5, 105, 100, 104),                              # T1 hit
              (104, 110, 103, 109)])                               # T2 hit
    r = se.simulate(A, 0, PLAN)
    assert r["state"] == "closed" and r["how"] == "target2" and r["r"] == 0.5 * 1.5 + 0.5 * 3.0


def test_sim_stop_and_breakeven():
    A = bars([(99, 99.5, 98, 99), (99.5, 100.5, 99.2, 100.2), (100, 101, 96, 97)])
    assert se.simulate(A, 0, PLAN)["r"] == -1.0
    A = bars([(99, 99.5, 98, 99), (99.5, 100.5, 99.2, 100.2), (100.5, 105, 100, 104), (101, 102, 99.5, 100)])
    r = se.simulate(A, 0, PLAN)
    assert r["how"] == "breakeven" and abs(r["r"] - 0.75) < 1e-9     # half banked at 1.5R, rest out at 0


def test_sim_gaps_and_cancels():
    assert se.simulate(bars([(99, 99.5, 98, 99), (102, 103, 101, 102)]), 0, PLAN)["state"] == "cancelled"  # chase
    assert se.simulate(bars([(99, 99.5, 98, 99), (96, 97, 95, 96)]), 0, PLAN)["state"] == "cancelled"      # below stop
    A = bars([(99, 99.5, 98, 99)] + [(99, 99.8, 98.5, 99)] * 3)
    assert se.simulate(A, 0, PLAN)["state"] == "cancelled"            # never triggered
    A = bars([(99, 99.5, 98, 99), (99, 99.8, 98.5, 99)])
    assert se.simulate(A, 0, PLAN)["state"] == "pending"
    # gap through the stop while open: exits at the open, worse than -1R
    A = bars([(99, 99.5, 98, 99), (99.5, 100.5, 99.2, 100.2), (94, 95, 93, 94)])
    assert se.simulate(A, 0, PLAN)["r"] < -1.0


def test_sim_open_and_time_exit():
    A = bars([(99, 99.5, 98, 99), (99.5, 100.5, 99.2, 100.2), (100.2, 101, 99.5, 100.5)])
    r = se.simulate(A, 0, PLAN)
    assert r["state"] == "open" and r["stage"] == 0
    rows = [(99, 99.5, 98, 99), (99.5, 100.5, 99.2, 100.2)] + [(100.2, 101, 99.5, 100.5)] * 16
    assert se.simulate(bars(rows), 0, PLAN)["how"] == "time_exit"


def test_detect_finds_planned_pullback_and_never_looks_ahead():
    """Build an uptrend, then a dip and bullish turn; the detector must fire on the turn bar."""
    n = 330
    idx = pd.bdate_range("2023-01-02", periods=n)
    c = 50 * np.exp(np.cumsum(np.full(n, 0.0035)))             # steady uptrend
    c[-6:-2] *= np.array([0.985, 0.955, 0.935, 0.925])          # sharp 4-day dip
    c[-2] = c[-3] * 0.99
    c[-1] = c[-2] * 1.015                                       # bullish turn
    o = np.r_[c[0], c[:-1]]
    o[-1] = c[-2] * 0.998
    h, l = np.maximum(o, c) * 1.004, np.minimum(o, c) * 0.996
    df = pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": c, "Volume": np.full(n, 1e6)}, index=idx)
    A = se.arrays(se.add_indicators(df))
    sigs = se.detect(A, n - 1)
    assert sigs, "expected a setup on the turn bar"
    s = se.analyse_at(A, n - 1)
    assert s["stop"] < s["entry"] < s["t1"] < s["t2"] and 0 <= s["score_tech"] <= 100
    # changing FUTURE bars must not change the signal on an earlier bar
    df2 = df.copy(); df2.iloc[-1] = df2.iloc[-1] * 0.5
    A2 = se.arrays(se.add_indicators(df2))
    assert se.detect(A, n - 2) == se.detect(A2, n - 2)


def test_backtest_runs_and_is_consistent():
    frames = {f"T{k}": make(seed=k, drift=0.0007) for k in range(6)}
    bench = make(seed=99, drift=0.0004)
    trades = se.backtest(frames, bench, min_tech=50)
    s = se.summarise_backtest(trades)
    assert trades, "synthetic uptrends should generate some trades"
    assert s["all"]["n"] == len(trades)
    assert all(-3 < t["r"] < 3.1 for t in trades)                # R bounded by stop gap / 3R target
    assert sum(v["n"] for v in s["by_kind"].values()) == len(trades)


def test_fundamentals():
    good = {"sector": "Financial Services", "returnOnEquity": 0.14, "profitMargins": 0.3, "earningsGrowth": 0.08,
            "revenueGrowth": 0.06, "forwardPE": 17, "trailingPE": 19, "recommendationMean": 2.3,
            "targetMeanPrice": 165, "dividendRate": 4.5, "debtToEquity": 900}
    sc, txt, fl = se.score_fundamentals(good, 150)
    assert 60 <= sc <= 95 and "P/E" in txt and not fl              # bank: huge D/E ignored
    bad = {"sector": "Technology", "returnOnEquity": -0.1, "profitMargins": -0.2, "debtToEquity": 300,
           "recommendationMean": 4.0, "freeCashflow": -5}
    sc2, _, fl2 = se.score_fundamentals(bad, 10)
    assert sc2 < 35 and len(fl2) >= 3
    assert se.score_fundamentals({}, 10)[0] is None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for f in fns:
        f(); print("ok  ", f.__name__)
    print(f"{len(fns)} passed")
