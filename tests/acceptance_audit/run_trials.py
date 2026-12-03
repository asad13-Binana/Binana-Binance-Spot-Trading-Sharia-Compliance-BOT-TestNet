"""Offline randomized component checks against an extracted BINANA TestNet release.
No account, exchange endpoint, live data, deployment or GitHub mutation.
Usage: python -B run_trials.py /path/to/oracle-bundle /path/to/results.json
"""
import sys, json, random, hashlib, time, csv, math, tempfile, pathlib, sqlite3, copy, platform, collections
from decimal import Decimal as D
from fractions import Fraction as F
from types import SimpleNamespace
from dataclasses import asdict
from pathlib import Path
from collections import Counter, defaultdict
N=46050
SEED=20261202
root=Path(sys.argv[1]).resolve(); out=Path(sys.argv[2]).resolve()
# No imported application code may open an external connection, launch a process,
# or resolve a host. All order methods below receive fake exchange objects.
def guard(event,args):
    if event in {'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','subprocess.Popen','os.system','os.exec','os.posix_spawn'}:
        raise RuntimeError('OFFLINE_GUARD:'+event)
sys.addaudithook(guard)
sys.path[:0]=[str(root/'owner/owner'),str(root/'owner/tests')]
from freqtrade.binana.protection_plan import provisional_plan, saved_fixed_plan, trailing_plan, ProtectionPlanError
from freqtrade.binana.binance_order_lists import BinanceOrderLists, OrderListUnknown
from freqtrade.binana.recovery_contract import verify_child, scoped_open_orders, RecoveryBlocked, residual_quantity
from freqtrade.binana.execution_manager import BinanaExecutionManager, AdmissionRejected, PreparedAdmission
from freqtrade.binana.market_data import MarketDataService
from freqtrade.binana.quality_gate import bullish_flow_reason
from test_entry_submission_once import CompletedListExchange, coordinator
rng=random.Random(SEED)
# Frozen before execution. One randomly selected family per trial; fresh inputs.
# Weights are deliberately stress-test weights, NOT measured production probabilities.
weights=[('ack_identity',20),('child_evidence',16),('fixed_plan',14),('trailing_plan',14),('saved_plan',10),('open_orders',10),('market_book',10),('residual',5),('entry_lifecycle',1)]
assert sum(w for _,w in weights)==100
families=[f for f,w in weights for _ in range(w)]

def plan_inputs(r,i):
    tick=D(1).scaleb(-r.randint(2,6)); price=tick*r.randint(10000,1000000); qty=D(r.randint(1,100000))/100
    target=D(r.randint(20,300))/10000; stop=D(r.randint(20,300))/10000; buf=stop*D(r.randint(0,80))/100; fee=D(r.randint(0,30))/10000
    return dict(intent_id=f'i-{i}',pair='ADA/USDT',quantity=qty,entry_limit=price,tick_size=tick,target_fraction=target,stop_fraction=stop,stop_limit_buffer_fraction=buf,estimated_exit_fee_fraction=fee)

def must_block(call,errors):
    try: value=call()
    except errors: return True,'rejected'
    return False,repr(value)[:450]

def check_ack(r,i):
    base=r.randrange(1,10**12); lid=f'L{i}'; ids=[f'W{i}',f'T{i}',f'S{i}']; mode=r.choice(['valid','valid','wrong_list','wrong_symbol','missing_child','duplicate_child','duplicate_order_id','bool_id','empty_response','wrong_side','wrong_parent','malformed_reports','conflicting_report'])
    response={'listClientOrderId':lid,'symbol':'ADAUSDT','orderListId':base,'orders':[{'clientOrderId':c,'orderId':base+j+1,'symbol':'ADAUSDT','side':'BUY' if j==0 else 'SELL','orderListId':base} for j,c in enumerate(ids)]}
    if mode=='wrong_list':response['listClientOrderId']+='x'
    elif mode=='wrong_symbol':response['symbol']='BTCUSDT'
    elif mode=='missing_child':response['orders'].pop()
    elif mode=='duplicate_child':response['orders'].append(copy.deepcopy(response['orders'][0]))
    elif mode=='duplicate_order_id':response['orders'][2]['orderId']=response['orders'][1]['orderId']
    elif mode=='bool_id':response['orderListId']=True
    elif mode=='empty_response':response={}
    elif mode=='wrong_side':response['orders'][0]['side']='SELL'
    elif mode=='wrong_parent':response['orders'][1]['orderListId']=base+1
    elif mode=='malformed_reports':response['orderReports']={}
    elif mode=='conflicting_report':response['orderReports']=[dict(response['orders'][0],orderId=base+99)]
    call=lambda:BinanceOrderLists._extract_ids(response,list_client_id=lid,working_client_id=ids[0],tp_client_id=ids[1],sl_client_id=ids[2],pair='ADA/USDT')
    if mode!='valid':ok,obs=must_block(call,OrderListUnknown);return mode,ok,obs,response
    got=call();ok=[got.order_list_id,got.working_order_id,got.tp_order_id,got.sl_order_id]==list(map(str,range(base,base+4)));return mode,ok,repr(got),response

def check_child(r,i):
    amount=D(r.randint(2,100000))/100; filled=amount*D(r.randint(1,99))/100; oid=r.randrange(1,10**12); client=f'C{i}'; cost=filled*D(r.randint(1,1000))/100
    row={'id':str(oid),'clientOrderId':client,'symbol':'ADA/USDT','side':'sell','status':'open','amount':str(amount),'filled':str(filled),'remaining':str(amount-filled),'cost':str(cost),'info':{'orderId':oid,'clientOrderId':client,'symbol':'ADAUSDT','side':'SELL','origQty':str(amount),'executedQty':str(filled),'cummulativeQuoteQty':str(cost),'status':'PARTIALLY_FILLED'}}
    mode=r.choice(['valid','valid','id','client','side','status','negative_fill','overfill','remaining','raw_cost','raw_status','nan'])
    if mode=='id':row['id']=str(oid+1)
    elif mode=='client':row['clientOrderId']+='x'
    elif mode=='side':row['side']='buy'
    elif mode=='status':row['status']='unknown'
    elif mode=='negative_fill':row['filled']='-1'
    elif mode=='overfill':row['filled']=str(amount+1)
    elif mode=='remaining':row['remaining']=str(amount-filled+1)
    elif mode=='raw_cost':row['info']['cummulativeQuoteQty']=str(cost+1)
    elif mode=='raw_status':row['info']['status']='FILLED'
    elif mode=='nan':row['filled']='NaN'
    call=lambda:verify_child(row,order_id=oid,client_id=client,pair='ADA/USDT')
    if mode!='valid':ok,obs=must_block(call,RecoveryBlocked);return mode,ok,obs,row
    got=call();return mode,got==row,'accepted',row

def check_fixed(r,i):
    v=plan_inputs(r,i);mode=r.choice(['valid','valid','valid','negative_fee','zero_qty','negative_price','zero_tick','invalid_stop','invalid_buffer','nan_qty'])
    if mode=='negative_fee':v['estimated_exit_fee_fraction']=D('-.001')
    elif mode=='zero_qty':v['quantity']=D(0)
    elif mode=='negative_price':v['entry_limit']=-v['entry_limit']
    elif mode=='zero_tick':v['tick_size']=D(0)
    elif mode=='invalid_stop':v['stop_fraction']=D(1)
    elif mode=='invalid_buffer':v['stop_limit_buffer_fraction']=v['stop_fraction']
    elif mode=='nan_qty':v['quantity']='NaN'
    call=lambda:provisional_plan(**v)
    if mode!='valid':ok,obs=must_block(call,ProtectionPlanError);return mode,ok,obs,v
    got=call(); px,tick,target,stop,buf,fee=map(F,[v['entry_limit'],v['tick_size'],v['target_fraction'],v['stop_fraction'],v['stop_limit_buffer_fraction'],v['estimated_exit_fee_fraction']]);raw_stop=px*(1-stop)
    expected=(math.ceil(px*(1+target+fee)/tick)*tick,math.floor(raw_stop/tick)*tick,math.floor(raw_stop*(1-buf)/tick)*tick)
    ok=tuple(map(F,(got.tp_price,got.stop_trigger,got.stop_limit)))==expected and got.quantity==v['quantity'];return mode,ok,repr(got),v

def check_trailing(r,i):
    p=provisional_plan(**plan_inputs(r,i)); delta=r.randint(10,200); price=p.reference_price*D(r.randint(9500,11000))/10000; mode=r.choice(['geometry','geometry','geometry','filter','generation','fractional_delta'])
    low,high,gen=10,200,2
    if mode=='filter':delta=201+r.randint(0,100)
    elif mode=='generation':gen=1
    elif mode=='fractional_delta':delta=D(delta)+D('.5')
    expected=mode=='geometry' and F(price)*(1-F(delta)/10000)>=F(p.stop_trigger)
    v={'market_price':price,'trailing_delta_bips':delta,'min_bips':low,'max_bips':high,'generation':gen};call=lambda:trailing_plan(p,**v)
    if not expected:ok,obs=must_block(call,ProtectionPlanError);return mode+'_blocked',ok,obs,{'plan':asdict(p),**v}
    got=call();ok=got.generation==2 and got.trailing_delta_bips==delta and got.quantity==p.quantity and got.tp_price==p.tp_price and got.stop_trigger is None and got.stop_limit is None;return mode+'_accepted',ok,repr(got),{'plan':asdict(p),**v}

def check_saved(r,i):
    p=provisional_plan(**plan_inputs(r,i)); row=asdict(p);q=p.quantity*D(r.randint(1,100))/100; mode=r.choice(['valid','valid','wrong_intent','oversize','wrong_pair','negative_fee','invalid_geometry','wrong_generation'])
    if mode=='wrong_intent':row['intent_id']+='x'
    elif mode=='oversize':q=p.quantity+D('.01')
    elif mode=='wrong_pair':row['pair']='BTC/USDT'
    elif mode=='negative_fee':row['estimated_exit_fee_fraction']=D('-.001')
    elif mode=='invalid_geometry':row['stop_trigger']=row['reference_price']
    elif mode=='wrong_generation':row['generation']=2
    generation={'generation':1,'payload_json':json.dumps({'plan':row},default=str)}
    call=lambda:saved_fixed_plan(generation,intent_id=p.intent_id,pair=p.pair,quantity=q)
    if mode!='valid':ok,obs=must_block(call,ProtectionPlanError);return mode,ok,obs,{'row':row,'quantity':q}
    got=call();ok=got.quantity==q and got.reference_price==p.reference_price and got.tp_price==p.tp_price and got.stop_trigger==p.stop_trigger and got.stop_limit==p.stop_limit and got.estimated_exit_fee_fraction==p.estimated_exit_fee_fraction;return mode,ok,repr(got),{'row':row,'quantity':q}

def check_open(r,i):
    oid=r.randrange(1,10**12);mode=r.choice(['valid','empty','null','object','wrong_symbol','duplicate','bool_id','missing_id']);rows=[{'orderId':oid,'symbol':'ADAUSDT'}]
    if mode=='empty':rows=[]
    elif mode=='null':rows=None
    elif mode=='object':rows={}
    elif mode=='wrong_symbol':rows[0]['symbol']='BTCUSDT'
    elif mode=='duplicate':rows*=2
    elif mode=='bool_id':rows[0]['orderId']=False
    elif mode=='missing_id':rows[0].pop('orderId')
    def get(params):
        assert params=={'symbol':'ADAUSDT'}
        return rows
    call=lambda:scoped_open_orders(SimpleNamespace(privateGetOpenOrders=get),'ADA/USDT')
    if mode not in {'valid','empty'}:ok,obs=must_block(call,RecoveryBlocked);return mode,ok,obs,rows
    got=call();ok=got==([] if mode=='empty' else [dict(rows[0],id=str(oid))]);return mode,ok,repr(got),rows

def check_market(r,i):
    mid=D(r.randint(1000,100000))/100; b=mid; a=b*(1+D(r.randint(1,20))/10000);qty=D(20000)/b; mode=r.choice(['valid','valid','crossed','nonfinite_bid','nonfinite_qty','nonfinite_volume','empty_book','insufficient','flow_stale']);qv='5000000';flow='fresh'
    if mode=='crossed':a=b*(1-D(r.randint(1,20))/10000)
    elif mode=='nonfinite_bid':b=D('NaN')
    elif mode=='nonfinite_qty':qty=D('Infinity')
    elif mode=='nonfinite_volume':qv='Infinity'
    elif mode=='insufficient':qty=D('.00000001')
    elif mode=='flow_stale':flow='stale'
    book={'bids':[[str(b),str(qty)]],'asks':[[str(a),str(qty)]]}
    if mode=='empty_book':book['bids']=[]
    ctx={'spot_aggressive_flow':{'taker_buy_ratio_60s':'.65','cvd_quote_60s':'1000'},'l2_order_book':{'sequence_verified':True,'status':'fresh','depth_age_ms':10,'imbalance_20_quote':'.3'},'context_age_ms':10}
    ex=SimpleNamespace(fetch_l2_order_book=lambda *args:book,get_tickers=lambda **kw:{'ADA/USDT':{'quoteVolume':qv}})
    svc=MarketDataService(ex,'/nonexistent-offline-fixture',{});svc._context=lambda pair:(ctx,flow)
    got=svc.refresh('ADA/USDT',quote_budget='250')
    # A broken/crossed or nonfinite snapshot must not be classified execution-eligible.
    eligible=got.state in {'GOOD','ACCEPTABLE'} and not bullish_flow_reason(got,{}) and got.sequence_book_status=='fresh'
    ok=eligible==(mode=='valid');return mode,ok,repr(got),{'book':book,'volume':qv,'flow':flow}

def check_residual(r,i):
    o=D(r.randint(1,1000000))/1000; s=o*D(r.randint(0,100))/100; c=(o-s)*D(r.randint(0,100))/100; step=D(1).scaleb(-r.randint(1,5));mode=r.choice(['valid','valid','invalid_step','negative_sold','oversold','nonfinite'])
    if mode=='invalid_step':step=D(0)
    elif mode=='negative_sold':s=D(-1)
    elif mode=='oversold':s=o+c+1
    elif mode=='nonfinite':c=D('NaN')
    v=[o,s,c,step];call=lambda:residual_quantity(*v)
    if mode!='valid':ok,obs=must_block(call,RecoveryBlocked);return mode,ok,obs,v
    got=call();expect=math.floor(min(F(o-s),F(c))/F(step))*F(step);return mode,F(got)==expect,str(got),v

def check_lifecycle(r,i):
    mode=r.choice(['accepted','timeout_after_accept','malformed_ack']);nretry=r.randint(1,4);amount=D(r.randint(100,5000))/100;rate=D(r.randint(5000,20000))/10000
    class Fake(CompletedListExchange):
        def privatePostOrderListOtoco(self,params):
            res=super().privatePostOrderListOtoco(params)
            return {} if mode=='malformed_ack' else res
    with tempfile.TemporaryDirectory(prefix='binana-trial-',dir='/dev/shm' if Path('/dev/shm').is_dir() else None) as td:
        path=Path(td)/'state.sqlite';ex=Fake();ex.timeout_after_accept=mode=='timeout_after_accept';m=coordinator(path,ex)
        m.store.put_intent(intent_id='intent',pair='ADA/USDT',signal_id='3',halal_allowed=True,registry_sha256='registry',nominal_usdt='250',state='RESERVED')
        def submit(m):return m.submit_entry(pair='ADA/USDT',amount=float(amount),rate=float(rate),enter_tag='3')
        if mode=='accepted':first=submit(m);firstok=first['status']=='closed';obs=[first['status']]
        else:
            try: first=submit(m);firstok=False;obs=[repr(first)]
            except AdmissionRejected as e:firstok=str(e)=='ENTRY_SUBMISSION_UNKNOWN';obs=[str(e)]
        # New coordinator, same durable state, independently observed transport ledger.
        for j in range(nretry):
            m=coordinator(path,ex)
            try:submit(m);firstok=False;obs.append('unexpected second submission')
            except AdmissionRejected as e: firstok=firstok and str(e)=='ENTRY_SUBMISSION_ALREADY_CLAIMED';obs.append(str(e))
        with sqlite3.connect(path) as c:
            integrity=c.execute('PRAGMA integrity_check').fetchone()[0];fk=c.execute('PRAGMA foreign_key_check').fetchall()
        ok=firstok and len(ex.accepted)==1 and m.store.occupied_count()==1 and integrity=='ok' and not fk and (mode=='accepted' or m.store.has_blockers())
        return mode,ok,repr({'events':obs,'post_count':len(ex.accepted),'integrity':integrity,'foreign_key_errors':len(fk),'occupied':m.store.occupied_count()}),{'amount':amount,'rate':rate,'retries':nretry}

checks=dict(ack_identity=check_ack,child_evidence=check_child,fixed_plan=check_fixed,trailing_plan=check_trailing,saved_plan=check_saved,open_orders=check_open,market_book=check_market,residual=check_residual,entry_lifecycle=check_lifecycle)
manifest=json.loads((root/'BUNDLE_MANIFEST.json').read_text()); bad=[]
for name,record in manifest['files'].items():
    p=root/name
    if not p.is_file() or p.stat().st_size!=record['bytes'] or hashlib.sha256(p.read_bytes()).hexdigest()!=record['sha256']:bad.append(name)
assert not bad and manifest['execution_environment']=='testnet'
start=time.monotonic(); totals=defaultdict(Counter); modes=defaultdict(Counter); examples={}; errors=[]; records=out.with_suffix('.csv')
with records.open('w',newline='') as f:
    writer=csv.writer(f);writer.writerow(['trial','family','scenario','result','input_sha256','observation'])
    for i in range(1,N+1):
        family=rng.choice(families)
        # Each trial has its own PRNG stream drawn before invoking bot code.
        rr=random.Random(rng.getrandbits(128))
        try: mode,ok,obs,inputs=checks[family](rr,i);status='PASS' if ok else 'FAIL'
        except Exception as e:
            mode='unexpected_exception';status='ERROR';obs=f'{type(e).__name__}: {e}';inputs={};errors.append({'trial':i,'family':family,'error':obs})
        h=hashlib.sha256(json.dumps(inputs,sort_keys=True,default=str).encode()).hexdigest()
        totals[family][status]+=1;modes[family+'/'+mode][status]+=1
        writer.writerow([i,family,mode,status,h,obs if status!='PASS' else ''])
        if status!='PASS':examples.setdefault(family+'/'+mode,{'trial':i,'status':status,'input':inputs,'observation':obs})
        if i%10000==0: print('completed',i,dict(Counter({s:sum(t[s] for t in totals.values()) for s in ('PASS','FAIL','ERROR')})),flush=True)
result={'requested':N,'completed':sum(sum(t.values()) for t in totals.values()),'seed':SEED,'weights':weights,'scope':'Synthetic offline component and mocked owner-entry lifecycle; not representative operational trials','environment':manifest['execution_environment'],'bundle_id':manifest['bundle_id'],'manifest_entries':len(manifest['files']),'manifest_mismatches':bad,'python':platform.python_version(),'sqlite':sqlite3.sqlite_version,'elapsed_seconds':round(time.monotonic()-start,3),'totals':{s:sum(t[s] for t in totals.values()) for s in ('PASS','FAIL','ERROR')},'families':totals,'scenarios':modes,'failure_examples':examples,'errors':errors,'records_sha256':hashlib.sha256(records.read_bytes()).hexdigest()}
out.write_text(json.dumps(result,indent=2,default=str));print(json.dumps({k:v for k,v in result.items() if k not in {'scenarios','failure_examples','errors'}},indent=2),flush=True)

sys.exit(2 if result['totals']['ERROR'] or result['completed'] != N else 1 if result['totals']['FAIL'] else 0)
