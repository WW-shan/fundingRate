"""Offline regressions for official turnover units and funding pagination."""
import argparse
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from scripts.research import backfill_replay_history as quote
from scripts.research import backfill_replay_binance_funding as funding


class OfficialHistoryTests(unittest.TestCase):
    def test_turnover_uses_native_quote_field_for_all_three_exchanges(self):
        day = 20 * quote.DAY_MS
        native = [day, '1', '2', '.5', '10', '100', '12345']
        payloads = {
            'binance': [[day, '1', '2', '.5', '10', '100', 0, '12345']],
            'bybit': {'result': {'list': [native]}},
            'bitget': {'data': [native]},
        }
        for exchange, payload in payloads.items():
            with self.subTest(exchange=exchange), patch.object(quote, 'public_get', return_value=payload):
                self.assertEqual(quote.official_rows(exchange, 'BTCUSDT', day, day, 1, 1), [(day, 12345.0)])

    def test_binance_quote_paginates_forward_at_actual_last_day(self):
        day = quote.DAY_MS
        first = [[i * day, '1', '1', '1', '1', '1', 0, '10'] for i in range(1000)]
        second = [[1000 * day, '1', '1', '1', '1', '1', 0, '20']]
        with patch.object(quote, 'public_get', side_effect=[first, second]) as request:
            rows = quote.official_rows('binance', 'BTCUSDT', 0, 1000 * day, 1, 1)
        self.assertEqual(len(rows), 1001)
        self.assertEqual(request.call_args_list[1].args[1]['startTime'], 1000 * day)

    def test_bybit_and_bitget_backward_cursor_respects_exclusive_end(self):
        day = quote.DAY_MS
        for exchange, limit in [('bybit', 1000), ('bitget', 200)]:
            first = [[i * day, '1', '1', '1', '1', '1', '10'] for i in range(1, limit + 1)]
            last = [[0, '1', '1', '1', '1', '1', '20']]
            wrap = (lambda rows: {'result': {'list': rows}}) if exchange == 'bybit' else (lambda rows: {'data': rows})
            with self.subTest(exchange=exchange), patch.object(quote, 'public_get', side_effect=[wrap(first), wrap(last)]) as request:
                rows = quote.official_rows(exchange, 'BTCUSDT', 0, limit * day, 1, 1)
                self.assertEqual(len(rows), limit + 1)
                params = request.call_args_list[1].args[1]
                self.assertEqual(params.get('endTime', params.get('end')), day if exchange == 'bitget' else day - 1)

    def test_missing_prefix_and_internal_gap_stay_unknown(self):
        day = quote.DAY_MS
        result = quote.coverage([[day, 100], [3 * day, 100]], 0, 3 * day)
        self.assertEqual(result['initial_history_unknown_days'], 1)
        self.assertEqual(result['missing_after_first_days'], 1)
        empty = quote.coverage([], 0, 3 * day)
        self.assertEqual(empty['initial_history_unknown_days'], 4)
        self.assertEqual(empty['missing_after_first_days'], 0)
        with self.assertRaises(ValueError):
            quote.coverage([[day, float('nan')]], 0, day)

    def test_hashed_provenance_skips_only_matching_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            args = argparse.Namespace(output_dir=Path(temp), refresh=False, verify_only=False, timeout=1, retries=1)
            task = ('binance', 'BTC/USDT:USDT', 'BTCUSDT')
            with patch.object(quote, 'official_rows', return_value=[(0, 100)]) as fetch:
                quote.collect(task, args, 0, 0)
                quote.collect(task, args, 0, 0)
                self.assertEqual(fetch.call_count, 1)
                quote.write_json(Path(temp) / 'binance' / 'BTC_USDT_USDT.json.gz', [[0, 999]])
                quote.collect(task, args, 0, 0)
                self.assertEqual(fetch.call_count, 2)

    def test_funding_cursor_advances_actual_timestamp_plus_one(self):
        # A 1h sequence with jitter defeats fixed eight-hour pagination.
        first = [{'fundingTime': i * 3_600_000 + (i % 2), 'fundingRate': '.001'} for i in range(100)]
        last = [{'fundingTime': 100 * 3_600_000 + 7, 'fundingRate': '-.001'}]
        args = argparse.Namespace()
        with patch.object(funding, 'get_bytes', side_effect=[json.dumps(first).encode(), json.dumps(last).encode()]) as fetch:
            rows, pages = funding.api_rows('ONEUSDT', 0, 101 * 3_600_000, args)
        self.assertEqual(len(rows), 101)
        self.assertEqual(pages, 2)
        params = parse_qs(urlparse(fetch.call_args_list[1].args[0]).query)
        self.assertEqual(int(params['startTime'][0]), first[-1]['fundingTime'] + 1)
        self.assertEqual(int(params['limit'][0]), funding.API_PAGE_SIZE)


if __name__ == '__main__':
    unittest.main()
