"""Gate USD perpetual 1m candles from public monthly files and individual trades.

https://www.gate.com/developer/historical_quotes
Archive columns are start_s, contracts, close, high, low, open. Never forward
fill a minute with no observed trade. For months lacking published archives,
use the public futures trades endpoint and preserve exact trade ordering by id.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
from functools import partial
import gzip
import json
import math
from pathlib import Path
import threading
import time

import requests

ARCHIVE = 'https://download.gatedata.org/futures_usdt/candlesticks_1m'
REST = 'https://api.gateio.ws/api/v4/futures/usdt/'
LOCAL = threading.local()
LOCK = threading.Lock()


def get(url, params=None):
    if not hasattr(LOCAL, 'session'):
        LOCAL.session = requests.Session()
    for attempt in range(4):
        with LOCK:
            time.sleep(.09)
        try:
            response = LOCAL.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            if (exc.response is not None and exc.response.status_code in (400, 404)) or attempt == 3:
                raise
            time.sleep(2**attempt)


def aggregate(trades):
    bars = {}
    for item in sorted(trades, key=lambda r: (float(r['create_time']), int(r['id']))):
        price, quantity = float(item['price']), abs(float(item['size']))
        stamp = int(float(item['create_time'])) // 60 * 60
        bar = bars.setdefault(stamp, [price, price, price, price, 0])
        bar[1] = max(bar[1], price)
        bar[2] = min(bar[2], price)
        bar[3] = price
        bar[4] += quantity
    return bars


def fetch_trades(contract, start, end):
    trades = {}
    offset = 0
    while True:
        params = {'contract': contract, 'from': start, 'to': end, 'limit': 1000, 'offset': offset}
        page = get(REST + 'trades', params).json()
        if not isinstance(page, list):
            raise ValueError('invalid trades response')
        last_size = len(trades)
        for item in page:
            if item['contract'] != contract:
                raise ValueError('unexpected contract')
            if start <= float(item['create_time']) < end:
                trades[int(item['id'])] = item
        if len(page) < 1000:
            break
        if len(trades) == last_size or offset >= 9000:
            if end - start < 2:
                raise ValueError('unpageable single second')
            mid = (start + end) // 2
            return fetch_trades(contract, start, mid) + fetch_trades(contract, mid, end)
        offset += len(page)
    return list(trades.values())


def fallback(job):
    cache, contract, start = job
    path = cache / f'{contract}-{start}.json'
    if path.exists():
        return
    if start > time.time() - 9900 * 60:
        params = {'contract': contract, 'from': start, 'to': start+600, 'interval': '1m'}
        rows = get(REST + 'candlesticks', params).json()
        bars = {int(r['t']): [float(r[k]) for k in 'ohlcv'] for r in rows
                if start <= int(r['t']) < start + 600 and float(r['v']) > 0}
        source = 'candlesticks'
    else:
        bars = aggregate(fetch_trades(contract, start, start+600))
        source = 'trades'
    path.write_text(json.dumps([source, bars], allow_nan=False))


def inventory(source, signals):
    markets = json.loads((source/'markets.json').read_text())['gate']
    ids = {row['symbol']: row['id'] for row in markets}
    with signals.open() as file:
        return {(r['symbol'], ids[r['symbol']], int(r['target_ms'])//1000)
                for r in csv.DictReader(file) if 'gate' in (r['short'], r['long'])}


def month(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y%m')


def archive(job, *, cached_only=False):
    cache, contract, period = job
    path = cache / f'{contract}-{period}.csv.gz'
    if not cached_only and not path.exists() and period < month(time.time()):
        try:
            response = get(f'{ARCHIVE}/{period}/{path.name}')
        except requests.HTTPError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        gzip.decompress(response.content)
        path.write_bytes(response.content)
    return path if path.exists() else None


def load_archive(path, requested):
    bars = {}
    with gzip.open(path, 'rt') as file:
        for raw in csv.reader(file):
            stamp = int(raw[0])
            if stamp not in requested:
                continue
            volume, close, high, low, opening = map(float, raw[1:])
            if volume <= 0:
                continue
            bar = [opening, high, low, close, volume]
            if stamp in bars and bars[stamp] != bar:
                raise ValueError(f'conflicting minute in {path} at {stamp}')
            bars[stamp] = bar
    return bars


def window(target):
    return range(target-3900, target+3901, 60)


def run(args):
    jobs = inventory(args.source_dir, args.signals)
    cache = args.cache
    cache.mkdir(parents=True, exist_ok=True)
    requested = defaultdict(set)
    for symbol, contract, target in jobs:
        for t in window(target):
            requested[cache, contract, month(t)].add(t)
    bars = defaultdict(dict)
    sources = defaultdict(dict)
    blocks = set()
    with ThreadPoolExecutor(args.workers) as pool:
        lookup = partial(archive, cached_only=args.cached_only)
        for key, path in zip(requested, pool.map(lookup, requested)):
            _, contract, period = key
            if path:
                rows = load_archive(path, requested[key])
                bars[contract].update(rows)
                sources[contract].update(dict.fromkeys(rows, 'archive'))
            else:
                blocks.update((cache, contract, t//600*600) for t in requested[key])
        if not args.cached_only:
            tasks = {pool.submit(fallback, job): job for job in sorted(blocks)}
            for future in as_completed(tasks):
                if future.exception():
                    print('Fetch error', tasks[future], future.exception(), flush=True)
    missing = []
    for _, contract, start in sorted(blocks):
        path = cache / f'{contract}-{start}.json'
        if not path.exists():
            missing.append((contract, start))
            continue
        source, data = json.loads(path.read_text())
        for stamp, bar in data.items():
            t = int(stamp)
            if start <= t < start+600 and t in requested[cache, contract, month(t)]:
                bars[contract][t] = bar
                sources[contract][t] = source
    audit = []
    for symbol, contract, target in sorted(jobs):
        rows = []
        for t in window(target):
            if t not in bars[contract]:
                continue
            o, h, l, c, v = bars[contract][t]
            if not (0 < l <= min(o, c) <= max(o, c) <= h and v > 0
                    and all(map(math.isfinite, (o, h, l, c, v)))):
                raise ValueError(f'bad candle {symbol} at {t}')
            rows.append([t*1000, o, h, l, c, v])
        output = args.output_dir / 'gate' / symbol / f'{target*1000}.json'
        output.parent.mkdir(parents=True, exist_ok=True)
        tmp = output.with_suffix('.tmp')
        tmp.write_text(json.dumps(rows, allow_nan=False, separators=(',', ':')))
        tmp.replace(output)
        audit.append(dict(symbol=symbol, target_ms=target*1000, count=len(rows),
                          sources=sorted({sources[contract][row[0]//1000] for row in rows})))
    summary = dict(windows=len(audit), complete=sum(r['count']==131 for r in audit),
                   rows=sum(r['count'] for r in audit), missing_blocks=len(missing))
    report = dict(summary=summary, missing=missing, windows=audit)
    (args.output_dir / 'gate_coverage.json').write_text(json.dumps(report, indent=2))
    print(summary)
    return int(bool(missing))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path, default=Path('/tmp/fundingrate-replay-corrected'))
    parser.add_argument('--signals', type=Path, default=Path('data/research/minute_signals.csv'))
    parser.add_argument('--cache', type=Path, default=Path('data/research/gate_source'))
    parser.add_argument('--output-dir', type=Path, default=Path('data/research/minutes'))
    parser.add_argument('--workers', type=int, default=12)
    parser.add_argument('--cached-only', action='store_true')
    raise SystemExit(run(parser.parse_args()))
