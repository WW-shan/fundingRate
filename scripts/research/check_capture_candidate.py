"""Sensitivity and tail checks for the persistent-spread top pick."""
import argparse
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from .analyze_adaptive_capture import rate_filters
from .analyze_minute_capture import basis, load_pair, replay


def by_day(base, out):
    """Resample whole active UTC entry days, keeping all signals on a day together."""
    date = pd.to_datetime(base.target_ms - 45*60_000, unit='ms', utc=True).dt.date
    daily = base.groupby(date.rename('entry_day_utc')).agg(
        n=('net21', 'size'), net21=('net21', 'sum'), net36=('net36', 'sum'))
    daily.to_csv(out/'candidate_daily.csv')
    rng = np.random.default_rng(20261218)
    indices = rng.integers(0, len(daily), size=(20000, len(daily)))
    sample = daily.to_numpy()[indices].sum(axis=1)
    intervals = np.quantile(sample[:, 1:]/sample[:, :1], [.025, .5, .975], axis=0)
    pd.DataFrame(intervals, index=[.025, .5, .975], columns=['net21', 'net36']).to_csv(
        out/'candidate_day_bootstrap.csv', index_label='quantile')


def run(archive, root, out):
    picks = pd.read_csv(out/'minute_signals.csv')
    rows = []
    for idx, signal in picks.query('slot == 1').iterrows():
        if not rate_filters(archive, signal)['persistent']:
            continue
        paired, prior, events, gap = load_pair(archive, root, signal)
        if -45 not in prior or abs(basis(*prior[-45])) > 200:
            continue
        for delay, exit_delay in product((0, 1, 2, 5), (0, 1, 4)):
            status, trade = replay((-45+delay,), str(1+exit_delay), paired, prior, events)
            record = dict(signal=idx, window=signal.window, symbol=signal.symbol,
                          target_ms=signal.target_ms, delay=delay, exit_delay=exit_delay,
                          forecast=signal.forecast_bps, status=status, gap=gap)
            if status == 'ok':
                _, end, _, f, p, _ = trade
                record.update(end=end, funding=f, price=p, net21=f+p-21, net36=f+p-36)
            rows.append(record)
    table = pd.DataFrame(rows)
    table.to_csv(out/'candidate_delay_events.csv', index=False)
    results = []
    base = table.query('status=="ok" and delay==0 and exit_delay==0').set_index('signal')
    by_day(base, out)
    for (delay, exit_delay), group in table.groupby(['delay','exit_delay']):
        closed = group.query('status=="ok"').set_index('signal')
        diff = (closed.net21-base.net21).dropna()
        for name, df in [('pooled', closed), *closed.groupby('window')]:
            net = df.net21
            coins = df.groupby('symbol').net21.sum()
            best = coins.idxmax()
            clean = df[~df.gap]
            d = diff[diff.index.isin(df.index)]
            results.append(dict(delay=delay, exit_delay=exit_delay, window=name, n=len(df),
                                paired_n=len(d), paired_diff=d.mean(), net21=net.mean(),
                                net36=df.net36.mean(), funding=df.funding.mean(), price=df.price.mean(),
                                forecast=df.forecast.mean(), win21=(net>0).mean(), median21=net.median(),
                                worst21=net.min(), best_coin=best, drop_trade21=(net.sum()-net.max())/(len(net)-1),
                                drop_coin21=net[df.symbol!=best].mean(), no_gap_n=len(clean),
                                no_gap21=clean.net21.mean()))
    pd.DataFrame(results).to_csv(out/'candidate_delay_summary.csv', index=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--root', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--out', type=Path, default=Path('docs/research/artifacts'))
    args = parser.parse_args()
    run(args.archive, args.root, args.out)
