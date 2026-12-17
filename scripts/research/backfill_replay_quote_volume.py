"""Archive official daily USDT turnover for OKX and Gate perpetuals.

Public GET only. Never derive turnover from close, base volume or contracts.
OKX history-candles: [ts,o,h,l,c,vol,volCcy,volCcyQuote,confirm], index 7.
Gate futures candlesticks: `sum` is quote-currency volume; `v` is contracts.
Missing/invalid official values remain absent, including delisted contracts.

Sources: https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks-history
https://github.com/gateio/gateapi-python/blob/master/gate_api/models/futures_candlestick.py
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import gzip
import json
import math
from pathlib import Path
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DAY_MS = 86_400_000
VENUES = ('okx', 'gate')


def safe_symbol(symbol):
    return re.sub(r'[^A-Za-z0-9]+', '_', symbol).strip('_')


def parse_quote_rows(venue, rows, start_ms, end_ms):
    """Return only closed, aligned daily bars with genuine quote turnover."""
    values, rejected, conflicts = {}, Counter(), set()
    for row in rows:
        try:
            if venue == 'okx':
                if len(row) < 9:
                    raise ValueError('missing_quote_field')
                if str(row[8]) != '1':
                    rejected['unconfirmed'] += 1
                    continue
                stamp, raw = float(row[0]), row[7]
            elif venue == 'gate':
                stamp, raw = float(row['t']) * 1000, row['sum']
            else:
                raise ValueError('unsupported_venue')
            if not math.isfinite(stamp) or stamp != int(stamp) or int(stamp) % DAY_MS:
                raise ValueError('unaligned_day')
            stamp = int(stamp)
            if not start_ms <= stamp < end_ms:
                continue
            quote = float(raw)
            if not math.isfinite(quote) or quote < 0:
                raise ValueError('invalid_quote')
            if stamp in values and values[stamp] != quote:
                conflicts.add(stamp)
                rejected['conflicting_duplicate'] += 1
            else:
                values[stamp] = quote
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            rejected[str(exc) if str(exc) in ('unaligned_day', 'invalid_quote', 'missing_quote_field')
                     else 'invalid_or_missing_official_quote'] += 1
    for stamp in conflicts:
        values.pop(stamp, None)
    return values, dict(rejected)


class PublicClient:
    def __init__(self, requests_per_second=8, timeout=25, retries=3):
        self.spacing = 1 / requests_per_second
        self.timeout, self.retries = timeout, retries
        self.locks = {venue: threading.Lock() for venue in VENUES}
        self.next = {venue: 0. for venue in VENUES}

    def get(self, venue, url, params):
        url += '?' + urllib.parse.urlencode(params)
        for attempt in range(self.retries):
            with self.locks[venue]:
                now = time.monotonic()
                wait = max(0., self.next[venue] - now)
                self.next[venue] = max(now, self.next[venue]) + self.spacing
            if wait:
                time.sleep(wait)
            try:
                request = urllib.request.Request(url, headers={
                    'User-Agent': 'fundingrate-research/1.0', 'Accept': 'application/json'})
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    result = json.load(response)
                if venue == 'okx' and (not isinstance(result, dict) or str(result.get('code')) != '0'):
                    raise ValueError(f'OKX API error: {str(result)[:180]}')
                if venue == 'gate' and not isinstance(result, list):
                    raise ValueError(f'Gate API error: {str(result)[:180]}')
                return result
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                if attempt + 1 == self.retries:
                    raise
                time.sleep(min(2 ** attempt, 4))


def fetch_quote_volume(client, venue, contract_id, start_ms, end_ms):
    """Fetch raw official turnover; no CCXT volume conversion is involved."""
    rows = []
    if venue == 'okx':
        cursor = end_ms
        for _ in range(math.ceil((end_ms-start_ms) / DAY_MS / 100) + 3):
            batch = client.get(venue, 'https://www.okx.com/api/v5/market/history-candles',
                               dict(instId=contract_id, bar='1Dutc', limit=100, after=cursor))['data']
            if not batch:
                break
            rows.extend(batch)
            oldest = min(int(row[0]) for row in batch)
            if oldest <= start_ms or len(batch) < 100:
                break
            if oldest >= cursor:
                raise ValueError('OKX pagination did not advance')
            cursor = oldest
        else:
            raise ValueError('OKX pagination limit exceeded')
    elif venue == 'gate':
        for start in range(start_ms, end_ms, 1000 * DAY_MS):
            end = min(end_ms, start + 1000 * DAY_MS)
            rows.extend(client.get(venue, 'https://api.gateio.ws/api/v4/futures/usdt/candlesticks',
                                   dict(contract=contract_id, interval='1d',
                                        **{'from': start // 1000, 'to': end // 1000-1})))
    else:
        raise ValueError('unsupported venue')
    return parse_quote_rows(venue, rows, start_ms, end_ms)


def read_archive(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def write_archive(path, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(sorted(values.items()), separators=(',', ':'), allow_nan=False).encode()
    temporary = path.with_suffix(path.suffix+'.tmp')
    temporary.write_bytes(gzip.compress(payload, mtime=0))
    temporary.replace(path)


def inventory(source, venues, start_ms, end_ms):
    markets = json.loads((source / 'markets.json').read_text())
    jobs, skipped = [], []
    for venue in venues:
        recognized = {}
        for market in markets[venue]:
            recognized.setdefault(safe_symbol(market['symbol'])+'.json.gz', []).append(market)
        funding = {path.name for path in (source/'funding'/venue).glob('*.json.gz')}
        for path in sorted((source/'volume'/venue).glob('*.json.gz')):
            if path.name not in funding:
                skipped.append(dict(venue=venue, file=path.name, reason='no_funding_archive'))
                continue
            choices = recognized.get(path.name, [])
            if len(choices) != 1 or not choices[0]['symbol'].endswith('/USDT:USDT'):
                skipped.append(dict(venue=venue, file=path.name, reason='unmapped_or_ambiguous_contract'))
                continue
            raw = read_archive(path)
            days = sorted({int(row[0]) for row in raw
                           if len(row) >= 2 and start_ms <= int(row[0]) < end_ms
                           and int(row[0]) % DAY_MS == 0})
            jobs.append(dict(venue=venue, file=path.name, symbol=choices[0]['symbol'],
                             contract_id=choices[0]['id'], expected_days=days))
    return jobs, skipped


def run(args):
    start_ms = int(datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc).timestamp()*1000)
    end_ms = int(datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc).timestamp()*1000)
    if start_ms % DAY_MS or end_ms % DAY_MS or end_ms <= start_ms:
        raise ValueError('require increasing UTC day boundaries; --end is exclusive')
    today = int(datetime.now(timezone.utc).timestamp()*1000) // DAY_MS * DAY_MS
    if end_ms > today:
        raise ValueError('end must not include an unfinished UTC day')
    source, output = Path(args.data_dir), Path(args.output_dir)
    if output.resolve() == (source/'volume').resolve():
        raise ValueError('output must be separate from original volume cache')
    output.mkdir(parents=True, exist_ok=True)
    jobs, skipped = inventory(source, args.venues, start_ms, end_ms)
    if args.limit is not None:
        jobs = jobs[:args.limit]
    client = PublicClient(args.requests_per_second, args.timeout, args.retries)
    reports = []

    def work(job):
        path = output/job['venue']/job['file']
        error, rejected = '', {}
        try:
            if args.verify_only:
                values = dict(read_archive(path))
            else:
                values, rejected = fetch_quote_volume(client, job['venue'], job['contract_id'], start_ms, end_ms)
                write_archive(path, values)
            checked = dict(read_archive(path))
            if any(not isinstance(ts, int) or ts % DAY_MS or not start_ms <= ts < end_ms
                   or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
                   for ts, value in checked.items()):
                raise ValueError('archive failed day/quote-value validation')
            if checked != values:
                raise ValueError('archive roundtrip mismatch')
        except Exception as exc:
            error = f'{type(exc).__name__}: {str(exc)[:220]}'
            values = {}
            if not args.verify_only:
                write_archive(path, values)
        missing = sorted(set(job['expected_days'])-set(values))
        return {key: value for key, value in job.items() if key != 'expected_days'} | dict(
            expected_archive_days=len(job['expected_days']), quote_days=len(values),
            missing_archive_days=len(missing), missing_days_ms=missing,
            full_requested_days=(end_ms-start_ms)//DAY_MS, error=error, rejected=rejected)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(work, job) for job in jobs]
        for future in as_completed(futures):
            reports.append(future.result())
            if len(reports) % 100 == 0:
                print(json.dumps(dict(done=len(reports), total=len(jobs),
                                      errors=sum(bool(r['error']) for r in reports))), flush=True)
    report = dict(start_ms=start_ms, end_exclusive_ms=end_ms, venues=args.venues,
                  quote_units='USDT; USD proxy assumes 1 USDT = 1 USD; no close*volume',
                  source_fields={'okx': 'history-candles bar=1Dutc index7 volCcyQuote, confirm=1',
                                 'gate': 'futures/usdt/candlesticks interval=1d sum'},
                  files=len(reports), errors=sum(bool(r['error']) for r in reports),
                  quote_days=sum(r['quote_days'] for r in reports),
                  missing_archive_days=sum(r['missing_archive_days'] for r in reports),
                  skipped=skipped, results=sorted(reports,key=lambda r:(r['venue'],r['file'])))
    name = 'quote_volume_'+'_'.join(args.venues)+'_coverage.json'
    (output/name).write_text(json.dumps(report, indent=2, allow_nan=False)+'\n')
    print(json.dumps({key:value for key,value in report.items() if key not in ('results','skipped')},indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', default='/tmp/fundingrate-all-backtest')
    parser.add_argument('--output-dir', default='/tmp/fundingrate-quotevolume-corrected')
    parser.add_argument('--venues', nargs='+', choices=VENUES, default=list(VENUES))
    parser.add_argument('--start', default='2026-09-18')
    parser.add_argument('--end', default='2026-12-17', help='exclusive UTC day')
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--requests-per-second', type=float, default=8)
    parser.add_argument('--timeout', type=float, default=25)
    parser.add_argument('--retries', type=int, default=3)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    if min(args.workers,args.requests_per_second,args.timeout,args.retries) <= 0:
        parser.error('workers, rate, timeout and retries must be positive')
    run(args)


if __name__ == '__main__':
    main()
