"""Read-only synthetic contract checks on the immutable BINANA TestNet bundle.
No exchange network, live data, credentials, subprocess, or production writes.
Exit 1: asserted contract gap. Exit 2: harness failure or changed bundle.
"""
import sys, os, hashlib, json, random, time, platform, sqlite3
from pathlib import Path
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch
from collections import Counter, defaultdict
from copy import deepcopy
ROOT=Path(sys.argv[1]).resolve(); OUT=Path(sys.argv[2]).resolve()
manifest=json.loads((ROOT/'BUNDLE_MANIFEST.json').read_text())
assert manifest['execution_environment']=='testnet' and manifest['trading_authorized'] is False
assert manifest['bundle_id']==sys.argv[3]

def integrity():
    return [name for name,info in manifest['files'].items() if not (ROOT/name).is_file() or (ROOT/name).stat().st_size!=info['bytes'] or hashlib.sha256((ROOT/name).read_bytes()).hexdigest()!=info['sha256']]
assert not integrity()
blocked=[]
def guard(event,args):
    if event in {'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','socket.bind','subprocess.Popen','os.system','os.exec','os.posix_spawn'}:
        blocked.append(event);raise RuntimeError('OFFLINE_GUARD:'+event)
sys.addaudithook(guard)
os.chdir(OUT.parent/'scratch')
sys.path.insert(0,str(ROOT/'owner/owner'))
from freqtrade.binana.binance_order_lists import BinanceOrderLists,OrderListError
from freqtrade.binana.recovery_contract import RecoveryBlocked,recovery_boundary_action,classify_executability,verify_child,native_exit_working
from freqtrade.binana.protection_plan import provisional_plan,ProtectionPlanError
from freqtrade.binana.market_data import MarketDataService,MarketSnapshot
from freqtrade.binana.quality_gate import bullish_flow_reason
PAIR='ADA/USDT'; SYMBOL='ADAUSDT'; NOW=1796212800; start=time.monotonic(); rows=[]

def check(family,case,fn,expect, *, review=False):
    try: observed=fn()
    except (OrderListError,RecoveryBlocked,ProtectionPlanError,ValueError,ArithmeticError) as exc: observed='BLOCKED:'+type(exc).__name__+':'+str(exc)
    except Exception as exc:
        rows.append({'family':family,'case':str(case),'expected':str(expect),'observed':type(exc).__name__+':'+str(exc),'status':'ERROR'});return
    if expect=='BLOCKED':ok=isinstance(observed,str) and observed.startswith('BLOCKED:')
    else:ok=observed==expect
    rows.append({'family':family,'case':str(case),'expected':str(expect),'observed':str(observed),'status':'PASS' if ok else ('REVIEW' if review else 'FAIL')})

# A. Cache expiry boundary. Earlier source finding; this is a fresh reproduction, not a new defect claim.
for age in [0,0.0001,19.9999,20,20.0001,21,-0.001,-1,-60,float('inf'),float('-inf'),float('nan')]:
    def cache(age=age):
        m=MarketDataService(None,'unused',{})
        m.cache[PAIR]=MarketSnapshot(PAIR,NOW-age,'GOOD','1','1.01','100','1000','1000','0','0','1000000','0.7','100','fresh','fixture')
        with patch('freqtrade.binana.market_data.time',return_value=NOW):return m.get(PAIR) is not None
    check('cache_age',repr(age),cache,0<=age<=20)

# B. Reference-price schema and timestamp. TestNet REST documents integer timestamp when price was valid.
for name,stamp in [('valid',NOW*1000),('missing',None),('null',None),('boolean',True),('negative',-1),('fraction',NOW*1000+0.5),('string',str(NOW*1000)),('nonfinite',float('inf')),('future',NOW*1000+60000),('old',NOW*1000-86400000)]:
    def ref(name=name,stamp=stamp):
        response={'symbol':SYMBOL,'referencePrice':'1.00'}
        if name!='missing':response['timestamp']=stamp
        o=BinanceOrderLists(SimpleNamespace(publicGetReferencePrice=lambda _:response))
        return o._reference_price(SYMBOL)
    check('reference_timestamp',name,ref,D('1') if name=='valid' else 'BLOCKED',review=name in {'future','old'})

# C. Actual preflight with an independently defined exchange fixture. No mutation methods exist.
base_filters=[{'filterType':'PRICE_FILTER','minPrice':'0.0001','maxPrice':'1000','tickSize':'0.0001'}, {'filterType':'LOT_SIZE','minQty':'0.01','maxQty':'1000000','stepSize':'0.01'}, {'filterType':'NOTIONAL','minNotional':'0.1','maxNotional':'1000000000'}, {'filterType':'PERCENT_PRICE','multiplierDown':'0.2','multiplierUp':'5','avgPriceMins':5}, {'filterType':'MAX_POSITION','maxPosition':'100'}]
plan=provisional_plan(intent_id='offline',pair=PAIR,quantity='10',entry_limit='1',tick_size='.0001',target_fraction='.02',stop_fraction='.02',stop_limit_buffer_fraction='.001')
class PublicFixture:
    def __init__(self,filters,balances,orders):self.filters=filters;self.balances=balances;self.orders=orders
    def publicGetExchangeInfo(self,params):return {'symbols':[{'symbol':SYMBOL,'status':'TRADING','ocoAllowed':True,'otoAllowed':True,'allowTrailingStop':True,'filters':self.filters}]}
    def privateGetMyFilters(self,params):return {'symbolFilters':[],'exchangeFilters':[],'assetFilters':[]}
    def publicGetReferencePrice(self,params):return {'symbol':SYMBOL,'referencePrice':'1','timestamp':NOW*1000}
    def privateGetOpenOrders(self,params):return self.orders
    def privateGetOpenOrderList(self):return []
    def privateGetAccount(self,params):return {'balances':[{'asset':'ADA',**self.balances}]}

def preflight(filters=None,balances=None,orders=None):
    obj=BinanceOrderLists(PublicFixture(deepcopy(base_filters if filters is None else filters),{'free':'0','locked':'0'} if balances is None else balances,[] if orders is None else orders))
    evidence=obj.preflight(plan,pending_quantity=D('9.99'),otoco=True)
    return 'ACCEPTED' if evidence['symbol']==SYMBOL and evidence['additional_orders']==3 else 'UNEXPECTED'
check('preflight_control','valid full fixture',preflight,'ACCEPTED')
for key in ['minPrice','maxPrice','tickSize']:
    f=deepcopy(base_filters);del f[0][key]
    check('price_filter_schema','missing '+key,lambda f=f:preflight(filters=f),'BLOCKED')
for key in ['minPrice','maxPrice','tickSize']:
    f=deepcopy(base_filters);f[0][key]='0'
    check('price_filter_schema','explicit disabled '+key,lambda f=f:preflight(filters=f),'ACCEPTED')
for key in ['minPrice','maxPrice','tickSize']:
    f=deepcopy(base_filters);f[0][key]='-1'
    check('price_filter_schema','negative '+key,lambda f=f:preflight(filters=f),'BLOCKED')
for fmin,expected in [('0.1','ACCEPTED'),('9','ACCEPTED'),('100','BLOCKED')]:
    f=deepcopy(base_filters)+[{'filterType':'MIN_NOTIONAL','minNotional':fmin,'applyToMarket':True,'avgPriceMins':5}]
    check('simultaneous_notional_filters',f'MIN_NOTIONAL={fmin}',lambda f=f:preflight(filters=f),expected)
for label,free,locked,expected in [('valid-zero','0','0','ACCEPTED'),('valid-boundary','80','10','ACCEPTED'),('valid-over-limit','90','1','BLOCKED'),('negative-free','-1','10','BLOCKED'),('negative-locked','10','-1','BLOCKED'),('negative-total','-1','0','BLOCKED'),('nonfinite','Infinity','0','BLOCKED')]:
    check('max_position_balance',label,lambda free=free,locked=locked:preflight(balances={'free':free,'locked':locked}),expected)
for label,quantities,expected in [('valid pending',[('20','5')],'ACCEPTED'),('valid at cap',[('90','0')],'ACCEPTED'),('valid over cap',[('91','0')],'BLOCKED'),('one impossible filled quantity',[('10','11')],'BLOCKED'),('impossible offset by valid pending',[('10','11'),('20','1')],'BLOCKED'),('negative orig',[('-1','0'),('20','1')],'BLOCKED'),('negative executed',[('10','-1')],'BLOCKED')]:
    orders=[{'symbol':SYMBOL,'orderId':i+1,'type':'LIMIT','side':'BUY','origQty':q,'executedQty':filled} for i,(q,filled) in enumerate(quantities)]
    check('max_position_pending',label,lambda orders=orders:preflight(orders=orders),expected)

# D. Recovery-boundary differential test. Reference is integer interval comparison, not production Decimal code.
for seed in (2026120217,2026120218,2026120219):
    rng=random.Random(seed)
    for i in range(1000):
        stop=rng.randint(1,999999); tp=stop+rng.randint(1,100000); px=rng.choice([stop,tp,max(1,stop-1),tp+1,rng.randint(1,tp+100000)])
        expect='STOP_EXIT' if px<=stop else ('TARGET_EXIT' if px>=tp else 'REPROTECT')
        # fixed-point strings vary scale, preserving the integer reference comparison.
        factor=D(10)**(-rng.randrange(0,9))
        check('recovery_boundary_integer_oracle',f'{seed}:{i}',lambda px=px,stop=stop,tp=tp,factor=factor:recovery_boundary_action(str(px*factor),str(stop*factor),str(tp*factor)),expect)
for px,st,tp in [('0','1','2'),('-1','1','2'),('1','0','2'),('1','2','2'),('1','3','2'),('NaN','1','2'),('1','Infinity','2')]:
    check('recovery_boundary_invalid',f'{px},{st},{tp}',lambda px=px,st=st,tp=tp:recovery_boundary_action(px,st,tp),'BLOCKED')

# E. Entry flow threshold domain. This is configuration validation, separate from previously tested trailing promotion.
for label,threshold,expected in [('valid','.52',True),('strict','.8',False),('zero','0',True),('negative','-.1',False),('over one','1.1',False),('infinite','Infinity',False),('nan','NaN',False)]:
    check('entry_flow_threshold',label,lambda threshold=threshold:bullish_flow_reason(SimpleNamespace(flow_status='fresh',taker_buy_ratio_60s='0.7',cvd_quote_60s='100'),{'normal_buy_ratio':threshold})=='',expected,review=label=='negative')

# F. OCO activation evidence workingTime type. Both children verified by the real identity validator.
fixed={'mode':'FIXED_OCO','tp_price':'1.02','stop_limit':'0.97','stop_trigger':'0.98'}
def native(stamp):
    tp={'id':'11','symbol':PAIR,'side':'sell','status':'canceled','clientOrderId':'TP','filled':'0','amount':'10','remaining':'10','cost':'0','info':{'type':'LIMIT_MAKER','orderListId':1,'price':'1.02','status':'CANCELED','origQty':'10','executedQty':'0','cummulativeQuoteQty':'0'}}
    sl={'id':'12','symbol':PAIR,'side':'sell','status':'open','clientOrderId':'SL','filled':'0','amount':'10','remaining':'10','cost':'0','info':{'type':'STOP_LOSS_LIMIT','timeInForce':'GTC','orderListId':1,'price':'0.97','stopPrice':'0.98','status':'NEW','isWorking':True,'workingTime':stamp,'origQty':'10','executedQty':'0','cummulativeQuoteQty':'0'}}
    verify_child(tp,order_id=11,client_id='TP',pair=PAIR);verify_child(sl,order_id=12,client_id='SL',pair=PAIR)
    return native_exit_working(tp,sl,'10',plan=fixed,order_list_id=1)
for label,stamp,expected in [('valid',NOW*1000,True),('negative sentinel',-1,False),('boolean',True,False),('fractional',NOW*1000+.5,False),('string',str(NOW*1000),False),('negative fraction',-.5,False)]:
    check('native_exit_working_time',label,lambda stamp=stamp:native(stamp),expected)

bad=integrity(); counts=Counter(r['status'] for r in rows); families=defaultdict(Counter)
for r in rows:families[r['family']][r['status']]+=1
result={'audit_baseline_commit':'516cd268150fe39cda29cf9657390d8fd524b3df','bundle_id':manifest['bundle_id'],'manifest_count':len(manifest['files']),'manifest_mismatches_after':bad,'offline_guard_blocked_events':blocked,'platform':platform.machine(),'python':platform.python_version(),'sqlite':sqlite3.sqlite_version,'seconds':time.monotonic()-start,'counts':dict(counts),'families':{k:dict(v) for k,v in families.items()},'cases':rows,'scope':'offline synthetic unit/component, no exchange or Oracle','notes':'REVIEW = proposed safety policy needing validation, not proven contract violation'}
OUT.write_text(json.dumps(result,indent=2,allow_nan=False)+'\n')
print(json.dumps({k:v for k,v in result.items() if k not in {'cases'}},indent=2))
sys.exit(2 if bad or blocked or counts['ERROR'] else (1 if counts['FAIL'] else 0))
