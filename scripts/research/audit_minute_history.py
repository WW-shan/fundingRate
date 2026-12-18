"""Verify unique minute bars and cross-check their OHLC against hourly history."""
import argparse
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .backfill_minutes import LIMITS, MIN, expected, path_for, read_cache, windows
from .backfill_gate_minutes import load_archive
from .backfill_replay_ohlcv import Leg, read_json


def ohlc(rows):
    return [rows[0][1], max(r[2] for r in rows), min(r[3] for r in rows), rows[-1][4]]


def audit(archive, root, signals, gate_source=Path('data/research/gate_source')):
    groups = windows(signals, set(LIMITS) | {'gate'})
    counts = defaultdict(Counter)
    files = hashlib.sha256()
    mismatches = []
    for (ex, symbol), targets in sorted(groups.items()):
        stats = counts[ex]
        stats['symbols'] += 1
        seen = {}
        wanted = set()
        hours = set()
        for target in sorted(targets):
            path = path_for(root, ex, symbol, target)
            data = read_cache(path, target)
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else 'missing'
            files.update(f'{path.relative_to(root)} {digest}\n'.encode())
            stats['windows'] += 1
            stats['complete_windows'] += len(data) == len(expected(target))
            stats['absent_windows'] += not path.exists()
            wanted.update(expected(target))
            hours.update([target - 60 * MIN, target])
            if any(t in seen and seen[t] != row for t, row in data.items()):
                raise ValueError(f'inconsistent overlapping windows {path}')
            seen.update(data)
        stats['unique_minutes'] += len(seen)
        stats['missing_unique_minutes'] += len(wanted - seen.keys())
        missing_minutes = wanted - seen.keys()
        if ex == 'gate':
            markets = json.loads((archive / 'markets.json').read_text())['gate']
            contract_by_symbol = {item['symbol']: item['id'] for item in markets}
            contract = contract_by_symbol[symbol]
            covered = 0
            uncovered = 0
            monthly_checks = defaultdict(set)
            for minute in missing_minutes:
                block = gate_source / f'{contract}-{minute // 600_000 * 600}.json'
                month = datetime.fromtimestamp(minute // 1000, timezone.utc).strftime('%Y%m')
                monthly = gate_source / f'{contract}-{month}.csv.gz'
                if monthly.exists():
                    monthly_checks[monthly].add(minute // 1000)
                elif block.exists():
                    source_name, bars = json.loads(block.read_text())
                    if source_name not in {'trades', 'candlesticks'} or not isinstance(bars, dict):
                        raise ValueError(f'invalid Gate source block {block}')
                    # Gate source parsers retain only minutes with observed trades / nonzero
                    # candles. This establishes source coverage, not proof of no exchange trades.
                    if str(minute // 1000) in bars:
                        uncovered += 1
                    else:
                        covered += 1
                else:
                    uncovered += 1
            for monthly, stamps in monthly_checks.items():
                present = load_archive(monthly, stamps)
                covered += len(stamps) - len(present)
                uncovered += len(present)
            stats['source_covered_no_bar_minutes'] += covered
            stats['missing_source_minutes'] += uncovered
        stats['zero_volume_unique_minutes'] += sum(r[5] == 0 for r in seen.values())
        source = Leg(ex, symbol, 0, 0).cache_path(archive)
        hourly = dict(read_json(source)) if source.exists() else {}
        for ts in sorted(hours):
            stamps = range(ts, ts + 60 * MIN, MIN)
            if ts not in hourly:
                stats['no_hourly_reference'] += 1
                continue
            if any(t not in seen for t in stamps):
                stats['incomplete_hour'] += 1
                continue
            rows = [seen[t] for t in stamps]
            active = [row for row in rows if row[5] > 0]
            reference = hourly[ts][:4]
            if reference == ohlc(rows):
                stats['hour_ohlc_equal'] += 1
            elif active and reference == ohlc(active):
                stats['hour_ohlc_equal_excluding_zero_volume'] += 1
            else:
                stats['hour_ohlc_mismatch'] += 1
                mismatches.append(dict(exchange=ex, symbol=symbol, hour_ms=ts,
                                       hourly_ohlc=reference, minute_ohlc=ohlc(rows)))
    return dict(signals_sha256=hashlib.sha256(signals.read_bytes()).hexdigest(),
                cache_sha256=files.hexdigest(),
                hash_method='Ordered by (exchange,symbol,target_ms), hash UTF-8 lines of relative path, '
                            'space, file SHA256 or missing, LF.',
                coverage=counts, mismatches=mismatches)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--root', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--signals', type=Path, default=Path('data/research/minute_signals.csv'))
    parser.add_argument('--gate-source', type=Path, default=Path('data/research/gate_source'))
    parser.add_argument('--output', type=Path, default=Path('docs/research/artifacts/minute_history_audit.json'))
    args = parser.parse_args()
    report = audit(args.archive, args.root, args.signals, args.gate_source)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    print(json.dumps(report['coverage'], indent=2))
    unresolved = any(stats.get('missing_source_minutes', stats['missing_unique_minutes'])
                     for stats in report['coverage'].values())
    raise SystemExit(int(bool(report['mismatches']) or unresolved))
