import json
import os
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bot.telegram_bot import TelegramBot
from config import ConfigManager
from core import LiquidationMonitor
from core.alert_manager import AlertManager
from database import DatabaseManager
from web.app import create_app


class FakeConfig:
    def __init__(self, values=None):
        self.values = values or {}

    def get_bool(self, category, key, default=False):
        return self.values.get(key, default)

    def get_int(self, category, key, default=0):
        return int(self.values.get(key, default))

    def get_float(self, category, key, default=0.0):
        return float(self.values.get(key, default))

    def get(self, category, key, default=None):
        return self.values.get(key, default)


class FakeDB:
    def execute_many(self, query, rows):
        return None

    def execute_query(self, query, params=()):
        return []


DETECTION_CONFIG = {
    "liquidation_enabled": True,
    "liquidation_window_seconds": 60,
    "liquidation_baseline_minutes": 30,
    "liquidation_warmup_minutes": 5,
    "liquidation_scan_interval": 10,
    "liquidation_min_alert_usd": 500_000,
    "liquidation_ratio_threshold": 3.0,
    "liquidation_critical_ratio": 6.0,
    "liquidation_critical_usd": 2_000_000,
    "liquidation_large_order_usd": 1_000_000,
    "liquidation_min_sources": 2,
    "liquidation_alert_sides": ["short", "long"],
}


class LiquidationParserTests(unittest.TestCase):
    def setUp(self):
        self.monitor = LiquidationMonitor(FakeConfig(), FakeDB())

    def events(self):
        return [event for events in self.monitor._events.values() for event in events]

    def test_all_exchange_payloads_normalize_to_usd_and_side(self):
        self.monitor._parse_binance(
            {
                "e": "forceOrder",
                "E": 1_000,
                "o": {"s": "BTCUSDT", "S": "SELL", "z": "2", "ap": "100"},
            }
        )
        self.monitor._parse_binance(
            {
                "e": "forceOrder",
                "E": 1_001,
                "o": {"s": "ETHUSDC", "S": "BUY", "z": "2", "ap": "100"},
            }
        )
        self.monitor._okx_instruments = {
            "BTC-USDT-SWAP": {"ctVal": "0.01", "ctType": "linear"}
        }
        self.monitor._parse_okx(
            {
                "data": [
                    {
                        "instId": "BTC-USDT-SWAP",
                        "details": [
                            {
                                "sz": "10",
                                "bkPx": "100",
                                "posSide": "short",
                                "ts": "1002",
                            }
                        ],
                    }
                ]
            }
        )
        self.monitor._parse_bybit(
            {
                "topic": "allLiquidation.BTCUSDT",
                "ts": 1_003,
                "data": [{"s": "BTCUSDT", "S": "Sell", "v": "2", "p": "100"}],
            }
        )
        self.monitor._parse_bitget(
            {
                "arg": {"topic": "liquidation"},
                "data": [
                    {
                        "symbol": "BTCUSDT",
                        "side": "buy",
                        "price": "100",
                        "amount": "250",
                        "ts": "1004",
                    }
                ],
            }
        )
        self.monitor._gate_multipliers = {"BTC_USDT": 0.0001}
        self.assertTrue(
            self.monitor._parse_gate_row(
                {
                    "contract": "BTC_USDT",
                    "size": "-2",
                    "order_size": "2",
                    "fill_price": "100000",
                    "time": 2,
                }
            )
        )

        rows = {(event["exchange"], event["side"]): event["usd"] for event in self.events()}
        self.assertEqual(rows[("binance", "long")], 200.0)
        self.assertEqual(rows[("okx", "short")], 10.0)
        self.assertEqual(rows[("bybit", "short")], 200.0)
        self.assertEqual(rows[("bitget", "long")], 250.0)
        self.assertEqual(rows[("gate", "short")], 20.0)
        self.assertNotIn(("binance", "short"), rows)

    def test_gate_uses_executed_order_size_for_usd_and_side(self):
        self.monitor._gate_multipliers = {"BTC_USDT": 0.01}
        self.assertTrue(
            self.monitor._parse_gate_row(
                {
                    "contract": "BTC_USDT",
                    "size": "-100",
                    "order_size": "25",
                    "fill_price": "100",
                    "time": 2,
                }
            )
        )
        self.assertTrue(
            self.monitor._parse_gate_row(
                {
                    "contract": "BTC_USDT",
                    "size": "100",
                    "order_size": "-10",
                    "fill_price": "100",
                    "time": 3,
                }
            )
        )
        self.assertFalse(
            self.monitor._parse_gate_row(
                {
                    "contract": "BTC_USDT",
                    "size": "100",
                    "fill_price": "100",
                    "time": 4,
                }
            )
        )

        rows = {(event["side"], event["usd"]) for event in self.events()}
        self.assertEqual(rows, {("short", 25.0), ("long", 10.0)})

    def test_expired_liquidation_price_samples_are_removed_for_idle_symbols(self):
        class Collector:
            market_data = {"BTC/USDT": {"binance": {"futures_price": 100}}}

        self.monitor.data_collector = Collector()
        old_timestamp = int(time.time() * 1000) - 10 * 60_000
        self.monitor._price_samples["OLD"].append((old_timestamp, 1.0))
        self.monitor._price_samples["BTC"].append((old_timestamp, 50_000.0))

        self.monitor._capture_market_prices(["BTC"])

        self.assertNotIn("OLD", self.monitor._price_samples)
        self.assertEqual(len(self.monitor._price_samples["BTC"]), 1)
        self.assertEqual(self.monitor._price_samples["BTC"][0][1], 100.0)

    def test_duplicate_event_fingerprint_is_ignored(self):
        monitor = LiquidationMonitor(FakeConfig(), FakeDB())
        monitor._record_event("bitget", "BTC", "short", 100, 80_000, 1_000)
        monitor._record_event("bitget", "BTC", "short", 100, 80_000, 1_000)
        events = [
            event for values in monitor._events.values() for event in values
        ]
        self.assertEqual(len(events), 1)

    def test_future_exchange_timestamps_are_clamped_to_now(self):
        monitor = LiquidationMonitor(FakeConfig(), FakeDB())
        before_ms = int(time.time() * 1000)

        monitor._record_event(
            "binance", "BTC", "short", 100, 80_000, before_ms + 3_600_000
        )

        after_ms = int(time.time() * 1000)
        event = next(iter(monitor._events["BTC"]))
        self.assertLessEqual(event["timestamp"], after_ms)
        self.assertGreaterEqual(event["timestamp"], before_ms)
        self.assertTrue(
            all(
                bucket <= after_ms // 60_000 * 60_000
                for bucket, *_ in monitor._minute_buckets
            )
        )

    def test_contract_multiplier_prefixes_are_normalized(self):
        self.assertEqual(LiquidationMonitor._base_symbol("1000SHIBUSDT"), "SHIB")
        self.assertEqual(LiquidationMonitor._base_symbol("10000SATSUSDT"), "SATS")
        self.assertEqual(LiquidationMonitor._base_symbol("1000000MOGUSDT"), "MOG")
        self.assertEqual(LiquidationMonitor._base_symbol("1INCHUSDT"), "1INCH")

    def test_malformed_rows_are_skipped(self):
        self.monitor._parse_binance({"e": "forceOrder", "o": "not-an-object"})
        self.monitor._parse_okx(
            {"data": [{"instId": 123, "details": [{"sz": "1", "bkPx": "1"}]}]}
        )
        self.monitor._parse_bybit({"topic": "allLiquidation.BTCUSDT", "data": ["bad"]})
        self.monitor._parse_bitget({"arg": {"topic": "liquidation"}, "data": ["bad"]})

        self.assertEqual(self.events(), [])

    def test_unknown_sides_are_skipped(self):
        self.monitor._parse_binance(
            {
                "e": "forceOrder",
                "E": 1_000,
                "o": {"s": "BTCUSDT", "S": "UNKNOWN", "z": "2", "ap": "100"},
            }
        )
        self.monitor._okx_instruments = {
            "BTC-USDT-SWAP": {"ctVal": "0.01", "ctType": "linear"}
        }
        self.monitor._parse_okx(
            {
                "data": [
                    {
                        "instId": "BTC-USDT-SWAP",
                        "details": [
                            {"sz": "10", "bkPx": "100", "posSide": "net", "ts": "1"}
                        ],
                    }
                ]
            }
        )
        self.monitor._parse_bybit(
            {
                "topic": "allLiquidation.BTCUSDT",
                "data": [{"s": "BTCUSDT", "S": "UNKNOWN", "v": "2", "p": "100"}],
            }
        )
        self.monitor._parse_bitget(
            {
                "arg": {"topic": "liquidation"},
                "data": [
                    {
                        "symbol": "BTCUSDT",
                        "side": "unknown",
                        "price": "100",
                        "amount": "250",
                        "ts": "1",
                    }
                ],
            }
        )
        self.assertEqual(self.events(), [])

    def test_subscription_failures_are_not_silenced(self):
        monitor = LiquidationMonitor(FakeConfig(), FakeDB())
        monitor._mark_connected("bybit", True)

        with self.assertRaises(RuntimeError):
            monitor._handle_raw_message(
                "bybit",
                json.dumps(
                    {
                        "success": False,
                        "ret_msg": "subscribe failed",
                        "op": "subscribe",
                    }
                ),
            )
        with self.assertRaises(RuntimeError):
            monitor._handle_raw_message(
                "binance",
                json.dumps({"id": 1, "error": {"code": -1, "msg": "failed"}}),
            )

    def test_binance_health_probe_is_not_satisfied_by_book_ticker(self):
        self.assertEqual(
            LiquidationMonitor.BINANCE_LIQUIDATION_STREAM,
            "!forceOrder@arr",
        )
        self.assertEqual(
            LiquidationMonitor.BINANCE_HEALTH_STREAM,
            "btcusdt@markPrice@1s",
        )
        self.assertNotIn("bookTicker", LiquidationMonitor.BINANCE_HEALTH_STREAM)
        self.assertEqual(
            LiquidationMonitor.WS_ENDPOINTS["binance"],
            "wss://fstream.binance.com/market/ws",
        )

    def test_subscription_ack_does_not_refresh_data_freshness(self):
        monitor = LiquidationMonitor(FakeConfig(), FakeDB())
        monitor._mark_connected("binance", True)

        monitor._handle_raw_message("binance", '{"result":null,"id":1}')
        self.assertIsNone(monitor._connections["binance"]["last_message"])

        monitor._handle_raw_message(
            "binance",
            '{"e":"markPriceUpdate","s":"BTCUSDT","p":"80000"}',
        )
        self.assertIsNotNone(monitor._connections["binance"]["last_message"])

    def test_websocket_proxy_candidates_prefer_direct_before_generic(self):
        monitor = LiquidationMonitor(FakeConfig(), FakeDB())
        with patch.dict(
            os.environ,
            {
                "BINANCE_PROXY": "http://binance-proxy:1080",
                "PROXY_URL": "http://generic-proxy:1080",
            },
        ):
            self.assertEqual(
                monitor._websocket_proxy_candidates("binance"),
                ["http://binance-proxy:1080", None, "http://generic-proxy:1080"],
            )
            self.assertEqual(
                monitor._websocket_proxy_candidates("gate"),
                ["http://generic-proxy:1080"],
            )

    def test_stale_connected_source_is_not_active(self):
        monitor = LiquidationMonitor(FakeConfig(), FakeDB())
        now = time.time()
        monitor._connections["binance"].update(
            connected=True, last_message=now - 121
        )
        monitor._connections["okx"].update(
            connected=True, last_message=now
        )

        status = monitor.get_status()

        self.assertEqual(status["active_exchanges"], ["okx"])
        self.assertFalse(status["connections"]["binance"]["active"])
        self.assertTrue(status["connections"]["okx"]["active"])

    def test_required_sources_respect_config_and_enabled_exchanges(self):
        monitor = LiquidationMonitor(
            FakeConfig(
                {
                    "liquidation_min_sources": 4,
                    "enabled_exchanges": ["binance", "okx"],
                }
            ),
            FakeDB(),
        )

        self.assertEqual(monitor.required_active_sources(), 2)
        status = monitor.get_status()
        self.assertEqual(status["enabled_exchanges"], ["binance", "okx"])
        self.assertEqual(status["required_active_sources"], 2)

    def test_gate_missing_multiplier_is_skipped(self):
        class Response:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return [
                    {"name": "BTC_USDT", "quanto_multiplier": "0"},
                    {"name": "ETH_USDT", "quanto_multiplier": "0.01"},
                ]

        with patch("core.liquidation_monitor.requests.get", return_value=Response()):
            self.monitor._load_gate_contracts()

        self.assertEqual(self.monitor._gate_multipliers, {"ETH_USDT": 0.01})

    def test_stop_disconnects_sources_and_rejects_late_events(self):
        for state in self.monitor._connections.values():
            state["connected"] = True
        self.monitor.running = True

        self.monitor.stop()
        self.monitor._mark_connected("binance", True)
        self.monitor._record_event("binance", "BTC", "short", 100, 80_000, 1_000)

        self.assertFalse(self.monitor.running)
        self.assertFalse(
            any(state["connected"] for state in self.monitor._connections.values())
        )
        self.assertEqual(self.events(), [])

    def test_missing_contract_metadata_is_skipped(self):
        self.monitor._parse_okx(
            {
                "data": [
                    {
                        "instId": "NEW-USDT-SWAP",
                        "details": [
                            {"sz": "10", "bkPx": "1", "posSide": "long", "ts": "1"}
                        ],
                    }
                ]
            }
        )
        self.assertFalse(self.monitor._parse_gate_row(
            {
                "contract": "NEW_USDT",
                "size": "1",
                "order_size": "1",
                "fill_price": "1",
                "time": 1,
            }
        ))
        self.assertEqual(self.events(), [])


class GateLiquidationPollingTests(unittest.TestCase):
    def test_gate_query_range_overlaps_and_is_capped_to_one_hour(self):
        self.assertEqual(LiquidationMonitor._gate_query_range(1_000, None), (998, 1_000))
        self.assertEqual(LiquidationMonitor._gate_query_range(1_000, 990), (988, 1_000))
        self.assertEqual(
            LiquidationMonitor._gate_query_range(10_000, 1_000),
            (6_400, 10_000),
        )

    def test_saturated_gate_query_is_retried_using_smaller_ranges(self):
        class Response:
            def __init__(self, rows):
                self.rows = rows

            def raise_for_status(self):
                pass

            def json(self):
                return self.rows

        class Session:
            def __init__(self):
                self.calls = []
                self.rows_by_range = {
                    (100, 103): [{"time": 100}] * 4,
                    (100, 101): [{"time": 100}] * 3,
                    (102, 103): [{"time": 102}] * 4,
                    (102, 102): [{"time": 102}],
                    (103, 103): [{"time": 103}] * 2,
                }

            def get(self, url, params, timeout):
                self.calls.append((url, params, timeout))
                return Response(
                    self.rows_by_range[(params["from"], params["to"])]
                )

        session = Session()
        rows = LiquidationMonitor._fetch_gate_liquidation_rows(
            session, 100, 103, limit=4
        )

        self.assertEqual(len(rows), 6)
        self.assertEqual(
            [(call[1]["from"], call[1]["to"]) for call in session.calls],
            [(100, 103), (100, 101), (102, 103), (102, 102), (103, 103)],
        )
        self.assertTrue(all(call[1]["limit"] == 4 for call in session.calls))
        self.assertTrue(all(call[2] == (5, 10) for call in session.calls))

    def test_single_second_at_limit_is_returned_with_no_requery(self):
        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return [{"time": 100}] * 4

        class Session:
            calls = 0

            def get(self, *args, **kwargs):
                self.calls += 1
                return Response()

        session = Session()
        rows = LiquidationMonitor._fetch_gate_liquidation_rows(
            session, 100, 100, limit=4
        )

        self.assertEqual(len(rows), 4)
        self.assertEqual(session.calls, 1)


class LiquidationDetectionTests(unittest.TestCase):
    def monitor(self):
        monitor = LiquidationMonitor(FakeConfig(DETECTION_CONFIG), FakeDB())
        monitor._started_at = time.time() - 600
        now = time.time()
        for name in monitor._connections:
            monitor._connections[name]["connected"] = True
            monitor._connections[name]["last_message"] = now
        return monitor

    def test_surge_uses_observed_minute_mean_and_emits_alert(self):
        monitor = self.monitor()
        monitor._started_at = time.time() - 600
        now_ms = int(time.time() * 1000)
        current_start = now_ms - 60_000
        minute_floor = current_start // 60_000 * 60_000
        for offset in range(1, 9):
            monitor._record_event(
                "binance",
                "ALT",
                "short",
                50_000,
                80_000,
                minute_floor - offset * 60_000 + 30_000,
            )
        monitor._record_event("binance", "ALT", "short", 300_000, 81_000, now_ms - 20_000)
        monitor._record_event("bybit", "ALT", "short", 200_000, 81_000, now_ms - 10_000)
        alerts = []
        monitor.register_alert_callback(alerts.extend)

        scan = monitor.scan_once()

        self.assertEqual(scan["ranking"][0]["ratio"], 10.0)
        self.assertEqual(scan["summary"]["short_usd"], 500_000.0)
        self.assertEqual(alerts[0]["level"], "emergency")
        self.assertEqual(alerts[0]["details"]["side"], "short")
        retained = [event for values in monitor._events.values() for event in values]
        self.assertLess(len(retained), 10)
        self.assertTrue(all(event["timestamp"] >= now_ms - 180_000 for event in retained))

    def test_missing_threshold_config_uses_500k_default(self):
        values = dict(DETECTION_CONFIG)
        values.pop("liquidation_min_alert_usd")
        monitor = LiquidationMonitor(FakeConfig(values), FakeDB())
        monitor._started_at = time.time() - 600
        now = time.time()
        for name in monitor._connections:
            monitor._connections[name]["connected"] = True
            monitor._connections[name]["last_message"] = now
        now_ms = int(now * 1000)
        monitor._record_event(
            "binance", "ALT", "short", 300_000, 81_000, now_ms - 20_000
        )
        monitor._record_event(
            "bybit", "ALT", "short", 200_000, 81_000, now_ms - 10_000
        )
        alerts = []
        monitor.register_alert_callback(alerts.extend)

        scan = monitor.scan_once()

        self.assertEqual(scan["alert_candidates"], 1)
        self.assertEqual(alerts[0]["details"]["current_usd"], 500_000)

    def test_symbol_specific_min_alert_thresholds_apply_to_60s_alerts(self):
        values = dict(DETECTION_CONFIG)
        values["liquidation_symbol_min_alert_usd"] = {
            "BTC": 2_000_000,
            "ETH": 2_000_000,
            "SOL": 1_000_000,
            "ALT": 100_000,
        }
        monitor = LiquidationMonitor(FakeConfig(values), FakeDB())
        monitor._started_at = time.time() - 600
        now = time.time()
        for name in monitor._connections:
            monitor._connections[name]["connected"] = True
            monitor._connections[name]["last_message"] = now
        now_ms = int(now * 1000)
        for symbol, total in (
            ("BTC", 1_900_000),
            ("ETH", 2_500_000),
            ("SOL", 900_000),
            ("ALT", 600_000),
        ):
            monitor._record_event(
                "binance", symbol, "short", total * 0.6, 81_000, now_ms - 20_000
            )
            monitor._record_event(
                "bybit", symbol, "short", total * 0.4, 81_000, now_ms - 10_000
            )
        alerts = []
        monitor.register_alert_callback(alerts.extend)

        scan = monitor.scan_once()

        self.assertEqual(scan["alert_candidates"], 2)
        self.assertEqual({alert["symbol"] for alert in alerts}, {"ETH", "ALT"})
        rows = {row["symbol"]: row for row in scan["ranking"]}
        self.assertEqual(rows["BTC"]["min_alert_usd"], 2_000_000)
        self.assertEqual(rows["ETH"]["min_alert_usd"], 2_000_000)
        self.assertEqual(rows["SOL"]["min_alert_usd"], 1_000_000)
        # A symbol-level value below the global floor cannot weaken it.
        self.assertEqual(rows["ALT"]["min_alert_usd"], 500_000)

    def test_cold_start_does_not_report_fake_ratio(self):
        monitor = self.monitor()
        now_ms = int(time.time() * 1000)
        monitor._record_event("binance", "ALT", "short", 300_000, 81_000, now_ms - 20_000)
        monitor._record_event("bybit", "ALT", "short", 200_000, 81_000, now_ms - 10_000)
        alerts = []
        monitor.register_alert_callback(alerts.extend)

        scan = monitor.scan_once()

        self.assertIsNone(scan["ranking"][0]["ratio"])
        self.assertEqual(scan["ranking"][0]["trigger_ratio"], 3.0)
        self.assertEqual(alerts[0]["level"], "warning")


class LiquidationPersistenceTests(unittest.TestCase):
    def test_each_connection_uses_wal_and_normal_synchronous_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()

            with db.get_connection() as conn:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_default_config_includes_symbol_alert_thresholds(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            config = ConfigManager(db)
            config.init_default_configs()

            thresholds = config.get(
                "alerts", "liquidation_symbol_min_alert_usd"
            )

            self.assertEqual(thresholds["BTC"], 2_000_000)
            self.assertEqual(thresholds["ETH"], 2_000_000)
            self.assertEqual(thresholds["SOL"], 1_000_000)
            self.assertNotIn("ALT", thresholds)

    def test_legacy_100k_threshold_migrates_once_to_500k(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            db.set_config(
                "alerts",
                "liquidation_min_alert_usd",
                "100000",
                True,
                "legacy threshold",
            )
            config = ConfigManager(db)
            config.init_default_configs()

            self.assertEqual(
                config.get_float("alerts", "liquidation_min_alert_usd"), 500_000
            )

            config.set("alerts", "liquidation_min_alert_usd", 250_000)
            config.init_default_configs()
            self.assertEqual(
                config.get_float("alerts", "liquidation_min_alert_usd"), 250_000
            )

    def test_minute_aggregates_can_be_filtered_in_sql(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            bucket = int(time.time() * 1000) // 60_000 * 60_000
            db.execute_many(
                """
                INSERT INTO liquidation_minutes
                    (bucket, exchange, symbol, side, usd_value, event_count, max_order_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (bucket, "binance", "BTC", "short", 100.0, 1, 100.0),
                    (bucket, "bybit", "ETH", "long", 200.0, 2, 150.0),
                    (bucket + 60_000, "binance", "BTC", "short", 500.0, 1, 500.0),
                ],
            )
            monitor = LiquidationMonitor(FakeConfig(), db)

            rows = monitor.get_recent_aggregates(
                hours=24, limit=10, symbol="BTC", side="short"
            )

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["symbol"], "BTC")
            self.assertEqual(rows[0]["side"], "short")

    def test_each_flush_upserts_current_minute(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            monitor = LiquidationMonitor(FakeConfig(), db)
            now_ms = int(time.time() * 1000)

            monitor._record_event("binance", "BTC", "short", 100, 1, now_ms)
            monitor._flush_buckets()
            monitor._record_event("binance", "BTC", "short", 50, 1, now_ms)
            monitor._flush_buckets()

            rows = db.execute_query(
                "SELECT usd_value, event_count, max_order_usd FROM liquidation_minutes"
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["usd_value"], 150.0)
            self.assertEqual(rows[0]["event_count"], 2)
            self.assertEqual(rows[0]["max_order_usd"], 100.0)

    def test_retention_cleanup_uses_bucket_column(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            now_ms = int(time.time() * 1000)
            db.execute_many(
                """
                INSERT INTO liquidation_minutes
                    (bucket, exchange, symbol, side, usd_value, event_count, max_order_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (now_ms - 9 * 86400_000, "binance", "BTC", "short", 1, 1, 1),
                    (now_ms, "binance", "BTC", "short", 2, 1, 2),
                ],
            )

            db.cleanup_old_data()

            rows = db.execute_query("SELECT bucket FROM liquidation_minutes")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["bucket"], now_ms)

    def test_window_totals_use_persisted_minute_buckets_and_exact_boundaries(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            monitor = LiquidationMonitor(FakeConfig(), db)

            minute_ms = 60_000
            now_ms = (1_700_000_000_000 // minute_ms) * minute_ms + 30_000
            end_bucket = now_ms // minute_ms * minute_ms
            start_1h = end_bucket - 59 * minute_ms
            start_4h = end_bucket - 239 * minute_ms
            start_24h = end_bucket - 1439 * minute_ms
            db.execute_many(
                """
                INSERT INTO liquidation_minutes
                    (bucket, exchange, symbol, side, usd_value, event_count, max_order_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        end_bucket - 5 * minute_ms,
                        "binance",
                        "BTC",
                        "short",
                        100_000,
                        2,
                        80_000,
                    ),
                    (
                        end_bucket - 5 * minute_ms,
                        "bybit",
                        "ETH",
                        "long",
                        50_000,
                        1,
                        50_000,
                    ),
                    (start_1h, "okx", "BTC", "long", 25_000, 3, 20_000),
                    (
                        start_1h - minute_ms,
                        "bybit",
                        "BTC",
                        "short",
                        9_000,
                        1,
                        9_000,
                    ),
                    (start_4h, "gate", "BTC", "short", 20_000, 2, 18_000),
                    (
                        start_4h - minute_ms,
                        "bitget",
                        "BTC",
                        "long",
                        10_000,
                        1,
                        10_000,
                    ),
                    (start_24h, "bybit", "ADA", "short", 40_000, 4, 15_000),
                    (
                        start_24h - minute_ms,
                        "bitget",
                        "ADA",
                        "long",
                        999_000,
                        99,
                        999_000,
                    ),
                    (
                        end_bucket + minute_ms,
                        "binance",
                        "BTC",
                        "long",
                        2_000_000,
                        1,
                        2_000_000,
                    ),
                ],
            )

            totals = monitor.get_window_totals(now_ms)
            fields = (
                "short_usd",
                "long_usd",
                "total_usd",
                "event_count",
                "max_order_usd",
            )
            expected = {
                "1h": {
                    "short_usd": 100_000,
                    "long_usd": 75_000,
                    "total_usd": 175_000,
                    "event_count": 6,
                    "max_order_usd": 80_000,
                },
                "4h": {
                    "short_usd": 129_000,
                    "long_usd": 75_000,
                    "total_usd": 204_000,
                    "event_count": 9,
                    "max_order_usd": 80_000,
                },
                "24h": {
                    "short_usd": 169_000,
                    "long_usd": 85_000,
                    "total_usd": 254_000,
                    "event_count": 14,
                    "max_order_usd": 80_000,
                },
            }
            for label, values in expected.items():
                with self.subTest(window=label):
                    self.assertEqual(
                        {key: totals[label][key] for key in fields},
                        values,
                    )

            self.assertEqual(totals["1h"]["from_bucket"], start_1h)
            self.assertEqual(totals["24h"]["to_bucket"], end_bucket)
            self.assertEqual(totals["24h"]["resolution_seconds"], 60)

            symbol_totals = monitor.get_symbol_window_totals(now_ms)
            self.assertEqual([row["symbol"] for row in symbol_totals], ["BTC", "ETH", "ADA"])
            self.assertEqual(
                symbol_totals[0]["1h"],
                {
                    "short_usd": 100_000,
                    "long_usd": 25_000,
                    "total_usd": 125_000,
                    "event_count": 5,
                    "max_order_usd": 80_000,
                },
            )
            self.assertEqual(
                symbol_totals[0]["4h"],
                {
                    "short_usd": 129_000,
                    "long_usd": 25_000,
                    "total_usd": 154_000,
                    "event_count": 8,
                    "max_order_usd": 80_000,
                },
            )
            self.assertEqual(symbol_totals[0]["24h"]["total_usd"], 164_000)
            self.assertEqual(symbol_totals[1]["1h"]["long_usd"], 50_000)
            self.assertEqual(symbol_totals[2]["4h"]["total_usd"], 0)
            self.assertEqual(symbol_totals[2]["24h"]["short_usd"], 40_000)

            filtered = monitor.get_symbol_window_totals(now_ms, search="eth/usdt")
            self.assertEqual([row["symbol"] for row in filtered], ["ETH"])
            self.assertEqual(filtered[0]["1h"]["total_usd"], 50_000)

    def test_global_and_symbol_window_totals_preserve_the_same_precision(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            now_ms = int(time.time() * 1000)
            bucket = now_ms // 60_000 * 60_000
            db.execute_many(
                """
                INSERT INTO liquidation_minutes
                    (bucket, exchange, symbol, side, usd_value, event_count, max_order_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (bucket, "binance", "BTC", "short", 0.004, 1, 0.004),
                    (bucket, "bybit", "BTC", "long", 12_345.67890123, 1, 12_345.67890123),
                ],
            )
            monitor = LiquidationMonitor(FakeConfig(), db)

            totals = monitor.get_window_totals(now_ms)["1h"]
            symbol = monitor.get_symbol_window_totals(now_ms)[0]["1h"]

            self.assertEqual(totals["short_usd"], 0.004)
            self.assertEqual(totals["total_usd"], symbol["total_usd"])
            self.assertEqual(totals["short_usd"] + totals["long_usd"], totals["total_usd"])

    def test_window_totals_survive_monitor_restart(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            now_ms = int(time.time() * 1000)
            first_monitor = LiquidationMonitor(FakeConfig(), db)
            first_monitor._record_event(
                "binance", "BTC", "short", 12_345.67, 50_000, now_ms - 60_000
            )
            first_monitor._flush_buckets()

            restarted_monitor = LiquidationMonitor(FakeConfig(), db)
            totals = restarted_monitor.get_window_totals(now_ms)

            self.assertEqual(totals["1h"]["short_usd"], 12_345.67)
            self.assertEqual(totals["1h"]["total_usd"], 12_345.67)
            self.assertEqual(totals["1h"]["event_count"], 1)

    def test_symbol_window_search_supports_substrings_and_exact_pairs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            now_ms = int(time.time() * 1000)
            bucket = now_ms // 60_000 * 60_000
            db.execute_many(
                """
                INSERT INTO liquidation_minutes
                    (bucket, exchange, symbol, side, usd_value, event_count, max_order_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (bucket, "binance", "ETH", "short", 100, 1, 100),
                    (bucket, "binance", "ETHFI", "short", 100, 1, 100),
                    (bucket, "binance", "ETHW", "short", 100, 1, 100),
                ],
            )
            monitor = LiquidationMonitor(FakeConfig(), db)

            substring = monitor.get_symbol_window_totals(now_ms, search="ETH")
            pair = monitor.get_symbol_window_totals(now_ms, search="eth/usdt")
            compact_pair = monitor.get_symbol_window_totals(now_ms, search="ETHUSDT")

            self.assertEqual(
                [row["symbol"] for row in substring], ["ETH", "ETHFI", "ETHW"]
            )
            self.assertEqual([row["symbol"] for row in pair], ["ETH"])
            self.assertEqual([row["symbol"] for row in compact_pair], ["ETH"])

    def test_symbol_window_totals_sort_by_requested_window(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db = DatabaseManager(str(Path(temp_dir) / "test.db"))
            db.init_database()
            now_ms = int(time.time() * 1000)
            bucket = now_ms // 60_000 * 60_000
            db.execute_many(
                """
                INSERT INTO liquidation_minutes
                    (bucket, exchange, symbol, side, usd_value, event_count, max_order_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (bucket, "binance", "ETH", "short", 100, 1, 100),
                    (bucket, "binance", "BTC", "short", 50, 1, 50),
                    (bucket - 120 * 60_000, "binance", "OLD", "short", 1_000, 1, 1_000),
                ],
            )
            monitor = LiquidationMonitor(FakeConfig(), db)

            hourly = monitor.get_symbol_window_totals(now_ms)
            daily = monitor.get_symbol_window_totals(now_ms, sort_window="24h")

            self.assertEqual([row["symbol"] for row in hourly], ["ETH", "BTC", "OLD"])
            self.assertEqual([row["symbol"] for row in daily], ["OLD", "ETH", "BTC"])


class LiquidationWebTests(unittest.TestCase):
    def test_page_and_apis_expose_monitor_data(self):
        class Monitor:
            def __init__(self):
                self.history_args = None
                self.window_search = None
                self.window_sort = None

            def get_status(self):
                return {
                    "running": True,
                    "active_exchanges": ["binance", "bybit"],
                    "connections": {"binance": {"connected": True}},
                    "last_scan": {
                        "timestamp": 1,
                        "window_seconds": 60,
                        "summary": {
                            "short_usd": 100_000,
                            "long_usd": 20_000,
                            "max_order_usd": 60_000,
                        },
                        "window_totals": {
                            "1h": {"short_usd": 100_000, "long_usd": 20_000, "total_usd": 120_000},
                            "4h": {"short_usd": 200_000, "long_usd": 50_000, "total_usd": 250_000},
                            "24h": {"short_usd": 300_000, "long_usd": 70_000, "total_usd": 370_000},
                        },
                        "ranking": [
                            {
                                "symbol": "BTC",
                                "side": "short",
                                "current_usd": 100_000,
                            }
                        ],
                    },
                }

            def get_recent_aggregates(self, **kwargs):
                self.history_args = kwargs
                return []

            def get_window_totals(self):
                return self.get_status()["last_scan"]["window_totals"]

            def get_symbol_window_totals(self, limit=500, search="", sort_window="1h"):
                self.window_search = search
                self.window_sort = sort_window
                return [
                    {
                        "symbol": "BTC",
                        "1h": {"total_usd": 120_000},
                        "4h": {"total_usd": 250_000},
                        "24h": {"total_usd": 370_000},
                    }
                ][:limit]

        monitor = Monitor()
        with patch.dict(os.environ, {"SECRET_KEY": "s" * 64}, clear=False):
            app = create_app(FakeConfig(), FakeDB(), None, None, None, monitor)
        client = app.test_client()
        with client.session_transaction() as session:
            session["logged_in"] = True

        page = client.get("/liquidations")
        current = client.get("/api/liquidations")
        history = client.get("/api/liquidations/history?symbol=btc&side=short")
        windows = client.get("/api/liquidations/windows?limit=10&q=btc&sort=1h")

        self.assertEqual(page.status_code, 200)
        self.assertIn("爆仓量监控", page.get_data(as_text=True))
        self.assertEqual(current.status_code, 200)
        self.assertEqual(current.get_json()["summary"]["short_usd"], 100_000)
        self.assertEqual(current.get_json()["window_totals"]["24h"]["total_usd"], 370_000)
        self.assertIn("历史累计爆仓金额", page.get_data(as_text=True))
        self.assertIn("近 24 小时", page.get_data(as_text=True))
        self.assertIn("各币种累计爆仓量", page.get_data(as_text=True))
        self.assertIn("搜索币种", page.get_data(as_text=True))
        self.assertIn("按近 1 小时排行", page.get_data(as_text=True))
        self.assertIn("提醒线", page.get_data(as_text=True))
        self.assertIn("limit=2000", page.get_data(as_text=True))
        self.assertIn("escapeHtml", page.get_data(as_text=True))
        self.assertIn("refreshSequence", page.get_data(as_text=True))
        self.assertEqual(history.status_code, 200)
        self.assertEqual(monitor.history_args["symbol"], "BTC")
        self.assertEqual(monitor.history_args["side"], "short")
        self.assertEqual(windows.status_code, 200)
        self.assertEqual(windows.get_json()["data"][0]["24h"]["total_usd"], 370_000)
        self.assertEqual(windows.get_json()["windows"], ["1h", "4h", "24h"])
        self.assertEqual(windows.get_json()["query"], "BTC")
        self.assertEqual(windows.get_json()["sort"], "1h")
        self.assertEqual(monitor.window_search, "BTC")
        self.assertEqual(monitor.window_sort, "1h")


class LiquidationAlertTests(unittest.TestCase):
    def test_telegram_liquidations_uses_one_hour_ranking(self):
        class Monitor:
            def __init__(self):
                self.kwargs = None

            @staticmethod
            def get_status():
                return {"active_exchanges": ["binance", "bybit"]}

            def get_symbol_window_totals(self, **kwargs):
                self.kwargs = kwargs
                return [
                    {
                        "symbol": "<BTC>",
                        "1h": {
                            "total_usd": 300_000,
                            "short_usd": 200_000,
                            "long_usd": 100_000,
                        },
                    }
                ]

        class Message:
            text = ""

            async def reply_text(self, text, parse_mode=None):
                self.text = text

        monitor = Monitor()
        bot = object.__new__(TelegramBot)
        bot.liquidation_monitor = monitor
        update = SimpleNamespace(message=Message())

        asyncio.run(bot.cmd_liquidations(update, None))

        self.assertEqual(monitor.kwargs, {"limit": 10, "sort_window": "1h"})
        self.assertIn("近 1 小时", update.message.text)
        self.assertIn("&lt;BTC&gt;", update.message.text)
        self.assertIn("$300.0K", update.message.text)

    def test_telegram_shows_missing_baseline(self):
        bot = object.__new__(TelegramBot)
        alert = {
            "alert_type": "liquidation_surge",
            "level": "warning",
            "symbol": "BTC",
            "exchange": "multi",
            "message": "test",
            "details": {
                "symbol": "BTC",
                "side": "short",
                "side_label": "空单",
                "window_seconds": 60,
                "current_usd": 100_000,
                "baseline_usd": 0,
                "ratio": None,
                "max_order_usd": 60_000,
                "exchange_breakdown": {"binance": 100_000},
            },
        }
        text = bot._format_single_alert(alert)
        self.assertIn("基准不足", text)

    def test_dedup_key_separates_long_and_short(self):
        manager = object.__new__(AlertManager)
        short = {
            "alert_type": "liquidation_surge",
            "symbol": "BTC",
            "exchange": "multi",
            "details": {"side": "short"},
        }
        long = {**short, "details": {"side": "long"}}
        self.assertNotEqual(manager._dedup_key(short), manager._dedup_key(long))


if __name__ == "__main__":
    unittest.main()
