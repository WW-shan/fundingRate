"""Causal mechanics for the carry rotation experiment."""
import unittest
from types import SimpleNamespace

from scripts.research.analyze_carry_rotation import (
    Position, Quote, choose, projected_count, rotation_horizons,
)
from scripts.research.funding_replay_data import HOUR_MS


class CarryRotationMechanicsTests(unittest.TestCase):
    def test_rotation_horizon_stays_within_incumbent_cap(self):
        self.assertEqual(rotation_horizons(age=1, max_hold=4), (3, 2))
        self.assertIsNone(rotation_horizons(age=3, max_hold=4))

    def test_projected_schedule_respects_entry_boundary(self):
        anchor = 0
        # A scheduled event at entry is excluded for a new position and
        # included for an already-held position.
        self.assertEqual(projected_count(anchor, 8, 8 * HOUR_MS, 16 * HOUR_MS, False), 0)
        self.assertEqual(projected_count(anchor, 8, 8 * HOUR_MS, 16 * HOUR_MS, True), 1)

    def test_pair_selection_reserves_both_venues(self):
        incumbent = Position(Quote((0, 0, 1), 20, 1, 0, 100), 0)
        blocked = Quote((1, 1, 2), 30, 1, 0, 100)
        available = Quote((2, 2, 3), 25, 2, 0, 100)
        self.assertIs(choose([blocked, available], 'apr', [incumbent], False, set()), available)

    def test_top_cover_does_not_fall_back_after_uncovered_best(self):
        uncovered = Quote((1, 1, 2), 30, 1, 100, 100)
        covered = Quote((2, 2, 3), 25, 2, 0, 100)
        self.assertIsNone(choose([uncovered, covered], 'top_cover', [], False, set()))


if __name__ == '__main__':
    unittest.main()
