"""Tests for the expiry payoff / PoP math (agents/trade_engine/payoff_math.py)."""
import math

import pytest

from agents.trade_engine.payoff_math import expiry_pnl, payoff_stats


def _bull_put():
    return [
        {"action": "SELL", "option_type": "PUT", "strike": 100},
        {"action": "BUY", "option_type": "PUT", "strike": 95},
    ]


def test_expiry_pnl_piecewise_linear():
    legs = _bull_put()
    assert expiry_pnl(legs, 1.20, 105) == pytest.approx(120.0)
    assert expiry_pnl(legs, 1.20, 100) == pytest.approx(120.0)
    assert expiry_pnl(legs, 1.20, 98.80) == pytest.approx(0.0, abs=1e-6)
    assert expiry_pnl(legs, 1.20, 94) == pytest.approx(-380.0)


def test_payoff_stats_bull_put_pop_and_bounds():
    legs = _bull_put()
    stats = payoff_stats(legs, 1.20, spot=105.0, iv=0.25, dte=35)
    assert stats is not None
    assert stats["max_profit"] == pytest.approx(120.0)
    assert stats["max_loss"] == pytest.approx(-380.0)
    assert stats["breakevens"] and abs(stats["breakevens"][0] - 98.8) < 0.01
    # Risk-neutral P(S_T > 98.8) = N((ln(S0/K) - 0.5*sigma^2) / sigma)
    sigma = 0.25 * math.sqrt(35 / 365.0)
    z = (math.log(105.0 / 98.8) - 0.5 * sigma * sigma) / sigma
    # That is the call-side formula; equivalently 1 - N(z2) where z2 = -z.
    expected_pop = (1.0 - 0.5 * (1.0 + math.erf((-z) / math.sqrt(2.0)))) * 100.0
    assert stats["pop_pct"] == pytest.approx(expected_pop, abs=0.05)
    assert stats["expected_profit"] > 0
    assert stats["expected_loss"] <= 0
    assert stats["expected_pnl"] == pytest.approx(
        stats["expected_profit"] + stats["expected_loss"], rel=1e-6
    )


def test_payoff_stats_debit_spread_is_symmetric_mirror():
    credit_legs = _bull_put()
    # The same strikes as a debit spread (buy the 100 put, sell the 95 put)
    # with net debit 3.80: max profit 120, max loss -380.
    debit_legs = [
        {"action": "BUY", "option_type": "PUT", "strike": 100},
        {"action": "SELL", "option_type": "PUT", "strike": 95},
    ]
    stats = payoff_stats(debit_legs, -3.80, spot=100.0, iv=0.25, dte=35)
    assert stats["max_profit"] == pytest.approx(120.0)
    assert stats["max_loss"] == pytest.approx(-380.0)
    assert 0 < stats["pop_pct"] < 100


def test_known_pop_zero_when_profit_impossible():
    # Buying a call struck far above any plausible move: credit is negative
    # debit so the payoff is negative with negligible probability of profit.
    legs = [{"action": "BUY", "option_type": "CALL", "strike": 100}]
    stats = payoff_stats(legs, -50.0, spot=100.0, iv=0.10, dte=5)
    assert stats is not None
    assert stats["pop_pct"] < 1.0


def test_simulate_exit_stats_distribution_and_determinism():
    from agents.trade_engine.payoff_math import simulate_exit_stats

    legs = _bull_put()
    a = simulate_exit_stats(legs, 1.20, 105.0, 0.25, 35, paths=150, seed=3)
    b = simulate_exit_stats(legs, 1.20, 105.0, 0.25, 35, paths=150, seed=3)
    assert a == b
    total = (a["prob_target_pct"] + a["prob_stop_pct"] +
             a["prob_time_pct"] + a["prob_expiry_pct"])
    assert total == pytest.approx(100.0, abs=1e-6)
    assert 0.0 <= a["expected_hold_days"] <= 35.0
    assert a["prob_target_pct"] > 0.0
    assert isinstance(a["expected_pnl"], float)
