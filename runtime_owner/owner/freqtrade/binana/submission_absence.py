"""Fresh read-only absence proof for a replacement OCO, never an entry."""
import json
from math import isfinite
from time import time

from .binance_order_lists import BinanceOrderLists, OrderListUnknown
from .recovery_contract import RecoveryBlocked, dec, exact_order_not_found, exchange_id, scoped_open_orders
from .environment import package_environment


def explicit_absence(error, *, order_list=False):
    # Binance documents -2013 for an order lookup. A missing list or the
    # outcome of a previous submission cannot be established from this code.
    return not order_list and exact_order_not_found(error)


def verify_absent_replacement(manager, generation, pair, *, require_record=True,
                              require_empty_symbol=True):
    if (str(manager.config.get('binana', {}).get('environment', '')).lower() != package_environment()
            or generation.get('mode') not in {'FIXED_OCO', 'TRAILING_OCO'}
            or int(generation.get('generation', 0)) <= 1 or generation.get('pair') != pair
            or generation.get('working_client_id')
            or any(generation.get(key) for key in ('order_list_id', 'working_order_id',
                                                   'tp_order_id', 'sl_order_id'))):
        raise RecoveryBlocked('REPLACEMENT_ABSENCE_IDENTITY_UNVERIFIED')
    ids = [generation.get(key) for key in ('list_client_id', 'tp_client_id', 'sl_client_id')]
    if not all(isinstance(cid, str) and cid.strip() for cid in ids) or len(set(ids)) != 3:
        raise RecoveryBlocked('REPLACEMENT_ABSENCE_CLIENT_IDS_INCOMPLETE')
    if require_record:
        payload = json.loads(generation.get('payload_json') or '{}')
        stamp = payload.get('verified_absent_at')
        if (type(stamp) not in (int, float) or not isfinite(stamp) or not 0 < stamp <= time() + 5
                or payload.get('list_client_id') != ids[0]):
            raise RecoveryBlocked('REPLACEMENT_ABSENCE_RECORD_UNVERIFIED')
    try:
        report = manager.order_lists.query_list(list_client_id=ids[0])
    except Exception as exc:
        raise RecoveryBlocked('REPLACEMENT_LIST_ABSENCE_UNVERIFIED') from exc
    if not isinstance(report, dict) or report.get('listOrderStatus') != 'ALL_DONE':
        raise RecoveryBlocked('REPLACEMENT_LIST_NOT_TERMINAL')
    try:
        known = BinanceOrderLists._extract_ids(report, list_client_id=ids[0], working_client_id=None,
                                               tp_client_id=ids[1], sl_client_id=ids[2], pair=pair)
    except OrderListUnknown as exc:
        raise RecoveryBlocked('REPLACEMENT_CHILD_IDENTITY_UNVERIFIED') from exc
    child_ids = {known.tp_order_id, known.sl_order_id}
    for cid, oid in zip(ids[1:], (known.tp_order_id, known.sl_order_id)):
        symbol = pair.replace('/', '')
        row = manager.exchange._api.privateGetOrder({'symbol': symbol, 'origClientOrderId': cid})
        if (not isinstance(row, dict) or row.get('symbol') != symbol or row.get('clientOrderId') != cid
                or exchange_id(row.get('orderId')) != oid or exchange_id(row.get('orderListId')) != known.order_list_id
                or row.get('side') != 'SELL' or row.get('status') not in {'CANCELED', 'EXPIRED', 'REJECTED', 'EXPIRED_IN_MATCH'}
                or dec(row.get('executedQty')) != 0 or dec(row.get('cummulativeQuoteQty')) != 0):
            raise RecoveryBlocked('REPLACEMENT_CHILD_OUTCOME_UNVERIFIED')
        if manager._record_order_trades(intent_id=generation['intent_id'], pair=pair, order_id=oid, side='SELL') != 0:
            raise RecoveryBlocked('REPLACEMENT_HAS_EXECUTIONS')
    if any(str(row['order_id']) in child_ids for row in manager.store.fill_rows(generation['intent_id'], canonical_only=False)):
        raise RecoveryBlocked('REPLACEMENT_HAS_PERSISTED_FILLS')
    opened = scoped_open_orders(manager.exchange._api, pair)
    if (require_empty_symbol and opened) or any(row['id'] in child_ids for row in opened):
        raise RecoveryBlocked('REPLACEMENT_OPEN_ORDER_EXISTS')
    return {'verified_absent_at': time(), 'scope_id': manager.scope_id,
            'generation': generation['generation'], 'list_client_id': ids[0],
            'tp_client_id': ids[1], 'sl_client_id': ids[2]}
