"""Synthetic, offline tests for the all-market historical replay loader."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from scripts.research.funding_replay_data import (
    HOUR_MS, DAY_MS, deduplicate_funding, funding_schedule_timestamps,
    infer_funding_interval_hours, load_market,
)


class FundingReplayDataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.day = 20 * DAY_MS

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, kind, exchange, symbol, rows):
        path = self.base / kind / exchange / (symbol.replace('/', '_').replace(':', '_') + '.json.gz')
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, 'wt', encoding='utf-8') as f:
            json.dump(rows, f)

    def test_exact_settlement_visibility_unknown_first_interval_and_staleness(self):
        symbol = 'BTC/USDT:USDT'
        d = self.day
        self.write('funding', 'binance', symbol, [[d - HOUR_MS, .001], [d, .002], [d + 3 * HOUR_MS, -.003]])
        self.write('volume', 'binance', symbol, [[d - DAY_MS, 500000]])
        market = load_market(self.base, d - HOUR_MS, d + 2 * HOUR_MS)
        a = market['apr'][:, 0, 0]
        self.assertTrue(np.isnan(a[0]))
        self.assertAlmostEqual(a[1], .002 * 8760)
        self.assertAlmostEqual(a[2], .002 * 8760)
        self.assertTrue(np.isnan(a[3]))  # 2h old at 1h interval.
        self.assertTrue(market['eligible'][1, 0, 0])
        self.assertFalse(market['eligible'][3, 0, 0])
        # Events outside the replay window remain available for exact cash flows.
        np.testing.assert_array_equal(market['funding'][(symbol, 'binance')][0], [d-HOUR_MS, d, d+3*HOUR_MS])

    def test_one_millisecond_future_event_is_not_visible_at_decision(self):
        d = self.day
        self.write('funding', 'binance', 'BTC/USDT:USDT', [[d - 2 * HOUR_MS, .001], [d - HOUR_MS, .002], [d + 1, .09]])
        a = load_market(self.base, d, d + HOUR_MS)['apr'][:, 0, 0]
        self.assertAlmostEqual(a[0], .002 * 8760)
        self.assertAlmostEqual(a[1], .09 * 8760)

    def test_future_duplicate_does_not_erase_a_rate_already_visible_at_decision(self):
        d = self.day
        symbol = 'BTC/USDT:USDT'
        prefix = [[d - 2*HOUR_MS, .001], [d-HOUR_MS, .002], [d, .003]]
        self.write('funding', 'binance', symbol, prefix)
        before = load_market(self.base, d, d+HOUR_MS)['apr'][:, 0, 0]
        self.write('funding', 'binance', symbol, prefix + [[d+1, .04]])
        after = load_market(self.base, d, d+HOUR_MS)['apr'][:, 0, 0]
        self.assertAlmostEqual(before[0], after[0])
        self.assertAlmostEqual(after[0], .003*8760)
        self.assertAlmostEqual(after[1], .04*8760)

    def test_previous_complete_utc_day_only_and_missing_day_is_not_forward_filled(self):
        d = self.day
        symbol = 'BTC/USDT:USDT'
        # 24h settlement interval stays valid across the day rollover.
        self.write('funding', 'binance', symbol, [[d-DAY_MS, .001], [d, .002], [d+DAY_MS, .003]])
        self.write('volume', 'binance', symbol, [[d-DAY_MS, 499999], [d, 900000], [d+DAY_MS, 1e10]])
        market = load_market(self.base, d, d + 2 * DAY_MS)
        e = market['eligible'][:, 0, 0]
        self.assertFalse(e[0])
        self.assertTrue(e[24])
        self.assertTrue(e[48])
        # A missing immediately preceding day must not borrow an older volume.
        self.write('volume', 'binance', symbol, [[d-DAY_MS, 900000], [d+DAY_MS, 1e10]])
        e2 = load_market(self.base, d, d + DAY_MS)['eligible'][:, 0, 0]
        self.assertTrue(e2[0])
        self.assertFalse(e2[24])

    def test_only_exact_duplicate_timestamps_are_removed(self):
        h = HOUR_MS
        ts, rates = deduplicate_funding([[h+1000, .003], [0, .001], [h, .002],
                                         [h+1000, .004], [h+600001, .005]])
        np.testing.assert_array_equal(ts, [0, h, h+1000, h+600001])
        np.testing.assert_allclose(rates, [.001, .002, .004, .005])
        intervals = infer_funding_interval_hours(ts)
        self.assertTrue(np.isnan(intervals[0]))
        self.assertEqual(intervals[1], 1)
        self.assertTrue(np.isnan(intervals[2]))

    def test_nearby_regular_and_special_events_are_both_cashflows_but_one_schedule_period(self):
        h = HOUR_MS
        rows = [[0, .001], [8*h, .002], [8*h+1000, -.01], [16*h, .003]]
        ts, rates = deduplicate_funding(rows)
        np.testing.assert_array_equal(ts, [0, 8*h, 8*h+1000, 16*h])
        np.testing.assert_allclose(rates, [.001, .002, -.01, .003])
        schedule = funding_schedule_timestamps(ts)
        np.testing.assert_array_equal(schedule, [0, 8*h+1000, 16*h])
        np.testing.assert_allclose(infer_funding_interval_hours(schedule), [np.nan, 8, 8], equal_nan=True)

    def test_interval_rounding_is_half_up_and_out_of_range_is_invalid(self):
        h = HOUR_MS
        ts = np.array([0, int(.5*h), int(2*h), int(27*h)], dtype=np.int64)
        intervals = infer_funding_interval_hours(ts)
        np.testing.assert_allclose(intervals[1:3], [1, 2])
        self.assertTrue(np.isnan(intervals[0]))
        self.assertTrue(np.isnan(intervals[3]))

    def test_union_exchange_order_raw_candles_and_metadata(self):
        d = self.day
        a, z = 'AAA/USDT:USDT', 'ZZZ/USDT:USDT'
        self.write('funding', 'okx', z, [[d-HOUR_MS, .001], [d, .002]])
        self.write('volume', 'okx', z, [[d-DAY_MS, 500000]])
        self.write('ohlcv', 'gate', a, [[d, [1, 3, .2, 2, 7.125]]])
        market = load_market(self.base, d, d+HOUR_MS)
        self.assertEqual(market['exchanges'], ['binance', 'okx', 'bybit', 'gate', 'bitget'])
        self.assertEqual(market['symbols'], [a, z])
        self.assertEqual(market['apr'].shape, (2, 2, 5))
        self.assertEqual(market['eligible'].shape, (2, 2, 5))
        self.assertEqual(market['candles'][(a, 'gate')][d], [1, 3, .2, 2, 7.125])
        self.assertEqual(market['metadata']['funding_records_raw'], 2)
        self.assertEqual(market['metadata']['funding_records_clean'], 2)
        self.assertEqual(market['metadata']['files']['ohlcv']['gate'], 1)
        self.assertEqual(market['metadata']['symbols'], 2)

    def test_invalid_window_raises_and_empty_directory_has_well_formed_arrays(self):
        with self.assertRaises(ValueError):
            load_market(self.base, self.day, self.day-HOUR_MS)
        market = load_market(self.base, self.day, self.day+HOUR_MS)
        self.assertEqual(market['apr'].shape, (2, 0, 5))
        self.assertEqual(market['eligible'].dtype, np.dtype(bool))
        self.assertEqual(market['metadata']['funding_records_raw'], 0)

    def test_unmapped_cache_debris_is_reported_without_guessing_a_symbol(self):
        path = self.base / 'funding' / 'binance' / 'USDT_USDT.json.gz'
        path.parent.mkdir(parents=True)
        with gzip.open(path, 'wt') as f:
            json.dump([[self.day, .001]], f)
        market = load_market(self.base, self.day, self.day)
        self.assertEqual(market['symbols'], [])
        self.assertEqual(len(market['metadata']['skipped_files']), 1)
        self.assertEqual(market['metadata']['skipped_files'][0]['path'], str(path))


if __name__ == '__main__':
    unittest.main()
