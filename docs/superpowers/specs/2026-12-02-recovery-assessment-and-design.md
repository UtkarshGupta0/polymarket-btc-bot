# Recovery: technical assessment, fix design, and pre-registered research protocol

**Date:** 2026-12-02 · **Status:** accepted for implementation (runtime fixes) / protocol frozen before data inspection
**Authors:** Claude (lead, quant), Codex (independent audit, implementation)

## 1. Current state (verified, not from history)

| Area | Finding | Evidence |
|---|---|---|
| Ops | Bot idle since 2026-04-27 (DNS outage killed the session); May daily summaries show 0 trades. Book capture ran 05-04 → 05-16. | `logs/paper_run_20260426_2332.log` tail; `logs/daily_summary_202605*.json` |
| Paper P&L | 184 paper trades, 65% WR, +$132 were produced by code that is **not** HEAD (HEAD's T-3s sweep voids every paper position, see C1). Paper also assumed instant fill of a maker bid at ask−0.01. The number has no evidential value. | `git show 43f8bf4:bot.py`, `executor.py:101` |
| Docs drift | HANDOVER describes N=3 cancel hysteresis and `PAPER_HOLD_ON_EDGE_LOSS`; neither exists in runtime code. | grep: only `backtester_v2.py:48` |
| Book tape | `ws_client.py:69` keeps `levels[:10]`, but Polymarket sends bids ascending / asks descending, so the **10 worst levels** were stored. 1,269,691 / 1,269,737 events on 2026-05-10 are truncated (apparent spread ≥ 0.80). The 13-day tape cannot provide touch prices. | `zcat data/books/20260510.jsonl.gz` |
| Front 1B | 0 trades because (a) the book tape is truncated, (b) replay fill check needs Goldsky fills that are empty for all 2,883 book windows, (c) runner reads `n_trades` but `summarize()` emits `trades_settled`. | Codex F05 + book finding |
| Data API | `data-api.polymarket.com/trades` (v1) returns HTTP 410 "retired"; `scripts/fetch_clob_trades.py` is dead. v2 = `/v2/trades?conditionId=…&cursor=…`. | probe 2026-12-02 |
| Fees | BTC 5m taker fee `C × rate × p × (1−p)` (exponent 1); makers 0. Per-market `feeSchedule` changes over time (May 2026 market: rate 0.01; Nov 2026: 0.05). Must be read per market. | docs.polymarket.com/trading/fees; Gamma `feeSchedule` |
| Resolution | Chainlink BTC/USD data stream; `end >= start` → Up. Bot settles on Binance spot 2 s after close. In a 24-window smoke sample Binance direction disagreed with the official outcome in 4/24 windows. | market page FAQ; `build_fills_dataset.py` smoke |

## 2. Root causes of "not operating as intended" (ranked)

| ID | Sev | Defect | Location |
|---|---|---|---|
| C1 | Critical | T-3s sweep / edge-loss / flip paths refund the stake and drop the position even when filled. Paper: every position voided before settlement. Live: filled positions vanish from accounting. | `bot.py:192-203, 336-362` |
| C2 | Critical | Paper executor fills a resting maker bid instantly and lets reprice rewrite an executed price. Paper results are fiction. | `executor.py:101,115-130` |
| C3 | Critical | Live status handling: only `MATCHED`/`FILLED` recognised, `size_matched` ignored (partials refunded in full), cancel response ignored, `post_only` not set (can cross as taker). | `executor.py:281-425` |
| C4 | High | Settlement uses Binance spot at close+2 s; official resolution is Chainlink. Window open captured after a 2 s await → late open for the next window. | `bot.py:174-180, 241-249, 401-408` |
| C5 | High | Book capture stores the wrong end of the book. | `polymarket_book_capture/ws_client.py:69` |
| C6 | High | No stale-data guard (Binance or book); synchronous live HTTP inside the event loop; no deadline recheck before submit. | `bot.py`, `price_feed.py`, `market_finder.py` |
| C7 | High | Discovery runs once per window, fire-and-forget; `current_window` not cleared at rollover; token side taken from array position, not `outcomes`. | `bot.py:241-269`, `market_finder.py:174-181` |
| C8 | High | Restart forgets dedup, open orders and risk halts. | `risk_manager.py`, `executor.py` |
| C9 | Medium | Backtester look-ahead: calibration at T-300 reads a future minute close; replay fillability accepts prints before order placement. | `analytics/fair_value.py:88-91`, `backtester_v2.py:676` |

## 3. Runtime fix design (minimal; keeps module layout)

Non-goals: no new architecture layer, no live activation, no strategy changes in runtime.

1. **Order vs position** (`executor.py`, `bot.py`): `Trade` gains `filled_shares: float = 0`. Cancel paths cancel the *working* remainder only; a position with `filled_shares > 0` is held to settlement. Reservation refund = `(shares − filled_shares) × entry_price`, applied exactly once when the order reaches a terminal state.
2. **Causal paper fills** (`PaperExecutor`): orders start `LIVE`. `on_book(window_ts, best_bid, best_ask)` fills a resting buy at our limit only when the observed best ask trades through it (`best_ask <= limit − tick`), the conservative proxy for "a seller crossed our level with queue ahead of us consumed". Reprice is only legal on the unfilled remainder.
3. **Official settlement** (`market_finder.py`, `bot.py`): after close, poll Gamma for `outcomePrices` (every 10 s, up to 15 min) in a tracked task; settle only on `["1","0"]`/`["0","1"]`. Unresolved → position stays open and counts as exposure; logged, never guessed. Binance close kept only as a diagnostic field.
4. **Window/market state**: on rollover set the open price *before* any await, clear `current_window`, retry discovery every 5 s while the window is actionable, bind results to `start_ts`, map tokens by the `outcomes` labels (`Up`/`Down`), reject otherwise.
5. **Staleness + deadline guard**: no entry when Binance `last_update` age > 2 s, book age > 3 s, or `seconds_remaining` ≤ `ENTRY_WINDOW_END` re-checked immediately before submit. `PriceFeed` invalidates `last_update` on disconnect.
6. **Live hardening (stays disabled)**: `post_only=True` on GTC; status normalised case-insensitively; partial fills from `size_matched`; cancel confirmed from response; blocking SDK calls via `asyncio.to_thread`. Live mode additionally requires `LIVE_TRADING_ACK=I_ACCEPT_REAL_MONEY_RISK`; config refuses otherwise.
7. **Independent risk layer** (`risk_manager.py`): add stale-data halt, kill switch (`logs/KILL` file present → no new entries), consecutive execution-failure halt, max open exposure, and persistence of daily risk state to `logs/risk_state.json` (restart within the same UTC day restores halts; deleting the file is the documented manual override).
8. **Capture fix**: sort bids desc / asks asc before truncation; regression test with a frame in Polymarket's real ordering.

Acceptance: regression tests for each of C1–C8 scenarios (sweep with filled position, partial fill, reprice after fill, rejection, stale feed, rollover with failed discovery, restart with halt, kill switch, fee calc); full `pytest` green; one ≥30-minute paper run showing open/close/settlement lines with official outcomes.

## 4. Pre-registered research protocol (frozen 2026-12-02, before any data was inspected)

**Data:** `data/fills_dataset.jsonl` — 2 random windows per UTC hour, 2026-09-01 → 2026-12-01; per window: official outcome, per-market fee schedule, every on-chain fill in the window (Data API v2), Binance 1 s closes from T0−120 s.
**Splits (chronological):** Dev 09-01→10-15 · Validation 10-15→11-08 · Holdout 11-08→12-01. Holdout is evaluated once, after all choices are frozen.
**Decision time / latency:** decision at second t uses Binance closes ≤ t−1. Execution evidence must occur in [t+1, t+3].
**Execution models:**
- *Taker:* price = first taker-BUY print of the chosen token in [t+1, t+3]; no print → no fill. Fixed 5 shares (platform minimum) for comparability. Fee = shares × rate × (p × (1−p))^exponent (exponent = 1 for all observed markets). Pessimistic variant: +1 tick.
- *Maker (bot's design):* buy limit at (last observed ask − 1 tick); filled only if a taker-SELL print of that token at price ≤ limit occurs after placement and before T−3 s. No fee.
**Signals:** S1 = existing `signal_engine.compute_signal` on a 1 s-reconstructed `PriceState` (volume features unavailable → 0; documented). Gate `conf − ask ≥ 0.03`. S2 = driftless Gaussian fair value `P_up = Φ(ln(S_t/S_0)/(σ√τ))`, σ = stdev of 1 s log-returns over the prior 60 s (floor 1e-5). Trade the side with `P − price − fee ≥ θ`, θ chosen on Dev from {0.02, 0.04, 0.06, 0.08, 0.10}, confirmed on Validation.
**Decision grid:** one decision per window at the first qualifying second in τ ∈ [8, 45] s.
**Baselines:** B0 no trade; B1 buy the favourite (higher-priced side) at τ≈30 s; S0 market calibration of all taker-BUY prints (payoff = won − p − fee) by price and τ bucket.
**Metrics:** n, mean net payoff per share and per $ risked with window-bootstrap 95 % CI, win rate, profit factor, max drawdown on a 5-share-per-trade equity curve, fill rate, monthly consistency.
**Edge criterion:** "edge demonstrated" only if, on Holdout, mean net payoff per trade > 0 with bootstrap 95 % CI lower bound > 0, n ≥ 150, and the same sign on Dev and Validation. Otherwise report "no edge demonstrated". No re-tuning after viewing Holdout.
**Known limitations:** prints show that liquidity existed, not that *we* would have obtained it ahead of faster participants (taker model is an upper bound); maker model assumes front-of-queue; Binance ≠ Chainlink introduces basis noise into S2 that the live bot also faces.

## 5. Protocol amendment (2026-12-02, after Codex review; before any validation or holdout data was evaluated)

Only ~115 dev windows had been run (pipeline smoke). Changes, each closing an optimistic bias or an ambiguity:
- **Taker:** the *first* taker-BUY print of the side in [t+1, t+3] is the execution price, and it must show ≥ 5 shares; no fill otherwise. (Before: the first print ≤ the quote, which let a cheaper later print be chosen.)
- **Maker:** a same-token taker SELL ≤ limit with ≥ 5 shares, strictly after placement and strictly before T−3 s. Complement-mint matching (taker BUY of the other side ≥ 1 − limit) is reported only as a labelled variant.
- **Staging:** `--stage dev` freezes θ (best dev mean payoff for S2-taker with n ≥ 50) into `logs/edge_frozen.json` and refuses to overwrite; `--stage val` uses only the frozen θ; `--stage holdout` runs once and applies the §4 decision rule in code, separately to S2-taker, S1-taker and S1-maker.
- **S1 clarification:** S1 is the existing bot as configured by the operator (MIN_CONFIDENCE 0.55, MIN_EDGE 0.03, ask band [0.15, 0.92], 5 s cadence). This is deliberate: it is the strategy under test.
- **B1:** with both quotes, the favourite is the higher quote; with one, the implied price decides; no trade if the favourite has no ask.
- **Data hygiene:** same-second fills are restored to arrival order; windows flagged `incomplete` are dropped and counted; added return-on-risk CI and monthly breakdown.
- **Observed:** 19 windows on 2026-09-01/02 have no in-window fills (markets effectively inactive); they yield no quotes and therefore no trades.
