"""Replay fixed high-APR picks, with paired one-minute open execution proxies."""
import argparse
import csv
import gzip
import hashlib
import json
import math
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

import numpy as np

from .backfill_minutes import MIN, HALF, path_for, read_cache
from .funding_replay_data import (_json, _symbol_stem, _sorted_numeric_rows,
                                  conflicting_funding_timestamps, deduplicate_funding)
from .replay_rotation import ReplayEngine

FILTERS = ('all', 'favorable', 'forecast36', 'cover', 'half', 'quiet', 'wait', 'wait_cover',
           'positive', 'discount25', 'discount50', 'discount100', 'discount50_paid')
EXITS = ('1', '5', '15', '30', '60', 'split5', 'recover', 'stable', 'bracket')
PLANS = [(lead, n) for lead in (45, 30, 15, 5, 1) for n in (1, 2, 4, 8, 30) if n <= lead]


def schedule(lead, n):
    if not 1 <= n <= lead <= 54:
        raise ValueError('invalid entry schedule')
    return tuple(-lead + i*(lead-1)//max(n-1, 1) for i in range(n))


def basis(short, long):
    return 20000*(long-short)/(short+long)


@lru_cache(None)
def funding(archive, venue, symbol):
    rows = _json(archive/'funding'/venue/(_symbol_stem(symbol)+'.json.gz'))
    conflicts = conflicting_funding_timestamps(*_sorted_numeric_rows(rows, symbol))
    return *deduplicate_funding(rows), conflicts


def load_pair(archive, root, signal):
    target, symbol = int(signal['target_ms']), signal['symbol']
    opens, closes, events, gaps = [], [], [], []
    for side, venue in enumerate((signal['short'], signal['long'])):
        bars = read_cache(path_for(root, venue, symbol, target), target)
        active = {(t-target)//MIN: b for t, b in bars.items() if b[5] > 0}
        opens.append({m: b[1] for m, b in active.items()})
        closes.append({m: b[4] for m, b in active.items()})
        times, rates, conflicts = funding(archive, venue, symbol)
        start, stop = target-45*MIN, target+HALF
        gaps.extend(ReplayEngine._funding_coverage_audit(times, start, stop))
        lo, hi = times.searchsorted([start, stop])
        for t, r in zip(times[lo:hi], rates[lo:hi]):
            dt = int(t)-target
            price = closes[side].get(dt//MIN-1, math.nan)
            if t in conflicts:
                price = math.nan
            events.append((dt, price*float(r)*(1-2*side)))
    paired = {m: (opens[0][m], opens[1][m]) for m in opens[0].keys() & opens[1].keys()}
    # Indexed by first minute when the two preceding closes are known.
    prior = {m+1: (closes[0][m], closes[1][m]) for m in closes[0].keys() & closes[1].keys()}
    return paired, prior, events, bool(gaps)


def eligible(rule, forecast, prior, m):
    if rule == 'all':
        return True
    if rule == 'forecast36':
        return forecast >= 36
    if rule == 'positive':
        return forecast > 0
    if m not in prior:
        return False
    spread = basis(*prior[m])
    if rule in ('favorable', 'wait'):
        return spread <= 0
    if rule.startswith('discount'):
        threshold = int(rule.split('_')[0][8:])
        return spread <= -threshold and (not rule.endswith('paid') or forecast > 0)
    if rule == 'quiet':
        if any(t not in prior for t in range(m-4, m+1)):
            return False
        return all(max(x)/min(x) <= 1.01 for x in zip(*(prior[t] for t in range(m-4, m+1))))
    if rule not in ('half', 'cover', 'wait_cover'):
        raise ValueError(rule)
    return forecast*(.5 if rule == 'half' else 1) >= 36 + max(0, spread)


def entries(plan, rule, forecast, prior):
    first, n = plan
    if rule.startswith('wait'):
        # Keep enough distinct minutes for all tranches.
        first = next((k for k in range(first, n-1, -1) if eligible(rule, forecast, prior, -k)), 0)
        if not first:
            return ()
    elif not eligible(rule, forecast, prior, -first):
        return ()
    return schedule(first, n)


def exit_plan(rule, prior, entry_diff, scale):
    if rule.isdigit():
        return (int(rule),)
    if rule == 'split5':
        return (1, 2, 3, 4, 5)
    for m in range(1, 30):
        if m not in prior:
            continue
        s, l = prior[m]
        price = (entry_diff+l-s)*scale
        if rule == 'recover' and price >= 0:
            return (m,)
        if rule == 'bracket' and (price >= 25 or price <= -50):
            return (m,)
        if rule == 'stable' and m >= 3 and m-1 in prior and m-2 in prior:
            recent = [basis(*prior[t]) for t in (m-2, m-1, m)]
            if max(recent)-min(recent) <= 10:
                return (m,)
    return (30,)


def cashflow(events, entered, exited):
    """Each filled entry adds 1/n base and each exit removes 1/k base."""
    value = 0.
    for dt, amount in events:
        held = (sum(t*MIN < dt for t in entered)/len(entered)
                - sum(t*MIN <= dt for t in exited)/len(exited))
        if held > 0:
            value += amount*held
    return value



def replay(orders, exit_rule, paired, prior, events):
    filled = tuple(m for m in orders if m in paired)
    if not filled:
        return 'no_fill', None
    s, l = (sum(v)/len(filled) for v in zip(*(paired[t] for t in filled)))
    scale = 20000/(s+l)
    planned = exit_plan(exit_rule, prior, s-l, scale)
    # Use the five-minute buffer also for delayed exits at T+60.
    limit = HALF // MIN
    closed = tuple(next((i for i in range(m, limit+1) if i in paired), limit+1) for m in planned)
    if closed[-1] > limit:
        return 'unclosed', None
    f = cashflow(events, filled, closed)*scale
    if not math.isfinite(f):
        return 'ambiguous', closed[-1]
    p = (s-l+sum(paired[t][1]-paired[t][0] for t in closed)/len(closed))*scale
    return 'ok', (filled[0], closed[-1], len(filled)/len(orders), f, p, basis(s, l))


def metrics(rows):
    if not rows:
        return {}
    fill, f, p, gap = np.array([r[1:] for r in rows]).T
    net = f+p-36
    by_coin = Counter()
    for (symbol, *_), value in zip(rows, net):
        by_coin[symbol] += value
    best = max(by_coin, key=by_coin.get)
    others = [v for (symbol, *_), v in zip(rows, net) if symbol != best]
    return dict(coins=len(by_coin), mean_fill=fill.mean(), funding=f.mean(), price=p.mean(),
                net21=net.mean()+15, net36=net.mean(), net50=net.mean()-14,
                total36=net@fill, hit36=(net>0).mean(), p05=np.quantile(net, .05),
                median36=np.median(net), worst36=net.min(), best_coin=best,
                drop_best=(net.sum()-net.max())/(len(net)-1) if len(net)>1 else None,
                drop_coin=np.mean(others) if others else None,
                no_gap=net[gap==0].mean() if (gap==0).any() else None,
                gaps=int(gap.sum()))


def run(archive, root, signals, out):
    if json.loads((root/'gate_coverage.json').read_text())['summary']['missing_blocks']:
        raise ValueError('finish Gate source retrieval first')
    out.mkdir(exist_ok=True, parents=True)
    with signals.open() as src:
        picks = list(csv.DictReader(src))
    assert picks == sorted(picks, key=lambda r: (int(r['target_ms']), int(r['slot'])))
    summary = out/'minute_capture_summary.csv.gz'
    events_path = out/'minute_capture_events.csv.gz'
    inputs = out/'minute_signals.csv'
    inputs.write_bytes(signals.read_bytes())
    totals = Counter()
    with gzip.GzipFile(filename=str(events_path), mode='wb', mtime=0, compresslevel=4) as gz:
        gz.write(b'signal,lead,batches,filter,exit,first,last,fill,funding,price,basis,gap,top,dual\n')
        histories, stats, busy = defaultdict(list), defaultdict(Counter), defaultdict(dict)
        for idx, signal in enumerate(picks):
            window = signal['window']
            target = int(signal['target_ms'])//MIN
            venues = signal['short'], signal['long']
            slot = int(signal['slot'])
            forecast = float(signal['forecast_bps'])
            paired, prior, events, gap = load_pair(archive, root, signal)
            totals['signals'] += 1
            totals['gap'] += gap
            totals['no_event'] += not any(abs(t) <= 5*MIN for t, _ in events)
            memo = {}
            for plan in PLANS:
                for rule in FILTERS:
                    orders = entries(plan, rule, forecast, prior)
                    if not orders:
                        continue
                    for x in EXITS:
                        key = (*plan, rule, x)
                        if (orders, x) not in memo:
                            memo[orders, x] = replay(orders, x, paired, prior, events)
                        status, trade = memo[orders, x]
                        flags = [0, 0]
                        for j, mode in enumerate(('top', 'dual')):
                            if slot == 2 and j == 0:
                                continue
                            config = (mode, *key)
                            group = (window, *config)
                            lock = busy[config]
                            # Respect the slot limit even when the next top pair uses two new venues.
                            if any(lock.get(v, 0) >= target+orders[0] for v in (venues if j else ('slot',))):
                                stats[group]['busy'] += 1
                                continue
                            stats[group][status] += 1
                            if status == 'no_fill':
                                continue
                            until = trade[1] if status == 'ok' else trade if status == 'ambiguous' else math.inf
                            for v in venues if j else ('slot',):
                                lock[v] = target+until
                            if status == 'ok':
                                flags[j] = 1
                                histories[group].append((signal['symbol'], *trade[2:5], gap))
                        if status == 'ok' and (plan in ((30, 1), (30, 4), (30, 8), (30, 30), (1, 1), (5, 1), (15, 1), (45, 1))
                                               and (x == '5' or rule in ('all', 'cover', 'favorable', 'discount50_paid'))):
                            line = (idx, *key, *trade, int(gap), *flags)
                            gz.write((','.join(map(str, line))+'\n').encode())
            if idx % 300 == 0:
                print(idx, 'of', len(picks), flush=True)
    import io
    fields = ['window', 'mode', 'lead', 'batches', 'filter', 'exit', 'ok', 'busy', 'no_fill',
              'unclosed', 'ambiguous', *metrics([('a', 1., 0., 0., 0)])]
    with gzip.GzipFile(filename=str(summary), mode='wb', mtime=0) as gz, io.TextIOWrapper(gz, newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        for window in dict.fromkeys(p['window'] for p in picks):
            for mode in ('top', 'dual'):
                for plan in PLANS:
                    for rule in FILTERS:
                        for x in EXITS:
                            group = window, mode, *plan, rule, x
                            counter = stats[group]
                            row = dict(zip(fields, group))
                            row.update({k: counter[k] for k in fields[6:11]})
                            row.update(metrics(histories[group]))
                            writer.writerow(row)
    sha = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
           (inputs, events_path, summary, archive/'assembly_manifest.csv', out/'minute_history_audit.json')}
    meta = dict(plans=PLANS, filters=FILTERS, exits=EXITS, totals=totals, sha256=sha)
    (out/'minute_capture_metadata.json').write_text(json.dumps(meta, indent=2)+'\n')
    print(totals)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--root', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--signals', type=Path, default=Path('data/research/minute_signals.csv'))
    parser.add_argument('--out', type=Path, default=Path('docs/research/artifacts'))
    args = parser.parse_args()
    run(args.archive, args.root, args.signals, args.out)
