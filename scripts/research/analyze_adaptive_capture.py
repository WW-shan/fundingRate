"""Recheck each tranche using only completed bars and historical funding."""
import argparse
import csv
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from itertools import product
from pathlib import Path

import numpy as np

from .analyze_minute_capture import MIN, basis, eligible, funding, load_pair, replay, schedule

PLANS = [(45, 1), (45, 8), (30, 1), (30, 8), (30, 30), (5, 4)]
# Thresholds on the prior close of long minus short, in bps.
SPREADS = {'any': None, 'near': (-50, 50), 'bounded': (-200, 200),
           'discount': (-200, -50), 'cheap': (-100, 0), 'discount50': (-np.inf, -50)}
EXITS = ('1', 'split5', 'bracket')


def rate_filters(archive, signal):
    """Previous distinct settlements test persistence without using the next one."""
    decision = int(signal['decision_ms'])
    forecast = float(signal['forecast_bps'])
    last, previous = [], []
    for venue in ('short', 'long'):
        ts, rates, _ = funding(archive, signal[venue], signal['symbol'])
        i = int(ts.searchsorted(decision, side='right')) - 1
        if i < 0:
            raise ValueError('missing historical rate')
        last.append(float(rates[i])*10000)
        j = int(ts.searchsorted(ts[i]-5*MIN)) - 1
        previous.append(float(rates[j])*10000 if j >= 0 else np.nan)
    return {'all': True, 'positive': forecast > 0, 'min36': forecast >= 36,
            'min72': forecast >= 72,
            'capped': 36 <= forecast <= 150 and max(map(abs, last)) <= 150,
            'persistent': forecast >= 36 and previous[0] > previous[1]}


def recheck(plan, prior, spread_rule, quiet):
    bounds = SPREADS[spread_rule]
    for m in schedule(*plan):
        if bounds and (m not in prior or not bounds[0] <= basis(*prior[m]) <= bounds[1]):
            continue
        if quiet and not eligible('quiet', 0, prior, m):
            continue
        yield m


def stats(rows):
    if not rows:
        return {}
    filled, fee, price, gap = np.asarray([r[1:] for r in rows]).T
    gross = fee + price
    net = (gross-36)*filled
    groups = Counter()
    for row, value in zip(rows, net):
        groups[row[0]] += value
    return dict(n=len(rows), coins=len(groups), fill=filled.mean(), funding=fee@filled/filled.sum(),
                price=price@filled/filled.sum(), breakeven=gross@filled/filled.sum(),
                total21=(gross-21)@filled, total36=net.sum(), total50=(gross-50)@filled,
                drop_trade36=net.sum()-net.max(), drop_coin36=net.sum()-max(groups.values()),
                no_gap36=net[gap==0].sum(), worst36=net.min())


def run(archive, root, out):
    picks = list(csv.DictReader((out/'minute_signals.csv').read_text().splitlines()))
    histories, counts, busy = defaultdict(list), defaultdict(Counter), defaultdict(dict)
    keys, previous = set(), {}
    for signal in picks:
        t = int(signal['target_ms'])//MIN
        symbol = signal['symbol']
        pair = (symbol, signal['short'], signal['long'])
        repeat = previous.get(pair) == t-60
        previous[pair] = t
        paired, prior, events, gap = load_pair(archive, root, signal)
        filters = rate_filters(archive, signal)
        cache = {}
        for plan, spread, quiet in product(PLANS, SPREADS, (False, True)):
            orders = tuple(recheck(plan, prior, spread, quiet))
            if not orders:
                continue
            for x in EXITS:
                if (orders, x) not in cache:
                    cache[orders, x] = replay(orders, x, paired, prior, events)
                status, trade = cache[orders, x]
                for rate, first, mode in product(filters, (False, True), ('top', 'dual')):
                    key = (*plan, spread, quiet, x, rate, first, mode)
                    keys.add(key)
                    if not filters[rate] or (repeat and first) or (mode=='top' and signal['slot']=='2'):
                        continue
                    group = signal['window'], *key
                    venues = ('slot',) if mode=='top' else pair[1:]
                    lock = busy[key]
                    if any(lock.get(v, 0) >= t+orders[0] for v in venues):
                        counts[group]['busy'] += 1
                        continue
                    counts[group][status] += 1
                    if status == 'no_fill':
                        continue
                    end = trade[1] if status=='ok' else trade if status=='ambiguous' else np.inf
                    for v in venues:
                        lock[v] = t+end
                    if status == 'ok':
                        # Skipped slices remain cash. Do not resize to the surviving schedule.
                        fill = trade[2]*len(orders)/plan[1]
                        histories[group].append((symbol, fill, *trade[3:5], gap))
    path = out/'adaptive_capture_summary.csv.gz'
    fields = ['window','lead','batches','spread','quiet','exit','rate','first_only','mode']
    statuses = ['busy','no_fill','unclosed','ambiguous']
    import io
    with gzip.GzipFile(str(path), 'wb', mtime=0) as gz, io.TextIOWrapper(gz, newline='') as stream:
        writer = csv.DictWriter(stream, fields+statuses+list(stats([('A',1,0,0,0)])), lineterminator='\n')
        writer.writeheader()
        for window in dict.fromkeys(s['window'] for s in picks):
            for key in sorted(keys):
                group = window, *key
                data = stats(histories[group]) or dict(n=0, coins=0)
                writer.writerow({**dict(zip(fields, group)), **{s: counts[group][s] for s in statuses}, **data})
    print(len(keys), 'configurations')
    sha = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
           (path, out/'minute_signals.csv', archive/'assembly_manifest.csv')}
    (out/'adaptive_capture_metadata.json').write_text(json.dumps(dict(configs=len(keys), sha256=sha), indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--root', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--out', type=Path, default=Path('docs/research/artifacts'))
    args = parser.parse_args()
    run(args.archive, args.root, args.out)
