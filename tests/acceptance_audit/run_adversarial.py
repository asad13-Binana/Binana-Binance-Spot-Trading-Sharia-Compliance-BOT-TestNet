"""Independent offline probes against unmodified, manifest-verified TestNet release.
All exchange traffic is synthetic; no exchange/client connection or subprocess allowed.
Exit 1 indicates failed test assertions, exit 2 indicates incomplete evidence.
"""
import sys, json, hashlib, sqlite3, random, time, platform
from pathlib import Path
from tempfile import TemporaryDirectory
from decimal import Decimal as D
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

ROOT=Path(sys.argv[1]).resolve(); OUT=Path(sys.argv[2]).resolve(); SEED=2026120202
MANIFEST=ROOT/'BUNDLE_MANIFEST.json'
manifest=json.loads(MANIFEST.read_text()); assert manifest['execution_environment']=='testnet'
assert manifest['bundle_id']==sys.argv[3]
def integrity():
    return [p for p,m in manifest['files'].items() if not (ROOT/p).is_file() or (ROOT/p).stat().st_size!=m['bytes'] or hashlib.sha256((ROOT/p).read_bytes()).hexdigest()!=m['sha256']]
assert not integrity()
def guard(event,args):
    if event in {'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','socket.bind','subprocess.Popen','os.system','os.exec','os.posix_spawn'}:
        raise RuntimeError('OFFLINE_GUARD:'+event)
sys.addaudithook(guard)
sys.path[:0]=[str(ROOT/'owner/owner'),str(ROOT/'owner/tests'),str(ROOT/'services')]
from freqtrade.binana.execution_manager import BinanaExecutionManager, AdmissionRejected
from freqtrade.binana.binance_order_lists import OrderListError, OrderListUnknown
from freqtrade.binana.recovery_contract import verify_child, RecoveryBlocked
from freqtrade.binana.canonical_fees import receipt, FeeEvidenceError, project, merge_receipt
from freqtrade.binana.registry import OwnerRegistry, RegistryError
from freqtrade.binana.durable_journal import append_event
from freqtrade.binana.state_store import StateStore
from freqtrade.binana.quality_gate import bullish_flow_reason
from test_partial_promotion_recovery import Exchange, cfg, fixed_payload
from registry_fixture import registry_document
from test_entry_submission_once import coordinator, CompletedListExchange
PAIR='ADA/USDT'; rng=random.Random(SEED); results=[]; sqlite_checks=0

def record(family,case,expected,observed,ok):
    results.append(dict(family=family,case=case,expected=expected,observed=observed,status='PASS' if ok else 'FAIL'))

def db_check(path):
    global sqlite_checks
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert db.execute('PRAGMA foreign_key_check').fetchall()==[]
    sqlite_checks+=1

def make(td,ratio='0.70',cvd='1000',sequence=True,promote_policy=None):
    p=Path(td); reg=p/'registry.json';reg.write_text(json.dumps(registry_document(['ADAUSDT'])))
    config=cfg(td,reg);config['binana']['liquidity']['require_sequence_book']=True
    if promote_policy:config['binana']['flow_policy'].update(promote_policy)
    ex=Exchange(); ex.fetch_l2_order_book=lambda *a:{'bids':[['1.01','20000'],['1.009','20000']],'asks':[['1.011','20000'],['1.012','20000']]}
    ex.get_tickers=lambda **kw:{PAIR:{'quoteVolume':'5000000'}}
    now=time.time(); stamp=datetime.fromtimestamp(now,timezone.utc).isoformat()
    (p/'context.json').write_text(json.dumps({'generated_at':stamp,'universe_ready':True,'symbols':{'ADAUSDT':{
        'spot_aggressive_flow':{'status':'fresh','continuous_coverage_seconds':60,'last_agg_trade_received_at':stamp,'last_agg_trade_event_time_ms':int(now*1000),'taker_buy_ratio_60s':ratio,'cvd_quote_60s':cvd},
        'l2_order_book':{'sequence_verified':sequence,'status':'fresh' if sequence else 'unavailable','depth_age_ms':10,'imbalance_20_quote':'.6'}}}}))
    m=BinanaExecutionManager(config,ex)
    m.store.put_intent(intent_id='i',pair=PAIR,signal_id='s',halal_allowed=True,registry_sha256='fixture',nominal_usdt='250',state='OPEN')
    m.store.put_generation(intent_id='i',generation=1,pair=PAIR,mode='FIXED_OCO',status='FIXED_ACTIVE',expected_qty='9.98',payload=fixed_payload('i'),ids={'order_list_id':'10','list_client_id':'L','tp_order_id':'11','tp_client_id':'TP','sl_order_id':'12','sl_client_id':'SL'})
    trade=SimpleNamespace(id=1,pair=PAIR,amount=10.,open_rate=1.,stake_amount=250.)
    return m,ex,trade

def promotion(case,expect_cancel=False,**kwargs):
    mutate=kwargs.pop('mutate',None)
    with TemporaryDirectory() as td:
        m,ex,trade=make(td,**kwargs)
        if mutate: mutate(ex)
        # Stop after the first attempted cancellation, mimicking a lost acknowledgement.
        # The spy is at transport boundary. Neither a real nor a simulated successful cancel occurs.
        ex._api.privateDeleteOrderList=Mock(side_effect=TimeoutError('offline cancellation acknowledgement unavailable'))
        err=None
        try:m.maybe_promote(trade,'i',m.store.latest_generation('i'))
        except Exception as exc:err=type(exc).__name__+':'+str(exc)
        n=ex._api.privateDeleteOrderList.call_count
        gen=m.store.generation('i',2)
        obs={'cancel_attempts':n,'generation_1':m.store.generation('i',1)['status'],'generation_2':gen['status'] if gen else None,'error':err}
        db_check(m.store.path)
        ok=(n==1 and err is None) if expect_cancel else (n==0 and err is None and gen is None and obs['generation_1']=='FIXED_ACTIVE')
        return obs,ok

def promote_case(family,case,expect_cancel=False,**kw):
    obs,ok=promotion(case,expect_cancel,**kw)
    record(family,case,'one mocked cancellation' if expect_cancel else 'zero cancellations; original protection preserved; no exception',obs,ok)

start=time.monotonic()
promote_case('control_promotion','valid flow and book',True)
for v in ['Infinity','NaN','sNaN','invalid','-Infinity',None,'-0.01','0.57']+[str(D(10001+rng.randrange(10000))/10000) for _ in range(16)]:
    promote_case('promotion_ratio',str(v),ratio=v)
for v in ['Infinity','NaN','sNaN','invalid','-Infinity',None,'0','-1']:
    promote_case('promotion_cvd',str(v),cvd=v)
# Config explicitly requires sequence-verified book for entry. Promotion policy is a proposed safety invariant, not an exchange contract.
promote_case('promotion_sequence_candidate','sequence not verified',sequence=False)
for v in ['-0.1','Infinity','-Infinity','NaN','invalid']:
    promote_case('promotion_policy',v,promote_policy={'promote_buy_ratio':v})
# Missing identity is invalid in a raw account-wide open-orders response.
for row in [{},{'orderId':10,'type':'LIMIT'},{'symbol':'ADAUSDT','type':'LIMIT'}, {'symbol':'ADAUSDT','orderId':-1,'type':'LIMIT'},{'symbol':'ADAUSDT','orderId':'bad','type':'LIMIT'},{'symbol':'ADAUSDT','orderId':True,'type':'LIMIT'}]:
    promote_case('preflight_open_orders',json.dumps(row),mutate=lambda ex,row=row:setattr(ex._api,'privateGetOpenOrders',lambda params:[row]))
for raw in [None,{},'bad']:
    promote_case('control_preflight','bad top-level '+repr(raw),mutate=lambda ex,raw=raw:setattr(ex._api,'privateGetOpenOrders',lambda params:raw))
# Raw exchange metadata must identify the requested symbol.
def metadata_without_symbol(ex):
    original=ex._api.publicGetExchangeInfo
    def get(p):
        r=original(p);r['symbols'][0].pop('symbol');return r
    ex._api.publicGetExchangeInfo=get
promote_case('preflight_metadata','symbol omitted',mutate=metadata_without_symbol)
# Isolate existing known missing trailing-filter exception as a separate historical regression.
def no_trailing_filter(ex):
    original=ex._api.publicGetExchangeInfo
    def get(p):
        r=original(p);r['symbols'][0]['filters']=[f for f in r['symbols'][0]['filters'] if f['filterType']!='TRAILING_DELTA'];return r
    ex._api.publicGetExchangeInfo=get
promote_case('known_trailing_filter','missing filter',mutate=no_trailing_filter)

# Child status must agree with quantity even if raw status is missing.
for status,amount,filled,raw_status,block in [
    ('closed',10,10,'FILLED',False),('open',10,1,'PARTIALLY_FILLED',False),('canceled',10,1,'CANCELED',False),
    ('closed',10,1,None,True),('closed',10,0,None,True),('open',10,10,None,True),('closed',10,1,'FILLED',True),
    ('open',10,10,'PARTIALLY_FILLED',True)]+[('closed',n, n-1,None,True) for n in rng.sample(range(20,5000),16)]:
    row={'id':'123','clientOrderId':'child','symbol':PAIR,'side':'sell','status':status,'amount':str(amount),'filled':str(filled),'remaining':str(amount-filled),'cost':str(filled*2),'info':{'orderId':123,'clientOrderId':'child','symbol':'ADAUSDT','side':'SELL'}}
    if raw_status:row['info']['status']=raw_status
    try:verify_child(row,order_id='123',client_id='child',pair=PAIR);obs='accepted';ok=not block
    except RecoveryBlocked as exc:obs=str(exc);ok=block
    record('child_status_quantity',repr((status,amount,filled,raw_status)), 'block' if block else 'accept',obs,ok)

# Receipt and economic projection must not turn cumulative fills above original quantity into owned assets.
for amount,filled in [(10,10),(10,5),(10,11),(0,1)]+[(n,n+rng.randrange(1,10)) for n in rng.sample(range(20,5000),16)]:
    order={'id':'123','clientOrderId':'W','symbol':PAIR,'side':'buy','amount':str(amount),'filled':str(filled),'cost':str(filled*2),'timestamp':1000}
    execution={'id':'1','order':'123','symbol':PAIR,'side':'buy','amount':str(filled),'cost':str(filled*2),'timestamp':1000,'fee':{'currency':'USDT','cost':'0'}}
    block=amount<=0 or filled>amount
    try:
        item=receipt(PAIR,order,[execution]);data=merge_receipt(None,'fixture',PAIR,item)
        economic=project(data,[SimpleNamespace(order_id='123',safe_filled=str(filled),cost=str(filled*2),ft_order_side='buy')]);obs={'quantity':str(economic['quantity']),'basis':str(economic['basis'])};ok=not block and economic['quantity']==D(filled)
    except FeeEvidenceError as exc:obs=str(exc);ok=block
    record('canonical_overfill',f'amount={amount},filled={filled}','block' if block else 'accept',obs,ok)

# Manual registry duplicate-key ambiguity should fail closed instead of last-key-wins.
for first,second in [([],['ADAUSDT']),(['ADAUSDT'],[]),(['ADAUSDT'],['ADAUSDT'])]:
    with TemporaryDirectory() as td:
        p=Path(td)/'registry.json';doc=registry_document(second);text=json.dumps(doc);text=text.replace('"symbols":', '"symbols":'+json.dumps(first)+',"symbols":',1);p.write_text(text)
        try:decision=OwnerRegistry(p).decide(intent_id='i',pair=PAIR);obs={'allowed':decision.allowed};ok=False
        except RegistryError as exc:obs=str(exc);ok=True
        record('registry_duplicate_keys',repr((first,second)),'reject ambiguous registry',obs,ok)
with TemporaryDirectory() as td:
    p=Path(td)/'registry.json';p.write_text(json.dumps(registry_document(['ADAUSDT'])));decision=OwnerRegistry(p).decide(intent_id='i',pair=PAIR)
    record('control_registry','valid manually selected asset','allowed',decision.allowed,decision.allowed)

# Journal projection recovery must work even when the only received event is a duplicate.
for mode in ['deleted','truncated','intact']:
    with TemporaryDirectory() as td:
        p=Path(td)/'events.jsonl';event={'scope':'fixture','type':'EXCHANGE_EXECUTIONREPORT','pair':PAIR,'order_id':1,'execution_id':2,'event':{'X':'NEW'}}
        append_event(p,event);original=p.read_bytes()
        if mode=='deleted':p.unlink()
        if mode=='truncated':p.write_bytes(original[:5])
        replay=append_event(p,event);correct=p.exists() and p.read_bytes()==original
        with closing(sqlite3.connect(p.with_suffix('.sqlite'))) as db:
            count=db.execute('SELECT COUNT(*) FROM lifecycle_events').fetchone()[0]
        db_check(p.with_suffix('.sqlite'))
        record('journal_projection',mode,'one durable event and byte-identical JSONL recovered',{'rows':count,'projection_restored':correct,'new_event':replay['_new_event']},correct and count==1 and replay['_new_event'] is False)

# Genuine SQLite submission claim concurrency control: two independent connections race.
for i in range(8):
    with TemporaryDirectory() as td:
        p=Path(td)/'ext.sqlite';a=StateStore(p);b=StateStore(p);a.put_intent(intent_id='i',pair=PAIR,signal_id='s',halal_allowed=True,registry_sha256='fixture',nominal_usdt='250')
        args=dict(intent_id='i',pair=PAIR,ids={'list_client_id':'L','working_client_id':'W','tp_client_id':'TP','sl_client_id':'SL'},expected_qty='9.98',payload=fixed_payload('i'))
        with ThreadPoolExecutor(max_workers=2) as pool:outcomes=list(pool.map(lambda s:s.claim_entry_submission(**args),[a,b]))
        restart=StateStore(p);retry=restart.claim_entry_submission(**args);db_check(p)
        # Logical backup/restore check; never touches runtime databases.
        backup=Path(td)/'backup.sqlite'
        with closing(sqlite3.connect(p)) as src,closing(sqlite3.connect(backup)) as dst:src.backup(dst);same=list(src.iterdump())==list(dst.iterdump())
        db_check(backup)
        ok=outcomes.count(True)==1 and retry is False and same
        record('control_atomic_claim',str(i),'one claim; restart rejects retry; backup logical equality',{'claims':outcomes,'retry':retry,'backup_equal':same},ok)

mismatches=integrity();summary=defaultdict(Counter)
for r in results:summary[r['family']][r['status']]+=1
files=['execution_manager.py','market_data.py','binance_order_lists.py','recovery_contract.py','canonical_fees.py','registry.py','durable_journal.py','state_store.py']
source={name:hashlib.sha256((ROOT/'owner/owner/freqtrade/binana'/name).read_bytes()).hexdigest() for name in files}
receipt_out={'scope':'materialized candidate bundle, synthetic offline inputs','bundle_id':manifest['bundle_id'],'seed':SEED,'python':sys.version,'platform':platform.system()+'-'+platform.release()+'-'+platform.machine(),'sqlite':sqlite3.sqlite_version,'sqlite_integrity_checks':sqlite_checks,'manifest_count':len(manifest['files']),'manifest_mismatches_after':mismatches,'source_sha256':source,'counts':dict(Counter(r['status'] for r in results)),'families':{k:dict(v) for k,v in summary.items()},'elapsed_seconds':round(time.monotonic()-start,3),'cases':results}
OUT.write_text(json.dumps(receipt_out,indent=2)+'\n');print(json.dumps({k:v for k,v in receipt_out.items() if k!='cases'},indent=2));sys.exit(2 if mismatches else 1 if receipt_out['counts'].get('FAIL') else 0)
