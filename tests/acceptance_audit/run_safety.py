"""Offline source-level safety checks. No network or source changes. Synthetic keys only."""
import sys, os, json, time, hashlib, math, sqlite3, random, copy, base64, threading
from pathlib import Path
from decimal import Decimal as D
from fractions import Fraction as F
from types import SimpleNamespace
from contextlib import closing
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from collections import Counter,defaultdict
R=Path(sys.argv[1]).resolve(); O=Path(sys.argv[2]).resolve(); S=O.parent/'scratch'
assert S.is_dir(); os.chdir(S)
manifest=json.loads((R/'BUNDLE_MANIFEST.json').read_text()); assert manifest['execution_environment']=='testnet'
assert manifest['bundle_id']==sys.argv[3]
def integrity():
 return [k for k,v in manifest['files'].items() if not (R/k).is_file() or hashlib.sha256((R/k).read_bytes()).hexdigest()!=v['sha256'] or (R/k).stat().st_size!=v['bytes']]
assert not integrity(); blocked=[]
def guard(event,args):
 if event in {'socket.connect','socket.getaddrinfo','socket.gethostbyname','socket.gethostbyaddr','socket.sendto','socket.bind','subprocess.Popen','os.system','os.exec','os.posix_spawn'}:
  blocked.append(event);raise RuntimeError('OFFLINE_GUARD:'+event)
sys.addaudithook(guard)
sys.path[:0]=[str(R/'owner/owner'),str(R/'services')]
from freqtrade.binana.state_store import StateStore
from freqtrade.binana.cache import CacheManager,CacheError
from freqtrade.binana.canonical_fees import receipt,merge_receipt,project,FeeEvidenceError
from freqtrade.binana.release_gate import certificate_blockers,load_certificate
from freqtrade.binana.user_stream import health_is_fresh,ENDPOINT
from services.common.atomic import atomic_write_json
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
NOW=1800000000; PAIR='ADA/USDT'; records=[]; db_checks=0

def test(f,c,expected,fn):
 try:
  ok,observed=fn(); status='PASS' if ok else 'FAIL'
 except Exception as exc:
  status='ERROR';observed={'type':type(exc).__name__,'message':str(exc)[:220]}
 records.append(dict(family=f,case=c,expected=expected,observed=observed,status=status))
def check_db(path):
 global db_checks
 db_checks+=1
 with closing(sqlite3.connect(path)) as c:
  return c.execute('pragma integrity_check').fetchone()==('ok',) and not c.execute('pragma foreign_key_check').fetchall()
def race(round_no):
 with TemporaryDirectory(dir=S) as td:
  p=Path(td)/'state.sqlite';store=StateStore(p)
  ids=[f'i{i}' for i in range(8)]
  for i in ids:store.put_intent(intent_id=i,pair=PAIR,signal_id=i,halal_allowed=True,registry_sha256='fixture',nominal_usdt='250',state='REJECTED_FLOW')
  # Distinct connections simulate simultaneous candidate submissions.
  expected=[store.get_intent(i) for i in ids]; stores=[StateStore(p) for _ in ids]; gate=threading.Barrier(len(ids))
  def reserve(j):
   gate.wait(timeout=5)
   return stores[j].reserve_admission(expected[j],admission={'fixture':True},max_slots=4,allocation=D('1000'))
  with ThreadPoolExecutor(max_workers=8) as ex: outcomes=list(ex.map(reserve,range(8)))
  reopened=StateStore(p); successes=outcomes.count('');denials=outcomes.count('MAX_SLOTS_REACHED');count=reopened.occupied_count();nominal=str(reopened.occupied_nominal_usdt());integrity_ok=check_db(p)
  backup=Path(td)/'restored.sqlite'
  with closing(sqlite3.connect(p)) as src, closing(sqlite3.connect(backup)) as dst:src.backup(dst)
  restored=StateStore(backup); backup_ok=restored.occupied_count()==count and restored.occupied_nominal_usdt()==D(nominal) and all(restored.get_intent(i)==reopened.get_intent(i) for i in ids) and check_db(backup)
  return successes==4 and denials==4 and count==4 and D(nominal)==1000 and integrity_ok and backup_ok,dict(successes=successes,denials=denials,slots=count,nominal=nominal,integrity=integrity_ok,restore=backup_ok)
for n in range(12):test('concurrent_capacity_restore',n,'4 accepted, 4 refused, 1000 total and equivalent SQLite restore',lambda n=n:race(n))

def rollback():
 with TemporaryDirectory(dir=S) as td:
  p=Path(td)/'state.sqlite';s=StateStore(p)
  s.put_intent(intent_id='one',pair=PAIR,signal_id='one',halal_allowed=True,registry_sha256='fixture',nominal_usdt='250',state='REJECTED_FLOW');original=s.get_intent('one')
  try:
   with s.tx() as c:
    c.execute("update intents set state='RESERVED' where intent_id='one'");raise OSError('synthetic interruption')
  except OSError:pass
  s=StateStore(p);same=s.get_intent('one')==original;db=check_db(p);return same and db,dict(rolled_back=same,integrity=db)
test('state_transaction_rollback','exception after SQL write','unchanged state after restart',rollback)

def cache_case(kind):
 with TemporaryDirectory(dir=S) as td:
  p=Path(td);m=CacheManager(p/'cache',p/'catalog'); oid=m.put('market_snapshot',b'synthetic',now=NOW);obj=p/'cache'/'market_snapshot'/(oid+'.cache');plan=m.preview('owner',now=NOW+1000);safe=p/'not-cache';safe.write_bytes(b'protected')
  if kind=='pin_after_preview':m.pin(oid,NOW+5000)
  elif kind=='same_size_change':
   st=obj.stat();obj.write_bytes(b'altered!!');os.utime(obj,ns=(st.st_atime_ns,st.st_mtime_ns))
  elif kind=='symlink_swap':obj.unlink();obj.symlink_to(safe)
  elif kind=='hardlink_added':os.link(obj,p/'other-link')
  elif kind=='wrong_owner':
   try:m.execute(plan['token'],'other',now=NOW+1001)
   except CacheError:return obj.exists() and safe.read_bytes()==b'protected','rejected'
   return False,'accepted'
  elif kind=='expired_confirmation':
   try:m.execute(plan['token'],'owner',now=NOW+1121)
   except CacheError:return obj.exists(),'rejected'
   return False,'accepted'
  elif kind=='valid_replay':
   a=m.execute(plan['token'],'owner',now=NOW+1001);b=m.execute(plan['token'],'owner',now=NOW+1002)
   return a['deleted_files']==1 and b.get('replay') is True and not obj.exists() and safe.read_bytes()==b'protected',{'deleted':a['deleted_files'],'replayed':b.get('replay')}
  a=m.execute(plan['token'],'owner',now=NOW+1001)
  return a['deleted_files']==0 and safe.read_bytes()==b'protected' and obj.exists(),a
for k in ['pin_after_preview','same_size_change','symlink_swap','hardlink_added','wrong_owner','expired_confirmation','valid_replay']:test('cache_confirm_safety',k,'only authorised unchanged expired cache is deletable',lambda k=k:cache_case(k))

def atomic_case(group):
 with TemporaryDirectory(dir=S) as td:
  p=Path(td)/'fixture.json';atomic_write_json(p,{'value':1})
  try:
   with patch('services.common.atomic.os.replace',side_effect=OSError('synthetic failed rename')):atomic_write_json(p,{'value':2},group_readable=group)
  except OSError:pass
  prior=json.loads(p.read_text())=={'value':1};tmp=list(p.parent.glob('*.tmp'));atomic_write_json(p,{'value':3},group_readable=group);mode=p.stat().st_mode & 0o777
  return prior and not tmp and json.loads(p.read_text())=={'value':3} and mode==(0o640 if group else 0o600),dict(previous_preserved=prior,temporary_files=len(tmp),mode=oct(mode))
for b in (False,True):test('atomic_publish',str(b),'failed rename preserves prior JSON; next write atomic and correct permissions',lambda b=b:atomic_case(b))

flags=['verified','controlled_lifecycle_verified','restart_verified','backup_restore_verified','critical_suite_10x_verified','one_slot_soak_verified','four_slot_soak_verified']
bindings={'code_sha256':'fixture-code','config_sha256':'fixture-config','scope_id':'testnet-fixture'}
cert=dict.fromkeys(flags,True)|bindings|{'generated_at':NOW-10,'valid_until':NOW+10}
def cert_case(changes,valid):
 with TemporaryDirectory(dir=S) as td:
  p=Path(td);key=Ed25519PrivateKey.generate();pub=p/'synthetic.pub';pub.write_bytes(key.public_key().public_bytes_raw());cf=p/'cert.json'
  payload=copy.deepcopy(cert);mode=changes.get('mode');payload.update(changes.get('payload',{}));canonical=json.dumps(payload,sort_keys=True,separators=(',',':'),allow_nan=False).encode();signer=Ed25519PrivateKey.generate() if mode=='wrong_key' else key
  envelope={'schema':'binana-release-ed25519-v1','payload':payload,'signature':base64.b64encode(signer.sign(canonical)).decode()}
  if mode=='tamper':envelope['payload']['valid_until']+=1
  if mode=='bad_signature':envelope['signature']='invalid'
  text=json.dumps(envelope)
  if mode=='duplicate':text=text.replace('"verified": true','"verified": false,"verified": true')
  if mode=='unsigned':text=json.dumps(payload)
  cf.write_text(text);verified=load_certificate(cf,authority_path=pub);blockers=certificate_blockers(verified,bindings,now=NOW)
  return (not blockers)==valid,dict(signature_accepted=verified is not None,blockers=blockers)
for name,changes,valid in [('valid',{},True),('expired',{'payload':{'valid_until':NOW}},False),('future',{'payload':{'generated_at':NOW+1}},False),('ttl_oversize',{'payload':{'valid_until':NOW+86400*8}},False),('wrong_scope',{'payload':{'scope_id':'live-fixture'}},False),('wrong_source',{'payload':{'code_sha256':'other'}},False),('wrong_config',{'payload':{'config_sha256':'other'}},False),('tampered',{'mode':'tamper'},False),('bad_signature',{'mode':'bad_signature'},False),('wrong_key',{'mode':'wrong_key'},False),('duplicate',{'mode':'duplicate'},False),('unsigned',{'mode':'unsigned'},False)]+[(flag,{'payload':{flag:False}},False) for flag in flags]:
 test('release_certificate',name,'signed synthetic fixture and all bound acceptance flags validated',lambda changes=changes,valid=valid:cert_case(changes,valid))
# health_is_fresh consumes in-process health, not a remote externally controlled file.
health={'owner':'FREQTRADE','endpoint':ENDPOINT,'subscribed':True,'ok':True,'last_verified_at':NOW-1,'valid_until':NOW+34}
for label,change,want in [('valid',{},True),('stale',{'last_verified_at':NOW-36},False),('future',{'last_verified_at':NOW+1},False),('expired',{'valid_until':NOW},False),('not_subscribed',{'subscribed':False},False),('not_ok',{'ok':False},False),('infinite_expiry',{'valid_until':'Infinity'},False),('nan_expiry',{'valid_until':'NaN'},False),('wrong_endpoint',{'endpoint':'fixture-not-testnet'},False)]:
 test('private_health',label,'valid bounded in-process stream health',lambda change=change,want=want:((v:=health_is_fresh(health|change,now=NOW))==want,v))

# Moving-average economics oracle using exact rational arithmetic, varied buys,
# multiple partial exits and base/quote fees. One compound check per path.
def fee_path(rng,index):
 data=None;orders=[];owned=F(0);basis=F(0);invested=F(0);realized=F(0);seq=0
 # denominators of quantities/prices are powers of ten; no float use.
 def trade(side,qty,price,fee,asset):
  nonlocal seq,owned,basis,invested,realized,data
  seq+=1;oid=str(seq);ts=NOW*1000+seq;cost=qty*price
  order={'id':oid,'clientOrderId':'fixture-'+oid,'symbol':PAIR,'side':side,'amount':str(qty),'filled':str(qty),'cost':str(cost),'timestamp':ts}
  item={'id':str(seq*10),'order':oid,'symbol':PAIR,'side':side,'amount':str(qty),'cost':str(cost),'timestamp':ts,'fee':{'currency':asset,'cost':str(fee)}}
  row=receipt(PAIR,order,[item]);data=merge_receipt(data,'testnet-fixture',PAIR,row);data=merge_receipt(data,'testnet-fixture',PAIR,row)
  orders.append(SimpleNamespace(order_id=oid,safe_filled=qty,cost=cost,ft_order_side=side))
  q=F(qty);c=F(cost);f=F(fee);bf=f if asset=='ADA' else F(0);qf=f if asset=='USDT' else F(0)
  if side=='buy':owned+=q-bf;basis+=c+qf;invested+=c+qf
  else:
   debit=q+bf;released=basis*debit/owned;basis-=released;owned-=debit;realized+=c-qf-released
 for _ in range(rng.randint(1,3)):
  qty=D(rng.randint(100,2000))/100;price=D(rng.randint(1,10000))/100;asset=rng.choice(['ADA','USDT']);fee=(qty if asset=='ADA' else qty*price)/1000;trade('buy',qty,price,fee,asset)
 for _ in range(rng.randint(1,4)):
  # Sell less than half the owned base each time, leaving a real residual.
  available=D(owned.numerator)/D(owned.denominator);qty=(available*D(rng.randint(10,45))/100).quantize(D('0.00000001'));price=D(rng.randint(1,10000))/100
  if qty<=0:continue
  asset=rng.choice(['ADA','USDT']);fee=(qty if asset=='ADA' else qty*price)/1000;trade('sell',qty,price,fee,asset)
 observed=project(data,orders);second=project(json.loads(json.dumps(data)),orders)
 target={'quantity':owned,'basis':basis,'invested':invested,'realized':realized}
 def close(actual,expected):return abs(F(actual)-expected)<=F(1,10**22)*max(F(1),abs(expected))
 ok=all(close(observed[k],v) for k,v in target.items()) and observed==second
 return ok,dict(orders=seq,owned=str(observed['quantity']),basis=str(observed['basis']),invested=str(observed['invested']),realized=str(observed['realized']),exact_replay=observed==second)
for seed in (2026120206,2026120207):
 rng=random.Random(seed)
 for i in range(500):test('fee_projection_rational_oracle',f'{seed}:{i}','moving average quantity, basis, investment, PnL agree with rational model; receipt replay idempotent',lambda i=i:fee_path(rng,i))
# The 1e-8 tolerance admits a positive missing execution as zero in component math.
# This is a boundary/policy finding, not proof of a reachable real order or an unsafe exchange mutation.
def tiny_missing():
 order={'id':'1','clientOrderId':'fixture','symbol':PAIR,'side':'buy','amount':'0.00000001','filled':'0.00000001','cost':'0.00000001','timestamp':NOW*1000}
 try:
  rec=receipt(PAIR,order,[]);data=merge_receipt(None,'testnet-fixture',PAIR,rec);r=project(data,[SimpleNamespace(order_id='1',safe_filled=D(order['filled']),cost=D(order['cost']),ft_order_side='buy')]);return r['quantity']==D(order['filled']),{'projected_qty':str(r['quantity']),'exchange_reported_qty':order['filled'],'empty_execution_history':True}
 except FeeEvidenceError as e:return True,{'rejected':str(e)}
test('accounting_tolerance_boundary','missing positive 1e-8 fill','positive reported fill cannot disappear without explicit valid evidence',tiny_missing)
counts=Counter(x['status'] for x in records);families=defaultdict(Counter)
for x in records:families[x['family']][x['status']]+=1
bad=integrity();report={'audit_baseline_commit':'516cd268150fe39cda29cf9657390d8fd524b3df','bundle_id':manifest['bundle_id'],'counts':counts,'families':families,'sqlite_checks':db_checks,'manifest_entries':len(manifest['files']),'manifest_mismatches':bad,'blocked_external_calls':blocked,'seeds':[2026120206,2026120207],'scope':'actual functions, synthetic inputs; no native image or actual exchange','results':records}
O.write_text(json.dumps(report,indent=2,allow_nan=False));print(json.dumps({k:v for k,v in report.items() if k!='results'}));sys.exit(2 if bad or blocked or counts['ERROR'] else (1 if counts['FAIL'] else 0))
