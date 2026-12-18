"""Single-slot size, execution-delay and volume stress on the frozen T-45 signal."""
import argparse
from collections import defaultdict
from itertools import product
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .analyze_adaptive_capture import rate_filters
from .analyze_minute_capture import MIN, basis, load_pair
from .analyze_sized_capture import PART, account, capacities, fills


SIZES = (*range(25, 1001, 25), 1500, 2500, 5000)
RATES = (.001, .005, .01, .02, .05)
DELAYS = (0, 1, 2, 5)


def execution_models(paired, prior, events, caps):
    # A close is the end of the minute. Shift settlement times into the
    # same clock for inventory accounting, retaining bar indices for locking.
    closes = {m: prior[m+1] for m in paired}
    end_events = [(dt-(MIN-1), amount) for dt, amount in events]
    limited = {m: min(v, caps.get(m-1, 0.)) for m, v in caps.items()}
    for price, bars, cashflows in [('open', paired, events), ('close', closes, end_events)]:
        for volume, limits in [('current', caps), ('prior_cap', limited)]:
            yield price, volume, bars, cashflows, limits


def reserve(busy, key, target, result):
    if result['status'] == 'residual':
        busy[key] = np.inf
    elif result['last_exit'] is not None:
        busy[key] = target + result['last_exit']*MIN


def prior_liquidity(caps, prior):
    """Median paired USD available at 1% in five completed minutes, including zeros."""
    return np.median([caps[m]*sum(prior[m+1])/2 if m in caps else 0.
                      for m in range(-50, -45)])


def run(archive, root, out):
    specs = json.loads((out/'minute_capacity_metadata.json').read_text())['venue_contract_metadata']
    picks = pd.read_csv(out/'minute_signals.csv')
    if not picks.target_ms.is_monotonic_increasing:
        raise ValueError('signals must be in chronological order')
    busy, rows = defaultdict(int), []
    for i, sig in picks.query('slot == 1').iterrows():
        if not rate_filters(archive, sig)['persistent']:
            continue
        paired, prior, events, gap = load_pair(archive, root, sig)
        if -45 not in prior or abs(basis(*prior[-45])) > 200:
            continue
        target = int(sig.target_ms)
        caps = capacities(root, (sig.short, sig.long), sig.symbol, target, specs, paired)
        liquidity = prior_liquidity(caps, prior)
        for model in execution_models(paired, prior, events, caps):
            price, volume, bars, cashflows, available = model
            limits_by_rate = {r: {m: v*r/PART for m, v in available.items()} for r in RATES}
            grid = [(r, 0) for r in RATES]
            if volume == 'prior_cap':
                grid.extend((PART, threshold) for threshold in (5, 10, 25, 50))
            for (rate, threshold), delay, size in product(grid, DELAYS, SIZES):
                limits = limits_by_rate[rate]
                key = price, volume, rate, threshold, delay, size
                minute = -45 + delay
                record = dict(price=price, volume=volume, rate=rate, delay=delay, size_usd=size,
                              min_liquidity=threshold, prior_usd=liquidity,
                              signal=i, target_ms=target, window=sig.window,
                              symbol=sig.symbol, gap=gap, status='busy')
                rows.append(record)
                if liquidity < threshold:
                    record['status'] = 'filtered'
                    continue
                if busy[key] >= target + minute*MIN:
                    continue
                q = 2*size / sum(prior[-45])
                orders = fills(q, (minute,), minute, bars, limits)
                exits = fills(sum(a for _, a, _, _ in orders), (1,), 65, bars, limits)
                result = account(target, q, orders, exits, cashflows, bars)
                record.update(result)
                reserve(busy, key, target, result)
    data = pd.DataFrame(rows)
    summary = []
    columns = ['price', 'volume', 'rate', 'min_liquidity', 'delay', 'size_usd']
    for key, group in data.groupby(columns):
        closed = group[group.status == 'closed']
        net = closed.net36_usd
        windows = closed.groupby('window')[['net21_usd', 'net36_usd', 'entry_notional_usd']].sum()
        edge = windows.net36_usd / windows.entry_notional_usd * 10000 + 36
        coin = closed.groupby('symbol').net36_usd.sum()
        windows_count = closed.groupby('window').size()
        summary.append(dict(**dict(zip(columns, key)), n=len(closed),
                            min_window_n=windows_count.min() if len(windows_count)==4 else 0,
                            **{s: (group.status == s).sum() for s in ('filtered','busy','no_entry','ambiguous','residual')},
                            median_usd=closed.entry_notional_usd.median(),
                            net21=closed.net21_usd.sum(), net36=net.sum(),
                            net50=net.sum()-.0014*closed.entry_notional_usd.sum(),
                            worst_break_even_bps=edge.min() if len(edge)==4 else np.nan,
                            drop_coin36=net.sum()-coin.max(), drop_top3_36=net.sum()-net.nlargest(3).sum(),
                            drop_top3_21=closed.net21_usd.sum()-closed.net21_usd.nlargest(3).sum(),
                            no_gap36=closed[~closed.gap].net36_usd.sum(),
                            **{f'{w}_36': v for w, v in windows.net36_usd.items()}))
    pd.DataFrame(summary).to_csv(out/'candidate_size_stress.csv.gz', index=False,
                                 compression={'method': 'gzip', 'mtime': 0})
    data.query('rate == 0.01 and delay == 0').to_csv(out/'candidate_size_events.csv.gz', index=False,
                                                    compression={'method': 'gzip', 'mtime': 0})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--root', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--out', type=Path, default=Path('docs/research/artifacts'))
    args = parser.parse_args()
    run(args.archive, args.root, args.out)
