"""Causal projection and disjoint-slot selection for frozen signals."""
import unittest

import numpy as np

from scripts.research.minute_signals import MIN, picks, projected_rate
from scripts.research.funding_replay_data import HOUR_MS


class MinuteSignalTests(unittest.TestCase):
    def test_projection_uses_only_settlements_at_or_before_decision(self):
        times = np.array([0, 8 * HOUR_MS, 16 * HOUR_MS, 24 * HOUR_MS])
        rates = np.array([1.0, 2.0, 3.0, 999.0])
        # As of 16:05, the 24h event is projected using the 16h settled rate;
        # the later observation must not be visible.
        self.assertEqual(projected_rate((times, rates), 16 * HOUR_MS + 5 * MIN,
                                        24 * HOUR_MS), 3.0)

    def test_projection_is_zero_off_projected_schedule(self):
        times = np.array([0, 8 * HOUR_MS, 16 * HOUR_MS])
        rates = np.array([1.0, 2.0, 3.0])
        self.assertEqual(projected_rate((times, rates), 16 * HOUR_MS + 5 * MIN,
                                        25 * HOUR_MS), 0.0)

    def test_selection_keeps_rank_order_and_never_reuses_venues(self):
        # candidates: spread, symbol index, short venue index, long venue index, meta
        candidates = [
            (2000, 0, 0, 1, None),
            (1800, 1, 1, 2, None),  # conflicts with top pair
            (1500, 2, 2, 3, None),  # disjoint, selected as slot two
            (1200, 3, 4, 0, None),  # third disjoint pair exceeds two slots
        ]
        self.assertEqual(list(picks(candidates)), [
            (2000, 0, 0, 1), (1500, 2, 2, 3),
        ])

    def test_selection_rejects_sub_threshold_candidates(self):
        self.assertEqual(list(picks([(9.99, 0, 0, 1, None)])), [])


if __name__ == '__main__':
    unittest.main()
