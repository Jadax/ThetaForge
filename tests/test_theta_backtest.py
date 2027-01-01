"""Tests for the synthetic-chain theta backtester."""
import math

import numpy as np
import pandas as pd
import pytest

from agents.backtest.theta_backtest import (
    ThetaConfig,
    bs_abs_delta,
    bs_price,
    run_portfolio_backtest,
    run_theta_backtest,
    skew_iv,
    strike_for_delta,
)


def test_bs_put_call_parity_and_delta():
    spot, strike, t, iv = 100.0, 105.0, 0.1, 0.25
    call = bs_price(spot, strike, t, iv, "call")
    put = bs_price(spot, strike, t, iv, "put")
    assert call - put == pytest.approx(spot - strike, abs=1e-8)
    assert 0.0 < bs_abs_delta(spot, strike, t, iv, "call") < 1.0
    assert 0.0 < bs_abs_delta(spot, strike, t, iv, "put") < 1.0


def test_strike_for_delta_lands_near_target():
    strike = strike_for_delta(100.0, 35 / 365.0, 0.22, "put", 0.15)
    iv = skew_iv(100.0, strike, 35 / 365.0, 0.22)
    assert bs_abs_delta(100.0, strike, 35 / 365.0, iv, "put") == pytest.approx(0.15, abs=0.01)


def _series(n=620, seed=11, drift=0.0003, vol=0.12):
    rng = np.random.default_rng(seed)
    rets = rng.normal(drift, vol / math.sqrt(252.0), n)
    prices = 100.0 * np.exp(np.cumsum(rets))
    idx = pd.bdate_range("2023-01-02", periods=n)
    return pd.Series(prices, index=idx)


def test_theta_backtest_produces_trades_and_summary():
    close = _series()
    iv = pd.Series(20.0, index=close.index)
    cfg = ThetaConfig(dte_target=35, delta_target=0.15, min_iv_rank=30)
    res = run_theta_backtest(close, iv, cfg, symbol="TEST")
    assert len(res.trades) > 0
    trade = res.trades[0]
    assert trade.risk_per > 0
    assert trade.width > 0
    assert trade.contracts >= 1
    summary = res.summary()
    assert summary["trades"] == len(res.trades)
    assert 0.0 <= summary["win_rate"] <= 100.0
    assert set(summary["exits"]).issubset({"take_profit", "stop", "time_exit", "expiry"})
    assert summary["avg_hold_days"] >= 0


def test_portfolio_backtest_aggregates_symbols():
    a = _series(seed=11)
    b = _series(seed=23)
    res = run_portfolio_backtest({"AAA": a, "BBB": b}, pd.Series(20.0, index=a.index),
                                 ThetaConfig(min_iv_rank=30))
    assert {t.symbol for t in res.trades} <= {"AAA", "BBB"}
    # trades are sorted by entry date
    assert [t.entry_date for t in res.trades] == sorted(t.entry_date for t in res.trades)
