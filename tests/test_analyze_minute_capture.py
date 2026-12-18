"""Time and fill semantics for the minute-level replay proxy."""
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scripts.research.analyze_minute_capture import (
    MIN, cashflow, exit_plan, load_pair, replay, schedule,
)


class MinuteCaptureTests(unittest.TestCase):
    def test_prior_prices_are_previous_completed_minute(self):
        target = 10 * MIN
        bars = {
            target - MIN: [target - MIN, 9, 10, 8, 9.5, 1],
            target: [target, 10, 11, 9, 10.5, 1],
            target + MIN: [target + MIN, 11, 12, 10, 11.5, 1],
        }
        signal = dict(target_ms=str(target), symbol='ABC/USDT', short='binance', long='okx')
        times = np.array([target + MIN])
        rates = np.array([0.01])
        with patch('scripts.research.analyze_minute_capture.read_cache', return_value=bars), \
             patch('scripts.research.analyze_minute_capture.funding',
                   side_effect=[(times, rates, set()), (times, rates, set())]):
            paired, prior, events, _ = load_pair(None, Path('/tmp'), signal)
        # Decision at minute m may use close(m-1), and execute at open(m).
        self.assertEqual(prior[0], (9.5, 9.5))
        self.assertEqual(prior[1], (10.5, 10.5))
        self.assertEqual(paired[0], (10.0, 10.0))
        # At target+1m, the fee cashflow uses close(target), not its own close.
        self.assertAlmostEqual(events[0][1], 0.01 * 10.5)

    def test_zero_volume_cannot_fill_or_supply_prior(self):
        target = 10 * MIN
        bars = {
            target: [target, 10, 11, 9, 10.5, 0],
            target + MIN: [target + MIN, 11, 12, 10, 11.5, 1],
        }
        signal = dict(target_ms=str(target), symbol='ABC/USDT', short='binance', long='okx')
        empty = (np.array([], dtype=np.int64), np.array([], dtype=float), set())
        with patch('scripts.research.analyze_minute_capture.read_cache', return_value=bars), \
             patch('scripts.research.analyze_minute_capture.funding', return_value=empty):
            paired, prior, _, _ = load_pair(None, Path('/tmp'), signal)
        self.assertNotIn(0, paired)
        self.assertNotIn(1, prior)

    def test_funding_boundary_and_fractional_batch_exposure(self):
        orders = (-2, 0)
        # Entry is strictly before a settlement. A settlement exactly at the
        # entry timestamp is excluded; after the first tranche only half is held.
        fees = [(-2 * MIN, 10), (-MIN, 10), (0, 10), (MIN, 10), (2 * MIN, 10)]
        self.assertEqual(cashflow(fees, orders, (2,)), 20)

    def test_schedules_are_integer_minutes_and_include_endpoints(self):
        self.assertEqual(schedule(5, 1), (-5,))
        self.assertEqual(schedule(5, 3), (-5, -3, -1))
        self.assertEqual(schedule(4, 4), (-4, -3, -2, -1))
        with self.assertRaises(ValueError):
            schedule(0, 1)

    def test_dynamic_exit_must_execute_after_its_confirmation_bar(self):
        # prior[1] is the close of minute 0, known at minute 1.
        prior = {1: (100., 101.), 2: (100., 99.)}
        self.assertEqual(exit_plan('recover', prior, 0., 1.), (1,))
        paired = {-1: (100., 100.), 0: (100., 105.), 1: (100., 100.5)}
        status, trade = replay((-1,), 'recover', paired, prior, [])
        self.assertEqual(status, 'ok')
        self.assertEqual(trade[1], 1)
        self.assertAlmostEqual(trade[4], 50.)

    def test_millisecond_settlement_weights_and_missing_exit(self):
        self.assertEqual(cashflow([(-MIN + 1, 8), (MIN - 1, -2), (MIN, 7)],
                                  (-2, -1), (1,)), 6)
        self.assertEqual(replay((-1,), '5', {-1: (1., 1.)}, {}, []), ('unclosed', None))

    def test_partial_entry_is_reported_and_cashflow_scales_by_actual_hold(self):
        # Requested tranches -2,-1,0; only the first and last minute are paired.
        paired = {-2: (100.0, 100.0), 0: (100.0, 100.0),
                  2: (100.0, 100.0)}
        status, trade = replay((-2, -1, 0), '1', paired, {}, [(MIN, 1.0)])
        self.assertEqual(status, 'ok')
        self.assertEqual(trade[2], 2 / 3)
        self.assertEqual(trade[1], 2)
        self.assertAlmostEqual(trade[3], 100.)


if __name__ == '__main__':
    unittest.main()
