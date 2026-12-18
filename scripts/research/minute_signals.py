"""Freeze the two disjoint high APR picks before looking at minute prices."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from .analyze_pair_next_funding import ms
from .funding_replay_data import HOUR_MS, load_market, _online_funding_interval_hours
from .replay_rotation import ReplayEngine

MIN = 60_000
WINDOWS = {
    'train': ('2026-09-19', '2026-11-23T20:00'),
    'gap': ('2026-11-23T20:00', '2026-12-01'),
    'seen': ('2026-12-01', '2026-12-10T17:00'),
    'late': ('2026-12-10T17:00', '2026-12-16'),
}


def projected_rate(series, decision, target):
    times, rates = series
    n = times.searchsorted(decision, side='right')
    interval = int(_online_funding_interval_hours(times[:n])[-1])
    anchor = (int(times[n-1]) + HOUR_MS//2) // HOUR_MS * HOUR_MS
    return float(rates[n-1]) if (target-anchor) % (interval*HOUR_MS) == 0 else 0.


def picks(candidates):
    used = set()
    for spread, si, short, long, _ in candidates:
        if spread < 10:
            break
        if used.isdisjoint((short, long)):
            used.update((short, long))
            yield spread, si, short, long
        if len(used) == 4:
            break


def generate(path):
    bounds = [(name, ms(start+'Z' if 'T' in start else start+'T00:00Z'),
               ms(end+'Z' if 'T' in end else end+'T00:00Z'))
              for name, (start, end) in WINDOWS.items()]
    market = load_market(path, bounds[0][1]+5*MIN, bounds[-1][2]-55*MIN)
    engine = ReplayEngine(market)
    rows = []
    for i, ts in enumerate(market['times']):
        target = int(ts)+55*MIN
        window = next(name for name, a, b in bounds if a <= ts < b)
        for slot, (spread, si, a, b) in enumerate(picks(engine.candidates[i]), 1):
            symbol = engine.symbols[si]
            short, long = engine.exchanges[a], engine.exchanges[b]
            rates = [projected_rate(market['funding_raw'][symbol, ex], ts, target)
                     for ex in (short, long)]
            rows.append(dict(window=window, decision_ms=int(ts), target_ms=target,
                             slot=slot, symbol=symbol, short=short, long=long,
                             apr_ratio=spread, forecast_bps=(rates[0]-rates[1])*1e4))
    return pd.DataFrame(rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    signals = generate(args.archive)
    signals.to_csv(args.output, index=False)
    print(signals.groupby(['window','slot']).size())
