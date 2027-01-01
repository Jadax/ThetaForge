"""
Tests for the Trade Recommendation Engine.
Covers ROI calculator, analytics, strategy scorer, recommender,
and unusual activity detector.
"""
import math
import sys
import os
import pytest
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents.trade_engine.models import (
    AccountInfo, RiskTolerance, MarketRegime, Direction, GEXRegime,
    StrategyType, OptionContract, StrategyLeg,
)
from agents.trade_engine.roi_calculator import ROICalculator
from agents.trade_engine.analytics import OptionsAnalytics
from agents.trade_engine.strategy_scorer import StrategyScorer
from agents.trade_engine.recommender import (
    TradeRecommender, MIN_COMPOSITE_SCORE, MIN_IV_RANK_SELL,
    MIN_IV_RANK_BUY, MAX_VIX_SELL, MIN_IRON_CONDOR_CREDIT_TO_WIDTH,
    MIN_CREDIT_SPREAD_CREDIT_TO_WIDTH, MIN_CREDIT_SPREAD_LEG_OI,
    MIN_SINGLE_LEG_OI, MAX_CORRELATED_POSITIONS,
)
from agents.flow_analysis.unusual_activity import UnusualActivityDetector
from agents.trade_engine import alerts as alerts_module
from agents.trade_engine import signal_tracker as tracker_module
from agents.trade_engine import recommender as recommender_module
from agents.trade_engine.alerts import AlertEngine, AlertType
from agents.trade_engine.signal_tracker import SignalTracker


# ============================================================
# ROI Calculator Tests
# ============================================================

def test_csp_roi_basic():
    calc = ROICalculator()
    roi = calc.csp_roi(strike=100, premium=2.50, dte=30, stock_price=105)
    assert roi["strategy"] == "cash_secured_put"
    assert roi["strike"] == 100
    assert roi["premium"] == 2.50
    assert roi["capital_required"] == 10000
    assert roi["premium_collected"] == 250
    assert roi["premium_yield_pct"] == 2.5
    assert roi["annualized_return_pct"] > 0
    assert roi["breakeven"] == 97.50


def test_csp_roi_annualized():
    calc = ROICalculator()
    roi_30 = calc.csp_roi(strike=100, premium=2.0, dte=30, stock_price=105)
    roi_45 = calc.csp_roi(strike=100, premium=3.0, dte=45, stock_price=105)
    # Longer DTE with proportionally more premium should have different annualized
    assert roi_30["annualized_return_pct"] > 0
    assert roi_45["annualized_return_pct"] > 0


def test_csp_roi_otm_pct():
    calc = ROICalculator()
    roi = calc.csp_roi(strike=95, premium=1.0, dte=30, stock_price=100)
    assert roi["otm_pct"] == -5.0  # Strike is 5% below stock


def test_cc_roi_basic():
    calc = ROICalculator()
    roi = calc.covered_call_roi(strike=110, premium=3.0, dte=30, stock_price=105)
    assert roi["strategy"] == "covered_call"
    assert roi["capital_required"] == 10500
    assert roi["premium_yield_pct"] > 0
    assert roi["max_profit"] > 0


def test_credit_spread_roi():
    calc = ROICalculator()
    roi = calc.credit_spread_roi(
        short_strike=100, long_strike=95, credit=1.50, dte=30,
        stock_price=105, spread_type="put"
    )
    assert roi["strategy"] == "put_credit_spread"
    assert roi["width"] == 5
    assert roi["credit"] == 1.50
    assert roi["max_profit"] == 150
    assert roi["capital_required"] == 350
    assert roi["annualized_return_pct"] > 0


def test_iron_condor_roi():
    calc = ROICalculator()
    roi = calc.iron_condor_roi(
        put_short=95, put_long=90, call_short=110, call_long=115,
        credit=2.0, dte=30, stock_price=100
    )
    assert roi["strategy"] == "iron_condor"
    assert roi["max_profit"] == 200
    assert roi["probability_of_profit"] > 0


def test_iron_condor_uses_wider_wing_for_risk():
    calc = ROICalculator()
    roi = calc.iron_condor_roi(95, 92, 105, 104, 0.50, 30, 100, iv=0.20)
    assert roi["max_loss"] == 250.0


def test_iv_based_pop_respects_option_direction():
    calc = ROICalculator()
    assert calc._approx_pop_otm(100, 90, 30, "put", 0.20) > 50
    assert calc._approx_pop_otm(100, 110, 30, "call", 0.20) > 50


def test_rank_opportunities():
    calc = ROICalculator()
    opps = [
        {"annualized_return_pct": 10, "symbol": "A"},
        {"annualized_return_pct": 50, "symbol": "B"},
        {"annualized_return_pct": 30, "symbol": "C"},
    ]
    ranked = calc.rank_opportunities(opps)
    assert ranked[0]["symbol"] == "B"
    assert ranked[1]["symbol"] == "C"
    assert ranked[2]["symbol"] == "A"


def test_scan_all_strikes_csp():
    calc = ROICalculator()
    chain = [
        {"strike": 95, "option_type": "PUT", "last": 0.50, "bid": 0.40, "ask": 0.60, "volume": 100, "open_interest": 500, "dte": 30, "symbol": "TEST"},
        {"strike": 100, "option_type": "PUT", "last": 2.00, "bid": 1.80, "ask": 2.20, "volume": 500, "open_interest": 1000, "dte": 30, "symbol": "TEST"},
        {"strike": 105, "option_type": "PUT", "last": 5.00, "bid": 4.80, "ask": 5.20, "volume": 200, "open_interest": 300, "dte": 30, "symbol": "TEST"},
    ]
    results = calc.scan_all_strikes_csp(chain, stock_price=102, dte=30)
    assert len(results) > 0
    assert results[0]["annualized_return_pct"] >= results[-1]["annualized_return_pct"]


# ============================================================
# Analytics Tests
# ============================================================

def test_max_pain():
    analytics = OptionsAnalytics()
    chain = [
        {"strike": 90, "option_type": "CALL", "open_interest": 1000},
        {"strike": 95, "option_type": "CALL", "open_interest": 2000},
        {"strike": 100, "option_type": "CALL", "open_interest": 5000},
        {"strike": 105, "option_type": "CALL", "open_interest": 2000},
        {"strike": 90, "option_type": "PUT", "open_interest": 1500},
        {"strike": 95, "option_type": "PUT", "open_interest": 3000},
        {"strike": 100, "option_type": "PUT", "open_interest": 5000},
        {"strike": 105, "option_type": "PUT", "open_interest": 2500},
    ]
    result = analytics.max_pain(chain)
    assert result["max_pain_strike"] > 0
    assert result["call_wall"] > 0
    assert result["put_floor"] > 0


def test_max_pain_empty():
    analytics = OptionsAnalytics()
    result = analytics.max_pain([])
    assert result["max_pain_strike"] == 0


def test_expected_move():
    analytics = OptionsAnalytics()
    em = analytics.expected_move(stock_price=100, iv=0.20, dte=30)
    assert em["expected_move_1sd"] > 0
    assert em["upper_1sd"] > 100
    assert em["lower_1sd"] < 100
    assert em["expected_move_pct"] > 0
    assert em["upper_2sd"] > em["upper_1sd"]
    assert em["lower_2sd"] < em["lower_1sd"]


def test_expected_move_with_straddle():
    analytics = OptionsAnalytics()
    em = analytics.expected_move(stock_price=100, iv=0.20, dte=30, atm_straddle_price=5.0)
    assert em["expected_move_1sd"] == 5.0
    assert em["method"] == "straddle"


def test_nvrp_positive():
    analytics = OptionsAnalytics()
    nvrp = analytics.net_volatility_risk_premium(iv=0.30, hv_20=0.20)
    assert nvrp["nvrp"] > 0
    assert nvrp["recommendation"] == "sell_premium"


def test_nvrp_negative():
    analytics = OptionsAnalytics()
    nvrp = analytics.net_volatility_risk_premium(iv=0.15, hv_20=0.25)
    assert nvrp["nvrp"] < 0
    assert nvrp["recommendation"] == "buy_premium"


def test_nvrp_neutral():
    analytics = OptionsAnalytics()
    nvrp = analytics.net_volatility_risk_premium(iv=0.20, hv_20=0.20)
    assert nvrp["regime"] == "neutral"


def test_nvrp_regimes_use_decimal_volatility_units():
    analytics = OptionsAnalytics()
    assert analytics.net_volatility_risk_premium(iv=0.24, hv_20=0.20)["regime"] == "sell_vol"
    assert analytics.net_volatility_risk_premium(iv=0.16, hv_20=0.20)["regime"] == "buy_vol"


def test_probability_of_touch():
    analytics = OptionsAnalytics()
    # ATM should be high (close to 100 since 0 distance)
    pot = analytics.probability_of_touch(100, 100, 0.20, 30)
    assert pot > 0
    # Far OTM should be lower than near-OTM
    pot_near = analytics.probability_of_touch(100, 105, 0.20, 30)
    pot_far = analytics.probability_of_touch(100, 150, 0.20, 30)
    assert pot_near > pot_far


def test_support_resistance():
    analytics = OptionsAnalytics()
    chain = [
        {"strike": 90, "option_type": "PUT", "open_interest": 15000},
        {"strike": 95, "option_type": "PUT", "open_interest": 8000},
        {"strike": 105, "option_type": "CALL", "open_interest": 12000},
        {"strike": 110, "option_type": "CALL", "open_interest": 20000},
    ]
    result = analytics.support_resistance_from_oi(chain, stock_price=100)
    assert len(result["support"]) > 0
    assert len(result["resistance"]) > 0
    assert result["support"][0]["strength"] in ("strong", "moderate", "weak")


# ============================================================
# Strategy Scorer Tests
# ============================================================

def test_score_iron_condor_neutral():
    scorer = StrategyScorer()
    market = {"iv_rank": 70, "vix": 25, "trend": "neutral"}
    option = {"iv": 0.25, "dte": 35, "volume": 500, "open_interest": 1000,
              "bid": 2.0, "ask": 2.5, "credit": 2.0, "max_profit": 200, "max_loss": 300}
    tech = {"trend": "neutral", "rsi": 50, "macd_signal": "neutral"}
    score = scorer.score_strategy(StrategyType.IRON_CONDOR, market, option, tech)
    assert 0 <= score["composite_score"] <= 100
    assert 0 <= score["edge_score"] <= 100
    assert 0 <= score["risk_reward_score"] <= 100
    assert 0 <= score["technical_score"] <= 100
    assert 0 <= score["theta_score"] <= 100
    assert 0 <= score["liquidity_score"] <= 100


def test_score_csp_high_iv():
    scorer = StrategyScorer()
    market = {"iv_rank": 80, "vix": 30, "trend": "neutral"}
    option = {"iv": 0.35, "dte": 30, "volume": 1000, "open_interest": 2000,
              "bid": 3.0, "ask": 3.5, "credit": 3.0, "max_profit": 300, "max_loss": 700}
    tech = {"trend": "neutral", "rsi": 50, "macd_signal": "neutral"}
    score = scorer.score_strategy(StrategyType.CASH_SECURED_PUT, market, option, tech)
    assert score["composite_score"] > 0


def test_rank_strategies():
    scorer = StrategyScorer()
    candidates = [
        {"composite_score": 40, "strategy": "A"},
        {"composite_score": 80, "strategy": "B"},
        {"composite_score": 60, "strategy": "C"},
    ]
    ranked = scorer.rank_strategies(candidates)
    assert ranked[0]["strategy"] == "B"
    assert ranked[1]["strategy"] == "C"
    assert ranked[2]["strategy"] == "A"


# ============================================================
# Unusual Activity Detector Tests
# ============================================================

def test_detect_volume_spike():
    detector = UnusualActivityDetector()
    chain = [
        {"strike": 100, "option_type": "CALL", "expiry": "2026-08-15", "dte": 30,
         "volume": 5000, "open_interest": 1000, "bid": 2.0, "ask": 2.5, "last": 2.25,
         "symbol": "TEST"},
    ]
    signals = detector.scan_chain(chain, stock_price=100)
    assert len(signals) > 0
    assert signals[0]["vol_oi_ratio"] == 5.0
    assert "Volume 5.0x OI" in signals[0]["signals"]


def test_detect_large_block():
    detector = UnusualActivityDetector()
    chain = [
        {"strike": 100, "option_type": "CALL", "expiry": "2026-08-15", "dte": 30,
         "volume": 500, "open_interest": 1000, "bid": 10.0, "ask": 10.5, "last": 10.25,
         "symbol": "TEST"},
    ]
    signals = detector.scan_chain(chain, stock_price=100)
    assert len(signals) > 0
    assert signals[0]["total_premium"] > 100000


def test_detect_sweep_orders():
    detector = UnusualActivityDetector()
    chain = [
        {"strike": 100, "option_type": "CALL", "expiry": "2026-08-15", "dte": 30,
         "volume": 3000, "open_interest": 500, "bid": 2.0, "ask": 2.5, "last": 2.25,
         "symbol": "TEST"},
    ]
    sweeps = detector.detect_sweep_orders(chain, stock_price=100)
    assert len(sweeps) > 0
    assert sweeps[0]["signal"] == "sweep_detected"


def test_aggregate_signals():
    detector = UnusualActivityDetector()
    unusual = [
        {"direction": "bullish", "total_premium": 200000},
        {"direction": "bearish", "total_premium": 50000},
    ]
    result = detector.aggregate_signals(unusual, [], [])
    assert result["bias"] == "bullish"
    assert result["net_sentiment"] > 0


def test_low_volume_filtered():
    detector = UnusualActivityDetector()
    chain = [
        {"strike": 100, "option_type": "CALL", "expiry": "2026-08-15", "dte": 30,
         "volume": 5, "open_interest": 10, "bid": 2.0, "ask": 2.5, "last": 2.25,
         "symbol": "TEST"},
    ]
    signals = detector.scan_chain(chain, stock_price=100)
    assert len(signals) == 0  # Below minimum threshold


# ============================================================
# Recommender Integration Tests
# ============================================================

def test_recommender_uses_strict_dashboard_score_floor():
    """Only strong, independently qualified setups may reach the dashboard."""
    assert MIN_COMPOSITE_SCORE == 70.0
    recommender = TradeRecommender()
    assert recommender._passes_quality_gate({"composite_score": 70, "edge_score": 60}, {"probability_of_profit": 55})
    assert not recommender._passes_quality_gate({"composite_score": 66, "edge_score": 61}, {"probability_of_profit": 58})
    assert not recommender._passes_quality_gate({"composite_score": 75, "edge_score": 59}, {"probability_of_profit": 80})
    assert not recommender._passes_quality_gate({"composite_score": 80, "edge_score": 80}, {"probability_of_profit": 54})

def test_recommender_debit_composite_floor_is_scorer_baseline():
    """Debit spreads buy premium only when the IV-Rank ceiling authorizes it,
    so their composite floor stays at the scorer's baseline (70) even as the
    sell-side aggregate was briefly loosened to 65. A 75 floor made every buy
    structure structurally unreachable over the Oct 2026 live chain sweep
    (best measured 69.9)."""
    recommender = TradeRecommender()
    # Debit floor: 70 with edge/POP for the debit path passes.
    assert recommender._passes_quality_gate(
        {"composite_score": 70, "edge_score": 60},
        {"probability_of_profit": 45},
        "call_debit", None,
    )
    assert not recommender._passes_quality_gate(
        {"composite_score": 69.9, "edge_score": 60},
        {"probability_of_profit": 45},
        "call_debit", None,
    )
    assert not recommender._passes_quality_gate(
        {"composite_score": 69, "edge_score": 60},
        {"probability_of_profit": 45},
        "call_debit", None,
    )
    # Sell-family bar restored to 70 (Oct 24 2026): the 65 loosening was
    # compensating for the decimal-vs-points edge bug, now fixed.
    assert not recommender._passes_quality_gate(
        {"composite_score": 69.9, "edge_score": 60},
        {"probability_of_profit": 55},
        "bull_put", {"iv_rank": 50, "vix": 20, "iv": 0.35, "hv_20": 0.30},
    )


def test_sell_family_has_a_lower_edge_floor_than_debit():
    """Sell-side edge is centred on 50 and subtracts below IVR 50, so the 60
    floor rejected every ordinary rich-vol setup; sell structures get 55,
    debit structures keep 60, and both still require composite 70 + POP."""
    recommender = TradeRecommender()
    nvrp = {"iv_rank": 50, "vix": 20, "iv": 0.35, "hv_20": 0.30}
    assert recommender._passes_quality_gate(
        {"composite_score": 72, "edge_score": 56},
        {"probability_of_profit": 60},
        "bear_call", nvrp,
    )
    assert not recommender._passes_quality_gate(
        {"composite_score": 72, "edge_score": 54},
        {"probability_of_profit": 60},
        "bear_call", nvrp,
    )
    assert not recommender._passes_quality_gate(
        {"composite_score": 72, "edge_score": 56},
        {"probability_of_profit": 60},
        "call_debit", nvrp,
    )
    assert not recommender._passes_quality_gate(
        {"composite_score": 69.9, "edge_score": 60},
        {"probability_of_profit": 55},
        "bull_put", nvrp,
    )

def test_recommender_creates_account():
    rec = TradeRecommender()
    account = AccountInfo(
        total_equity=100000,
        buying_power=200000,
        cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE,
    )
    assert account.total_equity == 100000
    assert account.risk_tolerance == RiskTolerance.MODERATE


def test_recommender_empty_chains():
    rec = TradeRecommender()
    account = AccountInfo(
        total_equity=100000,
        buying_power=200000,
        cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE,
    )
    output = rec.generate_recommendations(
        account=account,
        market_data={"vix": 20},
        option_chains={},
        technical_data={},
        flow_data={},
        volatility_data={"iv": 0.20, "hv_20": 0.18, "iv_rank": 50, "dte": 30},
    )
    assert len(output.recommendations) == 0
    assert output.account_summary.total_equity == 100000


def test_recommender_with_chain():
    rec = TradeRecommender()
    account = AccountInfo(
        total_equity=100000,
        buying_power=200000,
        cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE,
    )
    chain = [
        {"strike": 95, "option_type": "PUT", "expiry": "2026-08-15", "dte": 30,
         "volume": 500, "open_interest": 1000, "bid": 1.0, "ask": 1.5, "last": 1.25,
         "symbol": "AAPL", "iv": 0.25, "delta": -0.3},
        {"strike": 100, "option_type": "PUT", "expiry": "2026-08-15", "dte": 30,
         "volume": 1000, "open_interest": 2000, "bid": 2.5, "ask": 3.0, "last": 2.75,
         "symbol": "AAPL", "iv": 0.25, "delta": -0.5},
        {"strike": 105, "option_type": "CALL", "expiry": "2026-08-15", "dte": 30,
         "volume": 800, "open_interest": 1500, "bid": 2.0, "ask": 2.5, "last": 2.25,
         "symbol": "AAPL", "iv": 0.25, "delta": 0.5},
        {"strike": 110, "option_type": "CALL", "expiry": "2026-08-15", "dte": 30,
         "volume": 300, "open_interest": 800, "bid": 1.0, "ask": 1.5, "last": 1.25,
         "symbol": "AAPL", "iv": 0.25, "delta": 0.3},
    ]
    output = rec.generate_recommendations(
        account=account,
        market_data={"vix": 25, "AAPL_price": 100},
        option_chains={"AAPL": chain},
        technical_data={"AAPL": {"trend": "neutral", "rsi": 50, "macd_signal": "neutral"}},
        flow_data={},
        volatility_data={"iv": 0.25, "hv_20": 0.20, "iv_rank": 60, "dte": 30},
    )
    # Should have at least some recommendations
    assert isinstance(output.recommendations, list)
    assert output.market_context["vix"] == 25


def test_stock_detail_can_keep_multiple_qualified_structures():
    """Per-stock detail may show alternatives without weakening risk filters."""
    recommender = TradeRecommender()
    account = AccountInfo(
        total_equity=100000,
        buying_power=100000,
        cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE,
        max_positions=3,
    )
    candidates = [
        {"symbol": "AAPL", "capital_required": 500, "delta_impact": 0.05, "vega_impact": 0.01},
        {"symbol": "AAPL", "capital_required": 600, "delta_impact": 0.04, "vega_impact": 0.01},
    ]
    portfolio = {"net_delta": 0, "net_vega": 0}

    headline = recommender._select_recommendations(candidates, account, portfolio, 2000)
    detail = recommender._select_recommendations(
        candidates, account, portfolio, 2000, diversify_underlyings=False
    )

    assert len(headline) == 1
    assert len(detail) == 2


def test_recommender_preserves_actual_market_context_and_otm_credit_geometry():
    recommender = TradeRecommender()
    context = recommender._strategy_market_context(
        {"iv": 0.30, "hv_20": 0.20, "iv_rank": 78, "vix": 26},
        {"trend": "bullish"},
    )
    assert context == {"iv_rank": 78, "vix": 26, "trend": "bullish", "hv_20": 0.20}

    # A bear-call spread must be sold above spot; otherwise it is not the
    # defined-risk bearish structure the dashboard claims it to be.
    below_spot_short_call = {"strike": 95, "bid": 2, "ask": 2.1, "last": 2, "volume": 100, "open_interest": 1000}
    higher_long_call = {"strike": 105, "bid": 1, "ask": 1.1, "last": 1, "volume": 100, "open_interest": 1000}
    assert recommender._score_bear_call(
        "TEST", 100, below_spot_short_call, higher_long_call, 30,
        MarketRegime.BEARISH, {"trend": "bearish"}, {},
        {"iv": 0.30, "hv_20": 0.20, "iv_rank": 78, "vix": 26}, 2000, 10000,
    ) is None


def test_credit_spreads_use_executable_bid_ask_not_stale_last_trade():
    recommender = TradeRecommender()
    short_call = {"bid": 0.20, "ask": 0.25, "last": 0.95}
    long_call = {"bid": 0.08, "ask": 0.10, "last": 0.08}
    assert recommender._executable_credit(short_call, long_call) == 0.10
    assert recommender._executable_credit({"bid": 0, "last": 0.95}, long_call) is None


# ============================================================
# TastyTrade / ORATS Professional Volatility Gates
# ============================================================

def test_volatility_gate_blocks_selling_when_iv_cheap():
    """Selling premium requires an elevated IV Rank (>= MIN_IV_RANK_SELL)."""
    recommender = TradeRecommender()
    for strategy in ("csp", "cc", "bull_put", "bear_call", "iron_condor"):
        assert not recommender._passes_volatility_gate(
            strategy, {"iv_rank": MIN_IV_RANK_SELL - 1, "vix": 20, "iv": 0.30, "hv_20": 0.20}
        )
        assert recommender._passes_volatility_gate(
            strategy, {"iv_rank": MIN_IV_RANK_SELL, "vix": 20, "iv": 0.30, "hv_20": 0.20}
        )


def test_volatility_gate_blocks_selling_in_vix_spike():
    """No premium selling above the crash-regime VIX ceiling."""
    recommender = TradeRecommender()
    assert not recommender._passes_volatility_gate(
        "csp", {"iv_rank": 80, "vix": MAX_VIX_SELL + 1, "iv": 0.40, "hv_20": 0.30}
    )
    assert recommender._passes_volatility_gate(
        "csp", {"iv_rank": 80, "vix": MAX_VIX_SELL, "iv": 0.40, "hv_20": 0.30}
    )


def test_volatility_gate_requires_iv_above_hv_for_selling():
    """Selling requires a positive volatility risk premium (IV > HV)."""
    recommender = TradeRecommender()
    assert not recommender._passes_volatility_gate(
        "bull_put", {"iv_rank": 70, "vix": 20, "iv": 0.15, "hv_20": 0.20}
    )
    assert recommender._passes_volatility_gate(
        "bull_put", {"iv_rank": 70, "vix": 20, "iv": 0.21, "hv_20": 0.20}
    )


def test_volatility_gate_only_buys_when_iv_cheap():
    """Debit spreads are only authorized when IV Rank is depressed."""
    recommender = TradeRecommender()
    assert not recommender._passes_volatility_gate(
        "call_debit", {"iv_rank": MIN_IV_RANK_BUY + 1, "vix": 20}
    )
    assert recommender._passes_volatility_gate(
        "call_debit", {"iv_rank": MIN_IV_RANK_BUY, "vix": 20}
    )


def test_quality_gate_applies_volatility_to_sell_structures():
    recommender = TradeRecommender()
    strong = {"composite_score": 80, "edge_score": 80}
    high_pop = {"probability_of_profit": 70}
    # Score passes but IV Rank is too low to sell premium.
    assert not recommender._passes_quality_gate(
        strong, high_pop, "csp", {"iv_rank": 10, "vix": 20, "iv": 0.30, "hv_20": 0.20}
    )
    assert recommender._passes_quality_gate(
        strong, high_pop, "csp", {"iv_rank": 60, "vix": 20, "iv": 0.30, "hv_20": 0.20}
    )


def test_spread_requires_liquid_short_leg():
    """Spreads must have a liquid short (executed) leg like singles do."""
    recommender = TradeRecommender()
    illiquid = {"strike": 90, "bid": 2, "ask": 2.1, "volume": 0, "open_interest": 0}
    long_put = {"strike": 85, "bid": 0.5, "ask": 0.6, "volume": 500, "open_interest": 1000}
    assert recommender._score_bull_put(
        "TEST", 100, illiquid, long_put, 30, MarketRegime.NEUTRAL,
        {"trend": "neutral"}, {}, {"iv": 0.30, "hv_20": 0.20, "iv_rank": 70, "vix": 20},
        2000, 10000,
    ) is None


def test_opscanbot_execution_floors_require_open_interest_and_credit_to_width():
    """Verticals require liquid legs and meaningful credit, not just a high score."""
    recommender = TradeRecommender()
    liquid = {"open_interest": MIN_CREDIT_SPREAD_LEG_OI}
    assert recommender._passes_credit_spread_execution_gate(
        liquid, liquid, MIN_CREDIT_SPREAD_CREDIT_TO_WIDTH * 5, 5
    )
    assert not recommender._passes_credit_spread_execution_gate(
        {"open_interest": MIN_CREDIT_SPREAD_LEG_OI - 1}, liquid, 1.5, 5
    )
    assert not recommender._passes_credit_spread_execution_gate(liquid, liquid, 1.24, 5)
    assert recommender._has_minimum_open_interest(
        {"open_interest": MIN_SINGLE_LEG_OI}, MIN_SINGLE_LEG_OI
    )
    assert not recommender._has_minimum_open_interest(
        {"open_interest": MIN_SINGLE_LEG_OI - 1}, MIN_SINGLE_LEG_OI
    )


def test_iron_condor_requires_credit_to_width():
    """Iron condors must collect at least 1/3 of the wing width."""
    recommender = TradeRecommender()
    def make_option(strike, bid, ask, delta=0.2):
        return {"strike": strike, "bid": bid, "ask": ask, "volume": 1000,
                "open_interest": 5000, "delta": delta}
    # Wings are 5 wide on each side but the combined credit is only 0.90
    # (0.18 of width) â€” far below the 1/3 threshold.
    thin_puts = [make_option(85, 0.25, 0.30, -0.1), make_option(90, 0.75, 0.80, -0.2), make_option(95, 1.75, 1.80, -0.35)]
    thin_calls = [make_option(105, 1.75, 1.80, 0.35), make_option(110, 0.75, 0.80, 0.2), make_option(115, 0.25, 0.30, 0.1)]
    assert recommender._score_iron_condor(
        "TEST", 100, thin_puts, thin_calls, 30, MarketRegime.NEUTRAL,
        {"trend": "neutral"}, {}, {"iv": 0.30, "hv_20": 0.20, "iv_rank": 70, "vix": 20},
        2000, 10000,
    ) is None


def test_kelly_uses_payoff_ratio_not_win_rate():
    """kelly_fraction is real half-Kelly, not a raw win-rate estimate."""
    recommender = TradeRecommender()
    # 80% POP with a 150/350 payoff: positive half-Kelly.
    kelly = recommender._calculate_kelly(
        {"credit": 1.5}, {"max_profit": 150, "max_loss": 350, "probability_of_profit": 80}
    )
    assert 0 < kelly <= 0.5
    # A CSP-like payoff (max profit << max loss) sizes to zero Kelly.
    assert recommender._calculate_kelly(
        {"premium": 3.0}, {"max_loss": 9700, "probability_of_profit": 85}
    ) == 0.0


def test_selection_respects_leg_greeks():
    """The portfolio Greeks gate uses real leg delta/vega, not zeros."""
    recommender = TradeRecommender()
    account = AccountInfo(
        total_equity=100000, buying_power=200000, cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE, max_positions=3,
    )
    # $80/vol-pt of short vega on one contract exceeds the $50 cap.
    heavy_vega = {"symbol": "AAPL", "capital_required": 500,
                  "legs": [{"action": "SELL", "delta": -0.60, "vega": 0.80}]}
    far_otm = {"symbol": "MSFT", "capital_required": 500,
               "legs": [{"action": "SELL", "delta": -0.15, "vega": 0.02}]}
    portfolio = {"net_delta": 0, "net_vega": 0}
    selected = recommender._select_recommendations([heavy_vega, far_otm], account, portfolio, 2000)
    assert len(selected) == 1
    assert selected[0]["symbol"] == "MSFT"


def test_selection_nets_hedge_leg_greeks():
    """A spread's bought leg offsets its sold leg. Counting only the sold leg
    scored this put spread at $60 of vega (over the cap) instead of its true
    net $5, rejecting an ordinary defined-risk spread."""
    recommender = TradeRecommender()
    account = AccountInfo(
        total_equity=100000, buying_power=200000, cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE, max_positions=3,
    )
    spread = {"symbol": "SPY", "capital_required": 300, "max_loss": 300,
              "legs": [{"action": "SELL", "delta": -0.30, "vega": 0.60},
                       {"action": "BUY", "delta": -0.15, "vega": 0.55}]}
    selected = recommender._select_recommendations([spread], account, {"net_delta": 0, "net_vega": 0}, 2000)
    assert [c["symbol"] for c in selected] == ["SPY"]
    assert recommender._net_leg_greek(spread["legs"], "delta") == pytest.approx(15.0)
    assert recommender._net_leg_greek(spread["legs"], "vega") == pytest.approx(-5.0)


def test_risk_budget_binds_max_loss_not_capital_outlay():
    """The per-trade risk budget compares what the position can lose."""
    recommender = TradeRecommender()
    account = AccountInfo(
        total_equity=100000, buying_power=200000, cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE, max_positions=3,
    )
    candidate = {"symbol": "AAPL", "capital_required": 100000,
                 "max_loss": 1500, "delta_impact": 0.1, "vega_impact": 0.01}
    selected = recommender._select_recommendations([candidate], account, {"net_delta": 0, "net_vega": 0}, 2000)
    assert len(selected) == 1
    # A candidate whose max loss exceeds the budget is rejected.
    too_big = dict(candidate, max_loss=2500)
    assert recommender._select_recommendations([too_big], account, {"net_delta": 0, "net_vega": 0}, 2000) == []


def test_correlation_cap_limits_sector_concentration():
    """No more than MAX_CORRELATED_POSITIONS per sector bucket."""
    recommender = TradeRecommender()
    account = AccountInfo(
        total_equity=100000, buying_power=200000, cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE, max_positions=8,
    )
    candidates = [
        {"symbol": symbol, "capital_required": 500, "delta_impact": 0.01,
         "vega_impact": 0.001, "max_loss": 400,
         "legs": [{"action": "SELL", "delta": -0.1, "vega": -0.01}]}
        for symbol in ("AAPL", "MSFT", "NVDA", "AMD", "JPM")
    ]
    portfolio = {"net_delta": 0, "net_vega": 0}
    selected = recommender._select_recommendations(candidates, account, portfolio, 2000)

    # 4 tech names capped at MAX_CORRELATED_POSITIONS; the bank still fits.
    symbols = [cand["symbol"] for cand in selected]
    assert len(selected) == MAX_CORRELATED_POSITIONS + 1
    assert symbols.count("AMD") == 0  # the 4th tech name was refused
    assert "JPM" in symbols  # unrelated sector not punished


def test_correlation_cap_does_not_fabricate_correlations():
    """Unknown symbols are uncorrelated singletons â€” never lumped in."""
    recommender = TradeRecommender()
    account = AccountInfo(
        total_equity=100000, buying_power=200000, cash_available=100000,
        risk_tolerance=RiskTolerance.MODERATE, max_positions=8,
    )
    candidates = [
        {"symbol": symbol, "capital_required": 500, "delta_impact": 0.01,
         "vega_impact": 0.001, "max_loss": 400,
         "legs": [{"action": "SELL", "delta": -0.1, "vega": -0.01}]}
        for symbol in ("ZZZZ", "YYYY", "XXXX")
    ]
    portfolio = {"net_delta": 0, "net_vega": 0}
    selected = recommender._select_recommendations(candidates, account, portfolio, 2000)
    assert len(selected) == 3


# â”€â”€ empirical outcome gate (realized journal evidence) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def test_empirical_gate_fails_open_without_evidence(monkeypatch):
    """A fetch failure (or an empty journal) must never mint a rejection."""
    def boom(*args, **kwargs):
        raise OSError("network down")
    monkeypatch.setattr("httpx.get", boom)

    recommender = TradeRecommender()
    recommender_module._EMPIRICAL_CACHE["at"] = 0.0
    recommender_module._EMPIRICAL_CACHE["by_strategy"] = None
    assert recommender._passes_empirical_gate({"type": "bull_put"}) is True


def test_empirical_gate_skips_non_sell_structures():
    recommender = TradeRecommender()
    recommender_module._EMPIRICAL_CACHE["at"] = 1000.0
    recommender_module._EMPIRICAL_CACHE["by_strategy"] = {
        "call_debit_spread": {"win_rate": 10.0, "expectancy": -50.0, "n": 40}}
    # Debit structures are not judged against the short-premium track record.
    assert recommender._passes_empirical_gate({"type": "call_debit"}) is True


def test_empirical_gate_rejects_persistently_losing_strategy():
    import time
    recommender = TradeRecommender()
    recommender_module._EMPIRICAL_CACHE["at"] = time.time()
    recommender_module._EMPIRICAL_CACHE["by_strategy"] = {
        "iron_condor": {"win_rate": 30.0, "expectancy": -12.0, "n": 40}}
    assert recommender._passes_empirical_gate({"type": "iron_condor"}) is False


def test_empirical_gate_passes_winning_strategy():
    import time
    recommender = TradeRecommender()
    recommender_module._EMPIRICAL_CACHE["at"] = time.time()
    recommender_module._EMPIRICAL_CACHE["by_strategy"] = {
        "bull_put_credit": {"win_rate": 75.0, "expectancy": 40.0, "n": 40}}
    assert recommender._passes_empirical_gate({"type": "bull_put"}) is True


def test_empirical_gate_judges_each_strategy_on_its_own_record(monkeypatch):
    """Losing CSPs must not veto bear-call spreads with their own clean record
    (the pooled gate did, and then nothing could trade to change the pool)."""
    trades = (
        [{"status": "closed", "strategy": "cash_secured_put", "net_pnl": -20}] * 7
        + [{"status": "closed", "strategy": "cash_secured_put", "net_pnl": 10}] * 4
        + [{"status": "closed", "strategy": "bear_call_credit", "net_pnl": 14}] * 3
    )

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"trades": trades}

    monkeypatch.setattr("httpx.get", lambda *a, **k: _Resp())
    recommender = TradeRecommender()
    recommender_module._EMPIRICAL_CACHE["at"] = 0.0
    recommender_module._EMPIRICAL_CACHE["by_strategy"] = None
    assert recommender._passes_empirical_gate({"type": "csp"}) is False  # 11 trades, losing
    assert recommender._passes_empirical_gate({"type": "bear_call"}) is True  # 3 < sample floor
    assert recommender._passes_empirical_gate({"type": "bull_put"}) is True  # no record
    recommender_module._EMPIRICAL_CACHE["at"] = 0.0
    recommender_module._EMPIRICAL_CACHE["by_strategy"] = None


def test_rejections_explain_an_empty_answer():
    """A /recommend with no qualifying structure reports why, not a silent zero."""
    recommender = TradeRecommender()
    account = AccountInfo(total_equity=1000, buying_power=1000, cash_available=1000)
    output = recommender.generate_recommendations(
        account=account,
        market_data={"XYZ_price": 100.0, "vix": 18},
        option_chains={"XYZ": [], "ABC": [
            {"strike": 95, "option_type": "PUT", "expiry": "2026-12-01", "dte": 5,
             "bid": 1.0, "ask": 1.1}]},
        technical_data={},
        volatility_data={},
    )
    assert output.recommendations == []
    skipped = output.rejections["skipped_symbols"]
    assert skipped["XYZ"] == "empty option chain"
    assert skipped["ABC"] == "no underlying price"
    assert "funnel" in output.rejections and "reasons" in output.rejections


def test_quality_gate_records_reason_on_active_tally():
    token = recommender_module._REJECTIONS.set(recommender_module._new_tally())
    try:
        ok = TradeRecommender._passes_quality_gate(
            {"composite_score": 50, "edge_score": 80}, {"probability_of_profit": 70},
            "bear_call", {"iv_rank": 60, "vix": 18})
        tally = recommender_module._REJECTIONS.get()
    finally:
        recommender_module._REJECTIONS.reset(token)
    assert ok is False
    assert tally["counts"]["bear_call: composite below 70"] == 1
    assert tally["near_misses"][0]["composite"] == 50.0
    assert tally["funnel"]["scored"] == 1


# ============================================================
# Probability-of-Touch & Round-Trip Cost Entry Gates
# ============================================================

def test_touch_gate_rejects_short_strikes_likely_to_be_tested():
    """Sell structures whose short legs are likely to be touched are rejected."""
    recommender = TradeRecommender()
    far_otm = {"type": "bull_put", "stock_price": 100, "dte": 45,
               "nvrp": {"iv": 0.25}, "legs": [{"action": "SELL", "strike": 90}]}
    assert recommender._passes_touch_gate(far_otm)
    # Near-the-money short strike is almost certain to be touched before expiry.
    atm = {"type": "bull_put", "stock_price": 100, "dte": 45,
           "nvrp": {"iv": 0.25}, "legs": [{"action": "SELL", "strike": 100}]}
    assert not recommender._passes_touch_gate(atm)
    # A debit spread's short leg is a hedge, not a sell decision: not gated.
    debit = {"type": "call_debit", "stock_price": 100, "dte": 45,
             "nvrp": {"iv": 0.25}, "legs": [{"action": "SELL", "strike": 100}]}
    assert recommender._passes_touch_gate(debit)


def test_touch_gate_applies_to_every_short_wing():
    """Iron condors gate both short wings."""
    recommender = TradeRecommender()
    clean = {"type": "iron_condor", "stock_price": 100, "dte": 45,
             "nvrp": {"iv": 0.25},
             "legs": [{"action": "SELL", "strike": 85}, {"action": "SELL", "strike": 115}]}
    assert recommender._passes_touch_gate(clean)
    tested = {"type": "iron_condor", "stock_price": 100, "dte": 45,
              "nvrp": {"iv": 0.25},
              "legs": [{"action": "SELL", "strike": 85}, {"action": "SELL", "strike": 100}]}
    assert not recommender._passes_touch_gate(tested)


# ============================================================
# High-Win-Rate Context Gates (step 4c)
# ============================================================

def test_high_winrate_gate_rejects_bull_put_in_a_downtrend():
    recommender = TradeRecommender()
    candidate = {"type": "bull_put", "stock_price": 100, "short_strike": 90, "long_strike": 85,
                 "dte": 30, "nvrp": {"iv": 0.25, "trend": "bearish"}}
    assert not recommender._passes_high_winrate_gate(candidate)


def test_high_winrate_gate_rejects_short_strike_inside_the_expected_move():
    recommender = TradeRecommender()
    # 100 * 0.25 * sqrt(30/365) = 7.24. Verticals need >= 0.5x (~30 delta):
    # 98 is 0.28x (rejected); 95 is 0.69x (accepted).
    candidate = {"type": "bull_put", "stock_price": 100, "short_strike": 98, "long_strike": 93,
                 "dte": 30, "nvrp": {"iv": 0.25, "trend": "bullish"}}
    assert not recommender._passes_high_winrate_gate(candidate)
    assert recommender._passes_high_winrate_gate(dict(candidate, short_strike=95, long_strike=90))


def test_high_winrate_gate_rejects_short_premium_inside_the_gamma_window():
    recommender = TradeRecommender()
    candidate = {"type": "bull_put", "stock_price": 100, "short_strike": 90, "long_strike": 85,
                 "dte": 18, "nvrp": {"iv": 0.25, "trend": "bullish"}}
    assert not recommender._passes_high_winrate_gate(candidate)


def test_high_winrate_gate_accepts_a_textbook_credit_spread():
    recommender = TradeRecommender()
    candidate = {"type": "bull_put", "stock_price": 100, "short_strike": 90, "long_strike": 85,
                 "dte": 35, "nvrp": {"iv": 0.25, "trend": "bullish"}}
    assert recommender._passes_high_winrate_gate(candidate)


def test_high_winrate_gate_ignores_debit_structures():
    recommender = TradeRecommender()
    candidate = {"type": "call_debit", "stock_price": 100, "short_strike": 105, "long_strike": 100,
                 "dte": 30, "nvrp": {"iv": 0.25, "trend": "bearish"}}
    assert recommender._passes_high_winrate_gate(candidate)


def test_credit_spreads_require_round_trip_credit_floor():
    """Spreads whose credit cannot cover round-trip costs are skipped."""
    recommender = TradeRecommender()
    tiny_short = {"strike": 100, "bid": 0.10, "ask": 0.11, "volume": 1000,
                  "open_interest": 5000, "delta": -0.2}
    tiny_long = {"strike": 95, "bid": 0.01, "ask": 0.02, "volume": 1000,
                 "open_interest": 5000}
    # Credit = 0.10 - 0.02 = 0.08, below MIN_SPREAD_CREDIT (0.15).
    assert recommender._score_bull_put(
        "TEST", 100, tiny_short, tiny_long, 30, MarketRegime.NEUTRAL,
        {"trend": "neutral"}, {}, {"iv": 0.30, "hv_20": 0.20, "iv_rank": 70, "vix": 20},
        2000, 10000,
    ) is None


# ============================================================
# Option Alpha EV / Alpha Metric
# ============================================================

def test_expected_value_uses_partial_zone():
    """The three-outcome EV matches Option Alpha's published example ($1.00)."""
    calc = ROICalculator()
    ev = calc.expected_value(max_profit=2, max_loss=3, probability_of_profit=0.7, probability_of_loss=0.1)
    # 2*0.7 + (2-3)/2*0.2 - 3*0.1 = 1.00
    assert ev == pytest.approx(1.0, abs=1e-4)


def test_expected_value_two_outcome_defaults_to_complement():
    calc = ROICalculator()
    ev = calc.expected_value(max_profit=2, max_loss=3, probability_of_profit=0.7)
    # Pure two-outcome: 2*0.7 - 3*0.3 = 0.50
    assert ev == pytest.approx(0.5, abs=1e-4)


def test_alpha_scores_ev_per_dollar_of_risk():
    calc = ROICalculator()
    alpha = calc.alpha_score(max_profit=2, max_loss=3, probability_of_profit=0.7, probability_of_loss=0.1)
    assert alpha == pytest.approx(1.0 / 3.0, abs=1e-4)
    assert calc.alpha_score(max_profit=2, max_loss=0, probability_of_profit=0.7) == 0.0


def test_structure_expected_value_defines_risk_boundaries():
    """Credit structures value the partial-profit zone, not just two outcomes."""
    recommender = TradeRecommender()
    roi = {"max_profit": 200, "max_loss": 300, "probability_of_profit": 70}
    cand = {"type": "bull_put", "stock_price": 100, "dte": 30, "nvrp": {"iv": 0.25},
            "short_strike": 95, "long_strike": 90}
    assert recommender._structure_expected_value(cand, roi) > 0
    # Structures without a defined max loss fall back to the two-outcome model.
    cc_roi = {"max_profit": 500, "probability_of_profit": 80}
    cc_cand = {"type": "cc", "stock_price": 100, "dte": 30, "nvrp": {"iv": 0.25}}
    assert recommender._structure_expected_value(cc_cand, cc_roi) == pytest.approx(400.0, abs=1e-4)


def test_alpha_wired_into_recommendation():
    """The recommendation carries the three-outcome EV and Alpha, not the naive EV."""
    recommender = TradeRecommender()
    candidate = {
        "type": "bull_put", "symbol": "TEST", "stock_price": 100, "dte": 30,
        "credit": 1.5, "short_strike": 95, "long_strike": 90, "expiry": "2026-09-15",
        "capital_required": 350, "max_profit": 150, "max_loss": 350,
        "nvrp": {"iv": 0.25, "hv_20": 0.20, "iv_rank": 60, "vix": 20},
        "score": {"composite_score": 80, "edge_score": 70},
        "roi": {"max_profit": 150, "max_loss": 350, "probability_of_profit": 75,
                "annualized_return_pct": 30},
        "legs": [
            {"symbol": "TEST", "strike": 95, "expiry": "2026-09-15", "option_type": "PUT",
             "bid": 1.6, "ask": 1.7, "volume": 100, "open_interest": 500,
             "iv": 0.25, "delta": -0.2, "dte": 30, "action": "SELL"},
            {"symbol": "TEST", "strike": 90, "expiry": "2026-09-15", "option_type": "PUT",
             "bid": 0.1, "ask": 0.11, "volume": 100, "open_interest": 500,
             "iv": 0.25, "delta": -0.1, "dte": 30, "action": "BUY"},
        ],
    }
    rec = recommender._build_recommendation(
        candidate, MarketRegime.NEUTRAL, {"vix": 20}, {"iv": 0.25, "iv_rank": 60}
    )
    naive_ev = rec.max_profit * rec.probability_of_profit / 100 - rec.max_loss * (100 - rec.probability_of_profit) / 100
    assert rec.expected_value > 0
    assert rec.alpha > 0
    assert rec.alpha == pytest.approx(rec.expected_value / rec.max_loss, abs=1e-4)
    assert rec.expected_value != naive_ev


# ============================================================
# Strategy- and Regime-Aware Exit Rules
# ============================================================

def test_exit_rules_are_strategy_and_regime_aware():
    recommender = TradeRecommender()
    thin_condor = recommender._generate_exit_rules(
        StrategyType.IRON_CONDOR,
        {"credit": 1.20, "wing_width": 5, "dte": 45, "nvrp": {"iv_rank": 55}},
    )
    assert "Close at 25%" in thin_condor["profit_target"]
    assert "2-3x its wing credit" in thin_condor["stop_loss"]
    assert thin_condor["close_rule"] == "Whichever comes first: profit target, 21 DTE, or hard stop"

    wide_condor = recommender._generate_exit_rules(
        StrategyType.IRON_CONDOR,
        {"credit": 2.50, "wing_width": 5, "dte": 45, "nvrp": {"iv_rank": 55}},
    )
    assert "Close at 50%" in wide_condor["profit_target"]

    high_iv = recommender._generate_exit_rules(
        StrategyType.BULL_PUT_CREDIT,
        {"credit": 1.50, "dte": 45, "nvrp": {"iv_rank": 65}},
    )
    assert "Close at 75%" in high_iv["profit_target"]

    normal = recommender._generate_exit_rules(
        StrategyType.BULL_PUT_CREDIT,
        {"credit": 1.50, "dte": 45, "nvrp": {"iv_rank": 40}},
    )
    assert "Close at 50%" in normal["profit_target"]
    assert "2-3x credit received" in normal["stop_loss"]
    assert "hold_to_expiry" in normal


# ============================================================
# Model Tests
# ============================================================

def test_enum_values():
    assert StrategyType.IRON_CONDOR.value == "iron_condor"
    assert StrategyType.WHEEL.value == "wheel"
    assert StrategyType.BULL_CALL_DEBIT.value == "bull_call_debit"
    assert Direction.BULLISH.value == "bullish"
    assert GEXRegime.HIGH_POSITIVE.value == "high_positive"
    assert RiskTolerance.MODERATE.value == "moderate"


def test_alert_engine_triggers_one_time_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts_module, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(alerts_module, "ALERTS_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts_module, "ALERT_HISTORY_FILE", str(tmp_path / "history.json"))
    engine = AlertEngine()
    rule = engine.add_rule("aapl", AlertType.PRICE_ABOVE, 200)

    events = engine.check({"AAPL": {"price": 201}})
    assert len(events) == 1
    assert events[0]["rule_id"] == rule.rule_id
    assert engine.check({"AAPL": {"price": 202}}) == []


def test_alert_engine_missing_inputs_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(alerts_module, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(alerts_module, "ALERTS_FILE", str(tmp_path / "alerts.json"))
    monkeypatch.setattr(alerts_module, "ALERT_HISTORY_FILE", str(tmp_path / "history.json"))
    engine = AlertEngine()
    engine.add_rule("AAPL", AlertType.PRICE_BELOW, 200)
    engine.add_rule("AAPL", AlertType.VIX_BELOW, 25)
    engine.add_rule("AAPL", AlertType.SCORE_BELOW, 50)
    engine.add_rule("AAPL", AlertType.SIGNAL_FLIP, 0)

    # Absent or malformed fields must never become fabricated alerts.
    assert engine.check({"aapl": {}}) == []
    assert engine.check({"AAPL": {"price": "not-a-number", "vix": None}}) == []
    assert engine.get_history() == []


def test_signal_tracker_records_due_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(tracker_module, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(tracker_module, "SIGNAL_LOG_FILE", str(tmp_path / "signals.json"))
    monkeypatch.setattr(tracker_module, "SIGNAL_ACCURACY_FILE", str(tmp_path / "accuracy.json"))
    tracker = SignalTracker()
    tracker.record_prediction(
        symbol="AAPL", stock_price=100, overall_signal="buy", overall_score=20,
        confidence=75, regime="neutral", best_strategy="cash_secured_put",
        signals=[{"source": "technical"}], days_to_outcome=5,
    )
    log = tracker._read_log()
    log[0]["timestamp"] = (datetime.now(timezone.utc) - timedelta(days=6)).isoformat()
    tracker._write_log(log)

    assert tracker.record_outcome("AAPL", 105) == 1
    summary = tracker.get_performance_summary()
    assert summary["overall_accuracy_pct"] == 100.0
    accuracy = tracker.get_accuracy_by_source(min_samples=1)
    assert accuracy["technical"]["correct_predictions"] == 1


if __name__ == "__main__":
    # Run all tests
    import traceback
    tests = [
        test_csp_roi_basic, test_csp_roi_annualized, test_csp_roi_otm_pct,
        test_cc_roi_basic, test_credit_spread_roi, test_iron_condor_roi,
        test_rank_opportunities, test_scan_all_strikes_csp,
        test_max_pain, test_max_pain_empty, test_expected_move,
        test_expected_move_with_straddle, test_nvrp_positive, test_nvrp_negative,
        test_nvrp_neutral, test_probability_of_touch, test_support_resistance,
        test_score_iron_condor_neutral, test_score_csp_high_iv, test_rank_strategies,
        test_detect_volume_spike, test_detect_large_block, test_detect_sweep_orders,
        test_aggregate_signals, test_low_volume_filtered,
        test_recommender_creates_account, test_recommender_empty_chains,
        test_recommender_with_chain,
        test_symbol_data_defaults, test_strategy_score_defaults,
        test_current_position_defaults, test_market_conditions_defaults,
        test_enum_values,
    ]
    passed = 0
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS: {test.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL: {test.__name__}: {e}")
            traceback.print_exc()
            failed += 1
    print(f"\n{passed} passed, {failed} failed out of {len(tests)} tests")


# â”€â”€ Wheel / CSP path on a small ($5k) options book â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

def _wheel_chain(spot, iv=0.50, dte=45, symbol="XYZ"):
    """Black-Scholes-priced put chain with realistic bid/ask and deltas."""
    from math import erf, exp, log, sqrt

    def norm_cdf(x):
        return 0.5 * (1 + erf(x / sqrt(2)))

    expiry = (datetime.now(timezone.utc).date() + timedelta(days=dte)).isoformat()
    years = dte / 365
    chain = []
    for fraction in (0.70, 0.75, 0.80, 0.85, 0.90, 0.95, 1.0):
        strike = round(spot * fraction, 1)
        d1 = (log(spot / strike) + (0.045 + 0.5 * iv * iv) * years) / (iv * sqrt(years))
        d2 = d1 - iv * sqrt(years)
        price = strike * exp(-0.045 * years) * norm_cdf(-d2) - spot * norm_cdf(-d1)
        chain.append({
            "strike": strike, "option_type": "PUT", "expiry": expiry, "dte": dte,
            "volume": 800, "open_interest": 3000, "symbol": symbol, "iv": iv,
            "bid": round(max(price - 0.03, 0.01), 2), "ask": round(price + 0.03, 2),
            "last": round(price, 2), "delta": round(norm_cdf(d1) - 1, 3), "vega": 0.02,
        })
    return chain


def _wheel_recommend(spot, trend="neutral", iv=0.50, hv=0.35, iv_rank=70):
    recommender = TradeRecommender()
    account = AccountInfo(
        total_equity=5000, buying_power=5000, cash_available=5000,
        risk_tolerance=RiskTolerance.MODERATE, max_positions=3,
    )
    output = recommender.generate_recommendations(
        account=account,
        market_data={"vix": 19, "XYZ_price": spot},
        option_chains={"XYZ": _wheel_chain(spot, iv=iv)},
        technical_data={"XYZ": {"trend": trend}},
        flow_data={},
        volatility_data={"XYZ": {"iv": iv, "hv_20": hv, "iv_rank": iv_rank, "dte": 45}},
        diversify_underlyings=False,
    )
    return output.recommendations


def test_small_book_recommends_wheel_entry_csp():
    """A rich-IV, neutral, affordable name yields a ~25-delta CSP on $5k.

    Before the Oct 2026 fixes this returned nothing: the 2%-of-equity max-loss
    rule, unit-mismatched Greeks caps, a decimal-vs-points edge bug, and the
    1-SD expected-move rule each independently blocked every CSP.
    """
    recs = _wheel_recommend(14.0)
    assert recs, "expected a cash-secured put on a textbook wheel setup"
    best = recs[0]
    assert best.strategy_type == StrategyType.CASH_SECURED_PUT
    strike = best.legs[0].contract.strike
    assert 11.5 <= strike <= 12.8          # ~15-25 delta, off the money
    assert best.capital_required <= 5000 * 0.30   # one name <= 30% of the book


def test_csp_respects_trend_veto():
    assert _wheel_recommend(20.0, trend="bearish") == []


def test_csp_needs_volatility_edge():
    assert _wheel_recommend(20.0, iv=0.30, hv=0.35) == []


def test_csp_backing_capped_by_allocation():
    # $60 stock: an off-the-money CSP needs ~$5,000 of cash vs a $2,500 cap.
    assert _wheel_recommend(60.0) == []


def test_csp_refuses_penny_premium():
    """Far-OTM puts paying pennies never tie up the cash backing."""
    recommender = TradeRecommender()
    nvrp = {"iv": 0.50, "hv_20": 0.35, "iv_rank": 70, "vix": 19, "trend": "neutral"}
    penny = next(p for p in _wheel_chain(20.0) if p["strike"] == 15.0)
    assert penny["bid"] < 0.20
    assert recommender._score_csp("XYZ", 20.0, penny, 45, None, {"trend": "neutral"},
                                  {}, nvrp, 100, 2500) is None


def test_edge_score_counts_volatility_premium_in_points():
    """IV 50% vs HV 35% is a 15-point premium, not 0.15 of a point."""
    scorer = StrategyScorer()
    rich = scorer._score_edge(StrategyType.CASH_SECURED_PUT, {"iv_rank": 50, "hv_20": 0.35}, {"iv": 0.50}, {})
    flat = scorer._score_edge(StrategyType.CASH_SECURED_PUT, {"iv_rank": 50, "hv_20": 0.50}, {"iv": 0.50}, {})
    assert rich - flat == pytest.approx(25.0)   # capped premium-selling bonus
    debit = scorer._score_edge(StrategyType.CALL_DEBIT_SPREAD, {"iv_rank": 50, "hv_20": 0.35}, {"iv": 0.50}, {})
    assert debit < flat                           # buying rich vol is penalised


# â”€â”€ v1.17.29: scoring inputs that kept premium sales just under the floor â”€â”€â”€â”€

def test_premium_sales_pass_their_theta_to_the_scorer():
    from agents.trade_engine.recommender import TradeRecommender
    legs = [{"theta": -0.012, "action": "SELL"}, {"theta": -0.007, "action": "BUY"}]
    assert TradeRecommender._theta_per_day(legs) == pytest.approx(0.5)   # $/contract/day
    assert TradeRecommender._theta_per_day([{"theta": -0.01, "action": "BUY"}]) == 0.0


def test_cash_secured_put_scores_as_a_bullish_structure():
    from agents.trade_engine.models import StrategyType
    from agents.trade_engine.strategy_scorer import StrategyScorer
    scorer = StrategyScorer()
    up = scorer._score_technical(StrategyType.CASH_SECURED_PUT, {"trend": "bullish"})
    down = scorer._score_technical(StrategyType.CASH_SECURED_PUT, {"trend": "bearish"})
    assert up > 50 > down


def test_cheap_wheel_name_put_clears_the_credit_floor():
    from agents.trade_engine import recommender
    # F at $11.59: the 0.21-delta 10.5 put paid $0.14 (~19% annualized).
    assert recommender.MIN_CSP_CREDIT <= 0.14


def test_single_leg_sale_reports_its_credit():
    """CSP candidates carry their credit as "premium"; the API showed $0."""
    best = _wheel_recommend(14.0)[0]
    assert best.strategy_type == StrategyType.CASH_SECURED_PUT
    assert best.net_credit > 0


def test_wheel_csp_in_a_downtrend_only_as_a_fear_put():
    """Rich IV over realized in a downtrend: a CSP a full 1-SD below spot."""
    calm = _wheel_recommend(20.0, trend="bearish", iv=0.50, hv=0.45, iv_rank=70)
    assert not any(r.strategy_type == StrategyType.CASH_SECURED_PUT for r in calm)


def test_fear_put_strike_sits_a_full_expected_move_below_spot():
    """A sold-off name with IV 0.85 over realized 0.55 (rank 70) in a
    downtrend: the CSP is sold a full 1-SD expected move below spot."""
    import math
    chain = _wheel_chain(20.0, iv=0.85)
    for row in chain:                      # live chains carry theta
        row["theta"] = -round(row["last"] / 45 * 0.7, 4)
    output = TradeRecommender().generate_recommendations(
        account=AccountInfo(total_equity=5000, buying_power=5000, cash_available=5000,
                            risk_tolerance=RiskTolerance.MODERATE, max_positions=3),
        market_data={"vix": 19, "XYZ_price": 20.0}, option_chains={"XYZ": chain},
        technical_data={"XYZ": {"trend": "bearish"}}, flow_data={},
        volatility_data={"XYZ": {"iv": 0.85, "hv_20": 0.55, "iv_rank": 70, "dte": 45}},
        diversify_underlyings=False,
    )
    csps = [r for r in output.recommendations if r.strategy_type == StrategyType.CASH_SECURED_PUT]
    assert csps, "expected a fear put on a rich-IV downtrend"
    one_sd = 20.0 * 0.85 * math.sqrt(45 / 365)
    assert all(20.0 - r.legs[0].contract.strike >= one_sd for r in csps)
    assert all(r.net_credit > 0 for r in csps)


def test_one_csp_never_ties_up_more_than_30_pct_of_the_book():
    """A $20 name's 17-18 strike needs $1,700+ of cash: over 30% of $5k."""
    assert not any(r.strategy_type == StrategyType.CASH_SECURED_PUT for r in _wheel_recommend(20.0))

def test_theta_sleeve_builds_mechanical_bear_call_in_downtrend():
    """Mechanical sleeve: 30-45 DTE, ~16 delta, ~1% wide, credit >=25% width."""
    import datetime as dt
    rec = TradeRecommender()
    expiry = (dt.date.today() + dt.timedelta(days=35)).isoformat()
    chain = [
        {"symbol": "SPY", "expiry": expiry, "strike": 105.0, "type": "CALL", "bid": 0.30, "ask": 0.34,
         "delta": 0.16, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
        {"symbol": "SPY", "expiry": expiry, "strike": 106.0, "type": "CALL", "bid": 0.04, "ask": 0.05,
         "delta": 0.10, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
        {"symbol": "SPY", "expiry": expiry, "strike": 104.0, "type": "PUT", "bid": 1.0, "ask": 1.1,
         "delta": -0.30, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
    ]
    nvrp = {"iv": 0.25, "hv_20": 0.20, "iv_rank": 50, "vix": 20, "trend": "bearish"}
    out = rec._theta_sleeve_candidates("SPY", 100.0, chain, nvrp, {"trend": "bearish"})
    assert len(out) == 1
    cand = out[0]
    assert cand["type"] == "bear_call" and cand["sleeve"] == "theta_baseline"
    assert cand["short_strike"] == 105.0 and cand["long_strike"] == 106.0
    assert cand["legs"][0]["action"] == "SELL" and cand["legs"][1]["action"] == "BUY"
    assert rec._theta_sleeve_candidates("SPY", 100.0, chain, nvrp, {"trend": "neutral"}) == []


def test_build_recommendation_sizes_quantity_to_risk_budget():
    """A $500 risk budget on an $84-max-loss spread must carry 5 contracts,
    not the old hardcoded 1; the cap is the Bridge's 10-lot order limit."""
    recommender = TradeRecommender()
    candidate = {
        "type": "bull_put", "symbol": "TEST", "stock_price": 100, "dte": 30,
        "credit": 0.16, "short_strike": 95, "long_strike": 96, "expiry": "2026-09-15",
        "capital_required": 84, "max_profit": 16, "max_loss": 84,
        "nvrp": {"iv": 0.25, "hv_20": 0.20, "iv_rank": 60, "vix": 20},
        "score": {"composite_score": 70, "edge_score": 60},
        "roi": {"max_profit": 16, "max_loss": 84, "probability_of_profit": 75,
                "annualized_return_pct": 30},
        "legs": [
            {"symbol": "TEST", "strike": 95, "expiry": "2026-09-15", "option_type": "PUT",
             "bid": 1.6, "ask": 1.7, "volume": 100, "open_interest": 500,
             "iv": 0.25, "delta": -0.15, "dte": 30, "action": "SELL"},
            {"symbol": "TEST", "strike": 96, "expiry": "2026-09-15", "option_type": "PUT",
             "bid": 0.1, "ask": 0.11, "volume": 100, "open_interest": 500,
             "iv": 0.25, "delta": -0.10, "dte": 30, "action": "BUY"},
        ],
    }
    rec = recommender._build_recommendation(
        candidate, MarketRegime.NEUTRAL, {"vix": 20}, {"iv": 0.25, "iv_rank": 60},
        risk_per_trade=500.0,
    )
    assert rec.quantity == 5
    bigger = recommender._build_recommendation(
        candidate, MarketRegime.NEUTRAL, {"vix": 20}, {"iv": 0.25, "iv_rank": 60},
        risk_per_trade=5000.0,
    )
    assert bigger.quantity == 10  # capped at the Bridge 10-lot limit
    tiny = recommender._build_recommendation(
        candidate, MarketRegime.NEUTRAL, {"vix": 20}, {"iv": 0.25, "iv_rank": 60},
        risk_per_trade=50.0,
    )
    assert tiny.quantity == 1


def test_theta_sleeve_builds_iron_condor_when_trend_neutral():
    """Neutral tape: sell ~15-delta put + call with ~0.5% wings (defined risk)."""
    import datetime as dt
    rec = TradeRecommender()
    expiry = (dt.date.today() + dt.timedelta(days=35)).isoformat()
    chain = [
        {"symbol": "SPY", "expiry": expiry, "strike": 93.0, "type": "PUT", "bid": 0.60, "ask": 0.65,
         "delta": -0.15, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
        {"symbol": "SPY", "expiry": expiry, "strike": 92.0, "type": "PUT", "bid": 0.35, "ask": 0.40,
         "delta": -0.11, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
        {"symbol": "SPY", "expiry": expiry, "strike": 107.0, "type": "CALL", "bid": 0.70, "ask": 0.75,
         "delta": 0.15, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
        {"symbol": "SPY", "expiry": expiry, "strike": 108.0, "type": "CALL", "bid": 0.45, "ask": 0.50,
         "delta": 0.10, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
    ]
    nvrp = {"iv": 0.25, "hv_20": 0.20, "iv_rank": 50, "vix": 20, "trend": "neutral"}
    out = rec._theta_sleeve_candidates("SPY", 100.0, chain, nvrp, {"trend": "neutral"}, 500.0)
    assert len(out) == 1
    cand = out[0]
    assert cand["type"] == "iron_condor" and cand["sleeve"] == "theta_baseline"
    assert cand["put_short"] == 93.0 and cand["put_long"] == 92.0
    assert cand["call_short"] == 107.0 and cand["call_long"] == 108.0
    actions = [leg["action"] for leg in cand["legs"]]
    assert actions == ["BUY", "SELL", "SELL", "BUY"]
    assert cand["capital_required"] == pytest.approx(60.0, abs=1e-6)
    assert cand["max_loss"] if "max_loss" in cand else cand["capital_required"] <= 500.0


def test_theta_sleeve_skips_expiry_spanning_earnings():
    """A single-stock expiry whose life spans the next earnings print is refused."""
    import datetime as dt
    rec = TradeRecommender()
    expiry = (dt.date.today() + dt.timedelta(days=35)).isoformat()
    chain = [
        {"symbol": "AAPL", "expiry": expiry, "strike": 105.0, "type": "CALL", "bid": 0.30, "ask": 0.34,
         "delta": 0.16, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
        {"symbol": "AAPL", "expiry": expiry, "strike": 106.0, "type": "CALL", "bid": 0.04, "ask": 0.05,
         "delta": 0.10, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
    ]
    nvrp = {"iv": 0.25, "hv_20": 0.20, "iv_rank": 50, "vix": 20, "trend": "bearish"}
    assert rec._theta_sleeve_candidates("AAPL", 100.0, chain, nvrp, {"trend": "bearish", "days_to_earnings": 5}) == []
    assert len(rec._theta_sleeve_candidates("AAPL", 100.0, chain, nvrp, {"trend": "bearish", "days_to_earnings": 40})) == 1


def test_theta_sleeve_respects_variance_risk_premium_gate():
    """Low IV rank or IV <= HV means no variance risk premium: sleeve stands down."""
    import datetime as dt
    rec = TradeRecommender()
    expiry = (dt.date.today() + dt.timedelta(days=35)).isoformat()
    chain = [
        {"symbol": "SPY", "expiry": expiry, "strike": 105.0, "type": "CALL", "bid": 0.60, "ask": 0.65,
         "delta": 0.15, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
        {"symbol": "SPY", "expiry": expiry, "strike": 106.0, "type": "CALL", "bid": 0.20, "ask": 0.25,
         "delta": 0.10, "open_interest": 400, "volume": 50, "implied_volatility": 0.25},
    ]
    tech = {"trend": "bearish"}
    low_rank = {"iv": 0.25, "hv_20": 0.20, "iv_rank": 12, "vix": 16, "trend": "bearish"}
    assert rec._theta_sleeve_candidates("SPY", 100.0, chain, low_rank, tech, 500.0) == []
    iv_below_hv = {"iv": 0.18, "hv_20": 0.20, "iv_rank": 60, "vix": 16, "trend": "bearish"}
    assert rec._theta_sleeve_candidates("SPY", 100.0, chain, iv_below_hv, tech, 500.0) == []
    good = {"iv": 0.25, "hv_20": 0.20, "iv_rank": 60, "vix": 16, "trend": "bearish"}
    assert len(rec._theta_sleeve_candidates("SPY", 100.0, chain, good, tech, 500.0)) == 1
