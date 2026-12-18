"""Synthetic tests for direction-aware top-pair persistence outcomes."""
from datetime import datetime
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from scripts.research import analyze_top_pair_persistence as persistence


def timestamp_ms(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)


def market_fixture(future_short_apr, future_eligible=True):
    start = timestamp_ms("2024-01-01T00:00:00Z")
    times = np.array([start, start + persistence.HOUR_MS], dtype=np.int64)
    apr = np.array([[[20.0, 0.0]], [[future_short_apr, 0.0]]])
    eligible = np.ones_like(apr, dtype=bool)
    eligible[1, 0, :] = future_eligible
    return {
        "times": times, "apr": apr, "eligible": eligible,
        "symbols": ["COIN/USDT:USDT"], "exchanges": ["shortVenue", "longVenue"],
    }


class PersistenceOutcomeTests(unittest.TestCase):
    def analyze_one(self, future_short_apr, future_eligible=True, future_rank=None):
        market = market_fixture(future_short_apr, future_eligible)
        candidate = (20.0, 0, 0, 1, 0)

        class FakeEngine:
            candidates = [[candidate], []]
            rank_lookup = [{}, future_rank or {}]

            def __init__(self, _market):
                pass

        windows = {"train": ("2024-01-01T00:00:00Z", "2024-01-01T00:00:00Z")}
        with (
            patch.object(persistence, "WINDOWS", windows),
            patch.object(persistence, "HORIZONS_H", (1,)),
            patch.object(persistence, "ENTRY_APR_RATIO", 10.0),
            patch.object(persistence, "load_market", return_value=market),
            patch.object(persistence, "ReplayEngine", FakeEngine),
        ):
            return persistence.analyze(Path("unused"))[0]

    def test_reversed_spread_is_not_retained_or_ranked_in_entry_direction(self):
        row = self.analyze_one(-30.0, future_rank={(0, 1, 0): 1})

        self.assertTrue(row["valid"])
        self.assertEqual(row["future_signed_spread_ratio"], -30.0)
        self.assertFalse(row["spread_still_positive"])
        self.assertFalse(row["retains_half_entry_spread"])
        self.assertFalse(row["same_pair_still_top1"])
        self.assertFalse(row["same_pair_still_top5"])

    def test_future_liquidity_ineligibility_does_not_censor_finite_apr_outcome(self):
        row = self.analyze_one(12.0, future_eligible=False)

        self.assertTrue(row["valid"])
        self.assertFalse(row["future_eligible"])
        self.assertTrue(row["spread_still_positive"])
        self.assertTrue(row["retains_half_entry_spread"])
        self.assertFalse(row["same_pair_still_top1"])


if __name__ == "__main__":
    unittest.main()
