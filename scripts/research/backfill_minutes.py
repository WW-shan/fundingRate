#!/usr/bin/env python3
"""Fetch closed 1m perpetual candles for signal windows using public GET requests.

Gate is handled separately because its REST endpoint has limited history.
Each cache stores [timestamp_ms, O,H,L,C,V] with native volume units. With
--verify-only, no requests are made and coverage is checked from disk.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

if __package__:
    from .backfill_replay_ohlcv import Leg, market_id, symbol_base, valid_ohlcv, write_csv
else:
    from backfill_replay_ohlcv import Leg, market_id, symbol_base, valid_ohlcv, write_csv

MIN = 60_000
HALF = 65 * MIN
LIMITS = {'binance': 499, 'okx': 300, 'bybit': 1000, 'bitget': 200}
SESSION = threading.local()


class Pacer:
    def __init__(self, rate):
        self.interval = 1 / rate
        self.lock = threading.Lock()
        self.next_start = 0.0

    def wait(self):
        with self.lock:
            time.sleep(max(0, self.next_start - time.monotonic()))
            self.next_start = time.monotonic() + self.interval


def query(ex, mid, start, end):
    if ex == 'binance':
        return 'https://fapi.binance.com/fapi/v1/klines', dict(
            symbol=mid, interval='1m', startTime=start, endTime=end, limit=499)
    if ex == 'bybit':
        return 'https://api.bybit.com/v5/market/kline', dict(
            category='linear', symbol=mid, interval='1', start=start, end=end, limit=1000)
    if ex == 'okx':
        return 'https://www.okx.com/api/v5/market/history-candles', dict(
            instId=mid, bar='1m', after=end + 1, limit=300)
    if ex == 'bitget':
        return 'https://api.bitget.com/api/v2/mix/market/history-candles', dict(
            productType='USDT-FUTURES', symbol=mid, granularity='1m', startTime=start,
            endTime=end + MIN, limit=200)
    raise ValueError(ex)


def parse(ex, payload, start, end):
    if ex == 'bybit' and payload.get('retCode') == 0:
        rows = payload['result']['list']
    elif ex == 'okx' and payload.get('code') == '0':
        rows = [row for row in payload['data'] if row[-1] == '1']
    elif ex == 'bitget' and payload.get('code') == '00000':
        rows = payload['data']
    elif ex == 'binance' and isinstance(payload, list):
        rows = payload
    else:
        raise ValueError(f'{ex} API response {str(payload)[:120]}')
    result = {}
    for row in rows:
        ts = int(row[0])
        if start <= ts <= end:
            values = list(map(float, row[1:6]))
            if ts % MIN or ts in result or not valid_ohlcv(values):
                raise ValueError(f'invalid or duplicate candle at {ts}')
            result[ts] = [ts, *values]
    return result


def fetch(ex, mid, start, end, pacer):
    if not hasattr(SESSION, 'http'):
        SESSION.http = requests.Session()
    url, params = query(ex, mid, start, end)
    for attempt in range(4):
        pacer.wait()
        try:
            response = SESSION.http.get(url, params=params, timeout=(6, 12))
            response.raise_for_status()
            return parse(ex, response.json(), start, end)
        except (requests.RequestException, KeyError, TypeError, IndexError, ValueError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def windows(path, selected):
    groups = defaultdict(set)
    with path.open(newline='', encoding='utf-8') as source:
        for row in csv.DictReader(source):
            symbol, target = row['symbol'], int(row['target_ms'])
            base = symbol_base(symbol)
            if base in {'.', '..'} or target % (60 * MIN) or row['short'] == row['long']:
                raise ValueError(f'invalid signal {row}')
            for ex in [row['short'], row['long']]:
                if ex not in LIMITS and ex != 'gate':
                    raise ValueError(f'invalid exchange {ex}')
                if ex in selected:
                    groups[ex, symbol].add(target)
    if not groups:
        raise ValueError('no windows selected')
    return groups


def path_for(root, ex, symbol, target):
    return root / ex / symbol / f'{target}.json'


def read_cache(path, target):
    if not path.exists():
        return {}
    result = {}
    for row in json.loads(path.read_text()):
        ts = row[0]
        if (not isinstance(ts, int) or ts % MIN or abs(ts - target) > HALF
                or ts in result or not valid_ohlcv(row[1:])):
            raise ValueError(f'invalid cache row {path}')
        result[ts] = row
    if list(result) != sorted(result):
        raise ValueError(f'unsorted cache {path}')
    return result


def chunks(missing, limit):
    start = last = None
    for ts in sorted(missing):
        if last is not None and (ts > last + MIN or ts - start >= limit * MIN):
            yield start, last
            start = None
        if start is None:
            start = ts
        last = ts
    if last is not None:
        yield start, last


def expected(target):
    return range(target - HALF, target + HALF + MIN, MIN)


def update(root, ex, symbol, targets, mid, pacer):
    candles, needed, errors = {}, set(), []
    for target in targets:
        cached = read_cache(path_for(root, ex, symbol, target), target)
        if any(ts in candles and candles[ts] != row for ts, row in cached.items()):
            raise ValueError(f'inconsistent overlapping caches for {ex} {symbol}')
        candles.update(cached)
        needed.update(expected(target))
    for start, end in chunks(needed - candles.keys(), LIMITS[ex]):
        try:
            candles.update(fetch(ex, mid, start, end, pacer))
        except (requests.RequestException, KeyError, TypeError, IndexError, ValueError) as exc:
            errors.append((start, end, type(exc).__name__))
            print(ex, symbol, start, str(exc)[:180], flush=True)
    for target in targets:
        path = path_for(root, ex, symbol, target)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = [candles[t] for t in expected(target) if t in candles]
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, separators=(',', ':'), allow_nan=False))
        tmp.replace(path)
    return errors


def run_exchange(ex, groups, args, markets):
    legs = sorted([(sym, times) for (venue, sym), times in groups.items() if venue == ex],
                  key=lambda pair: -len(pair[1]))
    if not legs:
        return []
    pacer = Pacer(8 if ex == 'okx' else 10)
    issues = {}
    if not args.verify_only:
        with ThreadPoolExecutor(args.workers) as workers:
            futures = {workers.submit(update, args.root, ex, sym, times,
                                      market_id(markets, Leg(ex, sym, 0, 0)), pacer): sym
                       for sym, times in legs}
            for i, future in enumerate(as_completed(futures), 1):
                issues[futures[future]] = future.result()
                if i % 25 == 0:
                    print(ex, i, '/', len(legs), flush=True)
    reports = []
    for sym, times in sorted(legs):
        seen = {}
        for target in sorted(times):
            path = path_for(args.root, ex, sym, target)
            values = read_cache(path, target)
            if any(ts in seen and seen[ts] != row for ts, row in values.items()):
                raise ValueError(f'inconsistent overlapping caches for {ex} {sym}')
            seen.update(values)
            missing = sorted(set(expected(target)) - values.keys())
            errors = [why for a, b, why in issues.get(sym, []) if a <= target + HALF and b >= target - HALF]
            reports.append(dict(exchange=ex, symbol=sym, target_ms=target, minutes=len(values),
                                missing=len(missing), missing_ts=json.dumps(missing),
                                zero_volume=sum(r[5] == 0 for r in values.values()),
                                sha256=hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else '',
                                error=','.join(errors)))
    print(ex, len(reports), 'windows, missing', sum(r['missing'] for r in reports), flush=True)
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--signals', type=Path, default=Path('data/research/minute_signals.csv'))
    parser.add_argument('--root', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--markets', type=Path, required=True)
    parser.add_argument('--report', type=Path, default=Path('data/research/minute_coverage.csv'))
    parser.add_argument('--exchange', choices=list(LIMITS), nargs='+', default=list(LIMITS))
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    groups = windows(args.signals, args.exchange)
    if max(max(times) for times in groups.values()) + HALF + MIN > time.time() * 1000:
        parser.error('all requested candles must already be closed')
    markets = json.loads(args.markets.read_text())
    with ThreadPoolExecutor(len(LIMITS)) as pool:
        futures = [pool.submit(run_exchange, ex, groups, args, markets) for ex in sorted(set(args.exchange))]
        reports = [r for task in futures for r in task.result()]
    write_csv(args.report, reports)
    return int(any(r['missing'] or r['error'] for r in reports))


if __name__ == '__main__':
    raise SystemExit(main())
