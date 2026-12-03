"""Run selected original manifest-verified component tests, one module per process."""
import sys,os,unittest,hashlib,json,time
from pathlib import Path
ROOT=Path(sys.argv[1]).resolve(); mod=sys.argv[2]; OUT=Path(sys.argv[3]).resolve()
M=json.loads((ROOT/'BUNDLE_MANIFEST.json').read_text());assert M['execution_environment']=='testnet' and M['trading_authorized'] is False
assert mod in {'test_engine_core','test_market_notional_reference','test_identity_integrity','test_registry_schema','test_cache','test_entry_submission_once','test_partial_promotion_recovery','test_user_stream_health','test_execution_venue','test_pair_exclusions','test_stake_policy'}
def check():
 return [p for p,m in M['files'].items() if not (ROOT/p).is_file() or hashlib.sha256((ROOT/p).read_bytes()).hexdigest()!=m['sha256']]
assert not check(); blocked=[]
def guard(e,a):
 if e in {'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','socket.bind','subprocess.Popen','os.system','os.exec','os.posix_spawn'}:
  blocked.append(e);raise RuntimeError('OFFLINE_GUARD:'+e)
sys.addaudithook(guard)
os.chdir(OUT.parent/'scratch');sys.path[:0]=[str(ROOT/'owner/owner'),str(ROOT/'owner/tests')]
start=time.monotonic(); suite=unittest.defaultTestLoader.loadTestsFromName(mod); r=unittest.TextTestRunner(verbosity=2).run(suite)
bad=check(); result={'module':mod,'testsRun':r.testsRun,'failures':len(r.failures),'errors':len(r.errors),'skipped':len(r.skipped),'expectedFailures':len(r.expectedFailures),'unexpectedSuccesses':len(r.unexpectedSuccesses),'successful':r.wasSuccessful(),'manifest_mismatches':bad,'offline_guard_blocked_events':blocked,'seconds':time.monotonic()-start,'failed_ids':[str(t) for t,_ in r.failures],'error_ids':[str(t) for t,_ in r.errors]}; OUT.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result));sys.exit(2 if blocked or bad else (0 if r.wasSuccessful() else 1))
