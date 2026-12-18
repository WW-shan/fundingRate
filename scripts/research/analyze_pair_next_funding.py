"""Causal last-settled top-pair fixed-window hold/cashflow experiment.

Only past rates/schedules select opportunities and make forecasts. This is an
exploratory hourly price proxy, not a reconstruction of predicted funding or
real executions. The same top-1 opportunities feed every holding branch.
"""
from __future__ import annotations
import argparse
import csv
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path
import numpy as np
try:
    from .funding_replay_data import HOUR_MS, load_market, _online_funding_interval_hours, funding_schedule_timestamps
    from .replay_rotation import ReplayEngine
except ImportError:
    from funding_replay_data import HOUR_MS, load_market, _online_funding_interval_hours, funding_schedule_timestamps
    from replay_rotation import ReplayEngine

WINDOWS = {
    'train': ('2026-09-19T00:00:00Z', '2026-11-23T19:00:00Z'),
    'test_seen': ('2026-12-01T00:00:00Z', '2026-12-10T16:00:00Z'),
}
HORIZONS_H = (1, 2, 4, 8)
ENTRY_APR_RATIO = 10.0
COSTS_BPS = (21, 36, 50)

def ms(value):
    return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()*1000)

def forecast_leg(series, decision_ms, entry_ms, exit_ms):
    """Latest observed rate repeated at the causally projected schedule.

    Both entry and exit exact timestamps are excluded, matching _outcome.
    An overdue schedule is rolled forward using the last observed interval,
    never repaired with a future settlement timestamp.
    """
    ts, rates = series
    last = int(np.searchsorted(ts, decision_ms, side='right'))
    if last < 2:
        return None
    past_ts, past_rates = ts[:last], rates[:last]
    interval = float(_online_funding_interval_hours(past_ts)[-1])
    schedule = funding_schedule_timestamps(past_ts)
    if not len(schedule) or not math.isfinite(interval):
        return None
    step = int(interval*HOUR_MS)
    projected = int(schedule[-1])+step
    while projected <= decision_ms:
        projected += step
    event_times = []
    while projected < exit_ms:
        if projected > entry_ms:
            event_times.append(projected)
        projected += step
    return {'rate': float(past_rates[-1]), 'interval_h': interval,
            'events': event_times, 'cash_rate': len(event_times)*float(past_rates[-1])}

def analyze(data_dir):
    market = load_market(data_dir, min(ms(x[0]) for x in WINDOWS.values()),
                         max(ms(x[1]) for x in WINDOWS.values())+10*HOUR_MS)
    engine = ReplayEngine(market)
    rows = []
    for window, bounds in WINDOWS.items():
        previous = None
        for ti, timestamp in enumerate(market['times']):
            decision = int(timestamp)
            if not ms(bounds[0]) <= decision <= ms(bounds[1]):
                continue
            candidates = engine.candidates[ti]
            if not candidates or candidates[0][0] < ENTRY_APR_RATIO:
                previous = None
                continue
            spread, si, short, long, _ = candidates[0]
            key = (si, short, long)
            if key == previous:
                continue
            previous = key
            symbol = market['symbols'][si]
            short_ex, long_ex = market['exchanges'][short], market['exchanges'][long]
            entry = decision+HOUR_MS
            episode = f'{window}:{decision}:{symbol}:{short_ex}:{long_ex}'
            for hold_h in HORIZONS_H:
                exit_ts = entry+hold_h*HOUR_MS
                short_f = forecast_leg(market['funding'][(symbol, short_ex)], decision, entry, exit_ts)
                long_f = forecast_leg(market['funding'][(symbol, long_ex)], decision, entry, exit_ts)
                forecast = ((short_f['cash_rate']-long_f['cash_rate'])*10000
                            if short_f is not None and long_f is not None else float('nan'))
                outcome = engine._outcome(si, short, long, entry, exit_ts)
                strict_valid = bool(outcome['valid'] and not outcome['funding_gap_audit']
                                    and not outcome['funding_ambiguity_audit'])
                row = {
                    'window': window, 'episode': episode, 'decision_ms': decision,
                    'entry_ms': entry, 'exit_ms': exit_ts, 'hold_h': hold_h,
                    'symbol': symbol, 'short_exchange': short_ex, 'long_exchange': long_ex,
                    'entry_apr_spread_ratio': spread,
                    'predicted_funding_bps': forecast,
                    'predicted_net36_nonnegative': bool(math.isfinite(forecast) and forecast >= 36),
                    'projected_short_event_count': len(short_f['events']) if short_f else '',
                    'projected_long_event_count': len(long_f['events']) if long_f else '',
                    'short_forecast_interval_h': short_f['interval_h'] if short_f else '',
                    'long_forecast_interval_h': long_f['interval_h'] if long_f else '',
                    'strict_valid': strict_valid, **outcome,
                }
                for cost in COSTS_BPS:
                    row[f'net{cost}_bps'] = row['gross_bps']-cost
                rows.append(row)
    complete = {}
    for row in rows:
        complete.setdefault(row['episode'], []).append(row)
    for row in rows:
        group = complete[row['episode']]
        row['common_complete_all_holds'] = len(group) == len(HORIZONS_H) and all(r['strict_valid'] for r in group)
    return rows, market['metadata']

def summarize(rows):
    output=[]
    for window in WINDOWS:
        for hold_h in HORIZONS_H:
            base=[r for r in rows if r['window']==window and r['hold_h']==hold_h]
            for cohort in ('all_top1_common_complete', 'predicted_funding_ge36_common_complete'):
                group=[r for r in base if r['common_complete_all_holds'] and (cohort.startswith('all_') or r['predicted_net36_nonnegative'])]
                row={'window':window,'hold_h':hold_h,'cohort':cohort,'all_top1_episodes':len(base),
                     'strict_valid_n':sum(r['strict_valid'] for r in base),
                     'common_complete_n':sum(r['common_complete_all_holds'] for r in base),'selected_n':len(group)}
                for field in ('predicted_funding_bps','funding_bps','price_bps','gross_bps','net21_bps','net36_bps','net50_bps','max_leg_adverse_pct'):
                    values=np.array([r[field] for r in group])
                    for suffix,func in (('mean',np.mean),('median',np.median),('p10',lambda x:np.quantile(x,.1))):
                        row[field+'_'+suffix]=float(func(values)) if len(values) else float('nan')
                values=[r['net36_bps'] for r in group]
                row['net36_positive_rate']=float(np.mean(np.array(values)>0)) if values else float('nan')
                row['warning']='same-opportunity exploratory proxy; not account rotation; filtered cohorts differ by hold horizon'
                output.append(row)
    return output

def hold_deltas(rows):
    groups={}
    for row in rows:
        if row['common_complete_all_holds']:
            groups.setdefault(row['episode'],{})[row['hold_h']]=row
    out=[]
    for window in WINDOWS:
        for hold_h in HORIZONS_H[1:]:
            pairs=[(g[1],g[hold_h]) for g in groups.values() if g[1]['window']==window]
            row={'window':window,'hold_h_vs_1h':hold_h,'common_paired_n':len(pairs)}
            for field in ('funding_bps','price_bps','net36_bps','max_leg_adverse_pct'):
                d=np.array([b[field]-a[field] for a,b in pairs])
                row['increment_'+field+'_mean']=float(np.mean(d)) if len(d) else float('nan')
                row['increment_'+field+'_median']=float(np.median(d)) if len(d) else float('nan')
                row['increment_'+field+'_p10']=float(np.quantile(d,.1)) if len(d) else float('nan')
            out.append(row)
    return out

def write_csv(path,rows):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        w.writeheader();w.writerows(rows)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--data-dir',type=Path,required=True)
    p.add_argument('--output-dir',type=Path,required=True)
    args=p.parse_args()
    rows,market_metadata=analyze(args.data_dir)
    outputs={
        'pair_fixed_hold_events.csv':rows,
        'pair_fixed_hold_summary.csv':summarize(rows),
        'pair_fixed_hold_deltas.csv':hold_deltas(rows),
    }
    for name,data in outputs.items():write_csv(args.output_dir/name,data)
    metadata={
        'input_manifest_sha256': hashlib.sha256((args.data_dir/'assembly_manifest.csv').read_bytes()).hexdigest() if (args.data_dir/'assembly_manifest.csv').exists() else None,
        'windows':WINDOWS,'horizons_h':HORIZONS_H,'entry_apr_ratio':ENTRY_APR_RATIO,
        'signal':'top1 eligible APR spread; last settled as-of hourly decision; contiguous identical top pair folded to episode',
        'forecast':'only timestamp/rate rows <= decision; online backwards interval; project schedule forward and repeat last rate',
        'execution':'entry next-hour open; exit predetermined entry+hold hours open; exact entry/exit settlements excluded',
        'pnl':'equal base q; normalize by mean entry leg price; funding settlement mark proxy latest FULLY ended hourly candle close, same ReplayEngine._outcome',
        'cohort':'common_complete_all_holds requires all 4 horizons valid, no funding gap/ambiguity audits; invalid top1 never replaced',
        'optimization':'predicted funding >=36bps filter per holding horizon, computed at decision before future outcomes; 36bps explicit cost assumption',
        'limitations':['settled-rate signal is not historical predicted funding','no actual bid/ask, fills or L2; hourly opens/closes are price proxies','fixed bps costs are sensitivities, not measured account fees/slippage','common-complete subset may select observable contracts ex post; coverage is reported','episodes may overlap/are correlated; sums are not account profit','windows already explored; no independent holdout','no margin, liquidation, ADL or exchange-specific wallet/capacity replay'],
        'market_metadata':market_metadata,
        'outputs_sha256':{name:hashlib.sha256((args.output_dir/name).read_bytes()).hexdigest() for name in outputs},
    }
    (args.output_dir/'pair_fixed_hold_metadata.json').write_text(json.dumps(metadata,indent=2),encoding='utf-8')
    print(json.dumps({'rows':len(rows),'summaries':outputs['pair_fixed_hold_summary.csv'],'deltas':outputs['pair_fixed_hold_deltas.csv']},indent=2))

if __name__=='__main__':main()
