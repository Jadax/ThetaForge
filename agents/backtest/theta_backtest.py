"""Offline backtest for the mechanical theta sleeve on synthetic chains.

The production sleeve sells a 30-45 DTE ~15-delta defined-risk vertical in
the direction of the trend (or an iron condor when neutral), sized to the
risk budget, managed with 50% take-profit, 2x-credit stop and 21-DTE exit.
This module replays that rule on daily underlyings using Black-Scholes
synthetic chains (VIX-based or realized-vol based implied vol), so entry and
exit parameters can be tested over years of history instead of the handful
of live trades. It is an approximation (no real bid/ask, no skew term
structure), meant for comparing rule variants, not for exact P&L.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

SQRT2 = math.sqrt(2.0)


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQRT2))


def bs_price(spot: float, strike: float, years: float, iv: float, kind: str) -> float:
    """Black-Scholes price (r=0) of a European call/put."""
    if spot <= 0 or strike <= 0:
        return 0.0
    if years <= 0 or iv <= 0:
        if kind == "call":
            return max(spot - strike, 0.0)
        return max(strike - spot, 0.0)
    vol = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * years) / vol
    d2 = d1 - vol
    if kind == "call":
        return spot * _ncdf(d1) - strike * _ncdf(d2)
    return strike * _ncdf(-d2) - spot * _ncdf(-d1)


def bs_abs_delta(spot: float, strike: float, years: float, iv: float, kind: str) -> float:
    if years <= 0 or iv <= 0 or spot <= 0 or strike <= 0:
        return 1.0 if spot > strike else 0.0 if kind == "call" else (0.0 if spot > strike else 1.0)
    vol = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * years) / vol
    return abs(_ncdf(d1) if kind == "call" else _ncdf(d1) - 1.0)


def skew_iv(spot: float, strike: float, years: float, atm_iv: float, skew: float = 0.25) -> float:
    """Simple skew: OTM puts richer than ATM, OTM calls cheaper."""
    if years <= 0 or atm_iv <= 0 or spot <= 0 or strike <= 0:
        return atm_iv
    vol = atm_iv * (1.0 - skew * math.log(strike / spot) / max(math.sqrt(years), 0.1))
    return max(vol, 0.03)


def strike_for_delta(
    spot: float, years: float, atm_iv: float, kind: str, target_delta: float, skew: float = 0.25
) -> float:
    lo, hi = spot * 0.2, spot * 2.5
    for _ in range(60):
        mid = (lo + hi) / 2.0
        iv = skew_iv(spot, mid, years, atm_iv, skew)
        above = bs_abs_delta(spot, mid, years, iv, kind) > target_delta
        if kind.lower().startswith("c"):
            if above:
                lo = mid
            else:
                hi = mid
        else:
            if above:
                hi = mid
            else:
                lo = mid
    return (lo + hi) / 2.0


@dataclass
class ThetaConfig:
    dte_target: int = 35
    delta_target: float = 0.15
    width_pct: float = 0.005
    min_credit: float = 0.10
    tp_pct: float = 0.50
    stop_mult: Optional[float] = 2.0
    exit_dte: int = 21
    min_iv_rank: float = 30.0
    require_iv_over_rv: bool = True
    vrp_mult: float = 1.15
    skew: float = 0.25
    half_spread_pct: float = 0.02
    risk_budget: float = 500.0
    max_contracts: int = 10


@dataclass
class Trade:
    symbol: str
    direction: str
    entry_date: Any
    exit_date: Any
    dte_at_entry: float
    credit: float
    width: float
    risk_per: float
    pnl_per: float
    pnl_r: float
    contracts: int
    exit_reason: str
    hold_days: int


@dataclass
class BacktestResult:
    trades: List[Trade] = field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        if not self.trades:
            return {"trades": 0, "win_rate": 0.0, "total_pnl": 0.0, "avg_pnl": 0.0,
                    "avg_r": 0.0, "avg_hold_days": 0.0, "max_drawdown": 0.0, "exits": {}}
        pnls = np.array([t.pnl_per * 100.0 * t.contracts for t in self.trades])
        rs = np.array([t.pnl_r for t in self.trades])
        wins = int((pnls > 0).sum())
        equity = np.cumsum(pnls)
        peak = np.maximum.accumulate(np.concatenate([[0.0], equity]))
        dd = float(np.max(peak[1:] - equity)) if len(equity) else 0.0
        exits: Dict[str, int] = {}
        for t in self.trades:
            exits[t.exit_reason] = exits.get(t.exit_reason, 0) + 1
        return {
            "trades": len(self.trades),
            "win_rate": round(100.0 * wins / len(self.trades), 1),
            "total_pnl": round(float(pnls.sum()), 2),
            "avg_pnl": round(float(pnls.mean()), 2),
            "avg_r": round(float(rs.mean()), 3),
            "avg_hold_days": round(float(np.mean([t.hold_days for t in self.trades])), 1),
            "max_drawdown": round(dd, 2),
            "exits": exits,
        }


def run_theta_backtest(
    close: pd.Series,
    iv: Optional[pd.Series] = None,
    config: Optional[ThetaConfig] = None,
    symbol: str = "SPY",
) -> BacktestResult:
    """Replay the theta sleeve on daily closes (and optional implied-vol series)."""
    cfg = config or ThetaConfig()
    close = close.dropna().astype(float)
    if len(close) < 70:
        return BacktestResult()
    rets = np.log(close / close.shift(1))
    rv = rets.rolling(20).std() * math.sqrt(252.0)
    sma20 = close.rolling(20).mean()
    if iv is not None:
        iv = iv.reindex(close.index).ffill().astype(float) / (100.0 if iv.max() > 3 else 1.0)
        iv_series = iv.where(iv > 0, rv * cfg.vrp_mult)
    else:
        iv_series = rv * cfg.vrp_mult
    iv_series = iv_series.clip(lower=0.03)
    iv_rank = iv_series.rolling(252, min_periods=60).apply(
        lambda a: float((a <= a[-1]).mean() * 100.0), raw=True
    )

    result = BacktestResult()
    pos: Optional[Dict[str, Any]] = None
    dates = list(close.index)
    for i in range(60, len(dates)):
        date = dates[i]
        spot = float(close.iloc[i])
        if pos is not None:
            days_left = (pos["expiry"] - date).days
            years = max(days_left, 0) / 365.0
            atm = float(iv_series.iloc[i])
            if days_left <= 0:
                # Settle at intrinsic (defined-risk spread).
                short_int = max(spot - pos["short_strike"], 0.0) if pos["kind"] == "CALL" else max(pos["short_strike"] - spot, 0.0)
                long_int = max(spot - pos["long_strike"], 0.0) if pos["kind"] == "CALL" else max(pos["long_strike"] - spot, 0.0)
                pnl_per = pos["credit"] - (short_int - long_int)
                result.trades.append(Trade(
                    symbol=symbol, direction=pos["direction"], entry_date=pos["entry_date"],
                    exit_date=date, dte_at_entry=pos["dte_at_entry"], credit=pos["credit"],
                    width=pos["width"], risk_per=pos["risk_per"], pnl_per=pnl_per,
                    pnl_r=pnl_per / pos["risk_per"] if pos["risk_per"] > 0 else 0.0,
                    contracts=pos["contracts"], exit_reason="expiry",
                    hold_days=(date - pos["entry_date"]).days,
                ))
                pos = None
                continue
            iv_short = skew_iv(spot, pos["short_strike"], years, atm, cfg.skew)
            iv_long = skew_iv(spot, pos["long_strike"], years, atm, cfg.skew)
            short_mid = bs_price(spot, pos["short_strike"], years, iv_short, pos["kind"].lower())
            long_mid = bs_price(spot, pos["long_strike"], years, iv_long, pos["kind"].lower())
            debit_close = short_mid * (1.0 + cfg.half_spread_pct) - long_mid * (1.0 - cfg.half_spread_pct)
            pnl_per = pos["credit"] - debit_close
            reason = None
            if pnl_per >= cfg.tp_pct * pos["credit"]:
                pnl_per = cfg.tp_pct * pos["credit"]
                reason = "take_profit"
            elif cfg.stop_mult is not None and pnl_per <= -cfg.stop_mult * pos["credit"]:
                pnl_per = -cfg.stop_mult * pos["credit"]
                reason = "stop"
            elif days_left <= cfg.exit_dte:
                reason = "time_exit"
            if reason:
                result.trades.append(Trade(
                    symbol=symbol, direction=pos["direction"], entry_date=pos["entry_date"],
                    exit_date=date, dte_at_entry=pos["dte_at_entry"], credit=pos["credit"],
                    width=pos["width"], risk_per=pos["risk_per"], pnl_per=pnl_per,
                    pnl_r=pnl_per / pos["risk_per"] if pos["risk_per"] > 0 else 0.0,
                    contracts=pos["contracts"], exit_reason=reason,
                    hold_days=(date - pos["entry_date"]).days,
                ))
                pos = None
            continue

        # Flat: consider an entry.
        if i < 65 or pd.isna(iv_rank.iloc[i]) or pd.isna(rv.iloc[i]) or pd.isna(sma20.iloc[i]):
            continue
        atm = float(iv_series.iloc[i])
        if float(iv_rank.iloc[i]) < cfg.min_iv_rank:
            continue
        if cfg.require_iv_over_rv and atm <= float(rv.iloc[i]):
            continue
        trend_bullish = spot > float(sma20.iloc[i])
        kind = "PUT" if trend_bullish else "CALL"
        direction = "bull_put" if trend_bullish else "bear_call"
        expiry = (date + pd.Timedelta(days=cfg.dte_target)).normalize()
        years = max((expiry - date).days, 1) / 365.0
        short_strike = strike_for_delta(spot, years, atm, kind.lower(), cfg.delta_target, cfg.skew)
        width = max(1.0, round(spot * cfg.width_pct))
        long_strike = short_strike - width if kind == "PUT" else short_strike + width
        if long_strike <= 0:
            continue
        iv_s = skew_iv(spot, short_strike, years, atm, cfg.skew)
        iv_l = skew_iv(spot, long_strike, years, atm, cfg.skew)
        short_mid = bs_price(spot, short_strike, years, iv_s, kind.lower())
        long_mid = bs_price(spot, long_strike, years, iv_l, kind.lower())
        credit = short_mid * (1.0 - cfg.half_spread_pct) - long_mid * (1.0 + cfg.half_spread_pct)
        if credit < cfg.min_credit:
            continue
        risk_per = (width - credit)
        if risk_per <= 0:
            continue
        contracts = max(1, min(cfg.max_contracts, int(cfg.risk_budget // max(risk_per * 100.0, 1.0))))
        pos = {
            "direction": direction, "kind": kind, "entry_date": date, "expiry": expiry,
            "dte_at_entry": (expiry - date).days, "short_strike": short_strike,
            "long_strike": long_strike, "width": width, "credit": float(credit),
            "risk_per": float(risk_per), "contracts": contracts,
        }
    return result


def run_portfolio_backtest(
    histories: Dict[str, pd.Series],
    vix: Optional[pd.Series] = None,
    config: Optional[ThetaConfig] = None,
) -> BacktestResult:
    """Aggregate per-symbol backtests (independent one-position series)."""
    combined = BacktestResult()
    for symbol, close in histories.items():
        res = run_theta_backtest(close, vix, config, symbol=symbol)
        combined.trades.extend(res.trades)
    combined.trades.sort(key=lambda t: t.entry_date)
    return combined
