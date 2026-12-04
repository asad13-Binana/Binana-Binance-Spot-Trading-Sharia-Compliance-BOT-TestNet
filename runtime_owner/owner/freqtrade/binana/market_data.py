"""Bounded execution snapshot built before the final entry callback."""
from __future__ import annotations
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
import json
import math
from pathlib import Path
from time import monotonic, time
from typing import Any


D=Decimal


def _book_levels(rows, *, bids):
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError("missing book levels")
    levels = []
    for raw_price, raw_quantity in rows:
        price, quantity = D(str(raw_price)), D(str(raw_quantity))
        if not all(value.is_finite() and value > 0 for value in (price, quantity)):
            raise ValueError("invalid book level")
        if levels and (price >= levels[-1][0] if bids else price <= levels[-1][0]):
            raise ValueError("unordered book levels")
        levels.append((price, quantity))
    return levels


def _walk(levels, *, quote_budget: Decimal | None = None, base_qty: Decimal | None = None):
    quote=D("0"); base=D("0"); first=None
    for raw_p, raw_q in levels:
        p=D(str(raw_p)); q=D(str(raw_q))
        if p<=0 or q<=0: continue
        if first is None: first=p
        if quote_budget is not None:
            remaining=quote_budget-quote
            take=min(q,remaining/p)
        else:
            remaining=base_qty-base
            take=min(q,remaining)
        if take<=0: break
        base+=take; quote+=take*p
        if quote_budget is not None and quote>=quote_budget-D("0.00000001"): break
        if base_qty is not None and base>=base_qty-D("0.00000001"): break
    complete=(quote_budget is not None and quote>=quote_budget*D("0.9999")) or (base_qty is not None and base>=base_qty*D("0.9999"))
    avg=quote/base if base else None
    slip=(abs(avg-first)/first*D("10000")) if avg is not None and first else None
    return complete,quote,base,slip


@dataclass(frozen=True)
class MarketSnapshot:
    pair: str
    created_ts: float
    state: str
    best_bid: str | None
    best_ask: str | None
    spread_bps: str | None
    bid_depth_20_quote: str
    ask_depth_20_quote: str
    buy_250_slippage_bps: str | None
    exit_250_slippage_bps: str | None
    quote_volume_24h: str | None
    taker_buy_ratio_60s: str | None
    cvd_quote_60s: str | None
    flow_status: str
    reason: str
    sequence_book_status: str = "unavailable"
    book_imbalance_20: str | None = None
    slippage_quote_budget: str | None = None

    valid_until: float | None = None
    monotonic_deadline: float | None = None

    asks: tuple[tuple[Decimal, Decimal], ...] = ()

    def covers_buy(self, limit: Decimal, quantity: Decimal) -> bool:
        available = sum((size for price, size in self.asks if price <= limit), Decimal(0))
        return 0 < quantity <= available

    def current(self):
        return (self.valid_until is not None and self.monotonic_deadline is not None
                and self.created_ts <= time() <= self.valid_until
                and monotonic() <= self.monotonic_deadline)

    def to_dict(self):
        data = asdict(self)
        data.pop("monotonic_deadline")
        data.pop("asks")
        return data


class MarketDataService:
    def __init__(self, exchange, context_file: str | Path, policy: dict[str, Any]):
        self.exchange=exchange; self.context_file=Path(context_file); self.policy=policy
        self.cache: dict[str,MarketSnapshot]={}

    def _context(self,pair):
        try:
            d=json.loads(self.context_file.read_text())
            if d.get('universe_ready') is False:
                return {},'universe_unavailable'
            row=(d.get('symbols') or {}).get(pair.replace('/','')) or {}
            generated = datetime.fromisoformat(d['generated_at'].replace('Z','+00:00')).timestamp()
            now = time()
            age = now - generated
            if not math.isfinite(age) or not 0<=age<=float(self.policy.get('max_context_age_seconds',30)):return {},'stale'
            flow=row.get('spot_aggressive_flow') or {}
            if flow.get('status')!='fresh':return row,'stale'
            coverage=float(flow.get('continuous_coverage_seconds',0))
            if not math.isfinite(coverage) or coverage<60:return row,'warming_up'
            observed=datetime.fromisoformat(flow['last_agg_trade_received_at'].replace('Z','+00:00')).timestamp()
            event_age=now*1000-float(flow['last_agg_trade_event_time_ms'])
            if not (0<=now-observed<=5 and -1000<=event_age<=5000):return row,'stale'
            row['context_age_ms']=age*1000
            row['flow_valid_until'] = min(generated + float(self.policy.get('max_context_age_seconds',30)),
                                          observed + 5, float(flow['last_agg_trade_event_time_ms']) / 1000 + 5)
            row['context_generated_ts'] = generated
            return row,'fresh'
        except Exception:
            return {},'missing'

    def refresh(self,pair: str, quote_budget: Decimal | str | float | None = None) -> MarketSnapshot:
        budget=D(str('250' if quote_budget is None else quote_budget))
        if not budget.is_finite() or budget <= 0:
            raise ValueError('quote_budget must be finite and positive')
        started = time()
        clock_start = monotonic()
        ctx,flow_state=self._context(pair)
        if flow_state != 'fresh':
            snap=MarketSnapshot(
                pair,time(),'UNKNOWN',None,None,None,'0','0',None,None,None,
                None,None,flow_state,'PAIR_NOT_READY','unavailable',None,str(budget)
            )
            self.cache[pair]=snap
            return snap
        try:
            api=getattr(self.exchange,'_api',None)
            execution_public=getattr(api,'binana_execution_public',getattr(api,'binana_testnet_public',None))
            book=(execution_public.publicGetDepth({'symbol':pair.replace('/',''),'limit':20})
                  if execution_public is not None else self.exchange.fetch_l2_order_book(pair,20))
            bids = _book_levels(book.get('bids'), bids=True)
            asks = _book_levels(book.get('asks'), bids=False)
            if bids[0][0] >= asks[0][0]:
                raise ValueError('locked or crossed book')
            best_bid=D(str(bids[0][0])); best_ask=D(str(asks[0][0])); mid=(best_bid+best_ask)/2
            spread=(best_ask-best_bid)/mid*D('10000') if mid else None
            bid_depth=sum(D(str(p))*D(str(q)) for p,q,*_ in bids[:20])
            ask_depth=sum(D(str(p))*D(str(q)) for p,q,*_ in asks[:20])
            buy_ok,_,buy_base,buy_slip=_walk(asks,quote_budget=budget)
            exit_ok,_,_,exit_slip=_walk(bids,base_qty=buy_base if buy_ok else budget/best_ask)
            ticker=(self.exchange.get_tickers(symbols=[pair], cached=False).get(pair) or {})
            normalized = ticker.get('quoteVolume')
            raw = (ticker.get('info') or {}).get('quoteVolume')
            qv = D(str(raw)) if raw is not None else None
            if qv is not None and (not qv.is_finite() or qv < 0):
                raise ValueError('invalid raw quote volume')
            if normalized is not None:
                amount = D(str(normalized))
                if not amount.is_finite() or amount < 0:
                    raise ValueError('invalid normalized quote volume')
                # CCXT normalizes the exchange decimal to a binary float.
                if qv is not None and qv != amount and float(qv) != float(amount):
                    raise ValueError('inconsistent quote volume')
                qv = min(amount, qv) if qv is not None else amount
            flow=ctx.get('spot_aggressive_flow') or {}
            ratio=flow.get('taker_buy_ratio_60s'); cvd=flow.get('cvd_quote_60s')
            depth_context=ctx.get('l2_order_book') or {}
            depth_status='fresh' if (depth_context.get('sequence_verified') is True and depth_context.get('status')=='fresh' and 0<=float(depth_context.get('depth_age_ms',float('inf')))+float(ctx.get('context_age_ms',float('inf')))<=5000) else 'unavailable'
            deadline = min(started + 5, ctx.get('flow_valid_until', started + 5))
            if depth_status == 'fresh':
                generated = ctx.get('context_generated_ts', started - ctx['context_age_ms'] / 1000)
                depth_deadline = generated + 5 - float(depth_context['depth_age_ms']) / 1000
                if max(time(), started + monotonic() - clock_start) > depth_deadline:
                    depth_status = 'unavailable'
                else:
                    deadline = min(deadline, depth_deadline)
            imbalance=depth_context.get('imbalance_20_quote')
            hard_spread=D(str(self.policy.get('hard_max_spread_bps',100)))
            hard_depth=D(str(self.policy.get('hard_min_depth_quote',250)))
            hard_slip=D(str(self.policy.get('hard_max_slippage_bps',75)))
            min_qv=D(str(self.policy.get('min_quote_volume_24h',1000000)))
            good_spread=D(str(self.policy.get('good_max_spread_bps',30)))
            good_depth=D(str(self.policy.get('good_min_depth_quote',1000)))
            good_slip=D(str(self.policy.get('good_max_slippage_bps',25)))
            if not buy_ok or not exit_ok: state,reason='DANGEROUS','INSUFFICIENT_OBSERVED_DEPTH'
            elif spread is None or spread>hard_spread: state,reason='DANGEROUS','SPREAD_HARD_LIMIT'
            elif min(bid_depth,ask_depth)<hard_depth: state,reason='DANGEROUS','DEPTH_HARD_LIMIT'
            elif (buy_slip is not None and buy_slip>hard_slip) or (exit_slip is not None and exit_slip>hard_slip): state,reason='DANGEROUS','SLIPPAGE_HARD_LIMIT'
            elif qv is None or qv<min_qv: state,reason='DANGEROUS','VOLUME_HARD_LIMIT'
            elif spread<=good_spread and min(bid_depth,ask_depth)>=good_depth and (buy_slip or D('0'))<=good_slip and (exit_slip or D('0'))<=good_slip: state,reason='GOOD','EXECUTION_HEADROOM'
            else: state,reason='ACCEPTABLE','EXECUTION_WITHIN_HARD_LIMITS'
            snap=MarketSnapshot(pair,started,state,str(best_bid),str(best_ask),str(spread) if spread is not None else None,str(bid_depth),str(ask_depth),str(buy_slip) if buy_slip is not None else None,str(exit_slip) if exit_slip is not None else None,str(qv) if qv is not None else None,str(ratio) if ratio is not None else None,str(cvd) if cvd is not None else None,flow_state,reason,depth_status,str(imbalance) if imbalance is not None else None,str(budget),
                                deadline, clock_start + (deadline - started), tuple(asks))
            if not snap.current():
                snap=MarketSnapshot(pair,started,'UNKNOWN',None,None,None,'0','0',None,None,None,
                                    None,None,'stale','PAIR_NOT_READY','unavailable',None,str(budget))
        except Exception as exc:
            snap=MarketSnapshot(pair,time(),'UNKNOWN',None,None,None,'0','0',None,None,None,None,None,'missing',f'DATA_UNAVAILABLE:{type(exc).__name__}','unavailable',None,str(budget))
        self.cache[pair]=snap; return snap

    def get(self,pair: str,max_age_seconds: float=20) -> MarketSnapshot | None:
        s=self.cache.get(pair)
        if s is None:
            return None
        if getattr(s, 'valid_until', None) is not None and not s.current():
            return None
        age = time() - s.created_ts
        return s if math.isfinite(age) and 0 <= age <= max_age_seconds else None
