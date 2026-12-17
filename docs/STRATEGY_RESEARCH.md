# Strategy Research Brief (Dec 2026)

Why this exists: after 52 closed paper trades (Oct 26 – Nov 23) the book was
-2.4% (-$592 on the $25k paper account) while SPY fell -8.65% — not a
catastrophe, but no income and almost no activity for the following weeks. The
engine was relying on its own gates. This brief records what public,
data-backed sources actually say, what our funnel does differently, and what
we changed.

## 1. What the evidence says about premium selling

Sources: tastytrade research (summarised by ThetaLoop, 2026);
ProjectFinance "Short Put Option Payoff Results from 41,600 Trades" (2022);
OptionsPilot SPY backtests (2026); ApexVol credit-spread backtest (2020–2024);
TheOptionsBench real-chain study (2010–2023, 163–164 cycles/strategy);
ThetaDesk SPX 20-year study (2026); `ldt9/PyOptionTrader` (GitHub, MIT).

- **Entry shape**: sell 30–45 DTE, short strike ~16–30 delta (1-SD out of the
  money). ApexVol finds expectancy peaks at 16 delta and is thin everywhere;
  at 30 delta win rate drops into the mid-50s.
- **Management is the edge**:
  - close at **50% of max profit** (OptionsPilot: raises win rate 81.8%,
    Sharpe 0.48 → 0.85 on 10y SPY; ApexVol: -$90 → +$585 per 60 cycles),
  - **stop at 2× credit received** (ProjectFinance: 50% TP + 200% stop beat
    every unmanaged variant; ApexVol: trims max drawdown by a third),
  - **exit at 21 DTE** for undefined-risk structures (ThetaBench: cuts worst
    month by 55–73% for CSP/strangle); for defined-risk spreads the long wing
    already caps the tail, so 21-DTE exit is income smoothing, not required
    edge (ThetaBench, 2026).
- **45 DTE beats 21 DTE** on return, win rate, drawdown and Sharpe
  (OptionsPilot 8-variation SPY study, 2016–2025).
- **Filters**: sell when IV rank/percentile is elevated (tastytrade ≥30 IVR;
  IV > HV). The variance risk premium is the actual source of return.
- **What does NOT work as a side-income engine**: directional stock-picking
  (equity momentum) in a downtrend, and avoiding all premium selling for
  weeks because one aggregate gate is not met.
- **Term structure**: backwardation/inversion is a stress regime — short-vol
  strategies suffer in it (BacktestEverything 2025; Jungle Rock 2026); pausing
  new premium sales into an inverted curve is sound. One open-source strangle
  bot (PyOptionTrader) found VIX optimisation added little over 3 years and
  the simple 45-DTE / 16-delta / 50% TP / 21-DTE / 2× stop rule was already
  profitable.

## 2. What our engine was doing differently

1. **The book was ~70% directional equity** (19 `equity_momentum` + 17
   `etf_rotation` of 52 closed) — the highest-loss sleeves. The learning loop
   has since vetoed both (mean -0.41R / n=16 and -0.34R / n=12), correctly.
   Only 16 trades were options (7 CSP, 3 bear call, 1 bull put, 5 debit).
2. **The options funnel rejects everything**: live ledger of the last
   `/recommend` calls (Dec 16): IWM 392 candidates scored → 0 passed quality
   (`edge below 60` ×210, `composite below 70` ×182); MSFT 8 scored → 5
   passed quality → 4 failed touch probability → 1 failed context. Top
   near-misses were bear calls at composite 74–79 with POP 52–54.
3. **The edge floor (60) is mis-calibrated for sellers**: `_score_edge`
   starts at 50 and only adds IV rank above 50 (`min((ivr-50)*0.3, 15)`), so
   clearing 60 requires IV-over-HV ≥ ~3.3 vol points (or IVR ≥83) — far
   stricter than the research's IVR≥30 / IV>HV rule.
4. **The learning loop is damage control, not optimisation**: with 44
   closed outcomes it can veto a clearly losing sleeve, but bucket-level
   win-rate shrinkage on n=4–16 is noise. It is not a backtest/parameter
   search.

## 3. Changes shipped from this research

- `agents/trade_engine/recommender.py` — **sell-side edge floor 60 → 55**
  (`MIN_EDGE_SCORE_SELL`, for csp / cc / bull_put / bear_call / iron_condor;
  debit stays 60). All structural gates unchanged: composite ≥70, POP ≥55,
  probability-of-touch ≤70, 1-SD expected-move buffer, 21–60 DTE band, leg OI
  ≥100, credit/width ≥0.25, IV>HV + IVR ≥30 + VIX ≤30, trend alignment,
  earnings/macro vetoes, empirical and learned-setup vetoes, and the existing
  manager rules (50% take-profit, 2×-credit stop, 21-DTE gamma exit).
- Research brief + sources recorded here (this file).

## 4. Gaps to close next (in priority order)

1. **Offline validation harness**: run the credit-spread rules on historical
   chains (OptionsDX sample or vendor-free proxies via Black-Scholes + VIX)
   for real parameters (delta band, DTE, credit/width) before trusting live
   P&L. Candidates: `goldspanlabs/optopsy`, `AlexCrescentini/backtest_spx_vanilla_options`.
2. **Always-on theta sleeve**: SPY/QQQ/IWM weekly scheduled defined-risk
   credit spread in the trend direction, independent of the composite score,
   sized ≤1–2% risk, 2–4 concurrent positions — this is the evidence-backed
   income engine; the Brain's discretionary scoring should be an overlay,
   not the gatekeeper.
3. **Broader sample for learning**: require ≥100 closed trades or run the
   journal replay on backtested trades; current n=44 across ~15 setups cannot
   distinguish edge from noise.
4. **Benchmark against the CBOE PUT / BXM indices** — the journal already
   tracks SPY; the honest bar for a premium-selling side income is a
   defined-risk put-writing index minus costs.
