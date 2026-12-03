"""Offline operator exit sizing and package/CCXT route validation; no real API calls."""
import sys,os,json,math,hashlib,random,copy,asyncio
from pathlib import Path
from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace
from collections import Counter,defaultdict
R=Path(sys.argv[1]).resolve();O=Path(sys.argv[2]).resolve();S=O.parent/'scratch';os.chdir(S)
m=json.loads((R/'BUNDLE_MANIFEST.json').read_text());assert m['execution_environment']=='testnet';assert m['bundle_id']==sys.argv[3]
def integrity():return [k for k,v in m['files'].items() if not (R/k).is_file() or (R/k).stat().st_size!=v['bytes'] or hashlib.sha256((R/k).read_bytes()).hexdigest()!=v['sha256']]
assert not integrity();blocked=[]
def guard(e,a):
 if e in {'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','socket.bind','subprocess.Popen','os.system','os.exec','os.posix_spawn'}:blocked.append(e);raise RuntimeError('OFFLINE_GUARD:'+e)
sys.addaudithook(guard)
sys.path[:0]=[str(S/'staged'),str(R/'services')]
from freqtrade.binana.operator_exit import OperatorExit,MarketBelowMinimum
from freqtrade.binana.recovery_contract import RecoveryBlocked
from freqtrade.binana.environment import validate_runtime_contract,BinanaConfigError,assert_spot_pair,fence_ccxt_transport,execution_rest_endpoint,private_stream_endpoint,package_environment
from freqtrade.exceptions import OperationalException
records=[]
def check(f,c,expected,fn):
 try:ok,obs=fn();status='PASS' if ok else 'FAIL'
 except Exception as e:status='ERROR';obs={'exception':type(e).__name__,'message':str(e)[:160]}
 records.append({'family':f,'case':str(c),'expected':expected,'observed':obs,'status':status})
def exit_case(rng):
 # exact integer oracle, with intersecting quantity steps and one/two notional filters.
 owned=rng.randint(0,100000);s1=rng.randint(1,17);s2=rng.randint(0,17);mn1=rng.randint(0,50);mn2=rng.randint(0,50);mx1=rng.randint(100,120000);mx2=rng.randint(100,120000);p=rng.randint(1,10000)
 n1=rng.randint(0,50000);n2=rng.randint(0,50000);maxn=rng.randint(max(1,n2),1000000000);a1=rng.choice([True,False]);a2=rng.choice([True,False]);a3=rng.choice([True,False])
 def q(v):return str(D(v)/100)
 # notional units are 1/10000
 def n(v):return str(D(v)/10000)
 filters=[{'filterType':'LOT_SIZE','minQty':q(mn1),'maxQty':q(mx1),'stepSize':q(s1)},{'filterType':'MARKET_LOT_SIZE','minQty':q(mn2),'maxQty':q(mx2),'stepSize':q(s2)},{'filterType':'MIN_NOTIONAL','minNotional':n(n1),'applyToMarket':a1,'avgPriceMins':0},{'filterType':'NOTIONAL','minNotional':n(n2),'maxNotional':n(maxn),'applyMinToMarket':a2,'applyMaxToMarket':a3,'avgPriceMins':0}]
 l=math.lcm(s1,s2 or 1);target=(owned//l)*l
 expected='size'
 if target>min(mx1,mx2):expected='OPERATOR_ABOVE_MAX_QTY'
 elif a3 and target*p>maxn:expected='OPERATOR_ABOVE_MAX_NOTIONAL'
 elif target==0 or target<max(mn1,mn2):expected='OPERATOR_REMAINDER_NOT_EXECUTABLE'
 elif (a1 and target*p<n1) or (a2 and target*p<n2):expected='OPERATOR_BELOW_MIN_NOTIONAL'
 price=D(p)/100;engine=OperatorExit();engine.order_lists=SimpleNamespace(_reference_price=lambda symbol:price,_percent_basis=lambda symbol,rule,ref:ref)
 try:v=engine._operator_market_quantity('ADA/USDT',D(owned)/100,filters,price);actual='size';ok=expected=='size' and v==D(target)/100
 except RecoveryBlocked as e:actual=str(e);ok=actual==expected;v=None
 return ok,{'expected_status':expected,'observed_status':actual,'quantity':str(v) if v is not None else None,'owned_units':owned,'step_units':[s1,s2]}
for seed in [2026120208,2026120209]:
 rng=random.Random(seed)
 for i in range(1000):check('operator_exit_integer_oracle',f'{seed}:{i}','quantity obeys both lot and notional filters; dust and maxima fail closed',lambda:exit_case(rng))

cfg={'trading_mode':'spot','margin_mode':'','stake_currency':'USDT','stake_amount':250,'max_open_trades':4,'timeframe':'5m','force_entry_enable':False,'position_adjustment_enable':False,'exchange':{'name':'binance','binana_testnet':True},'binana':{'enabled':True,'environment':'testnet','spot_only':True,'allow_live':False,'single_halal_decision':True,'allocation_usdt':'1000','testnet_epoch_id':'synthetic-epoch'}}
def cfgcheck(path,value,want):
 c=copy.deepcopy(cfg);a=c
 for p in path[:-1]:a=a[p]
 if path:a[path[-1]]=value
 try:validate_runtime_contract(c);ok=True
 except BinanaConfigError:ok=False
 return ok==want,{'accepted':ok}
checks=[([],None,True),(['binana','environment'],'live',False),(['binana','enabled'],False,False),(['binana','spot_only'],False,False),(['binana','allow_live'],True,False),(['binana','single_halal_decision'],False,False),(['binana','testnet_epoch_id'],'',False),(['trading_mode'],'futures',False),(['margin_mode'],'cross',False),(['stake_currency'],'BTC',False),(['stake_amount'],0,False),(['stake_amount'],1000,False),(['max_open_trades'],5,False),(['timeframe'],'1m',False),(['force_entry_enable'],True,False),(['position_adjustment_enable'],True,False),(['exchange','name'],'kraken',False),(['exchange','binana_testnet'],False,False)]+[(['binana','allocation_usdt'],v,False) for v in ['Infinity','NaN','-1000','999','1001']]
for path,v,want in checks:check('runtime_contract',f'{path}:{v}','exact Testnet Spot 4x250 contract',lambda path=path,v=v,want=want:cfgcheck(path,v,want))
def paircase(p,s,l,want):
 try:assert_spot_pair(p,side=s,leverage=l);allowed=True
 except BinanaConfigError:allowed=False
 return allowed==want,allowed
for pair,side,lev,want in [('ADA/USDT','long',1,True),('ADA/USDT','short',1,False),('ADA/USDT','long',2,False),('ADA/USDT','long',float('inf'),False),('ADA/USDT','long',float('nan'),False),('ADA/USDT:USDT','long',1,False),('ADA/BTC','long',1,False),('BTC/USDT','long',1,False),('USDC/USDT','long',1,False)]:check('spot_pair_contract',str((pair,side,lev)),'exclude non-Spot/leverage/blocked base pairs',lambda pair=pair,side=side,lev=lev,want=want:paircase(pair,side,lev,want))
# Stub request records forwarded calls only. No CCXT installed; not actual network/adapter signing.
public='https://api.binance.com/api/v3';private=execution_rest_endpoint();v1='https://api.binance.com/api/v1'
def fencecase(route,verb,alter,want):
 calls=[]
 def request(path,api,method,*args,**kwargs):calls.append((path,api,method));return 'fixture'
 c=SimpleNamespace(urls={'api':{'private':private,'public':public,'v1':v1}},request=request,has={'fetchCurrencies':True});fence_ccxt_transport(c,public_endpoint=public)
 if alter:c.urls['api'][alter[0]]=alter[1]
 try:c.request('fixture',route,verb);allowed=True
 except OperationalException:allowed=False
 return allowed==want and len(calls)==int(want) and c.has['fetchCurrencies'] is False,{'allowed':allowed,'mock_forwarded':len(calls)}
for route,verb,alter,want in [('public','GET',None,True),('private','POST',None,True),('private','DELETE',None,True),('private','GET',None,True),('public','POST',None,False),('public','DELETE',None,False),('v1','GET',None,True),('v1','POST',None,False),('sapi','GET',None,False),('fapiPrivate','POST',None,False),('dapiPrivate','POST',None,False),('private','POST',('private',public),False),('public','GET',('public',private),False),('v1','GET',('v1','https://fixture.invalid'),False),(['private'],'POST',None,False)]:check('transport_fence_stub',str((route,verb,alter)),'allowed route/verb only; mutated host rejected before stub',lambda route=route,verb=verb,alter=alter,want=want:fencecase(route,verb,alter,want))
# Source-staged identity matches the verified bundle for executed modules.
paths=['environment.py','operator_exit.py','recovery_contract.py','package_profile.py']
stage_mismatches=[p for p in paths if (S/'staged'/'freqtrade'/'binana'/p).read_bytes()!=(R/'owner/owner'/'freqtrade'/'binana'/p).read_bytes()]
counts=Counter(x['status'] for x in records);families=defaultdict(Counter)
for x in records:families[x['family']][x['status']]+=1
bad=integrity();report={'bundle_id':m['bundle_id'],'counts':counts,'families':families,'seeds':[2026120208,2026120209],'manifest_entries':len(m['files']),'manifest_mismatches':bad,'staged_source_mismatches':stage_mismatches,'blocked_external_calls':blocked,'scope':'synthetic filter/route tests; reference-price and transport stubs; no native adapter','results':records}
O.write_text(json.dumps(report,indent=2));print(json.dumps({k:v for k,v in report.items() if k!='results'}));sys.exit(2 if bad or blocked or stage_mismatches or counts['ERROR'] else (1 if counts['FAIL'] else 0))
