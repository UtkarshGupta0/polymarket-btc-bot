"""Risk manager: fractional Kelly sizing + drawdown/streak gates."""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

from config import CONFIG
from executor import MIN_SHARE_SIZE, PaperExecutor

logger = logging.getLogger(__name__)


@dataclass
class RiskState:
    starting_balance: float
    current_balance: float
    daily_start_balance: float
    daily_pnl: float = 0.0
    daily_trades: int = 0
    daily_wins: int = 0
    daily_losses: int = 0
    consecutive_losses: int = 0
    max_drawdown_hit: bool = False
    execution_failures: int = 0
    day_utc: str = ""  # YYYY-MM-DD

    # Session lifetime stats (not reset daily)
    total_trades: int = 0
    total_wins: int = 0
    total_losses: int = 0


class RiskManager:
    def __init__(self, starting_balance: float | None = None, *,
                 executor: PaperExecutor | None = None,
                 state_path: Path | None = None) -> None:
        self.executor = executor
        self._checkpoint_failed = False
        self.state_path = state_path
        if executor is not None and self.state_path is None:
            self.state_path = Path(CONFIG.risk_state_path)
        bal = starting_balance if starting_balance is not None else CONFIG.starting_capital
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.state = RiskState(
            starting_balance=bal,
            current_balance=bal,
            daily_start_balance=bal,
            day_utc=today,
        )

        if self.state_path is not None and self.state_path.exists():
            data = json.loads(self.state_path.read_text())
            restored = RiskState(**data["risk"])
            if self.executor is not None:
                self.executor.restore(data.get("trades", []), data.get("traded_windows", []))
            self.state = restored
            self._maybe_reset_day()

    def save(self) -> None:
        if self.state_path is None:
            return
        data = {"risk": asdict(self.state)}
        if self.executor is not None:
            data.update(self.executor.checkpoint())
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data))
            temporary.replace(self.state_path)
        except OSError:
            self._checkpoint_failed = True
            logger.exception("failed to save runtime risk state")
        else:
            self._checkpoint_failed = False

    def record_execution_failure(self) -> None:
        self._maybe_reset_day()
        self.state.execution_failures += 1
        self.save()

    # --- gating ---

    def _maybe_reset_day(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self.state.day_utc:
            logger.info(
                f"Daily reset {self.state.day_utc} -> {today}. "
                f"Daily PnL was {self.state.daily_pnl:+.2f}, "
                f"trades={self.state.daily_trades} "
                f"wins={self.state.daily_wins} losses={self.state.daily_losses}"
            )
            self.state.day_utc = today
            self.state.daily_start_balance = self.state.current_balance
            self.state.daily_pnl = 0.0
            self.state.daily_trades = 0
            self.state.daily_wins = 0
            self.state.daily_losses = 0
            self.state.consecutive_losses = 0
            self.state.max_drawdown_hit = False
            self.state.execution_failures = 0

    def can_trade(self, *, feed_age: float = 0, book_age: float = 0,
                  new_exposure: float = 0) -> tuple[bool, str]:
        self._maybe_reset_day()
        s = self.state
        if self._checkpoint_failed:
            self.save()
            if self._checkpoint_failed:
                return False, "risk checkpoint unavailable"
        if Path(CONFIG.kill_switch_path).exists():
            return False, "kill switch present"
        if not 0 <= feed_age <= 2 or not 0 <= book_age <= 3:
            return False, "stale market data"
        if s.execution_failures >= CONFIG.max_execution_failures:
            return False, "consecutive execution failures"
        exposure = sum(trade.reserved for trade in self.executor.open_trades()) if self.executor else 0
        if exposure + new_exposure > CONFIG.max_open_exposure + 1e-9:
            return False, "open exposure limit"
        if s.max_drawdown_hit:
            return False, "daily drawdown limit hit"
        if s.daily_pnl <= -CONFIG.max_daily_drawdown:
            s.max_drawdown_hit = True
            self.save()
            return False, f"daily drawdown limit hit (${s.daily_pnl:+.2f})"
        if s.consecutive_losses >= CONFIG.max_consecutive_losses:
            return False, f"consecutive loss streak ({s.consecutive_losses})"
        if s.current_balance <= CONFIG.min_reserve:
            return False, f"balance ${s.current_balance:.2f} at/below reserve"
        return True, "ok"

    # --- sizing ---

    def calculate_position_size(self, confidence: float, entry_price: float,
                                min_shares: float = MIN_SHARE_SIZE) -> float:
        """Returns USDC size for the order. 0 if should skip.

        Quarter-Kelly from trade 1. Explicit skip when Kelly produces
        fewer than MIN_SHARE_SIZE shares at the given entry price (the
        platform would reject the order anyway). The skip is logged at
        DEBUG so operators can see it without noise at INFO.
        """
        if entry_price <= 0 or entry_price >= 1.0:
            return 0.0

        b = (1.0 / entry_price) - 1.0
        if b <= 0:
            return 0.0
        p = confidence
        q = 1.0 - p
        kelly_pct = (b * p - q) / b
        if kelly_pct <= 0:
            return 0.0

        target_pct = kelly_pct * CONFIG.kelly_fraction
        available = max(0.0, self.state.current_balance - CONFIG.min_reserve)
        size = available * target_pct

        if size < CONFIG.min_bet_size:
            return 0.0
        size = min(size, CONFIG.max_bet_size)
        size = round(size, 2)

        effective_shares = math.floor(size / entry_price * 100 + 1e-9) / 100
        if effective_shares < min_shares:
            logger.debug(
                "size too small: kelly=$%.2f produces %.2f shares "
                "< MIN_SHARE_SIZE=%.0f at entry $%.2f (conf=%.2f)",
                size, effective_shares, min_shares, entry_price, confidence,
            )
            return 0.0

        return size

    # --- trade lifecycle ---

    def on_trade_placed(self, cost_usdc: float) -> None:
        self._maybe_reset_day()
        self.state.current_balance -= cost_usdc
        self.state.daily_trades += 1
        self.state.total_trades += 1
        self.state.execution_failures = 0
        self.save()

    def refund(self, amount: float, *, unfilled: bool) -> None:
        self.state.current_balance += amount
        if unfilled:
            self.state.daily_trades = max(0, self.state.daily_trades - 1)
            self.state.total_trades = max(0, self.state.total_trades - 1)
        self.save()

    def on_trade_resolved(
        self, won: bool, payout_usdc: float, pnl: float, skipped: bool = False
    ) -> None:
        self._maybe_reset_day()
        self.state.current_balance += payout_usdc
        self.state.daily_pnl += pnl
        if skipped:
            # Unfilled live order — refund only, do not count as W or L
            self.state.daily_trades = max(0, self.state.daily_trades - 1)
            self.state.total_trades = max(0, self.state.total_trades - 1)
            self.save()
            return
        if won:
            self.state.daily_wins += 1
            self.state.total_wins += 1
            self.state.consecutive_losses = 0
        else:
            self.state.daily_losses += 1
            self.state.total_losses += 1
            self.state.consecutive_losses += 1
        if self.state.daily_pnl <= -CONFIG.max_daily_drawdown:
            self.state.max_drawdown_hit = True
        self.save()

    def summary(self) -> str:
        s = self.state
        wr = (s.daily_wins / s.daily_trades * 100) if s.daily_trades else 0.0
        total_wr = (s.total_wins / s.total_trades * 100) if s.total_trades else 0.0
        return (
            f"bal=${s.current_balance:.2f} "
            f"daily: pnl={s.daily_pnl:+.2f} trades={s.daily_trades} "
            f"W={s.daily_wins} L={s.daily_losses} WR={wr:.0f}% "
            f"streak={s.consecutive_losses}L | "
            f"session: trades={s.total_trades} WR={total_wr:.0f}%"
        )


# --- tests ---

def _run_tests() -> None:
    print("=" * 60)
    print("RISK MANAGER TESTS")
    print("=" * 60)

    rm = RiskManager(starting_balance=100.0)

    # Sizing: confidence high, price well below confidence (positive Kelly)
    size = rm.calculate_position_size(0.92, 0.88)
    print(f"size(conf=0.92, price=0.88) = ${size}")
    assert 0 < size <= CONFIG.max_bet_size

    # Sizing: zero when conf == price (EV = 0)
    size_neutral = rm.calculate_position_size(0.88, 0.88)
    print(f"size(conf=0.88, price=0.88) = ${size_neutral} (EV=0)")
    assert size_neutral == 0

    # Sizing: max bet cap (Kelly is active from trade 1, no setup needed)
    rm2 = RiskManager(starting_balance=1000.0)
    size2 = rm2.calculate_position_size(0.95, 0.90)
    print(f"size(conf=0.95, price=0.90, bal=$1000) = ${size2} (capped at ${CONFIG.max_bet_size})")
    assert size2 == CONFIG.max_bet_size

    # Sizing: negative Kelly (conf < price) -> 0
    size3 = rm.calculate_position_size(0.50, 0.90)
    print(f"size(conf=0.50, price=0.90) = ${size3} (negative Kelly)")
    assert size3 == 0

    # Consecutive loss pause
    rm3 = RiskManager(starting_balance=30.0)
    for i in range(CONFIG.max_consecutive_losses):
        rm3.on_trade_placed(2.0)
        rm3.on_trade_resolved(won=False, payout_usdc=0.0, pnl=-2.0)
    can, reason = rm3.can_trade()
    print(f"after {CONFIG.max_consecutive_losses} losses: can_trade={can} ({reason})")
    assert not can

    # Drawdown pause
    rm4 = RiskManager(starting_balance=30.0)
    rm4.on_trade_placed(CONFIG.max_daily_drawdown + 1)
    rm4.on_trade_resolved(won=False, payout_usdc=0.0, pnl=-(CONFIG.max_daily_drawdown + 1))
    can, reason = rm4.can_trade()
    print(f"after drawdown: can_trade={can} ({reason})")
    assert not can

    # Win resets streak
    rm5 = RiskManager(starting_balance=30.0)
    rm5.on_trade_placed(2.0); rm5.on_trade_resolved(False, 0.0, -2.0)
    rm5.on_trade_placed(2.0); rm5.on_trade_resolved(False, 0.0, -2.0)
    assert rm5.state.consecutive_losses == 2
    rm5.on_trade_placed(2.0); rm5.on_trade_resolved(True, 3.0, 1.0)
    assert rm5.state.consecutive_losses == 0
    print(f"win resets streak OK")

    # Balance at reserve
    rm6 = RiskManager(starting_balance=CONFIG.min_reserve)
    can, reason = rm6.can_trade()
    print(f"balance at reserve: can_trade={can} ({reason})")
    assert not can

    # Sizing: too-small Kelly returns 0 (silent reject -> explicit skip)
    rm_small = RiskManager(starting_balance=30.0)
    size_small = rm_small.calculate_position_size(0.85, 0.80)
    print(f"size(conf=0.85, price=0.80, bal=$30) = ${size_small} (Kelly < MIN_SHARE_SIZE)")
    assert size_small == 0.0, f"expected 0 (too small), got {size_small}"

    print("\nAll risk tests PASS ✓")


if __name__ == "__main__":
    _run_tests()
