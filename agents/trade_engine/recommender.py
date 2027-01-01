"""
Trade Recommender - The Core Engine.
Capital In - Specific Trades Out.

Applies mechanical trade-management rules, volatility filtering, and
probability analysis to score and rank candidate strategies.

This is the brain that:
1. Takes account info (capital, risk tolerance, positions)
2. Scans market data (IV, HV, flow, technicals)
3. Scores all 13 strategies across all strikes/expirations
4. Sizes using Kelly Criterion
5. Validates against risk limits
6. Outputs specific trade recommendations with exact entry/exit rules
"""
import uuid
import math
from collections import Counter
from contextvars import ContextVar
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timedelta

from agents.trade_engine.models import (
    AccountInfo, OptionContract, StrategyLeg,
    TradeRecommendation, AdvisoryOutput,
    StrategyType, RiskTolerance, MarketRegime
)
from agents.trade_engine.roi_calculator import ROICalculator
from agents.trade_engine.payoff_math import payoff_stats, simulate_exit_stats
from agents.trade_engine.analytics import OptionsAnalytics
from agents.trade_engine.strategy_scorer import StrategyScorer
from agents.trade_engine.theoretical_edge import estimate_structure_value
from agents.trade_engine.high_winrate import (
    evaluate_entry as hw_evaluate_entry, fear_put_ok, is_premium_selling,
)
from agents.risk_management.kelly_calculator import calculate_kelly
from agents.risk_management.portfolio_limits import RiskManager


# Risk parameters (non-negotiable)
MAX_RISK_PCT = {
    RiskTolerance.CONSERVATIVE: 0.01,
    RiskTolerance.MODERATE: 0.02,
    RiskTolerance.AGGRESSIVE: 0.03,
}
# Net position Greeks per recommendation set, in share-equivalent delta and
# dollars-per-vol-point vega (chain Greeks are per share; x100 per contract).
# The previous 20 / 5.0 caps were below a single ordinary position: one
# 25-30-delta CSP is 25-30 share-delta, and a 30-DTE put on any stock over
# ~$45 carries more than $5 of vega -- so no CSP and almost no spread could
# ever pass. 100 delta ~ one 100-share lot; $50/vol-pt means a 10-point IV
# spike costs at most $500 (10% of a $5k options book).
MAX_PORTFOLIO_DELTA = 100
MAX_PORTFOLIO_VEGA = 50.0
# Cash-secured structures (CSP, covered call) are sized by the cash/shares
# backing them, not by the 1-3% max-loss budget used for defined-risk
# spreads: a CSP's "max loss" is the full strike, so under the max-loss rule
# no CSP could ever be recommended (2% of $5k = $100 vs $1,000+ of backing).
# The wheel's real risk control is how much of the book one name may tie up.
# 0.30 (v1.17.34, was 0.50): one name may tie up at most 30% of the book --
# the same cap as a stock position's notional. At 0.50 two CSPs (KHC $2,215,
# AAL $1,176) held two-thirds of a $5k book; concentration, not the delta, is
# what turns one bad name into a bad month. Strikes <= $15 on $5k.
MAX_CASH_SECURED_ALLOCATION_PCT = 0.30
# Bought (debit) spreads pay the volatility risk premium instead of
# collecting it: 1 win in 4 for -$112 (Oct-Nov 2026), and the research this
# engine follows finds premium BUYING negative-edge on average. Off until a
# directional signal proves it can pay for the premium it buys.
BUY_DEBIT_SPREADS = False
CASH_SECURED_TYPES = ("csp", "cc")
# Premium-quality floors for a CSP: the cash backing is locked for the whole
# trade, so a far-OTM put paying pennies (e.g. $0.03 against $1,500 of cash)
# is refused even when every probability gate likes it. ~1%/month on the
# backing is the conventional wheel hurdle (MIN_CSP_ANNUALIZED_RETURN_PCT);
# $0.10 keeps the credit clear of round-trip commissions. A flat $0.20 floor
# refused every 15-25 delta put on a ~$10 wheel name (F at $11.59: the 10.5
# put paid $0.14, ~19% annualized). MAX_CSP_DELTA keeps strikes off the money.
MIN_CSP_CREDIT = 0.10
# Earnings IV-crush condor (Tastytrade's defined-risk earnings play): entered
# the session before the print on the first expiry after it, both short
# strikes outside the market's own implied earnings move, closed after the
# print (trade_manager close_post_earnings). Short-dated by design, so it is
# exempt from the 21-60 DTE window that governs the standard book.
EARNINGS_PLAY_MAX_DTE = 14
EARNINGS_SHORT_STRIKE_MOVE_MULTIPLE = 1.0
MIN_EARNINGS_IC_CREDIT_TO_WIDTH = 0.25
# IBKR's option snapshots carry no open interest (and CME futures options
# report none at all). An OI-unknown contract is judged on its quote instead:
# a two-sided market no wider than this fraction of the mid is executable.
MAX_UNKNOWN_OI_SPREAD_PCT = 0.15
SELL_CANDIDATE_TYPES = ("csp", "cc", "bull_put", "bear_call", "iron_condor", "earnings_iron_condor")
MIN_CSP_ANNUALIZED_RETURN_PCT = 12.0
MAX_CSP_DELTA = 0.35
# Concentration cap: no more than this many selected positions may share one
# sector bucket (see SYMBOL_SECTOR). Correlated names trade together, so the
# cap keeps a single macro/sector shock from hitting the whole book at once.
MAX_CORRELATED_POSITIONS = 3
# Broad sector buckets for the correlation cap (no paid data â€” a curated
# static map over the liquid-options universe). Symbols absent from the map
# are treated as their own uncorrelated singleton, so an unknown name is never
# silently lumped into a sector it may not belong to.
SYMBOL_SECTOR = {
    # Mega-cap tech / software / semis
    "AAPL": "tech", "MSFT": "tech", "NVDA": "tech", "AMD": "tech", "INTC": "tech",
    "QCOM": "tech", "CSCO": "tech", "ORCL": "tech", "ADBE": "tech", "CRM": "tech",
    "META": "tech", "GOOGL": "tech", "NFLX": "tech", "AVGO": "tech", "PLTR": "tech",
    "SMCI": "tech", "XLK": "tech",
    # Banks / financials
    "JPM": "banks", "BAC": "banks", "WFC": "banks", "GS": "banks", "MS": "banks",
    "XLF": "financials",
    # Payments / fintech / crypto
    "V": "payments", "MA": "payments", "AXP": "payments",
    "COIN": "crypto", "HOOD": "brokers",
    # Healthcare / pharma / biotech
    "LLY": "healthcare", "UNH": "healthcare", "JNJ": "healthcare", "MRK": "healthcare",
    "ABBV": "healthcare", "PFE": "healthcare", "AMGN": "healthcare", "TMO": "healthcare",
    "ISRG": "healthcare", "XLV": "healthcare",
    # Energy
    "XOM": "energy", "CVX": "energy", "OXY": "energy", "SLB": "energy", "XLE": "energy",
    # Industrials / defense / aero
    "CAT": "industrials", "DE": "industrials", "GE": "industrials", "BA": "industrials",
    "LMT": "industrials", "XLI": "industrials",
    # Consumer (discretionary + staples) / retail / autos / media
    "TSLA": "consumer", "AMZN": "consumer", "NKE": "consumer", "COST": "consumer",
    "WMT": "consumer", "HD": "consumer", "MCD": "consumer", "SBUX": "consumer",
    "DIS": "consumer", "UBER": "consumer", "XLY": "consumer", "XLP": "consumer",
    # Broad index / macro ETFs
    "SPY": "broad_index", "QQQ": "broad_index", "IWM": "broad_index", "DIA": "broad_index",
    # Remaining sector ETFs
    "XLC": "communications", "XLU": "utilities", "XLB": "materials",
    # Wheel tier (background_scanner.LIQUID_OPTIONS_UNIVERSE) â€” grouped so the
    # cap catches names that trade together (cruise lines, crypto miners, EVs,
    # Brazil) instead of treating each as an uncorrelated singleton.
    "F": "autos", "RIVN": "autos", "NIO": "autos",
    "SOFI": "fintech", "NU": "fintech", "GRAB": "fintech",
    "T": "telecom", "VZ": "telecom",
    "AAL": "travel", "CCL": "travel", "NCLH": "travel", "LYFT": "travel",
    "MARA": "crypto", "RIOT": "crypto",
    "CLF": "materials", "VALE": "brazil", "ITUB": "brazil", "EWZ": "brazil",
    "KMI": "energy", "WBD": "communications", "SNAP": "communications",
    "HPE": "tech", "PATH": "tech", "KHC": "consumer", "CHWY": "consumer",
    "JD": "china", "SLV": "metals",
}
# A candidate must demonstrate strong agreement across the strategy scorer's
# inputs before it is eligible for the dashboard. Ranking alone is never enough.
# Premium selling floor lowered 75 -> 70 (Oct 2026): over a live 4-symbol
# merged-chain sweep with real route inputs (14,859 quality-gate calls),
# composite 75 was the *sole* blocker for 100% of candidates â€” best sell
# setups scored 69.7â€“74.1 (AAPL iron_condor 74.1/edge 63.5, XLE bull_put
# 72.9/edge 65.3) and never once reached 75. POP, edge, and volatility
# sub-gates keep their own thresholds, so this loosens only the aggregate.
# Lowered again 70 -> 65 (Oct 22 2026): the autonomous executor's first
# 42 option attempts produced zero qualified recommendations (40 of them
# `no_qualified_recommendation`, the rest fetch errors), i.e. 70 still gates
# out every sell setup in a neutral regime in practice. Structure-level
# floors (POP>=55, edge>=60, credit/width>=0.25, per-strategy leg OI,
# probability-of-touch<=70, IV>HV, trend/expected-move/earnings vetoes)
# still decide eligibility â€” the composite floor only stops the aggregate.
# Restored 65 -> 70 (Oct 24 2026): both loosenings above were measured while
# StrategyScorer._score_edge added the IV-over-HV premium in decimals (a
# 15-vol-point premium contributed 0.45 instead of 25), so every seller's edge
# term â€” 25-35% of the composite weight â€” was pinned near its 50 baseline.
# With edge scored in vol points, real sell setups land ~4-9 points higher and
# the 70 floor is no longer a de facto ban; keeping 65 would have stacked a
# workaround on top of the fix.
MIN_COMPOSITE_SCORE = 70.0
# Debit spreads buy premium only when the Brain's IV-Rank ceiling authorizes
# that (MIN_IV_RANK_BUY=45), which is the opposite side of the same decision
# â€” so their composite floor is the scorer's declared baseline, not baseline+5.
# StrategyScorer documents "Normalize around 70 = baseline"; a 70 floor made
# every buy structure structurally unreachable over a live 12,530-pair chain
# sweep (Oct 2026, measured best 69.9) while 946 pairs cleared the execution
# gate. Sell structures share the same 70 bar since the Oct 2026 sweep.
MIN_COMPOSITE_SCORE_DEBIT = 70.0
MIN_EDGE_SCORE = 60.0
# Sell-side edge floor is lower than the directional/debit floor because the
# edge sub-score is centred on 50 and only credits IV rank above 50
# (min((iv_rank-50)*0.3, 15)); with the 60 floor a seller needed IV-over-HV
# >= ~3.3 vol points (or IVR >= 83) just to clear the aggregate. Measured
# live on 2026-12-16: edge<60 was the top rejection reason for IWM (210 of
# 392 bear-call candidates) and XLE. Research (tastytrade / ProjectFinance /
# OptionsPilot / ApexVol) licenses defined-risk selling from ~IVR 30 with a
# positive variance premium; structure gates (PoT, 1-SD expected move, DTE
# band, OI, IV>HV, credit/width, trend, earnings/macro) still decide.
MIN_EDGE_SCORE_SELL = 55.0
MIN_PROBABILITY_OF_PROFIT = 55.0
MIN_PROBABILITY_OF_PROFIT_DEBIT = 45.0
MIN_LIQUIDITY_VOLUME = 10
MIN_LIQUIDITY_OI = 100
# OpScanBot-compatible execution floors. These are deliberately stricter than
# the generic liquidity fallback because opening and later closing a premium
# selling structure both depend on dependable open interest.
MIN_SINGLE_LEG_OI = 500
# Both spread legs need real open interest so the position stays closable,
# but 250-on-every-leg quietly excluded nearly every underlying except the
# mega-caps: measured live, Visa's 380P two weeks out carries OI ~121 --
# healthy liquidity -- yet failed this floor, and zero candidates survived
# for whole universes at a time. Aligned with MIN_LIQUIDITY_OI: spreads are
# defined-risk and the short leg is hedged by the long leg.
MIN_CREDIT_SPREAD_LEG_OI = 100
# TastyTrade / ORATS professional volatility gates. These mirror the
# market-maker playbook: only sell premium when it is expensive (elevated IV
# Rank, IV above realized volatility) and the market is not in a crash regime
# (VIX spike). Only buy premium when it is cheap. The Brain's strategy
# selection uses stricter per-strategy IVR bands; these gates apply uniformly
# to every scored candidate so no structure slips through on rank alone.
MIN_IV_RANK_SELL = 30
MIN_IV_RANK_BUY = 45
# VIX ceiling for selling premium. Aligned with the Brain's extreme-VIX veto
# (ai_brain._select_best_strategy returns no_trade above 30), so the Brain and
# the recommender agree on the same crash-regime line.
MAX_VIX_SELL = 30
# An iron condor collecting less than a third of its wing width is a
# lottery-ticket structure with a huge max-loss tail â€” not a core book trade.
MIN_IRON_CONDOR_CREDIT_TO_WIDTH = 0.33
# A tested short strike is where premium sellers lose money: the probability of
# touch (POT) accounts for the path, not just the expiry. Short strikes likely
# to be touched are rejected even when their expiry POP looks fine.
MAX_PROBABILITY_OF_TOUCH_SELL = 70
# A spread credit so small it barely covers the round-trip costs is a zero- or
# negative-EV trade after commissions regardless of its win rate. Skip it.
MIN_SPREAD_CREDIT = 0.15
# A flat dollar credit is not comparable across $1 and $10-wide spreads. This
# execution-quality floor complements (rather than replaces) the commission
# floor above.
MIN_CREDIT_SPREAD_CREDIT_TO_WIDTH = 0.25

# â”€â”€ Empirical outcome gate â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Model POP is a probability; realized outcomes are the ground truth. The gate
# reads the published journal (the single source of truth â€” only actually
# placed paper trades) and refuses a short-premium strategy whose realized
# record is persistently losing. Too few samples or any fetch failure fail
# open â€” the gate never mints a rejection from unavailable data, and a cached
# TTL keeps the scan path off the network except on first use.
EMPIRICAL_JOURNAL_URL = "https://journal.astraiva.app/trades.json"
MIN_EMPIRICAL_SAMPLES = 10
MIN_EMPIRICAL_WIN_RATE = 50.0
EMPIRICAL_CACHE_TTL_SECONDS = 6 * 3600
_EMPIRICAL_CACHE: Dict[str, Any] = {"at": 0.0, "by_strategy": None}

# Candidate type -> the strategy name the paper ledger / journal records
# (TradeRecommendation.strategy_type.value). The empirical gate judges each
# strategy on its OWN record: pooling every short-premium trade let 7 losing
# CSPs veto bear-call spreads that were 3/3 winners, and once the pool went
# negative nothing could ever trade again to change it -- the gate starved
# the learning loop of the very evidence it needs.
CANDIDATE_JOURNAL_STRATEGY = {
    "csp": "cash_secured_put",
    "cc": "covered_call",
    "bull_put": "bull_put_credit",
    "bear_call": "bear_call_credit",
    "iron_condor": "iron_condor",
    "earnings_iron_condor": "earnings_iron_condor",
    "call_debit": "call_debit_spread",
    "put_debit": "put_debit_spread",
}

# Per-call rejection tally. Every gate that refuses a candidate records WHY,
# so an empty /recommend answer explains itself (funnel + top reasons + the
# best near-misses) instead of returning a silent zero. A ContextVar keeps
# concurrent requests' tallies apart; with no active tally, recording is a
# no-op, so direct gate calls (tests, other callers) are unaffected.
_REJECTIONS: ContextVar[Optional[Dict[str, Any]]] = ContextVar("tf_rejections", default=None)
MAX_NEAR_MISSES = 5
MAX_REJECTION_REASONS = 12


def _new_tally() -> Dict[str, Any]:
    return {"symbol": None, "counts": Counter(), "near_misses": [],
            "funnel": Counter(), "skipped_symbols": {}}


def _reject(strategy: Optional[str], reason: str,
            candidate: Optional[Dict[str, Any]] = None, **detail: Any) -> None:
    """Record one refusal on the active tally (no-op outside a request)."""
    tally = _REJECTIONS.get()
    if tally is None:
        return
    tally["counts"][f"{strategy or 'any'}: {reason}"] += 1
    if candidate is None and not detail:
        return
    score = (candidate or {}).get("score") or {}
    roi = (candidate or {}).get("roi") or {}
    miss = {
        "symbol": (candidate or {}).get("symbol") or tally.get("symbol"),
        "strategy": strategy,
        "reason": reason,
        "composite": round(float(detail.pop("composite", score.get("composite_score", 0)) or 0), 1),
        "edge": round(float(detail.pop("edge", score.get("edge_score", 0)) or 0), 1),
        "pop": round(float(detail.pop("pop", roi.get("probability_of_profit", 0)) or 0), 1),
    }
    for key in ("expiry", "dte", "short_strike", "long_strike", "strike"):
        if candidate and candidate.get(key) not in (None, ""):
            miss[key] = candidate[key]
    miss.update({k: v for k, v in detail.items() if v is not None})
    misses = tally["near_misses"]
    misses.append(miss)
    if len(misses) > MAX_NEAR_MISSES * 40:
        # Bounded memory: keep the best per (symbol, strategy, reason).
        best: Dict[Tuple, Dict[str, Any]] = {}
        for m in misses:
            k = (m.get("symbol"), m.get("strategy"), m.get("reason"))
            if k not in best or m["composite"] > best[k]["composite"]:
                best[k] = m
        misses[:] = sorted(best.values(), key=lambda m: m["composite"], reverse=True)[:MAX_NEAR_MISSES * 8]


def _summarize_tally(tally: Dict[str, Any]) -> Dict[str, Any]:
    # One near-miss per (symbol, strategy, reason): neighbouring strikes that
    # failed the same gate say nothing new.
    misses, seen = [], set()
    for miss in sorted(tally["near_misses"], key=lambda m: m["composite"], reverse=True):
        key = (miss.get("symbol"), miss.get("strategy"), miss.get("reason"))
        if key not in seen:
            seen.add(key)
            misses.append(miss)
    return {
        "funnel": dict(tally["funnel"]),
        "reasons": [
            {"reason": reason, "count": count}
            for reason, count in tally["counts"].most_common(MAX_REJECTION_REASONS)
        ],
        "near_misses": misses[:MAX_NEAR_MISSES],
        "skipped_symbols": tally["skipped_symbols"],
    }


class TradeRecommender:
    """
    The complete trade recommendation engine.
    Takes capital in â†’ produces specific trades out.
    """

    def __init__(self):
        self.roi_calc = ROICalculator()
        self.analytics = OptionsAnalytics()
        self.scorer = StrategyScorer()
        self.risk_manager = RiskManager()

    def generate_recommendations(
        self,
        account: AccountInfo,
        market_data: Dict[str, Any],
        option_chains: Dict[str, List[Dict[str, Any]]],
        technical_data: Dict[str, Any],
        flow_data: Dict[str, Any] = None,
        volatility_data: Dict[str, Any] = None,
        diversify_underlyings: bool = True,
        mode: str = "standard",
        allowed_types: Optional[set] = None,
        learned_adjustments: Optional[List[Dict[str, Any]]] = None,
        risk_per_trade_pct: Optional[float] = None,
        market_trend: Optional[str] = None,
    ) -> AdvisoryOutput:
        """
        MAIN ENTRY POINT: Capital In â†’ Trade Recommendations Out.
        
        Args:
            account: User's IBKR account info
            market_data: Current market data (VIX, IV rank, prices)
            option_chains: Option chains keyed by symbol
            technical_data: Technical indicators
            flow_data: Unusual activity, dark pool, sentiment
            volatility_data: IV, HV, term structure
        
        Returns:
            AdvisoryOutput with ranked recommendations
        """
        tally = _new_tally()
        token = _REJECTIONS.set(tally)
        try:
            output = self._generate_recommendations(
                account, market_data, option_chains, technical_data, flow_data,
                volatility_data, diversify_underlyings, mode, allowed_types,
                learned_adjustments, risk_per_trade_pct, market_trend,
            )
        finally:
            _REJECTIONS.reset(token)
        output.rejections = _summarize_tally(tally)
        return output

    def _generate_recommendations(
        self, account, market_data, option_chains, technical_data, flow_data,
        volatility_data, diversify_underlyings, mode, allowed_types,
        learned_adjustments, risk_per_trade_pct, market_trend=None,
    ) -> AdvisoryOutput:
        tally = _REJECTIONS.get() or _new_tally()
        flow_data = flow_data or {}
        volatility_data = volatility_data or {}
        warnings = []

        # Step 1: Determine market regime
        regime = self._detect_market_regime(market_data, volatility_data)

        # Step 2: Calculate available capital. A capital bucket may set its own
        # per-trade risk (the $1,000 growth bucket cannot fit a $1-wide spread
        # under 2% of $1,000); its hard limit is then the Bridge's bucket-equity
        # check, not the RiskManager's book-wide ceiling.
        risk_per_trade = (
            account.total_equity * risk_per_trade_pct / 100
            if risk_per_trade_pct else self._calculate_risk_per_trade(account)
        )
        max_capital_per_trade = risk_per_trade * 5  # Max 5x risk as capital
        cash_secured_cap = account.total_equity * MAX_CASH_SECURED_ALLOCATION_PCT

        # Step 3: Analyze existing positions
        portfolio_greeks = self._analyze_portfolio_greeks(account.current_positions)

        # Step 4: Generate candidates for each symbol
        all_candidates = []
        for symbol, chain in option_chains.items():
            tally["symbol"] = symbol
            if not chain:
                tally["skipped_symbols"][symbol] = "empty option chain"
                continue
            stock_price = market_data.get(f"{symbol}_price", 0)
            if stock_price <= 0:
                tally["skipped_symbols"][symbol] = "no underlying price"
                continue

            symbol_volatility = volatility_data.get(symbol, volatility_data)
            shares_owned = sum(
                max(float(position.get("position", 0)), 0)
                for position in account.current_positions
                if position.get("symbol", "").upper() == symbol.upper()
            )
            candidates = self._scan_symbol(
                symbol=symbol,
                stock_price=stock_price,
                chain=chain,
                regime=regime,
                market_data=market_data,
                technical_data=technical_data.get(symbol, {}),
                flow_data=flow_data.get(symbol, {}),
                volatility_data=symbol_volatility,
                risk_per_trade=risk_per_trade,
                max_capital=max_capital_per_trade,
                shares_owned=shares_owned,
                cash_secured_cap=cash_secured_cap,
                mode=mode,
            )
            if allowed_types is not None:
                candidates = [c for c in candidates if c.get("type") in allowed_types]
            # Research-backed theta sleeve (docs/STRATEGY_RESEARCH.md): a
            # mechanical 30-45 DTE, ~0.20-delta defined-risk vertical in the
            # trend direction, priced with the same executable credit /
            # liquidity / risk gates as the scored path but NOT requiring the
            # aggregate composite/edge score. Downstream touch, context,
            # empirical, market, learning and selection gates still apply.
            candidates.extend(self._theta_sleeve_candidates(
                symbol, stock_price, chain, symbol_volatility,
                technical_data.get(symbol, {}), risk_per_trade,
            ))
            all_candidates.extend(candidates)
        tally["symbol"] = None
        tally["funnel"]["passed_quality"] = len(all_candidates)

        # Step 4b: A tested short strike is where premium sellers lose money.
        # Reject sell structures whose short legs are likely to be touched
        # before expiry even when their expiry POP clears the quality floor.
        all_candidates = [
            candidate for candidate in all_candidates
            if self._passes_touch_gate(candidate)
        ]
        tally["funnel"]["passed_touch"] = len(all_candidates)

        # Step 4c: High-win-rate context gates (trade with the trend, sell
        # premium only outside the 1-SD expected move, only at 21-60 DTE).
        # A mechanically-perfect structure on a strong chain is still refused
        # when the *context* â€” trend, distance to the expected move, time
        # remaining â€” is wrong; high win rates come from context selection.
        all_candidates = [
            candidate for candidate in all_candidates
            if self._passes_high_winrate_gate(candidate)
        ]
        tally["funnel"]["passed_context"] = len(all_candidates)

        # Step 4d: Empirical outcome gate â€” model POP is a probability, not a
        # track record. A short-premium strategy that is *actually losing* on
        # the paper journal is refused here even when its expiry POP clears
        # every model gate. Fails open below MIN_EMPIRICAL_SAMPLES and on any
        # fetch failure, so it can never fabricate a rejection.
        all_candidates = [
            candidate for candidate in all_candidates
            if self._passes_empirical_gate(candidate)
        ]
        tally["funnel"]["passed_empirical"] = len(all_candidates)

        # Step 4d2: Market direction (agents/trade_engine/market_regime.py).
        # The executor orders from this path, not the Brain's pick, so a
        # notification for a bear call could otherwise return a CSP here.
        if market_trend:
            from agents.learning.trade_review import canonical_strategy
            from agents.trade_engine.market_regime import blocks as market_blocks
            kept = []
            for candidate in all_candidates:
                if market_blocks(canonical_strategy(candidate.get("type")), market_trend)                         or market_blocks(candidate.get("type"), market_trend):
                    _reject(candidate.get("type"), "SPY below its 50-day (market downtrend)")
                    continue
                kept.append(candidate)
            all_candidates = kept
            tally["funnel"]["passed_market"] = len(all_candidates)

        # Step 4e: Learned setup adjustments (agents/learning/trade_review.py):
        # setups that reliably lost on the journal are vetoed, weak ones lose a
        # few composite points, reliably winning ones gain a few. Tighten-mostly
        # and capped, so learning nudges the research-based score.
        if learned_adjustments:
            all_candidates = self._apply_learned_adjustments(all_candidates, learned_adjustments)
        tally["funnel"]["passed_learning"] = len(all_candidates)

        # Step 5: Rank all candidates
        ranked = self.scorer.rank_strategies(all_candidates)

        # Step 6: Select top recommendations (respecting portfolio limits)
        selected = self._select_recommendations(
            ranked=ranked,
            account=account,
            portfolio_greeks=portfolio_greeks,
            risk_per_trade=risk_per_trade,
            diversify_underlyings=diversify_underlyings,
        )
        tally["funnel"]["selected"] = len(selected)

        # Step 7: Convert to TradeRecommendation objects
        recommendations = []
        total_deployed = 0
        for cand in selected:
            rec = self._build_recommendation(
                cand, regime, market_data, volatility_data, risk_per_trade=risk_per_trade,
            )
            if rec:
                recommendations.append(rec)
                total_deployed += rec.capital_required * rec.quantity

        # Step 8: Generate warnings
        warnings = self._generate_warnings(account, portfolio_greeks, recommendations)

        return AdvisoryOutput(
            account_summary=account,
            recommendations=recommendations,
            market_context={
                "regime": regime.value,
                "vix": market_data.get("vix", 0),
                "iv_rank": market_data.get("iv_rank"),
                "trend": technical_data.get("overall_trend", "neutral"),
            },
            portfolio_analysis={
                "current_positions": len(account.current_positions),
                "net_delta": portfolio_greeks.get("net_delta", 0),
                "net_vega": portfolio_greeks.get("net_vega", 0),
                "net_theta": portfolio_greeks.get("net_theta", 0),
                "portfolio_heat": portfolio_greeks.get("portfolio_heat", 0),
            },
            total_capital_deployed=total_deployed,
            remaining_buying_power=account.buying_power - total_deployed,
            warnings=warnings,
        )

    def _scan_symbol(
        self,
        symbol: str,
        stock_price: float,
        chain: List[Dict],
        regime: MarketRegime,
        market_data: Dict,
        technical_data: Dict,
        flow_data: Dict,
        volatility_data: Dict,
        risk_per_trade: float,
        max_capital: float,
        shares_owned: float = 0,
        cash_secured_cap: Optional[float] = None,
        mode: str = "standard",
    ) -> List[Dict]:
        """Scan a single symbol for strategy opportunities.

        mode="earnings" builds only the earnings IV-crush condor (first expiry
        after the print, shorts outside the implied earnings move); the
        standard 21-60 DTE playbook is skipped entirely in that mode.
        """
        candidates = []
        if cash_secured_cap is None:
            cash_secured_cap = max_capital

        # Calculate analytics
        max_pain = self.analytics.max_pain(chain)
        exp_move = self.analytics.expected_move(
            stock_price,
            volatility_data.get("iv", 0.20),
            volatility_data.get("dte", 30),
        )
        nvrp = self.analytics.net_volatility_risk_premium(
            volatility_data.get("iv", 0.20),
            volatility_data.get("hv_20", 0.18),
            volatility_data.get("hv_30"),
            volatility_data.get("hv_60"),
        )
        # Carry the real, symbol-specific context into every strategy score.
        # Previously each scorer received a fixed VIX of 20 and IV expressed
        # as an IV-rank, which distorted the strategy comparison.
        nvrp["iv_rank"] = volatility_data.get("iv_rank", 50)
        nvrp["vix"] = market_data.get("vix", 20)
        nvrp["trend"] = technical_data.get("trend", "neutral")

        # Group options by expiry
        expiries = {}
        for opt in chain:
            exp = opt.get("expiry", "")
            if exp not in expiries:
                expiries[exp] = []
            expiries[exp].append(opt)

        earnings_mode = mode == "earnings"
        implied_move_pct = volatility_data.get("earnings_implied_move_pct")
        days_to_earnings = volatility_data.get("days_to_earnings")
        if earnings_mode and (not implied_move_pct or days_to_earnings is None):
            return candidates  # no implied move or no print date: no earnings play

        in_band = [
            e for e, o in expiries.items()
            if o and (earnings_mode or 14 <= int(o[0].get("dte", 30) or 30) <= 60)
        ]
        if not in_band:
            tally = _REJECTIONS.get()
            if tally is not None:
                tally["skipped_symbols"][symbol] = (
                    "no expiry in the 14-60 DTE band" if not earnings_mode
                    else "no expiry after the earnings print"
                )

        # For each expiry, try all strategies
        for expiry, opts in expiries.items():
            dte = opts[0].get("dte", 30) if opts else 30
            if earnings_mode:
                # First expiry that settles after the reaction session.
                if dte < int(days_to_earnings) + 1 or dte > EARNINGS_PLAY_MAX_DTE:
                    continue
            # Avoid stale leaps and near-expiry contracts for the standard
            # defined-risk playbook. Their actual DTE comes from the provider,
            # never a placeholder.
            elif dte < 14 or dte > 60:
                continue
            # Sort by strike: free chains arrive grouped per expiry but their
            # within-expiry row order is not contractual. The pairing loops
            # below depend on ascending order -- and before this sort, the
            # bull-put and put-debit loops paired each strike with HIGHER
            # strikes as their "lower" leg, so those two strategies could
            # never produce a candidate at all.
            calls = sorted(
                [o for o in opts if o.get("option_type", "").upper() == "CALL"],
                key=lambda o: float(o.get("strike", 0) or 0),
            )
            puts = sorted(
                [o for o in opts if o.get("option_type", "").upper() == "PUT"],
                key=lambda o: float(o.get("strike", 0) or 0),
            )

            if earnings_mode:
                cand = self._score_iron_condor(
                    symbol, stock_price, puts, calls, dte, regime, technical_data,
                    flow_data, nvrp, risk_per_trade, max_capital,
                    expected_move=stock_price * float(implied_move_pct) / 100 * EARNINGS_SHORT_STRIKE_MOVE_MULTIPLE,
                    candidate_type="earnings_iron_condor",
                    min_credit_to_width=MIN_EARNINGS_IC_CREDIT_TO_WIDTH,
                )
                if cand:
                    candidates.append(cand)
                continue


            # Strategy 1: Cash-Secured Puts (credit selling)
            for put in puts:
                cand = self._score_csp(
                    symbol, stock_price, put, dte, regime, technical_data,
                    flow_data, nvrp, risk_per_trade, cash_secured_cap
                )
                if cand:
                    candidates.append(cand)

            # Strategy 2: Covered Calls are only valid against existing shares.
            if shares_owned >= 100:
                for call in calls:
                    cand = self._score_cc(
                        symbol, stock_price, call, dte, regime, technical_data,
                        flow_data, nvrp, risk_per_trade, cash_secured_cap
                    )
                    if cand:
                        candidates.append(cand)

            # Strategy 3: Bull Put Credit Spreads â€” short at a HIGHER strike,
            # long below it (ascending list: longs are the entries before i).
            for i, short_put in enumerate(puts):
                for long_put in puts[:i]:
                    cand = self._score_bull_put(
                        symbol, stock_price, short_put, long_put, dte, regime,
                        technical_data, flow_data, nvrp, risk_per_trade, max_capital
                    )
                    if cand:
                        candidates.append(cand)

            # Strategy 4: Bear Call Credit Spreads
            for i, call in enumerate(calls):
                for higher_call in calls[i+1:]:
                    cand = self._score_bear_call(
                        symbol, stock_price, call, higher_call, dte, regime,
                        technical_data, flow_data, nvrp, risk_per_trade, max_capital
                    )
                    if cand:
                        candidates.append(cand)

            # Strategy 5: Iron Condors
            if len(puts) >= 2 and len(calls) >= 2:
                cand = self._score_iron_condor(
                    symbol, stock_price, puts, calls, dte, regime,
                    technical_data, flow_data, nvrp, risk_per_trade, max_capital
                )
                if cand:
                    candidates.append(cand)

            if not BUY_DEBIT_SPREADS:
                continue

            # Strategy 6: Call Debit Spreads
            for i, call in enumerate(calls):
                for higher_call in calls[i+1:]:
                    cand = self._score_call_debit(
                        symbol, stock_price, call, higher_call, dte, regime,
                        technical_data, flow_data, nvrp, risk_per_trade, max_capital
                    )
                    if cand:
                        candidates.append(cand)

            # Strategy 7: Put Debit Spreads â€” long at a HIGHER strike, short
            # below it (ascending list: shorts are the entries before i).
            for i, long_put in enumerate(puts):
                for short_put in puts[:i]:
                    cand = self._score_put_debit(
                        symbol, stock_price, long_put, short_put, dte, regime,
                        technical_data, flow_data, nvrp, risk_per_trade, max_capital
                    )
                    if cand:
                        candidates.append(cand)

        return candidates

    @staticmethod
    def _net_leg_greek(legs: List[Dict[str, Any]], greek: str) -> float:
        """Net position greek per contract: -x100 for sold legs, +x100 bought."""
        total = 0.0
        for leg in legs:
            value = float(leg.get(greek, 0) or 0) * 100
            total += -value if leg.get("action") == "SELL" else value
        return total

    @classmethod
    def _theta_per_day(cls, legs: List[Dict[str, Any]]) -> float:
        """Position theta the seller collects, dollars per contract per day.

        The scorer's theta dimension divides theta x DTE by the credit in
        dollars; no opt_ctx carried theta before, so every premium sale sat at
        that dimension's baseline (it is weighted 30% in a neutral regime).
        """
        return max(0.0, cls._net_leg_greek(legs, "theta"))

    @staticmethod
    def _strategy_market_context(nvrp: Dict[str, Any], tech: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize the actual per-symbol volatility and technical context."""
        return {
            "iv_rank": nvrp.get("iv_rank", 50),
            "vix": nvrp.get("vix", 20),
            "trend": tech.get("trend", nvrp.get("trend", "neutral")),
            "hv_20": nvrp.get("hv_20", nvrp.get("iv", 0.20)),
        }

    @staticmethod
    def _executable_credit(short_leg: Dict[str, Any], long_leg: Dict[str, Any]) -> Optional[float]:
        """Return conservative spread credit: sell bid less buy ask.

        Last-trade prices are deliberately excluded because they may be stale
        and cannot be assumed to be obtainable when opening a spread.
        """
        try:
            short_bid = float(short_leg.get("bid", 0) or 0)
            long_ask = float(long_leg.get("ask", 0) or 0)
        except (TypeError, ValueError):
            return None
        if short_bid <= 0 or long_ask <= 0:
            return None
        return short_bid - long_ask

    @staticmethod
    def _tight_market(contract: Dict[str, Any]) -> bool:
        """Two-sided quote within MAX_UNKNOWN_OI_SPREAD_PCT of its mid."""
        try:
            bid = float(contract.get("bid", 0) or 0)
            ask = float(contract.get("ask", 0) or 0)
        except (TypeError, ValueError):
            return False
        if bid <= 0 or ask <= bid:
            return False
        return (ask - bid) / ((ask + bid) / 2) <= MAX_UNKNOWN_OI_SPREAD_PCT

    @classmethod
    def _has_liquidity(cls, contract: Dict[str, Any], minimum_oi: int = MIN_LIQUIDITY_OI) -> bool:
        """Require either current participation or sufficient open interest."""
        if float(contract.get("volume", 0) or 0) >= MIN_LIQUIDITY_VOLUME:
            return True
        return cls._has_minimum_open_interest(contract, minimum_oi)

    @classmethod
    def _has_minimum_open_interest(cls, contract: Dict[str, Any], minimum_oi: int) -> bool:
        """Use an OI-only floor when a strategy must remain readily closable.
        Unknown OI (the IBKR proxy's open_interest_known=False, e.g. CME
        futures options, or a missing value) falls back to the quote-tightness
        test rather than reading as zero."""
        open_interest = contract.get("open_interest")
        if open_interest is None or contract.get("open_interest_known") is False:
            return cls._tight_market(contract)
        return float(open_interest or 0) >= minimum_oi

    @classmethod
    def _passes_credit_spread_execution_gate(
        cls, short_leg: Dict[str, Any], long_leg: Dict[str, Any], credit: float, width: float
    ) -> bool:
        """Shared OpScanBot-compatible execution gate for vertical spreads."""
        return (
            width > 0
            and credit / width >= MIN_CREDIT_SPREAD_CREDIT_TO_WIDTH
            and cls._has_minimum_open_interest(short_leg, MIN_CREDIT_SPREAD_LEG_OI)
            and cls._has_minimum_open_interest(long_leg, MIN_CREDIT_SPREAD_LEG_OI)
        )

    @classmethod
    def _theta_sleeve_candidates(
        cls, symbol, stock_price, chain, nvrp, tech, risk_per_trade=None,
    ) -> List[Dict[str, Any]]:
        """Mechanical defined-risk vertical in the trend direction.

        Evidence (docs/STRATEGY_RESEARCH.md): 30-45 DTE, ~16-delta short
        strike (1-SD OTM), width ~0.5% of spot sized to the risk budget,
        executable credit >= $0.10, both legs OI >= 100. A neutral trend
        routes to the iron-condor variant. Management (50% take-profit,
        2x-credit stop, 21-DTE exit) is owned by the position manager.
        """
        import datetime as _dt
        if not chain or stock_price <= 0:
            return []
        # The sleeve must obey the same evidence-based volatility gate as the
        # scored path: no new short premium when IV rank < 30, IV <= 20d
        # realized vol (no variance risk premium), or VIX > 30. The Dec 23-31
        # live fills that lost money all entered with IVR 0-21; the winners
        # entered at IVR 41 and 100.
        if cls._volatility_gate_failure("bull_put", nvrp or {}) is not None:
            return []
        trend = str(tech.get("trend") or "").lower()
        if trend == "bearish":
            ctype, roi_side = "CALL", "call"
        elif trend == "bullish":
            ctype, roi_side = "PUT", "put"
        elif trend == "neutral":
            return cls._theta_condor_candidates(
                symbol, stock_price, chain, nvrp, tech, risk_per_trade,
            )
        else:
            return []
        today = _dt.date.today()
        days_to_earnings = tech.get("days_to_earnings")
        width = max(1.0, round(stock_price * 0.005))
        if risk_per_trade:
            # Sleeve must fit the executor's per-trade risk budget
            # (max loss = (width - credit) * 100).
            width = max(1.0, min(width, math.floor(float(risk_per_trade) / 100.0)))
        best = None
        for opt in chain:
            if str(opt.get("option_type") or opt.get("type") or "").upper() != ctype:
                continue
            expiry = str(opt.get("expiry") or "")
            try:
                dte = (_dt.date.fromisoformat(expiry[:10]) - today).days
            except ValueError:
                continue
            if not 30 <= dte <= 45:
                continue
            if isinstance(days_to_earnings, (int, float)) and 0 <= days_to_earnings <= dte + 2:
                continue
            strike = float(opt.get("strike", 0) or 0)
            if ctype == "CALL" and strike <= stock_price:
                continue
            if ctype == "PUT" and not 0 < strike < stock_price:
                continue
            delta = opt.get("delta")
            if isinstance(delta, (int, float)):
                d = abs(float(delta))
                d = d * 100 if d <= 1 else d
                if abs(d - 15.0) > 6.0:
                    continue
            else:
                continue
            long_target = strike + width if ctype == "CALL" else strike - width
            if long_target <= 0:
                continue
            long_leg = min(
                (
                    o for o in chain
                    if str(o.get("option_type") or o.get("type") or "").upper() == ctype
                    and str(o.get("expiry") or "") == expiry
                    and float(o.get("strike", 0) or 0) > 0
                    and (float(o["strike"]) > strike if ctype == "CALL" else float(o["strike"]) < strike)
                ),
                key=lambda o: abs(float(o.get("strike", 0)) - long_target),
                default=None,
            )
            if long_leg is None:
                continue
            long_strike = float(long_leg.get("strike", 0))
            actual_width = abs(long_strike - strike)
            credit = cls._executable_credit(opt, long_leg)
            if credit is None or credit < 0.10:
                continue
            # The generic 25%-of-width floor is calibrated for ~30-delta
            # spreads; a ~16-delta 1-SD spread collects ~16% of width by
            # construction. The sleeve instead relies on delta/POP, 1-SD
            # context, credit >= $0.15 and per-leg OI >= 100.
            if not cls._has_minimum_open_interest(opt, MIN_CREDIT_SPREAD_LEG_OI):
                continue
            if not cls._has_minimum_open_interest(long_leg, MIN_CREDIT_SPREAD_LEG_OI):
                continue
            capital = (actual_width - credit) * 100
            roi = cls().roi_calc.credit_spread_roi(
                strike, long_strike, credit, dte, stock_price, roi_side,
                float(nvrp.get("iv", 0.20) or 0.20),
            )
            # Exact expiry probability of profit (payoff_math, OptionLab-style
            # analytic integration) must clear the same 55% quality floor the
            # scored path uses on its expiry POP.
            stats = payoff_stats(
                [{**opt, "action": "SELL"}, {**long_leg, "action": "BUY"}],
                credit, stock_price, float(nvrp.get("iv", 0.20) or 0.20), dte,
            )
            if not stats or stats["pop_pct"] < MIN_PROBABILITY_OF_PROFIT:
                continue
            quality = credit / actual_width
            key = (quality, -abs(d - 15.0) if isinstance(delta, (int, float)) else 0)
            if best is None or key > best[0]:
                best = (key, opt, long_leg, expiry, dte, strike, long_strike, actual_width, credit, capital, roi)
        if best is None:
            return []
        _, short_leg, long_leg, expiry, dte, strike, long_strike, width_actual, credit, capital, roi = best
        legs = [{**short_leg, "action": "SELL"}, {**long_leg, "action": "BUY"}]
        pre_expiry = simulate_exit_stats(
            legs, credit, stock_price, float(nvrp.get("iv", 0.20) or 0.20), dte,
        )
        score = cls().scorer.score_strategy(
            StrategyType.BEAR_CALL_CREDIT if ctype == "CALL" else StrategyType.BULL_PUT_CREDIT,
            cls()._strategy_market_context(nvrp, tech),
            {
                "iv": nvrp.get("iv", 0.20), "dte": dte,
                "volume": short_leg.get("volume", 0), "open_interest": short_leg.get("open_interest", 0),
                "bid": short_leg.get("bid", 0), "ask": short_leg.get("ask", 0),
                "credit": credit, "max_profit": credit * 100,
                "max_loss": (width_actual - credit) * 100,
            },
            tech, {},
        )
        return [{
            "type": "bear_call" if ctype == "CALL" else "bull_put",
            "sleeve": "theta_baseline",
            "symbol": symbol,
            "stock_price": stock_price,
            "short_strike": strike,
            "long_strike": long_strike,
            "expiry": expiry,
            "dte": dte,
            "credit": credit,
            "width": width_actual,
            "capital_required": capital,
            "roi": roi,
            "score": score,
            "nvrp": nvrp,
            "pre_expiry": pre_expiry,
            "legs": legs,
        }]

    @classmethod
    def _theta_condor_candidates(
        cls, symbol, stock_price, chain, nvrp, tech, risk_per_trade=None,
    ) -> List[Dict[str, Any]]:
        """Neutral-trend iron condor: 30-45 DTE, ~15-delta put and call
        shorts, ~0.5%-of-spot wings sized to the per-trade risk budget.
        Evidence: tastytrade/ThetaBench define-range premium selling — both
        shorts outside the 1-SD expected move, 50% take-profit / 21-DTE exit.
        """
        import datetime as _dt
        width = max(1.0, round(stock_price * 0.005))
        if risk_per_trade:
            width = max(1.0, min(width, math.floor(float(risk_per_trade) / 100.0)))
        today = _dt.date.today()
        days_to_earnings = tech.get("days_to_earnings")
        by_expiry: Dict[tuple, List[Dict[str, Any]]] = {}
        for opt in chain:
            ot = str(opt.get("option_type") or opt.get("type") or "").upper()
            if ot not in ("CALL", "PUT"):
                continue
            expiry = str(opt.get("expiry") or "")
            try:
                dte = (_dt.date.fromisoformat(expiry[:10]) - today).days
            except ValueError:
                continue
            if 30 <= dte <= 45:
                by_expiry.setdefault((expiry, dte), []).append(opt)

        def _delta_pct(opt):
            delta = opt.get("delta")
            if not isinstance(delta, (int, float)):
                return None
            d = abs(float(delta))
            return d * 100 if d <= 1 else d

        def _pick_short(options, side: str):
            candidates = []
            for o in options:
                d = _delta_pct(o)
                if d is None or abs(d - 15.0) > 6.0:
                    continue
                strike = float(o.get("strike", 0) or 0)
                if side == "PUT" and not 0 < strike < stock_price:
                    continue
                if side == "CALL" and strike <= stock_price:
                    continue
                if not cls._has_minimum_open_interest(o, MIN_CREDIT_SPREAD_LEG_OI):
                    continue
                if float(o.get("bid", 0) or 0) <= 0:
                    continue
                candidates.append((o, d, strike))
            if not candidates:
                return None
            return min(candidates, key=lambda c: (abs(c[1] - 15.0), -float(c[0].get("open_interest", 0) or 0)))

        best = None
        for (expiry, dte), opts in by_expiry.items():
            if isinstance(days_to_earnings, (int, float)) and 0 <= days_to_earnings <= dte + 2:
                continue
            puts = [o for o in opts if str(o.get("option_type") or o.get("type") or "").upper() == "PUT"]
            calls = [o for o in opts if str(o.get("option_type") or o.get("type") or "").upper() == "CALL"]
            ps_pick = _pick_short(puts, "PUT")
            cs_pick = _pick_short(calls, "CALL")
            if not ps_pick or not cs_pick:
                continue
            put_short, _, put_strike = ps_pick
            call_short, _, call_strike = cs_pick
            put_target = put_strike - width
            if put_target <= 0:
                continue
            put_long = min(
                (o for o in puts if 0 < float(o.get("strike", 0) or 0) < put_strike
                 and cls._has_minimum_open_interest(o, MIN_CREDIT_SPREAD_LEG_OI)),
                key=lambda o: abs(float(o.get("strike", 0)) - put_target),
                default=None,
            )
            call_long = min(
                (o for o in calls if float(o.get("strike", 0) or 0) > call_strike
                 and cls._has_minimum_open_interest(o, MIN_CREDIT_SPREAD_LEG_OI)),
                key=lambda o: abs(float(o.get("strike", 0)) - (call_strike + width)),
                default=None,
            )
            if put_long is None or call_long is None:
                continue
            put_credit = cls._executable_credit(put_short, put_long)
            call_credit = cls._executable_credit(call_short, call_long)
            if put_credit is None or call_credit is None or put_credit <= 0 or call_credit <= 0:
                continue
            total_credit = put_credit + call_credit
            if total_credit < 0.15:
                continue
            put_width = put_strike - float(put_long.get("strike", 0))
            call_width = float(call_long.get("strike", 0)) - call_strike
            wing = max(put_width, call_width)
            if wing <= 0:
                continue
            max_loss = (wing - total_credit) * 100
            if max_loss <= 0:
                continue
            if risk_per_trade and max_loss > float(risk_per_trade):
                continue
            condor_legs = [
                {**put_long, "action": "BUY"},
                {**put_short, "action": "SELL"},
                {**call_short, "action": "SELL"},
                {**call_long, "action": "BUY"},
            ]
            stats = payoff_stats(
                condor_legs, total_credit, stock_price,
                float(nvrp.get("iv", 0.20) or 0.20), dte,
            )
            if not stats or stats["pop_pct"] < MIN_PROBABILITY_OF_PROFIT:
                continue
            key = (total_credit / wing, -abs(_delta_pct(put_short) - 15.0))
            if best is None or key > best[0]:
                best = (key, expiry, dte, put_short, put_long, call_short, call_long,
                        total_credit, wing, max_loss)
        if best is None:
            return []
        _, expiry, dte, put_short, put_long, call_short, call_long, total_credit, wing, max_loss = best
        roi = cls().roi_calc.iron_condor_roi(
            float(put_short["strike"]), float(put_long["strike"]),
            float(call_short["strike"]), float(call_long["strike"]),
            total_credit, dte, stock_price, float(nvrp.get("iv", 0.20) or 0.20),
        )
        score = cls().scorer.score_strategy(
            StrategyType.IRON_CONDOR,
            cls()._strategy_market_context(nvrp, tech),
            {
                "iv": nvrp.get("iv", 0.20), "dte": dte,
                "volume": put_short.get("volume", 0), "open_interest": put_short.get("open_interest", 0),
                "bid": put_short.get("bid", 0), "ask": put_short.get("ask", 0),
                "credit": total_credit, "max_profit": total_credit * 100, "max_loss": max_loss,
                "theta": cls()._theta_per_day([
                    {**put_short, "action": "SELL"}, {**put_long, "action": "BUY"},
                    {**call_short, "action": "SELL"}, {**call_long, "action": "BUY"},
                ]),
            },
            tech, {},
        )
        return [{
            "type": "iron_condor",
            "sleeve": "theta_baseline",
            "symbol": symbol,
            "stock_price": stock_price,
            "put_short": float(put_short["strike"]),
            "put_long": float(put_long["strike"]),
            "call_short": float(call_short["strike"]),
            "call_long": float(call_long["strike"]),
            "expiry": expiry,
            "dte": dte,
            "credit": total_credit,
            "wing_width": wing,
            "capital_required": max_loss,
            "roi": roi,
            "score": score,
            "nvrp": nvrp,
            "pre_expiry": simulate_exit_stats(
                condor_legs, total_credit, stock_price,
                float(nvrp.get("iv", 0.20) or 0.20), dte,
            ),
            "legs": condor_legs,
        }]

    @classmethod
    def _passes_quality_gate(
        cls,
        score: Dict[str, Any],
        roi: Dict[str, Any],
        strategy: Optional[str] = None,
        nvrp: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Reject mediocre candidates even when they rank highest in a scan."""
        min_pop = (
            MIN_PROBABILITY_OF_PROFIT_DEBIT
            if strategy in ("call_debit", "put_debit")
            else MIN_PROBABILITY_OF_PROFIT
        )
        min_composite = (
            MIN_COMPOSITE_SCORE_DEBIT
            if strategy in ("call_debit", "put_debit")
            else MIN_COMPOSITE_SCORE
        )
        tally = _REJECTIONS.get()
        if tally is not None:
            tally["funnel"]["scored"] += 1
        composite = score.get("composite_score", 0)
        edge = score.get("edge_score", 0)
        pop = roi.get("probability_of_profit", 0)
        min_edge = (
            MIN_EDGE_SCORE_SELL
            if strategy in ("csp", "cc", "bull_put", "bear_call", "iron_condor")
            else MIN_EDGE_SCORE
        )
        reason = None
        if composite < min_composite:
            reason = f"composite below {min_composite:.0f}"
        elif edge < min_edge:
            reason = f"edge below {min_edge:.0f}"
        elif pop < min_pop:
            reason = f"POP below {min_pop:.0f}%"
        else:
            reason = cls._volatility_gate_failure(strategy, nvrp or {})
        if reason:
            _reject(strategy, reason, composite=composite, edge=edge, pop=pop,
                    iv_rank=(nvrp or {}).get("iv_rank"))
            return False
        return True

    @classmethod
    def _passes_volatility_gate(
        cls, strategy: Optional[str], nvrp: Dict[str, Any]
    ) -> bool:
        return cls._volatility_gate_failure(strategy, nvrp) is None

    @staticmethod
    def _volatility_gate_failure(
        strategy: Optional[str], nvrp: Dict[str, Any]
    ) -> Optional[str]:
        """TastyTrade-style volatility regime gates for a scored strategy.

        Selling premium is only authorized when IV Rank is elevated, VIX is not
        spiking, and IV exceeds realized volatility (positive NVRP). Buying
        premium is only authorized when IV Rank is depressed. Missing
        volatility context defaults are permissive so the gate never invents a
        rejection, but the professional thresholds still apply to real data.
        """
        if strategy in ("csp", "cc", "bull_put", "bear_call", "iron_condor"):
            if float(nvrp.get("vix", 0) or 0) > MAX_VIX_SELL:
                return f"VIX above {MAX_VIX_SELL} (no premium selling)"
            if float(nvrp.get("iv_rank", 30) or 0) < MIN_IV_RANK_SELL:
                return f"IV rank below {MIN_IV_RANK_SELL} (premium too cheap to sell)"
            iv = nvrp.get("iv")
            hv_20 = nvrp.get("hv_20")
            if iv is not None and hv_20 is not None and float(iv) <= float(hv_20):
                return "IV at/below 20d realized vol (no premium edge)"
        elif strategy in ("call_debit", "put_debit"):
            if float(nvrp.get("iv_rank", 30) or 0) > MIN_IV_RANK_BUY:
                return f"IV rank above {MIN_IV_RANK_BUY} (premium too rich to buy)"
        return None

    def _passes_touch_gate(self, candidate: Dict[str, Any]) -> bool:
        """Reject sell structures whose short legs are likely to be touched.

        Probability of touch is higher than probability of profit at the same
        strike because it counts *any* visit to the level before expiry, not
        just finishing through it. A short strike with a high touch probability
        is a position that is frequently tested â€” and tested shorts are where
        premium sellers give the edge back. Debit spreads' short (hedge) legs
        are not sell decisions and are deliberately excluded.
        """
        if candidate.get("type") not in SELL_CANDIDATE_TYPES:
            return True
        stock_price = float(candidate.get("stock_price", 0) or 0)
        if stock_price <= 0:
            return True
        iv = float((candidate.get("nvrp") or {}).get("iv", 0.20) or 0.20)
        dte = int(candidate.get("dte", 30) or 30)
        for leg in candidate.get("legs", []):
            if leg.get("action") != "SELL":
                continue
            strike = float(leg.get("strike", 0) or 0)
            if strike <= 0:
                continue
            probability_of_touch = self.analytics.probability_of_touch(
                stock_price, strike, iv, dte
            )
            if probability_of_touch > MAX_PROBABILITY_OF_TOUCH_SELL:
                _reject(candidate.get("type"),
                        f"short strike touch probability above {MAX_PROBABILITY_OF_TOUCH_SELL}%",
                        candidate)
                return False
        return True

    def _passes_high_winrate_gate(self, candidate: Dict[str, Any]) -> bool:
        """Refuse candidates whose *context* is wrong for a high win rate.

        Applies the research-backed vetoes from high_winrate.py on top of the
        expiry-only quality gates:

        - Trend alignment: a bull structure into a confirmed downtrend (or a
          bear structure into an uptrend) is a losing-dice premium sale.
        - Expected-move buffer: the short strike must sit at/outside the 1-SD
          expected move, so the expiry POP is genuinely ~68%+.
        - Entry DTE band: no new short premium inside the 21-DTE gamma window,
          and nothing beyond 60 DTE where capital decays flat.

        Earnings proximity is enforced by the Brain's authoritative path (which
        owns that data); this gate is defense-in-depth where the data exists.
        """
        strategy = candidate.get("type")
        if strategy not in ("bull_put", "bear_call", "iron_condor", "csp", "cc"):
            return True
        stock_price = float(candidate.get("stock_price", 0) or 0)
        if stock_price <= 0:
            return True
        nvrp = candidate.get("nvrp", {}) or {}
        trend = nvrp.get("trend", "neutral")
        iv = float(nvrp.get("iv", 0.20) or 0.20)
        dte = int(candidate.get("dte", 30) or 30)
        rs_126 = candidate.get("relative_strength")
        hv_20 = float(nvrp.get("hv_20") or 0)
        iv_hv_ratio = iv / hv_20 if hv_20 > 0 else None

        expected_move_1sd = None
        if stock_price > 0 and iv > 0 and dte > 0:
            expected_move_1sd = self.analytics.expected_move(
                stock_price, iv, dte
            ).get("expected_move_1sd")

        short_strikes = [candidate.get("short_strike")]
        if strategy == "iron_condor":
            short_strikes = [candidate.get("put_short"), candidate.get("call_short")]
        elif strategy in ("csp", "cc"):
            # Single-leg candidates carry their (short) strike as "strike";
            # reading short_strike left it None and skipped the expected-move
            # buffer entirely for every CSP and covered call.
            short_strikes = [candidate.get("strike")]

        for strike in short_strikes:
            ok, why = hw_evaluate_entry(
                strategy,
                trend=trend,
                short_strike=strike,
                spot=stock_price,
                expected_move_1sd=expected_move_1sd,
                dte=dte,
                rs_126=rs_126,
                iv_rank=nvrp.get("iv_rank"),
                iv_hv_ratio=iv_hv_ratio,
            )
            if not ok:
                _reject(strategy, "context: " + str(why).split(" (")[0].split(":")[0],
                        candidate, detail=why)
                return False
        return True

    @staticmethod
    def _apply_learned_adjustments(candidates: List[Dict[str, Any]],
                                   adjustments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        from agents.learning.trade_review import setup_adjustment, trade_features

        kept = []
        for candidate in candidates:
            nvrp = candidate.get("nvrp") or {}
            features = trade_features({
                "asset_class": "options",
                "strategy": candidate.get("type"),
                "dte_at_entry": candidate.get("dte"),
                "conditions": {"trend": nvrp.get("trend"), "iv_rank": nvrp.get("iv_rank")},
            })
            veto, delta, reasons = setup_adjustment(adjustments, features)
            if veto:
                _reject(candidate.get("type"), "learned veto", candidate,
                        detail="; ".join(reasons)[:200])
                continue
            if delta and isinstance(candidate.get("score"), dict):
                score = dict(candidate["score"])
                score["composite_score"] = round(float(score.get("composite_score", 0)) + delta, 1)
                candidate = {**candidate, "score": score}
            if reasons:
                candidate = {**candidate, "learning_notes": reasons}
            kept.append(candidate)
        return kept

    def _passes_empirical_gate(self, candidate: Dict[str, Any]) -> bool:
        """Refuse short-premium strategies whose *realized* record is losing.

        Model probability of profit is not the same thing as a win rate; this
        gate checks the journal of actually-placed paper trades. It fails open
        below MIN_EMPIRICAL_SAMPLES and on any fetch error, so a new or
        unverifiable book never gets a fabricated rejection â€” the gate only
        acts when there is real evidence of a losing strategy.
        """
        strategy = candidate.get("type")
        if not is_premium_selling(strategy):
            return True
        stats = self._realized_outcome_stats(strategy)
        if stats is None:
            return True
        if stats["win_rate"] < MIN_EMPIRICAL_WIN_RATE or stats["expectancy"] <= 0:
            _reject(strategy, "empirical: this strategy is losing on the journal", candidate,
                    detail=f"n={stats.get('n')} win={stats['win_rate']:.0f}% "
                           f"expectancy={stats['expectancy']:+.2f}")
            return False
        return True

    def _realized_outcome_stats(self, strategy: Optional[str]) -> Optional[Dict]:
        """Summarized P&L over this strategy's closed trades in the journal.

        Judged per strategy (CANDIDATE_JOURNAL_STRATEGY), never pooled across
        all premium selling. TTL-cached; None means "insufficient or
        unavailable evidence" and callers must fail open. The journal is
        regenerated from the paper ledger by scripts/sync_journal.py, so these
        are only real outcomes.
        """
        import time as _time

        journal_name = CANDIDATE_JOURNAL_STRATEGY.get(strategy or "", strategy or "")
        cached_age = _time.time() - float(_EMPIRICAL_CACHE.get("at", 0.0))
        by_strategy = _EMPIRICAL_CACHE.get("by_strategy")
        if cached_age < EMPIRICAL_CACHE_TTL_SECONDS and by_strategy is not None:
            return by_strategy.get(journal_name)

        by_strategy = {}
        try:
            import httpx
            from agents.trade_engine.historical_backtest import summarize_outcomes
            response = httpx.get(EMPIRICAL_JOURNAL_URL, timeout=10)
            response.raise_for_status()
            journal = response.json()
            trades = journal.get("trades", []) if isinstance(journal, dict) else []
            pnls: Dict[str, List[float]] = {}
            for trade in trades:
                if str(trade.get("status", "")) != "closed":
                    continue
                name = str(trade.get("strategy", ""))
                if not is_premium_selling(name):
                    continue
                try:
                    pnl = float(trade.get("net_pnl", 0) or 0)
                except (TypeError, ValueError):
                    continue
                pnls.setdefault(name, []).append(pnl)
            by_strategy = {
                name: summarize_outcomes(values)
                for name, values in pnls.items()
                if len(values) >= MIN_EMPIRICAL_SAMPLES
            }
        except Exception:
            by_strategy = {}

        _EMPIRICAL_CACHE["at"] = _time.time()
        _EMPIRICAL_CACHE["by_strategy"] = by_strategy
        return by_strategy.get(journal_name)

    def _structure_expected_value(self, candidate: Dict[str, Any], roi_data: Dict[str, Any]) -> float:
        """Option Alpha-style expected value over three outcome zones.

        Unlike the naive ``P(max profit) - (1 - P) * max loss`` two-outcome
        model, this splits the spread into max-profit, partial-profit, and
        max-loss regions using the actual strike boundaries. The partial zone
        is valued at the midpoint of max profit and max loss, per Option
        Alpha's published approximation. Debit spreads and singles without a
        defined max loss fall back to the two-outcome model.
        """
        strategy = candidate.get("type")
        stock_price = float(candidate.get("stock_price", 0) or 0)
        nvrp = candidate.get("nvrp", {}) or {}
        iv = float(nvrp.get("iv", 0.20) or 0.20)
        dte = int(candidate.get("dte", 30) or 30)
        pop = float(roi_data.get("probability_of_profit", 0) or 0) / 100.0

        if strategy == "csp":
            max_profit = roi_data.get("max_profit") or (candidate.get("premium", 0) or 0) * 100
            max_loss = roi_data.get("max_loss") or 0
        else:
            max_profit = roi_data.get("max_profit") or candidate.get("max_profit") or 0
            max_loss = roi_data.get("max_loss") or candidate.get("max_loss") or 0

        max_profit = float(max_profit or 0)
        max_loss = float(max_loss or 0)
        if max_profit <= 0 or max_loss <= 0:
            # No defined-risk boundary set â€” the two-outcome model is the best
            # available reading (matches the pre-existing expected_value).
            return round(max_profit * pop - max_loss * (1.0 - pop), 4)

        if strategy == "bull_put":
            p_profit = self.roi_calc._approx_pop_otm(stock_price, candidate["short_strike"], dte, "put", iv) / 100
            p_loss = 1 - self.roi_calc._approx_pop_otm(stock_price, candidate["long_strike"], dte, "put", iv) / 100
        elif strategy == "bear_call":
            p_profit = self.roi_calc._approx_pop_otm(stock_price, candidate["short_strike"], dte, "call", iv) / 100
            p_loss = 1 - self.roi_calc._approx_pop_otm(stock_price, candidate["long_strike"], dte, "call", iv) / 100
        elif strategy in ("iron_condor", "earnings_iron_condor"):
            p_profit = pop
            p_loss = (
                1 - self.roi_calc._approx_pop_otm(stock_price, candidate["put_long"], dte, "put", iv) / 100
                + 1 - self.roi_calc._approx_pop_otm(stock_price, candidate["call_long"], dte, "call", iv) / 100
            )
        elif strategy == "csp":
            breakeven = (candidate.get("strike", 0) or 0) - (candidate.get("premium", 0) or 0)
            p_profit = pop
            p_loss = 1 - self.roi_calc._approx_pop_otm(stock_price, breakeven, dte, "put", iv) / 100
        else:
            p_profit = pop
            p_loss = max(0.0, 1.0 - pop)

        p_profit = max(0.0, min(1.0, p_profit))
        p_loss = max(0.0, min(1.0, p_loss))
        p_partial = max(0.0, 1.0 - p_profit - p_loss)
        partial_pnl = (max_profit - max_loss) / 2.0
        return round(
            max_profit * p_profit + partial_pnl * p_partial - max_loss * p_loss, 4
        )

    def _score_csp(
        self, symbol, stock_price, put, dte, regime, tech, flow, nvrp, risk, max_cap
    ) -> Optional[Dict]:
        """Score a Cash-Secured Put opportunity."""
        strike = put.get("strike", 0)
        # A sell order can only be valued at the available bid. Last trade can
        # be stale and is not an executable quote.
        premium = put.get("bid", 0)
        if premium <= 0 or strike <= 0 or strike >= stock_price:
            return None
        if premium < MIN_CSP_CREDIT:
            return None
        delta = put.get("delta")
        if delta is not None and abs(float(delta or 0)) > MAX_CSP_DELTA:
            return None

        # Liquidity check
        if not self._has_minimum_open_interest(put, MIN_SINGLE_LEG_OI):
            return None

        roi = self.roi_calc.csp_roi(strike, premium, dte, stock_price, nvrp.get("iv", 0.20))
        capital_needed = strike * 100

        if capital_needed > max_cap:
            return None
        if float(roi.get("annualized_return_pct", 0) or 0) < MIN_CSP_ANNUALIZED_RETURN_PCT:
            return None

        # Score
        market_ctx = self._strategy_market_context(nvrp, tech)
        opt_ctx = {
            "iv": nvrp.get("iv", 0.20), "dte": dte, "volume": put.get("volume", 0),
            "open_interest": put.get("open_interest", 0), "bid": put.get("bid", 0),
            "ask": put.get("ask", 0), "credit": premium, "max_profit": premium * 100,
            "max_loss": capital_needed - premium * 100,
            "theta": self._theta_per_day([{**put, "action": "SELL"}]),
        }
        # A qualifying fear put already pays for its counter-trend risk with a
        # doubled strike buffer (high_winrate); docking the downtrend again in
        # the technical score pushed exactly the 1-SD strikes under the floor
        # while nearer strikes cleared it and then failed the buffer.
        hv_20 = float(nvrp.get("hv_20") or 0)
        if fear_put_ok("csp", tech.get("trend", nvrp.get("trend")), nvrp.get("iv_rank"),
                       float(nvrp.get("iv", 0) or 0) / hv_20 if hv_20 > 0 else None):
            tech = {**tech, "trend": "neutral"}
            market_ctx = {**market_ctx, "trend": "neutral"}
        score = self.scorer.score_strategy(StrategyType.CASH_SECURED_PUT, market_ctx, opt_ctx, tech, flow)

        if not self._passes_quality_gate(score, roi, "csp", nvrp):
            return None

        return {
            "type": "csp",
            "symbol": symbol,
            "stock_price": stock_price,
            "strike": strike,
            "expiry": put.get("expiry", ""),
            "dte": dte,
            "premium": premium,
            "capital_required": capital_needed,
            "roi": roi,
            "score": score,
            "nvrp": nvrp,
            "option_data": put,
            "legs": [{**put, "action": "SELL"}],
        }

    def _score_cc(
        self, symbol, stock_price, call, dte, regime, tech, flow, nvrp, risk, max_cap
    ) -> Optional[Dict]:
        """Score a Covered Call opportunity."""
        strike = call.get("strike", 0)
        premium = call.get("bid", 0)
        if premium <= 0 or strike <= stock_price:
            return None

        if not self._has_minimum_open_interest(call, MIN_SINGLE_LEG_OI):
            return None

        roi = self.roi_calc.covered_call_roi(strike, premium, dte, stock_price, iv=nvrp.get("iv", 0.20))
        # The call is written against shares already owned (the caller only
        # scores CCs when shares_owned >= 100, and the Bridge re-checks
        # ownership), so it ties up no NEW capital. Gating it on the shares'
        # market value blocked the wheel's second leg -- calls against shares
        # assigned from a CSP -- whenever that value exceeded the allocation.
        capital_needed = 0.0

        market_ctx = self._strategy_market_context(nvrp, tech)
        opt_ctx = {
            "iv": nvrp.get("iv", 0.20), "dte": dte, "volume": call.get("volume", 0),
            "open_interest": call.get("open_interest", 0), "bid": call.get("bid", 0),
            "ask": call.get("ask", 0), "credit": premium, "max_profit": (strike - stock_price + premium) * 100,
            "max_loss": (stock_price - premium) * 100,
            "theta": self._theta_per_day([{**call, "action": "SELL"}]),
        }
        score = self.scorer.score_strategy(StrategyType.COVERED_CALL, market_ctx, opt_ctx, tech, flow)

        if not self._passes_quality_gate(score, roi, "cc", nvrp):
            return None

        return {
            "type": "cc",
            "symbol": symbol,
            "stock_price": stock_price,
            "strike": strike,
            "expiry": call.get("expiry", ""),
            "dte": dte,
            "premium": premium,
            "capital_required": capital_needed,
            "roi": roi,
            "score": score,
            "nvrp": nvrp,
            "option_data": call,
            "legs": [{**call, "action": "SELL"}],
        }

    def _score_bull_put(
        self, symbol, stock_price, short_put, long_put, dte, regime, tech, flow,
        nvrp, risk, max_cap
    ) -> Optional[Dict]:
        """Score a Bull Put Credit Spread."""
        short_strike = short_put.get("strike", 0)
        long_strike = long_put.get("strike", 0)
        credit = self._executable_credit(short_put, long_put)

        if short_strike <= long_strike or short_strike >= stock_price:
            return None

        if credit is None or credit <= 0:
            return None

        # A credit smaller than the round-trip spread costs is negative EV
        # after commissions no matter how high its win rate looks.
        if credit < MIN_SPREAD_CREDIT:
            return None

        # The short leg is the executed side â€” it must be liquid.
        width = short_strike - long_strike
        if not self._passes_credit_spread_execution_gate(short_put, long_put, credit, width):
            return None
        capital_needed = (width - credit) * 100

        if capital_needed > max_cap or capital_needed <= 0:
            return None

        roi = self.roi_calc.credit_spread_roi(short_strike, long_strike, credit, dte, stock_price, "put", nvrp.get("iv", 0.20))

        market_ctx = self._strategy_market_context(nvrp, tech)
        opt_ctx = {
            "iv": nvrp.get("iv", 0.20), "dte": dte,
            "volume": short_put.get("volume", 0), "open_interest": short_put.get("open_interest", 0),
            "bid": short_put.get("bid", 0), "ask": short_put.get("ask", 0),
            "credit": credit, "max_profit": credit * 100, "max_loss": (width - credit) * 100,
            "theta": self._theta_per_day([{**short_put, "action": "SELL"}, {**long_put, "action": "BUY"}]),
        }
        score = self.scorer.score_strategy(StrategyType.BULL_PUT_CREDIT, market_ctx, opt_ctx, tech, flow)

        if not self._passes_quality_gate(score, roi, "bull_put", nvrp):
            return None

        return {
            "type": "bull_put",
            "symbol": symbol,
            "stock_price": stock_price,
            "short_strike": short_strike,
            "long_strike": long_strike,
            "expiry": short_put.get("expiry", ""),
            "dte": dte,
            "credit": credit,
            "width": width,
            "capital_required": capital_needed,
            "roi": roi,
            "score": score,
            "nvrp": nvrp,
            "legs": [{**short_put, "action": "SELL"}, {**long_put, "action": "BUY"}],
        }

    def _score_bear_call(
        self, symbol, stock_price, short_call, long_call, dte, regime, tech, flow,
        nvrp, risk, max_cap
    ) -> Optional[Dict]:
        """Score a Bear Call Credit Spread."""
        short_strike = short_call.get("strike", 0)
        long_strike = long_call.get("strike", 0)
        credit = self._executable_credit(short_call, long_call)

        if short_strike >= long_strike or short_strike <= stock_price:
            return None

        if credit is None or credit <= 0:
            return None

        # Round-trip cost floor: tiny credits are negative EV after commissions.
        if credit < MIN_SPREAD_CREDIT:
            return None

        # The short leg is the executed side â€” it must be liquid.
        width = long_strike - short_strike
        if not self._passes_credit_spread_execution_gate(short_call, long_call, credit, width):
            return None
        capital_needed = (width - credit) * 100

        if capital_needed > max_cap or capital_needed <= 0:
            return None

        roi = self.roi_calc.credit_spread_roi(short_strike, long_strike, credit, dte, stock_price, "call", nvrp.get("iv", 0.20))

        market_ctx = self._strategy_market_context(nvrp, tech)
        opt_ctx = {
            "iv": nvrp.get("iv", 0.20), "dte": dte,
            "volume": short_call.get("volume", 0), "open_interest": short_call.get("open_interest", 0),
            "bid": short_call.get("bid", 0), "ask": short_call.get("ask", 0),
            "credit": credit, "max_profit": credit * 100, "max_loss": (width - credit) * 100,
            "theta": self._theta_per_day([{**short_call, "action": "SELL"}, {**long_call, "action": "BUY"}]),
        }
        score = self.scorer.score_strategy(StrategyType.BEAR_CALL_CREDIT, market_ctx, opt_ctx, tech, flow)

        if not self._passes_quality_gate(score, roi, "bear_call", nvrp):
            return None

        return {
            "type": "bear_call",
            "symbol": symbol,
            "stock_price": stock_price,
            "short_strike": short_strike,
            "long_strike": long_strike,
            "expiry": short_call.get("expiry", ""),
            "dte": dte,
            "credit": credit,
            "width": width,
            "capital_required": capital_needed,
            "roi": roi,
            "score": score,
            "nvrp": nvrp,
            "legs": [{**short_call, "action": "SELL"}, {**long_call, "action": "BUY"}],
        }

    def _score_iron_condor(
        self, symbol, stock_price, puts, calls, dte, regime, tech, flow,
        nvrp, risk, max_cap, expected_move: Optional[float] = None,
        candidate_type: str = "iron_condor",
        min_credit_to_width: float = MIN_IRON_CONDOR_CREDIT_TO_WIDTH,
    ) -> Optional[Dict]:
        """Score an Iron Condor: both shorts at/outside the expected move,
        each long wing one strike further out (the narrowest defined risk).

        The standard condor uses the 1-SD IV expected move; the earnings play
        passes the market's implied earnings move instead. The shorts used to
        be the strikes adjacent to ATM -- the expected move was computed and
        then never used -- so every condor failed the 1-SD high-win-rate gate.
        """
        if len(puts) < 2 or len(calls) < 2:
            return None

        if expected_move is None:
            em = self.analytics.expected_move(stock_price, nvrp.get("iv", 0.20), dte)
            expected_move = em.get("expected_move_1sd", stock_price * 0.05)
        if not expected_move or expected_move <= 0:
            return None

        put_short = max([p for p in puts if p.get("strike", 0) <= stock_price - expected_move],
                        key=lambda x: x.get("strike", 0), default=None)
        put_long = max([p for p in puts if p.get("strike", 0) < (put_short.get("strike", 0) if put_short else 0)],
                       key=lambda x: x.get("strike", 0), default=None)
        call_short = min([c for c in calls if c.get("strike", 0) >= stock_price + expected_move],
                         key=lambda x: x.get("strike", 0), default=None)
        call_long = min([c for c in calls if c.get("strike", 0) > (call_short.get("strike", 0) if call_short else 999999)],
                        key=lambda x: x.get("strike", 0), default=None)

        if not all([put_short, put_long, call_short, call_long]):
            return None

        # Both executed short wings must be liquid.
        if not self._has_minimum_open_interest(put_short, MIN_SINGLE_LEG_OI):
            return None
        if not self._has_minimum_open_interest(call_short, MIN_SINGLE_LEG_OI):
            return None

        # Calculate credit
        put_credit = self._executable_credit(put_short, put_long)
        call_credit = self._executable_credit(call_short, call_long)
        if put_credit is None or call_credit is None:
            return None
        total_credit = put_credit + call_credit

        if total_credit <= 0:
            return None

        put_width = put_short.get("strike", 0) - put_long.get("strike", 0)
        call_width = call_long.get("strike", 0) - call_short.get("strike", 0)
        wing_width = max(put_width, call_width)

        # Thin-credit condors are low-probability lottery tickets: the credit
        # must represent a real share of the defined risk.
        if wing_width <= 0 or total_credit / wing_width < min_credit_to_width:
            return None

        max_loss = (wing_width - total_credit) * 100
        capital_needed = max_loss

        if capital_needed > max_cap or capital_needed <= 0:
            return None

        roi = self.roi_calc.iron_condor_roi(
            put_short.get("strike", 0), put_long.get("strike", 0),
            call_short.get("strike", 0), call_long.get("strike", 0),
            total_credit, dte, stock_price, nvrp.get("iv", 0.20)
        )

        market_ctx = self._strategy_market_context(nvrp, tech)
        opt_ctx = {
            "iv": nvrp.get("iv", 0.20), "dte": dte,
            "volume": put_short.get("volume", 0), "open_interest": put_short.get("open_interest", 0),
            "bid": put_short.get("bid", 0), "ask": put_short.get("ask", 0),
            "credit": total_credit, "max_profit": total_credit * 100, "max_loss": max_loss,
            "theta": self._theta_per_day([
                {**put_short, "action": "SELL"}, {**put_long, "action": "BUY"},
                {**call_short, "action": "SELL"}, {**call_long, "action": "BUY"},
            ]),
        }
        score = self.scorer.score_strategy(StrategyType.IRON_CONDOR, market_ctx, opt_ctx, tech, flow)

        if not self._passes_quality_gate(score, roi, "iron_condor", nvrp):
            return None

        return {
            "type": candidate_type,
            "symbol": symbol,
            "stock_price": stock_price,
            "put_short": put_short.get("strike", 0),
            "put_long": put_long.get("strike", 0),
            "call_short": call_short.get("strike", 0),
            "call_long": call_long.get("strike", 0),
            "expiry": put_short.get("expiry", ""),
            "dte": dte,
            "credit": total_credit,
            "wing_width": wing_width,
            "capital_required": capital_needed,
            "roi": roi,
            "score": score,
            "nvrp": nvrp,
            "legs": [
                {**put_long, "action": "BUY"}, {**put_short, "action": "SELL"},
                {**call_short, "action": "SELL"}, {**call_long, "action": "BUY"},
            ],
        }

    def _score_call_debit(
        self, symbol, stock_price, long_call, short_call, dte, regime, tech, flow,
        nvrp, risk, max_cap
    ) -> Optional[Dict]:
        """Score a Call Debit Spread (Bull Call Spread)."""
        long_strike = long_call.get("strike", 0)
        short_strike = short_call.get("strike", 0)

        if long_strike >= short_strike or long_strike < stock_price * 0.97:
            return None

        # The short leg is the executed side â€” it must be liquid.
        if not self._has_liquidity(short_call):
            return None

        long_prem = long_call.get("ask", 0)
        short_prem = short_call.get("bid", 0)
        debit = long_prem - short_prem

        if debit <= 0:
            return None

        width = short_strike - long_strike
        max_profit = (width - debit) * 100
        capital_needed = debit * 100

        if capital_needed > max_cap:
            return None

        rr = max_profit / (capital_needed) if capital_needed > 0 else 0

        market_ctx = self._strategy_market_context(nvrp, tech)
        opt_ctx = {
            "iv": nvrp.get("iv", 0.20), "dte": dte,
            "volume": long_call.get("volume", 0), "open_interest": long_call.get("open_interest", 0),
            "bid": long_call.get("bid", 0), "ask": long_call.get("ask", 0),
            "credit": 0, "max_profit": max_profit, "max_loss": capital_needed,
        }
        score = self.scorer.score_strategy(StrategyType.CALL_DEBIT_SPREAD, market_ctx, opt_ctx, tech, flow)

        roi = {
            "max_profit": max_profit, "max_loss": capital_needed,
            "probability_of_profit": self.roi_calc._approx_pop_otm(stock_price, long_strike, dte, "call", nvrp.get("iv", 0.20)),
        }
        if not self._passes_quality_gate(score, roi, "call_debit", nvrp):
            return None

        return {
            "type": "call_debit",
            "symbol": symbol,
            "stock_price": stock_price,
            "long_strike": long_strike,
            "short_strike": short_strike,
            "expiry": long_call.get("expiry", ""),
            "dte": dte,
            "debit": debit,
            "width": width,
            "capital_required": capital_needed,
            "max_profit": max_profit,
            "risk_reward": rr,
            "score": score,
            "roi": roi,
            "nvrp": nvrp,
            "legs": [{**long_call, "action": "BUY"}, {**short_call, "action": "SELL"}],
        }

    def _score_put_debit(
        self, symbol, stock_price, long_put, short_put, dte, regime, tech, flow,
        nvrp, risk, max_cap
    ) -> Optional[Dict]:
        """Score a Put Debit Spread (Bear Put Spread)."""
        long_strike = long_put.get("strike", 0)
        short_strike = short_put.get("strike", 0)

        if long_strike <= short_strike or long_strike > stock_price * 1.03:
            return None

        # The short leg is the executed side â€” it must be liquid.
        if not self._has_liquidity(short_put):
            return None

        long_prem = long_put.get("ask", 0)
        short_prem = short_put.get("bid", 0)
        debit = long_prem - short_prem

        if debit <= 0:
            return None

        width = long_strike - short_strike
        max_profit = (width - debit) * 100
        capital_needed = debit * 100

        if capital_needed > max_cap:
            return None

        rr = max_profit / (capital_needed) if capital_needed > 0 else 0

        market_ctx = self._strategy_market_context(nvrp, tech)
        opt_ctx = {
            "iv": nvrp.get("iv", 0.20), "dte": dte,
            "volume": long_put.get("volume", 0), "open_interest": long_put.get("open_interest", 0),
            "bid": long_put.get("bid", 0), "ask": long_put.get("ask", 0),
            "credit": 0, "max_profit": max_profit, "max_loss": capital_needed,
        }
        score = self.scorer.score_strategy(StrategyType.PUT_DEBIT_SPREAD, market_ctx, opt_ctx, tech, flow)

        roi = {
            "max_profit": max_profit, "max_loss": capital_needed,
            "probability_of_profit": self.roi_calc._approx_pop_otm(stock_price, long_strike, dte, "put", nvrp.get("iv", 0.20)),
        }
        if not self._passes_quality_gate(score, roi, "put_debit", nvrp):
            return None

        return {
            "type": "put_debit",
            "symbol": symbol,
            "stock_price": stock_price,
            "long_strike": long_strike,
            "short_strike": short_strike,
            "expiry": long_put.get("expiry", ""),
            "dte": dte,
            "debit": debit,
            "width": width,
            "capital_required": capital_needed,
            "max_profit": max_profit,
            "risk_reward": rr,
            "score": score,
            "roi": roi,
            "nvrp": nvrp,
            "legs": [{**long_put, "action": "BUY"}, {**short_put, "action": "SELL"}],
        }

    def _detect_market_regime(self, market_data: Dict, volatility_data: Dict) -> MarketRegime:
        """Detect current market regime from data."""
        vix = market_data.get("vix", 20)
        trend = market_data.get("trend", "neutral")

        if vix > 30:
            return MarketRegime.HIGH_VOL
        elif vix < 15:
            return MarketRegime.LOW_VOL
        elif trend == "bullish":
            return MarketRegime.BULLISH
        elif trend == "bearish":
            return MarketRegime.BEARISH
        return MarketRegime.NEUTRAL

    def _calculate_risk_per_trade(self, account: AccountInfo) -> float:
        """Calculate max risk per trade based on tolerance."""
        max_risk_pct = MAX_RISK_PCT.get(account.risk_tolerance, 0.02)
        # RiskManager enforces its own hard ceiling (2% of equity by default)
        # regardless of the tolerance profile.
        return min(
            account.total_equity * max_risk_pct,
            account.total_equity * self.risk_manager.max_position_risk_pct / 100,
        )

    def _analyze_portfolio_greeks(self, positions: List[Dict]) -> Dict[str, float]:
        """Analyze current portfolio Greeks."""
        net_delta = sum(p.get("delta", 0) for p in positions)
        net_vega = sum(p.get("vega", 0) for p in positions)
        net_theta = sum(p.get("theta", 0) for p in positions)
        net_gamma = sum(p.get("gamma", 0) for p in positions)

        total_risk = sum(abs(p.get("max_loss", 0)) for p in positions)
        portfolio_heat = total_risk / max(sum(p.get("capital", 1) for p in positions), 1)

        return {
            "net_delta": net_delta,
            "net_vega": net_vega,
            "net_theta": net_theta,
            "net_gamma": net_gamma,
            "portfolio_heat": portfolio_heat,
        }

    def _select_recommendations(
        self,
        ranked: List[Dict],
        account: AccountInfo,
        portfolio_greeks: Dict,
        risk_per_trade: float,
        diversify_underlyings: bool = True,
    ) -> List[Dict]:
        """Select top recommendations respecting portfolio limits."""
        selected = []
        remaining_capital = account.buying_power
        remaining_risk = risk_per_trade * (account.max_positions - len(account.current_positions))
        current_delta = portfolio_greeks.get("net_delta", 0)
        current_vega = portfolio_greeks.get("net_vega", 0)
        selected_symbols = set()
        selected_sector_counts: Dict[str, int] = {}

        for cand in ranked:
            if len(selected) >= account.max_positions:
                break

            # The market-wide scanner is a stock-selection tool first. A
            # focused stock review can opt out, but each alternative still
            # passes the identical capital, score, liquidity, and Greeks
            # requirements below.
            if diversify_underlyings and cand.get("symbol", "").upper() in selected_symbols:
                continue  # a better structure on this symbol was already chosen

            # Correlation cap: never concentrate more than
            # MAX_CORRELATED_POSITIONS in one sector bucket. Unknown symbols
            # are their own singleton bucket, so the cap never assumes a
            # correlation it cannot source.
            symbol_upper = cand.get("symbol", "").upper()
            sector = SYMBOL_SECTOR.get(symbol_upper, symbol_upper)
            if selected_sector_counts.get(sector, 0) >= MAX_CORRELATED_POSITIONS:
                _reject(cand.get("type"), "selection: sector cap", cand)
                continue

            capital_needed = cand.get("capital_required", 0)
            if capital_needed > remaining_capital:
                _reject(cand.get("type"), "selection: exceeds buying power", cand)
                continue

            # The risk budget binds the maximum amount this position can LOSE,
            # not its capital outlay (which is reserved by buying power above).
            # Cash-secured structures are the exception: their "max loss" is
            # the full backing (assignment of shares the trade is willing to
            # own), so they are bounded by MAX_CASH_SECURED_ALLOCATION_PCT at
            # scoring time and by buying power above instead.
            max_loss = (
                cand.get("max_loss")
                or cand.get("roi", {}).get("max_loss")
                or capital_needed
            )
            if cand.get("type") not in CASH_SECURED_TYPES and max_loss > risk_per_trade:
                _reject(cand.get("type"), "selection: max loss above per-trade risk", cand,
                        detail=f"max_loss={max_loss:.0f} risk_per_trade={risk_per_trade:.0f}")
                continue

            # Check Greeks limits on the NET position: sold legs contribute
            # -greek, bought legs +greek (x100 per contract). Counting only the
            # sold legs scored a 25/10-delta put spread as 25 delta instead of
            # its true ~15, ignoring the hedge the spread exists for. A
            # candidate that carries explicit impacts keeps those values.
            est_delta = cand.get("delta_impact")
            est_vega = cand.get("vega_impact")
            if est_delta is None:
                est_delta = self._net_leg_greek(cand.get("legs", []), "delta")
            if est_vega is None:
                est_vega = self._net_leg_greek(cand.get("legs", []), "vega")
            if abs(current_delta + est_delta) > MAX_PORTFOLIO_DELTA:
                _reject(cand.get("type"), "selection: portfolio delta limit", cand)
                continue
            if abs(current_vega + est_vega) > MAX_PORTFOLIO_VEGA:
                _reject(cand.get("type"), "selection: portfolio vega limit", cand)
                continue

            selected.append(cand)
            selected_symbols.add(cand.get("symbol", "").upper())
            selected_sector_counts[sector] = selected_sector_counts.get(sector, 0) + 1
            remaining_capital -= capital_needed
            remaining_risk -= max_loss
            current_delta += est_delta
            current_vega += est_vega

        return selected

    def _build_recommendation(
        self,
        candidate: Dict,
        regime: MarketRegime,
        market_data: Dict,
        volatility_data: Dict,
        risk_per_trade: Optional[float] = None,
    ) -> Optional[TradeRecommendation]:
        """Convert a scored candidate into a full TradeRecommendation."""
        rec_id = f"TF-{uuid.uuid4().hex[:8].upper()}"
        score_data = candidate.get("score", {})
        roi_data = candidate.get("roi", {})

        strategy_map = {
            "csp": StrategyType.CASH_SECURED_PUT,
            "cc": StrategyType.COVERED_CALL,
            "bull_put": StrategyType.BULL_PUT_CREDIT,
            "bear_call": StrategyType.BEAR_CALL_CREDIT,
            "iron_condor": StrategyType.IRON_CONDOR,
            "earnings_iron_condor": StrategyType.EARNINGS_IRON_CONDOR,
            "call_debit": StrategyType.CALL_DEBIT_SPREAD,
            "put_debit": StrategyType.PUT_DEBIT_SPREAD,
        }

        strategy_type = strategy_map.get(candidate.get("type"), StrategyType.CASH_SECURED_PUT)
        symbol = candidate.get("symbol", "")

        # Build legs
        legs = []
        raw_legs = candidate.get("legs", [])
        for raw in raw_legs:
            contract = OptionContract(
                symbol=raw.get("symbol", symbol),
                strike=raw.get("strike", 0),
                expiry=raw.get("expiry", ""),
                option_type=raw.get("option_type", "PUT"),
                bid=raw.get("bid", 0),
                ask=raw.get("ask", 0),
                mid=(raw.get("bid", 0) + raw.get("ask", 0)) / 2,
                last=raw.get("last", 0),
                volume=raw.get("volume", 0),
                open_interest=raw.get("open_interest", 0),
                iv=raw.get("iv", 0),
                delta=raw.get("delta", 0),
                dte=raw.get("dte", candidate.get("dte", 30)),
                sec_type=raw.get("sec_type") or "OPT",
                trading_class=raw.get("trading_class"),
                multiplier=int(raw.get("multiplier") or 100),
            )
            action = "SELL" if raw.get("action") == "SELL" else "BUY"
            role = raw.get("role", "")
            legs.append(StrategyLeg(contract=contract, action=action, quantity=1, role=role))

        # Build entry/exit rules
        entry_rules = self._generate_entry_rules(strategy_type, candidate)
        exit_rules = self._generate_exit_rules(strategy_type, candidate)

        # Theoretical edge: market value vs our own Black-Scholes model value
        # (Market Chameleon pattern). Fail-closed to 0 when unpriced.
        edge_read = estimate_structure_value(
            legs=[
                {
                    "action": "SELL" if leg.action == "SELL" else "BUY",
                    "option_type": (leg.contract.option_type or "put").lower(),
                    "strike": leg.contract.strike,
                    "dte": leg.contract.dte or candidate.get("dte", 30),
                    "iv": leg.contract.iv,
                    "mid": leg.contract.mid,
                }
                for leg in legs
                if leg.contract.strike and leg.contract.dte
            ],
            stock_price=candidate.get("stock_price"),
        )
        theoretical_edge_pct = (edge_read or {}).get("theoretical_edge_pct", 0.0) or 0.0
        model_value = (edge_read or {}).get("model_net", 0.0) or 0.0

        # 1-SD expected move over the trade horizon from ATM IV (sqrt-dte scaling).
        stock_px = candidate.get("stock_price") or 0
        ivs = [leg.contract.iv for leg in legs if leg.contract.iv]
        em_dte = candidate.get("dte", 30)
        atm_iv = (sum(ivs) / len(ivs)) if ivs else 0.0
        expected_move_pct = round((atm_iv * math.sqrt(em_dte / 365.0) * 100), 2) if stock_px and atm_iv else 0.0

        # ROI calculations
        capital_required = candidate.get("capital_required", 0)
        max_profit = candidate.get("max_profit", roi_data.get("max_profit", 0))
        max_loss = candidate.get("max_loss", roi_data.get("max_loss", 0))
        annualized = roi_data.get("annualized_return_pct", 0)
        # Size contracts to the per-trade risk budget instead of always 1:
        # a $500 risk budget on an $84-max-loss IWM spread should carry 5
        # contracts, not 1 (the old hardcoded quantity=1 left 85% of the risk
        # budget unused and made every "income" trade $16-$40). Cap at the
        # Bridge's 10-lot order limit.
        quantity = 1
        max_loss_per_contract = float(max_loss or 0)
        if risk_per_trade and max_loss_per_contract > 0:
            quantity = max(1, min(10, int(float(risk_per_trade) // max_loss_per_contract)))
        expected_value = self._structure_expected_value(candidate, roi_data)
        # Option Alpha's Alpha: expected value per dollar of defined risk.
        alpha = round(expected_value / max_loss, 4) if max_loss and max_loss > 0 else 0.0

        return TradeRecommendation(
            recommendation_id=rec_id,
            strategy_type=strategy_type,
            symbol=symbol,
            underlying_price=candidate.get("stock_price", 0),
            legs=legs,
            quantity=quantity,
            # Single-leg sales (CSP/CC) carry their credit as "premium".
            net_credit=candidate.get("credit", candidate.get("premium", 0)),
            net_debit=candidate.get("debit", 0),
            max_profit=max_profit,
            max_loss=max_loss,
            breakeven=roi_data.get("breakeven", 0),
            risk_reward_ratio=roi_data.get("return_on_risk_pct", 0),
            probability_of_profit=roi_data.get("probability_of_profit", 0),
            expected_value=expected_value,
            alpha=alpha,
            theoretical_edge_pct=theoretical_edge_pct,
            model_value=model_value,
            expected_move_pct=expected_move_pct,
            kelly_fraction=self._calculate_kelly(candidate, roi_data),
            capital_required=capital_required,
            capital_at_risk=max_loss,
            return_on_capital_pct=roi_data.get("premium_yield_pct", 0),
            annualized_return_pct=annualized,
            composite_score=score_data.get("composite_score", 0),
            confidence_score=score_data.get("edge_score", 0),
            # volatility_data is keyed by symbol; reading "iv_rank" off it
            # always fell back to 50, so every journaled options trade carried
            # a fake rank into the learning loop's IV-bucket feature.
            iv_rank=(candidate.get("nvrp") or {}).get(
                "iv_rank", (volatility_data.get(symbol) or {}).get("iv_rank")),
            vix=market_data.get("vix", 0),
            market_regime=regime,
            reasoning=self._generate_reasoning(candidate, score_data, roi_data),
            risk_warning=self._generate_risk_warning(candidate),
            entry_rules=entry_rules,
            exit_rules=exit_rules,
            data_sources=["IBKR", "yfinance", "CBOE"],
            layers_passed=candidate.get("layers_passed", ["scoring", "selection"]),
        )

    @staticmethod
    def _calculate_kelly(candidate: Dict, roi_data: Dict) -> float:
        """True half-Kelly fraction from POP and the win/loss payoff ratio.

        f = (p*b - q) / b, halved for conservatism, clamped to [0, 0.5].
        A structure whose max loss dwarfs its max profit legitimately sizes to
        zero â€” the win rate alone was never a valid position-size input.
        """
        prob_win = float(roi_data.get("probability_of_profit", 0) or 0) / 100.0
        max_profit = roi_data.get("max_profit")
        if max_profit is None:
            max_profit = (candidate.get("credit") or candidate.get("premium") or 0) * 100
        max_loss = float(roi_data.get("max_loss", 0) or 0)
        if max_loss <= 0:
            max_loss = max(float(candidate.get("capital_required", 0) or 0), 1e-6)
        win_loss_ratio = float(max_profit or 0) / max_loss
        try:
            return round(max(0.0, min(calculate_kelly(prob_win, win_loss_ratio), 0.5)), 4)
        except (ValueError, ZeroDivisionError):
            return 0.0

    def _generate_entry_rules(self, strategy_type: StrategyType, candidate: Dict) -> Dict:
        """Generate specific entry rules for the trade."""
        dte = candidate.get("dte", 30)
        return {
            "preferred_dte": f"{dte} DTE",
            "entry_time": "First 30 min after market open" if dte <= 7 else "Anytime",
            "limit_order": True,
            "fill_target": "Mid-price or better",
            "max_slippage": "5% of credit/debit",
        }

    def _generate_exit_rules(self, strategy_type: StrategyType, candidate: Dict) -> Dict:
        """Specific exit rules - TastyTrade-style mechanical management.

        The professional playbook: close at 50% of max profit OR at 21 DTE,
        whichever comes first; hard stop at 2-3x the credit received. The
        thresholds are strategy- and regime-aware: iron condors stop per-wing
        at 200-300% of that wing's credit and target 25-50% profit depending
        on how much room the structure keeps; an elevated IV Rank (expensive
        premium) justifies holding toward 75% before the 21-DTE close.
        """
        dte = candidate.get("dte", 30)
        credit = candidate.get("credit", 0) or 0
        iv_rank = float((candidate.get("nvrp") or {}).get("iv_rank", 50) or 50)

        # 50% is the standard profit target; expensive premium (IVR > 60)
        # justifies holding toward 75% of the credit before the DTE close.
        if strategy_type == StrategyType.EARNINGS_IRON_CONDOR:
            target_pct = 50
            profit_target = "Close the session after the print (IV crush) or at 50% of max profit"
            stop_loss = "Close if either wing reaches 2x its credit"
        elif strategy_type == StrategyType.IRON_CONDOR:
            wing_width = float(candidate.get("wing_width", 0) or 0)
            thin = wing_width > 0 and (credit / wing_width) < 0.5
            target_pct = 25 if thin else 50
            profit_target = (
                f"Close at {target_pct}% of max profit (${credit * target_pct / 100:.2f} credit collected)"
                if credit > 0 else "N/A"
            )
            stop_loss = "Close the condor if either wing reaches 2-3x its wing credit"
        else:
            target_pct = 75 if iv_rank > 60 else 50
            profit_target = (
                f"Close at {target_pct}% of max profit (${credit * target_pct / 100:.2f} credit collected)"
                if credit > 0 else "N/A"
            )
            stop_loss = "Close at 2-3x credit received" if credit > 0 else "Close at 2x debit paid"

        rules = {
            "profit_target": profit_target,
            "stop_loss": stop_loss,
            "time_exit": f"Close at {max(dte - 21, 1)} DTE remaining" if dte > 21 else f"Close at {max(dte - 7, 1)} DTE",
            "close_rule": "Whichever comes first: profit target, 21 DTE, or hard stop",
            "max_loss_exit": "Close immediately if max loss hit",
            "hold_to_expiry": "Only if <5 DTE, far OTM, and 80%+ of premium captured",
            "roll_rules": "Roll out in time if tested, never roll for a loss",
        }

        if strategy_type == StrategyType.EARNINGS_IRON_CONDOR:
            rules["time_exit"] = "Close the first session after the earnings print"
            rules["close_rule"] = "Whichever comes first: post-earnings session, 50% profit, or 2x-credit stop"
            rules["hold_to_expiry"] = "Never: this is an event trade"
        if strategy_type in [StrategyType.IRON_CONDOR, StrategyType.BULL_PUT_CREDIT, StrategyType.BEAR_CALL_CREDIT]:
            rules["adjustment"] = "If short strike tested, roll up/down the tested side"
        elif strategy_type in [StrategyType.CALL_DEBIT_SPREAD, StrategyType.PUT_DEBIT_SPREAD]:
            rules["trailing_stop"] = "Consider selling at 50-100% profit"
        elif strategy_type == StrategyType.CASH_SECURED_PUT:
            rules["assignment"] = "If assigned, own the shares and sell covered calls against them"

        return rules

    def _generate_reasoning(self, candidate: Dict, score: Dict, roi: Dict) -> str:
        """Generate human-readable reasoning for the recommendation."""
        parts = []
        nvrp = candidate.get("nvrp", {})
        regime = nvrp.get("regime", "neutral")

        if regime in ["strong_sell_vol", "sell_vol"]:
            parts.append("IV exceeds realized volatility (positive NVRP) â†’ edge in selling premium")
        elif regime in ["strong_buy_vol", "buy_vol"]:
            parts.append("Realized volatility exceeds IV (negative NVRP) â†’ edge in buying options")

        if score.get("technical_score", 0) > 70:
            parts.append("Technical indicators align with trade direction")

        if score.get("theta_score", 0) > 70:
            parts.append("Time decay working in our favor")

        if score.get("liquidity_score", 0) > 70:
            parts.append("Strong liquidity ensures clean fills")

        parts.append(f"Composite score: {score.get('composite_score', 0)}/100")
        parts.append(f"Win rate: {score.get('adjusted_win_rate', 0)*100:.1f}%")

        annual = roi.get("annualized_return_pct", 0)
        if annual > 50:
            parts.append(f"Excellent annualized return: {annual:.1f}%")
        parts.extend(candidate.get("learning_notes") or [])

        return " | ".join(parts) if parts else "Standard trade setup"

    def _generate_risk_warning(self, candidate: Dict) -> str:
        """Generate risk warning."""
        warnings = []
        if candidate.get("type") in ("iron_condor", "earnings_iron_condor"):
            warnings.append("Iron condor: max loss is the wider wing minus the credit if the move breaches a short strike")
        if candidate.get("type") == "earnings_iron_condor":
            warnings.append("Earnings event trade: a gap beyond the implied move can reach max loss overnight")
        if candidate.get("dte", 30) < 7:
            warnings.append("Short DTE trade - higher gamma risk")
        if candidate.get("capital_required", 0) > 5000:
            warnings.append("Large capital requirement - ensure adequate margin")
        return " | ".join(warnings) if warnings else "Standard options risk applies"

    def _generate_warnings(
        self,
        account: AccountInfo,
        portfolio_greeks: Dict,
        recommendations: List[TradeRecommendation],
    ) -> List[str]:
        """Generate portfolio-level warnings."""
        warnings = []

        total_deployed = sum(r.capital_required for r in recommendations)
        if total_deployed > account.buying_power * 0.5:
            warnings.append(f"âš  Would deploy {total_deployed:.0f} ({total_deployed/account.buying_power*100:.0f}%) of buying power")

        new_delta = sum(
            leg.contract.delta * 100 * (1 if leg.action == "BUY" else -1)
            for r in recommendations for leg in (r.legs or [])
        )
        if abs(portfolio_greeks.get("net_delta", 0) + new_delta) > MAX_PORTFOLIO_DELTA:
            warnings.append(f"âš  Net delta would approach limit ({MAX_PORTFOLIO_DELTA})")

        if len(account.current_positions) + len(recommendations) > account.max_positions:
            warnings.append(f"âš  Would exceed max positions ({account.max_positions})")

        return warnings
