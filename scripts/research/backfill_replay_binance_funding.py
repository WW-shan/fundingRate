#!/usr/bin/env python3
"""Rebuild Binance funding from monthly public archives and timestamp cursors.

The original archive stays read only. Completed months use Binance Vision CSV
fundingRate archives; the current or unavailable months use the public funding
endpoint, advancing from the actual maximum fundingTime + 1 millisecond.
No assumed 8h settlement interval is used. Public funding GETs are serialized
at <= 1 / 0.66 seconds, below the shared 500 requests per five minutes budget.

Universe is every unambiguous Binance source market with funding and volume
files. Output is <output-dir>/binance/<symbol>.json.gz with exact [timestamp,
rate] rows. Hashed per-market provenance allows interrupted jobs to resume.
Historical absences remain unknown; a completed query is not a guarantee that
the exchange retained all historical events. No account/key/order APIs.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .backfill_replay_history import DAY_MS, iso, read_json, sha256, source_universe, write_json
else:
    from backfill_replay_history import DAY_MS, iso, read_json, sha256, source_universe, write_json

FUNDING_URL = 'https://fapi.binance.com/fapi/v1/fundingRate'
# Large funding queries can receive an HTML 403 response from Binance's edge
# even well below the documented 1000-row cap. Small, cursor-based pages are
# both easier on the public API and reliably accepted across symbols.
API_PAGE_SIZE = 100
FUNDING_LOCK = threading.Lock()
NEXT_FUNDING_REQUEST = 0.0


def utc_ms(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def get_bytes(url, args, *, funding=False, allow_404=False):
    global NEXT_FUNDING_REQUEST
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (compatible; fundingrate-research/1.0)'})
    for attempt in range(args.retries):
        try:
            if funding:
                with FUNDING_LOCK:
                    wait = NEXT_FUNDING_REQUEST - time.monotonic()
                    if wait > 0:
                        time.sleep(wait)
                    NEXT_FUNDING_REQUEST = time.monotonic() + args.funding_delay
            with urllib.request.urlopen(request, timeout=args.timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None
            if attempt + 1 == args.retries:
                raise
            time.sleep(min(20, 2 + attempt * 4))
        except Exception:
            if attempt + 1 == args.retries:
                raise
            time.sleep(min(12, 1 + attempt * 3))
    raise AssertionError('unreachable')


def months_between(start, end):
    date = datetime.fromtimestamp(start / 1000, timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while int(date.timestamp() * 1000) <= end:
        next_date = date.replace(year=date.year + 1, month=1) if date.month == 12 else date.replace(month=date.month + 1)
        yield date.strftime('%Y-%m'), int(date.timestamp() * 1000), int(next_date.timestamp() * 1000)
        date = next_date


def monthly_rows(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = [name for name in archive.namelist() if name.endswith('.csv')]
        if len(names) != 1:
            raise ValueError('expected one funding CSV in official monthly ZIP')
        records = csv.reader(io.StringIO(archive.read(names[0]).decode('utf-8-sig')))
        result = {}
        for row in records:
            if not row or row[0] in ('calc_time', 'funding_time'):
                continue
            if len(row) < 3:
                raise ValueError('missing official funding CSV rate field')
            stamp, rate = int(row[0]), float(row[2])
            if not math.isfinite(rate):
                raise ValueError('non-finite funding rate')
            result[stamp] = rate
        return result


def api_rows(market_id, start, end, args):
    cursor, output, pages = start, {}, 0
    while cursor <= end:
        query = urllib.parse.urlencode({'symbol': market_id, 'startTime': cursor, 'endTime': end, 'limit': API_PAGE_SIZE})
        rows = json.loads(get_bytes(FUNDING_URL + '?' + query, args, funding=True))
        if not isinstance(rows, list):
            raise ValueError('expected public Binance funding list: ' + str(rows)[:150])
        pages += 1
        if not rows:
            break
        stamps = []
        for row in rows:
            stamp, rate = int(row['fundingTime']), float(row['fundingRate'])
            if not math.isfinite(rate):
                raise ValueError('non-finite public funding rate')
            stamps.append(stamp)
            if start <= stamp <= end:
                output[stamp] = rate
        latest = max(stamps)
        if latest < cursor:
            raise ValueError('fundingTime cursor did not advance')
        cursor = latest + 1
        if len(rows) < API_PAGE_SIZE:
            break
    return output, pages


def collect(task, args, start, end):
    exchange, symbol, market_id = task
    stem = symbol.replace('/', '_').replace(':', '_')
    output = args.output_dir / exchange / (stem + '.json.gz')
    state_path = args.output_dir / '_provenance' / exchange / (stem + '.json')
    if output.exists() and state_path.exists() and not args.refresh:
        state = read_json(state_path)
        if state.get('start_ms') == start and state.get('end_ms') == end and state.get('sha256') == sha256(output):
            return {**state['coverage'], 'status': 'cached'}
    rows, archives, unavailable, missing_start = {}, [], [], []
    now = int(time.time() * 1000)
    for month, month_start, next_month in months_between(start, end):
        if next_month > now:
            missing_start.append(max(start, month_start))
            continue
        url = f'https://data.binance.vision/data/futures/um/monthly/fundingRate/{market_id}/{market_id}-fundingRate-{month}.zip'
        raw = get_bytes(url, args, allow_404=True)
        if raw is None:
            unavailable.append(month)
            missing_start.append(max(start, month_start))
        else:
            rows.update(monthly_rows(raw))
            archives.append({'month': month, 'zip_sha256': __import__('hashlib').sha256(raw).hexdigest()})
    api_start = min(missing_start) if missing_start else end + 1
    recent, pages = api_rows(market_id, api_start, end, args)
    rows.update(recent)
    selected = sorted((stamp, rate) for stamp, rate in rows.items() if start <= stamp <= end)
    stamps = [stamp for stamp, _ in selected]
    distinct = [stamp for index, stamp in enumerate(stamps) if index == 0 or stamp - stamps[index - 1] > 300_000]
    gaps = [(right - left) / 3_600_000 for left, right in zip(distinct, distinct[1:])]
    coverage = {'exchange': exchange, 'symbol': symbol, 'market_id': market_id, 'records': len(selected),
                'first_timestamp_utc': iso(stamps[0] if stamps else None),
                'last_timestamp_utc': iso(stamps[-1] if stamps else None),
                'max_distinct_gap_hours': max(gaps) if gaps else None,
                'gaps_over_24h': sum(gap > 24.01 for gap in gaps), 'api_pages': pages,
                'api_start_utc': iso(api_start) if api_start <= end else '',
                'monthly_archives': ';'.join(item['month'] for item in archives),
                'unavailable_monthly_archives': ';'.join(unavailable),
                'status': 'fetched'}
    write_json(output, selected)
    state = {'exchange': exchange, 'symbol': symbol, 'start_ms': start, 'end_ms': end,
             'endpoint': FUNDING_URL, 'cursor': 'actual max fundingTime + 1 millisecond',
             'fetched_at_utc': iso(int(time.time() * 1000)), 'sha256': sha256(output),
             'archive_sources': archives, 'coverage': coverage}
    write_json(state_path, state)
    return coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--symbol', action='append', default=[])
    parser.add_argument('--workers', type=int, default=12)
    parser.add_argument('--timeout', type=float, default=25)
    parser.add_argument('--retries', type=int, default=4)
    parser.add_argument('--funding-delay', type=float, default=0.66)
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--report-prefix', type=Path)
    args = parser.parse_args()
    start, end = utc_ms(args.start), utc_ms(args.end)
    if end < start or end > int(time.time() * 1000):
        parser.error('ordered historical window required')
    if args.funding_delay < 0.61 or args.workers < 1 or args.retries < 1 or args.timeout <= 0:
        parser.error('funding delay must be >=0.61s and workers/retries/timeout positive')
    if args.output_dir.resolve().is_relative_to(args.source_dir.resolve()):
        parser.error('output must be separate; source archive is immutable')
    tasks, excluded = source_universe(args.source_dir, ['binance'], args.symbol)
    if not tasks:
        parser.error('no requested unambiguous Binance source markets')
    report, errors = [], []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(collect, task, args, start, end): task for task in tasks}
        for index, future in enumerate(as_completed(pending), 1):
            try:
                report.append(future.result())
            except Exception as exc:
                errors.append({'symbol': pending[future][1], 'error': type(exc).__name__ + ': ' + str(exc)[:250]})
            if index % 25 == 0 or index == len(tasks):
                print(json.dumps({'completed': index, 'total': len(tasks), 'errors': len(errors)}), flush=True)
    report.sort(key=lambda row: row['symbol'])
    prefix = args.report_prefix or args.output_dir / 'binance_funding_coverage'
    prefix.parent.mkdir(parents=True, exist_ok=True)
    if report:
        with prefix.with_suffix('.csv').open('w', encoding='utf-8', newline='') as target:
            writer = csv.DictWriter(target, fieldnames=list(report[0]))
            writer.writeheader()
            writer.writerows(report)
    summary = {'generated_at_utc': iso(int(time.time() * 1000)), 'start_utc': iso(start), 'end_utc': iso(end),
               'requested_markets': len(tasks), 'successful_markets': len(report), 'excluded': excluded, 'errors': errors,
               'records': sum(row['records'] for row in report), 'empty_markets': sum(row['records'] == 0 for row in report),
               'markets_with_gap_over_24h': sum(row['gaps_over_24h'] > 0 for row in report),
               'api_pages': sum(row['api_pages'] for row in report), 'funding_delay_seconds': args.funding_delay,
               'query': 'monthly official archive plus actual fundingTime cursor; historical absences stay unknown'}
    write_json(prefix.with_suffix('.json'), summary)
    print(json.dumps(summary), flush=True)
    return int(bool(errors))


if __name__ == '__main__':
    sys.exit(main())
