"""Verified residual arithmetic and exchange protection evidence. No order transport."""
import json
from decimal import Decimal, InvalidOperation

TERMINAL = frozenset({"closed", "canceled", "cancelled", "expired", "rejected"})
LIVE = frozenset({"open"})
class RecoveryBlocked(RuntimeError):
    pass

def dec(value):
    try:
        x = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise RecoveryBlocked("INVALID_NUMERIC_EVIDENCE") from exc
    if not x.is_finite():
        raise RecoveryBlocked("NON_FINITE_QUANTITY")
    return x

def residual_quantity(original, sold, canonical, step):
    original, sold, canonical, step = map(dec, (original, sold, canonical, step))
    if min(original, sold, canonical) < 0 or step <= 0:
        raise RecoveryBlocked("INVALID_RESIDUAL_BASIS")
    if sold > original + canonical:
        raise RecoveryBlocked("SELL_EXCEEDS_OWNERSHIP")
    residual = min(max(Decimal(0), original - sold), canonical)
    return (residual // step) * step

def recovery_boundary_action(price, stop_trigger, tp_price):
    """Classify recovery when a position has no surviving protection."""
    px, stop, tp = dec(price), dec(stop_trigger), dec(tp_price)
    if px <= 0 or not 0 < stop < tp:
        raise RecoveryBlocked("INVALID_RECOVERY_PRICE_GEOMETRY")
    if px <= stop:
        return "STOP_EXIT"
    if px >= tp:
        return "TARGET_EXIT"
    return "REPROTECT"

def recovery_protection_quantity(original, sold, canonical, price, filters):
    """Return the safest executable recovery quantity after ownership is verified.

    The immutable protection basis may intentionally reserve one quantity step below
    canonical ownership.  If that reserve-derived residual is no longer executable
    while the verified canonical remainder is executable, protect the canonical
    rounded remainder instead of leaving material owned assets unprotected.
    """
    f = indexed_filters(filters)
    if "LOT_SIZE" not in f:
        raise RecoveryBlocked("LOT_SIZE_UNAVAILABLE")
    step = dec(f["LOT_SIZE"]["stepSize"])
    canonical_ok, canonical_rounded = executable_quantity(canonical, price, filters)
    if not canonical_ok:
        return None
    reserved = residual_quantity(original, sold, canonical, step)
    reserved_ok, reserved_rounded = executable_quantity(reserved, price, filters)
    return reserved_rounded if reserved_ok else canonical_rounded

def exchange_id(value):
    """Binance LONG identifiers may be zero. Reject flags, fractions and sentinels."""
    if type(value) is int and value >= 0:
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return str(int(value))
    raise RecoveryBlocked("INVALID_EXCHANGE_ID")


def scoped_open_orders(api, pair):
    """Preserve the distinction between an empty array and an unknown raw response."""
    symbol = pair.replace("/", "")
    rows = api.privateGetOpenOrders({"symbol": symbol})
    if not isinstance(rows, list):
        raise RecoveryBlocked("OPEN_ORDERS_SNAPSHOT_UNAVAILABLE")
    orders = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("symbol") != symbol:
            raise RecoveryBlocked("OPEN_ORDERS_SCOPE_MISMATCH")
        oid = exchange_id(row.get("orderId"))
        if oid in seen:
            raise RecoveryBlocked("DUPLICATE_OPEN_ORDER")
        seen.add(oid)
        orders.append({**row, "id": oid})
    return orders


def verify_child(order, *, order_id, client_id, pair, side="sell"):
    if not isinstance(order, dict):
        raise RecoveryBlocked("CHILD_UNAVAILABLE")
    info = order.get("info") or {}
    if exchange_id(order.get("id")) != exchange_id(order_id):
        raise RecoveryBlocked("CHILD_ID_MISMATCH")
    actual_client = order.get("clientOrderId") or info.get("clientOrderId")
    if not actual_client or actual_client != client_id:
        raise RecoveryBlocked("CHILD_CLIENT_MISMATCH")
    if order.get("symbol") != pair or order.get("side") != side:
        raise RecoveryBlocked("CHILD_SCOPE_MISMATCH")
    if order.get("status") not in TERMINAL | LIVE:
        raise RecoveryBlocked("CHILD_STATUS_UNKNOWN")
    filled, amount = dec(order.get("filled")), dec(order.get("amount"))
    if amount <= 0 or not 0 <= filled <= amount:
        raise RecoveryBlocked("CHILD_QUANTITY_INVALID")
    if (order["status"] == "closed" and filled != amount) or (order["status"] == "open" and filled == amount):
        raise RecoveryBlocked("CHILD_STATUS_QUANTITY_MISMATCH")
    if order.get("remaining") is not None and dec(order["remaining"]) != amount - filled:
        raise RecoveryBlocked("CHILD_REMAINING_MISMATCH")
    if order.get("cost") is not None:
        cost = dec(order["cost"])
        if cost < 0 or (cost == 0) != (filled == 0):
            raise RecoveryBlocked("CHILD_COST_MISMATCH")
    if info.get("clientOrderId", client_id) != client_id or (
            info.get("orderId") is not None and exchange_id(info["orderId"]) != exchange_id(order_id)):
        raise RecoveryBlocked("CHILD_RAW_IDENTITY_MISMATCH")
    if info.get("symbol", pair.replace("/", "")) != pair.replace("/", "") or (
            info.get("side", side.upper()) != side.upper()):
        raise RecoveryBlocked("CHILD_RAW_SCOPE_MISMATCH")
    for field, expected in (("origQty", amount), ("executedQty", filled)):
        if info.get(field) is not None and dec(info[field]) != expected:
            raise RecoveryBlocked("CHILD_RAW_QUANTITY_MISMATCH")
    if "cummulativeQuoteQty" in info:
        raw_cost = dec(info["cummulativeQuoteQty"])
        if raw_cost < 0 or (raw_cost == 0) != (filled == 0) or (
                order.get("cost") is not None and dec(order["cost"]) != raw_cost):
            raise RecoveryBlocked("CHILD_RAW_COST_MISMATCH")
    if info.get("status") is not None:
        states = {"NEW": "open", "PENDING_NEW": "open", "PARTIALLY_FILLED": "open",
                  "FILLED": "closed", "CANCELED": "canceled", "REJECTED": "rejected",
                  "EXPIRED": "expired", "EXPIRED_IN_MATCH": "expired"}
        raw_status = info["status"]
        if states.get(raw_status) != order["status"].replace("cancelled", "canceled"):
            raise RecoveryBlocked("CHILD_RAW_STATUS_MISMATCH")
        if ((raw_status in {"NEW", "PENDING_NEW"} and filled != 0)
                or (raw_status == "PARTIALLY_FILLED" and not 0 < filled < amount)
                or (raw_status == "FILLED" and filled != amount)):
            raise RecoveryBlocked("CHILD_STATUS_QUANTITY_MISMATCH")
    return order

def _protection_geometry(tp, sl, plan, order_list_id):
    above, below = tp.get('info') or {}, sl.get('info') or {}
    if above.get('type') != 'LIMIT_MAKER' or below.get('type') not in {'STOP_LOSS','STOP_LOSS_LIMIT'}:
        raise RecoveryBlocked('PROTECTION_CHILD_TYPE_MISMATCH')
    if above.get('orderListId') is None or str(above['orderListId']) != str(below.get('orderListId')):
        raise RecoveryBlocked('PROTECTION_CHILD_LIST_MISMATCH')
    if order_list_id is not None and str(above['orderListId']) != str(order_list_id):
        raise RecoveryBlocked('PROTECTION_PLAN_LIST_MISMATCH')
    if not isinstance(plan, dict):
        raise RecoveryBlocked('DURABLE_PROTECTION_PLAN_UNAVAILABLE')
    if dec(above.get('price')) != dec(plan.get('tp_price')):
        raise RecoveryBlocked('PROTECTION_TP_PRICE_MISMATCH')
    if plan.get('mode') == 'FIXED_OCO':
        if (below.get('type') != 'STOP_LOSS_LIMIT' or below.get('timeInForce') != 'GTC'
                or dec(below.get('price')) != dec(plan.get('stop_limit'))
                or dec(below.get('stopPrice')) != dec(plan.get('stop_trigger'))):
            raise RecoveryBlocked('PROTECTION_STOP_GEOMETRY_MISMATCH')
    elif plan.get('mode') == 'TRAILING_OCO':
        delta = dec(below.get('trailingDelta'))
        if (below.get('type') != 'STOP_LOSS' or delta <= 0 or delta != delta.to_integral_value()
                or delta != dec(plan.get('trailing_delta_bips'))
                or dec(below.get('stopPrice',0)) != 0):
            raise RecoveryBlocked('PROTECTION_TRAILING_GEOMETRY_MISMATCH')
    else:
        raise RecoveryBlocked('PROTECTION_PLAN_MODE_UNKNOWN')


def native_exit_working(tp, sl, quantity, *, plan=None, order_list_id=None):
    """Recognize only an authenticated working exit after native OCO activation.

    A canceled sibling alone is not evidence of activation. Require raw working
    state plus a stop trigger or an actual TP fill, exact geometry and remaining
    ownership. Never cancel the surviving child to repair an ambiguous snapshot.
    """
    rows=[('tp',tp,sl),('sl',sl,tp)]
    matches=[(role,active,other) for role,active,other in rows
             if active.get('status')=='open' and other.get('status') in {'canceled','cancelled'}]
    if len(matches)!=1:
        return False
    role,active,other=matches[0]
    _protection_geometry(tp,sl,plan,order_list_id)
    raw=active.get('info') or {}; inactive=other.get('info') or {}
    if (raw.get('status') not in {'NEW','PARTIALLY_FILLED'} or inactive.get('status')!='CANCELED'
            or raw.get('isWorking') is not True
            or type(raw.get('workingTime')) is not int or raw['workingTime'] < 0
            or dec(other.get('filled',0))!=0):
        return False
    if role=='tp' and dec(active.get('filled',0))<=0:
        return False
    q=dec(quantity)
    return q>0 and dec(active.get('amount',0))-dec(active.get('filled',0))==q


def live_protection(tp, sl, quantity, *, plan=None, order_list_id=None):
    if tp.get("status") != "open" or sl.get("status") != "open":
        return False
    _protection_geometry(tp,sl,plan,order_list_id)
    q = dec(quantity)
    # Fresh protection must be complete; any simultaneous fill is reconciled next.
    return q > 0 and all(
        child["info"].get("status") in {"NEW", "PARTIALLY_FILLED"}
        and dec(child.get("filled")) >= 0 and dec(child.get("amount")) - dec(child["filled"]) == q
        and (child.get("remaining") is None or dec(child["remaining"]) == q)
        for child in (tp, sl))


def indexed_filters(filters):
    if not isinstance(filters, list):
        raise RecoveryBlocked("EXECUTION_FILTERS_UNAVAILABLE")
    result = {}
    for row in filters:
        kind = row.get("filterType") if isinstance(row, dict) else None
        if not isinstance(kind, str) or not kind or kind in result:
            raise RecoveryBlocked("INVALID_OR_DUPLICATE_FILTER")
        result[kind] = row
    return result


def classify_executability(quantity, price, filters):
    """Return an explicit execution classification plus rounded quantity."""
    f = indexed_filters(filters)
    if "LOT_SIZE" not in f or not ({"NOTIONAL", "MIN_NOTIONAL"} & f.keys()):
        raise RecoveryBlocked("EXECUTION_FILTERS_UNAVAILABLE")
    lot = f["LOT_SIZE"]; q, px = dec(quantity), dec(price)
    step, low, high = (dec(lot.get(field)) for field in ("stepSize", "minQty", "maxQty"))
    minimums = [dec(f[key].get("minNotional")) for key in ("MIN_NOTIONAL", "NOTIONAL") if key in f]
    maximum = dec(f["NOTIONAL"].get("maxNotional")) if "NOTIONAL" in f else None
    if (step <= 0 or px <= 0 or q < 0 or low < 0 or high <= 0 or low > high
            or min(minimums) < 0 or (maximum is not None and (maximum <= 0 or maximum < max(minimums)))):
        raise RecoveryBlocked("INVALID_EXECUTION_FILTER")
    rounded = (q // step) * step
    if rounded == 0 or rounded < low:
        return "NON_EXECUTABLE_DUST_MIN_QTY", rounded
    if rounded * px < max(minimums):
        return "NON_EXECUTABLE_DUST_MIN_NOTIONAL", rounded
    if rounded > high:
        raise RecoveryBlocked("QUANTITY_ABOVE_MAX")
    if maximum is not None and rounded * px > maximum:
        raise RecoveryBlocked("NOTIONAL_ABOVE_MAX")
    return "EXECUTABLE", rounded

def protectable_quantity(original, sold, canonical, price, filters):
    """Protection quantity is reserve-aware and distinct from canonical ownership."""
    return recovery_protection_quantity(original, sold, canonical, price, filters)

def exact_order_not_found(error):
    if isinstance(error, (TimeoutError, ConnectionError)):
        return False
    # CCXT prefixes Binance's top-level response with the exchange id.
    text = str(error).strip().removeprefix("binance ").strip()
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return False
    return (isinstance(payload, dict) and type(payload.get("code")) is int
            and payload["code"] == -2013 and payload.get("msg") == "Order does not exist.")


def order_history_state(error_text, *, testnet):
    """Map TestNet's missing historical order response to an explicit recovery state."""
    if testnet and exact_order_not_found(error_text):
        return "ORDER_HISTORY_UNAVAILABLE"
    return None

def executable_quantity(quantity, price, filters):
    """Compatibility wrapper around explicit execution classification."""
    state, rounded = classify_executability(quantity, price, filters)
    return state == "EXECUTABLE", rounded
