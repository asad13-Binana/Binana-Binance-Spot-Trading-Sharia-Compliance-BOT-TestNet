"""Offline regressions for the TestNet market and recovery evidence boundaries."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime_owner/owner/freqtrade"))
from binana.canonical_fees import FeeEvidenceError, project, receipt
from binana.market_data import MarketDataService
from binana.recovery_contract import RecoveryBlocked, native_exit_working, verify_child


PAIR = "ADA/USDT"


def snapshot(bids, asks, volume):
    exchange = SimpleNamespace(
        fetch_l2_order_book=lambda *args: {"bids": bids, "asks": asks},
        get_tickers=lambda **kwargs: {PAIR: {"quoteVolume": volume}},
    )
    service = MarketDataService(exchange, "unused", {})
    service._context = lambda pair: ({}, "fresh")
    return service.refresh(PAIR).state


@pytest.mark.parametrize("bids,asks,volume,expected", [
    ([[1, 2000]], [[1.001, 2000]], "2000000", "GOOD"),
    ([[1, 2000]], [[0.999, 2000]], "2000000", "UNKNOWN"),
    ([[1, 2000]], [[1, 2000]], "2000000", "UNKNOWN"),
    ([[1, "Infinity"]], [[1.001, 2000]], "2000000", "UNKNOWN"),
    ([[1, 2000], [.9, -1]], [[1.001, 2000]], "2000000", "UNKNOWN"),
    ([[1, 2000], [1.002, 1]], [[1.001, 2000]], "2000000", "UNKNOWN"),
    ([[1, 2000], [1, 2000]], [[1.001, 2000]], "2000000", "UNKNOWN"),
    ([[1, 2000]], [[1.001, 2000]], "Infinity", "UNKNOWN"),
])
def test_snapshot_validates_entire_observed_book(bids, asks, volume, expected):
    assert snapshot(bids, asks, volume) == expected


@pytest.mark.parametrize("age,accepted", [(0, True), (20, True), (-.1, False), (21, False),
                                          (float("-inf"), False), (float("nan"), False)])
def test_cache_age(monkeypatch, age, accepted):
    monkeypatch.setattr("binana.market_data.time", lambda: 1000)
    service = MarketDataService(None, "unused", {})
    service.cache[PAIR] = SimpleNamespace(created_ts=1000-age)
    assert (service.get(PAIR) is not None) == accepted


@pytest.mark.parametrize("stamp,expected", [(123, True), (-1, False), (None, False), (True, False),
                                           (123.5, False), ("123", False), (-.5, False)])
def test_native_working_evidence(stamp, expected):
    tp = dict(status="canceled", filled=0, info=dict(type="LIMIT_MAKER", orderListId=1,
              price="1.02", status="CANCELED"))
    sl = dict(status="open", amount=10, filled=0, info=dict(type="STOP_LOSS_LIMIT", timeInForce="GTC",
              orderListId=1, price=".97", stopPrice=".98", status="NEW", isWorking=True, workingTime=stamp))
    plan = dict(mode="FIXED_OCO", tp_price="1.02", stop_limit=".97", stop_trigger=".98")
    assert native_exit_working(tp, sl, 10, plan=plan, order_list_id=1) == expected


@pytest.mark.parametrize("status,filled", [("closed", 0), ("closed", 9), ("open", 10)])
def test_normalized_child_quantity_without_raw_status(status, filled):
    order = dict(id="1", symbol=PAIR, clientOrderId="child", side="sell", status=status,
                 amount="10", filled=filled, cost=filled, info={})
    with pytest.raises(RecoveryBlocked, match="STATUS_QUANTITY"):
        verify_child(order, order_id=1, client_id="child", pair=PAIR)


@pytest.mark.parametrize("amount,filled,executed", [("0","0","0"), ("10","11","11"),
                                                    ("10","10","10.000000001")])
def test_overfill_rejected_at_receipt_and_replay(amount, filled, executed):
    order = dict(id="1", clientOrderId="child", symbol=PAIR, side="buy", amount=amount,
                 filled=filled, cost=executed, timestamp=123)
    execution = dict(id="2", order="1", symbol=PAIR, side="buy", amount=executed, cost=executed,
                     timestamp=123, fee=dict(currency="USDT", cost=0))
    with pytest.raises(FeeEvidenceError):
        receipt(PAIR, order, [execution] if executed != "0" else [])
    fill = dict(id="2", quantity=executed, quote=executed, base_fee="0", quote_fee="0",
                fees={}, timestamp="123")
    saved = dict(schema_version=1, orders={"1": dict(side="buy",amount=amount,fills={"2": fill})})
    canonical = SimpleNamespace(order_id="1", ft_order_side="buy", safe_filled=filled, cost=executed)
    with pytest.raises(FeeEvidenceError):
        project(saved, [canonical])


def test_missing_positive_fill_at_absolute_tolerance():
    order = dict(id="1", clientOrderId="child", symbol=PAIR, side="buy", amount="1e-8",
                 filled="1e-8", cost="1e-8", timestamp=123)
    with pytest.raises(FeeEvidenceError, match="EXECUTION_QUANTITY_INCOMPLETE"):
        receipt(PAIR, order, [])
    saved = dict(schema_version=1, orders={"1": dict(side="buy", amount="1e-8", fills={})})
    canonical = SimpleNamespace(order_id="1", ft_order_side="buy", safe_filled="1e-8", cost="1e-8")
    with pytest.raises(FeeEvidenceError, match="EXECUTION_QUANTITY_INCOMPLETE"):
        project(saved, [canonical])
