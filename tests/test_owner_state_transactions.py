"""Offline invariants across independent connections to the owner state store."""
import importlib.util
import multiprocessing
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "runtime_owner/owner/freqtrade/binana/state_store.py"
spec = importlib.util.spec_from_file_location("owner_state_under_test", SOURCE)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def reserve(store, intent, pair):
    store.put_intent(intent_id=intent, pair=pair, signal_id=intent, halal_allowed=True,
                     registry_sha256="fixture", nominal_usdt="10")


def claim(store, intent, pair):
    ids = {role + "_client_id": intent + role for role in ("list", "working", "tp", "sl")}
    return store.claim_entry_submission(intent_id=intent, pair=pair, ids=ids,
                                        expected_qty="2", payload={"plan": {"quantity": "2"}})


@pytest.mark.parametrize("second_pair", ["AAA/USDT", "BBB/USDT"])
def test_distinct_reserved_intents_cannot_both_claim_while_unreconciled(tmp_path, second_pair):
    db = tmp_path / "owner.sqlite"
    workers = (module.StateStore(db), module.StateStore(db))
    pairs = ("AAA/USDT", second_pair)
    for index, store in enumerate(workers):
        reserve(store, str(index), pairs[index])
    barrier = Barrier(2)

    def run(index):
        barrier.wait(timeout=10)
        return claim(workers[index], str(index), pairs[index])

    with ThreadPoolExecutor(2) as executor:
        winners = list(executor.map(run, range(2)))
    assert sorted(winners) == [False, True]
    win = winners.index(True)
    workers[win].finalize_entry_no_fill(str(win))
    assert claim(workers[1 - win], str(1 - win), pairs[1 - win])


@pytest.mark.parametrize("late", [False, True])
def test_confirmed_fill_cannot_coexist_with_unblocked_no_fill(tmp_path, late):
    db = tmp_path / "owner.sqlite"
    store = module.StateStore(db)
    reserve(store, "a", "AAA/USDT")
    assert claim(store, "a", "AAA/USDT")
    if late:
        store.finalize_entry_no_fill("a")
        assert not store.has_blockers()
    other = module.StateStore(db)
    other.record_fill(fill_key="one", exchange_trade_id="1", scope_id="scope", intent_id="a",
                      pair="AAA/USDT", order_id="5", side="BUY", base_qty="1",
                      quote_qty="5", average_price="5")
    if not late:
        with pytest.raises((RuntimeError, ValueError)):
            store.finalize_entry_no_fill("a")
    assert other.has_blockers()
    assert other.get_intent("a")["state"] != "CLOSED_NO_FILL"
    assert other.generation("a", 1)["status"] != "CLOSED_NO_FILL"
    assert len(other.fill_rows("a")) == 1


def test_foreign_keys_apply_on_every_new_connection(tmp_path):
    store = module.StateStore(tmp_path / "owner.sqlite")
    for _ in range(2):
        with store._connect() as connection:
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        store.bind_order_identity(scope_id="scope", intent_id="missing", generation=1,
                                  pair="AAA/USDT", role="WORKING", client_id="w", order_id="1")


def _claim_in_process(db, intent, barrier, replies):
    store = module.StateStore(db)
    barrier.wait(timeout=20)
    replies.put(claim(store, intent, "AAA/USDT"))


def test_two_owner_processes_cannot_claim_unreconciled_entries(tmp_path):
    db = tmp_path / "owner.sqlite"
    store = module.StateStore(db)
    for intent in ("a", "b"):
        reserve(store, intent, "AAA/USDT")
    ctx = multiprocessing.get_context("spawn")
    barrier, replies = ctx.Barrier(2), ctx.Queue()
    workers = [ctx.Process(target=_claim_in_process, args=(db, intent, barrier, replies))
               for intent in ("a", "b")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)
        assert worker.exitcode == 0
    assert sorted([replies.get(timeout=5), replies.get(timeout=5)]) == [False, True]
    replies.close()
    replies.join_thread()


def test_existing_orphan_blocks_admission_and_preserves_evidence(tmp_path):
    db = tmp_path / "legacy.sqlite"
    store = module.StateStore(db)
    reserve(store, "valid", "AAA/USDT")
    # Model a historical writer whose connections did not enable foreign_keys.
    with sqlite3.connect(db) as old:
        old.execute("PRAGMA foreign_keys=OFF")
        old.execute("""INSERT INTO order_identity
            (scope_id,intent_id,generation,pair,role,order_id,client_id,created_ts)
            VALUES ('scope','orphan',1,'AAA/USDT','WORKING','20','w',1)""")
    reopened = module.StateStore(db)
    assert not claim(reopened, "valid", "AAA/USDT")
    assert any(row["code"] == "SQLITE_FOREIGN_KEY_INTEGRITY" for row in reopened.unresolved())
    with reopened._connect() as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchone() is not None


def test_restart_reopens_historical_positive_fill_on_terminal_no_fill(tmp_path):
    db = tmp_path / "history.sqlite"
    store = module.StateStore(db)
    reserve(store, "a", "AAA/USDT")
    assert claim(store, "a", "AAA/USDT")
    store.record_fill(fill_key="trade", exchange_trade_id="1", scope_id="scope", intent_id="a",
                      pair="AAA/USDT", order_id="5", side="BUY", base_qty="1",
                      quote_qty="5", average_price="5")
    with sqlite3.connect(db) as old:
        old.execute("UPDATE intents SET state='CLOSED_NO_FILL' WHERE intent_id='a'")
        old.execute("UPDATE protection SET status='CLOSED_NO_FILL' WHERE intent_id='a'")
    reopened = module.StateStore(db)
    assert reopened.has_blockers()
    assert reopened.get_intent("a")["state"] == "UNKNOWN"
    assert reopened.generation("a", 1)["status"] == "VERIFICATION_UNKNOWN"
    assert len(reopened.fill_rows("a")) == 1
