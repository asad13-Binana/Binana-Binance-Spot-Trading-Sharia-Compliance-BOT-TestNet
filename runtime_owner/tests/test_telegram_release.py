import ast
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
import time
import unittest


def load(name):
    path=Path(__file__).resolve().parents[1]/'runtime-fixes/telegram/runtime_stable_panel.py'
    tree=ast.parse(path.read_text(encoding='utf-8'))
    function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
    namespace={'time':time}
    exec(compile(ast.Module(body=[function],type_ignores=[]),str(path),'exec'),namespace)
    return namespace[name]


class TelegramRelease(unittest.TestCase):
    def test_polling_starts_even_if_canonical_database_is_missing(self):
        main = load('main')
        base = SimpleNamespace(OWNER='fixture', main=Mock())
        handler_names = (
            'send_fixed _deliver_sidecar_notifications_with_buttons handle_message _custom_route '
            '_custom_confirm_action register_commands _notification_outbox _notification_delivery_loop '
            '_rpc_lifecycle_loop _canonical_lifecycle_loop _protection_monitor_loop '
            '_freqtrade_log_monitor_loop _strategy_journal_notice_loop show_panel'
        ).split()
        deps = {name: Mock() for name in handler_names}
        thread = Mock()
        seed = Mock(side_effect=sqlite3.OperationalError('fixture database unavailable'))
        main.__globals__.update(deps, base=base, threading=SimpleNamespace(Thread=thread),
                                _seed_current_trade_history=seed)
        main()
        base.main.assert_called_once_with()
        seed.assert_not_called()
        self.assertEqual(sum(call.kwargs['target'] is deps['_canonical_lifecycle_loop']
                             for call in thread.call_args_list), 1)

    def test_background_reader_retries_missing_database_and_delivers_wal_fill_once(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'owner.sqlite'
            connect = sqlite3.connect
            writer = None
            queued, audits = Mock(), Mock()
            seed = load('_seed_current_trade_history')
            seed.__globals__.update(_append_normalized_lifecycle=lambda event:event,
                                    _format_rpc_notice=lambda event:'fixture', _queue_notification=queued)
            loop = load('_canonical_lifecycle_loop')
            waits = []
            def wait(seconds):
                nonlocal writer
                waits.append(seconds)
                if len(waits) == 1:
                    self.assertFalse(path.exists())
                    writer = connect(path)
                    self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
                    writer.execute('PRAGMA wal_autocheckpoint=0')
                    writer.executescript("""
                        CREATE TABLE trades(id,pair,enter_tag,open_rate,realized_profit,fee_open,fee_close);
                        CREATE TABLE orders(id,ft_trade_id,filled,ft_is_open,ft_order_side,order_id);
                        INSERT INTO trades VALUES(1,'ADA/USDT','s',1,0,0,0);
                        INSERT INTO orders VALUES(1,1,2,0,'buy','17');
                    """)
                if len(waits) == 3:
                    raise StopIteration
            def read_only(filename, **kwargs):
                self.assertEqual(filename, 'file:/app/shared/freqtrade/binana-owner.sqlite?mode=ro')
                self.assertTrue(kwargs['uri'])
                return connect(path.as_uri() + '?mode=ro', **kwargs)
            loop.__globals__.update(_seed_current_trade_history=seed, base=SimpleNamespace(audit=audits),
                                    time=SimpleNamespace(time=lambda:100, sleep=wait))
            try:
                with patch.object(sqlite3, 'connect', side_effect=read_only), self.assertRaises(StopIteration):
                    loop()
            finally:
                if writer is not None:
                    writer.close()
            self.assertEqual(waits, [3,3,3])
            audits.assert_called_once_with('canonical_lifecycle_monitor_error', severity='WARNING',
                                          details={'error_type':'OperationalError'})
            queued.assert_called_once()
            self.assertEqual(queued.call_args.args[0]['order_id'], '17')

    def test_incomplete_lifecycle_always_blocks_resume(self):
        check=load('_resume_blockers_from_state')
        state={'cfg':{'state':'paused'},'ext':{'available':True,'incidents':[],'intents':[],'protection':[]},
               'market':{'status':'fresh','stream':{'connected':True,'probation_complete':True}},
               'sidecar':{'order_authority':False,'exchange_credentials_present':False},
               'telegram':{'ok':True},'code_marker':{'verified':True,'controlled_lifecycle_verified':False}}
        self.assertIn('controlled_lifecycle_unverified',check(**state))


if __name__=='__main__':
    unittest.main()
