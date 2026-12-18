"""Measure whether a just-settled funding rate predicts the next settlement.

This is a signal-quality diagnostic, not a strategy return backtest. It uses
only each contract's settled funding history and never treats the next realized
rate as available at the decision time. Nearby records are grouped for event
prediction only; the cashflow archive itself remains untouched.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
from pathlib import Path

import numpy as np

try:
    from .funding_replay_data import HOUR_MS, funding_schedule_timestamps
except ImportError:
    from funding_replay_data import HOUR_MS, funding_schedule_timestamps

YEAR_HOURS = 365 * 24
WINDOWS = {
    'train': ('2026-09-19T00:00:00Z', '2026-11-23T19:00:00Z'),
    'test_seen': ('2026-12-01T00:00:00Z', '2026-12-10T16:00:00Z'),
}
APR_THRESHOLDS = (0.0, 10.0, 50.0, 100.0)  # ratio: 10 = 1000% APR


def _timestamp_ms(value: str) -> int:
    from datetime import datetime
    return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() * 1000)


def load_events(data_dir: Path) -> list[dict]:
    result = []
    for exchange_dir in sorted((data_dir / 'funding').iterdir()):
        if not exchange_dir.is_dir():
            continue
        exchange = exchange_dir.name
        for path in sorted(exchange_dir.glob('*.json.gz')):
            with gzip.open(path, 'rt', encoding='utf-8') as source:
                rows = json.load(source)
            if len(rows) < 3:
                continue
            parsed = sorted(((int(row[0]), float(row[1])) for row in rows), key=lambda x: x[0])
            timestamps = np.asarray([x[0] for x in parsed], dtype=np.int64)
            rates = np.asarray([x[1] for x in parsed], dtype=np.float64)
            schedule = funding_schedule_timestamps(timestamps)
            last_rows = np.searchsorted(timestamps, schedule, side='right') - 1
            schedule_rates = rates[last_rows]
            stem = path.name.removesuffix('.json.gz')
            suffix = '_USDT_USDT'
            symbol = (f'{stem[:-len(suffix)]}/USDT:USDT' if stem.endswith(suffix) else stem)
            for index in range(1, len(schedule) - 1):
                interval_h = int(np.floor((schedule[index] - schedule[index - 1]) / HOUR_MS + 0.5))
                next_interval_h = int(np.floor((schedule[index + 1] - schedule[index]) / HOUR_MS + 0.5))
                if not (1 <= interval_h <= 24 and 1 <= next_interval_h <= 24):
                    continue
                current_rate = float(schedule_rates[index])
                next_rate = float(schedule_rates[index + 1])
                result.append({
                    'exchange': exchange, 'symbol': symbol, 'timestamp_ms': int(schedule[index]),
                    'interval_h': interval_h, 'next_interval_h': next_interval_h,
                    'current_rate': current_rate, 'next_rate': next_rate,
                    'current_apr_ratio': current_rate * YEAR_HOURS / interval_h,
                    'next_apr_ratio': next_rate * YEAR_HOURS / next_interval_h,
                })
    return result


def interval_bucket(hours: int) -> str:
    if hours == 1:
        return '1h'
    if hours <= 4:
        return '2-4h'
    if hours <= 8:
        return '6-8h'
    return '9-24h'


def summarize(events: list[dict]) -> list[dict]:
    windows = {'all': (None, None)}
    windows.update({key: (_timestamp_ms(bounds[0]), _timestamp_ms(bounds[1]))
                    for key, bounds in WINDOWS.items()})
    rows = []
    for window, (start, end) in windows.items():
        selected = [event for event in events
                    if (start is None or start <= event['timestamp_ms'] <= end)]
        for threshold in APR_THRESHOLDS:
            candidates = [event for event in selected
                          if abs(event['current_apr_ratio']) >= threshold]
            by_exchange_interval: dict[tuple[str, str], list[dict]] = {}
            for event in candidates:
                key = (event['exchange'], interval_bucket(event['interval_h']))
                by_exchange_interval.setdefault(key, []).append(event)
            for exchange in sorted({event['exchange'] for event in candidates}):
                for bucket in ('1h', '2-4h', '6-8h', '9-24h'):
                    group = by_exchange_interval.get((exchange, bucket), [])
                    if not group:
                        continue
                    current = np.asarray([abs(event['current_apr_ratio']) for event in group])
                    following = np.asarray([abs(event['next_apr_ratio']) for event in group])
                    nonzero = current > 0
                    ratio_median = (float(np.median(following[nonzero] / current[nonzero]))
                                    if nonzero.any() else float('nan'))
                    current_rate = np.asarray([event['current_rate'] for event in group])
                    next_rate = np.asarray([event['next_rate'] for event in group])
                    rows.append({
                        'window': window, 'apr_threshold_ratio': threshold,
                        'apr_threshold_pct': threshold * 100, 'exchange': exchange,
                        'interval_bucket': bucket, 'observations': len(group),
                        'rate_sign_persistence': float(np.mean(np.sign(current_rate) == np.sign(next_rate))),
                        'next_abs_apr_at_least_half': float(np.mean(following >= current * 0.5)),
                        'median_abs_apr_ratio_next_current': ratio_median,
                        'median_current_abs_apr_ratio': float(np.median(current)),
                        'median_next_abs_apr_ratio': float(np.median(following)),
                    })
    return rows


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        raise ValueError('no funding persistence observations found')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as target:
        writer = csv.DictWriter(target, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    events = load_events(args.data_dir)
    rows = summarize(events)
    write_csv(args.output, rows)
    print(json.dumps({'observations': len(events), 'summary_rows': len(rows),
                      'output': str(args.output)}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
