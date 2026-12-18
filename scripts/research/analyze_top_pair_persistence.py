"""Measure how long the market's top high-APR pair remains attractive.

This is a descriptive signal diagnostic on last-settled APR, not a profit or
predicted-funding backtest. Consecutive hours with the same top pair are folded
into one episode; future APR values are outcomes only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from datetime import datetime
from pathlib import Path

import numpy as np

try:
    from .funding_replay_data import HOUR_MS, load_market
    from .replay_rotation import ReplayEngine
except ImportError:
    from funding_replay_data import HOUR_MS, load_market
    from replay_rotation import ReplayEngine

WINDOWS = {
    'train': ('2026-09-19T00:00:00Z', '2026-11-23T19:00:00Z'),
    'test_seen': ('2026-12-01T00:00:00Z', '2026-12-10T16:00:00Z'),
}
HORIZONS_H = (1, 2, 4, 8)
ENTRY_APR_RATIO = 10.0  # 1000% APR


def timestamp_ms(value: str) -> int:
    return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() * 1000)


def analyze(data_dir: Path) -> list[dict]:
    start = min(timestamp_ms(pair[0]) for pair in WINDOWS.values())
    end = max(timestamp_ms(pair[1]) for pair in WINDOWS.values()) + 9 * HOUR_MS
    market = load_market(data_dir, start, end)
    engine = ReplayEngine(market)
    rows = []
    for window, (start_iso, end_iso) in WINDOWS.items():
        start_ms, end_ms = timestamp_ms(start_iso), timestamp_ms(end_iso)
        episodes = []
        previous_key = None
        for index, decision_ts in enumerate(market['times']):
            if decision_ts < start_ms or decision_ts > end_ms or index + max(HORIZONS_H) >= len(market['times']):
                continue
            candidates = engine.candidates[index]
            if not candidates or candidates[0][0] < ENTRY_APR_RATIO:
                previous_key = None
                continue
            spread, symbol_index, short, long, _ = candidates[0]
            key = (symbol_index, short, long)
            if key == previous_key:
                continue
            previous_key = key
            episodes.append((index, float(spread), symbol_index, short, long))
        for index, entry_spread, symbol_index, short, long in episodes:
            for horizon in HORIZONS_H:
                future_index = index + horizon
                signed = float(market['apr'][future_index, symbol_index, short]
                               - market['apr'][future_index, symbol_index, long])
                rank_lookup = engine.rank_lookup[future_index]
                rank = rank_lookup.get((symbol_index, short, long))
                if rank is None:
                    rank = rank_lookup.get((symbol_index, long, short))
                eligible = (market['eligible'][future_index, symbol_index, short]
                            and market['eligible'][future_index, symbol_index, long])
                valid = np.isfinite(signed)
                rows.append({
                    'decision_ms': int(market['times'][index]),
                    'symbol': market['symbols'][symbol_index],
                    'short_exchange': market['exchanges'][short],
                    'long_exchange': market['exchanges'][long],
                    'window': window, 'horizon_h': horizon, 'entry_apr_ratio': entry_spread,
                    'future_signed_spread_ratio': signed if np.isfinite(signed) else '',
                    'future_abs_spread_ratio': abs(signed) if np.isfinite(signed) else '',
                    'future_rank': rank if rank is not None else '',
                    'valid': bool(valid), 'future_eligible': bool(eligible),
                    'spread_still_positive': bool(valid and signed > 0),
                    'retains_half_entry_spread': bool(valid and signed >= entry_spread * 0.5),
                    'still_at_entry_threshold': bool(valid and signed >= ENTRY_APR_RATIO),
                    'same_pair_still_top1': bool(valid and signed > 0 and rank == 1),
                    'same_pair_still_top5': bool(valid and signed > 0 and rank is not None and rank <= 5),
                })
    return rows


def summarize(rows: list[dict]) -> list[dict]:
    output = []
    for window in WINDOWS:
        for horizon in HORIZONS_H:
            group = [row for row in rows if row['window'] == window and row['horizon_h'] == horizon]
            valid = [row for row in group if row['valid']]
            output.append({
                'window': window, 'entry_apr_ratio': ENTRY_APR_RATIO, 'horizon_h': horizon,
                'episodes': len(group), 'valid_n': len(valid),
                'valid_coverage': len(valid) / len(group) if group else 0.0,
                'spread_still_positive': (sum(row['spread_still_positive'] for row in valid) / len(valid)
                                          if valid else float('nan')),
                'retains_half_entry_spread': (sum(row['retains_half_entry_spread'] for row in valid) / len(valid)
                                              if valid else float('nan')),
                'still_at_entry_threshold': (sum(row['still_at_entry_threshold'] for row in valid) / len(valid)
                                             if valid else float('nan')),
                'same_pair_still_top1': (sum(row['same_pair_still_top1'] for row in valid) / len(valid)
                                         if valid else float('nan')),
                'same_pair_still_top5': (sum(row['same_pair_still_top5'] for row in valid) / len(valid)
                                         if valid else float('nan')),
                'median_entry_spread_ratio': float(np.median([row['entry_apr_ratio'] for row in group])),
                'median_future_abs_spread_ratio': (float(np.median([row['future_abs_spread_ratio'] for row in valid]))
                                                   if valid else float('nan')),
            })
    return output


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as target:
        writer = csv.DictWriter(target, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--events-output', type=Path)
    args = parser.parse_args(argv)
    events = analyze(args.data_dir)
    summary = summarize(events)
    write_csv(args.output, summary)
    events_output = args.events_output or args.output.with_name(args.output.stem + '_events.csv')
    write_csv(events_output, events)
    manifest = args.data_dir / 'assembly_manifest.csv'
    metadata = {
        'windows': WINDOWS, 'entry_apr_ratio': ENTRY_APR_RATIO,
        'horizons_h': HORIZONS_H,
        'input_manifest_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest() if manifest.exists() else None,
        'summary_sha256': hashlib.sha256(args.output.read_bytes()).hexdigest(),
        'events_sha256': hashlib.sha256(events_output.read_bytes()).hexdigest(),
        'valid': 'finite future signed APR; future liquidity eligibility does not censor an outcome',
        'retention': 'original direction signed spread >= half entry spread; reversed direction cannot count as retained or top-ranked',
        'limitations': ['last-settled APR, not historical prediction', 'APR loader masks stale rates; future_eligible additionally includes liquidity eligibility', 'serially correlated episodes; both windows previously inspected', 'no funding cashflow, execution, price PnL or profit conclusion'],
    }
    args.output.with_suffix('.metadata.json').write_text(json.dumps(metadata, indent=2), encoding='utf-8')
    print(json.dumps({'episodes': len(events) // len(HORIZONS_H), 'summary_rows': len(summary),
                      'output': str(args.output)}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
