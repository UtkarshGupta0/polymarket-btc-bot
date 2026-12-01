"""Paper execution and the disabled live SDK adapter."""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Optional

from config import CONFIG

logger = logging.getLogger(__name__)

MIN_SHARE_SIZE = 5.0  # Polymarket CLOB minimum


@dataclass
class Trade:
    window_ts: int
    placed_at: float              # unix ts
    time_iso: str                 # ISO-8601 UTC
    direction: str                # "UP" or "DOWN"
    confidence: float
    entry_price: float            # 0.01 - 0.95
    size_usdc: float              # money at risk
    shares: float                 # size_usdc / entry_price
    token_id: str
    seconds_to_close_at_entry: float
    btc_open: float
    mode: str                     # "paper" or "live"

    # Resolved
    status: str = "PLACED"        # PLACED | FILLED | WIN | LOSS | REJECTED | CANCELLED
    btc_close: Optional[float] = None
    outcome: Optional[str] = None # "WIN" | "LOSS"
    pnl: Optional[float] = None
    payout: Optional[float] = None
    delta_pct: Optional[float] = None
    balance_after: Optional[float] = None
    order_id: Optional[str] = None

    filled_shares: float = 0.0
    filled_at: Optional[float] = None
    fill_price: Optional[float] = None
    refund_taken: bool = False
    tick_size: float = .01
    min_shares: float = MIN_SHARE_SIZE

    @property
    def working(self) -> bool:
        return self.status in ("LIVE", "PLACED", "DELAYED", "UNMATCHED")

    @property
    def reserved(self) -> float:
        shares = self.filled_shares if self.refund_taken else self.shares
        return shares * self.entry_price

    def take_refund(self) -> float:
        if self.working or self.refund_taken:
            return 0.0
        self.refund_taken = True
        return (self.shares - self.filled_shares) * self.entry_price

    def to_dict(self) -> dict:
        return asdict(self)


class PaperExecutor:
    """Simulated resting orders filled by a post-placement book observation."""

    def __init__(self) -> None:
        self._traded_windows: set[int] = set()
        self._active_trades: dict[int, Trade] = {}

    def has_traded(self, window_ts: int) -> bool:
        return window_ts in self._traded_windows

    def get_trade(self, window_ts: int) -> Optional[Trade]:
        return self._active_trades.get(window_ts)

    def place_order(
        self,
        window_ts: int,
        direction: str,
        confidence: float,
        entry_price: float,
        size_usdc: float,
        token_id: str,
        btc_open: float,
        seconds_to_close: float,
        tick_size: float = .01,
        min_shares: float = MIN_SHARE_SIZE,
    ) -> Optional[Trade]:
        if window_ts in self._traded_windows:
            logger.warning(f"[paper] already traded window {window_ts}, skipping")
            return None

        entry_price = round(entry_price, 8)
        if entry_price <= 0 or entry_price >= 1.0:
            logger.warning(f"[paper] invalid entry_price {entry_price}")
            return None

        shares = math.floor(size_usdc / entry_price * 100 + 1e-9) / 100
        if shares < min_shares:
            logger.info(
                f"[paper] shares {shares:.2f} < min {min_shares}, "
                f"(size=${size_usdc:.2f} price=${entry_price}). Skipping."
            )
            return None

        now = time.time()
        trade = Trade(
            window_ts=window_ts,
            placed_at=now,
            time_iso=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            direction=direction,
            confidence=confidence,
            entry_price=entry_price,
            size_usdc=round(size_usdc, 2),
            shares=shares,
            token_id=token_id,
            seconds_to_close_at_entry=round(seconds_to_close, 1),
            btc_open=btc_open,
            mode="paper",
            status="LIVE",
            tick_size=tick_size,
            min_shares=min_shares,
        )
        self._traded_windows.add(window_ts)
        self._active_trades[window_ts] = trade
        logger.info(
            f"[paper] PLACED window={window_ts} {direction} "
            f"@ ${entry_price} size=${trade.size_usdc} shares={shares} "
            f"conf={confidence:.2f} T-{seconds_to_close:.0f}s"
        )
        return trade

    def pending_trade(self, window_ts: int) -> Optional[Trade]:
        return self._active_trades.get(window_ts)

    def on_book(self, window_ts: int, best_bid: float | None,
                best_ask: float | None, *, requested_at: float | None = None,
                observed_at: float | None = None) -> None:
        trade = self.get_trade(window_ts)
        if trade is None or not trade.working or best_ask is None:
            return
        observed_at = time.time() if observed_at is None else observed_at
        requested_at = observed_at if requested_at is None else requested_at
        if requested_at <= trade.placed_at:
            return
        if 0 < best_ask <= trade.entry_price - trade.tick_size + 1e-9:
            trade.filled_shares = trade.shares
            trade.filled_at = observed_at
            trade.fill_price = trade.entry_price
            trade.status = "FILLED"

    def reprice(self, window_ts: int, new_price: float) -> Optional[Trade]:
        old = self.get_trade(window_ts)
        if old is None or old.filled_shares or not old.working:
            return None
        self.cancel_pending_if_unfilled(window_ts)
        if old.working or old.filled_shares:
            return None
        replacement = self.place_order(
            window_ts, old.direction, old.confidence, new_price, old.size_usdc,
            old.token_id, old.btc_open, old.seconds_to_close_at_entry, old.tick_size, old.min_shares,
        )
        return replacement

    def resolve_trade(self, window_ts: int, winner: str | None = None,
                      btc_close: float | None = None) -> Optional[Trade]:
        trade = self.get_trade(window_ts)
        # Historical replay supplies its own close after applying its fillability rule.
        historical_replay = (
            trade is not None and trade.mode == "paper"
            and winner is None and btc_close is not None
        )
        if historical_replay and trade.outcome is None:
            winner = "UP" if btc_close >= trade.btc_open else "DOWN"
            trade.filled_shares = trade.shares
            trade.status = "FILLED"
        if (trade is None or trade.outcome is not None or trade.working or not trade.filled_shares
                or winner not in ("UP", "DOWN")):
            return None
        trade.status = trade.outcome = "WIN" if trade.direction == winner else "LOSS"
        trade.payout = trade.filled_shares if trade.outcome == "WIN" else 0.0
        cost = trade.filled_shares * trade.entry_price
        if historical_replay:
            cost = trade.size_usdc
        trade.pnl = trade.payout - cost
        trade.btc_close = btc_close
        if btc_close is not None and trade.btc_open:
            trade.delta_pct = (btc_close - trade.btc_open) / trade.btc_open
        return trade

    def cancel_pending_if_unfilled(self, window_ts: int) -> None:
        trade = self.get_trade(window_ts)
        if trade is not None and trade.working:
            trade.status = "CANCELLED"
            self._drop_unfilled(trade)

    def _drop_unfilled(self, trade: Trade) -> None:
        if not trade.working and not trade.filled_shares:
            self._traded_windows.discard(trade.window_ts)
            self.forget_window(trade.window_ts)

    def open_trades(self) -> list[Trade]:
        return list(self._active_trades.values())

    def restore(self, trades: list[dict], traded_windows: list[int]) -> None:
        self._active_trades = {data["window_ts"]: Trade(**data) for data in trades}
        self._traded_windows = set(traded_windows)

    def checkpoint(self) -> dict:
        return {"trades": [trade.to_dict() for trade in self.open_trades()],
                "traded_windows": sorted(self._traded_windows)}

    def forget_window(self, window_ts: int) -> None:
        """Remove trade from active map (after logging). Keep dedup set."""
        self._active_trades.pop(window_ts, None)


class LiveExecutor(PaperExecutor):
    """Real orders via py-clob-client. MAKER ONLY (OrderType.GTC)."""

    def __init__(self) -> None:
        raise RuntimeError("Live execution is disabled during runtime recovery")

    def on_book(self, window_ts: int, best_bid: float | None,
                best_ask: float | None, **kwargs) -> None:
        # Only authenticated status can establish a live fill.
        pass

    # --- balance ---

    def get_usdc_balance(self) -> Optional[float]:
        try:
            params = self._BalanceAllowanceParams(
                asset_type=self._AssetType.COLLATERAL)
            resp = self.client.get_balance_allowance(params)
            # balance in wei (6 decimals for USDC)
            bal = resp.get("balance") if isinstance(resp, dict) else None
            if bal is None:
                return None
            return int(bal) / 1_000_000
        except Exception as e:
            logger.warning(f"get_balance_allowance error: {e}")
            return None

    # --- order placement ---

    def place_order(
        self,
        window_ts: int,
        direction: str,
        confidence: float,
        entry_price: float,
        size_usdc: float,
        token_id: str,
        btc_open: float,
        seconds_to_close: float,
        tick_size: float = .01,
        min_shares: float = MIN_SHARE_SIZE,
    ) -> Optional[Trade]:
        if window_ts in self._traded_windows:
            logger.warning(f"[live] already traded window {window_ts}, skipping")
            return None

        entry_price = round(entry_price, 8)
        if entry_price <= 0 or entry_price >= 1.0:
            logger.warning(f"[live] invalid entry_price {entry_price}")
            return None

        shares = math.floor(size_usdc / entry_price * 100 + 1e-9) / 100
        if shares < min_shares:
            logger.info(
                f"[live] shares {shares:.2f} < min {min_shares}; skip"
            )
            return None

        try:
            order_args = self._OrderArgs(
                price=entry_price,
                size=shares,
                side=self._BUY,
                token_id=token_id,
            )
            signed = self.client.create_order(order_args)
            resp = self.client.post_order(signed, self._OrderType.GTC, post_only=True)
        except Exception as e:
            logger.error(f"[live] order placement failed: {e}")
            return None

        if not isinstance(resp, dict) or not resp.get("success", True):
            return None
        order_id = resp.get("orderID") or resp.get("order_id")
        status = str(resp.get("status") or "live").upper()
        if not order_id or status in ("REJECTED", "FAILED", "CANCELED", "CANCELLED"):
            return None

        now = time.time()
        trade = Trade(
            window_ts=window_ts,
            placed_at=now,
            time_iso=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            direction=direction,
            confidence=confidence,
            entry_price=entry_price,
            size_usdc=round(size_usdc, 2),
            shares=shares,
            token_id=token_id,
            seconds_to_close_at_entry=round(seconds_to_close, 1),
            btc_open=btc_open,
            mode="live",
            status="LIVE",
            tick_size=tick_size,
            min_shares=min_shares,
            order_id=order_id,
        )
        self._traded_windows.add(window_ts)
        self._active_trades[window_ts] = trade
        self._apply_status(trade, resp)
        logger.info(
            f"[live] PLACED window={window_ts} {direction} @ ${entry_price} "
            f"shares={shares} order_id={order_id} status={status}"
        )
        return trade

    # --- order status ---

    def check_order(self, order_id: str) -> Optional[dict]:
        try:
            return self.client.get_order(order_id)
        except Exception as e:
            logger.warning(f"[live] get_order {order_id} error: {e}")
            return None

    @staticmethod
    def _apply_status(trade: Trade, info: dict) -> None:
        if not trade.working:
            return
        status = str(info.get("status", "")).upper()
        try:
            matched = float(info["size_matched"])
        except (KeyError, TypeError, ValueError):
            matched = None
        if matched is not None:
            if not math.isfinite(matched) or not trade.filled_shares <= matched <= trade.shares:
                return
            if matched > trade.filled_shares:
                trade.filled_at = time.time()
                trade.fill_price = trade.entry_price
                trade.filled_shares = matched
        if trade.filled_shares == trade.shares:
            trade.status = "FILLED"
        elif status in ("CANCELED", "CANCELLED", "EXPIRED") and matched is not None:
            trade.status = "CANCELLED"
        elif status in ("LIVE", "DELAYED", "UNMATCHED"):
            trade.status = status

    def refresh_trade_status(self, window_ts: int) -> Optional[Trade]:
        trade = self.get_trade(window_ts)
        if trade is not None and trade.order_id and trade.working:
            info = self.check_order(trade.order_id)
            if isinstance(info, dict):
                self._apply_status(trade, info)
        return trade

    def cancel_order(self, order_id: str) -> bool:
        try:
            response = self.client.cancel(order_id)
            return isinstance(response, dict) and order_id in (response.get("canceled") or [])
        except Exception as e:
            logger.warning(f"[live] cancel {order_id} error: {e}")
            return False

    def cancel_pending_if_unfilled(self, window_ts: int) -> None:
        trade = self.refresh_trade_status(window_ts)
        if trade is None or not trade.order_id:
            return
        if trade.working and self.cancel_order(trade.order_id):
            self.refresh_trade_status(window_ts)
        self._drop_unfilled(trade)


def build_executor():
    if CONFIG.trading_mode == "live":
        return LiveExecutor()
    return PaperExecutor()
