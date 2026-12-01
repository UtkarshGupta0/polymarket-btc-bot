"""Main orchestrator loop. Paper mode Phase 3."""
from __future__ import annotations

import asyncio
import logging
import math
import signal
import time
from typing import Optional

from config import CONFIG
from price_feed import PriceFeed
from market_finder import MarketFinder, MarketWindow, get_current_window_start, INTERVAL_5M
from signal_engine import compute_signal
from risk_manager import RiskManager
from executor import LiveExecutor, Trade, build_executor
from trade_logger import TradeLogger
from telegram_alerts import TelegramAlerts

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bot")

SWEEP_SECONDS = 3.0


class Bot:
    def __init__(self) -> None:
        self.price_feed = PriceFeed()
        self.market_finder = MarketFinder()
        self.executor = build_executor()
        self.risk_manager = RiskManager(CONFIG.starting_capital, executor=self.executor)
        self.trade_logger = TradeLogger(CONFIG.starting_capital)
        self.telegram = TelegramAlerts()
        self._risk_pause_alerted = False

        self.last_window_ts: int = 0
        self.current_window: Optional[MarketWindow] = None
        self.pending_trade: Optional[Trade] = None
        self._running = False
        self._discovery_task: asyncio.Task | None = None
        self._settlement_tasks: dict[int, asyncio.Task] = {}
        self._last_reprice_ts: float = 0.0
        self._last_signal_log: float = 0.0
        self._last_day_utc = self.risk_manager.state.day_utc

    # --- lifecycle ---

    async def run(self) -> None:
        self._install_signal_handlers()
        self._running = True
        print("=" * 70)
        print(f"POLYMARKET BTC 5-MIN BOT — mode={CONFIG.trading_mode.upper()}")
        print("=" * 70)
        CONFIG.print_summary()

        self.price_feed.start()
        await self._wait_first_tick(timeout=10.0)

        await self.market_finder.__aenter__()
        await self.telegram.startup(CONFIG.trading_mode, CONFIG.starting_capital)

        # Dashboard at http://127.0.0.1:8787 (override port via DASHBOARD_PORT env)
        import os
        from dashboard import start_dashboard
        dash_runner = None
        try:
            dash_runner = await start_dashboard(
                self, port=int(os.environ.get("DASHBOARD_PORT", 8787))
            )
        except Exception as e:
            logger.warning(f"dashboard failed to start: {e}")

        try:
            await self._trading_loop()
        finally:
            if dash_runner is not None:
                try:
                    await dash_runner.cleanup()
                except Exception:
                    pass
            await self._shutdown()

    async def _wait_first_tick(self, timeout: float) -> None:
        deadline = time.time() + timeout
        while self.price_feed.state.current_price == 0.0 and time.time() < deadline:
            await asyncio.sleep(0.1)
        if self.price_feed.state.current_price == 0.0:
            rest = await self.price_feed.get_current_price_rest()
            if rest is not None:
                self.price_feed.state.current_price = rest
                logger.warning(f"Using REST fallback price ${rest:.2f}")
            else:
                raise RuntimeError("No Binance tick and REST fallback failed. Network issue.")
        logger.info(f"First price: ${self.price_feed.state.current_price:.2f}")

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for s in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(s, self._signal_stop)
            except NotImplementedError:
                pass  # Windows

    def _signal_stop(self) -> None:
        logger.info("Shutdown signal received")
        self._running = False

    async def _shutdown(self) -> None:
        logger.info("Shutting down...")
        tasks = list(self._settlement_tasks.values())
        if self._discovery_task is not None:
            tasks.append(self._discovery_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for trade in self.executor.open_trades():
            await self._cancel_working(trade)
        try:
            await self.market_finder.close()
        except Exception as e:
            logger.warning(f"market_finder close: {e}")
        try:
            await self.price_feed.stop()
        except Exception as e:
            logger.warning(f"price_feed stop: {e}")

        # Write daily summary
        summary_path = None
        try:
            summary_path = self.trade_logger.write_daily_summary(self.risk_manager.state)
        except Exception as e:
            logger.warning(f"daily summary write: {e}")

        summary_text = self.risk_manager.summary()
        try:
            await self.telegram.shutdown(summary_text)
        except Exception as e:
            logger.warning(f"telegram shutdown alert: {e}")
        try:
            await self.telegram.close()
        except Exception as e:
            logger.warning(f"telegram close: {e}")

        print("=" * 70)
        print("FINAL SESSION REPORT")
        print("=" * 70)
        print(summary_text)
        if summary_path:
            print(f"daily summary: {summary_path}")
        print("=" * 70)

    # --- core loop ---

    async def _trading_loop(self) -> None:
        logger.info("Entering trading loop")
        while self._running:
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.exception(f"loop error: {e}")
                await asyncio.sleep(1)

    async def _tick(self) -> None:
        now = time.time()
        current_start = get_current_window_start(now)
        window_end = current_start + INTERVAL_5M

        previous_start = self.last_window_ts
        btc_close = None
        if current_start != previous_start:
            state = self.price_feed.state
            if previous_start + INTERVAL_5M == current_start and 0 <= now - state.last_update <= 2:
                btc_close = state.current_price
            await self._on_new_window(current_start)

        for trade in self.executor.open_trades():
            if trade.window_ts < current_start and trade.window_ts not in self._settlement_tasks:
                diagnostic_close = btc_close if trade.window_ts == previous_start else None
                task = asyncio.create_task(self._settle_after_close(trade, diagnostic_close))
                self._settlement_tasks[trade.window_ts] = task
                task.add_done_callback(self._settlement_finished)

        await self._maybe_rollover_day()
        seconds_remaining = window_end - time.time()
        if self.pending_trade and seconds_remaining > SWEEP_SECONDS:
            await self._refresh_orderbook_if_stale()
        seconds_remaining = window_end - time.time()
        if self.pending_trade and seconds_remaining <= SWEEP_SECONDS:
            await self._cancel_working(self.pending_trade)

        if max(CONFIG.entry_window_end, SWEEP_SECONDS) < seconds_remaining <= CONFIG.entry_window_start:
            now = time.time()
            if now - self._last_reprice_ts >= CONFIG.reprice_interval_sec:
                self._last_reprice_ts = now
                await self._evaluate_entry(current_start, window_end, seconds_remaining)

        await asyncio.sleep(0.5 if seconds_remaining <= 50 else 2.0)

    async def _execute(self, method, *args, **kwargs):
        if isinstance(self.executor, LiveExecutor):
            return await asyncio.to_thread(method, *args, **kwargs)
        return method(*args, **kwargs)

    async def _cancel_working(self, trade: Trade) -> None:
        await self._execute(self.executor.cancel_pending_if_unfilled, trade.window_ts)
        refund = trade.take_refund()
        if refund:
            self.risk_manager.refund(refund, unfilled=not trade.filled_shares)
            logger.info("CANCELLED remainder window=%s filled=%.2f refund=$%.4f",
                        trade.window_ts, trade.filled_shares, refund)
        if self.pending_trade is trade and not trade.working and not trade.filled_shares:
            self.pending_trade = None

    async def _maybe_rollover_day(self) -> None:
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today == self._last_day_utc:
            return
        prev_day_utc = self._last_day_utc
        prev_day_file = prev_day_utc.replace("-", "")
        try:
            path = self.trade_logger.write_daily_summary(
                self.risk_manager.state, day=prev_day_file
            )
            import json as _json
            try:
                summary = _json.loads(path.read_text())
                await self.telegram.daily_summary(summary)
            except Exception as e:
                logger.warning(f"daily telegram: {e}")
        except Exception as e:
            logger.warning(f"daily rollover: {e}")
        self._last_day_utc = today
        self._risk_pause_alerted = False

    async def _on_new_window(self, window_start: int) -> None:
        state = self.price_feed.state
        self.price_feed.set_window_open(state.current_price, window_start)
        self.last_window_ts = window_start
        self.current_window = None
        self.pending_trade = self.executor.pending_trade(window_start)
        self._last_reprice_ts = 0.0

        if self._discovery_task is not None:
            self._discovery_task.cancel()
        self._discovery_task = asyncio.create_task(self._fetch_market_async(window_start))

    async def _fetch_market_async(self, window_start: int) -> None:
        deadline = window_start + INTERVAL_5M - max(CONFIG.entry_window_end, SWEEP_SECONDS)
        while self.last_window_ts == window_start and time.time() < deadline:
            try:
                market = await self.market_finder.find_market(window_start, refresh=True)
                if (market.start_ts == window_start and market.up_token_id and market.down_token_id
                        and self.last_window_ts == window_start and time.time() < deadline):
                    self.current_window = market
                    logger.info("market ready %s tick=%s min_shares=%s", window_start,
                                market.tick_size, market.min_shares)
                    return
            except Exception as error:
                logger.warning("market discovery %s: %s", window_start, error)
            await asyncio.sleep(5)

    async def _refresh_orderbook_if_stale(self) -> None:
        market = self.current_window
        if market is None or time.time() - market.book_requested_at < 0.5:
            return
        active = self.executor.pending_trade(market.start_ts)
        if active is not None and not active.working:
            return
        try:
            await self.market_finder.refresh_prices(market)
        except Exception as error:
            market.book_observed_at = 0.0
            logger.warning("orderbook refresh: %s", error)
            return
        if (market is not self.current_window or not market.book_observed_at
                or market.book_observed_at >= market.end_ts - SWEEP_SECONDS
                or market.book_observed_at - market.book_requested_at > 3):
            return
        if active and not isinstance(self.executor, LiveExecutor):
            ask, bid = (market.up_best_ask, market.up_best_bid) if active.direction == "UP" else (
                market.down_best_ask, market.down_best_bid
            )
            self.executor.on_book(market.start_ts, bid, ask, requested_at=market.book_requested_at,
                                  observed_at=market.book_observed_at)
            if active.filled_shares:
                self.risk_manager.save()
                logger.info("FILLED %s %s @ %.4f", market.start_ts, active.direction, active.entry_price)

    async def _evaluate_entry(
        self, window_start: int, window_end: int, seconds_remaining: float
    ) -> None:
        """One reprice tick: compute signal, fetch book, place/reprice/cancel."""
        from signal_engine import gate_vs_market

        # 1. Risk halt
        can, reason = self.risk_manager.can_trade()
        if not can:
            if not self._risk_pause_alerted and (
                self.risk_manager.state.max_drawdown_hit
                or self.risk_manager.state.consecutive_losses
                   >= CONFIG.max_consecutive_losses
            ):
                self._risk_pause_alerted = True
                asyncio.create_task(self.telegram.risk_paused(reason))
            return

        # 1b. Hour-block gate: skip entry if UTC hour blocked AND no active trade.
        # Active trades bypass so existing positions flow through reprice/cancel logic.
        if CONFIG.trading_hours_block:
            from datetime import datetime, timezone
            if datetime.now(timezone.utc).hour in CONFIG.trading_hours_block:
                if self.executor.pending_trade(window_start) is None:
                    return

        market = self.current_window
        if market is None or market.start_ts != window_start:
            return
        await self._refresh_orderbook_if_stale()
        now = time.time()
        remaining = window_end - now
        can, _ = self.risk_manager.can_trade(
            feed_age=now - self.price_feed.state.last_update,
            book_age=now - min(market.book_requested_at, market.book_observed_at),
        )
        if (not can or market is not self.current_window
                or not max(CONFIG.entry_window_end, SWEEP_SECONDS) < remaining <= CONFIG.entry_window_start):
            return

        signal = compute_signal(self.price_feed.state, window_end)
        if signal is None:
            return
        log_now = now - self._last_signal_log >= 5
        if log_now:
            self._last_signal_log = now
            logger.info("signal | %s", signal.rationale)

        ask_up, ask_down = market.up_best_ask, market.down_best_ask
        if not all(ask is not None and 0 < ask < 1 for ask in (ask_up, ask_down)):
            return
        active = self.executor.pending_trade(window_start)
        edge = gate_vs_market(signal, ask_up=ask_up, ask_down=ask_down)
        if not edge or (active and active.direction != signal.direction):
            if not edge and log_now:
                side_ask = ask_up if signal.direction == "UP" else ask_down
                logger.info("gate blocked: %s conf=%.2f ask=%.2f", signal.direction,
                            signal.confidence, side_ask)
            if active is not None:
                await self._cancel_working(active)
            return

        side_ask, token = (ask_up, market.up_token_id) if signal.direction == "UP" else (
            ask_down, market.down_token_id
        )
        tick = market.tick_size
        target_price = round((math.floor(side_ask / tick + 1e-9) - 1) * tick, 8)
        if target_price <= 0:
            return
        if active is not None:
            if active.filled_shares or abs(active.entry_price - target_price) + 1e-9 < tick:
                return
            await self._cancel_working(active)
            if active.working or active.filled_shares:
                return

        size = self.risk_manager.calculate_position_size(signal.confidence, target_price, market.min_shares)
        if size <= 0:
            return

        now = time.time()
        remaining = window_end - now
        can, _ = self.risk_manager.can_trade(
            feed_age=now - self.price_feed.state.last_update,
            book_age=now - min(market.book_requested_at, market.book_observed_at),
            new_exposure=size,
        )
        if not can or remaining <= max(CONFIG.entry_window_end, SWEEP_SECONDS):
            return
        try:
            trade = await self._execute(
                self.executor.place_order,
                window_ts=window_start,
                direction=signal.direction,
                confidence=signal.confidence,
                entry_price=target_price,
                size_usdc=size,
                token_id=token,
                btc_open=self.price_feed.state.window_open_price,
                seconds_to_close=remaining,
                tick_size=tick,
                min_shares=market.min_shares,
            )
        except Exception:
            logger.exception("order placement failed")
            self.risk_manager.record_execution_failure()
            return
        if trade is None:
            self.risk_manager.record_execution_failure()
            return
        self.pending_trade = trade
        self.risk_manager.on_trade_placed(trade.reserved)
        asyncio.create_task(self.telegram.trade_placed(trade))

    def _settlement_finished(self, task: asyncio.Task) -> None:
        for window_ts, current in list(self._settlement_tasks.items()):
            if current is task:
                del self._settlement_tasks[window_ts]
                break
        if not task.cancelled() and task.exception() is not None:
            logger.error("settlement task failed: %s", task.exception())

    async def _settle_after_close(self, trade: Trade, btc_close: float | None = None) -> None:
        while True:
            await self._cancel_working(trade)
            if not trade.working:
                if not trade.filled_shares:
                    return
                winner = await self.market_finder.fetch_winner(trade.window_ts)
                if winner and self._settle_trade(trade, winner, btc_close):
                    return
            elapsed = time.time() - (trade.window_ts + INTERVAL_5M)
            if elapsed >= 900:
                logger.warning("window %s still awaiting official settlement", trade.window_ts)
            await asyncio.sleep(10 if elapsed < 900 else 60)

    def _settle_trade(self, trade: Trade, winner: str, btc_close: float | None) -> bool:
        resolved = self.executor.resolve_trade(trade.window_ts, winner, btc_close)
        if resolved is None:
            return False
        won = resolved.outcome == "WIN"
        self.executor.forget_window(trade.window_ts)
        self.risk_manager.on_trade_resolved(won, resolved.payout, resolved.pnl)
        resolved.balance_after = round(self.risk_manager.state.current_balance, 4)
        self.trade_logger.log_trade(resolved)
        logger.info("SETTLED %s winner=%s pnl=%+.2f | %s", trade.window_ts, winner,
                    resolved.pnl, self.risk_manager.summary())
        asyncio.create_task(self.telegram.trade_resolved(resolved, self.risk_manager.state))
        if won:
            self._risk_pause_alerted = False
        return True


def main() -> None:
    try:
        asyncio.run(Bot().run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
