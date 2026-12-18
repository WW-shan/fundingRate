#!/usr/bin/env python3
r"""Backfill and independently verify hourly public-exchange replay prices.

By default, funding_replay_data.load_market reconstructs all eligible
exchange-pair/hour candidates from the funding and quote-volume archives.
The comparable training window ends 2026-11-30 23:00 UTC; the separate test
window ends 2026-12-10 16:00 UTC so four hours for execution plus a 168-hour
hold exits by 2026-12-17 20:00 UTC (its hourly candle closes at 21:00 UTC).
Pass --window START END (repeatable) to select other inclusive UTC windows.

Optional alternative input in --data-dir:
  --candidates edge_candidates.pkl: legacy trusted pandas DataFrame with ts (Unix ms),
    symbol (BASE/USDT:USDT), short, long, spread_apr. Loading this format needs
    pandas and executes Python pickle deserialization; use only your own cache.
    --candidates also accepts CSV/JSON (optionally .gz), without pandas.
  markets.json: optional {exchange: [{symbol, id}, ...]} public market metadata.
    Known market IDs take precedence; otherwise standard USDT perpetual IDs
    are derived from the symbol and checked by the exchange's public API.

Output cache: ohlcv/{exchange}/{symbol with / and : replaced by _}.json.gz,
containing [[bar_open_ms, [open, high, low, close, volume]], ...]. Volume units
are left as returned by each exchange. Prices are never interpolated; only
closed hourly candles count toward verified coverage.

APR is a ratio: --threshold 5 selects >=500% annualized spread. For each
selected exchange/symbol leg, verify every hour from floor(first signal)-25h
through floor(last signal)+168h hold+4h execution delay, inclusive by default.
--lookback, --max-hold, and --execution-delay change those margins. This verifies
coverage for these candidate legs; it is not a claim of all-market coverage.

Examples:
  python3 scripts/research/backfill_replay_ohlcv.py --data-dir /path/to/archive
  python3 scripts/research/backfill_replay_ohlcv.py --data-dir /path/to/archive \
      --threshold 10 --max-hold 168 --verify-only
  python3 scripts/research/backfill_replay_ohlcv.py --data-dir /path/to/archive \
      --window 2026-12-01T00:00:00Z 2026-12-10T16:00:00Z --threshold 10

Only public GET endpoints are used. --verify-only does not access the network.
Use --refresh-since UTC_HOUR when an older cache may contain a candle saved
while forming. Missing initial history remains unknown; the first returned
candle is not independently verified evidence of a contract's listing time.
Exit status: 0 = complete and valid; 1 = gaps, invalid data, or fetch failures;
2 = invalid arguments or input. Reports default to --data-dir and contain no
API keys, credentials, machine paths, or account information.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import pickle
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HOUR_MS = 3_600_000
EXCHANGES = ('binance', 'okx', 'bybit', 'gate', 'bitget')
USER_AGENT = 'Mozilla/5.0 (compatible; fundingrate-research/1.0)'
DEFAULT_WINDOWS = [('2026-09-19T00:00:00Z', '2026-11-30T23:00:00Z'),
                   ('2026-12-01T00:00:00Z', '2026-12-10T16:00:00Z')]


@dataclass(frozen=True)
class Leg:
    exchange: str
    symbol: str
    start: int
    end: int
    first_signal: int = 0
    last_signal: int = 0

    @property
    def expected(self) -> set[int]:
        return set(range(self.start, self.end + 1, HOUR_MS))

    def cache_path(self, data_dir: Path) -> Path:
        stem = self.symbol.replace('/', '_').replace(':', '_')
        return data_dir / 'ohlcv' / self.exchange / (stem + '.json.gz')


def read_json(path: Path) -> Any:
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8') as source:
        return json.load(source)


def timestamp(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError('boolean timestamp')
    try:
        number = int(value)
        if float(value) != number:
            raise ValueError('fractional timestamp')
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'non-integer timestamp: {value!r}') from exc
    return number


def symbol_base(symbol: str) -> str:
    match = re.fullmatch(r'([A-Za-z0-9_.-]+)/USDT:USDT', symbol)
    if not match:
        raise ValueError(f'expected BASE/USDT:USDT symbol, got {symbol!r}')
    return match.group(1)


def legs_from_bounds(bounds: dict, max_hold: int, delay: int, lookback: int) -> list[Leg]:
    if not bounds:
        raise ValueError('no candidate legs meet the APR threshold; refusing an empty success report')
    return [Leg(ex, symbol, first // HOUR_MS * HOUR_MS - lookback * HOUR_MS,
                last // HOUR_MS * HOUR_MS + (max_hold + delay) * HOUR_MS, first, last)
            for (ex, symbol), (first, last) in sorted(bounds.items())]


def load_candidates(path: Path, threshold: float, max_hold: int, delay: int,
                    lookback: int = 25) -> tuple[list[Leg], int, int]:
    if path.suffix in ('.pkl', '.pickle'):
        with path.open('rb') as source:
            data = pickle.load(source)  # Trusted legacy research archive only.
        records = data.to_dict('records') if hasattr(data, 'to_dict') else data
    elif path.name.removesuffix('.gz').endswith('.csv'):
        opener = gzip.open if path.suffix == '.gz' else open
        with opener(path, 'rt', encoding='utf-8', newline='') as source:
            records = list(csv.DictReader(source))
    else:
        records = read_json(path)
    if not isinstance(records, list):
        raise ValueError('candidates must contain a list of records or a pandas DataFrame')
    selected = 0
    symbols = set()
    bounds: dict[tuple[str, str], list[int]] = {}
    required = {'ts', 'symbol', 'short', 'long', 'spread_apr'}
    for index, row in enumerate(records):
        if not isinstance(row, dict) or not required.issubset(row):
            raise ValueError(f'candidate row {index}: required fields are {sorted(required)}')
        apr = float(row['spread_apr'])
        if not math.isfinite(apr) or apr < threshold:
            continue
        short, long = row['short'], row['long']
        if any(value is None or value == '' or (isinstance(value, float) and math.isnan(value))
               for value in (short, long)):
            continue
        if short not in EXCHANGES or long not in EXCHANGES or short == long:
            raise ValueError(f'candidate row {index}: invalid exchange pair {short!r}/{long!r}')
        symbol = str(row['symbol'])
        symbol_base(symbol)
        ts = timestamp(row['ts'])
        selected += 1
        symbols.add(symbol)
        for exchange in (short, long):
            key = exchange, symbol
            if key not in bounds:
                bounds[key] = [ts, ts]
            else:
                bounds[key][0] = min(bounds[key][0], ts)
                bounds[key][1] = max(bounds[key][1], ts)
    return legs_from_bounds(bounds, max_hold, delay, lookback), selected, len(symbols)


def utc_ms(value: str) -> int:
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    result = int(parsed.timestamp() * 1000)
    if result % HOUR_MS:
        raise ValueError(f'window bounds must be whole UTC hours: {value}')
    return result


def load_all_pairs(data_dir: Path, threshold: float, max_hold: int, delay: int,
                   lookback: int, windows: list) -> tuple[list[Leg], int, int, dict]:
    import numpy as np

    if __package__:
        from .funding_replay_data import load_market
    else:
        from funding_replay_data import load_market
    intervals = [(utc_ms(start), utc_ms(end)) for start, end in windows]
    if any(end < start for start, end in intervals):
        raise ValueError('window end must be at or after its start')
    market = load_market(data_dir, min(start for start, _ in intervals), max(end for _, end in intervals))
    times, apr, eligible = market['times'], market['apr'], market['eligible']
    selected_times = np.zeros(len(times), dtype=bool)
    for start, end in intervals:
        selected_times |= (times >= start) & (times <= end)
    bounds = {}
    selected = 0
    symbols = set()
    window_counts = [0] * len(intervals)
    for left in range(len(market['exchanges'])):
        for right in range(left + 1, len(market['exchanges'])):
            valid = (eligible[:, :, left] & eligible[:, :, right]
                     & np.isfinite(apr[:, :, left]) & np.isfinite(apr[:, :, right])
                     & (np.abs(apr[:, :, left] - apr[:, :, right]) >= threshold)
                     & selected_times[:, None])
            selected += int(valid.sum())
            for index, (start, end) in enumerate(intervals):
                window_counts[index] += int(valid[(times >= start) & (times <= end)].sum())
            for symbol_index in np.flatnonzero(valid.any(axis=0)):
                stamps = times[valid[:, symbol_index]]
                symbol = market['symbols'][symbol_index]
                symbol_base(symbol)
                symbols.add(symbol)
                first, last = int(stamps[0]), int(stamps[-1])
                for exchange in (market['exchanges'][left], market['exchanges'][right]):
                    key = exchange, symbol
                    if key not in bounds:
                        bounds[key] = [first, last]
                    else:
                        bounds[key][0] = min(bounds[key][0], first)
                        bounds[key][1] = max(bounds[key][1], last)
    metadata = {'candidate_source': 'all eligible exchange-pair/hour spreads from funding_replay_data.load_market',
                'funding_semantics': 'last settled rate, not historical predicted funding',
                'windows_utc': [{'start': start, 'end': end, 'pair_hours': count}
                                for (start, end), count in zip(windows, window_counts)]}
    return legs_from_bounds(bounds, max_hold, delay, lookback), selected, len(symbols), metadata


def market_id(markets: dict, leg: Leg) -> str:
    for market in markets.get(leg.exchange, []):
        if market.get('symbol') == leg.symbol and market.get('id'):
            return str(market['id'])
    base = symbol_base(leg.symbol)
    if leg.exchange == 'okx':
        return base + '-USDT-SWAP'
    if leg.exchange == 'gate':
        return base + '_USDT'
    return base + 'USDT'


class PublicClient:
    def __init__(self, timeout: float = 25, retries: int = 4):
        self.timeout = timeout
        self.retries = retries

    def get(self, endpoint: str, **params: Any) -> Any:
        url = endpoint + '?' + urllib.parse.urlencode(params)
        for attempt in range(self.retries):
            try:
                request = urllib.request.Request(url, headers={
                    'User-Agent': USER_AGENT, 'Accept': 'application/json'})
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    payload = json.load(response)
                # Some public APIs return throttling inside an HTTP 200 body.
                # Retry these just as transport-level 429 responses.
                if isinstance(payload, dict) and (
                    str(payload.get('retCode')) in {'10006', '10018'}
                    or str(payload.get('code')) in {'-1003', '-1015', '50011', '50040', '429', '429000'}
                    or payload.get('label') == 'TOO_MANY_REQUESTS'
                ):
                    raise ValueError('public API rate limit; retrying')
                return payload
            except (OSError, ValueError):
                if attempt + 1 == self.retries:
                    raise
                time.sleep(min(2 ** attempt, 8))
        raise RuntimeError('unreachable retry state')

    def candles(self, exchange: str, mid: str, start: int, end: int) -> list:
        result = []
        if exchange == 'okx':
            cursor = end + 1
            while cursor > start:
                data = self.get('https://www.okx.com/api/v5/market/history-candles',
                                instId=mid, bar='1H', after=cursor, limit=300)
                if data.get('code') != '0':
                    raise ValueError(f'OKX API error: {data.get("code")}: {data.get("msg")}')
                batch = data.get('data', [])
                if not batch:
                    break
                result.extend([[int(x[0]), [float(v) for v in x[1:6]]] for x in batch])
                oldest = min(int(x[0]) for x in batch)
                if oldest >= cursor:
                    raise ValueError('OKX pagination did not advance')
                cursor = oldest
        else:
            chunk_hours = {'binance': 1000, 'bybit': 800, 'gate': 1000, 'bitget': 180}[exchange]
            cursor = start
            while cursor <= end:
                chunk_end = min(end, cursor + (chunk_hours - 1) * HOUR_MS)
                if exchange == 'binance':
                    batch = self.get('https://fapi.binance.com/fapi/v1/klines',
                                     symbol=mid, interval='1h', startTime=cursor, endTime=chunk_end, limit=1000)
                    if not isinstance(batch, list):
                        raise ValueError(f'Binance API error: {batch!r}')
                    candles = [[int(x[0]), [float(v) for v in x[1:6]]] for x in batch]
                elif exchange == 'bybit':
                    data = self.get('https://api.bybit.com/v5/market/kline',
                                    category='linear', symbol=mid, interval='60',
                                    start=cursor, end=chunk_end, limit=1000)
                    if data.get('retCode') != 0:
                        raise ValueError(f'Bybit API error: {data.get("retCode")}: {data.get("retMsg")}')
                    candles = [[int(x[0]), [float(v) for v in x[1:6]]]
                               for x in data.get('result', {}).get('list', [])]
                elif exchange == 'gate':
                    batch = self.get('https://api.gateio.ws/api/v4/futures/usdt/candlesticks',
                                     contract=mid, interval='1h',
                                     **{'from': cursor // 1000, 'to': (chunk_end + HOUR_MS) // 1000})
                    if not isinstance(batch, list):
                        raise ValueError(f'Gate API error: {batch!r}')
                    candles = [[int(x['t']) * 1000, [float(x[k]) for k in ('o', 'h', 'l', 'c', 'v')]]
                               for x in batch]
                else:
                    # Bitget endTime is exclusive for a candle opening at that
                    # instant. Request one extra hour, then filter locally.
                    data = self.get('https://api.bitget.com/api/v2/mix/market/history-candles',
                                    productType='USDT-FUTURES', symbol=mid, granularity='1H',
                                    startTime=cursor, endTime=chunk_end + HOUR_MS, limit=200)
                    if data.get('code') != '00000':
                        raise ValueError(f'Bitget API error: {data.get("code")}: {data.get("msg")}')
                    candles = [[int(x[0]), [float(v) for v in x[1:6]]] for x in data.get('data', [])]
                result.extend(row for row in candles if cursor <= row[0] <= chunk_end)
                cursor = chunk_end + HOUR_MS
        return [row for row in result if start <= row[0] <= end]


def cache_rows(path: Path) -> list:
    rows = read_json(path) if path.exists() else []
    if not isinstance(rows, list):
        raise ValueError('cache must contain a list of [timestamp, OHLCV] rows')
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError('cache row must be [timestamp, OHLCV]')
        timestamp(row[0])
    return rows


def valid_ohlcv(values: Any) -> bool:
    if not isinstance(values, list) or len(values) != 5:
        return False
    try:
        o, h, low, c, volume = (float(value) for value in values)
    except (TypeError, ValueError, OverflowError):
        return False
    return (all(math.isfinite(v) for v in (o, h, low, c, volume))
            and min(o, h, low, c) > 0 and volume >= 0
            and h >= max(o, low, c) and low <= min(o, h, c))


def missing_ranges(times: set[int]) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    for ts in sorted(times):
        if result and ts == result[-1][1] + HOUR_MS:
            result[-1] = result[-1][0], ts
        else:
            result.append((ts, ts))
    return result


def backfill(leg: Leg, data_dir: Path, markets: dict, client: PublicClient,
             refresh_since: int | None = None) -> dict:
    path = leg.cache_path(data_dir)
    rows = cache_rows(path)
    existing = {timestamp(ts): [timestamp(ts), values] for ts, values in rows}
    counts = Counter(timestamp(row[0]) for row in rows)
    needed = {ts for ts in leg.expected
              if ts not in existing or not valid_ohlcv(existing[ts][1]) or counts[ts] > 1
              or (refresh_since is not None and ts >= refresh_since)}
    mid = market_id(markets, leg)
    if not needed:
        return {'exchange': leg.exchange, 'symbol': leg.symbol, 'market_id': mid,
                'status': 'already_complete', 'new_rows': 0, 'requested_hours': 0, 'error': ''}
    # Drop explicitly refreshed rows first: an old forming snapshot must not
    # survive if a source fails to return its completed replacement.
    merged = {ts: row for ts, row in existing.items()
              if refresh_since is None or ts < refresh_since or ts not in needed}
    for start, end in missing_ranges(needed):
        for ts, values in client.candles(leg.exchange, mid, start, end):
            if not valid_ohlcv(values) or ts % HOUR_MS:
                raise ValueError(f'public API returned invalid hourly OHLCV at {ts}')
            current_hour = int(time.time() * 1000) // HOUR_MS * HOUR_MS
            if ts < current_hour:
                merged[ts] = [ts, values]
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.part')
    try:
        with gzip.open(temporary, 'wt', encoding='utf-8') as output:
            json.dump([merged[ts] for ts in sorted(merged)], output, separators=(',', ':'), allow_nan=False)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return {'exchange': leg.exchange, 'symbol': leg.symbol, 'market_id': mid, 'status': 'fetched',
            'new_rows': len(merged.keys() - existing.keys()), 'requested_hours': len(needed), 'error': ''}


def verify(legs: list[Leg], data_dir: Path) -> list[dict]:
    """Reopen source files; do not use fetch results as coverage evidence."""
    reports = []
    current_hour = int(time.time() * 1000) // HOUR_MS * HOUR_MS
    for leg in legs:
        error = ''
        try:
            rows = cache_rows(leg.cache_path(data_dir))
        except (OSError, ValueError, TypeError, OverflowError) as exc:
            rows = []
            error = f'{type(exc).__name__}: invalid or unreadable cache'
        selected = [(timestamp(ts), values) for ts, values in rows if leg.start <= timestamp(ts) <= leg.end]
        stamps = [ts for ts, _ in selected]
        seen = set(stamps)
        expected = leg.expected
        usable = {ts for ts, values in selected
                  if ts in expected and ts < current_hour and valid_ohlcv(values)}
        missing = sorted(expected - usable)
        available = sorted(usable)
        first_available = available[0] if available else None
        # These missing lookback hours leave volatility/confirmation inputs
        # unknown. Keep them in missing_hours and never synthesize prices.
        signal_start = (leg.first_signal or leg.start) // HOUR_MS * HOUR_MS
        initial_unknown = [ts for ts in missing if ts < signal_start and
                           (first_available is None or ts < first_available)]
        # A candle that opened in this UTC hour is still forming; later bars
        # have not happened and cannot be part of a mature replay yet.
        pending = [ts for ts in missing if ts >= current_hour]
        chunk_hours = {'binance': 1000, 'bybit': 800, 'gate': 1000, 'bitget': 180, 'okx': 300}[leg.exchange]
        repair = set(missing) | {ts for ts, values in selected if not valid_ohlcv(values)}
        request_estimate = sum(math.ceil((end - start + HOUR_MS) / HOUR_MS / chunk_hours)
                               for start, end in missing_ranges(repair))
        reports.append({'exchange': leg.exchange, 'symbol': leg.symbol,
                        'expected_hours': len(expected), 'actual_hours': len(usable),
                        'missing_hours': len(missing), 'duplicate_hours': len(stamps) - len(seen),
                        'initial_history_unknown_hours': len(initial_unknown),
                        'signal_to_exit_missing_hours': sum(ts >= signal_start for ts in missing),
                        'not_yet_closed_hours': len(pending),
                        'unaligned_hours': sum(ts % HOUR_MS != 0 for ts in seen),
                        'invalid_ohlcv_hours': sum(not valid_ohlcv(values) for _, values in selected),
                        'start': leg.start, 'end': leg.end,
                        'first_signal': leg.first_signal, 'last_signal': leg.last_signal,
                        'first_available': first_available,
                        'missing_cache': not leg.cache_path(data_dir).exists(),
                        'estimated_fetch_requests': request_estimate,
                        'missing_timestamps': json.dumps(missing), 'error': error})
    return reports


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument('--data-dir', required=True, type=Path)
    result.add_argument('--candidates', type=Path,
                        help='optional legacy alternative to full-market candidate generation; CSV, JSON, trusted pickle')
    result.add_argument('--window', nargs=2, action='append', metavar=('START', 'END'),
                        help='inclusive whole-hour UTC window; repeatable; default: core through Nov 30 23:00 plus test through Dec 10 16:00 UTC')
    result.add_argument('--threshold', type=float, default=5.0, help='minimum APR ratio, 5 = 500%% (default: 5)')
    result.add_argument('--lookback', type=int, default=25, metavar='HOURS', help='history before first signal (default: 25)')
    result.add_argument('--max-hold', type=int, default=168, metavar='HOURS', help='maximum holding hours (default: 168)')
    result.add_argument('--execution-delay', type=int, default=4, metavar='HOURS', help='extra execution hours (default: 4)')
    result.add_argument('--verify-only', action='store_true', help='verify files without making network requests')
    result.add_argument('--refresh-since',
                        help='refetch existing candles since this UTC hour, repairing older forming snapshots')
    result.add_argument('--report-prefix', type=Path, help='output prefix (default: DATA_DIR/replay_ohlcv_coverage)')
    result.add_argument('--timeout', type=float, default=25, help='timeout per public GET in seconds (default: 25)')
    result.add_argument('--retries', type=int, default=4, help='attempts per public GET (default: 4)')
    return result


def main(argv: list[str] | None = None) -> int:
    arg_parser = parser()
    args = arg_parser.parse_args(argv)
    if not math.isfinite(args.threshold) or args.threshold < 0:
        arg_parser.error('--threshold must be finite and non-negative')
    if args.max_hold < 1 or args.execution_delay < 0 or args.lookback < 0:
        arg_parser.error('--max-hold must be positive; --execution-delay and --lookback must be non-negative')
    if not math.isfinite(args.timeout) or args.timeout <= 0 or args.retries < 1:
        arg_parser.error('--timeout must be positive and finite; --retries must be positive')
    if args.verify_only and args.refresh_since:
        arg_parser.error('--verify-only cannot be combined with --refresh-since')
    try:
        refresh_since = utc_ms(args.refresh_since) if args.refresh_since else None
        if args.candidates:
            candidates = args.candidates if args.candidates.is_absolute() else args.data_dir / args.candidates
            legs, selected, symbol_count = load_candidates(candidates, args.threshold, args.max_hold,
                                                           args.execution_delay, args.lookback)
            metadata = {'candidate_source': 'explicit candidate file; not a complete-market enumeration'}
        else:
            legs, selected, symbol_count, metadata = load_all_pairs(
                args.data_dir, args.threshold, args.max_hold, args.execution_delay, args.lookback,
                args.window or DEFAULT_WINDOWS)
        manifest = []
        if not args.verify_only:
            market_path = args.data_dir / 'markets.json'
            markets = read_json(market_path) if market_path.exists() else {}
            client = PublicClient(args.timeout, args.retries)
            for leg in legs:
                try:
                    record = backfill(leg, args.data_dir, markets, client, refresh_since)
                except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
                    record = {'exchange': leg.exchange, 'symbol': leg.symbol, 'market_id': '',
                              'status': 'error', 'new_rows': 0, 'requested_hours': 0,
                              'error': f'{type(exc).__name__}: public fetch or cache update failed'}
                    print(f'{leg.exchange} {leg.symbol}: {exc}', file=sys.stderr, flush=True)
                manifest.append(record)
                print(f'{leg.exchange} {leg.symbol}: {record["status"]}', file=sys.stderr, flush=True)
        reports = verify(legs, args.data_dir)
        counts = ('expected_hours', 'actual_hours', 'missing_hours', 'duplicate_hours',
                  'unaligned_hours', 'invalid_ohlcv_hours')
        summary = {'candidate_rows': selected, 'symbols': symbol_count, 'exchange_legs': len(legs),
                   'generated_at_utc': datetime.now(timezone.utc).isoformat(),
                   'closed_candles_only': True,
                   'verification_method': 'reopen source caches and check each required hourly timestamp',
                   'fetch_attempted': not args.verify_only,
                   **{name: sum(row[name] for row in reports) for name in counts},
                   'earliest_utc': datetime.fromtimestamp(min(leg.start for leg in legs) / 1000, timezone.utc).isoformat(),
                   'latest_utc': datetime.fromtimestamp(max(leg.end for leg in legs) / 1000, timezone.utc).isoformat(),
                   'per_exchange': {ex: {'legs': sum(row['exchange'] == ex for row in reports),
                                        'hours': sum(row['actual_hours'] for row in reports if row['exchange'] == ex)}
                                    for ex in sorted({leg.exchange for leg in legs})},
                   'threshold_apr_ratio': args.threshold, 'max_hold_hours': args.max_hold,
                   'execution_delay_hours': args.execution_delay,
                   'lookback_hours': args.lookback,
                   'missing_cache_legs': sum(row['missing_cache'] for row in reports),
                   'incomplete_legs': sum(bool(row['missing_hours'] or row['invalid_ohlcv_hours']) for row in reports),
                   'initial_history_unknown_hours': sum(row['initial_history_unknown_hours'] for row in reports),
                   'signal_to_exit_missing_hours': sum(row['signal_to_exit_missing_hours'] for row in reports),
                   'not_yet_closed_hours': sum(row['not_yet_closed_hours'] for row in reports),
                   'estimated_fetch_requests': sum(row['estimated_fetch_requests'] for row in reports),
                   'cache_errors': sum(bool(row['error']) for row in reports),
                   'fetch_errors': sum(row['status'] == 'error' for row in manifest), **metadata}
        prefix = args.report_prefix or args.data_dir / 'replay_ohlcv_coverage'
        write_csv(Path(str(prefix) + '.csv'), reports)
        if manifest:
            write_csv(Path(str(prefix) + '_backfill_manifest.csv'), manifest)
        with Path(str(prefix) + '.json').open('w', encoding='utf-8') as output:
            json.dump(summary, output, indent=2, allow_nan=False)
            output.write('\n')
        print(json.dumps(summary, indent=2))
        failures = ('missing_hours', 'duplicate_hours', 'unaligned_hours', 'invalid_ohlcv_hours',
                    'cache_errors', 'fetch_errors')
        return int(any(summary[name] for name in failures))
    except (OSError, ValueError, TypeError, KeyError, ImportError, OverflowError) as exc:
        print(f'Input/report error: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
