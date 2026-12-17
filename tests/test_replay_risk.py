"""Economic invariants for the independent isolated-margin stress."""
import unittest

import numpy as np

from scripts.research.funding_replay_data import DAY_MS, HOUR_MS
from scripts.research.replay_risk import entry_capacity, stress_trade


class ReplayRiskTests(unittest.TestCase):
    def market(self):
        d = 20 * DAY_MS
        symbol = 'AAA/USDT:USDT'
        return {
            'candles': {(symbol, v): {h: [100, 101, 99, 100, 1] for h in range(d-HOUR_MS, d+3*HOUR_MS, HOUR_MS)} for v in ('gate', 'okx')},
            'funding': {(symbol, v): (np.array([], dtype=np.int64), np.array([])) for v in ('gate', 'okx')},
            'volumes': {(symbol, v): (np.array([d-DAY_MS, d]), np.array([2400000, 240000000])) for v in ('gate', 'okx')},
        }, symbol, d

    def test_profit_on_other_venue_cannot_rescue_short(self):
        market, symbol, d = self.market()
        for v in ('gate', 'okx'):
            market['candles'][(symbol, v)][d+HOUR_MS] = [100, 210, 99, 200, 1]
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+2*HOUR_MS, cost_bps=0)
        self.assertTrue(result['breached'])
        self.assertEqual(result['venues']['gate']['breach_ms'], d+HOUR_MS)
        self.assertIsNone(result['venues']['okx']['breach_ms'])
        buffered = stress_trade(market, symbol, 'gate', 'okx', d, d+2*HOUR_MS, reserve_fraction=.5, cost_bps=0)
        self.assertFalse(buffered['breached'])

    def test_exit_bar_is_outside_holding_period(self):
        market, symbol, d = self.market()
        market['candles'][(symbol, 'gate')][d+HOUR_MS] = [100, 9999, 1, 100, 1]
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+HOUR_MS)
        self.assertTrue(result['valid'])
        self.assertFalse(result['breached'])

    def test_later_in_bar_funding_cannot_prevent_earlier_margin_breach(self):
        market, symbol, d = self.market()
        market['candles'][(symbol, 'gate')][d] = [100, 210, 99, 100, 1]
        market['funding'][(symbol, 'gate')] = (np.array([d+1]), np.array([2.0]))
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+HOUR_MS, cost_bps=0)
        self.assertTrue(result['breached'])

    def test_capacity_uses_exact_previous_day_and_never_future_volume(self):
        market, symbol, d = self.market()
        result = entry_capacity(market, symbol, 'gate', 'okx', d)
        self.assertEqual(result['per_leg_usd_per_hour_proxy'], 1000)
        del market['volumes'][(symbol, 'gate')]
        self.assertTrue(np.isnan(entry_capacity(market, symbol, 'gate', 'okx', d)['per_leg_usd_per_hour_proxy']))

    def test_missing_held_bar_invalidates_stress(self):
        market, symbol, d = self.market()
        del market['candles'][(symbol, 'gate')][d+HOUR_MS]
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+2*HOUR_MS)
        self.assertFalse(result['valid'])
        self.assertIn('missing_risk_bar', result['reason'])

    def test_millisecond_settlement_uses_only_fully_finished_bar(self):
        market, symbol, d = self.market()
        market['funding'][(symbol, 'gate')] = (np.array([d+HOUR_MS+1]), np.array([-.9]))
        market['candles'][(symbol, 'gate')][d+HOUR_MS] = [100, 150, 99, 150, 1]
        a = stress_trade(market, symbol, 'gate', 'okx', d, d+2*HOUR_MS, leverage=.5, cost_bps=0)
        # The completed bar before d+1h+1ms closed at 100, so the funding is
        # minus ninety base-price units. The later 150 close must never be used.
        market['candles'][(symbol, 'gate')][d+HOUR_MS][3] = 100
        b = stress_trade(market, symbol, 'gate', 'okx', d, d+2*HOUR_MS, leverage=.5, cost_bps=0)
        self.assertEqual(a['venues']['gate']['min_surplus_fraction_entry_notional'], b['venues']['gate']['min_surplus_fraction_entry_notional'])
        self.assertAlmostEqual(a['venues']['gate']['min_surplus_fraction_entry_notional'], .57)

    def test_exit_open_gap_is_included_in_margin_stress(self):
        market, symbol, d = self.market()
        market['candles'][(symbol, 'gate')][d+HOUR_MS] = [210, 210, 210, 210, 1]
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+HOUR_MS, cost_bps=0)
        self.assertEqual(result['venues']['gate']['breach_ms'], d+HOUR_MS)

    def test_flat_entry_notional_fee_reserve_matches_fixed_round_trip_cost(self):
        market, symbol, d = self.market()
        market['candles'][(symbol, 'gate')][d+HOUR_MS] = [200, 200, 200, 200, 1]
        market['candles'][(symbol, 'okx')][d+HOUR_MS] = [200, 200, 200, 200, 1]
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+HOUR_MS, cost_bps=36)
        self.assertTrue(result['valid'])
        self.assertAlmostEqual(result['fees_bps_on_average_entry_notional'], 36)
        self.assertEqual(result['venues']['gate']['exit_fee_reserve_per_base'], .09)

    def test_intrahour_funding_debit_combines_with_adverse_extreme(self):
        market, symbol, d = self.market()
        market['candles'][(symbol, 'gate')][d] = [100, 150, 99, 100, 1]
        market['funding'][(symbol, 'gate')] = (np.array([d+1]), np.array([-.6]))
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+HOUR_MS, cost_bps=0)
        self.assertTrue(result['breached'])
        self.assertAlmostEqual(result['min_surplus_fraction_entry_notional'], -.13)

    def test_entire_funding_series_missing_invalidates_stress(self):
        market, symbol, d = self.market()
        del market['funding'][(symbol, 'gate')]
        result = stress_trade(market, symbol, 'gate', 'okx', d, d+HOUR_MS)
        self.assertFalse(result['valid'])
        self.assertEqual(result['reason'], 'missing_funding_series:gate')

    def test_capacity_matches_equal_base_using_known_prices(self):
        market, symbol, d = self.market()
        market['candles'][(symbol, 'gate')][d-HOUR_MS] = [200, 200, 200, 200, 1]
        # Each venue can proxy-fill $1,000/h. Five matched base units use
        # $1,000 on Gate and $500 on OKX, averaging $750 per leg.
        result = entry_capacity(market, symbol, 'gate', 'okx', d)
        self.assertEqual(result['matched_base_per_hour_proxy'], 5)
        self.assertEqual(result['average_leg_usd_per_hour_proxy'], 750)
        market['candles'][(symbol, 'gate')][d] = [999, 999, 999, 999, 1]
        self.assertEqual(entry_capacity(market, symbol, 'gate', 'okx', d), result)


if __name__ == '__main__':
    unittest.main()
