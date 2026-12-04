"""A terminal exchange list permits ID reuse; local ownership must prevent it.

The simulator owns an independent accepted-order ledger. It deliberately accepts
the same client IDs again after a completed list, as Binance documents. No
network, account or real trading operation is used.
"""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from types import SimpleNamespace
import sqlite3
import unittest

from freqtrade.binana.binance_order_lists import BinanceOrderLists
from freqtrade.binana.execution_manager import (
    AdmissionRejected, BinanaExecutionManager, PreparedAdmission,
)
from freqtrade.binana.state_store import StateStore


class CompletedListExchange:
    def __init__(self):
        self.accepted = []
        self.lock = Lock()
        self.entered = Event()
        self.release = Event()
        self.release.set()
        self.timeout_after_accept = False

    def publicGetExchangeInfo(self, params):
        return {'symbols': [{'symbol': params['symbol'], 'status': 'TRADING',
            'ocoAllowed': True, 'otoAllowed': True, 'filters': [
                {'filterType': 'PRICE_FILTER', 'minPrice': '.0001',
                 'maxPrice': '1000', 'tickSize': '.0001'},
                {'filterType': 'LOT_SIZE', 'minQty': '.01',
                 'maxQty': '1000000', 'stepSize': '.01'},
                {'filterType': 'NOTIONAL', 'minNotional': '.1',
                 'maxNotional': '1000000000'},
            ]}]}

    def privateGetMyFilters(self, params):
        return {'symbolFilters': [], 'exchangeFilters': [], 'assetFilters': []}

    def privateGetOpenOrders(self, params):
        return []

    def privateGetOpenOrderList(self):
        return []

    def privatePostOrderListOtoco(self, params):
        with self.lock:
            number = len(self.accepted) + 1
            self.accepted.append(dict(params))
        self.entered.set()
        if number == 1 and not self.release.wait(5):
            raise TimeoutError('simulated exchange wait exceeded')
        if self.timeout_after_accept:
            raise TimeoutError('accepted and completed before connection failed')
        return {'orderListId': number, 'listClientOrderId': params['listClientOrderId'],
            'symbol': params['symbol'], 'listOrderStatus': 'ALL_DONE', 'orders': [
            {'orderId': number * 10, 'clientOrderId': params['workingClientOrderId']},
            {'orderId': number * 10 + 1, 'clientOrderId': params['pendingAboveClientOrderId']},
            {'orderId': number * 10 + 2, 'clientOrderId': params['pendingBelowClientOrderId']}],
            'orderReports': [{'orderId': number * 10,
                'clientOrderId': params['workingClientOrderId'], 'status': 'FILLED',
                'executedQty': params['workingQuantity'],
                'origQty': params['workingQuantity'], 'price': params['workingPrice'],
                'cummulativeQuoteQty': str(Decimal(params['workingQuantity']) *
                                          Decimal(params['workingPrice']))}]}

    def privateGetOrderList(self, params):
        raise TimeoutError('exchange read unavailable')


def coordinator(path, exchange):
    manager = BinanaExecutionManager.__new__(BinanaExecutionManager)
    manager.store = StateStore(path)
    manager.scope_id = 'binance-testnet|fixture|epoch'
    manager.config = {'binana': {'normal_stop_fraction': '.01',
        'defensive_stop_fraction': '.006', 'fixed_target_fraction': '.015',
        'stop_limit_buffer_fraction': '.0015'}}
    manager.order_lists = BinanceOrderLists(exchange)
    manager._quantity_step = lambda pair: Decimal('.01')
    manager._tick_size = lambda pair: Decimal('.0001')
    # Commission evidence is a separate admission prerequisite in this fixture.
    manager.entry_commission_reserve = lambda pair: Decimal('.002')
    manager.prepared = {'ADA/USDT': PreparedAdmission('intent', 'ADA/USDT', '3',
        'NORMAL', SimpleNamespace(current=lambda: True, covers_buy=lambda price, quantity: True), 'registry', Decimal('250'))}
    return manager


class EntrySubmissionOnce(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.sqlite'
        self.exchange = CompletedListExchange()
        self.manager = coordinator(self.path, self.exchange)
        self.manager.store.put_intent(intent_id='intent', pair='ADA/USDT', signal_id='3',
            halal_allowed=True, registry_sha256='registry', nominal_usdt='250', state='RESERVED')

    @staticmethod
    def submit(manager):
        return manager.submit_entry(pair='ADA/USDT', amount=10, rate=1, enter_tag='3')

    def test_fok_limit_counts_only_executable_asks(self):
        from freqtrade.binana.market_data import MarketSnapshot
        from time import time, monotonic
        from dataclasses import replace
        prepared = self.manager.prepared['ADA/USDT']
        snapshot = MarketSnapshot('ADA/USDT', time(), 'GOOD', '99.9', '100', '10',
            '5000', '5000', '1', '1', '2000000', '.7', '100', 'fresh', 'fixture',
            valid_until=time()+5, monotonic_deadline=monotonic()+5)
        snapshot = replace(snapshot, asks=((Decimal(100), Decimal(1)),
                                          (Decimal('100.01'), Decimal(1)),
                                          (Decimal('100.02'), Decimal(10))))
        self.manager.prepared['ADA/USDT'] = replace(prepared, market=snapshot)
        self.assertTrue(snapshot.covers_buy(Decimal('100.01'), Decimal(2)))
        self.assertFalse(snapshot.covers_buy(Decimal(100), Decimal('2.5')))
        with self.assertRaisesRegex(AdmissionRejected, 'FOK_LIMIT_DEPTH_INSUFFICIENT'):
            self.manager.submit_entry(pair='ADA/USDT', amount=2.5, rate=100, enter_tag='3')
        self.assertEqual(self.exchange.accepted, [])
        self.assertEqual(self.manager.store.get_intent('intent')['state'], 'CLOSED_NO_FILL')

    def test_final_price_quote_can_revoke_earlier_fok_liquidity(self):
        from dataclasses import replace
        from time import monotonic, time
        from freqtrade.binana.market_data import MarketSnapshot
        pair = 'ADA/USDT'
        admitted = MarketSnapshot(pair, time(), 'GOOD', '.999', '1', '10', '5000',
            '5000', '1', '1', '2000000', '.7', '100', 'fresh', 'fixture',
            valid_until=time() + 5, monotonic_deadline=monotonic() + 5,
            asks=((Decimal(1), Decimal(100)),))
        quoted = replace(admitted, asks=((Decimal(1), Decimal(1)), (Decimal('1.001'), Decimal(100))))
        self.manager.prepared[pair] = replace(self.manager.prepared[pair], market=admitted)
        self.manager.market_data = SimpleNamespace(refresh=lambda *args, **kwargs: quoted)
        rate, _, _ = self.manager.entry_parameters(pair, 10)
        with self.assertRaisesRegex(AdmissionRejected, 'FOK_LIMIT_DEPTH_INSUFFICIENT'):
            self.manager.submit_entry(pair=pair, amount=10, rate=rate, enter_tag='3')
        self.assertEqual(self.exchange.accepted, [])
        self.assertEqual(self.manager.store.get_intent('intent')['state'], 'CLOSED_NO_FILL')

    def test_expired_admission_after_preflight_never_sends_order(self):
        market = self.manager.prepared['ADA/USDT'].market
        original = self.manager.order_lists.preflight
        market.current = lambda: market.current_after_read
        market.current_after_read = True
        # The callback registered before preflight must observe the later expiry.
        def expiring(*args, **kwargs):
            result = original(*args, **kwargs)
            market.current_after_read = False
            return result
        self.manager.order_lists.preflight = expiring
        with self.assertRaisesRegex(AdmissionRejected, 'ENTRY_PREFLIGHT_REJECTED'):
            self.submit(self.manager)
        self.assertEqual(self.exchange.accepted, [])
        self.assertEqual(self.manager.store.get_intent('intent')['state'], 'CLOSED_NO_FILL')

    def test_completed_list_cannot_submit_same_unbound_intent_again(self):
        self.assertEqual(self.submit(self.manager)['status'], 'closed')
        try:
            self.submit(self.manager)
        except Exception as exc:
            rejection = exc
        else:
            rejection = None
        self.assertEqual(len(self.exchange.accepted), 1)
        self.assertIsInstance(rejection, AdmissionRejected)
        self.assertEqual(str(rejection), 'ENTRY_SUBMISSION_ALREADY_CLAIMED')
        self.assertEqual(self.manager.store.occupied_count(), 1)

    def test_separate_coordinators_race_for_one_durable_submission(self):
        other = coordinator(self.path, self.exchange)
        self.exchange.release.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.submit, self.manager)
            self.assertTrue(self.exchange.entered.wait(3))
            try:
                try:
                    self.submit(other)
                except Exception as exc:
                    rejection = exc
                else:
                    rejection = None
            finally:
                self.exchange.release.set()
            # Capture the first result after releasing its barrier even when the
            # buggy second call caused a durable identity conflict.
            try:
                first_result = first.result(timeout=5)
            except Exception:
                first_result = None
        self.assertEqual(len(self.exchange.accepted), 1)
        self.assertIsInstance(rejection, AdmissionRejected)
        self.assertEqual(str(rejection), 'ENTRY_SUBMISSION_ALREADY_CLAIMED')
        self.assertEqual(first_result['status'], 'closed')

    def test_accepted_timeout_never_authorizes_second_post(self):
        self.exchange.timeout_after_accept = True
        with self.assertRaisesRegex(AdmissionRejected, 'ENTRY_SUBMISSION_UNKNOWN'):
            self.submit(self.manager)
        try:
            self.submit(self.manager)
        except Exception as exc:
            rejection = exc
        else:
            rejection = None
        self.assertEqual(len(self.exchange.accepted), 1)
        self.assertIsInstance(rejection, AdmissionRejected)
        self.assertEqual(str(rejection), 'ENTRY_SUBMISSION_ALREADY_CLAIMED')
        self.assertTrue(self.manager.store.has_blockers())

    def test_interrupted_submission_claim_leaves_no_partial_generation(self):
        with self.manager.store._connect() as connection:
            connection.execute("""CREATE TRIGGER interrupt_entry_claim
                BEFORE UPDATE OF state ON intents WHEN NEW.state='ENTRY_PENDING'
                BEGIN SELECT RAISE(ABORT, 'simulated claim interruption'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.submit(self.manager)
        self.assertEqual(self.exchange.accepted, [])
        self.assertIsNone(self.manager.store.latest_generation('intent'))
        self.assertEqual(self.manager.store.get_intent('intent')['state'], 'RESERVED')

    def test_self_trade_prevention_expiry_is_terminal_in_direct_ack(self):
        response = {'orderReports': [{'orderId': 42, 'clientOrderId': 'owned',
                    'status': 'EXPIRED_IN_MATCH', 'executedQty': '0'}]}
        order = self.manager._working_ccxt_order(response, 'owned', 'ADA/USDT',
                                               Decimal('10'), Decimal('1'))
        self.assertEqual(order['status'], 'expired')


if __name__ == '__main__':
    unittest.main()
