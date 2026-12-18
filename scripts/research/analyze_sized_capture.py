"""Replay high-APR picks with minute-volume-limited paired fills."""
import argparse
import csv
from collections import Counter, defaultdict
import hashlib
from .analyze_minute_capacity import write_csv
import json
import math
from pathlib import Path

import numpy as np

from .analyze_minute_capture import MIN, load_pair, schedule
from .analyze_adaptive_capture import rate_filters
from .analyze_minute_capture import basis
from .backfill_minutes import path_for, read_cache

SIZES = (25, 50, 100, 250, 500, 1000, 2500, 5000)
PLANS = (1, 8, 30)
PART = .01


def base_volume(venue, symbol, bar, specs):
    if not bar:
        return 0.
    volume = float(bar[5])
    spec = specs.get(f'{venue}|{symbol}')
    if spec is None:
        # Binance, Bybit and Bitget linear USDT kline volume is base units.
        return volume if venue in ('binance', 'bybit', 'bitget') else None
    if spec['unit'] == 'base':
        return volume
    multiplier = float(spec['multiplier'])
    if spec.get('multiplier_ccy') in ('USDT', 'USD'):
        return volume * multiplier / float(bar[4])
    return volume * multiplier


def fills(quantity, schedule_minutes, last, paired, caps, check=None):
    """Release equal slices as scheduled. Unfilled amounts stay pending."""
    due = done = 0.
    result = []
    for minute in range(schedule_minutes[0], last + 1):
        if minute in schedule_minutes:
            due += quantity / len(schedule_minutes)
        if minute not in paired or (check and not check(minute)):
            continue
        amount = min(due - done, caps[minute])
        if amount > 0:
            result.append((minute, amount, *paired[minute]))
            done += amount
        if math.isclose(done, quantity, rel_tol=1e-12):
            break
    return result


def account(target, quantity, entries, exits, events, paired):
    q = math.fsum(a for _, a, _, _ in entries)
    sold = math.fsum(a for _, a, _, _ in exits)
    result = dict(target_ms=target, status='no_entry', fill=q/quantity, exit_fill=sold/q if q else 0.,
                  entry_notional_usd=sum(a*(s+l)/2 for _, a, s, l in entries),
                  first_entry=entries[0][0] if entries else None,
                  last_exit=exits[-1][0] if exits else None, residual_usd=0.,
                  funding_bps=math.nan, price_bps=math.nan, gross_bps=math.nan,
                  gross_usd=math.nan, net21_usd=math.nan, net36_usd=math.nan)
    if not q:
        return result
    if not math.isclose(sold, q, rel_tol=1e-10):
        result.update(status='residual', residual_usd=(q-sold)*sum(paired[max(paired)])/2)
        return result
    funding = 0.
    for dt, unit in events:
        held = (math.fsum(a for m, a, _, _ in entries if m*MIN < dt)
                - math.fsum(a for m, a, _, _ in exits if m*MIN <= dt))
        if held > q*1e-12:
            if not math.isfinite(unit):
                result.update(status='ambiguous')
                return result
            funding += unit*held
    price = (sum(a*(s-l) for _, a, s, l in entries)
             + sum(a*(l-s) for _, a, s, l in exits))
    gross = funding + price
    scale = result['entry_notional_usd']/10000
    result.update(status='closed', funding_bps=funding/scale, price_bps=price/scale,
                  gross_bps=gross/scale, gross_usd=gross, net21_usd=gross-21*scale,
                  net36_usd=gross-36*scale)
    return result


def simulate(target, size, batches, mode, paired, prior, events, caps):
    core = mode in ('T-45_strict', 'T-45_retry')
    orders = (-45,) if core else schedule(30, batches)
    if orders[0] not in prior:
        return account(target, 1., [], [], [], paired) | {'status': 'no_anchor'}
    quantity = 2*size / sum(prior[orders[0]])
    last = -45 if mode == 'T-45_strict' else -1

    def acceptable(m):
        return not core or (m in prior and abs(basis(*prior[m])) <= 200)

    entries = fills(quantity, orders, last, paired, caps, acceptable)
    plan = (1,) if core else (5,) if mode == 'single' else (1, 2, 3, 4, 5)
    exits = fills(math.fsum(a for _, a, _, _ in entries), plan, 65, paired, caps)
    return account(target, quantity, entries, exits, events, paired)


def capacities(root, venues, symbol, target, specs, paired):
    bars = {v: read_cache(path_for(root, v, symbol, target), target) for v in venues}
    caps = {}
    for m in paired:
        volumes = [base_volume(v, symbol, bars[v][target+m*MIN], specs) for v in venues]
        if None in volumes:
            raise ValueError(f'unknown contract multiplier for {venues} {symbol}')
        caps[m] = min(volumes)*PART
    return caps


def summarize(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row['window'], row['target_usd'], row['entry_batches'], row['exit_mode']].append(row)
    for (window, size, n, mode), group in sorted(groups.items()):
        counts = Counter(r['status'] for r in group)
        closed = [r for r in group if r['status'] == 'closed']
        residual = [r['residual_usd'] for r in group if r['status'] == 'residual']
        totals = {k+'_sum': sum(r[k] for r in closed) for k in ('net21_usd', 'net36_usd', 'gross_usd')}
        averages = {'mean_closed_'+k: np.mean([r[k+'_bps'] for r in closed]) if closed else math.nan
                    for k in ('funding', 'price', 'gross')}
        yield dict(window=window, target_usd=size, entry_batches=n, exit_mode=mode, n=len(group),
                   closed=len(closed), residual=len(residual), ambiguous=counts['ambiguous'],
                   no_anchor=counts['no_anchor'], no_entry=counts['no_entry'], **totals,
                   entry_notional_usd_sum=sum(r['entry_notional_usd'] for r in group),
                   closed_notional_usd=sum(r['entry_notional_usd'] for r in closed),
                   mean_fill=np.mean([r['fill'] for r in group]), **averages,
                   residual_usd_mean=np.mean(residual) if residual else 0.)


def run(archive, root, signals, out, metadata_path):
    specs = json.loads(metadata_path.read_text())['venue_contract_metadata']
    with signals.open() as f:
        picks = [(i, r) for i, r in enumerate(csv.DictReader(f)) if int(r['slot']) == 1]
    rows = []
    for i, sig in picks:
        target, symbol = int(sig['target_ms']), sig['symbol']
        venues = sig['short'], sig['long']
        paired, prior, events, gap = load_pair(archive, root, sig)
        caps = capacities(root, venues, symbol, target, specs, paired)
        plans = [(n, mode) for n in PLANS for mode in ('single', 'split5')]
        if (rate_filters(archive, sig)['persistent'] and -45 in prior
                and abs(basis(*prior[-45])) <= 200):
            plans.extend([(1, 'T-45_strict'), (1, 'T-45_retry')])
        for size in SIZES:
            for n, mode in plans:
                result = simulate(target, size, n, mode, paired, prior, events, caps)
                rows.append(dict(window=sig['window'], signal=i, symbol=symbol,
                                 short=venues[0], long=venues[1], target_usd=size,
                                 entry_batches=n, exit_mode=mode, participation=PART,
                                 gap=int(gap), **result))
    ev = out/'sized_capture_events.csv.gz'
    sm = out/'sized_capture_summary.csv'
    write_csv(ev, rows, compressed=True)
    write_csv(sm, list(summarize(rows)))
    meta={'signals':len(picks),'participation':PART,'sizes_usd':SIZES,'entry_batches':PLANS,
          'special_core_rule':'forecast>=36bps, historical persistence true, T-45 prior-close basis within +/-200bps; compare T-45_strict (single entry attempt) and T-45_retry; exits retry from T+1',
          'input_sha256':hashlib.sha256(signals.read_bytes()).hexdigest(),
          'assembly_manifest_sha256':hashlib.sha256((archive/'assembly_manifest.csv').read_bytes()).hexdigest(),
          'contract_specs_sha256':hashlib.sha256(metadata_path.read_bytes()).hexdigest(),
          'event_sha256':hashlib.sha256(ev.read_bytes()).hexdigest(),'summary_sha256':hashlib.sha256(sm.read_bytes()).hexdigest(),
          'semantics':'1m volume participation upper bound; equal paired base; unsettled residuals excluded from realized PnL; isolated signal replay'}
    (out/'sized_capture_metadata.json').write_text(json.dumps(meta,indent=2)+'\n')
    print(json.dumps(meta))

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--root', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--signals', type=Path, default=Path('data/research/minute_signals.csv'))
    parser.add_argument('--out', type=Path, default=Path('docs/research/artifacts'))
    parser.add_argument('--metadata', type=Path, default=Path('docs/research/artifacts/minute_capacity_metadata.json'))
    args = parser.parse_args()
    run(args.archive, args.root, args.signals, args.out, args.metadata)
