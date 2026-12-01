"""Build a research dataset of resolved BTC 5-min windows from public data.

Per sampled window we record:
  * Gamma market metadata: official outcome (Chainlink-resolved), per-market
    feeSchedule, tick size, min order size, token ids.
  * Every on-chain fill inside [window_ts, window_ts + 300) from Data API v2
    (v1 was retired -> HTTP 410; scripts/fetch_clob_trades.py no longer works).
  * Binance BTCUSDT 1-second closes for [window_ts - 120, window_ts + 300).

Output: JSONL, one window per line, appended so the run is resumable.
Nothing here authenticates or trades; all endpoints are public GETs.

Usage:
  python scripts/build_fills_dataset.py --start 2026-09-01 --end 2026-12-01 \
      --per-hour 1 --out data/fills_dataset.jsonl
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

logger = logging.getLogger("build_fills_dataset")

GAMMA = "https://gamma-api.polymarket.com/events"
TRADES = "https://data-api.polymarket.com/v2/trades"
KLINES = "https://api.binance.com/api/v3/klines"
WINDOW = 300
PRE = 120


def _get(sess: requests.Session, url: str, params: dict, tries: int = 4):
    for attempt in range(tries):
        try:
            r = sess.get(url, params=params, timeout=20)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            if attempt == tries - 1:
                raise
            logger.debug("retry %s: %s", url, e)
            time.sleep(1 + attempt)
    raise RuntimeError(f"giving up on {url} {params}")


def parse_market(m: dict) -> dict | None:
    """Extract the fields we need; None if the market is not cleanly resolved."""
    outcomes = json.loads(m.get("outcomes") or "[]")
    prices = json.loads(m.get("outcomePrices") or "[]")
    tokens = json.loads(m.get("clobTokenIds") or "[]")
    if outcomes != ["Up", "Down"] or len(tokens) != 2 or len(prices) != 2:
        return None
    if prices not in (["1", "0"], ["0", "1"]):
        return None  # unresolved or split
    fs = m.get("feeSchedule") or {}
    return {
        "condition_id": m["conditionId"],
        "token_up": tokens[0],
        "token_down": tokens[1],
        "up_won": prices == ["1", "0"],
        "fee_rate": float(fs.get("rate", 0.0)),
        "fee_exponent": float(fs.get("exponent", 1.0)),
        "fee_taker_only": bool(fs.get("takerOnly", True)),
        "tick": float(m.get("orderPriceMinTickSize") or 0.01),
        "min_size": float(m.get("orderMinSize") or 5),
    }


def fetch_fills(sess, cid: str, token_up: str, token_down: str, t0: int,
                max_pages: int = 60) -> tuple[list, bool]:
    """Fills in [t0, t0+WINDOW) as [ts, 'UP'|'DOWN', side, price, size] and a completeness
    flag. Pages arrive newest-first; complete = we paged past t0 or the API ran out."""
    out, cursor, complete = [], None, False
    sides = {token_up: "UP", token_down: "DOWN"}
    for _ in range(max_pages):
        params = {"conditionId": cid, "limit": 500}
        if cursor:
            params["cursor"] = cursor
        j = _get(sess, TRADES, params)
        rows = j.get("data") or []
        for r in rows:
            ts = int(r["timestamp"])
            side = sides.get(r["token_id"])
            if side is None or r["side"] not in ("BUY", "SELL"):
                raise ValueError(f"unexpected token/side in {cid}: {r['token_id']} {r['side']}")
            if t0 <= ts < t0 + WINDOW:
                out.append([ts, side, r["side"], float(r["price"]), float(r["size"])])
        pag = j.get("pagination") or {}
        if not rows or not pag.get("has_more") or int(rows[-1]["timestamp"]) < t0:
            complete = True
            break
        cursor = pag.get("next_cursor")
        if not cursor:
            break  # has_more without a cursor: cannot finish -> incomplete
    out.sort(key=lambda x: x[0])
    return out, complete


def fetch_binance_1s(sess, t0: int) -> dict:
    start_ms = (t0 - PRE) * 1000
    rows = _get(sess, KLINES, {"symbol": "BTCUSDT", "interval": "1s",
                               "startTime": start_ms, "limit": PRE + WINDOW})
    closes = {int(r[0]) // 1000: float(r[4]) for r in rows}
    opens = {int(r[0]) // 1000: float(r[1]) for r in rows}
    return {"open_at_t0": opens.get(t0),
            "closes": [closes.get(t0 - PRE + i) for i in range(PRE + WINDOW)]}


def sample_windows(start: datetime, end: datetime, per_hour: int, seed: int) -> list[int]:
    rng = random.Random(seed)
    s, e = int(start.timestamp()), int(end.timestamp())
    out = []
    for hour in range(s - s % 3600, e, 3600):
        slots = rng.sample(range(12), per_hour)
        out += [hour + 300 * k for k in slots if s <= hour + 300 * k < e]
    return sorted(out)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--per-hour", type=int, default=1)
    ap.add_argument("--seed", type=int, default=20261202)
    ap.add_argument("--out", default="data/fills_dataset.jsonl")
    args = ap.parse_args()

    p = lambda d: datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    windows = sample_windows(p(args.start), p(args.end), args.per_hour, args.seed)
    out = Path(args.out)
    done = set()
    if out.exists():
        done = {json.loads(l)["window_ts"] for l in out.open() if l.strip()}
    todo = [w for w in windows if w not in done]
    logger.info("%d sampled windows, %d already done, %d to fetch", len(windows), len(done), len(todo))

    sess = requests.Session()
    sess.headers["User-Agent"] = "research-client"
    n_skip = 0
    with out.open("a") as f:
        for i, t0 in enumerate(todo):
            try:
                ev = _get(sess, GAMMA, {"slug": f"btc-updown-5m-{t0}"})
                mk = parse_market(ev[0]["markets"][0]) if ev and ev[0].get("markets") else None
                if mk is None:
                    n_skip += 1
                    continue
                fills, complete = fetch_fills(sess, mk["condition_id"], mk["token_up"],
                                              mk["token_down"], t0)
                rec = {"window_ts": t0, **mk, "fills": fills, "incomplete": not complete,
                       "binance": fetch_binance_1s(sess, t0)}
            except Exception as e:  # a missing window is logged and skipped, never fabricated
                logger.warning("window %d failed: %s", t0, e)
                n_skip += 1
                continue
            f.write(json.dumps(rec) + "\n")
            f.flush()
            if i % 50 == 0:
                logger.info("%d/%d fetched (skipped %d)", i + 1, len(todo), n_skip)
    logger.info("done; skipped %d", n_skip)
    return 0


if __name__ == "__main__":
    sys.exit(main())
