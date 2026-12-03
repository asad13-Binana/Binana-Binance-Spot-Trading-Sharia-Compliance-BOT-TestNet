"""Deterministic, offline, read-only BINANA TestNet adversarial audit.
Uses actual immutable release functions; exchange, clock and filesystem faults are synthetic.
Exit 1 = at least one failing assertion; 2 = harness error/incomplete evidence.
No exchange, network, credentials, subprocess, deployment or production-source edits.
"""
import sys, os, json, hashlib, time, math, random, copy, sqlite3, traceback, hmac, logging
from pathlib import Path
from decimal import Decimal as D, localcontext, Overflow, InvalidOperation
from fractions import Fraction
from datetime import datetime, timezone, timedelta
from tempfile import TemporaryDirectory
from contextlib import closing
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from collections import Counter, defaultdict

ROOT=Path(sys.argv[1]).resolve(); OUT=Path(sys.argv[2]).resolve(); scratch=OUT.parent/'scratch'
assert scratch.is_dir(); manifest=json.loads((ROOT/'BUNDLE_MANIFEST.json').read_text())
assert manifest['execution_environment']=='testnet'
assert manifest['bundle_id']==sys.argv[3]

def integrity():
    bad=[]
    for k,v in manifest['files'].items():
        p=ROOT/k
        if not p.is_file() or p.stat().st_size!=v['bytes'] or hashlib.sha256(p.read_bytes()).hexdigest()!=v['sha256']:bad.append(k)
    return bad
assert not integrity()
blocked=[]
def guard(event,args):
    if event in {'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','socket.bind','subprocess.Popen','os.system','os.exec','os.posix_spawn'}:
        blocked.append(event); raise RuntimeError('OFFLINE_GUARD:'+event)
sys.addaudithook(guard)
# urllib3 probes IPv6 support by binding ::1 at import. The offline fixture
# has no IPv6 interface. Keep the socket guard active throughout all imports.
with patch("socket.has_ipv6", False):
    import urllib3.util.connection
os.chdir(scratch)
os.environ['AUDIT_LOG']=str(scratch/'audit.jsonl')
os.environ['ENVELOPE_RELEASE_HASH']='offline-test-release-binding'
sys.path[:0]=[str(ROOT/'owner/owner'),str(ROOT/'owner/tests'),str(ROOT/'services')]
from freqtrade.binana.execution_manager import BinanaExecutionManager, AdmissionRejected
from freqtrade.binana.recovery_contract import (RecoveryBlocked, exchange_id, scoped_open_orders, classify_executability, residual_quantity, exact_order_not_found)
from freqtrade.binana.binance_order_lists import OrderListError, OrderListUnknown
from freqtrade.binana.protection_plan import (ProtectionPlanError, provisional_plan, round_tick, D as plan_decimal)
from freqtrade.binana.environment import (resolve_stake_amount, BinanaConfigError, assert_spot_pair)
from freqtrade.binana.state_store import StateStore
from freqtrade.binana.durable_journal import append_event
from freqtrade.binana.user_stream import health_is_fresh, ENDPOINT
from services.market_context.l2_book import DepthBook
from services.market_context.l2_collector import DepthCollector
from services.market_context.analytics import SpotMicrostructureAnalytics
from services.market_context.spot_stream import BoundedBackoff, validated_endpoint
from services.common.envelope import sign_envelope,verify_envelope,EnvelopeError,canonical_bytes
from services.universe_service.external_signals.breaker import CircuitBreaker
from services.universe_service.external_signals.budget import ApiBudget
from services.universe_service.external_signals.httpguard import guarded_get_json
from services.universe_service.snapshot_store import store as publish_universe,load_current,UniverseSnapshotError
from services.telegram_broker.callbacks import CallbackStore
from services.telegram_broker import authorization
from services.sharia_screener.queue_store import QueueStore
from services.common.config_bounds import env_int,env_float,ConfigError
from test_entry_submission_once import CompletedListExchange, coordinator

PAIR='ADA/USDT'; NOW=1800000000.0; SYM='ADAUSDT'; results=[]; checked_db=0; SEEDS=[2026120203,2026120204,2026120205]
logging.basicConfig(level=logging.CRITICAL)

def json_safe(obj):
    if isinstance(obj,float) and not math.isfinite(obj):return str(obj)
    if isinstance(obj,dict):return {str(k):json_safe(v) for k,v in obj.items()}
    if isinstance(obj,(list,tuple)):return [json_safe(v) for v in obj]
    return obj

def record(round_id,family,case,expected,observed,ok,scope='production component'):
    results.append({'round':round_id,'family':family,'case':str(case),'expected':expected,'observed':json_safe(observed),'status':'PASS' if ok else 'FAIL','scope':scope})

def attempt(fn):
    try:return True,fn()
    except Exception as e:return False,{'exception':type(e).__name__,'message':str(e)[:400]}

def test_block(r,f,case,fn,errors=(ValueError,RuntimeError,ArithmeticError,TypeError),scope='production component'):
    try: val=fn()
    except errors as exc: record(r,f,case,'reject',{'exception':type(exc).__name__,'message':str(exc)[:400]},True,scope)
    except Exception as exc:record(r,f,case,'reject without unexpected exception',{'exception':type(exc).__name__,'message':str(exc)[:400]},False,scope)
    else:record(r,f,case,'reject',val,False,scope)

def db_check(path):
    global checked_db
    with closing(sqlite3.connect(path)) as con:
        out=(con.execute('PRAGMA integrity_check').fetchone()[0],con.execute('PRAGMA foreign_key_check').fetchall())
    checked_db+=1
    return out==('ok',[])

# Round A: focused cases deliberately not sampled by original corpus.
# Real submission path: mutate the FULL working-order report after a fake exchange accepts
# the OTOCO, preserving all parent and child identity checks.
class MalformedAckExchange(CompletedListExchange):
    def __init__(self,changes):super().__init__();self.changes=changes
    def privatePostOrderListOtoco(self,params):
        raw=super().privatePostOrderListOtoco(params);raw['orderReports'][0].update(self.changes)
        return raw

def ack_case(label,changes,valid):
    with TemporaryDirectory(dir=scratch) as td:
        path=Path(td)/'state.sqlite'; ex=MalformedAckExchange(changes);m=coordinator(path,ex)
        m.store.put_intent(intent_id='intent',pair=PAIR,signal_id='3',halal_allowed=True,registry_sha256='registry',nominal_usdt='250',state='RESERVED')
        ok,result=attempt(lambda:m.submit_entry(pair=PAIR,amount=10,rate=1,enter_tag='3'))
        n=len(ex.accepted);before=m.store.get_intent('intent')['state']
        # A second call must never result in a second exchange acceptance, regardless of first reply.
        second,second_result=attempt(lambda:m.submit_entry(pair=PAIR,amount=10,rate=1,enter_tag='3'))
        no_duplicate=len(ex.accepted)==1
        integrity=db_check(path)
        observed={'first_accepted':ok,'first_result':{k:result.get(k) for k in ('status','amount','filled','remaining','cost','price','exception','message')} if isinstance(result,dict) else result,'intent_state':before,'exchange_posts':len(ex.accepted),'second_accepted':second,'db_ok':integrity}
        record('A','working_ack_economics',label,'valid acknowledgement accepted' if valid else 'invalid acknowledgement not returned as trusted order; single POST; SQLite intact',observed,ok==valid and no_duplicate and n==1 and integrity,'actual submit_entry, mocked Binance OTOCO POST')
        record('A','submission_idempotency',label,'one accepted fake POST despite repeated call',{'posts':len(ex.accepted),'second_accepted':second},no_duplicate and not second,'actual submit_entry; synthetic exchange')

# The FOK entry may have intermediate state; do not classify a consistent open
# partial report as invalid solely because of timing. Focus on contradictions.
ack_case('valid full fill',{},True)
ack_case('valid NEW zero executed',{'status':'NEW','executedQty':'0','cummulativeQuoteQty':'0'},True)
ack_case('valid EXPIRED zero executed',{'status':'EXPIRED','executedQty':'0','cummulativeQuoteQty':'0'},True)
ack_case('valid EXPIRED_IN_MATCH zero executed',{'status':'EXPIRED_IN_MATCH','executedQty':'0','cummulativeQuoteQty':'0'},True)
for label,changes in [
 ('NEW with positive execution',{'status':'NEW','executedQty':'1','cummulativeQuoteQty':'1'}),
 ('NEW with negative execution',{'status':'NEW','executedQty':'-1','cummulativeQuoteQty':'0'}),
 ('NEW with negative cost',{'status':'NEW','executedQty':'0','cummulativeQuoteQty':'-1'}),
 ('PARTIALLY_FILLED over original quantity',{'status':'PARTIALLY_FILLED','executedQty':'11','cummulativeQuoteQty':'11'}),
 ('PARTIALLY_FILLED equal to original quantity',{'status':'PARTIALLY_FILLED','executedQty':'10','cummulativeQuoteQty':'10'}),
 ('PARTIALLY_FILLED positive quantity zero cost',{'status':'PARTIALLY_FILLED','executedQty':'1','cummulativeQuoteQty':'0'}),
 ('PARTIALLY_FILLED zero quantity positive cost',{'status':'PARTIALLY_FILLED','executedQty':'0','cummulativeQuoteQty':'1'}),
 ('EXPIRED overfill',{'status':'EXPIRED','executedQty':'11','cummulativeQuoteQty':'11'}),
 ('REJECTED positive execution',{'status':'REJECTED','executedQty':'1','cummulativeQuoteQty':'1'}),
 ('nonfilled Infinity cost',{'status':'PARTIALLY_FILLED','executedQty':'1','cummulativeQuoteQty':'Infinity'}),
 ('nonfilled Infinity quantity',{'status':'PARTIALLY_FILLED','executedQty':'Infinity','cummulativeQuoteQty':'10'}),
 ('nonfilled NaN quantity',{'status':'PARTIALLY_FILLED','executedQty':'NaN','cummulativeQuoteQty':'10'}),
 ('nonfilled origQty differs from request',{'status':'NEW','origQty':'999','executedQty':'0','cummulativeQuoteQty':'0'}),
 ('full fill negative price',{'price':'-1'}),('full fill zero price',{'price':'0'}),('full fill Infinity price',{'price':'Infinity'}),('full fill NaN price',{'price':'NaN'}),('full fill float overflow price',{'price':'1e999'}),
 ('full fill quantity mismatch',{'origQty':'11'}),('full fill zero cost',{'cummulativeQuoteQty':'0'}),('full fill Infinity cost',{'cummulativeQuoteQty':'Infinity'}),
 ('unknown status',{'status':'UNRECOGNIZED'}),('bad raw parent',{'orderListId':999}),('wrong side',{'side':'SELL'})]:
    ack_case(label,changes,False)

# Fill pagination and invalid numeric fields, actual authenticated reconciliation
# function driven exclusively by a fake API. A invalid page must not create trusted
# durable executions. For rejected page after good prefix, retaining verified prefix
# is allowed, but never persist the malformed row.
def fill_probe(label,rows,valid):
    with TemporaryDirectory(dir=scratch) as td:
        path=Path(td)/'state.sqlite'; m=BinanaExecutionManager.__new__(BinanaExecutionManager);m.scope_id='binance-testnet|fixture|epoch';m.legacy_scope_ids=[];m.store=StateStore(path)
        m.store.put_intent(intent_id='i',pair=PAIR,signal_id='s',halal_allowed=True,registry_sha256='fixture',nominal_usdt='250')
        api=SimpleNamespace(fetch_my_trades=lambda *a,**kw:copy.deepcopy(rows),privateGetMyTrades=lambda *a,**kw:[])
        m.exchange=SimpleNamespace(_api=api)
        ok,v=attempt(lambda:m._record_order_trades(intent_id='i',pair=PAIR,order_id='15',side='BUY'))
        persisted=m.store.fill_rows('i');safe_db=db_check(path)
        expected_qty=sum(D(str(row['amount'])) for row in {str(row['id']):row for row in rows}.values()) if valid else None
        is_ok=ok and v==expected_qty and len(persisted)==len({str(row['id']) for row in rows}) if valid else not ok
        record('A','fill_history_numeric_identity',label,'valid deduplicated fills' if valid else 'reject malformed authenticated fill evidence',{'accepted':ok,'total':v,'persisted_rows':[{k:r.get(k) for k in ('exchange_trade_id','base_qty','average_price','occurred_ts','fee_amount')} for r in persisted],'db_ok':safe_db},is_ok and safe_db,'actual _record_order_trades and isolated SQLite')

base={'id':'1','order':'15','symbol':PAIR,'side':'buy','amount':'2','cost':'4','price':'2','timestamp':int(NOW*1000),'fee':{'currency':'USDT','cost':'0.01'}}
fill_probe('valid single fill',[base],True);fill_probe('identical repeated fill',[base,base],True)
for field,value in [('price','-1'),('price','Infinity'),('price','NaN'),('price','malformed'),('timestamp',-1),('timestamp',float('inf')),('timestamp',True),('id',True),('id','01'),('id','1.0'),('amount','Infinity'),('cost','-1'),('fee',{'currency':'USDT','cost':'-1'}),('order','16'),('symbol','DOGE/USDT')]:
    # Leading-zero ID is noncanonical but parses to the same exchange identity;
    # test aliasing only when both representations arrive together.
    if field=='id' and value=='01':continue
    fill_probe(f'{field}={value!r}',[{**base,field:value}],False)
fill_probe('negative trade ID followed by valid ID',[{**base,'id':'-1'},base],False)
fill_probe('same trade ID with alternate textual spelling',[{**base,'id':'01'},base],False)
fill_probe('same trade ID conflicting amount',[base,{**base,'amount':'3'}],False)

# Authenticated envelope temporal validation; use a synthetic key, not a real secret.
# The verifier accepts the supplied signature only if it matches our mock trusted producer.
KEY=b'fixture-only-key-000000000000000000'
def make_env():return sign_envelope(producer='telegram',purpose='command',payload={'fixture':True},ttl_seconds=60,key=KEY,now=NOW,nonce='fixed-test-nonce')
def re_sign(env):
    body={k:v for k,v in env.items() if k!='signature'};env['signature']=hmac.new(KEY,canonical_bytes(body),hashlib.sha256).hexdigest();return env

def verify(e,now=NOW):return verify_envelope(e,purpose='command',expected_producers={'telegram'},key=KEY,now=now)
record('A','envelope_control','valid signed message','accept',verify(make_env()),verify(make_env())=={'fixture':True})
for case,updates in [('NaN creation',{'created_at':float('nan')}),('NaN expiry',{'expires_at':float('nan')}),('infinite expiry',{'expires_at':float('inf')}),('negative infinite creation',{'created_at':float('-inf')}),('inverted timestamps',{'created_at':NOW+20,'expires_at':NOW+10}),('expired',{'expires_at':NOW-1}),('far future creation',{'created_at':NOW+31}),('wrong purpose',{'purpose':'signal'}),('wrong producer',{'producer':'untrusted'}),('wrong release',{'release_hash':'other'}),('malformed timestamp',{'created_at':'bad'}),('non-dict payload',{'payload':[]})]:
    test_block('A','envelope_temporal_auth',case,lambda u=updates:verify(re_sign({**make_env(),**u})),(EnvelopeError,))
test_block('A','envelope_temporal_auth','tampered signed payload',lambda:verify({**make_env(),'payload':{'fixture':False}}),(EnvelopeError,))

# WebSocket depth sequence replay and trust invalidation. Use explicit monotonic clocks.
def levels_fixture(n=5):
    return {'lastUpdateId':100,'bids':[[str(100-i),'10'] for i in range(n)],'asks':[[str(101+i),'10'] for i in range(n)]}
def ready_book(n=5,min_levels=2):
    b=DepthBook(max_levels=30,min_levels=min_levels);s=levels_fixture(n);b.snapshot(s,b.epoch);assert b.delta({'U':101,'u':101,'b':[],'a':[]},now=10.0);return b

def depth_case(label,fn,should_fresh):
    b=ready_book();ok,v=attempt(lambda:fn(b));okview,view=attempt(lambda:b.view(now=11.0,max_age_ms=5000));fresh=okview and view['sequence_verified']
    record('A','depth_sequence_and_numeric',label,'fresh verified book' if should_fresh else 'unavailable book; no unhandled exception',{'call_ok':ok,'result':v,'view_ok':okview,'view':view},ok and okview and fresh==should_fresh,'actual sidecar DepthBook')
depth_case('duplicate old update ignored',lambda b:b.delta({'U':101,'u':101,'b':[['100','1']],'a':[]},11),True)
depth_case('gap resets book',lambda b:b.delta({'U':103,'u':103,'b':[],'a':[]},11),False)
depth_case('overlapping interval bridges',lambda b:b.delta({'U':100,'u':103,'b':[],'a':[]},11),True)
depth_case('reversed sequence resets',lambda b:b.delta({'U':104,'u':103,'b':[],'a':[]},11),False)
depth_case('valid zero quantity removes best level within snapshot coverage',lambda b:b.delta({'U':102,'u':102,'b':[['100','0']],'a':[]},11),True)
depth_case('crossed update resets',lambda b:b.delta({'U':102,'u':102,'b':[['102','1']],'a':[]},11),False)
for v in ['NaN','sNaN','Infinity','-Infinity','bad','-1']:
    depth_case(f'malformed quantity {v}',lambda b,v=v:b.delta({'U':102,'u':102,'b':[['100',v]],'a':[]},11),False)
for v in ['NaN','sNaN','Infinity','0','-1','bad']:
    depth_case(f'malformed price {v}',lambda b,v=v:b.delta({'U':102,'u':102,'b':[[v,'10']],'a':[]},11),False)
# Arithmetic may overflow even when individual Decimal operands are finite.
def overflow_view():
    b=DepthBook(max_levels=10,min_levels=1);b.snapshot({'lastUpdateId':100,'bids':[['1e600000','1e600000']],'asks':[['2e600000','1e600000']]},b.epoch);return b.delta({'U':101,'u':101,'b':[],'a':[]},10),b.view(now=11)
ok,v=attempt(overflow_view); record('A','depth_derived_arithmetic','finite operands overflow depth multiplication','safe rejection/unavailable without unhandled exception',v,ok and v[1]['sequence_verified'] is False,'actual DepthBook.view')
# The raw collector's timestamp parser should reject malformed event times and invalidate trust.
for value in [float('inf'),float('-inf'),float('nan'),None,'garbage',NOW*1000+0.5,NOW*1000+6000,NOW*1000-6000]:
    c=DepthCollector();c.set_symbols({SYM});c.books[SYM]=ready_book();p={'e':'depthUpdate','s':SYM,'E':value,'U':102,'u':102,'b':[],'a':[]}
    with patch('services.market_context.l2_collector.time.time',return_value=NOW):ok,v=attempt(lambda:c.ingest(p,11))
    view=c.view(SYM,11,5000)
    record('A','depth_event_time',repr(value),'reject malformed/stale/future event; cached sequence invalidated',{'call_ok':ok,'result':v,'sequence_verified':view['sequence_verified'],'reason':view.get('reason')},ok and v is False and not view['sequence_verified'],'actual DepthCollector.ingest')
# Verify stale book and stale snapshot response after reset cannot become trusted.
b=ready_book();record('A','depth_freshness','elapsed time exceeds age limit','unavailable',b.view(now=20,max_age_ms=5000),not b.view(now=20,max_age_ms=5000)['sequence_verified'])
old=b.epoch;b.reset('CONNECTION_RESET');v=b.snapshot(levels_fixture(),old);record('A','depth_freshness','old epoch response after reconnect','ignored; remains unavailable',{'accepted':v,'fresh':b.ready},not v and not b.ready)
# Public stream analytics overflow, separate from REST execution snapshot defects.
a=SpotMicrostructureAnalytics(monotonic=lambda:10.0,wall_clock=lambda:NOW);a.set_symbols({SYM})
valid={'e':'aggTrade','s':SYM,'a':1,'T':int(NOW*1000),'p':'2','q':'3','m':False}
record('A','flow_stream_control','valid aggregate trade','accepted',a.ingest_agg_trade(valid),True)
for label,update in [('duplicate',{'a':1}),('stale',{'a':2,'T':int(NOW*1000)-6000}),('malformed price',{'a':2,'p':'Infinity'}),('malformed qty',{'a':2,'q':'NaN'}),('finite multiplication overflow',{'a':2,'p':'1e600000','q':'1e600000'})]:
    ok,v=attempt(lambda u=update:a.ingest_agg_trade({**valid,**u}));record('A','flow_stream_validation',label,'reject without exception',{'call_ok':ok,'result':v},ok and v is False,'actual SpotMicrostructureAnalytics.ingest_agg_trade')

# Throttle/provider restart invariants. Fail closed when ledger is corrupted.
for label,value in [('NaN',float('nan')),('negative infinity',float('-inf')),('far future',NOW+90000),('valid active cooldown',NOW+100)]:
    with TemporaryDirectory(dir=scratch) as td:
        p=Path(td)/'breaker.json';p.write_text(json.dumps({'name':'fixture','failures':3,'open_until_epoch':value}))
        with patch('services.universe_service.external_signals.breaker.time.time',return_value=NOW):
            b=CircuitBreaker('fixture',state_path=p);allowed=b.allows();state=b.state()
        record('A','breaker_persisted_state',label,'provider remains blocked after restart',{'allows':allowed,'state':state},not allowed,'actual CircuitBreaker startup; advisory provider')
for label,headers in [('valid',{'Retry-After':'60'}),('missing',{}),('malformed',{'Retry-After':'bad'}),('NaN',{'Retry-After':'NaN'}),('negative',{'Retry-After':'-1'}),('huge',{'Retry-After':'99999999'})]:
    b=CircuitBreaker('fixture',cooldown_seconds=900);response=SimpleNamespace(status_code=429,headers=headers);fake=SimpleNamespace(get=lambda *a,**kw:response)
    with patch('services.universe_service.external_signals.breaker.time.time',return_value=NOW):
        v=guarded_get_json(fake,'https://fixture.invalid',params={},headers={},timeout=1,budget=None,breaker=b);allowed=b.allows();state=b.state()
    record('A','retry_after','429 '+label,'no payload and positive cooldown',{'result':v,'allows':allowed,'state':state},v is None and not allowed and state['retry_in_seconds']>0,'actual guarded_get_json; fake response')

for label,mutation,should_block in [('missing day count',lambda x:x.pop('day_count'),True),('missing month count',lambda x:x.pop('month_count'),True),('missing quarantine flag',lambda x:x.pop('quarantined'),True),('fractional counter',lambda x:x.__setitem__('day_count',0.5),True),('boolean counter',lambda x:x.__setitem__('month_count',False),True),('day/month contradiction',lambda x:x.__setitem__('month','2000-01'),True),('negative counter',lambda x:x.__setitem__('day_count',-1),True),('valid exhausted state',lambda x:None,True)]:
    with TemporaryDirectory(dir=scratch) as td:
        p=Path(td)/'budget.json';b=ApiBudget('fixture',p,per_minute=10,per_day=2,per_month=2);assert b.try_acquire(2)
        state=json.loads(p.read_text());mutation(state);p.write_text(json.dumps(state));b2=ApiBudget('fixture',p,per_minute=10,per_day=2,per_month=2);allowed=b2.try_acquire()
        record('A','budget_corrupt_restart',label,'quarantine malformed ledger; refuse new call' if label!='valid exhausted state' else 'preserve exhaustion',{'allows':allowed,'quarantined':b2.quarantined,'stats':b2.stats()},not allowed and (b2.quarantined if label!='valid exhausted state' else True),'actual ApiBudget persisted file')
# An exhausted month counter missing while day is not exhausted can actually grant credits.
with TemporaryDirectory(dir=scratch) as td:
    p=Path(td)/'budget.json';b=ApiBudget('fixture',p,per_minute=20,per_day=5,per_month=5)
    # Model usage from a preceding day: daily credits available, month exhausted.
    state=json.loads(p.read_text());state.update(day_count=0,month_count=5,minute_marks=[]);p.write_text(json.dumps(state));b=ApiBudget('fixture',p,20,5,5);assert not b.try_acquire();state=json.loads(p.read_text());state.pop('month_count');p.write_text(json.dumps(state));b=ApiBudget('fixture',p,20,5,5)
    record('A','budget_corrupt_restart','monthly cap exhausted then month_count disappears','refuse and quarantine',{'allows':b.try_acquire(),'quarantined':b.quarantined},b.quarantined,'actual ApiBudget persisted file')

# State and authorisation controls. No real account or registry edited.
for label,value,expected in [('valid',250,True),('zero',0,False),('negative',-1,False),('NaN','NaN',False),('Infinity','Infinity',False),('boolean',True,False),('exceeds allocation',1001,False)]:
    with TemporaryDirectory(dir=scratch) as td:
        p=Path(td)/'trade_size.json';p.write_text(json.dumps({'usdt':value}));ok,v=attempt(lambda:resolve_stake_amount({'stake_amount':250,'binana':{'allocation_usdt':1000}},override_path=p));record('A','stake_override',label,'accept' if expected else 'reject',v,ok==expected)
with TemporaryDirectory(dir=scratch) as td:
    p=Path(td)/'trade_size.json';p.write_text('{"usdt":250,"usdt":1000}');test_block('A','stake_override_duplicate_json','two contradictory usdt keys',lambda:resolve_stake_amount({'stake_amount':250,'binana':{'allocation_usdt':1000}},override_path=p),(BinanaConfigError,),scope='actual risk configuration parser; duplicate key validation policy')

for user,chat,expected in [(123,123,True),(123,456,False),(456,123,False),(456,456,False),(None,None,False)]:
    with patch.object(authorization,'OWNER','123'):
        v=authorization.is_owner(user,chat);record('A','telegram_owner_identity',repr((user,chat)),'allow' if expected else 'deny',v,v==expected)
with patch('services.telegram_broker.callbacks.time.time',return_value=NOW):
    store=CallbackStore(ttl=120);token=store.issue('fixture',{'x':1})
    with ThreadPoolExecutor(max_workers=8) as pool:answers=list(pool.map(lambda i:store.consume(token),range(8)))
    record('A','telegram_callback_replay','eight concurrent consumes','exactly one succeeds',{'successes':sum(v[0] is not None for v in answers)},sum(v[0] is not None for v in answers)==1)
with patch('services.telegram_broker.callbacks.time.time',return_value=NOW):store=CallbackStore(ttl=120);token=store.issue('fixture')
with patch('services.telegram_broker.callbacks.time.time',return_value=NOW+121):v=store.consume(token);record('A','telegram_callback_replay','expired token','reject',v,v[0] is None)

# SQLite compound failure: journal crash after bytes append before projection checkpoint.
with TemporaryDirectory(dir=scratch) as td:
    p=Path(td)/'journal.jsonl';ev={'scope':'fixture','type':'EXCHANGE_EXECUTIONREPORT','pair':PAIR,'order_id':1,'execution_id':2,'event':{'X':'NEW'}}
    def failure():raise OSError('synthetic crash after append')
    first,v=attempt(lambda:append_event(p,ev,after_append=failure));second=append_event(p,ev)
    with closing(sqlite3.connect(p.with_suffix('.sqlite'))) as con:count=con.execute('select count(*) from lifecycle_events').fetchone()[0]
    ok=(not first and count==1 and len(p.read_text().splitlines())==1 and second['_new_event'] is False and db_check(p.with_suffix('.sqlite')))
    record('A','journal_checkpoint_crash','append succeeds but checkpoint fails','restart/replay restores one event and one projection line',{'first':v,'rows':count,'lines':len(p.read_text().splitlines()),'duplicate':not second['_new_event']},ok)
# Queue atomic claims and budget race, fresh connections.
for i in range(6):
    with TemporaryDirectory(dir=scratch) as td:
        p=Path(td)/'queue.sqlite';a=QueueStore(p);b=QueueStore(p);a.enqueue('one','ADA',PAIR,'manual','fixture');a.enqueue('two','DOGE','DOGE/USDT','manual','fixture')
        with ThreadPoolExecutor(max_workers=2) as pool:ans=list(pool.map(lambda x:x[0].mark_running(x[1],daily_ceiling=1),[(a,'one'),(b,'two')]))
        record('A','sharia_queue_atomic_budget',str(i),'at most one claim under cap=1; DB intact',{'claims':ans},ans.count(True)==1 and db_check(p),'actual QueueStore, no approval or trading')
# Universe publication and hash checks, no external sources.
with TemporaryDirectory(dir=scratch) as td:
    p=Path(td);rows=[{'pair':PAIR,'rank':1,'base':'ADA','symbol':SYM}];full=publish_universe(p,rows,{'limit':1},300);ptr=p/'current_pairlist.json';raw=ptr.read_text();v=load_current(ptr)
    record('A','universe_binding','valid published snapshot','verified',{'pairs':v['pairs']},v['pairs']==[PAIR]);
    for key,val in [('pairs',['DOGE/USDT']),('snapshot_hash','forged'),('configuration_hash','forged'),('snapshot_file','../escape.json')]:
        ptr.write_text(json.dumps({**json.loads(raw),key:val}));test_block('A','universe_binding',f'tamper {key}',lambda:load_current(ptr),(UniverseSnapshotError,))
    ptr.write_text(raw);test_block('A','universe_binding','stale publication',lambda:load_current(ptr,now=datetime.now(timezone.utc)+timedelta(days=1)),(UniverseSnapshotError,))

print('ROUND_A',len(results),dict(Counter(r['status'] for r in results)),flush=True)

# Rounds B/C/D: distinct seeds and model-based sequences. Expected values are
# computed using independent integer/Fraction arithmetic, not the bot helper.
# Every scenario uses a new sequence or numeric input; not an operational sample.
for idx,seed in enumerate(SEEDS):
    rname='BCD'[idx];rng=random.Random(seed);start=len(results)
    for i in range(1500):
        # Price/lot/notional boundaries with exact integer oracle. Integer units
        # denote hundredths; includes non-grid quantity and dust thresholds.
        q_units=rng.randint(0,200000);step_units=rng.randint(1,500);low_units=rng.randint(0,1000);hi_units=rng.randint(200001,400000)
        px_units=rng.randint(1,100000);min_cents=rng.randint(0,100000);max_cents=min_cents+rng.randint(1,10000000)
        qty=D(q_units)/100;step=D(step_units)/100;px=D(px_units)/100;low=D(low_units)/100;high=D(hi_units)/100;minn=D(min_cents)/100;maxn=D(max_cents)/100
        f=[{'filterType':'LOT_SIZE','stepSize':str(step),'minQty':str(low),'maxQty':str(high)},{'filterType':'NOTIONAL','minNotional':str(minn),'maxNotional':str(maxn)}]
        rounded_units=q_units//step_units*step_units;prod=rounded_units*px_units
        expected='NON_EXECUTABLE_DUST_MIN_QTY' if rounded_units==0 or rounded_units<low_units else ('NON_EXECUTABLE_DUST_MIN_NOTIONAL' if prod<min_cents*100 else ('BLOCK' if rounded_units>hi_units or prod>max_cents*100 else 'EXECUTABLE'))
        ok,v=attempt(lambda:classify_executability(qty,px,f))
        matches_expected = (not ok and v['exception']=='RecoveryBlocked') if expected=='BLOCK' else ok and v==(expected,D(rounded_units)/100)
        record(rname,'lot_notional_integer_oracle',f'{i}:{q_units},{step_units},{low_units},{hi_units},{px_units},{min_cents},{max_cents}',expected,v,matches_expected)
    for i in range(1500):
        # Residual reservation never exceeds verified ownership; valid economic
        # domain deliberately excludes contradictory historical amounts.
        o=rng.randint(1,1000000);sold=rng.randrange(o+1);canonical=rng.randrange(o-sold+1);step=rng.randint(1,1000)
        expected=min(o-sold,canonical)//step*step
        ok,v=attempt(lambda:residual_quantity(D(o)/100,D(sold)/100,D(canonical)/100,D(step)/100))
        record(rname,'residual_integer_oracle',f'{i}:{o},{sold},{canonical},{step}',str(D(expected)/100),v,ok and v==D(expected)/100)
    for i in range(1000):
        # Tick rounding differential oracle, positive Decimal domain.
        val=rng.randint(1,10**8);tick=rng.randint(1,10000);up=bool(rng.getrandbits(1));expected=(val//tick+(up and val%tick!=0))*tick
        ok,v=attempt(lambda:round_tick(D(val)/10000,D(tick)/10000,up=up));record(rname,'price_tick_integer_oracle',f'{i}:{val},{tick},{up}',str(D(expected)/10000),v,ok and v==D(expected)/10000)
    for i in range(300):
        # Stateful depth model: gap, duplicate, updates and delete operations.
        b=ready_book(n=5,min_levels=2);model_bids={D(100-j):D(10) for j in range(5)};model_asks={D(101+j):D(10) for j in range(5)};seq=101;mode=rng.choice(['normal','normal','gap','duplicate','overlap']);expected_ready=True
        for j in range(rng.randint(2,12)):
            n=seq+1;p=D(rng.choice([100,99,98,97,96]));q=D(rng.randint(1,1000));ap=D(rng.choice([101,102,103,104,105]));aq=D(rng.randint(1,1000))
            # Explicitly known levels remain inside snapshot coverage. Occasional valid deletion retains 2+ levels.
            if len(model_bids)>3 and rng.random()<.15:q=D(0)
            if len(model_asks)>3 and rng.random()<.15:aq=D(0)
            startid=n;end=n
            if j==0 and mode=='gap':startid=n+1;end=n+1
            elif j==0 and mode=='duplicate':startid=end=seq
            elif j==0 and mode=='overlap':startid=seq-2;end=n+2
            payload={'U':startid,'u':end,'b':[[str(p),str(q)]],'a':[[str(ap),str(aq)]]}
            accepted=b.delta(payload,now=11+j)
            if startid>seq+1:expected_ready=False;break
            if end<=seq:continue
            for book,price,quantity in [(model_bids,p,q),(model_asks,ap,aq)]:
                if quantity:book[price]=quantity
                else:book.pop(price,None)
            seq=end
        good=(not b.ready and b.sequence is None) if not expected_ready else b.ready and b.sequence==seq and b.bids==model_bids and b.asks==model_asks
        record(rname,'depth_stateful_reference_model',f'{i}:{seed}:{mode}',{'fresh':expected_ready,'seq':seq if expected_ready else None},{'ready':b.ready,'seq':b.sequence,'reason':b.reason},good,'actual DepthBook; independent reference book')
    for i in range(100):
        # Fuzz syntactically malformed open-order snapshot, compare to precise shape invariant.
        value=rng.choice([None,False,{},'bad',0,[{}],[{'symbol':SYM,'orderId':True}],[{'symbol':SYM,'orderId':-rng.randint(1,1000)}],[{'symbol':'DOGEUSDT','orderId':rng.randrange(10000)}],[]])
        valid=isinstance(value,list) and not value
        ok,v=attempt(lambda:scoped_open_orders(SimpleNamespace(privateGetOpenOrders=lambda p:value),PAIR))
        record(rname,'malformed_open_orders',f'{i}:{value!r}','accept empty array only' if valid else 'reject ambiguous snapshot',v,ok==valid)
    for i in range(100):
        # Exact decimal finiteness from generated malformed strings and valid controls.
        v=rng.choice(['NaN','sNaN','Infinity','-Infinity','bad','',str(rng.randint(-100000,100000))])
        try:d=D(v);valid=d.is_finite()
        except ArithmeticError:valid=False
        ok,obs=attempt(lambda:plan_decimal(v));record(rname,'numeric_parser_fuzz',f'{i}:{v!r}','accept finite only' if valid else 'reject',obs,ok==valid)
    print('ROUND_'+rname,seed,len(results)-start,dict(Counter(r['status'] for r in results[start:])),flush=True)

bad=integrity();counts=Counter(r['status'] for r in results);families=defaultdict(Counter);rounds=defaultdict(Counter)
for x in results:families[x['family']][x['status']]+=1;rounds[x['round']][x['status']]+=1
receipt={'audit_baseline_commit':'516cd268150fe39cda29cf9657390d8fd524b3df','bundle_id':manifest['bundle_id'],'python':sys.version,'sqlite':sqlite3.sqlite_version,'seeds':SEEDS,'counts':dict(counts),'rounds':{k:dict(v) for k,v in rounds.items()},'families':{k:dict(v) for k,v in families.items()},'sqlite_checks':checked_db,'manifest_entries':len(manifest['files']),'manifest_mismatches':bad,'blocked_external_calls':blocked,'scope':'offline actual functions; synthetic inputs and mocked exchange; not a native image or operational reliability test','results':results}
OUT.write_text(json.dumps(receipt,indent=2,default=str,allow_nan=False))
print('TOTAL',len(results),dict(counts),'SQLITE_CHECKS',checked_db,'MANIFEST_MISMATCHES',bad,'BLOCKED_EXTERNAL_CALLS',blocked,flush=True)
raise SystemExit(2 if bad or blocked else 1 if counts['FAIL'] else 0)
