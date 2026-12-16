"""Web 启动安全与健康检查回归测试。"""
import os
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from web.app import (
    INSECURE_SECRET_KEYS,
    MIN_SECRET_KEY_LENGTH,
    create_app,
)


class FakeConfig:
    def __init__(self, values=None):
        self.values = values or {}

    def get(self, category, key, default=None):
        return self.values.get(f"{category}.{key}", default)

    def get_int(self, category, key, default=0):
        try:
            return int(self.get(category, key, default))
        except (TypeError, ValueError):
            return int(default)

    def get_bool(self, category, key, default=False):
        value = self.get(category, key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("true", "1", "yes", "on")
        return bool(value)


class FakeConnection:
    def execute(self, sql):
        return self

    def fetchone(self):
        return (1,)


class FakeDB:
    @contextmanager
    def get_connection(self):
        yield FakeConnection()


def _deps(config=None, collector=None, monitor=None):
    return (
        config or FakeConfig(),
        FakeDB(),
        collector or SimpleNamespace(exchanges={}, market_data={}),
        monitor or SimpleNamespace(last_scan={}),
        SimpleNamespace(),
        None,
    )


class WebSecretKeyTests(unittest.TestCase):
    def test_create_app_rejects_missing_or_weak_secret_key(self):
        invalid_values = [None, "", "short", *sorted(INSECURE_SECRET_KEYS)]
        for value in invalid_values:
            env = {} if value is None else {"SECRET_KEY": value}
            with self.subTest(length=None if value is None else len(value)):
                with patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(RuntimeError):
                        create_app(*_deps())

    def test_create_app_accepts_valid_secret_and_sets_cookie_flags(self):
        secret = "a" * max(MIN_SECRET_KEY_LENGTH, 32)
        with patch.dict(os.environ, {"SECRET_KEY": secret}, clear=True):
            app = create_app(*_deps())

        self.assertEqual(app.config["SECRET_KEY"], secret)
        self.assertTrue(app.config["SESSION_COOKIE_HTTPONLY"])
        self.assertEqual(app.config["SESSION_COOKIE_SAMESITE"], "Lax")


class HealthFreshnessTests(unittest.TestCase):
    def _client(self, market_data, exchanges=None, liquidation_enabled=False):
        config = FakeConfig({
            "global.enabled_exchanges": exchanges or ["binance"],
            "global.monitor_scan_interval": 60,
            "global.funding_refresh_interval": 300,
            "global.price_stale_threshold": 600,
            "alerts.liquidation_enabled": liquidation_enabled,
        })
        collector = SimpleNamespace(
            exchanges={name: object() for name in (exchanges or ["binance"])},
            market_data=market_data,
        )
        monitor = SimpleNamespace(last_scan={"timestamp": int(time.time() * 1000)})
        with patch.dict(os.environ, {"SECRET_KEY": "s" * 64}, clear=False):
            app = create_app(*_deps(config=config, collector=collector, monitor=monitor))
        return app.test_client()

    @staticmethod
    def _snapshot(age_seconds):
        timestamp = int((time.time() - age_seconds) * 1000)
        return {
            "BTC/USDT": {
                "binance": {
                    "funding_rate": 0.0001,
                    "funding_timestamp": timestamp,
                    "spot_price": 100.0,
                    "futures_price": 101.0,
                    "timestamp": timestamp,
                }
            }
        }

    def test_stale_market_snapshot_is_degraded_even_when_scan_is_recent(self):
        client = self._client(self._snapshot(3600))

        response = client.get("/api/health")

        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["status"], "degraded")
        self.assertFalse(body["components"]["market_data_fresh"])
        self.assertEqual(body["stale_funding_exchanges"], ["binance"])
        self.assertEqual(body["stale_price_exchanges"], ["binance"])

    def test_fresh_market_snapshot_is_healthy(self):
        client = self._client(self._snapshot(1))

        response = client.get("/api/health")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "healthy")
        self.assertTrue(body["components"]["market_data_fresh"])

    def test_one_stale_exchange_marks_service_degraded(self):
        market_data = self._snapshot(1)
        stale = self._snapshot(3600)["BTC/USDT"]["binance"]
        market_data["BTC/USDT"]["okx"] = stale
        client = self._client(market_data, exchanges=["binance", "okx"])

        response = client.get("/api/health")

        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["stale_funding_exchanges"], ["okx"])
        self.assertEqual(body["stale_price_exchanges"], ["okx"])

    def test_stale_price_snapshot_is_degraded_when_funding_is_fresh(self):
        market_data = self._snapshot(1)
        market_data["BTC/USDT"]["binance"]["timestamp"] = int(
            (time.time() - 3600) * 1000
        )
        client = self._client(market_data)

        response = client.get("/api/health")

        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["stale_funding_exchanges"], [])
        self.assertEqual(body["stale_price_exchanges"], ["binance"])


if __name__ == "__main__":
    unittest.main()
