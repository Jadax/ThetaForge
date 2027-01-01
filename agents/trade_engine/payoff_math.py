"""Expiry payoff math for defined-risk option structures.

Independent reimplementation of the public OptionLab approach (GPL-3.0
upstream, so no code is vendored): build the piecewise-linear expiry P&L
profile, find exact break-evens, and integrate it against the risk-neutral
lognormal terminal distribution analytically (normal CDF, no Monte Carlo).

Used by the mechanical theta sleeve as a probability-of-profit gate and
available to any other caller that has legs + a credit and wants exact
expiry statistics rather than an approximation.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence

SQRT2 = math.sqrt(2.0)
_MULTIPLIER = 100.0


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQRT2))


def _leg_sign(leg: Dict[str, Any]) -> float:
    return 1.0 if str(leg.get("action") or "BUY").upper() == "BUY" else -1.0


def _kind(leg: Dict[str, Any]) -> Optional[str]:
    raw = str(leg.get("option_type") or leg.get("type") or "").strip().lower()
    if raw.startswith("c"):
        return "call"
    if raw.startswith("p"):
        return "put"
    return None


def expiry_pnl(
    legs: Sequence[Dict[str, Any]],
    net_credit: float,
    terminal_price: float,
    multiplier: float = _MULTIPLIER,
) -> Optional[float]:
    """Dollar P&L per combo at expiry for a given underlying price.

    ``net_credit`` is the per-share premium received (positive credit) or paid
    (negative debit). Returns None when a leg has no recognised option type.
    """
    total = 0.0
    for leg in legs:
        kind = _kind(leg)
        if kind is None:
            return None
        strike = float(leg.get("strike") or 0.0)
        intrinsic = max(terminal_price - strike, 0.0) if kind == "call" else max(strike - terminal_price, 0.0)
        total += _leg_sign(leg) * intrinsic
    return (float(net_credit) + total) * multiplier


def payoff_stats(
    legs: Sequence[Dict[str, Any]],
    net_credit: float,
    spot: float,
    iv: float,
    dte: float,
    multiplier: float = _MULTIPLIER,
) -> Optional[Dict[str, Any]]:
    """Exact expiry statistics under a risk-neutral lognormal distribution."""
    spot = float(spot or 0.0)
    iv = float(iv or 0.0)
    dte = max(float(dte or 0.0), 0.0)
    if spot <= 0 or iv <= 0 or not legs:
        return None
    strikes = sorted({
        float(leg.get("strike") or 0.0)
        for leg in legs
        if leg.get("strike") not in (None, 0, 0.0)
    })
    if not strikes:
        return None
    hi = max(max(strikes) * 3.0, spot * 5.0)
    pts = sorted(set([0.0] + strikes + [hi]))

    def pnl(s: float) -> float:
        # At s == 0 pass a tiny positive number so log-integration stays defined.
        return expiry_pnl(legs, net_credit, max(s, 1e-9), multiplier) or 0.0

    # Break-even roots inside each piecewise-linear interval.
    breaks = set(pts)
    for a, b in zip(pts, pts[1:]):
        pa, pb = pnl(a), pnl(b)
        if pa == 0.0:
            breaks.add(a)
        if pb == 0.0:
            breaks.add(b)
        if pa * pb < 0.0 and b > a:
            root = a + (0.0 - pa) * (b - a) / (pb - pa)
            if root > 0:
                breaks.add(root)
    bp = sorted(breaks)

    sigma = iv * math.sqrt(max(dte, 1e-9) / 365.0)
    if sigma <= 0:
        return None

    def z2(x: float) -> float:
        # P(S_T <= x) = N(z2(x)); drift r = 0.
        return (math.log(x / spot) + 0.5 * sigma * sigma) / sigma

    def p_between(lo: float, hi_: float) -> float:
        hi_cdf = _ncdf(z2(hi_)) if hi_ < math.inf else 1.0
        lo_cdf = _ncdf(z2(lo)) if lo > 0 else 0.0
        return hi_cdf - lo_cdf

    def es_between(lo: float, hi_: float) -> float:
        # E[S_T * 1{lo < S_T < hi_}] under risk-neutral GBM (r = 0):
        # E[S_T 1{S_T <= x}] = S0 * N(z2(x) - sigma).
        hi_val = _ncdf(z2(hi_) - sigma) if hi_ < math.inf else 1.0
        lo_val = _ncdf(z2(lo) - sigma) if lo > 0 else 0.0
        return spot * (hi_val - lo_val)

    pop = 0.0
    expected = 0.0
    expected_profit = 0.0
    expected_loss = 0.0
    for lo, hi_ in zip(bp, bp[1:]):
        if hi_ <= lo:
            continue
        p_lo, p_hi = pnl(lo), pnl(hi_)
        a = (p_hi - p_lo) / (hi_ - lo)
        b = p_lo - a * lo
        prob = p_between(lo, hi_)
        es = es_between(lo, hi_)
        ev = a * es + b * prob
        expected += ev
        if p_lo + p_hi > 0:
            pop += prob
            expected_profit += ev
        else:
            expected_loss += ev
    values = [pnl(s) for s in bp]
    breakevens = sorted({round(s, 6) for s in bp if s > 0 and abs(pnl(s)) < 1e-6})
    return {
        "pop_pct": pop * 100.0,
        "expected_pnl": expected,
        "expected_profit": expected_profit,
        "expected_loss": expected_loss,
        "max_profit": max(values),
        "max_loss": min(values),
        "breakevens": breakevens,
    }


def _bs_price(spot: float, strike: float, years: float, iv: float, kind: str) -> float:
    if years <= 0 or iv <= 0:
        return max(spot - strike, 0.0) if kind == "call" else max(strike - spot, 0.0)
    vol = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * years) / vol
    d2 = d1 - vol
    if kind == "call":
        return spot * _ncdf(d1) - strike * _ncdf(d2)
    return strike * _ncdf(-d2) - spot * _ncdf(-d1)


def simulate_exit_stats(
    legs: Sequence[Dict[str, Any]],
    net_credit: float,
    spot: float,
    iv: float,
    dte: float,
    *,
    tp_pct: float = 0.50,
    stop_mult: Optional[float] = 2.0,
    exit_dte_min: int = 21,
    paths: int = 400,
    seed: int = 7,
    half_spread_pct: float = 0.02,
    skew: float = 0.0,
    multiplier: float = _MULTIPLIER,
) -> Optional[Dict[str, Any]]:
    """Monte Carlo pre-expiry outcome stats for a managed spread.

    Simulates risk-neutral GBM paths day by day, marks the structure with
    Black-Scholes each day (paying half-spread on both legs to close), and
    records whether the 50%-profit target, stop, time exit or expiry fires
    first. Deterministic for a fixed seed. Approximate — handy for comparing
    exit rules, not a promise of live fill behaviour.
    """
    import random

    spot, iv, dte = float(spot or 0.0), float(iv or 0.0), max(float(dte or 0.0), 0.0)
    if spot <= 0 or iv <= 0 or dte <= 0 or not legs or paths <= 0:
        return None
    credit = float(net_credit)
    if credit <= 0:
        return None
    n_days = max(int(round(dte)), 1)
    rng = random.Random(seed)
    dt = 1.0 / 365.0
    drift = -0.5 * iv * iv * dt
    vol_step = iv * math.sqrt(dt)
    counts = {"take_profit": 0, "stop": 0, "time_exit": 0, "expiry": 0}
    total_pnl = 0.0
    total_days = 0.0
    for _ in range(paths):
        s = spot
        outcome = None
        pnl_per = 0.0
        for day in range(1, n_days + 1):
            s *= math.exp(drift + vol_step * rng.gauss(0.0, 1.0))
            days_left = n_days - day
            if days_left <= 0:
                intrinsic = expiry_pnl(legs, credit, s, multiplier=1.0) or 0.0
                pnl_per = intrinsic  # already includes net credit per share
                outcome = "expiry"
                break
            years = days_left / 365.0
            close_val = 0.0
            for leg in legs:
                kind = _kind(leg)
                if kind is None:
                    return None
                strike = float(leg.get("strike") or 0.0)
                leg_iv = iv * (1.0 - skew * math.log(strike / s) / max(math.sqrt(years), 0.1)) if skew else iv
                px = _bs_price(s, strike, years, max(leg_iv, 0.03), kind)
                if str(leg.get("action") or "BUY").upper() == "SELL":
                    close_val += px * (1.0 + half_spread_pct)
                else:
                    close_val -= px * (1.0 - half_spread_pct)
            pnl_per = credit - close_val
            if pnl_per >= tp_pct * credit:
                outcome = "take_profit"
                break
            if stop_mult is not None and pnl_per <= -stop_mult * credit:
                outcome = "stop"
                break
            if days_left <= exit_dte_min:
                outcome = "time_exit"
                break
        if outcome is None:
            outcome = "expiry"
        counts[outcome] += 1
        total_pnl += pnl_per * multiplier
        total_days += day
    return {
        "prob_target_pct": 100.0 * counts["take_profit"] / paths,
        "prob_stop_pct": 100.0 * counts["stop"] / paths,
        "prob_time_pct": 100.0 * counts["time_exit"] / paths,
        "prob_expiry_pct": 100.0 * counts["expiry"] / paths,
        "expected_hold_days": total_days / paths,
        "expected_pnl": total_pnl / paths,
    }
