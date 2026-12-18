"""Same-opportunity synchronized-close basis exits for high-APR top-1 pairs.

Entry is next-hour open after a causal settled-rate APR decision. Dynamic exits
monitor signed paired-price PnL at synchronized, completed hourly closes.
Triggers fill at the next hourly open boundary, with zero real latency assumed
between observing the close and filling the open. Intrabar extrema are unused.
"""
from __future__ import annotations
import argparse, csv, gzip, hashlib, json, math
from datetime import datetime
from pathlib import Path
import numpy as np
try:
    from .funding_replay_data import HOUR_MS, load_market
    from .replay_rotation import ReplayEngine
    from .analyze_pair_next_funding import WINDOWS, ENTRY_APR_RATIO
except ImportError:
    from funding_replay_data import HOUR_MS, load_market
    from replay_rotation import ReplayEngine
    from analyze_pair_next_funding import WINDOWS, ENTRY_APR_RATIO

MAX_HOLDS=(1,2,4,8)
THRESHOLDS=(None,25,50,100)
COST_BPS=(21,36,50)

def ms(v): return int(datetime.fromisoformat(v.replace('Z','+00:00')).timestamp()*1000)

def signed_component_bps(short_price,long_price,entry_short,entry_long):
    denom=(entry_short+entry_long)/2
    return ((entry_short-short_price)+(long_price-entry_long))/denom*10000

def locate_exit(candles_short,candles_long,entry_ts,entry_short,entry_long,max_exit_ts,stop_bps,take_bps):
    """Observe paired closes at t + HOUR_MS; fill that boundary's open.

    A candle keyed by t completes at t + HOUR_MS, so no candle completing
    after the exit can affect its signal. This close/open proxy assumes zero
    processing and execution latency. Missing candles censor the path.
    """
    if stop_bps is None and take_bps is None:
        return max_exit_ts,'time',None,True
    for bar_ts in range(entry_ts,max_exit_ts,HOUR_MS):
        sb=candles_short.get(bar_ts); lb=candles_long.get(bar_ts)
        if sb is None or lb is None:
            return None,'missing_trigger_bar',None,False
        if len(sb)<4 or len(lb)<4 or any(not math.isfinite(float(v)) or float(v)<=0 for v in (sb[3],lb[3])):
            return None,'invalid_trigger_bar',None,False
        component=signed_component_bps(sb[3],lb[3],entry_short,entry_long)
        if stop_bps is not None and component<=-stop_bps:
            return bar_ts+HOUR_MS,'stop_close_next_open',component,True
        if take_bps is not None and component>=take_bps:
            return bar_ts+HOUR_MS,'take_close_next_open',component,True
    return max_exit_ts,'time',None,True

def get_cohort(engine,market):
    episodes=[]
    for window,bounds in WINDOWS.items():
        previous=None
        for ti,timestamp in enumerate(market['times']):
            decision=int(timestamp)
            if not ms(bounds[0])<=decision<=ms(bounds[1]): continue
            candidates=engine.candidates[ti]
            if not candidates or candidates[0][0]<ENTRY_APR_RATIO:
                previous=None;continue
            spread,si,short,long,_=candidates[0]
            key=(si,short,long)
            if key==previous: continue
            previous=key
            entry=decision+HOUR_MS
            symbol=market['symbols'][si]
            short_ex=market['exchanges'][short]; long_ex=market['exchanges'][long]
            episodes.append(dict(window=window,episode=f'{window}:{decision}:{symbol}:{short_ex}:{long_ex}',
                decision_ms=decision,entry_ms=entry,si=si,short=short,long=long,symbol=symbol,
                short_exchange=short_ex,long_exchange=long_ex,entry_apr_spread_ratio=spread))
    return episodes

def evaluate_episode(engine,market,ep,max_hold,stop,take):
    si,short,long=ep['si'],ep['short'],ep['long']; entry=ep['entry_ms']; max_exit=entry+max_hold*HOUR_MS
    ca=market['candles'].get((ep['symbol'],ep['short_exchange']),{})
    cb=market['candles'].get((ep['symbol'],ep['long_exchange']),{})
    pa=ca.get(entry,[None]*5)[0];pb=cb.get(entry,[None]*5)[0]
    base={k:v for k,v in ep.items() if k not in ('si','short','long')}
    row={**base,'max_hold_h':max_hold,'stop_bps':stop if stop is not None else '',
         'take_bps':take if take is not None else '', 'entry_short_open':pa if pa is not None else '',
         'entry_long_open':pb if pb is not None else '', 'exit_ms':'','exit_reason':'invalid_entry_price',
         'trigger_component_bps':'','trigger_observed_ms':'','trigger_valid':False}
    if pa is None or pb is None or not all(math.isfinite(float(x)) and float(x)>0 for x in (pa,pb)):
        row.update(strict_valid=False,invalid_reason='missing_entry_price',censored=False)
        return row
    exit_ts,reason,trigger,trigger_valid=locate_exit(ca,cb,entry,float(pa),float(pb),max_exit,stop,take)
    row.update(exit_ms=exit_ts if exit_ts is not None else '',exit_reason=reason,
               trigger_component_bps=trigger if trigger is not None else '',trigger_valid=trigger_valid,
               trigger_observed_ms=exit_ts if reason.startswith(('stop','take')) else '')
    if not trigger_valid or exit_ts is None:
        row.update(strict_valid=False,invalid_reason=reason,censored=reason.startswith('missing'))
        return row
    outcome=engine._outcome(si,short,long,entry,exit_ts)
    strict=bool(outcome['valid'] and not outcome['funding_gap_audit'] and not outcome['funding_ambiguity_audit'])
    row.update(outcome,strict_valid=strict,invalid_reason=outcome['invalid_reason'],
               censored=False,realized_hold_h=(exit_ts-entry)/HOUR_MS,
               trigger_component_bps=trigger if trigger is not None else '')
    for cost in COST_BPS: row[f'net{cost}_bps']=outcome['gross_bps']-cost
    return row

def summarize(rows):
    out=[]
    keys=sorted(set((r['window'],r['max_hold_h'],r['stop_bps'],r['take_bps']) for r in rows),key=lambda x:(x[0],x[1],str(x[2]),str(x[3])))
    for window,maxh,stop,take in keys:
        group=[r for r in rows if (r['window'],r['max_hold_h'],r['stop_bps'],r['take_bps'])==(window,maxh,stop,take)]
        base=[r for r in rows if r['window']==window and r['max_hold_h']==maxh and r['stop_bps']=='' and r['take_bps']=='']
        by_id={r['episode']:r for r in base}; paired=[r for r in group if r['episode'] in by_id and r['strict_valid'] and by_id[r['episode']]['strict_valid']]
        valid=[r for r in group if r['strict_valid']]
        vals=np.array([r['net36_bps'] for r in valid],dtype=float)
        paired_rule=np.array([r['net36_bps'] for r in paired],dtype=float)
        paired_base=np.array([by_id[r['episode']]['net36_bps'] for r in paired],dtype=float)
        deltas=paired_rule-paired_base
        def q10(values): return float(np.quantile(values,.1)) if len(values) else float('nan')
        def cvar10(values): return float(np.sort(values)[:max(1,math.ceil(len(values)*.1))].mean()) if len(values) else float('nan')
        adverse=[r['max_leg_adverse_pct'] for r in valid]
        out.append(dict(window=window,max_hold_h=maxh,stop_bps=stop,take_bps=take,opportunity_n=len(group),
          strict_valid_n=len(valid),invalid_n=len(group)-len(valid),censored_n=sum(bool(r.get('censored')) for r in group),
          trigger_exit_n=sum(str(r['exit_reason']).startswith(('stop','take')) for r in group),
          stop_n=sum(str(r['exit_reason']).startswith('stop') for r in group),take_n=sum(str(r['exit_reason']).startswith('take') for r in group),
          time_exit_n=sum(r['exit_reason']=='time' for r in group),paired_valid_n=len(paired),
          mean_net36_bps=float(np.mean(vals)) if len(vals) else float('nan'),median_net36_bps=float(np.median(vals)) if len(vals) else float('nan'),
          p10_net36_bps=float(np.quantile(vals,.1)) if len(vals) else float('nan'),cvar10_net36_bps=float(np.sort(vals)[:max(1,math.ceil(len(vals)*.1))].mean()) if len(vals) else float('nan'),
          positive_net36_rate=float(np.mean(vals>0)) if len(vals) else float('nan'),
          mean_funding_bps=float(np.mean([r['funding_bps'] for r in valid])) if valid else float('nan'),
          mean_price_bps=float(np.mean([r['price_bps'] for r in valid])) if valid else float('nan'),
          paired_rule_mean_net36_bps=float(np.mean(paired_rule)) if len(paired_rule) else float('nan'),
          paired_base_mean_net36_bps=float(np.mean(paired_base)) if len(paired_base) else float('nan'),
          paired_increment_net36_mean=float(np.mean(deltas)) if len(deltas) else float('nan'),
          paired_rule_p10_net36_bps=q10(paired_rule),paired_base_p10_net36_bps=q10(paired_base),
          paired_increment_net36_p10=q10(deltas),
          paired_rule_cvar10_net36_bps=cvar10(paired_rule),paired_base_cvar10_net36_bps=cvar10(paired_base),
          paired_increment_net36_cvar10=cvar10(deltas),
          mean_adverse_pct=float(np.mean(adverse)) if adverse else float('nan'),
          p90_adverse_pct=float(np.quantile(adverse,.9)) if adverse else float('nan')))
    return out

def write_csv(path,rows):
    opener=gzip.open if path.suffix=='.gz' else open
    with opener(path,'wt',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)));w.writeheader();w.writerows(rows)

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--data-dir',type=Path,required=True);p.add_argument('--output-dir',type=Path,required=True);a=p.parse_args()
    start=min(ms(b[0]) for b in WINDOWS.values());end=max(ms(b[1]) for b in WINDOWS.values())+10*HOUR_MS
    market=load_market(a.data_dir,start,end);engine=ReplayEngine(market);episodes=get_cohort(engine,market)
    rows=[]
    for ep in episodes:
        for maxh in MAX_HOLDS:
            for stop in THRESHOLDS:
                for take in THRESHOLDS:
                    rows.append(evaluate_episode(engine,market,ep,maxh,stop,take))
    summary=summarize(rows);a.output_dir.mkdir(parents=True,exist_ok=True)
    write_csv(a.output_dir/'pair_basis_stop_events.csv.gz',rows);write_csv(a.output_dir/'pair_basis_stop_summary.csv',summary)
    (a.output_dir/'pair_basis_stop_events.csv').unlink(missing_ok=True)
    metadata={'windows':WINDOWS,'top1_entry_apr_ratio':ENTRY_APR_RATIO,'max_hold_hours':MAX_HOLDS,'stop_thresholds_bps':THRESHOLDS,'take_profit_thresholds_bps':THRESHOLDS,
      'entry':'next-hour open after as-of top1 settled-APR decision','signed_basis_component':'equal-base quantity pair price PnL normalized by average entry prices: (entryShort-currentShort+currentLong-entryLong)/mean(entry prices)*10000',
      'close_trigger':'signed paired-price component uses only both venues closes from the same completed hourly candle; stop at component <= -stop; take at component >= take; no open or intrabar extrema trigger',
      'fill_proxy':'candle timestamp t is available at t+1h; a close trigger fills at open t+1h. Signal observation time equals execution boundary, assuming zero real processing/execution latency. Open gaps affect realized PnL; threshold fill price is never assumed. Fixed horizon exits at its hourly open boundary.',
      'funding':'same ReplayEngine._outcome exact-boundary exclusion and latest completed prior hourly close settlement mark proxy',
      'comparison':'all top1 episodes retained per rule, including missing/censored/invalid; paired increment compares same opportunity when both rule and fixed max-hold control are strict-valid',
      'supersedes':'all earlier asynchronous high/low basis-stop results are invalidated and replaced by this synchronized-close experiment',
      'limitations':['synchronized hourly close prices still are exchange candle aggregates, not proven simultaneous executable quotes','close-to-next-open execution assumes zero real latency and cannot establish intrahour stop protection','common data validity may differ by rule; report counts','all windows already seen and repeated episodes correlate','no account rotation, order cost is fixed sensitivity, no margin/liquidation/ADL'],
      'input_manifest':{'path':str(a.data_dir/'assembly_manifest.csv'),'sha256':hashlib.sha256((a.data_dir/'assembly_manifest.csv').read_bytes()).hexdigest()},
      'script_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
      'event_rows':len(rows),'outputs_sha256':{n:hashlib.sha256((a.output_dir/n).read_bytes()).hexdigest() for n in ('pair_basis_stop_events.csv.gz','pair_basis_stop_summary.csv')}}
    (a.output_dir/'pair_basis_stop_metadata.json').write_text(json.dumps(metadata,indent=2),encoding='utf-8')
    print(json.dumps({'episode_n':len(episodes),'rows':len(rows),'summary_rows':len(summary),'output_dir':str(a.output_dir)},indent=2))

if __name__=='__main__':main()
