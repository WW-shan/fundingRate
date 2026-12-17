#!/usr/bin/env python3
"""Assemble a checked replay archive without modifying any input directory.

The legacy archive defines the universe, never the corrected-file inventory.
Every venue must supply native corrected daily USDT turnover; Binance, OKX
and Gate must also supply corrected settled funding. There is no fallback to
legacy turnover or to legacy funding for these three venues. Audited legacy
Bybit/Bitget funding and hourly OHLCV are copied byte for byte. An incomplete
or inconsistent input aborts the temporary staging directory atomically.

This is an offline data operation: no keys, accounts or network requests.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile

DAY_MS = 86_400_000
VENUES = ('binance', 'okx', 'bybit', 'gate', 'bitget')
CORRECTED_FUNDING = {'binance', 'okx', 'gate'}
EXCLUDED_FILE = 'USDT_USDT.json.gz'
QUOTE_SOURCES = {
    'binance': ('https://fapi.binance.com/fapi/v1/klines', 'row[7] quote asset volume'),
    'bybit': ('https://api.bybit.com/v5/market/kline', 'row[6] turnover, linear USDT'),
    'bitget': ('https://api.bitget.com/api/v2/mix/market/history-candles', 'row[6] quote currency volume'),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def iso(value):
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')


def stamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read_json(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.name.endswith('.gz') else raw), raw


def archive_files(directory):
    require(directory.is_dir(), f'missing input directory: {directory}')
    paths = {path.name: path for path in directory.iterdir()
             if path.is_file() and (path.name.endswith('.json.gz') or path.name.endswith('.json'))}
    require(all(name.endswith('.json.gz') for name in paths),
            f'unsupported or duplicate plain JSON data files: {directory}')
    return paths


def validate_rows(rows, kind, path, start_ms, quote_end_ms, funding_end_ms):
    require(isinstance(rows, list), f'archive is not a row list: {path}')
    previous = None
    for row in rows:
        require(isinstance(row, list) and len(row) == 2, f'invalid row shape: {path}')
        timestamp, value = row
        require(type(timestamp) is int and (previous is None or timestamp > previous),
                f'timestamps must be integer, sorted and unique: {path}')
        previous = timestamp
        if kind == 'ohlcv':
            require(timestamp % 3_600_000 == 0, f'non-hourly OHLCV timestamp: {path}')
            require(isinstance(value, list) and len(value) == 5, f'invalid OHLCV shape: {path}')
            require(all(type(number) in (int, float) and math.isfinite(number) for number in value),
                    f'nonfinite OHLCV: {path}')
            opening, high, low, close, volume = value
            require(min(opening, high, low, close) > 0 and volume >= 0
                    and low <= min(opening, close) <= max(opening, close) <= high,
                    f'invalid OHLCV prices or volume: {path}')
        else:
            require(type(value) in (int, float) and math.isfinite(value), f'nonfinite value: {path}')
            if kind == 'volume':
                require(timestamp % DAY_MS == 0 and start_ms <= timestamp < quote_end_ms and value >= 0,
                        f'invalid UTC day, window or quote turnover: {path}')
            else:
                require(start_ms <= timestamp <= funding_end_ms, f'funding outside fixed window: {path}')
    result = {'rows': len(rows), 'first_ms': rows[0][0] if rows else None,
              'last_ms': rows[-1][0] if rows else None}
    if kind == 'volume':
        days = (quote_end_ms - start_ms) // DAY_MS
        result['initial_unknown_days'] = (rows[0][0] - start_ms) // DAY_MS if rows else days
        result['missing_after_first_days'] = days - len(rows) - result['initial_unknown_days']
    return result


def expected_universe(source, metadata):
    universe, excluded = {}, []
    for venue in VENUES:
        mapping = {}
        require(isinstance(metadata.get(venue), list), f'missing market metadata: {venue}')
        for market in metadata[venue]:
            symbol = market.get('symbol', '')
            for stem in {re.sub(r'[^A-Za-z0-9]+', '_', symbol).strip('_'),
                         symbol.replace('/', '_').replace(':', '_')}:
                mapping.setdefault(stem + '.json.gz', []).append(market)
        funding = archive_files(source / 'funding' / venue)
        volume = archive_files(source / 'volume' / venue)
        for kind, files in [('funding', funding), ('volume', volume)]:
            if EXCLUDED_FILE in files:
                excluded.append({'kind': kind, 'venue': venue, 'file': EXCLUDED_FILE,
                                 'reason': 'explicit malformed or unmapped USDT/USDT contract'})
                del files[EXCLUDED_FILE]
        require(funding.keys() == volume.keys(), f'legacy funding/volume universe mismatch: {venue}')
        require(bool(funding), f'empty expected universe: {venue}')
        universe[venue] = {}
        for name in sorted(funding):
            matches = mapping.get(name, [])
            require(len(matches) == 1, f'unknown or ambiguous market mapping: {venue}/{name}')
            market = matches[0]
            require(re.fullmatch(r'[A-Za-z0-9_.-]+/USDT:USDT', market.get('symbol', ''))
                    and market.get('id'), f'unsupported market mapping: {venue}/{name}')
            universe[venue][name] = market
    return universe, excluded


def exact_files(directory, expected):
    files = archive_files(directory)
    missing = sorted(set(expected) - files.keys())
    extra = sorted(files.keys() - set(expected))
    require(not missing and not extra,
            f'corrected inventory mismatch: {directory}; missing={missing[:8]}, unexpected={extra[:8]}')
    return files


def check_summary(report, expected, label):
    require(isinstance(report, dict), f'invalid provenance report: {label}')
    for field, value in expected.items():
        require(report.get(field) == value, f'provenance mismatch {label}: {field}')


def assemble(source, quote_source, funding_source, output, start_ms, quote_end_ms, funding_end_ms,
             expected_markets=None):
    source, quote_source, funding_source, output = [Path(p).resolve() for p in
                                                  (source, quote_source, funding_source, output)]
    inputs = (source, quote_source, funding_source)
    for i, left in enumerate((*inputs, output)):
        for right in (*inputs, output)[i + 1:]:
            require(left != right and left not in right.parents and right not in left.parents,
                    f'input/output directories overlap: {left}, {right}')
    require(not output.exists(), f'output already exists: {output}')
    require(start_ms % DAY_MS == quote_end_ms % DAY_MS == 0 and quote_end_ms > start_ms
            and funding_end_ms >= quote_end_ms - DAY_MS, 'invalid replay boundaries')
    metadata, metadata_raw = read_json(source / 'markets.json')
    universe, excluded = expected_universe(source, metadata)
    market_count = sum(map(len, universe.values()))
    require(expected_markets is None or market_count == expected_markets,
            f'expected {expected_markets} markets, found {market_count}')
    for venue in VENUES:
        exact_files(quote_source / venue, universe[venue])
        if venue in CORRECTED_FUNDING:
            exact_files(funding_source / venue, universe[venue])

    # Keep the evidence bytes that were actually checked, so concurrent source
    # updates cannot substitute different provenance between audit and copy.
    reports = {}
    for kind, root, names in [
        ('volume', quote_source, ['binance_bybit_bitget_quote_volume.json',
                                  'quote_volume_okx_gate_coverage.json']),
        ('funding', funding_source, ['binance_funding_coverage.json', 'okx_funding_coverage.json',
                                    'gate_funding_coverage.json']),
    ]:
        for name in names:
            reports[kind, name] = read_json(root / name)
    q3 = reports['volume', 'binance_bybit_bitget_quote_volume.json'][0]
    q2 = reports['volume', 'quote_volume_okx_gate_coverage.json'][0]
    check_summary(q3, {'start_day': iso(start_ms), 'end_day': iso(quote_end_ms - DAY_MS),
                       'errors': [], 'requested_markets': sum(len(universe[v]) for v in QUOTE_SOURCES),
                       'verified_markets': sum(len(universe[v]) for v in QUOTE_SOURCES),
                       'closed_utc_days_only': True, 'quote_currency': 'USDT'}, 'three-venue quote volume')
    check_summary(q2, {'start_ms': start_ms, 'end_exclusive_ms': quote_end_ms, 'errors': 0,
                       'files': len(universe['okx']) + len(universe['gate'])}, 'OKX/Gate quote volume')
    quote_index = {}
    for entry in q2.get('results', []):
        key = entry.get('venue'), entry.get('file')
        require(key not in quote_index, f'duplicate quote report entry: {key}')
        quote_index[key] = entry
    require(quote_index.keys() == {(v, f) for v in ('okx', 'gate') for f in universe[v]},
            'OKX/Gate quote report inventory mismatch')
    bf = reports['funding', 'binance_funding_coverage.json'][0]
    of = reports['funding', 'okx_funding_coverage.json'][0]
    gf = reports['funding', 'gate_funding_coverage.json'][0]
    check_summary(bf, {'start_utc': iso(start_ms), 'end_utc': iso(funding_end_ms), 'errors': [],
                       'requested_markets': len(universe['binance']),
                       'successful_markets': len(universe['binance'])}, 'Binance funding')
    check_summary(of, {'start_ms': start_ms, 'end_ms': funding_end_ms, 'errors': 0,
                       'instruments': len(universe['okx']), 'field': 'realizedRate'}, 'OKX funding')
    check_summary(gf, {'start_inclusive_ms': start_ms, 'end_inclusive_ms': funding_end_ms,
                       'errors': 0, 'files': len(universe['gate'])}, 'Gate funding')
    gate_index = {}
    for entry in gf.get('results', []):
        require(entry.get('file') not in gate_index, 'duplicate Gate funding report entry')
        gate_index[entry.get('file')] = entry
    require(gate_index.keys() == universe['gate'].keys(), 'Gate funding report inventory mismatch')

    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=output.name + '.staging-', dir=output.parent))
    manifest, evidence, totals = [], [], {kind: {} for kind in ('volume', 'funding', 'ohlcv')}

    def save(relative, raw):
        destination = stage / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        require(digest(destination.read_bytes()) == digest(raw), f'copy hash mismatch: {destination}')

    def save_provenance(relative, raw):
        save(relative, raw)
        return {'path': str(relative), 'sha256': digest(raw)}

    try:
        save(Path('markets.json'), metadata_raw)
        for (kind, name), (_, raw) in reports.items():
            evidence.append(save_provenance(Path('_provenance/reports') / kind / name, raw))
        for kind in ('volume', 'funding', 'ohlcv'):
            for venue in VENUES:
                if kind == 'ohlcv':
                    files = archive_files(source / kind / venue)
                    if EXCLUDED_FILE in files:
                        excluded.append({'kind': kind, 'venue': venue, 'file': EXCLUDED_FILE,
                                         'reason': 'explicit malformed or unmapped USDT/USDT contract'})
                        del files[EXCLUDED_FILE]
                    require(not files.keys() - universe[venue].keys(),
                            f'OHLCV outside expected universe: {venue}')
                    root, source_kind = source / kind, 'original_audited_ohlcv'
                else:
                    files = universe[venue]
                    if kind == 'volume':
                        root, source_kind = quote_source, 'corrected_native_quote_turnover'
                    elif venue in CORRECTED_FUNDING:
                        root, source_kind = funding_source, 'corrected_settled_funding'
                    else:
                        root, source_kind = source / kind, 'original_audited_settled_funding'
                total = {'files': 0, 'rows': 0, 'empty_files': 0, 'first_ms': None, 'last_ms': None}
                if kind == 'volume':
                    total.update(initial_unknown_days=0, missing_after_first_days=0)
                for name in sorted(files):
                    path = root / venue / name
                    market = universe[venue][name]
                    rows, raw = read_json(path)
                    stats = validate_rows(rows, kind, path, start_ms, quote_end_ms, funding_end_ms)
                    proof = {}
                    if kind == 'volume' and venue in QUOTE_SOURCES or kind == 'funding' and venue in ('binance', 'okx'):
                        state, state_raw = read_json(root / '_provenance' / venue / name.removesuffix('.gz'))
                        check_summary(state, {'exchange': venue, 'symbol': market['symbol'],
                                              'sha256': digest(raw), 'start_ms': start_ms,
                                              'end_ms': quote_end_ms - DAY_MS if kind == 'volume' else funding_end_ms},
                                      f'{kind}/{venue}/{name}')
                        if kind == 'volume':
                            endpoint, field = QUOTE_SOURCES[venue]
                            check_summary(state, {'query_exhausted': True, 'closed_utc_days_only': True,
                                                  'quote_currency': 'USDT', 'endpoint': endpoint, 'field': field}, str(path))
                        elif venue == 'okx':
                            check_summary(state, {'query_exhausted': True, 'field': 'realizedRate',
                                                  'cursor_rule': 'exclusive_after_backward_v1'}, str(path))
                        else:
                            check_summary(state, {'cursor': 'actual max fundingTime + 1 millisecond'}, str(path))
                            check_summary(state.get('coverage'), {'records': len(rows), 'status': 'fetched'}, str(path))
                        proof = save_provenance(Path('_provenance') / kind / venue / name.removesuffix('.gz'), state_raw)
                    elif kind == 'volume':
                        check_summary(quote_index[venue, name], {'symbol': market['symbol'],
                                      'quote_days': len(rows), 'error': '', 'missing_archive_days': 0}, str(path))
                        proof = {'path': '_provenance/reports/volume/quote_volume_okx_gate_coverage.json',
                                 'sha256': digest(reports['volume', 'quote_volume_okx_gate_coverage.json'][1])}
                    elif kind == 'funding' and venue == 'gate':
                        check_summary(gate_index[name], {'symbol': market['symbol'], 'sha256': digest(raw),
                                      'new_records': len(rows), 'error': '', 'exhausted': True,
                                      'conflicting_timestamps': 0, 'original_timestamps_absent': 0,
                                      'changed_rates': 0}, str(path))
                        proof = {'path': '_provenance/reports/funding/gate_funding_coverage.json',
                                 'sha256': digest(reports['funding', 'gate_funding_coverage.json'][1])}
                    relative = Path(kind) / venue / name
                    save(relative, raw)
                    manifest.append({'kind': kind, 'venue': venue, 'symbol': market['symbol'],
                                     'path': str(relative), 'source_kind': source_kind,
                                     'source_path': str(path), 'sha256': digest(raw), **stats,
                                     'provenance_path': proof.get('path', ''),
                                     'provenance_sha256': proof.get('sha256', '')})
                    total['files'] += 1
                    total['rows'] += stats['rows']
                    total['empty_files'] += not rows
                    if rows:
                        total['first_ms'] = min(total['first_ms'], rows[0][0]) if total['first_ms'] is not None else rows[0][0]
                        total['last_ms'] = max(total['last_ms'], rows[-1][0]) if total['last_ms'] is not None else rows[-1][0]
                    if kind == 'volume':
                        for key in ('initial_unknown_days', 'missing_after_first_days'):
                            total[key] += stats[key]
                totals[kind][venue] = total
        # A root report that claimed a larger download cannot authorize only
        # the subset present on disk, even if individual files look valid.
        require(sum(totals['volume'][v]['rows'] for v in QUOTE_SOURCES) == q3.get('rows'),
                'three-venue quote summary row mismatch')
        require(sum(totals['volume'][v]['rows'] for v in ('okx', 'gate')) == q2.get('quote_days'),
                'OKX/Gate quote summary row mismatch')
        for venue, report in [('binance', bf), ('okx', of), ('gate', gf)]:
            require(totals['funding'][venue]['rows'] == report.get('records'), f'{venue} funding summary row mismatch')
        for key in ('initial_unknown_days', 'missing_after_first_days'):
            report_key = 'initial_history_unknown_days' if key == 'initial_unknown_days' else key
            require(sum(totals['volume'][v][key] for v in QUOTE_SOURCES) == q3.get(report_key),
                    f'three-venue quote summary {key} mismatch')
        fields = ['kind', 'venue', 'symbol', 'path', 'source_kind', 'source_path', 'sha256',
                  'rows', 'first_ms', 'last_ms', 'initial_unknown_days', 'missing_after_first_days',
                  'provenance_path', 'provenance_sha256']
        with (stage / 'assembly_manifest.csv').open('w', encoding='utf-8', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(manifest)
        audit = {
            'created_at_utc': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
            'source': str(source), 'corrected_quote_source': str(quote_source),
            'corrected_funding_source': str(funding_source), 'output': str(output),
            'start_inclusive_ms': start_ms, 'quote_end_exclusive_ms': quote_end_ms,
            'funding_end_inclusive_ms': funding_end_ms, 'archived_markets': market_count,
            'metadata_markets': {venue: len(metadata[venue]) for venue in VENUES},
            'markets_sha256': digest(metadata_raw), 'totals': totals, 'excluded': excluded,
            'manifest_sha256': digest((stage / 'assembly_manifest.csv').read_bytes()),
            'source_evidence': evidence,
            'limitations': [
                'Current market metadata does not reconstruct delisted historical contracts.',
                'Query exhaustion proves traversal, not historical retention completeness; missing history stays unknown.',
                'Bybit and Bitget funding is the original audited archive; its shorter initial history stays unknown.',
                'Legacy hourly OHLCV coverage is partial and copied unchanged; it does not establish executable order depth.',
                'No historical order books, ADL queue positions, account margin or executable fills are present.',
                'Daily turnover is USDT quote turnover; no fiat parity conversion or close-times-volume approximation.',
            ],
        }
        (stage / 'assembly_audit.json').write_text(json.dumps(audit, indent=2, allow_nan=False) + '\n')
        require(not output.exists(), f'output appeared during assembly: {output}')
        stage.rename(output)
        return audit
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path, required=True)
    parser.add_argument('--quote-dir', type=Path, required=True)
    parser.add_argument('--funding-dir', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--quote-end-exclusive', required=True)
    parser.add_argument('--funding-end', required=True)
    parser.add_argument('--expected-markets', type=int, default=3788)
    args = parser.parse_args(argv)
    audit = assemble(args.source_dir, args.quote_dir, args.funding_dir, args.output_dir,
                     stamp(args.start), stamp(args.quote_end_exclusive), stamp(args.funding_end),
                     args.expected_markets)
    print(json.dumps({key: audit[key] for key in ('output', 'archived_markets', 'totals')}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
