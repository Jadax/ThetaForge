"""Offline parameter sweep for the theta sleeve on synthetic chains.

Usage:
  python scripts/backtest_theta.py                      # default grid, 10y
  python scripts/backtest_theta.py --symbols SPY,QQQ,IWM --period 6y
  python scripts/backtest_theta.py --single --dte 35 --delta 15 --tp 0.5 --stop 2

Data comes from yfinance (free). IV baseline is ^VIX/100 for index ETFs;
other symbols fall back to 20-day realized vol * vrp_mult when ^VIX is not
applicable. Results are approximate — compare variants, don't chase decimals.
"""
from __future__ import annotations

import argparse
import itertools
import os
import sys
from dataclasses import asdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

from agents.backtest.theta_backtest import (  # noqa: E402
    ThetaConfig,
    run_portfolio_backtest,
)


def _download(symbols, period):
    import yfinance as yf
    data = {}
    for sym in symbols:
        try:
            df = yf.download(sym, period=period, interval="1d", auto_adjust=True, progress=False)
            if df is not None and len(df) > 80:
                close = df["Close"]
                if hasattr(close, "columns"):
                    close = close.iloc[:, 0]
                data[sym] = close.dropna()
        except Exception as exc:
            print(f"skip {sym}: {exc}", file=sys.stderr)
    vix = None
    try:
        vdf = yf.download("^VIX", period=period, interval="1d", auto_adjust=True, progress=False)
        if vdf is not None and len(vdf) > 80:
            v = vdf["Close"]
            vix = v.iloc[:, 0] if hasattr(v, "columns") else v
            vix = vix.dropna()
    except Exception:
        pass
    return data, vix


def _row(label, summary):
    return (
        f"{label:<44} trades={summary['trades']:>4} win={summary['win_rate']:>5.1f}% "
        f"total=${summary['total_pnl']:>9.0f} avg=${summary['avg_pnl']:>6.1f} "
        f"avgR={summary['avg_r']:>6.2f} hold={summary['avg_hold_days']:>5.1f}d "
        f"maxDD=${summary['max_drawdown']:>7.0f}"
    )


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="SPY,QQQ,IWM,DIA,SMH,TLT,GLD,XLE")
    ap.add_argument("--period", default="10y")
    ap.add_argument("--single", action="store_true", help="run one config instead of the grid")
    ap.add_argument("--dte", type=int, default=35)
    ap.add_argument("--delta", type=float, default=0.15)
    ap.add_argument("--tp", type=float, default=0.50)
    ap.add_argument("--stop", type=float, default=2.0)
    ap.add_argument("--iv-rank", type=float, default=30.0)
    args = ap.parse_args(argv)

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    data, vix = _download(symbols, args.period)
    if not data:
        print("No data downloaded.")
        return 1
    print(f"Loaded {len(data)} symbols: {', '.join(data)}  (vix={'yes' if vix is not None else 'no'})")

    if args.single:
        cfg = ThetaConfig(dte_target=args.dte, delta_target=args.delta, tp_pct=args.tp,
                          stop_mult=args.stop or None, min_iv_rank=args.iv_rank)
        res = run_portfolio_backtest(data, vix, cfg)
        print(_row(str(asdict(cfg)), res.summary()))
        return 0

    rows = []
    grid = itertools.product([30, 45], [0.15, 0.20], [0.50, 0.75], [2.0, 3.0, None], [30.0])
    for dte, delta, tp, stop, iv_rank in grid:
        cfg = ThetaConfig(dte_target=dte, delta_target=delta, tp_pct=tp,
                          stop_mult=stop, min_iv_rank=iv_rank)
        summary = run_portfolio_backtest(data, vix, cfg).summary()
        label = f"dte={dte} delta={delta:.2f} tp={tp:.2f} stop={stop} ivr>={iv_rank:.0f}"
        rows.append((summary["avg_r"], label, summary))
    rows.sort(key=lambda r: (r[0], r[2]["total_pnl"]), reverse=True)
    print("\nRanked by avg R per trade (same synthetic data):")
    for _, label, summary in rows:
        print(_row(label, summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
