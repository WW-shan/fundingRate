"""Tests for persisting scanner-time funding opportunity rankings."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from config import ConfigManager
from core.market_monitor import MarketMonitor
from database import DatabaseManager


class FundingOpportunityArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = DatabaseManager(str(Path(self.temp_dir.name) / "test.db"))
        self.db.init_database()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _row(self, apr_a, apr_b, symbol="BTC/USDT:USDT"):
        return {
            "symbol": symbol,
            "exchange_a": "binance",
            "exchange_b": "okx",
            "rate_a": apr_a / (8760 / 8),
            "rate_b": apr_b / (8760 / 8),
            "interval_a": 8 * 3_600_000,
            "interval_b": 8 * 3_600_000,
            "next_funding_time_a": 1_800_000_000_000,
            "next_funding_time_b": 1_800_008_000_000,
            "apr_a": apr_a,
            "apr_b": apr_b,
            "apr_spread": apr_b - apr_a,
            "interval_mismatch": False,
            "volume_a": 1_000_000,
            "volume_b": 1_000_000,
        }

    def test_archive_ranks_higher_apr_leg_as_short_and_keeps_current_bucket(self):
        rows = [self._row(1000, 3000), self._row(200, 900, "ETH/USDT:USDT")]
        saved = self.db.archive_funding_opportunities(1_800_001_234_567, rows, max_rows=2)
        self.assertEqual(saved, 2)
        with sqlite3.connect(self.db.db_path) as conn:
            conn.row_factory = sqlite3.Row
            records = conn.execute("SELECT * FROM funding_opportunity_snapshots ORDER BY rank").fetchall()
        self.assertEqual([r["symbol"] for r in records], ["BTC/USDT:USDT", "ETH/USDT:USDT"])
        self.assertEqual(records[0]["short_exchange"], "okx")
        self.assertEqual(records[0]["long_exchange"], "binance")
        self.assertAlmostEqual(float(records[0]["short_funding_rate"]), 3000 / 8760 * 8)
        self.assertAlmostEqual(float(records[0]["long_funding_rate"]), 1000 / 8760 * 8)

    def test_archive_spread_follows_long_short_orientation_in_either_input_order(self):
        rows = [self._row(10, 30), self._row(30, 10, "ETH/USDT:USDT")]
        self.db.archive_funding_opportunities(1_800_001_234_567, rows)
        records = self.db.execute_query(
            "SELECT * FROM funding_opportunity_snapshots ORDER BY rank"
        )
        for record in records:
            with self.subTest(symbol=record["symbol"]):
                self.assertAlmostEqual(record["apr_spread"], 20)
                self.assertAlmostEqual(
                    record["apr_spread"], record["short_apr"] - record["long_apr"]
                )
                self.assertAlmostEqual(
                    record["funding_rate_spread"],
                    record["short_funding_rate"] - record["long_funding_rate"],
                )
                self.assertIsNone(record["long_futures_price"])

    def test_monitor_to_archive_preserves_available_prices_on_the_oriented_legs(self):
        monitor = MarketMonitor(ConfigManager(self.db), self.db, None)
        data = {"BTC/USDT:USDT": {
            "binance": {"funding_rate": .003, "funding_interval": 3_600_000,
                        "futures_quote_volume": 2_000_000,
                        "futures_price": 101, "spot_price": 100},
            "okx": {"funding_rate": .001, "funding_interval": 3_600_000,
                    "futures_quote_volume": 1_000_000,
                    "futures_price": 99, "spot_price": 98},
        }}
        rows = monitor.build_cross_exchange_spreads(data)
        self.db.archive_funding_opportunities(1_800_001_234_567, rows)
        record = self.db.execute_query("SELECT * FROM funding_opportunity_snapshots")[0]
        self.assertEqual(record["short_exchange"], "binance")
        self.assertEqual(record["long_exchange"], "okx")
        self.assertEqual(record["short_futures_price"], 101)
        self.assertEqual(record["short_spot_price"], 100)
        self.assertEqual(record["long_futures_price"], 99)
        self.assertEqual(record["long_spot_price"], 98)

    def test_rescan_in_same_bucket_replaces_prior_snapshot(self):
        first = [self._row(1000, 3000)]
        second = [self._row(1000, 5000), self._row(200, 900, "ETH/USDT:USDT")]
        self.db.archive_funding_opportunities(1_800_001_234_567, first)
        self.db.archive_funding_opportunities(1_800_001_234_567 + 60_000, second)
        with sqlite3.connect(self.db.db_path) as conn:
            counts = conn.execute(
                "SELECT bucket, COUNT(*) FROM funding_opportunity_snapshots GROUP BY bucket"
            ).fetchall()
        self.assertEqual(counts, [(1_800_001_200_000, 2)])
        self.assertAlmostEqual(float(counts and self.db.execute_query(
            "SELECT short_funding_rate FROM funding_opportunity_snapshots WHERE rank=1"
        )[0]["short_funding_rate"]), 5000 / 8760 * 8)

    def test_retention_deletes_expired_opportunity_snapshots(self):
        self.db.archive_funding_opportunities(1_700_000_000_000, [self._row(1000, 3000)])
        self.db.cleanup_old_data()
        with sqlite3.connect(self.db.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) FROM funding_opportunity_snapshots").fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
