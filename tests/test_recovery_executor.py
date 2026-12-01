import pytest

from executor import PaperExecutor


def place(executor):
    return executor.place_order(300, "UP", .9, .60, 6, "up", 80000, 30)


def test_paper_trade_through_and_reprice():
    executor = PaperExecutor()
    trade = place(executor)
    assert trade.status == "LIVE"
    executor.on_book(300, .58, .60)
    assert trade.filled_shares == 0
    executor.on_book(300, .58, .59)
    assert trade.filled_shares == trade.shares
    assert trade.fill_price == .60
    assert trade.filled_at >= trade.placed_at
    assert executor.reprice(300, .61) is None


def test_partial_cancel_refunds_once():
    executor = PaperExecutor()
    trade = place(executor)
    trade.filled_shares = 4
    executor.cancel_pending_if_unfilled(300)
    assert trade.take_refund() == pytest.approx(3.6)
    assert trade.take_refund() == 0
    assert executor.get_trade(300) is trade
    assert executor.resolve_trade(300, "UP").payout == 4


def test_live_lowercase_partial_and_cancel_confirmation():
    from unittest.mock import Mock

    from executor import LiveExecutor

    executor = object.__new__(LiveExecutor)
    PaperExecutor.__init__(executor)
    executor.client = Mock()
    executor._OrderArgs = Mock()
    executor._OrderType = Mock()
    executor._BUY = "BUY"
    executor.client.post_order.return_value = {"success": True, "status": "live", "orderID": "id"}
    trade = place(executor)
    executor.client.post_order.assert_called_once_with(
        executor.client.create_order.return_value, executor._OrderType.GTC, post_only=True
    )
    executor.client.get_order.return_value = {"status": "delayed", "size_matched": "4"}
    assert executor.refresh_trade_status(300).status == "DELAYED"
    assert trade.filled_shares == 4
    assert executor.reprice(300, .61) is None
    executor.client.cancel.return_value = {"canceled": [], "not_canceled": {"id": "pending"}}
    executor.cancel_pending_if_unfilled(300)
    assert trade.take_refund() == 0
    executor.client.cancel.return_value = {"canceled": ["id"]}
    executor.client.get_order.side_effect = [
        {"status": "unmatched", "size_matched": "4"},
        {"status": "canceled", "size_matched": "5"},
    ]
    executor.cancel_pending_if_unfilled(300)
    assert trade.status == "CANCELLED"
    assert trade.filled_shares == 5
    assert trade.take_refund() == pytest.approx(3)
    assert trade.take_refund() == 0


def test_matched_status_accounts_full_size():
    from executor import LiveExecutor

    trade = place(PaperExecutor())
    LiveExecutor._apply_status(trade, {"status": "matched", "size_matched": "10"})
    assert trade.status == "FILLED"
    assert trade.filled_shares == trade.shares


def test_preplacement_book_does_not_fill():
    executor = PaperExecutor()
    trade = place(executor)
    executor.on_book(300, .55, .56, requested_at=trade.placed_at - 1,
                     observed_at=trade.placed_at + 1)
    assert trade.filled_shares == 0
