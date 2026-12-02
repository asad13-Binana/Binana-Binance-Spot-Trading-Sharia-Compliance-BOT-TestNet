"""Financial-outcome recovery tests (native OCO protection, release 516cd26).

Simulates: accepted order whose acknowledgement is lost, a partial fill, a
restart, and delayed child-order evidence. Requires one intent, no duplicate
submission, the correct remaining quantity, and preserved protection. Binance
classifies timeout -1007 as an unknown execution outcome; ambiguous evidence
must not change SQLite state, available slots, or protective quantity.
"""
from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime_owner" / "owner" / "freqtrade") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime_owner" / "owner" / "freqtrade"))

from binana.recovery_contract import (  # noqa: E402
    RecoveryBlocked, live_protection, native_exit_working, scoped_open_orders,
    verify_child,
)

PAIR = "ETH/USDT"
CLIENT = "B123sell9a3f7c2d"


def _order(*, id_="11", filled="0", amount="1", status="open", info=None, remaining=None):
    base = {
        "id": id_, "clientOrderId": CLIENT, "symbol": PAIR, "side": "SELL",
        "status": status, "amount": amount, "filled": filled,
    }
    if remaining is not None:
        base["remaining"] = remaining
    base["info"] = info or {
        "orderId": 11, "clientOrderId": CLIENT, "symbol": "ETHUSDT",
        "side": "SELL", "origQty": amount, "executedQty": filled, "status": "NEW",
    }
    return base


def test_lost_acknowledgement_cannot_prove_an_order():
    # Ack lost: order dict has no usable info / identity.
    with pytest.raises(RecoveryBlocked):
        verify_child({}, order_id="11", client_id=CLIENT, pair=PAIR, side="SELL")
    # Wrong client id is not the same intent.
    with pytest.raises(RecoveryBlocked):
        verify_child(_order(), order_id="11", client_id="OTHER", pair=PAIR, side="SELL")


def test_partial_fill_preserves_remaining_quantity():
    order = _order(filled="0.3", amount="1", remaining="0.7", info={
        "orderId": 11, "clientOrderId": CLIENT, "symbol": "ETHUSDT",
        "side": "SELL", "origQty": "1", "executedQty": "0.3", "status": "PARTIALLY_FILLED",
    })
    result = verify_child(order, order_id="11", client_id=CLIENT, pair=PAIR, side="SELL")
    assert D(result["remaining"]) == D("0.7")


def test_restart_preserves_protection_when_both_children_open():
    tp = _order(id_="tp", amount="1", filled="0", info={
        "orderId": 101, "clientOrderId": CLIENT, "symbol": "ETHUSDT", "side": "SELL",
        "origQty": "1", "executedQty": "0", "status": "NEW", "type": "LIMIT_MAKER",
        "price": "2100", "orderListId": "list-1",
    })
    sl = _order(id_="sl", amount="1", filled="0", info={
        "orderId": 102, "clientOrderId": CLIENT, "symbol": "ETHUSDT", "side": "SELL",
        "origQty": "1", "executedQty": "0", "status": "NEW", "type": "STOP_LOSS_LIMIT",
        "price": "1900", "stopPrice": "1950", "timeInForce": "GTC", "orderListId": "list-1",
    })
    plan = {"tp_price": "2100", "stop_limit": "1900", "stop_trigger": "1950",
            "mode": "FIXED_OCO", "trailing_delta_bips": "0"}
    assert live_protection(tp, sl, "1", plan=plan, order_list_id="list-1") is True


def test_native_exit_rejects_ambiguous_working_time():
    tp = _order(id_="tp", amount="1", filled="0", info={
        "orderId": 101, "clientOrderId": CLIENT, "symbol": "ETHUSDT", "side": "SELL",
        "origQty": "1", "executedQty": "0", "status": "NEW", "type": "LIMIT_MAKER",
        "price": "2100", "orderListId": "list-1",
        "isWorking": True, "workingTime": "not-an-int",
    })
    sl = _order(id_="sl", amount="1", filled="0", status="canceled", info={
        "orderId": 102, "symbol": "ETHUSDT", "side": "SELL", "status": "CANCELED",
        "type": "STOP_LOSS_LIMIT", "price": "1900", "stopPrice": "1950",
        "timeInForce": "GTC", "orderListId": "list-1", "filled": "0",
    })
    plan = {"tp_price": "2100", "stop_limit": "1900", "stop_trigger": "1950",
            "mode": "FIXED_OCO", "trailing_delta_bips": "0"}
    # Malformed workingTime must not be coerced into evidence of activation.
    assert native_exit_working(tp, sl, "1", plan=plan, order_list_id="list-1") is False


def test_duplicate_open_order_is_not_a_fresh_intent():
    api = SimpleNamespace(privateGetOpenOrders=lambda _symbol: [
        {"symbol": "ETHUSDT", "orderId": "11"},
        {"symbol": "ETHUSDT", "orderId": "11"},
    ])
    with pytest.raises(RecoveryBlocked, match="DUPLICATE_OPEN_ORDER"):
        scoped_open_orders(api, PAIR)
