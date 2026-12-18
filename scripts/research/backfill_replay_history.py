#!/usr/bin/env python3
"""Collect exact public daily USDT quote turnover for replay eligibility.

Binance, Bybit and Bitget use their original quote/turnover response fields.
This deliberately never estimates turnover as closing price times base volume.
OKX and Gate have a separate collector, backfill_replay_quote_volume.py.

The source archive is read only. Universe = unambiguously identified market
metadata with both funding and legacy volume files. Output is a separate root,
<output>/<exchange>/<BASE_USDT_USDT>.json.gz, with [UTC_day_open_ms, USDT] rows.
USDT is the quote currency; conversion of USDT into fiat USD is not assumed.
Only fully closed UTC days are accepted. A successful, hashed provenance
sidecar permits retries to skip already fetched windows, including honest
unknown initial history. Missing history is reported, never interpolated.

Example:
  python3 scripts/research/backfill_replay_history.py \
      --source-dir /path/to/archive --output-dir /path/to/corrected-volume \
      --start 2026-09-18 --end 2026-12-16

This script contains public GET requests only. It does not read environment
files, keys, accounts or private endpoints. Python standard library only.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

DAY_MS = 86_400_000
EXCHANGES = ('binance', 'bybit', 'bitget')
SOURCES = {
    'binance': ('https://fapi.binance.com/fapi/v1/klines', 'row[7] quote asset volume'),
    'bybit': ('https://api.bybit.com/v5/market/kline', 'row[6] turnover, linear USDT'),
    'bitget': ('https://api.bitget.com/api/v2/mix/market/history-candles', 'row[6] quote currency volume'),
}
REQUEST_LOCKS = {exchange: threading.Lock() for exchange in EXCHANGES}
NEXT_REQUEST = {exchange: 0.0 for exchange in EXCHANGES}


def read_json(path: Path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8') as source:
        return json.load(source)


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.part')
    if path.suffix == '.gz':
        with gzip.open(tmp, 'wt', encoding='utf-8') as target:
            json.dump(value, target, separators=(',', ':'), ensure_ascii=False)
    else:
        tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    tmp.replace(path)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def day_ms(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    result = int(parsed.timestamp() * 1000)
    if result % DAY_MS:
        raise ValueError(f'expected UTC midnight, got {value!r}')
    return result


def iso(value: int | None) -> str:
    return '' if value is None else datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')


def source_universe(source_dir: Path, exchanges, symbols=()):
    metadata = read_json(source_dir / 'markets.json')
    tasks, excluded = [], []
    for exchange in exchanges:
        by_stem = {}
        for market in metadata.get(exchange, []):
            symbol = market.get('symbol', '')
            stem = re.sub(r'[^A-Za-z0-9]+', '_', symbol).strip('_')
            by_stem.setdefault(stem, []).append(market)
            canonical = symbol.replace('/', '_').replace(':', '_')
            if canonical != stem:
                by_stem.setdefault(canonical, []).append(market)
        for source in sorted((source_dir / 'volume' / exchange).glob('*.json.gz')):
            if not (source_dir / 'funding' / exchange / source.name).exists():
                excluded.append({'exchange': exchange, 'file': source.name, 'reason': 'no funding file'})
                continue
            stem = source.name.removesuffix('.json.gz')
            matches = by_stem.get(stem, [])
            if len(matches) != 1 or not re.fullmatch(r'[A-Za-z0-9_.-]+/USDT:USDT', matches[0].get('symbol', '')):
                excluded.append({'exchange': exchange, 'file': source.name, 'reason': 'ambiguous or unsupported symbol mapping'})
                continue
            market = matches[0]
            if symbols and market['symbol'] not in symbols:
                continue
            if not market.get('id'):
                excluded.append({'exchange': exchange, 'file': source.name, 'reason': 'missing public market id'})
                continue
            tasks.append((exchange, market['symbol'], market['id']))
    return sorted(set(tasks)), excluded


def public_get(url: str, params: dict, timeout: float, retries: int):
    request = urllib.request.Request(url + '?' + urllib.parse.urlencode(params),
                                     headers={'User-Agent': 'Mozilla/5.0 (compatible; fundingrate-research/1.0)'})
    for attempt in range(retries):
        try:
            exchange = next(name for name, (endpoint, _) in SOURCES.items() if endpoint == url)
            # Stay below Binance's shared public request-weight budget.
            with REQUEST_LOCKS[exchange]:
                pause = NEXT_REQUEST[exchange] - time.monotonic()
                if pause > 0:
                    time.sleep(pause)
                NEXT_REQUEST[exchange] = time.monotonic() + (0.15 if exchange == 'binance' else 0.06)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                value = json.load(response)
            if isinstance(value, dict):
                if 'retCode' in value and str(value['retCode']) != '0':
                    raise ValueError(f"public API code {value['retCode']}: {value.get('retMsg', '')}")
                if 'code' in value and str(value['code']) not in ('0', '00000'):
                    raise ValueError(f"public API code {value['code']}: {value.get('msg', '')}")
            return value
        except Exception:
            if attempt + 1 == retries:
                raise
            time.sleep(min(8, 1 + attempt * 2))
    raise AssertionError('unreachable')


def official_rows(exchange: str, market_id: str, start: int, end: int, timeout: float, retries: int):
    """Return an exhausted public query, including exact native quote turnover."""
    url = SOURCES[exchange][0]
    result = {}
    if exchange == 'binance':
        cursor, limit = start, 1000
        while cursor <= end:
            rows = public_get(url, {'symbol': market_id, 'interval': '1d', 'startTime': cursor,
                                    'endTime': end + DAY_MS - 1, 'limit': limit}, timeout, retries)
            if not isinstance(rows, list):
                raise ValueError('expected Binance kline list')
            if not rows:
                break
            for row in rows:
                if len(row) < 8:
                    raise ValueError('missing Binance quote volume field')
                result[int(row[0])] = float(row[7])
            latest = max(int(row[0]) for row in rows)
            if latest < cursor:
                raise ValueError('Binance pagination did not advance')
            cursor = latest + DAY_MS
            if len(rows) < limit:
                break
    else:
        cursor = end + DAY_MS
        limit = 1000 if exchange == 'bybit' else 200
        while cursor > start:
            if exchange == 'bybit':
                data = public_get(url, {'category': 'linear', 'symbol': market_id, 'interval': 'D',
                                        'start': start, 'end': cursor - 1, 'limit': limit}, timeout, retries)
                rows = data.get('result', {}).get('list')
            else:
                data = public_get(url, {'productType': 'USDT-FUTURES', 'symbol': market_id,
                                        'granularity': '1Dutc', 'endTime': cursor, 'limit': limit}, timeout, retries)
                rows = data.get('data')
            if not isinstance(rows, list):
                raise ValueError(f'{exchange}: expected candle list')
            if not rows:
                break
            for row in rows:
                if len(row) < 7:
                    raise ValueError(f'{exchange}: missing native quote turnover field')
                result[int(row[0])] = float(row[6])
            earliest = min(int(row[0]) for row in rows)
            if earliest >= cursor:
                raise ValueError(f'{exchange}: pagination did not advance')
            cursor = earliest
            if len(rows) < limit:
                break
    output = sorted((stamp, amount) for stamp, amount in result.items() if start <= stamp <= end)
    for stamp, amount in output:
        if stamp % DAY_MS or not math.isfinite(amount) or amount < 0:
            raise ValueError(f'{exchange}: invalid UTC day or turnover at {stamp}')
    return output


def coverage(rows, start: int, end: int):
    values = {}
    duplicates = 0
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 2:
            raise ValueError('expected [UTC_day_open_ms, quote_turnover] rows')
        stamp, amount = int(row[0]), float(row[1])
        if float(row[0]) != stamp or stamp % DAY_MS or not math.isfinite(amount) or amount < 0:
            raise ValueError('unaligned timestamp or invalid quote turnover')
        if stamp in values:
            duplicates += 1
        if start <= stamp <= end:
            values[stamp] = amount
    wanted = set(range(start, end + 1, DAY_MS))
    missing = sorted(wanted - values.keys())
    first = min(values) if values else None
    initial = [stamp for stamp in missing if first is None or stamp < first]
    after = [stamp for stamp in missing if first is not None and stamp >= first]
    return {'records': len(values), 'expected_days': len(wanted), 'first_day': iso(first),
            'last_day': iso(max(values) if values else None), 'duplicate_days': duplicates,
            'initial_history_unknown_days': len(initial), 'missing_after_first_days': len(after),
            'missing_days_utc': ';'.join(iso(stamp) for stamp in missing)}


def collect(task, args, start, end):
    exchange, symbol, market_id = task
    stem = symbol.replace('/', '_').replace(':', '_')
    path = args.output_dir / exchange / (stem + '.json.gz')
    state_path = args.output_dir / '_provenance' / exchange / (stem + '.json')
    state = read_json(state_path) if state_path.exists() else {}
    valid = (path.exists() and state.get('start_ms') == start and state.get('end_ms') == end
             and state.get('field') == SOURCES[exchange][1] and state.get('sha256') == sha256(path))
    skipped = valid and not args.refresh
    if args.verify_only and not valid:
        raise ValueError(f'{exchange} {symbol}: missing or mismatched provenance')
    if not args.verify_only and not skipped:
        rows = official_rows(exchange, market_id, start, end, args.timeout, args.retries)
        write_json(path, rows)
        state = {'exchange': exchange, 'symbol': symbol, 'market_id': market_id,
                 'start_ms': start, 'end_ms': end, 'endpoint': SOURCES[exchange][0],
                 'field': SOURCES[exchange][1], 'quote_currency': 'USDT', 'closed_utc_days_only': True,
                 'fetched_at_utc': iso(int(time.time() * 1000)), 'sha256': sha256(path),
                 'query_exhausted': True}
        write_json(state_path, state)
    rows = read_json(path)
    return {'exchange': exchange, 'symbol': symbol, 'market_id': market_id,
            'status': 'verified' if args.verify_only else 'cached' if skipped else 'fetched',
            'source_field': SOURCES[exchange][1], **coverage(rows, start, end), 'sha256': sha256(path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--source-dir', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--start', required=True, help='inclusive UTC day, YYYY-MM-DD')
    parser.add_argument('--end', required=True, help='inclusive UTC day, YYYY-MM-DD')
    parser.add_argument('--exchanges', nargs='+', choices=EXCHANGES, default=list(EXCHANGES))
    parser.add_argument('--symbol', action='append', default=[], help='optional canonical symbol, repeatable')
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--timeout', type=float, default=25)
    parser.add_argument('--retries', type=int, default=4)
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--verify-only', action='store_true')
    parser.add_argument('--report-prefix', type=Path)
    args = parser.parse_args()
    try:
        start, end = day_ms(args.start), day_ms(args.end)
        if start > end or end + DAY_MS > int(time.time() * 1000):
            raise ValueError('window must be ordered and contain only fully closed UTC days')
        if args.workers < 1 or args.retries < 1 or args.timeout <= 0:
            raise ValueError('workers, retries and timeout must be positive')
        if args.output_dir.resolve().is_relative_to(args.source_dir.resolve()):
            raise ValueError('output must be a separate directory; the source archive is immutable')
        tasks, excluded = source_universe(args.source_dir, args.exchanges, args.symbol)
        if not tasks:
            raise ValueError('no unambiguous funding/volume markets matched the requested universe')
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    report, errors = [], []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(collect, task, args, start, end): task for task in tasks}
        for index, future in enumerate(as_completed(pending), 1):
            try:
                report.append(future.result())
            except Exception as exc:
                exchange, symbol, market_id = pending[future]
                errors.append({'exchange': exchange, 'symbol': symbol, 'market_id': market_id,
                               'error': type(exc).__name__ + ': ' + str(exc)[:250]})
            if index % 100 == 0 or index == len(tasks):
                print(json.dumps({'completed': index, 'total': len(tasks), 'errors': len(errors)}), flush=True)
    report.sort(key=lambda row: (row['exchange'], row['symbol']))
    prefix = args.report_prefix or args.output_dir / 'binance_bybit_bitget_quote_volume'
    prefix.parent.mkdir(parents=True, exist_ok=True)
    fields = ['exchange', 'symbol', 'market_id', 'status', 'source_field', 'records', 'expected_days',
              'first_day', 'last_day', 'duplicate_days', 'initial_history_unknown_days',
              'missing_after_first_days', 'missing_days_utc', 'sha256']
    with prefix.with_suffix('.csv').open('w', encoding='utf-8', newline='') as target:
        writer = csv.DictWriter(target, fieldnames=fields)
        writer.writeheader()
        writer.writerows(report)
    summary = {'generated_at_utc': iso(int(time.time() * 1000)), 'start_day': iso(start), 'end_day': iso(end),
               'quote_currency': 'USDT', 'method': 'native official quote turnover; no close*base approximation',
               'closed_utc_days_only': True, 'universe': 'unambiguous source markets with funding and volume files',
               'requested_markets': len(tasks), 'verified_markets': len(report), 'excluded': excluded, 'errors': errors,
               'rows': sum(row['records'] for row in report),
               'empty_history_markets': sum(row['records'] == 0 for row in report),
               'initial_history_unknown_days': sum(row['initial_history_unknown_days'] for row in report),
               'missing_after_first_days': sum(row['missing_after_first_days'] for row in report),
               'duplicate_days': sum(row['duplicate_days'] for row in report),
               'market_snapshot_limitation': 'current metadata excludes previously delisted contracts; historical universe is not reconstructed'}
    write_json(prefix.with_suffix('.json'), summary)
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return int(bool(errors or summary['missing_after_first_days'] or summary['duplicate_days']))


if __name__ == '__main__':
    sys.exit(main())
