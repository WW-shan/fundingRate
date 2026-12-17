#!/usr/bin/env python3
"""Exhaust OKX settled funding with a response-timestamp cursor.

Public GET only, no keys or environment files. The archive is read only; output
is a separate ``<output>/okx/<symbol>.json.gz`` tree. Unlike a fixed-hour paging
step, the cursor does not skip settlements when funding changes to 1h or 4h.
Only ``realizedRate`` is used. Missing or nonnumeric realized rates are errors,
never replaced by a predicted rate or zero. A completed API traversal is not
proof that the exchange retains every historical settlement.

Example::

  python scripts/research/backfill_replay_funding.py \
    --source-dir /path/to/archive --output-dir /path/to/corrected-funding \
    --start 2026-09-18T00:00:00Z --end 2026-12-17T20:00:00Z
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import threading
import time
import urllib.parse
import urllib.request

ENDPOINT = 'https://www.okx.com/api/v5/public/funding-rate-history'


def read_json(path):
    with (gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz'
          else path.open(encoding='utf-8')) as source:
        return json.load(source)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.part')
    if path.suffix == '.gz':
        with gzip.open(temporary, 'wt', encoding='utf-8') as target:
            json.dump(value, target, separators=(',', ':'), allow_nan=False)
    else:
        temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + '\n')
    temporary.replace(path)


def utc_ms(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def iso(stamp):
    return datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')


class PublicClient:
    def __init__(self, requests_per_second=8, timeout=25, retries=4):
        self.spacing = 1 / requests_per_second
        self.timeout, self.retries = timeout, retries
        self.lock = threading.Lock()
        self.next_request = 0.0

    def get(self, params):
        for attempt in range(self.retries):
            with self.lock:
                now = time.monotonic()
                wait = max(0., self.next_request - now)
                self.next_request = max(now, self.next_request) + self.spacing
            if wait:
                time.sleep(wait)
            try:
                request = urllib.request.Request(ENDPOINT + '?' + urllib.parse.urlencode(params),
                    headers={'User-Agent': 'Mozilla/5.0 (compatible; fundingrate-research/1.0)'})
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = json.load(response)
                if str(payload.get('code')) != '0':
                    raise ValueError(f"public API {payload.get('code')}: {payload.get('msg', '')}")
                return payload['data']
            except Exception:
                if attempt + 1 == self.retries:
                    raise
                time.sleep(1 + 2 * attempt)
        raise AssertionError('unreachable')


def fetch_settled(client, instrument, start, end, limit=100):
    """Move backward from the smallest ACTUALLY RETURNED funding timestamp.

    OKX ``after`` means older than, and returns the newest page below it. Use
    only this bound: with both bounds, OKX also returns the newest page, so
    advancing a lower bound would skip the whole middle of the window. A short
    page is not assumed exhausted. Only an empty page or reaching start stops.
    """
    result, cursor, requests = {}, end + 1, 0
    while cursor > start:
        rows = client.get({'instId': instrument, 'after': cursor, 'limit': limit})
        requests += 1
        if not isinstance(rows, list):
            raise ValueError('expected OKX funding list')
        if not rows:
            break
        stamps = []
        for row in rows:
            stamp = int(row['fundingTime'])
            rate = float(row['realizedRate'])
            if row.get('instId') != instrument or not math.isfinite(rate):
                raise ValueError('unexpected instrument or invalid realized funding rate')
            if not stamp < cursor:
                raise ValueError('funding response outside the requested exclusive cursor bounds')
            stamps.append(stamp)
            if start <= stamp <= end:
                if stamp in result and result[stamp] != rate:
                    raise ValueError('conflicting realized rates at one timestamp')
                result[stamp] = rate
        earliest = min(stamps)
        if earliest >= cursor:
            raise ValueError('funding pagination did not advance')
        cursor = earliest
    return sorted(result.items()), requests


def universe(source, wanted):
    markets = read_json(source / 'markets.json').get('okx', [])
    mapping = {}
    for market in markets:
        symbol = market.get('symbol', '')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/USDT:USDT', symbol) or not market.get('id'):
            continue
        for stem in {symbol.replace('/', '_').replace(':', '_'),
                     re.sub(r'[^A-Za-z0-9]+', '_', symbol).strip('_')}:
            mapping.setdefault(stem, set()).add((symbol, market['id']))
    tasks, excluded = [], []
    for path in sorted((source / 'funding' / 'okx').glob('*.json.gz')):
        candidates = mapping.get(path.name.removesuffix('.json.gz'), set())
        if len(candidates) != 1:
            excluded.append(dict(file=path.name, reason='unknown or ambiguous instrument'))
            continue
        symbol, instrument = next(iter(candidates))
        if not wanted or symbol in wanted:
            tasks.append((symbol, instrument, path))
    return tasks, excluded


def collect(task, args, client, start, end):
    symbol, instrument, old_path = task
    filename = symbol.replace('/', '_').replace(':', '_') + '.json.gz'
    path = args.output_dir / 'okx' / filename
    state_path = args.output_dir / '_provenance' / 'okx' / (filename.removesuffix('.gz'))
    state = read_json(state_path) if state_path.exists() else {}
    cached = (not args.refresh and path.exists() and state.get('start_ms') == start
              and state.get('end_ms') == end and state.get('field') == 'realizedRate'
              and state.get('cursor_rule') == 'exclusive_after_backward_v1'
              and state.get('sha256') == digest(path))
    if args.verify_only and not cached:
        raise ValueError('missing or mismatched funding provenance')
    if not cached:
        rows, requests = fetch_settled(client, instrument, start, end)
        write_json(path, rows)
        state = dict(exchange='okx', symbol=symbol, instrument=instrument, start_ms=start, end_ms=end,
                     endpoint=ENDPOINT, field='realizedRate', query_exhausted=True, requests=requests,
                     cursor_rule='exclusive_after_backward_v1',
                     fetched_utc=iso(int(time.time() * 1000)), sha256=digest(path))
        write_json(state_path, state)
    rows = read_json(path)
    old = {int(t): float(r) for t, r in read_json(old_path) if start <= int(t) <= end}
    new = dict(rows)
    return dict(exchange='okx', symbol=symbol, status='cached' if cached else 'fetched',
                records=len(rows), legacy_records=len(old), added_timestamps=len(new.keys() - old.keys()),
                legacy_timestamps_not_returned=len(old.keys() - new.keys()),
                changed_legacy_rates=sum(new[t] != old[t] for t in new.keys() & old.keys()),
                first_utc=iso(rows[0][0]) if rows else '', last_utc=iso(rows[-1][0]) if rows else '',
                max_gap_hours=max(((b[0] - a[0]) / 3_600_000 for a, b in zip(rows, rows[1:])), default=None),
                requests=state['requests'], sha256=digest(path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--symbol', action='append', default=[])
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--requests-per-second', type=float, default=8)
    parser.add_argument('--timeout', type=float, default=25)
    parser.add_argument('--retries', type=int, default=4)
    parser.add_argument('--refresh', action='store_true')
    parser.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    start, end = utc_ms(args.start), utc_ms(args.end)
    if end < start or end > int(time.time()*1000) or min(args.workers, args.requests_per_second, args.timeout, args.retries) <= 0:
        parser.error('invalid time bounds or positive request settings')
    if args.source_dir.resolve() == args.output_dir.resolve():
        parser.error('use an independent output directory')
    tasks, excluded = universe(args.source_dir, set(args.symbol))
    if not tasks:
        parser.error('no unambiguous funding instruments')
    client = PublicClient(args.requests_per_second, args.timeout, args.retries)
    rows = []
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(collect, task, args, client, start, end): task for task in tasks}
        for future in as_completed(futures):
            task = futures[future]
            try:
                rows.append(future.result())
            except Exception as exc:
                rows.append(dict(exchange='okx', symbol=task[0], status='error', error=str(exc)))
            if len(rows) % 100 == 0:
                print(f'{len(rows)}/{len(tasks)} instruments; errors={sum(r["status"] == "error" for r in rows)}', flush=True)
    rows.sort(key=lambda row: row['symbol'])
    names = list(dict.fromkeys(key for row in rows for key in row))
    with (args.output_dir / 'okx_funding_coverage.csv').open('w', newline='') as target:
        writer = csv.DictWriter(target, fieldnames=names)
        writer.writeheader()
        writer.writerows(rows)
    errors = sum(row['status'] == 'error' for row in rows)
    metadata = dict(exchange='okx', endpoint=ENDPOINT, field='realizedRate',
                    start_ms=start, end_ms=end, instruments=len(tasks), errors=errors, exclusions=excluded,
                    records=sum(row.get('records', 0) for row in rows),
                    added_timestamps=sum(row.get('added_timestamps', 0) for row in rows),
                    changed_legacy_rates=sum(row.get('changed_legacy_rates', 0) for row in rows),
                    note='Response-timestamp cursor; API traversal exhaustion, not proof of historical retention completeness.')
    write_json(args.output_dir / 'okx_funding_coverage.json', metadata)
    print(json.dumps(metadata, indent=2))
    return int(errors > 0)


if __name__ == '__main__':
    raise SystemExit(main())
