"""Archive settled Gate funding using actual response cursors, public GET only.

The CCXT deterministic 8h step can truncate 1h histories at the API's row cap.
This collector exhausts /futures/usdt/funding_rate backwards from a fixed
already-observed cutoff. Original archives remain read only; missing rates
stay unknown. Exact native second timestamps are preserved in milliseconds.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
from pathlib import Path

try:
    from .backfill_replay_quote_volume import PublicClient, safe_symbol, write_archive
except ImportError:
    from backfill_replay_quote_volume import PublicClient, safe_symbol, write_archive


def stamp_ms(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp()*1000)


def fetch_gate_funding(client, contract, start_ms, end_ms):
    """Both boundaries inclusive; stop only at the start or an empty page."""
    start_s, cursor = math.ceil(start_ms/1000), end_ms//1000
    values, conflicts, pages, records = {}, set(), 0, 0
    while cursor >= start_s:
        rows = client.get('gate', 'https://api.gateio.ws/api/v4/futures/usdt/funding_rate',
                          dict(contract=contract, limit=1000, **{'from': start_s, 'to': cursor}))
        pages += 1
        if not rows:
            break
        stamps = []
        for row in rows:
            raw = float(row['t'])
            rate = float(row['r'])
            if not math.isfinite(raw) or raw != int(raw) or not math.isfinite(rate):
                raise ValueError('invalid official funding timestamp/rate')
            ts_s = int(raw)
            if ts_s > cursor:
                raise ValueError('official response exceeds requested cursor')
            stamps.append(ts_s)
            ts = ts_s*1000
            if start_ms <= ts <= end_ms:
                if ts in values and values[ts] != rate:
                    conflicts.add(ts)
                else:
                    values[ts] = rate
        records += len(rows)
        oldest = min(stamps)
        if oldest < start_s:
            break
        next_cursor = oldest-1
        if next_cursor >= cursor:
            raise ValueError('funding cursor did not advance')
        cursor = next_cursor
        if pages > 10000:
            raise ValueError('excessive funding pages')
    for ts in conflicts:
        values.pop(ts, None)
    return values, dict(pages=pages, raw_records=records, conflicting_timestamps=len(conflicts),
                        exhausted=True)


def inventory(source):
    markets = json.loads((source/'markets.json').read_text())['gate']
    mapped = {}
    for market in markets:
        mapped.setdefault(safe_symbol(market['symbol'])+'.json.gz', []).append(market)
    jobs, excluded = [], []
    for path in sorted((source/'funding'/'gate').glob('*.json.gz')):
        choices = mapped.get(path.name, [])
        if len(choices) != 1 or not choices[0]['symbol'].endswith('/USDT:USDT'):
            excluded.append(dict(file=path.name, reason='unmapped_or_ambiguous_contract'))
            continue
        market = choices[0]
        jobs.append(dict(file=path.name, symbol=market['symbol'], contract=market['id']))
    return jobs, excluded


def run(args):
    start, end = stamp_ms(args.start), stamp_ms(args.end)
    now = int(datetime.now(timezone.utc).timestamp()*1000)
    if not start <= end <= now:
        raise ValueError('require start <= end <= actual current UTC time')
    source, output = Path(args.source_dir), Path(args.output_dir)
    if output.resolve() == (source/'funding').resolve():
        raise ValueError('corrected output must be separate from original funding cache')
    output.mkdir(parents=True, exist_ok=True)
    jobs, excluded = inventory(source)
    if args.limit is not None:
        jobs = jobs[:args.limit]
    if args.contracts:
        jobs = [job for job in jobs if job['contract'] in args.contracts]
    client = PublicClient(args.requests_per_second, args.timeout, args.retries)

    def work(job):
        path = output/'gate'/job['file']
        audit, error = {}, ''
        try:
            values, audit = fetch_gate_funding(client, job['contract'], start, end)
            write_archive(path, values)
            saved = json.loads(gzip.decompress(path.read_bytes()))
            if sorted(values.items()) != [tuple(row) for row in saved]:
                raise ValueError('funding gzip roundtrip mismatch')
            original = json.loads(gzip.decompress((source/'funding'/'gate'/job['file']).read_bytes()))
            old = {int(t):float(r) for t,r in original if start <= int(t) <= end}
            audit.update(old_records=len(old), new_records=len(values),
                         added_timestamps=len(set(values)-set(old)),
                         original_timestamps_absent=len(set(old)-set(values)),
                         changed_rates=sum(old[t] != values[t] for t in old.keys() & values.keys()),
                         first_ms=min(values,default=None), last_ms=max(values,default=None),
                         sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        except Exception as exc:
            error = f'{type(exc).__name__}: {str(exc)[:250]}'
            write_archive(path, {})
            audit.update(new_records=0, exhausted=False)
        return job | audit | dict(error=error)

    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(work, job) for job in jobs]
        for future in as_completed(futures):
            results.append(future.result())
            if len(results)%100 == 0:
                print(json.dumps(dict(done=len(results), total=len(jobs),
                                      errors=sum(bool(r['error']) for r in results))), flush=True)
    report = dict(venue='gate', endpoint='https://api.gateio.ws/api/v4/futures/usdt/funding_rate',
                  source_fields='t in seconds times 1000; signed settled funding r, unmodified',
                  start_inclusive_ms=start, end_inclusive_ms=end,
                  files=len(results), errors=sum(bool(r['error']) for r in results),
                  records=sum(r['new_records'] for r in results),
                  added_timestamps=sum(r.get('added_timestamps',0) for r in results),
                  original_timestamps_absent=sum(r.get('original_timestamps_absent',0) for r in results),
                  excluded=excluded, results=sorted(results,key=lambda r:r['file']))
    (output/'gate_funding_coverage.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n')
    print(json.dumps({key:value for key,value in report.items() if key not in ('results','excluded')},indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', default='/tmp/fundingrate-all-backtest')
    parser.add_argument('--output-dir', default='/tmp/fundingrate-funding-corrected')
    parser.add_argument('--start', default='2026-09-18T00:00:00Z')
    parser.add_argument('--end', default='2026-12-17T20:00:00Z')
    parser.add_argument('--workers', type=int, default=12)
    parser.add_argument('--requests-per-second', type=float, default=8)
    parser.add_argument('--timeout', type=float, default=25)
    parser.add_argument('--retries', type=int, default=3)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--contracts', nargs='+')
    args = parser.parse_args()
    if min(args.workers,args.requests_per_second,args.timeout,args.retries) <= 0:
        parser.error('workers, rate, timeout and retries must be positive')
    run(args)


if __name__ == '__main__':
    main()
