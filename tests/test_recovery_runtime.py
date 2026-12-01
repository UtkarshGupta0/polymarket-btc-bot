import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import bot
import config
import risk_manager
import trade_logger
from market_finder import MarketFinder, MarketWindow, build_slug
from polymarket_book_capture.schema import MarketInfo
from polymarket_book_capture.ws_client import parse_book_frame

START = 1_800_000_000
END = START + 300


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    settings = replace(
        config.load_config(), starting_capital=100, trading_mode="paper",
        trading_hours_block=frozenset(), risk_state_path=str(tmp_path / "risk.json"),
        kill_switch_path=str(tmp_path / "KILL"),
    )
    monkeypatch.setattr(bot, "CONFIG", settings)
    monkeypatch.setattr(risk_manager, "CONFIG", settings)
    monkeypatch.setattr(trade_logger, "LOG_DIR", tmp_path)
    now = [END - 30]
    monkeypatch.setattr(bot.time, "time", lambda: now[0])
    instance = bot.Bot()
    instance.telegram = AsyncMock()
    instance.last_window_ts = START
    instance.price_feed.state.last_update = now[0]
    instance.price_feed.state.current_price = 80_000
    instance.current_window = MarketWindow(
        START, END, build_slug(START), "",
        up_token_id="up", down_token_id="down", up_best_ask=.60, down_best_ask=.41,
        book_requested_at=now[0], book_observed_at=now[0],
    )
    monkeypatch.setattr(bot, "compute_signal", lambda *_: SimpleNamespace(
        direction="UP", confidence=.95, rationale="test",
    ))
    return instance, now, tmp_path


def place_pending(instance):
    trade = instance.executor.place_order(START, "UP", .95, .60, 4.8, "up", 80_000, 30)
    instance.risk_manager.on_trade_placed(trade.reserved)
    instance.pending_trade = trade
    return trade


def test_sweep_retains_fill_and_retries_official_settlement(runtime, monkeypatch):
    instance, now, _ = runtime
    trade = place_pending(instance)
    now[0] += 1
    instance.executor.on_book(START, .58, .59)
    now[0] = END - 3
    bank = instance.risk_manager.state.current_balance
    gamma = AsyncMock(side_effect=[
        {"outcomes": '["Up","Down"]', "outcomePrices": '["0.99","0.01"]'},
        {"outcomes": '["Up","Down"]', "outcomePrices": '["0","1"]'},
    ])
    monkeypatch.setattr(instance.market_finder, "_fetch_event_by_slug", gamma)

    async def sleep(seconds):
        if seconds == 10:
            assert instance.executor.get_trade(START) is trade
            assert instance.risk_manager.state.current_balance == bank
        now[0] += seconds

    monkeypatch.setattr(bot.asyncio, "sleep", sleep)

    async def scenario():
        await instance._tick()
        assert instance.pending_trade is trade
        assert instance.risk_manager.state.current_balance == bank
        now[0] = END
        instance._fetch_market_async = AsyncMock()
        await instance._tick()
        await asyncio.gather(*instance._settlement_tasks.values())
        assert instance.pending_trade is None

    asyncio.run(scenario())
    assert gamma.await_count == 2
    assert trade.outcome == "LOSS" and trade.pnl == pytest.approx(-4.8)


def test_edge_loss_refunds_unfilled_once(runtime, monkeypatch):
    instance, _, _ = runtime
    trade = place_pending(instance)
    monkeypatch.setattr("signal_engine.gate_vs_market", lambda *_, **__: False)
    asyncio.run(instance._evaluate_entry(START, END, 30))
    asyncio.run(instance._cancel_working(trade))
    assert instance.pending_trade is None
    assert instance.risk_manager.state.current_balance == pytest.approx(100)


@pytest.mark.parametrize("reason", ["feed", "book", "kill", "deadline"])
def test_entry_guards(runtime, reason):
    instance, now, directory = runtime
    if reason == "feed":
        instance.price_feed.state.last_update -= 2.01
    elif reason == "book":
        instance.current_window.book_requested_at -= 3.01
        instance.market_finder.refresh_prices = AsyncMock()
    elif reason == "kill":
        (directory / "KILL").touch()
    elif reason == "deadline":
        async def refresh():
            now[0] = END - bot.CONFIG.entry_window_end
            instance.price_feed.state.last_update = now[0]
            instance.current_window.book_requested_at = now[0]
            instance.current_window.book_observed_at = now[0]
        instance._refresh_orderbook_if_stale = refresh
    instance.executor.place_order = Mock()
    asyncio.run(instance._evaluate_entry(START, END, 30))
    instance.executor.place_order.assert_not_called()


@pytest.mark.parametrize("error", [False, True])
def test_failed_placement_keeps_balance(runtime, monkeypatch, error):
    instance, _, _ = runtime
    monkeypatch.setattr("signal_engine.gate_vs_market", lambda *_, **__: True)
    place = Mock(return_value=None, side_effect=RuntimeError("transport") if error else None)
    instance.executor.place_order = place
    for _ in range(bot.CONFIG.max_execution_failures + 1):
        asyncio.run(instance._evaluate_entry(START, END, 30))
    assert place.call_count == bot.CONFIG.max_execution_failures
    assert instance.risk_manager.state.current_balance == 100
    assert instance.pending_trade is None


def test_rollover_clears_market_and_retries_discovery(runtime, monkeypatch):
    instance, now, _ = runtime
    now[0] = END
    new_market = MarketWindow(END, END + 300, "", "", up_token_id="u", down_token_id="d")
    instance.market_finder.find_market = AsyncMock(side_effect=[RuntimeError("retry"), new_market])

    async def sleep(seconds):
        assert seconds == 5
        now[0] += seconds

    monkeypatch.setattr(bot.asyncio, "sleep", sleep)

    async def scenario():
        await instance._on_new_window(END)
        assert instance.current_window is None
        assert instance.price_feed.state.window_open_price == 80_000
        await instance._discovery_task
        assert instance.current_window is new_market

    asyncio.run(scenario())
    assert instance.market_finder.find_market.await_count == 2


def test_restart_restores_halt_and_exposure(runtime):
    instance, now, _ = runtime
    position = place_pending(instance)
    now[0] += 1
    instance.executor.on_book(START, .58, .59)
    instance.risk_manager.on_trade_resolved(False, 0, -bot.CONFIG.max_daily_drawdown)
    restarted = bot.Bot()
    assert not restarted.risk_manager.can_trade()[0]
    assert restarted.executor.has_traded(START)
    assert restarted.executor.get_trade(START).filled_shares == position.shares
    assert restarted.risk_manager.state.current_balance == instance.risk_manager.state.current_balance


def test_live_ack_required_and_startup_disabled(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.delenv("LIVE_TRADING_ACK", raising=False)
    with pytest.raises(ValueError, match="LIVE_TRADING_ACK"):
        config.load_config()
    with pytest.raises(RuntimeError, match="disabled"):
        bot.LiveExecutor()


@pytest.mark.parametrize("labels,prices,winner", [
    ('["Up","Down"]', '["1","0"]', "UP"),
    ('["Up","Down"]', '["0","1"]', "DOWN"),
    ('["Down","Up"]', '["1","0"]', "DOWN"),
    ('["Up","Down"]', '["0.5","0.5"]', None),
    ('["Yes","No"]', '["1","0"]', None),
])
def test_gamma_winner_via_mocked_aiohttp(labels, prices, winner):
    slug = build_slug(START)
    response = AsyncMock(status=200)
    response.json.return_value = [{"markets": [{
        "slug": slug, "outcomes": labels, "outcomePrices": prices,
    }]}]
    context = AsyncMock()
    context.__aenter__.return_value = response
    session = Mock()
    session.get.return_value = context
    assert asyncio.run(MarketFinder(session).fetch_winner(START)) == winner
    assert session.get.call_args.kwargs["params"]["slug"] == slug


def test_token_label_mapping_and_fee():
    finder = MarketFinder()
    market = MarketWindow(START, END, "", "")
    data = {
        "outcomes": '["Down","Up"]', "clobTokenIds": '["d","u"]',
        "orderMinSize": "10", "orderPriceMinTickSize": "0.001",
        "feeSchedule": {"rate": ".072"},
    }
    finder._populate_from_market(market, data)
    assert (market.up_token_id, market.down_token_id) == ("u", "d")
    assert (market.min_shares, market.tick_size) == (10, .001)
    assert finder.taker_fee(100, .5, market.taker_fee_rate) == pytest.approx(1.8)
    invalid = MarketWindow(START, END, "", "")
    finder._populate_from_market(invalid, {**data, "outcomes": '["Yes","No"]'})
    assert invalid.up_token_id is None and invalid.down_token_id is None


def test_capture_uses_best_levels_before_truncation():
    market = MarketInfo("m", build_slug(START), START, "u", "d")
    event = parse_book_frame({
        "event_type": "book", "asset_id": "u", "timestamp": "1800000000000",
        "bids": [{"price": price, "size": "1"} for price in (".30", ".45", ".49")],
        "asks": [{"price": price, "size": "1"} for price in (".70", ".55", ".51")],
    }, registry={"u": market}, n_levels=2)
    assert [level.price for level in event.bids] == [.49, .45]
    assert [level.price for level in event.asks] == [.51, .55]


def test_fresh_entry_reserves_balance(runtime, monkeypatch):
    instance, _, _ = runtime
    monkeypatch.setattr("signal_engine.gate_vs_market", lambda *_, **__: True)
    asyncio.run(instance._evaluate_entry(START, END, 30))
    trade = instance.pending_trade
    assert trade.status == "LIVE"
    assert trade.entry_price == .59
    assert instance.risk_manager.state.current_balance == pytest.approx(100 - trade.reserved)


def test_restart_preserves_partial_refund(runtime):
    instance, _, _ = runtime
    trade = place_pending(instance)
    trade.filled_shares = 3
    asyncio.run(instance._cancel_working(trade))
    restarted = bot.Bot()
    restored = restarted.executor.get_trade(START)
    asyncio.run(restarted._cancel_working(restored))
    assert restored.filled_shares == 3
    assert restored.reserved == pytest.approx(1.8)
    assert restarted.risk_manager.state.current_balance == pytest.approx(98.2)
