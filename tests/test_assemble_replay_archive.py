"""Small, network-free contract checks for strict archive assembly."""
import csv
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from scripts.research.assemble_replay_archive import (
    DAY_MS, VENUES, assemble, digest, expected_universe,
)


class ArchiveFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'legacy'
        self.quotes = self.root / 'quotes'
        self.funding = self.root / 'funding-fixed'
        self.output = self.root / 'assembled'
        self.start = 20 * DAY_MS
        self.quote_end = self.start + 2 * DAY_MS
        self.funding_end = self.quote_end + 2 * DAY_MS
        self.markets = {venue: [] for venue in VENUES}
        self.symbols = {}
        self.quote_rows = [[self.start, 1000.0], [self.start + DAY_MS, 1100.0]]
        self.funding_rows = [[self.start + 1, 0.001], [self.start + DAY_MS + 1, -0.0002]]
        self.ohlcv_rows = [[self.start, [10.0, 12.0, 9.0, 11.0, 4.0]]]
        for venue in VENUES:
            symbol = f'{venue.upper()}/USDT:USDT'
            stem = f'{venue.upper()}_USDT_USDT.json.gz'
            market_id = f'{venue.upper()}USDT'
            self.symbols[venue] = (symbol, stem, market_id)
            self.markets[venue].append({'symbol': symbol, 'id': market_id})
            for kind, rows in [('funding', self.funding_rows), ('volume', self.quote_rows),
                               ('ohlcv', self.ohlcv_rows)]:
                directory = self.source / kind / venue
                directory.mkdir(parents=True, exist_ok=True)
                self._archive(directory / stem, rows)
            if venue in ('binance', 'gate', 'bitget'):
                for kind in ('funding', 'volume', 'ohlcv'):
                    self._archive(self.source / kind / venue / 'USDT_USDT.json.gz', [])
        self.source.mkdir(exist_ok=True)
        (self.source / 'markets.json').write_text(json.dumps(self.markets))
        for venue in VENUES:
            self._archive(self.quotes / venue / self.symbols[venue][1], self.quote_rows)
        for venue in ('binance', 'okx', 'gate'):
            self._archive(self.funding / venue / self.symbols[venue][1], self.funding_rows)
        for venue in ('bybit', 'bitget'):
            # These two venues deliberately have no corrected funding directory.
            pass
        self._write_quote_provenance()
        self._write_funding_provenance()

    @staticmethod
    def _archive(path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps(rows, separators=(',', ':')).encode(), mtime=0))

    def _write_json(self, root, name, value):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def _sidecar(self, root, kind, venue, exchange, symbol, filename, **extra):
        path = root / '_provenance' / venue / filename.removesuffix('.gz')
        archive = root / venue / filename
        state = {'exchange': exchange, 'symbol': symbol, 'market_id': self.symbols[venue][2],
                 'start_ms': self.start, 'end_ms': self.quote_end - DAY_MS if kind == 'volume' else self.funding_end,
                 'sha256': digest(archive.read_bytes()), **extra}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state))
        return state

    def _write_quote_provenance(self):
        rows = 0
        for venue in ('binance', 'bybit', 'bitget'):
            symbol, name, _ = self.symbols[venue]
            self._sidecar(self.quotes, 'volume', venue, venue, symbol, name,
                          endpoint={'binance': 'https://fapi.binance.com/fapi/v1/klines',
                                    'bybit': 'https://api.bybit.com/v5/market/kline',
                                    'bitget': 'https://api.bitget.com/api/v2/mix/market/history-candles'}[venue],
                          field={'binance': 'row[7] quote asset volume',
                                 'bybit': 'row[6] turnover, linear USDT',
                                 'bitget': 'row[6] quote currency volume'}[venue],
                          quote_currency='USDT', closed_utc_days_only=True, query_exhausted=True)
            rows += len(self.quote_rows)
        summary = {'start_day': self._iso(self.start), 'end_day': self._iso(self.quote_end - DAY_MS),
                   'errors': [], 'requested_markets': 3, 'verified_markets': 3, 'rows': rows,
                   'empty_history_markets': 0, 'initial_history_unknown_days': 0,
                   'missing_after_first_days': 0, 'closed_utc_days_only': True, 'quote_currency': 'USDT'}
        self._write_json(self.quotes, 'binance_bybit_bitget_quote_volume.json', summary)
        results = []
        for venue in ('okx', 'gate'):
            symbol, name, _ = self.symbols[venue]
            results.append({'venue': venue, 'file': name, 'symbol': symbol, 'expected_archive_days': 2,
                            'quote_days': 2, 'missing_archive_days': 0, 'error': ''})
        self._write_json(self.quotes, 'quote_volume_okx_gate_coverage.json',
                         {'start_ms': self.start, 'end_exclusive_ms': self.quote_end, 'files': 2,
                          'errors': 0, 'quote_days': 4, 'missing_archive_days': 0, 'results': results})

    def _write_funding_provenance(self):
        for venue in ('binance', 'okx'):
            symbol, name, _ = self.symbols[venue]
            if venue == 'binance':
                extra = {'endpoint': 'https://fapi.binance.com/fapi/v1/fundingRate',
                         'cursor': 'actual max fundingTime + 1 millisecond',
                         'coverage': {'records': 2, 'status': 'fetched'}}
            else:
                extra = {'endpoint': 'https://www.okx.com/api/v5/public/funding-rate-history',
                         'field': 'realizedRate', 'query_exhausted': True,
                         'cursor_rule': 'exclusive_after_backward_v1'}
            self._sidecar(self.funding, 'funding', venue, venue, symbol, name, **extra)
        binance = {'start_utc': self._iso(self.start), 'end_utc': self._iso(self.funding_end),
                   'errors': [], 'requested_markets': 1, 'successful_markets': 1, 'records': 2}
        okx = {'start_ms': self.start, 'end_ms': self.funding_end, 'errors': 0, 'instruments': 1,
               'field': 'realizedRate', 'records': 2}
        self._write_json(self.funding, 'binance_funding_coverage.json', binance)
        self._write_json(self.funding, 'okx_funding_coverage.json', okx)
        name = self.symbols['gate'][1]
        archive = self.funding / 'gate' / name
        entry = {'file': name, 'symbol': self.symbols['gate'][0], 'sha256': digest(archive.read_bytes()),
                 'new_records': 2, 'error': '', 'exhausted': True, 'conflicting_timestamps': 0,
                 'original_timestamps_absent': 0, 'changed_rates': 0}
        self._write_json(self.funding, 'gate_funding_coverage.json',
                         {'start_inclusive_ms': self.start, 'end_inclusive_ms': self.funding_end,
                          'errors': 0, 'files': 1, 'records': 2, 'results': [entry]})

    @staticmethod
    def _iso(value):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')

    def _assemble(self):
        return assemble(self.source, self.quotes, self.funding, self.output, self.start,
                        self.quote_end, self.funding_end, expected_markets=5)

    def test_complete_archive_preserves_bytes_and_explicitly_excludes_bad_contract(self):
        audit = self._assemble()
        self.assertEqual(audit['archived_markets'], 5)
        self.assertEqual(sum(item['files'] for group in audit['totals'].values()
                             for item in group.values()), 15)
        self.assertEqual(len(audit['excluded']), 9)
        for venue in ('bybit', 'bitget'):
            self.assertEqual((self.output / 'funding' / venue / self.symbols[venue][1]).read_bytes(),
                             (self.source / 'funding' / venue / self.symbols[venue][1]).read_bytes())
        with (self.output / 'assembly_manifest.csv').open(newline='') as source:
            manifest = list(csv.DictReader(source))
        self.assertEqual(len(manifest), 15)
        for row in manifest:
            archived = self.output / row['path']
            original = Path(row['source_path'])
            self.assertEqual(archived.read_bytes(), original.read_bytes())
        self.assertEqual(json.loads((self.output / 'markets.json').read_text()), self.markets)

    def test_missing_corrected_volume_fails_closed_even_when_legacy_file_exists(self):
        (self.quotes / 'binance' / self.symbols['binance'][1]).unlink()
        with self.assertRaisesRegex(ValueError, 'corrected inventory mismatch'):
            self._assemble()
        self.assertFalse(self.output.exists())

    def test_missing_corrected_funding_fails_closed_even_when_legacy_file_exists(self):
        (self.funding / 'okx' / self.symbols['okx'][1]).unlink()
        with self.assertRaisesRegex(ValueError, 'corrected inventory mismatch'):
            self._assemble()
        self.assertFalse(self.output.exists())

    def test_tampered_corrected_volume_is_rejected_by_sidecar_hash(self):
        path = self.quotes / 'bitget' / self.symbols['bitget'][1]
        self._archive(path, [[self.start, 9999.0], [self.start + DAY_MS, 9999.0]])
        with self.assertRaisesRegex(ValueError, 'sha256'):
            self._assemble()
        self.assertFalse(self.output.exists())

    def test_old_okx_cursor_provenance_is_rejected(self):
        state = self.funding / '_provenance' / 'okx' / self.symbols['okx'][1].removesuffix('.gz')
        report = json.loads(state.read_text())
        report['cursor_rule'] = 'exclusive_before_backward_v0'
        state.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, 'cursor_rule'):
            self._assemble()
        self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
