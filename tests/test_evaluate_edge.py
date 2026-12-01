"""Causality + accounting checks for scripts/evaluate_edge.py (synthetic data only)."""
import math

from scripts.evaluate_edge import (W, fair_up, fee_per_share, maker_filled, metrics,
                                   quote, taker_fill)

T0 = 1_790_000_100  # arbitrary window start


def _w(fills, closes=None, up_won=True):
    closes = closes or [100.0] * 420
    return W(T0, up_won, 0.05, 1.0, 0.01, 100.0, closes, sorted(fills))


def test_fee_matches_published_formula():
    # docs: fee = C x rate x p x (1-p); 100 shares @0.50, rate 0.05 -> $1.25
    assert math.isclose(100 * fee_per_share(0.5, 0.05, 1.0), 1.25)


def test_quote_ignores_prints_at_or_after_decision():
    t = T0 + 270
    w = _w([[t - 5, "UP", "BUY", 0.60, 5], [t, "UP", "BUY", 0.90, 5], [t + 1, "UP", "BUY", 0.95, 5]])
    assert quote(w, "UP", t) == 0.60


def test_quote_ignores_sells_and_stale_prints():
    t = T0 + 270
    w = _w([[t - 11, "UP", "BUY", 0.60, 5], [t - 2, "UP", "SELL", 0.55, 5]])
    assert quote(w, "UP", t) is None


def test_taker_fill_only_in_latency_window_and_under_limit():
    t = T0 + 270
    w = _w([[t, "UP", "BUY", 0.60, 5], [t + 2, "UP", "BUY", 0.70, 5],
            [t + 3, "UP", "BUY", 0.61, 5], [t + 4, "UP", "BUY", 0.50, 5]])
    assert taker_fill(w, "UP", t, 0.62) == 0.61
    assert taker_fill(w, "UP", t, 0.55) is None


def test_maker_needs_later_seller_or_complement_buyer_before_t_minus_3():
    t = T0 + 260
    assert not maker_filled(_w([[t, "UP", "SELL", 0.50, 5]]), "UP", t, 0.55)
    assert maker_filled(_w([[t + 5, "UP", "SELL", 0.55, 5]]), "UP", t, 0.55)
    assert maker_filled(_w([[t + 5, "DOWN", "BUY", 0.45, 5]]), "UP", t, 0.55)
    assert not maker_filled(_w([[T0 + 298, "UP", "SELL", 0.40, 5]]), "UP", t, 0.55)


def test_fair_value_flat_path_is_half_and_uses_only_past_closes():
    closes = [100.0 + (0.01 if i % 2 else 0) for i in range(420)]
    t = T0 + 270
    p = fair_up(_w([], closes), t)
    closes2 = closes[:]
    for i in range(t - (T0 - 120), 420):  # mutate the present and future
        closes2[i] = 1e6
    assert fair_up(_w([], closes2), t) == p
    assert 0.4 < p < 0.6


def test_metrics_payoff_accounting():
    trades = [{"t": 1, "price": 0.6, "fee": 0.012, "won": True, "payoff": 1 - 0.612},
              {"t": 2, "price": 0.6, "fee": 0.012, "won": False, "payoff": -0.612}]
    m = metrics(trades, attempts=4)
    assert m["fill_rate"] == 0.5 and m["win_rate"] == 0.5
    assert math.isclose(m["mean_payoff_per_share"], round((0.388 - 0.612) / 2, 4))
    assert m["max_dd_5sh"] == round(-5 * 0.612, 2)


def test_favourite_uses_implied_price_when_one_side_missing():
    from scripts.evaluate_edge import run_favourite
    t = T0 + 270
    # only DOWN printed, at 0.20 -> UP is the favourite but has no ask -> no trade, not a DOWN trade
    trades, attempts = run_favourite([_w([[t - 5, "DOWN", "BUY", 0.20, 5], [t + 1, "DOWN", "BUY", 0.20, 5]])])
    assert trades == [] and attempts == 0
