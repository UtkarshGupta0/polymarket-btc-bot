"""Causality + accounting checks for scripts/evaluate_edge.py (synthetic data only)."""
import math

from scripts.evaluate_edge import (W, chronological, decide, fair_up, fee_per_share,
                                   maker_filled, metrics, quote, run_favourite, taker_fill)

T0 = 1_790_000_100  # arbitrary window start


def _w(fills, closes=None, up_won=True):
    closes = closes or [100.0] * 420
    return W(T0, up_won, 0.05, 1.0, 0.01, 100.0, closes, sorted(fills, key=lambda f: f[0]))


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


def test_taker_takes_first_print_in_latency_window_no_cherry_pick():
    t = T0 + 270
    w = _w([[t, "UP", "BUY", 0.50, 5], [t + 1, "UP", "BUY", 0.61, 5],
            [t + 2, "UP", "BUY", 0.55, 5], [t + 4, "UP", "BUY", 0.40, 5]])
    assert taker_fill(w, "UP", t) == 0.61
    assert math.isclose(taker_fill(w, "UP", t, slip_ticks=1), 0.62)


def test_taker_requires_size_on_first_print():
    t = T0 + 270
    assert taker_fill(_w([[t + 1, "UP", "BUY", 0.61, 0.5], [t + 2, "UP", "BUY", 0.62, 50]]), "UP", t) is None


def test_maker_fill_rules():
    t = T0 + 260
    assert not maker_filled(_w([[t, "UP", "SELL", 0.50, 5]]), "UP", t, 0.55)  # not after placement
    assert maker_filled(_w([[t + 5, "UP", "SELL", 0.55, 5]]), "UP", t, 0.55)
    assert not maker_filled(_w([[t + 5, "UP", "SELL", 0.55, 1]]), "UP", t, 0.55)  # too small
    assert not maker_filled(_w([[T0 + 297, "UP", "SELL", 0.40, 5]]), "UP", t, 0.55)  # at T-3: too late
    comp = _w([[t + 5, "DOWN", "BUY", 0.45, 5]])
    assert not maker_filled(comp, "UP", t, 0.55)
    assert maker_filled(comp, "UP", t, 0.55, complement=True)


def test_chronological_restores_same_second_order():
    # builder stores same-second rows newest-first
    assert chronological([[1, "UP", "BUY", 0.6, 5], [2, "UP", "BUY", 0.8, 5], [2, "UP", "BUY", 0.7, 5]]) == \
        [[1, "UP", "BUY", 0.6, 5], [2, "UP", "BUY", 0.7, 5], [2, "UP", "BUY", 0.8, 5]]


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
    trades = [{"t0": T0, "t": 1, "price": 0.6, "fee": 0.012, "won": True, "payoff": 1 - 0.612},
              {"t0": T0, "t": 2, "price": 0.6, "fee": 0.012, "won": False, "payoff": -0.612}]
    m = metrics(trades, attempts=4)
    assert m["fill_rate"] == 0.5 and m["win_rate"] == 0.5
    assert math.isclose(m["mean_payoff_per_share"], round((0.388 - 0.612) / 2, 4))
    assert m["max_dd_5sh"] == round(-5 * 0.612, 2)


def test_favourite_compares_both_quotes_and_skips_missing_favourite():
    t = T0 + 270
    trades, attempts = run_favourite([_w([[t - 5, "DOWN", "BUY", 0.20, 5], [t + 1, "DOWN", "BUY", 0.20, 5]])])
    assert trades == [] and attempts == 0  # UP is favourite but has no ask
    trades, _ = run_favourite([_w([[t - 5, "UP", "BUY", 0.55, 5], [t - 4, "DOWN", "BUY", 0.70, 5],
                                   [t + 1, "DOWN", "BUY", 0.70, 5]], up_won=False)])
    assert [x["side"] for x in trades] == ["DOWN"]


def test_decision_rule_needs_all_conditions():
    good = {"n": 200, "mean_payoff_per_share": 0.02, "ci95": [0.005, 0.04]}
    prior = {"dev": {"k": {"mean_payoff_per_share": 0.01}}, "val": {"k": {"mean_payoff_per_share": 0.01}}}
    assert decide({"k": good}, prior, "k")["edge_demonstrated"]
    assert not decide({"k": {**good, "n": 149}}, prior, "k")["edge_demonstrated"]
    assert not decide({"k": {**good, "ci95": [-0.001, 0.04]}}, prior, "k")["edge_demonstrated"]
    prior["val"]["k"]["mean_payoff_per_share"] = -0.01
    assert not decide({"k": good}, prior, "k")["edge_demonstrated"]
