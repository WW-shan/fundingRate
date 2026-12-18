"""Load the public-data archive for an hourly, point-in-time funding replay.

Input layout is ``{funding,volume,ohlcv}/{exchange}/{symbol}.json.gz``.  Funding
rows are ``[settled_at_ms, rate]`` and volume rows are ``[UTC_day_open_ms, USD]``.
OHLCV rows are ``[bar_open_ms, [open, high, low, close, volume]]``.  No contract
size, volume unit, mark-price, or order-book assumptions are introduced here.

APR is a ratio, as in the monitor: 10 means 1000% annualized, not 10%.  This is
last *settled* funding, not a reconstruction of historical predicted funding.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any, Iterable

import numpy as np

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
EXCHANGES = ['binance', 'okx', 'bybit', 'gate', 'bitget']
DUPLICATE_WINDOW_MS = 5 * 60_000
MIN_DAILY_QUOTE_VOLUME_USD = 500_000


def _json(path: Path) -> Any:
    with gzip.open(path, 'rt', encoding='utf-8') if path.suffix == '.gz' else path.open(encoding='utf-8') as f:
        return json.load(f)


def _symbol_stem(symbol: str) -> str:
    return symbol.replace('/', '_').replace(':', '_')


def _symbol_from_path(path: Path, known_symbols: dict[str, str]) -> str:
    stem = path.name.removesuffix('.gz').removesuffix('.json')
    if stem in known_symbols:
        return known_symbols[stem]
    suffix = '_USDT_USDT'
    if not stem.endswith(suffix) or len(stem) <= len(suffix):
        raise ValueError(f'Cannot decode USDT perpetual symbol from {path}')
    return f'{stem[:-len(suffix)]}/USDT:USDT'


def _sorted_numeric_rows(rows: Iterable, context: str) -> tuple[np.ndarray, np.ndarray]:
    """Convert two-column rows, retaining stable order for identical timestamps."""
    parsed = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            raise ValueError(f'{context}: expected [timestamp, value], got {row!r}')
        try:
            ts, value = int(row[0]), float(row[1])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f'{context}: non-numeric row {row!r}') from exc
        if not np.isfinite(value):
            raise ValueError(f'{context}: non-finite value at timestamp {ts}')
        parsed.append((ts, value))
    parsed.sort(key=lambda item: item[0])
    return (np.array([row[0] for row in parsed], dtype=np.int64),
            np.array([row[1] for row in parsed], dtype=np.float64))


def deduplicate_funding(rows: Iterable) -> tuple[np.ndarray, np.ndarray]:
    """Remove exact duplicate timestamps while preserving separate settlements.

    Funding records a few seconds apart may be distinct regular/special
    settlements. Only an identical timestamp is deduplicated; stable source
    order makes the last same-timestamp correction visible.
    """
    ts, rates = _sorted_numeric_rows(rows, 'funding')
    if not len(ts):
        return ts, rates
    keep = np.r_[ts[1:] != ts[:-1], True]
    return ts[keep], rates[keep]


def funding_schedule_timestamps(timestamps: np.ndarray, window_ms: int = DUPLICATE_WINDOW_MS) -> np.ndarray:
    """Collapse nearby records only for interval inference, not cash flows.

    Settlement schedule checks use the last timestamp in each cluster anchored
    at its first event. Cash-flow accounting still retains every exact event.
    """
    ts = np.asarray(timestamps, dtype=np.int64)
    if window_ms < 0:
        raise ValueError('window_ms must be non-negative')
    if not len(ts):
        return ts
    result = []
    cluster_start = int(ts[0])
    for index in range(1, len(ts)):
        if int(ts[index]) - cluster_start > window_ms:
            result.append(int(ts[index-1]))
            cluster_start = int(ts[index])
    result.append(int(ts[-1]))
    return np.asarray(result, dtype=np.int64)


def conflicting_funding_timestamps(timestamps: np.ndarray, rates: np.ndarray) -> np.ndarray:
    """Return exact timestamps whose duplicate rows disagree on the rate.

    Such rows cannot be assigned a unique settled cash flow from the archived
    two-column format, so the affected replay event must remain invalid.
    """
    ts = np.asarray(timestamps, dtype=np.int64)
    values = np.asarray(rates, dtype=np.float64)
    conflicts = []
    start = 0
    while start < len(ts):
        end = start + 1
        while end < len(ts) and ts[end] == ts[start]:
            end += 1
        if end-start > 1 and np.any(values[start+1:end] != values[start]):
            conflicts.append(int(ts[start]))
        start = end
    return np.asarray(conflicts, dtype=np.int64)


def nearby_distinct_rate_cluster_count(timestamps: np.ndarray, rates: np.ndarray,
                                       window_ms: int = DUPLICATE_WINDOW_MS) -> int:
    """Count close event clusters with distinct rates for source auditing."""
    ts = np.asarray(timestamps, dtype=np.int64)
    values = np.asarray(rates, dtype=np.float64)
    count, start = 0, 0
    while start < len(ts):
        end = start + 1
        while end < len(ts) and int(ts[end]) - int(ts[start]) <= window_ms:
            end += 1
        if end-start > 1 and np.any(values[start+1:end] != values[start]):
            count += 1
        start = end
    return count


def infer_funding_interval_hours(ts: np.ndarray) -> np.ndarray:
    """At event i, infer its interval using events i-1 and i only.

    Round half up to whole hours and accept rounded intervals in [0.5, 24].
    The first event and intervals outside this range are NaN; no default 8h
    interval is assumed. Small timestamp jitter therefore does not create an
    artificial near-zero interval.
    """
    ts = np.asarray(ts, dtype=np.int64)
    result = np.full(ts.shape, np.nan, dtype=np.float64)
    if len(ts) > 1:
        hours = np.floor(np.diff(ts).astype(np.float64) / HOUR_MS + 0.5)
        valid = (hours >= 0.5) & (hours <= 24)
        result[1:] = np.where(valid, hours, np.nan)
    return result


def _online_funding_interval_hours(ts: np.ndarray) -> np.ndarray:
    """Infer each raw row's interval using nearby rows as one schedule period.

    Every rate remains visible at its own timestamp, including a distinct
    special settlement close to a regular one. Its annualization interval is
    measured from the last row of the preceding schedule cluster. The first
    cluster has no observable interval.
    """
    result = np.full(ts.shape, np.nan, dtype=np.float64)
    if not len(ts):
        return result
    cluster_start = int(ts[0])
    previous_cluster_last = -1
    for index in range(1, len(ts)):
        if int(ts[index]) - cluster_start > DUPLICATE_WINDOW_MS:
            previous_cluster_last = index - 1
            cluster_start = int(ts[index])
        if previous_cluster_last >= 0:
            hours = np.floor((int(ts[index]) - int(ts[previous_cluster_last])) / HOUR_MS + 0.5)
            if 0.5 <= hours <= 24:
                result[index] = hours
    return result


def _candles(rows: Iterable, path: Path) -> dict[int, list]:
    result = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            raise ValueError(f'{path}: expected [bar_open_ms, OHLCV]')
        values = row[1]
        if not isinstance(values, list) or len(values) != 5:
            raise ValueError(f'{path}: expected five unmodified OHLCV values')
        result[int(row[0])] = values
    return result


def load_market(data_dir: str | Path, start_ms: int, end_ms: int) -> dict[str, Any]:
    """Return hourly APR/eligibility arrays and the untruncated source series.

    ``times`` equals ``np.arange(start_ms, end_ms + HOUR_MS, HOUR_MS)``.  Array
    axes are time, sorted symbol union, and ``EXCHANGES``. APR uses only a last
    settled raw event with timestamp <= decision, its backwards inferred
    interval, and an age <= max(1.5*interval, interval+10min). Duplicate rows
    update the visible rate causally and cannot revise earlier decisions.
    Invalid APR values are NaN.
    Eligibility additionally requires the *immediately previous* complete UTC
    day's archived USD quote volume >= 500,000; missing days never forward fill.

    ``funding`` retains all deduplicated events, including outside the replay
    window, for independent cash-flow accounting; ``funding_raw`` additionally
    preserves every source row before duplicate cleaning. ``candles`` preserves
    archived OHLCV values verbatim. No base/contract volume conversion occurs.
    """
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms < start_ms:
        raise ValueError('end_ms must be at or after start_ms')
    base = Path(data_dir)
    if not base.is_dir():
        raise FileNotFoundError(base)
    times = np.arange(start_ms, end_ms + HOUR_MS, HOUR_MS, dtype=np.int64)
    known_symbols: dict[str, str] = {}
    symbols = set()
    manifest_path = base / 'markets.json'
    if manifest_path.exists():
        manifest = _json(manifest_path)
        for exchange in EXCHANGES:
            for market in manifest.get(exchange, []):
                symbol = market.get('symbol', '')
                if symbol.endswith('/USDT:USDT'):
                    symbols.add(symbol)
                    known_symbols[_symbol_stem(symbol)] = symbol
    funding = {}
    funding_raw = {}
    funding_conflicts = {}
    interval_hours = {}
    volumes = {}
    candles = {}
    skipped_files = []
    files = {kind: {ex: 0 for ex in EXCHANGES} for kind in ('funding', 'volume', 'ohlcv')}
    for kind, target in (('funding', funding), ('volume', volumes), ('ohlcv', candles)):
        for exchange in EXCHANGES:
            directory = base / kind / exchange
            paths = sorted(directory.glob('*.json.gz')) if directory.is_dir() else []
            paths += sorted(directory.glob('*.json')) if directory.is_dir() else []
            for path in paths:
                try:
                    symbol = _symbol_from_path(path, known_symbols)
                except ValueError as exc:
                    # Legacy cache debris cannot be assigned to a contract by
                    # guessing a base symbol. Keep an explicit audit trail.
                    skipped_files.append({'path': str(path), 'reason': str(exc)})
                    continue
                key = (symbol, exchange)
                if key in target:
                    raise ValueError(f'Multiple source files for {kind} {key}')
                rows = _json(path)
                symbols.add(symbol)
                files[kind][exchange] += 1
                if kind == 'funding':
                    funding_raw[key] = _sorted_numeric_rows(rows, str(path))
                    funding_conflicts[key] = conflicting_funding_timestamps(*funding_raw[key])
                    target[key] = deduplicate_funding(rows)
                    interval_hours[key] = infer_funding_interval_hours(
                        funding_schedule_timestamps(target[key][0]))
                elif kind == 'volume':
                    target[key] = _sorted_numeric_rows(rows, str(path))
                else:
                    target[key] = _candles(rows, path)
    symbols = sorted(symbols)
    symbol_index = {symbol: index for index, symbol in enumerate(symbols)}
    exchange_index = {exchange: index for index, exchange in enumerate(EXCHANGES)}
    apr = np.full((len(times), len(symbols), len(EXCHANGES)), np.nan, dtype=np.float64)
    eligible = np.zeros(apr.shape, dtype=bool)
    previous_days = times // DAY_MS * DAY_MS - DAY_MS
    for key, (ts, rates) in funding_raw.items():
        if not len(ts):
            continue
        si, ei = symbol_index[key[0]], exchange_index[key[1]]
        # right side includes a settlement exactly at the decision, never +1ms.
        index = np.searchsorted(ts, times, side='right') - 1
        safe_index = np.maximum(index, 0)
        interval = _online_funding_interval_hours(ts)[safe_index]
        age_ms = times - ts[safe_index]
        expiry_ms = np.maximum(1.5 * interval * HOUR_MS, interval * HOUR_MS + 600_000)
        valid = (index >= 0) & np.isfinite(interval) & (age_ms >= 0) & (age_ms <= expiry_ms)
        apr[valid, si, ei] = rates[safe_index[valid]] * 8760 / interval[valid]
        if key not in volumes or not len(volumes[key][0]):
            continue
        day_ts, quote_usd = volumes[key]
        day_index = np.searchsorted(day_ts, previous_days, side='right') - 1
        safe_day_index = np.maximum(day_index, 0)
        day_valid = ((day_index >= 0) & (day_ts[safe_day_index] == previous_days)
                     & (quote_usd[safe_day_index] >= MIN_DAILY_QUOTE_VOLUME_USD))
        eligible[:, si, ei] = valid & day_valid
    raw_count = sum(len(value[0]) for value in funding_raw.values())
    clean_count = sum(len(value[0]) for value in funding.values())
    event_starts = [int(value[0][0]) for value in funding.values() if len(value[0])]
    event_ends = [int(value[0][-1]) for value in funding.values() if len(value[0])]
    metadata = {
        'data_dir': str(base), 'start_ms': start_ms, 'end_ms': end_ms,
        'hours': len(times), 'symbols': len(symbols), 'files': files,
        'skipped_files': skipped_files,
        'funding_records_raw': raw_count, 'funding_records_clean': clean_count,
        'funding_duplicates_removed': raw_count - clean_count,
        'funding_exact_timestamp_conflicts': sum(len(value) for value in funding_conflicts.values()),
        'nearby_distinct_rate_funding_clusters': sum(nearby_distinct_rate_cluster_count(*value)
                                                       for value in funding_raw.values()),
        'funding_first_ms': min(event_starts) if event_starts else None,
        'funding_last_ms': max(event_ends) if event_ends else None,
        'apr_valid_observations': int(np.isfinite(apr).sum()),
        'eligible_observations': int(eligible.sum()),
        'apr_units': 'ratio; 10 = 1000% APR',
        'funding_semantics': 'last settled rate, not upcoming predicted rate',
        'interval_rule': 'latest visible raw event versus last event of preceding distinct cluster; nearest whole hour, half up; 0.5–24h rounded interval',
        'staleness_rule': 'age <= max(1.5 * interval, interval + 10min)',
        'duplicate_window_ms': DUPLICATE_WINDOW_MS,
        'apr_duplicate_rule': 'nearby events are grouped only for schedule inference; each rate becomes visible at its own timestamp',
        'cashflow_duplicate_rule': 'only exact timestamp duplicates removed; close distinct timestamps retained as separate settlements',
        'volume_rule': 'immediately previous complete UTC day; exact timestamp; no forward fill',
        'daily_quote_volume_min_usd': MIN_DAILY_QUOTE_VOLUME_USD,
        'candles_units': 'unaltered source values; no contract/unit inference',
    }
    return {'times': times, 'exchanges': list(EXCHANGES), 'symbols': symbols,
            'apr': apr, 'eligible': eligible, 'funding': funding, 'funding_raw': funding_raw,
            'funding_conflicts': funding_conflicts,
            'interval_hours': interval_hours, 'volumes': volumes, 'candles': candles,
            'metadata': metadata}
