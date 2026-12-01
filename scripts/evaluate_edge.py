"""Pre-registered edge evaluation on real Polymarket fills (see
docs/superpowers/specs/2026-12-02-recovery-assessment-and-design.md §4).

Input: data/fills_dataset.jsonl from scripts/build_fills_dataset.py.
Holdout (>= 2026-11-08) is excluded unless --holdout is passed.

Causality: a decision at second t sees Binance closes of seconds <= t-1 and
Polymarket prints with ts <= t-1. Execution needs a print in [t+1, t+3].
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist

os.environ["SIGNAL_VARIANT"] = "default"  # dotenv never overrides set vars
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from price_feed import PriceState  # noqa: E402
from signal_engine import compute_signal  # noqa: E402

PRE, WINDOW = 120, 300
SPLITS = {"dev": ("2026-09-01", "2026-10-15"),
          "val": ("2026-10-15", "2026-11-08"),
          "holdout": ("2026-11-08", "2026-12-01")}
SHARES = 5.0
THETAS = [0.02, 0.04, 0.06, 0.08, 0.10]
_N = NormalDist()


def _ts(d: str) -> int:
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def fee_per_share(p: float, rate: float, exp: float) -> float:
    return rate * (p * (1.0 - p)) ** exp


@dataclass
class W:
    t0: int
    up_won: bool
    rate: float
    exp: float
    tick: float
    open0: float | None
    closes: list
    fills: list  # [ts, 'UP'|'DOWN', taker_side, price, size]

    def close(self, s: int):
        i = s - (self.t0 - PRE)
        return self.closes[i] if 0 <= i < len(self.closes) else None

    def won(self, side: str) -> bool:
        return self.up_won == (side == "UP")


def load(path: str) -> list[W]:
    out = []
    for line in open(path):
        r = json.loads(line)
        out.append(W(r["window_ts"], r["up_won"], r["fee_rate"], r["fee_exponent"],
                     r["tick"], r["binance"]["open_at_t0"], r["binance"]["closes"], r["fills"]))
    return out


def quote(w: W, side: str, t: int, lookback: int = 10):
    """Last taker-BUY print of `side` in [t-lookback, t-1] = ask the bot could have seen."""
    q = None
    for ts, s, tk, p, _ in w.fills:
        if ts >= t:
            break
        if ts >= t - lookback and s == side and tk == "BUY":
            q = p
    return q


def taker_fill(w: W, side: str, t: int, limit: float, slip_ticks: int = 0):
    """Price of the first taker-BUY print of `side` in [t+1, t+3] at <= limit."""
    for ts, s, tk, p, _ in w.fills:
        if ts > t + 3:
            break
        if ts >= t + 1 and s == side and tk == "BUY" and p <= limit:
            return min(0.99, p + slip_ticks * w.tick)
    return None


def maker_filled(w: W, side: str, t: int, limit: float) -> bool:
    """Our resting bid at `limit` placed at t fills if, before T-3s, a taker sells
    `side` at <= limit or buys the complement at >= 1 - limit (front-of-queue assumption)."""
    other = "DOWN" if side == "UP" else "UP"
    for ts, s, tk, p, _ in w.fills:
        if ts > w.t0 + WINDOW - 3:
            break
        if ts <= t:
            continue
        if (s == side and tk == "SELL" and p <= limit) or \
           (s == other and tk == "BUY" and p >= 1 - limit - 1e-9):
            return True
    return False


# --- signals ---------------------------------------------------------------

def fair_up(w: W, t: int):
    s, s0 = w.close(t - 1), w.open0
    rets = []
    for k in range(t - 61, t - 1):
        a, b = w.close(k), w.close(k + 1)
        if a and b:
            rets.append(math.log(b / a))
    if not s or not s0 or len(rets) < 30:
        return None
    m = sum(rets) / len(rets)
    sig = max(1e-5, math.sqrt(sum((x - m) ** 2 for x in rets) / (len(rets) - 1)))
    tau = w.t0 + WINDOW - t
    return _N.cdf(math.log(s / s0) / (sig * math.sqrt(tau)))


def bot_signal(w: W, t: int):
    """Existing composite on a 1 s reconstruction (volume imbalance unavailable -> 0)."""
    cur, s0 = w.close(t - 1), w.open0
    last = [w.close(k) for k in range(t - 20, t)]
    vw = [w.close(k) for k in range(t - 120, t)]
    if not cur or not s0 or None in last or None in vw:
        return None
    st = PriceState(current_price=cur, window_open_price=s0, window_start_ts=w.t0,
                    vwap=sum(vw) / len(vw),
                    momentum=sum(last[10:]) / 10 - sum(last[:10]) / 10,
                    delta_from_open=(cur - s0) / s0, delta_from_open_abs=abs(cur - s0) / s0,
                    last_update=t)
    return compute_signal(st, w.t0 + WINDOW, now=t)


# --- strategies (return list of trade dicts) --------------------------------

def run_fair_value(ws, theta, mode="taker", slip=0):
    trades, attempts = [], 0
    for w in ws:
        for t in range(w.t0 + WINDOW - 45, w.t0 + WINDOW - 7):
            pu = fair_up(w, t)
            if pu is None:
                continue
            best = None
            for side, p in (("UP", pu), ("DOWN", 1 - pu)):
                q = quote(w, side, t)
                if q is None:
                    continue
                fee = 0.0 if mode == "maker" else fee_per_share(q, w.rate, w.exp)
                edge = p - q - fee
                if edge >= theta and (best is None or edge > best[2]):
                    best = (side, q, edge)
            if best is None:
                continue
            attempts += 1
            side, q, _ = best
            if mode == "taker":
                px = taker_fill(w, side, t, q, slip)
                fee = fee_per_share(px, w.rate, w.exp) if px is not None else 0
            else:
                px = round(q - w.tick, 4) if maker_filled(w, side, t, q - w.tick) else None
                fee = 0.0
            if px is not None:
                trades.append(_trade(w, t, side, px, fee))
            break  # one decision per window
    return trades, attempts


def run_bot(ws, mode="taker", min_conf=0.55, min_edge=0.03):
    trades, attempts = [], 0
    for w in ws:
        for t in range(w.t0 + WINDOW - 45, w.t0 + WINDOW - 7, 5):  # 5 s reprice cadence
            sig = bot_signal(w, t)
            if sig is None or sig.confidence < min_conf:
                continue
            q = quote(w, sig.direction, t)
            if q is None or not (0.15 <= q <= 0.92) or sig.confidence - q < min_edge:
                continue
            attempts += 1
            if mode == "taker":
                px = taker_fill(w, sig.direction, t, q)
                fee = fee_per_share(px, w.rate, w.exp) if px is not None else 0
            else:
                lim = round(q - w.tick, 4)
                px = lim if maker_filled(w, sig.direction, t, lim) else None
                fee = 0.0
            if px is not None:
                trades.append(_trade(w, t, sig.direction, px, fee))
            break
    return trades, attempts


def run_favourite(ws, tau=30):
    trades, attempts = [], 0
    for w in ws:
        t = w.t0 + WINDOW - tau
        qu, qd = quote(w, "UP", t, 30), quote(w, "DOWN", t, 30)
        if qu is None and qd is None:
            continue
        up_p = qu if qu is not None else 1 - qd  # one side's print implies the other's price
        side = "UP" if up_p >= 0.5 else "DOWN"
        q = qu if side == "UP" else qd
        if q is None:  # favourite side has no recent ask to pay
            continue
        attempts += 1
        px = taker_fill(w, side, t, q)
        if px is not None:
            trades.append(_trade(w, t, side, px, fee_per_share(px, w.rate, w.exp)))
    return trades, attempts


def market_calibration(ws):
    """S0: every taker BUY print with tau in [8,45] -> payoff by price bucket."""
    b = {}
    for w in ws:
        for ts, s, tk, p, _ in w.fills:
            tau = w.t0 + WINDOW - ts
            if tk != "BUY" or not 8 <= tau <= 45:
                continue
            k = min(9, int(p * 10))
            b.setdefault(k, []).append(float(w.won(s)) - p - fee_per_share(p, w.rate, w.exp))
    return {f"{k/10:.1f}-{(k+1)/10:.1f}": (len(v), round(sum(v) / len(v), 4)) for k, v in sorted(b.items())}


def _trade(w, t, side, px, fee):
    won = w.won(side)
    return {"t0": w.t0, "t": t, "side": side, "price": px, "fee": fee, "won": won,
            "payoff": float(won) - px - fee}


# --- metrics ---------------------------------------------------------------

def metrics(trades, attempts, seed=0):
    n = len(trades)
    if n == 0:
        return {"n": 0, "attempts": attempts}
    pay = [x["payoff"] for x in trades]
    rng = random.Random(seed)
    boots = sorted(sum(rng.choice(pay) for _ in pay) / n for _ in range(2000))
    eq, peak, dd = 0.0, 0.0, 0.0
    for x in sorted(trades, key=lambda x: x["t"]):
        eq += SHARES * x["payoff"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    gains = sum(p for p in pay if p > 0)
    losses = -sum(p for p in pay if p < 0)
    return {"n": n, "attempts": attempts, "fill_rate": round(n / attempts, 3),
            "win_rate": round(sum(x["won"] for x in trades) / n, 3),
            "mean_payoff_per_share": round(sum(pay) / n, 4),
            "ci95": [round(boots[50], 4), round(boots[1949], 4)],
            "return_on_risk": round(sum(pay) / sum(x["price"] + x["fee"] for x in trades), 4),
            "pnl_5sh": round(SHARES * sum(pay), 2), "max_dd_5sh": round(dd, 2),  # equity already in 5-share units
            "profit_factor": round(gains / losses, 3) if losses else None,
            "avg_price": round(sum(x["price"] for x in trades) / n, 3)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/fills_dataset.jsonl")
    ap.add_argument("--holdout", action="store_true", help="evaluate the frozen holdout")
    ap.add_argument("--theta", type=float, help="frozen theta for holdout")
    ap.add_argument("--out", default="logs/evaluate_edge.json")
    args = ap.parse_args()

    ws = load(args.data)
    split = {k: [w for w in ws if _ts(a) <= w.t0 < _ts(b)] for k, (a, b) in SPLITS.items()}
    names = ["holdout"] if args.holdout else ["dev", "val"]
    if args.holdout and args.theta is None:
        ap.error("--holdout requires the frozen --theta chosen on dev/val")
    res = {"n_windows": {k: len(split[k]) for k in names}}

    diag = {}
    for k in names:
        ok = [w for w in split[k] if w.open0 and w.close(w.t0 + WINDOW - 1)]
        diag[k] = round(sum((w.close(w.t0 + WINDOW - 1) >= w.open0) == w.up_won for w in ok) / max(1, len(ok)), 4)
    res["binance_vs_official_agreement"] = diag

    for k in names:
        ws_k = split[k]
        r = {"S0_market_calibration": market_calibration(ws_k),
             "B1_favourite_tau30": metrics(*run_favourite(ws_k)),
             "S1_bot_taker": metrics(*run_bot(ws_k, "taker")),
             "S1_bot_maker": metrics(*run_bot(ws_k, "maker"))}
        thetas = [args.theta] if args.holdout else THETAS
        for th in thetas:
            r[f"S2_fv_taker_theta{th}"] = metrics(*run_fair_value(ws_k, th))
            r[f"S2_fv_taker_theta{th}_slip1"] = metrics(*run_fair_value(ws_k, th, slip=1))
            r[f"S2_fv_maker_theta{th}"] = metrics(*run_fair_value(ws_k, th, "maker"))
        res[k] = r

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
