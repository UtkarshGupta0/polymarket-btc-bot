"""Pre-registered edge evaluation on real Polymarket fills (see
docs/superpowers/specs/2026-12-02-recovery-assessment-and-design.md §4 + §5 amendment).

Staged so choices cannot be made after looking at later data:
  --stage dev      evaluate dev, freeze theta into logs/edge_frozen.json (refuses to overwrite)
  --stage val      evaluate validation with the frozen theta only
  --stage holdout  evaluate holdout once (refuses if a holdout result exists) and apply the
                   registered decision rule

Causality: a decision at second t sees Binance closes of seconds <= t-1 and Polymarket
prints with ts <= t-1. Taker execution = the first taker-BUY print of the side in
[t+1, t+3]; maker = a later qualifying sell print strictly before T-3s.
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
from itertools import groupby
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
MIN_N_FOR_SELECTION = 50
FROZEN = Path("logs/edge_frozen.json")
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
    fills: list  # [ts, 'UP'|'DOWN', taker_side, price, size], ascending in time

    def close(self, s: int):
        i = s - (self.t0 - PRE)
        return self.closes[i] if 0 <= i < len(self.closes) else None

    def won(self, side: str) -> bool:
        return self.up_won == (side == "UP")


def chronological(fills: list) -> list:
    """Builder pages newest-first then sorts stably by second, leaving same-second rows
    newest-first; reverse each same-second group to restore arrival order."""
    out = []
    for _, grp in groupby(fills, key=lambda f: f[0]):
        out += list(grp)[::-1]
    return out


def load(path: str) -> tuple[list[W], dict]:
    out, dropped = [], {"incomplete": 0}
    for line in open(path):
        r = json.loads(line)
        if r.get("incomplete"):
            dropped["incomplete"] += 1
            continue
        out.append(W(r["window_ts"], r["up_won"], r["fee_rate"], r["fee_exponent"], r["tick"],
                     r["binance"]["open_at_t0"], r["binance"]["closes"], chronological(r["fills"])))
    return out, dropped


def quote(w: W, side: str, t: int, lookback: int = 10):
    """Last taker-BUY print of `side` in [t-lookback, t-1] = ask the bot could have seen."""
    q = None
    for ts, s, tk, p, _ in w.fills:
        if ts >= t:
            break
        if ts >= t - lookback and s == side and tk == "BUY":
            q = p
    return q


def taker_fill(w: W, side: str, t: int, slip_ticks: int = 0):
    """Registered taker model: the FIRST taker-BUY print of `side` in [t+1, t+3] is our
    price (no cherry-picking a cheaper later print); it must show >= SHARES of size."""
    for ts, s, tk, p, size in w.fills:
        if ts > t + 3:
            break
        if ts >= t + 1 and s == side and tk == "BUY":
            return min(0.99, p + slip_ticks * w.tick) if size >= SHARES else None
    return None


def maker_filled(w: W, side: str, t: int, limit: float, complement: bool = False) -> bool:
    """Our resting bid at `limit` placed at t fills if, strictly before T-3s, a taker sells
    `side` at <= limit with >= SHARES size (front-of-queue assumption). With `complement`,
    a taker buying the other side at >= 1 - limit also counts (mint matching)."""
    other = "DOWN" if side == "UP" else "UP"
    for ts, s, tk, p, size in w.fills:
        if ts >= w.t0 + WINDOW - 3:
            break
        if ts <= t or size < SHARES:
            continue
        if s == side and tk == "SELL" and p <= limit + 1e-9:
            return True
        if complement and s == other and tk == "BUY" and p >= 1 - limit - 1e-9:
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


# --- strategies (return trades, attempts) ----------------------------------

def _execute(w, side, t, q, mode, slip, complement):
    if mode == "taker":
        px = taker_fill(w, side, t, slip)
        return (px, fee_per_share(px, w.rate, w.exp)) if px is not None else (None, 0.0)
    lim = round(q - w.tick, 4)
    return (lim, 0.0) if lim > 0 and maker_filled(w, side, t, lim, complement) else (None, 0.0)


def run_fair_value(ws, theta, mode="taker", slip=0, complement=False):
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
                edge = p - q - (0.0 if mode == "maker" else fee_per_share(q, w.rate, w.exp))
                if edge >= theta and (best is None or edge > best[2]):
                    best = (side, q, edge)
            if best is None:
                continue
            attempts += 1
            px, fee = _execute(w, best[0], t, best[1], mode, slip, complement)
            if px is not None:
                trades.append(_trade(w, t, best[0], px, fee))
            break  # one decision per window
    return trades, attempts


def run_bot(ws, mode="taker", min_conf=0.55, min_edge=0.03):
    """The existing bot's own gates (operator config: MIN_CONFIDENCE 0.55, MIN_EDGE 0.03,
    ask band [0.15, 0.92]) at its 5 s reprice cadence."""
    trades, attempts = [], 0
    for w in ws:
        for t in range(w.t0 + WINDOW - 45, w.t0 + WINDOW - 7, 5):
            sig = bot_signal(w, t)
            if sig is None or sig.confidence < min_conf:
                continue
            q = quote(w, sig.direction, t)
            if q is None or not (0.15 <= q <= 0.92) or sig.confidence - q < min_edge:
                continue
            attempts += 1
            px, fee = _execute(w, sig.direction, t, q, mode, 0, False)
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
        if qu is not None and qd is not None:
            side = "UP" if qu >= qd else "DOWN"
        else:  # one side's print implies the other's price
            side = "UP" if (qu if qu is not None else 1 - qd) >= 0.5 else "DOWN"
        if (qu if side == "UP" else qd) is None:  # favourite has no recent ask to pay
            continue
        attempts += 1
        px = taker_fill(w, side, t)
        if px is not None:
            trades.append(_trade(w, t, side, px, fee_per_share(px, w.rate, w.exp)))
    return trades, attempts


def market_calibration(ws):
    """S0: every taker BUY print -> mean payoff by price bucket, for two tau ranges."""
    out = {}
    for name, lo, hi in (("tau_8_45", 8, 45), ("tau_46_299", 46, 299)):
        b = {}
        for w in ws:
            for ts, s, tk, p, _ in w.fills:
                tau = w.t0 + WINDOW - ts
                if tk == "BUY" and lo <= tau <= hi:
                    k = min(9, int(p * 10))
                    b.setdefault(k, []).append(float(w.won(s)) - p - fee_per_share(p, w.rate, w.exp))
        out[name] = {f"{k/10:.1f}-{(k+1)/10:.1f}": [len(v), round(sum(v) / len(v), 4)]
                     for k, v in sorted(b.items())}
    return out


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
    risk = [x["price"] + x["fee"] for x in trades]
    rng = random.Random(seed)
    means, rors = [], []
    for _ in range(2000):  # one trade per window -> resample windows
        idx = [rng.randrange(n) for _ in range(n)]
        means.append(sum(pay[i] for i in idx) / n)
        rors.append(sum(pay[i] for i in idx) / sum(risk[i] for i in idx))
    means.sort()
    rors.sort()
    eq, peak, dd = 0.0, 0.0, 0.0
    for x in sorted(trades, key=lambda x: x["t"]):
        eq += SHARES * x["payoff"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    gains = sum(p for p in pay if p > 0)
    losses = -sum(p for p in pay if p < 0)
    monthly = {}
    for x in trades:
        m = datetime.fromtimestamp(x["t0"], timezone.utc).strftime("%Y-%m")
        monthly.setdefault(m, []).append(x["payoff"])
    return {"n": n, "attempts": attempts, "fill_rate": round(n / attempts, 3),
            "win_rate": round(sum(x["won"] for x in trades) / n, 3),
            "mean_payoff_per_share": round(sum(pay) / n, 4),
            "ci95": [round(means[50], 4), round(means[1949], 4)],
            "return_on_risk": round(sum(pay) / sum(risk), 4),
            "ror_ci95": [round(rors[50], 4), round(rors[1949], 4)],
            "pnl_5sh": round(SHARES * sum(pay), 2),
            "max_dd_5sh": round(dd, 2),  # equity already in 5-share units
            "profit_factor": round(gains / losses, 3) if losses else None,
            "avg_price": round(sum(x["price"] for x in trades) / n, 3),
            "monthly": {k: [len(v), round(sum(v) / len(v), 4)] for k, v in sorted(monthly.items())}}


def evaluate(ws, thetas):
    r = {"S0_market_calibration": market_calibration(ws),
         "B1_favourite_tau30": metrics(*run_favourite(ws)),
         "S1_bot_taker": metrics(*run_bot(ws, "taker")),
         "S1_bot_maker": metrics(*run_bot(ws, "maker"))}
    for th in thetas:
        r[f"S2_taker_theta{th}"] = metrics(*run_fair_value(ws, th))
        r[f"S2_taker_theta{th}_slip1"] = metrics(*run_fair_value(ws, th, slip=1))
        r[f"S2_maker_theta{th}"] = metrics(*run_fair_value(ws, th, "maker"))
        r[f"S2_maker_theta{th}_complement"] = metrics(*run_fair_value(ws, th, "maker", complement=True))
    return r


def select_theta(dev: dict) -> float:
    """Registered rule: best dev mean payoff of the primary model (S2 taker), n >= 50."""
    ok = [(dev[f"S2_taker_theta{th}"]["mean_payoff_per_share"], th) for th in THETAS
          if dev[f"S2_taker_theta{th}"]["n"] >= MIN_N_FOR_SELECTION]
    return max(ok)[1] if ok else THETAS[0]


def decide(hold: dict, prior: dict, key: str) -> dict:
    """Registered rule: holdout mean > 0, CI low > 0, n >= 150, same sign on dev and val."""
    h = hold.get(key, {})
    signs = [prior[s].get(key, {}).get("mean_payoff_per_share") for s in ("dev", "val")]
    ok = (h.get("n", 0) >= 150 and h.get("mean_payoff_per_share", -1) > 0
          and h.get("ci95", [-1])[0] > 0 and all(s is not None and s > 0 for s in signs))
    return {"strategy": key, "holdout": {k: h.get(k) for k in ("n", "mean_payoff_per_share", "ci95")},
            "dev_val_means": signs, "edge_demonstrated": ok}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data/fills_dataset.jsonl")
    ap.add_argument("--stage", choices=["dev", "val", "holdout"], required=True)
    args = ap.parse_args()

    ws, dropped = load(args.data)
    lo, hi = (_ts(d) for d in SPLITS[args.stage])
    ws = [w for w in ws if lo <= w.t0 < hi]
    out = Path(f"logs/evaluate_edge_{args.stage}.json")
    res = {"stage": args.stage, "n_windows": len(ws), "dropped": dropped}
    ok = [w for w in ws if w.open0 and w.close(w.t0 + WINDOW - 1)]
    res["binance_vs_official_agreement"] = round(
        sum((w.close(w.t0 + WINDOW - 1) >= w.open0) == w.up_won for w in ok) / max(1, len(ok)), 4)

    if args.stage == "dev":
        if FROZEN.exists():
            ap.error(f"{FROZEN} exists; dev choice is frozen (delete only to restart the protocol)")
        res["results"] = evaluate(ws, THETAS)
        theta = select_theta(res["results"])
        FROZEN.write_text(json.dumps({"theta": theta, "rule": select_theta.__doc__,
                                      "frozen_at": datetime.now(timezone.utc).isoformat()}))
        res["frozen_theta"] = theta
    else:
        if not FROZEN.exists():
            ap.error("run --stage dev first")
        theta = json.loads(FROZEN.read_text())["theta"]
        if args.stage == "holdout" and out.exists():
            ap.error(f"{out} exists; the holdout is evaluated once")
        res["frozen_theta"] = theta
        res["results"] = evaluate(ws, [theta])
        if args.stage == "holdout":
            prior = {s: json.loads(Path(f"logs/evaluate_edge_{s}.json").read_text())["results"]
                     for s in ("dev", "val")}
            res["decision"] = [decide(res["results"], prior, k) for k in
                               (f"S2_taker_theta{theta}", "S1_bot_taker", "S1_bot_maker")]

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1))
    print(json.dumps({k: v for k, v in res.items() if k != "results"}, indent=1))
    for k, v in res["results"].items():
        if k != "S0_market_calibration":
            print(k, {x: v.get(x) for x in ("n", "attempts", "fill_rate", "win_rate",
                                             "mean_payoff_per_share", "ci95", "return_on_risk")})
    return 0


if __name__ == "__main__":
    sys.exit(main())
