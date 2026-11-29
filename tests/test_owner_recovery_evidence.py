"""Offline evidence for ambiguous Binance recovery responses."""
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime_owner/owner/freqtrade"))
from binana.binance_order_lists import BinanceOrderLists, OrderListError, OrderListUnknown
from binana.execution_manager import AdmissionRejected, BinanaExecutionManager
from binana.protection_plan import provisional_plan
from binana.recovery_contract import RecoveryBlocked, live_protection, scoped_open_orders, verify_child


@pytest.mark.parametrize("raw", [None, {}, [{"symbol": "XUSDT", "orderId": 1}]])
def test_open_snapshot_preserves_raw_shape_and_scope(raw):
    api = SimpleNamespace(privateGetOpenOrders=Mock(return_value=raw))
    with pytest.raises(RecoveryBlocked):
        scoped_open_orders(api, "ADA/USDT")


@pytest.mark.parametrize("raw", [None, {}, [{"id": 91, "symbol": "XUSDT", "orderId": 111}]])
def test_empty_normalized_trades_cannot_prove_zero(raw):
    manager = BinanaExecutionManager.__new__(BinanaExecutionManager)
    manager.exchange = SimpleNamespace(_api=SimpleNamespace(
        fetch_my_trades=Mock(return_value=[]), privateGetMyTrades=Mock(return_value=raw)))
    with pytest.raises(AdmissionRejected):
        manager._record_order_trades(intent_id="i", pair="ADA/USDT", order_id="111", side="BUY")


def test_different_order_trade_cannot_be_discarded_as_zero():
    manager = BinanaExecutionManager.__new__(BinanaExecutionManager)
    manager.exchange = SimpleNamespace(_api=SimpleNamespace(fetch_my_trades=Mock(
        return_value=[{"id": "7", "order": "888"}])))
    with pytest.raises(AdmissionRejected):
        manager._record_order_trades(intent_id="i", pair="ADA/USDT", order_id="111", side="BUY")


@pytest.mark.parametrize("cost", ["60", "-1"])
def test_raw_and_normalized_quote_must_support_zero(cost):
    order = dict(id="1", clientOrderId="w", symbol="ADA/USDT", side="buy", status="expired",
                 amount=1, filled=0, cost=0, info={"executedQty":"0", "cummulativeQuoteQty":cost})
    with pytest.raises(RecoveryBlocked):
        verify_child(order, order_id="1", client_id="w", pair="ADA/USDT", side="buy")


def test_trailing_delta_cannot_round_fraction_down():
    common = dict(status="open", amount=1, filled=0)
    tp = dict(common, info=dict(status="NEW", type="LIMIT_MAKER", orderListId=0, price="102"))
    sl = dict(common, info=dict(status="NEW", type="STOP_LOSS", orderListId=0, trailingDelta=70.5))
    with pytest.raises(RecoveryBlocked):
        live_protection(tp, sl, "1", plan=dict(mode="TRAILING_OCO",tp_price="102",trailing_delta_bips=70),
                        order_list_id=0)


@pytest.mark.parametrize("status", ["FILLED", "filled", "UNRECOGNIZED"])
def test_working_ack_must_have_a_known_status_and_match_claimed_quantity(status):
    row = dict(clientOrderId="w", orderId=10, status=status, origQty="10", executedQty="10",
               cummulativeQuoteQty="100", price="10")
    with pytest.raises(AdmissionRejected):
        BinanaExecutionManager._working_ccxt_order({"orderReports":[row]}, "w", "ADA/USDT",
                                                   Decimal("2"), Decimal("10"))


def test_zero_numeric_list_id_can_be_queried():
    api = SimpleNamespace(privateGetOrderList=Mock(return_value={}))
    BinanceOrderLists(api).query_list(order_list_id=0)
    assert str(api.privateGetOrderList.call_args.args[0]["orderListId"]) == "0"


def test_conflicting_reports_cannot_acknowledge_a_list():
    response = dict(symbol="ADAUSDT", listClientOrderId="l", orderListId=0,
                    orders=[dict(orderId=1,clientOrderId="t"), dict(orderId=2,clientOrderId="s")],
                    orderReports=[dict(orderId=3,clientOrderId="s")])
    with pytest.raises(OrderListUnknown):
        BinanceOrderLists._extract_ids(response,list_client_id="l",working_client_id=None,
                                      tp_client_id="t",sl_client_id="s",pair="ADA/USDT")


@pytest.mark.parametrize("rule", [
    {"minQty":"-2","maxQty":"10","stepSize":"-1"},
    {"minQty":"1","maxQty":"10","stepSize":"0"},
])
def test_invalid_lot_rule_blocks_preflight(rule):
    with pytest.raises(OrderListError):
        BinanceOrderLists(None)._validate_quantity(2,rule,"stop")


def test_promotion_cannot_use_non_integral_generation():
    from binana.protection_plan import ProtectionPlanError, trailing_plan
    plan = provisional_plan(intent_id="i",pair="ADA/USDT",quantity=1,entry_limit=100,tick_size=".01",
        target_fraction=".03",stop_fraction=".02",stop_limit_buffer_fraction=".001")
    with pytest.raises(ProtectionPlanError):
        trailing_plan(plan,market_price=105,trailing_delta_bips=70,min_bips=10,max_bips=1000,generation=2.2)


@pytest.mark.parametrize(("status", "normalized", "filled"), [
    ("FILLED", "closed", "0"), ("NEW", "open", "1"), ("PARTIALLY_FILLED", "open", "2"),
])
def test_child_status_and_fill_quantity_must_agree(status, normalized, filled):
    order = dict(id="1",clientOrderId="w",symbol="ADA/USDT",side="buy",status=normalized,
                 amount="2",filled=filled,cost=filled,info={"status":status})
    with pytest.raises(RecoveryBlocked):
        verify_child(order,order_id="1",client_id="w",pair="ADA/USDT",side="buy")


def test_repeat_of_a_child_inside_one_ack_array_is_ambiguous():
    tp = dict(orderId=1,clientOrderId="t")
    response = dict(symbol="ADAUSDT",listClientOrderId="l",orderListId=0,
                    orders=[tp,tp,dict(orderId=2,clientOrderId="s")])
    with pytest.raises(OrderListUnknown):
        BinanceOrderLists._extract_ids(response,list_client_id="l",working_client_id=None,
                                      tp_client_id="t",sl_client_id="s",pair="ADA/USDT")


def test_missing_lot_field_is_not_a_disabled_bound():
    with pytest.raises(OrderListError):
        BinanceOrderLists(None)._validate_quantity(2,{"maxQty":"10","stepSize":"1"},"stop")


def test_market_stop_rejects_conflicting_lot_filters():
    manager = BinanaExecutionManager.__new__(BinanaExecutionManager)
    lot = dict(filterType="LOT_SIZE",minQty="1",maxQty="10",stepSize="1")
    market = dict(filterType="MARKET_LOT_SIZE",minQty="0",maxQty="0",stepSize="0")
    minimum = dict(filterType="MIN_NOTIONAL",minNotional="0",applyToMarket=False)
    with pytest.raises(RecoveryBlocked):
        manager._operator_market_quantity("ADA/USDT",Decimal("2"),
            [dict(lot,minQty="5"),lot,market,minimum], Decimal("1"))
