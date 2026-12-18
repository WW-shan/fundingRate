"""Estimate small-order participation capacity from actual 1m candles.

This uses public OHLCV turnover as a participation proxy, never as displayed
depth or proof that an order would fill. Each archived quote volume field is
converted using the venue's current public linear-contract specification.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
import requests

VENUES = ('binance', 'okx', 'bybit', 'gate', 'bitget')
RATES = (.001, .01, .05)
SIZES = (25, 50, 100, 250, 500, 1000, 2500, 5000)
MIN = 60_000


def entry_checkpoints(target_ms, batches):
    """Integer-minute checkpoints from T-30 through T-1, both inclusive."""
    lead = 30
    if batches < 1 or batches > lead:
        raise ValueError('entry batch count must be between 1 and 30')
    if batches == 1:
        offsets = [0]
    else:
        offsets = [i * (lead - 1) // (batches - 1) for i in range(batches)]
    return [target_ms - (lead - offset) * MIN for offset in offsets]


def get_json(url, params=None):
    r = requests.get(url, params=params, timeout=25)
    r.raise_for_status()
    return r.json()


def is_binance_usdt_perpetual(info):
    contract_type=info.get('contractType', '')
    return (info.get('quoteAsset') == 'USDT'
            and (contract_type == 'PERPETUAL'
                 or contract_type.endswith('_PERPETUAL')))


def market_specs():
    """Fetch official public contract multipliers and volume-unit semantics."""
    out = {}
    b = get_json('https://fapi.binance.com/fapi/v1/exchangeInfo')
    for x in b['symbols']:
        if is_binance_usdt_perpetual(x):
            out['binance', x['baseAsset']+'/USDT:USDT'] = {'unit':'base', 'source':'Binance exchangeInfo; 1m klines volume is base asset quantity'}
    o = get_json('https://www.okx.com/api/v5/public/instruments', {'instType':'SWAP'})
    for x in o['data']:
        if x.get('settleCcy') == 'USDT' and x.get('ctType') == 'linear':
            symbol=x['instId'].removesuffix('-SWAP').replace('-','/')+':USDT'
            out['okx',symbol]={'unit':'contracts','multiplier':float(x['ctVal']),'multiplier_ccy':x['ctValCcy'],'source':'OKX public instruments ctVal/ctValCcy; candle vol is contracts'}
    cursor=None
    while True:
        params={'category':'linear','limit':1000}
        if cursor: params['cursor']=cursor
        d=get_json('https://api.bybit.com/v5/market/instruments-info',params)['result']
        for x in d['list']:
            if (x.get('contractType') == 'LinearPerpetual' and x.get('status') == 'Trading'
                    and x.get('quoteCoin') == 'USDT' and x.get('settleCoin') == 'USDT'):
                out['bybit',x['baseCoin']+'/USDT:USDT']={'unit':'base','source':'Bybit linear kline volume is base coin quantity'}
        cursor=d.get('nextPageCursor')
        if not cursor: break
    for x in get_json('https://api.gateio.ws/api/v4/futures/usdt/contracts'):
        if x.get('type') == 'direct' and x.get('status') == 'trading':
            out['gate',x['name'].removesuffix('_USDT')+'/USDT:USDT']={'unit':'contracts','multiplier':float(x['quanto_multiplier']),'multiplier_ccy':'base','source':'Gate public contract quanto_multiplier; aggregate trades volume is contracts'}
    d=get_json('https://api.bitget.com/api/v2/mix/market/contracts',{'productType':'USDT-FUTURES'})
    for x in d['data']:
        if x.get('symbolType') == 'perpetual' and x.get('symbolStatus') == 'normal':
            out['bitget',x['baseCoin']+'/USDT:USDT']={'unit':'base','source':'Bitget history-candles baseVol field (volume at index 5)'}
    return out


def turnover_usd(venue, symbol, candle, specs):
    spec=specs.get((venue,symbol))
    if not spec: return None
    price=float(candle[4]); volume=float(candle[5])
    if spec['unit']=='base': return volume*price
    value=volume*float(spec['multiplier'])
    if spec.get('multiplier_ccy') in ('USDT','USD'):
        return value
    return value*price


def load_window(root, venue, symbol, target):
    p=root/venue/symbol/f'{target}.json'
    if not p.exists(): return None
    try: rows=json.loads(p.read_text())
    except (OSError,ValueError): return None
    return {int(r[0]):r for r in rows if len(r)==6 and int(r[0])%60000==0}


def paired_fill(target_usd, entry_caps, exit_caps, exit_mode):
    """Return an equal-base paired fill under independent one-minute caps.

    Each scheduled entry and split exit receives an equal target tranche. The
    smaller venue's participation cap limits every paired tranche.
    """
    if target_usd <= 0:
        return 0.0
    entry_tranche = target_usd / len(entry_caps)
    entry_fill = sum(min(entry_tranche, max(0.0, cap)) for cap in entry_caps)
    if exit_mode == 'single':
        exit_fill = min(target_usd, max(0.0, exit_caps[0]))
    elif exit_mode == 'split5':
        exit_tranche = target_usd / 5
        exit_fill = sum(min(exit_tranche, max(0.0, cap)) for cap in exit_caps)
    else:
        raise ValueError(f'unknown exit mode {exit_mode}')
    return min(entry_fill, exit_fill)


def summarize(values):
    a=np.asarray(values,float)
    if not len(a): return {'n':0}
    return {'n':len(a),'mean_usd':float(np.mean(a)),'median_usd':float(np.median(a)),
            'p10_usd':float(np.quantile(a,.1)),'p25_usd':float(np.quantile(a,.25)),
            'p75_usd':float(np.quantile(a,.75)),'p90_usd':float(np.quantile(a,.9))}


def write_csv(path, rows, compressed=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if compressed:
        with path.open('wb') as raw:
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as packed:
                with io.TextIOWrapper(packed, encoding='utf-8', newline='') as text:
                    writer=csv.DictWriter(text,fieldnames=list(rows[0]),lineterminator='\n')
                    writer.writeheader();writer.writerows(rows)
    else:
        with path.open('w',newline='',encoding='utf-8') as text:
            writer=csv.DictWriter(text,fieldnames=list(rows[0]),lineterminator='\n')
            writer.writeheader();writer.writerows(rows)


def run(signals_path, root, outdir):
    gate_audit = root / 'gate_coverage.json'
    if gate_audit.exists():
        report = json.loads(gate_audit.read_text())
        missing_blocks = int(report.get('summary', {}).get('missing_blocks', 0))
        if missing_blocks:
            raise RuntimeError(
                f'Gate minute archive has {missing_blocks} unavailable source blocks; '
                'rerun after backfill before calculating capacity')
    specs=market_specs()
    signals=list(csv.DictReader(signals_path.open()))
    candidate_signals=[s for s in signals if int(s['slot'])==1]
    signals_by_window={w:sum(s['window']==w for s in candidate_signals)
                       for w in ('train','gap','seen','late')}
    missing_spec_signals=[s for s in candidate_signals
                          if any((venue,s['symbol']) not in specs
                                 for venue in (s['short'],s['long']))]
    missing_spec_by_window={w:sum(s['window']==w for s in missing_spec_signals)
                            for w in ('train','gap','seen','late')}
    missing_cache_by_window={w:0 for w in ('train','gap','seen','late')}
    rows=[]; coverage=defaultdict(lambda:{'windows':0,'cache_windows':0,'minute_rows':0,'unrepresented_minutes':0,'zero_volume_minutes':0})
    for s in signals:
        if int(s['slot'])!=1: continue
        target=int(s['target_ms']); symbol=s['symbol']; legs=(s['short'],s['long'])
        # Unknown contract multipliers must censor an opportunity, never turn
        # missing metadata into an apparent zero-volume leg.
        if any((venue,symbol) not in specs for venue in legs): continue
        bars=[load_window(root,e,symbol,target) for e in legs]
        for e,b in zip(legs,bars):
            coverage[e]['windows']+=1
            if b is not None:
                coverage[e]['cache_windows']+=1
                coverage[e]['minute_rows']+=len(b)
                # Gate public sources only emit traded minutes, so this is an
                # absent row count, not proof the source failed to return data.
                coverage[e]['unrepresented_minutes']+=max(0,131-len(b))
                coverage[e]['zero_volume_minutes']+=sum(float(c[5])==0 for c in b.values())
        if any(b is None for b in bars):
            missing_cache_by_window[s['window']]+=1
            continue
        # 30 minutes before settlement, then 1m intervals through T-1.
        for batches in (1,2,4,8,30):
            entry_times=entry_checkpoints(target,batches)
            for part in RATES:
                caps=[]
                for ts in entry_times:
                    c=[]
                    for venue, b in zip(legs,bars):
                        candle=b.get(int(ts)); usd=turnover_usd(venue,symbol,candle,specs) if candle else 0.
                        c.append(max(0.,usd or 0.)*part)
                    caps.append(min(c))
                entry_cap=sum(caps)
                # Compare one exit at T+5 with five equally sized exits T+1..T+5.
                exitcaps={}
                for label,times in (('single',[target+5*60000]),('split5',[target+i*60000 for i in range(1,6)])):
                    vals=[]
                    for ts in times:
                        c=[]
                        for venue,b in zip(legs,bars):
                            candle=b.get(int(ts)); usd=turnover_usd(venue,symbol,candle,specs) if candle else 0.
                            c.append(max(0.,usd or 0.)*part)
                        vals.append(min(c))
                    exitcaps[label]={'capacity':sum(vals),'caps':vals}
                for size in SIZES:
                    tranche=size/batches
                    fill=sum(min(tranche,x) for x in caps)
                    for exit_mode,exit_cap in exitcaps.items():
                        exit_fill=paired_fill(size, caps, exitcaps[exit_mode]['caps'], exit_mode)
                        rows.append({'window':s['window'],'decision_ms':s['decision_ms'],'target_ms':target,'symbol':symbol,
                          'short':legs[0],'long':legs[1],'entry_batches':batches,'participation':part,
                          'per_leg_target_usd':size,'entry_pair_fill_usd':fill,'entry_fill_ratio':fill/size,
                          'entry_capacity_usd':entry_cap,'exit_mode':exit_mode,'exit_capacity_usd':exitcaps[exit_mode]['capacity'],
                          'roundtrip_pair_fill_usd':exit_fill,'roundtrip_fill_ratio':exit_fill/size})
    outdir.mkdir(parents=True,exist_ok=True)
    summary=[]
    for win in ('train','gap','seen','late'):
      for batches in (1,2,4,8,30):
       for part in RATES:
        for size in SIZES:
         for exit_mode in ('single','split5'):
          g=[r for r in rows if r['window']==win and r['entry_batches']==batches and r['participation']==part and r['per_leg_target_usd']==size and r['exit_mode']==exit_mode]
          ratios=[r['roundtrip_fill_ratio'] for r in g]
          summary.append({'window':win,'entry_batches':batches,'participation':part,'target_leg_usd':size,'exit_mode':exit_mode,
            'n':len(g),'complete_pair_coverage':len(g)/max(1,sum(s['window']==win and int(s['slot'])==1 for s in signals)),
            'mean_fill_ratio':float(np.mean(ratios)) if ratios else math.nan,'median_fill_ratio':float(np.median(ratios)) if ratios else math.nan,
            'fully_filled_pct':100*sum(x>=.999999 for x in ratios)/len(ratios) if ratios else math.nan,
            'mean_filled_leg_usd':float(np.mean([r['roundtrip_pair_fill_usd'] for r in g])) if g else math.nan})
    events_path=outdir/'minute_capacity_events.csv.gz'
    summary_path=outdir/'minute_capacity_summary.csv'
    write_csv(events_path,rows,compressed=True)
    write_csv(summary_path,summary)
    # leg-level bottleneck capacity distribution, using 8 evenly spaced entry checks.
    bottleneck=[]
    for x in rows:
      if x['entry_batches']==8 and x['participation']==.01 and x['per_leg_target_usd']==5000 and x['exit_mode']=='split5':
       bottleneck.append(x['roundtrip_pair_fill_usd'])
    # Uncensored schedule capacity is a participation-volume upper bound,
    # distinct from fills at the finite target sizes above.
    capacity_bounds=[]
    for signal in candidate_signals:
      if any((e,signal['symbol']) not in specs for e in (signal['short'],signal['long'])): continue
      target=int(signal['target_ms']); symbol=signal['symbol']; legs=(signal['short'],signal['long'])
      bars=[load_window(root,e,symbol,target) for e in legs]
      if any(b is None for b in bars): continue
      entry_caps=[]
      for ts in entry_checkpoints(target,8):
        usd=[turnover_usd(e,symbol,b.get(int(ts)),specs) if b.get(int(ts)) else 0. for e,b in zip(legs,bars)]
        entry_caps.append(min(max(0.,x or 0.) for x in usd)*.01)
      exit_caps=[]
      for ts in [target+i*60000 for i in range(1,6)]:
        usd=[turnover_usd(e,symbol,b.get(int(ts)),specs) if b.get(int(ts)) else 0. for e,b in zip(legs,bars)]
        exit_caps.append(min(max(0.,x or 0.) for x in usd)*.01)
      capacity_bounds.append(min(sum(entry_caps),sum(exit_caps)))

    relevant_specs={(e, s) for signal in signals if int(signal['slot']) == 1
                     for e, s in ((signal['short'], signal['symbol']),
                                  (signal['long'], signal['symbol']))}
    used_specs={key:specs[key] for key in sorted(relevant_specs) if key in specs}
    meta={'venue_contract_metadata':{f'{e}|{s}':v for (e,s),v in used_specs.items()},
      'contract_specs_used':len(used_specs),'contract_specs_missing':len(relevant_specs-set(used_specs)),
      'metadata_note':'current official specs applied to archived volume; multiplier/history may have changed; missing symbol specs are excluded',
      'ohlcv_unit_provenance':{'binance':'fapi kline field 5 base quantity','okx':'history candle field 5 contracts × ctVal × price if ctValCcy base','bybit':'linear kline field 5 base quantity','gate':'trade aggregation abs(size) contracts × quanto_multiplier × price','bitget':'mix history candle field 5 baseVol'},
      'participation_rates':RATES,'entry_checkpoints':'N evenly spaced minutes from T-30 through T-1 inclusive; equal tranche targets; paired fill capped by smaller venue turnover each checkpoint',
      'exit_checkpoints':'one order at T+5 or five equal tranches at T+1..T+5; each paired tranche is capped by the smaller venue turnover',
      'sample_coverage':dict(coverage),
      'candidate_signals_by_window':signals_by_window,
      'signals_censored_missing_contract_specs_by_window':missing_spec_by_window,
      'signals_censored_missing_minute_cache_by_window':missing_cache_by_window,
      'one_percent_eight_entry_split5_roundtrip_capacity_at_5k_target':summarize(bottleneck),
      'one_percent_eight_entry_split5_uncensored_capacity_upper_bound':summarize(capacity_bounds),
      'caveats':['volume participation proxy only, not order-book depth or maker queue fill','current contract multipliers may differ from historical','does not model fees, slippage, partial-leg exposure, minimum order size or margin','target cohort is only hourly slot-1 high-APR candidates from existing archive']}
    meta['input_sha256']={'signals':hashlib.sha256(signals_path.read_bytes()).hexdigest()}
    if gate_audit.exists():
        meta['input_sha256']['gate_coverage']=hashlib.sha256(gate_audit.read_bytes()).hexdigest()
    meta['output_sha256']={p.name:hashlib.sha256(p.read_bytes()).hexdigest()
                           for p in (events_path,summary_path)}
    (outdir/'minute_capacity_metadata.json').write_text(json.dumps(meta,indent=2,allow_nan=False))
    return meta,summary


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--signals',type=Path,default=Path('data/research/minute_signals.csv'));p.add_argument('--root',type=Path,default=Path('data/research/minutes'));p.add_argument('--output-dir',type=Path,default=Path('docs/research/artifacts'));a=p.parse_args()
    meta,_=run(a.signals,a.root,a.output_dir);print(json.dumps({'coverage':meta['sample_coverage'],'capacity':meta['one_percent_eight_entry_split5_roundtrip_capacity_at_5k_target']},indent=2))
if __name__=='__main__': main()
