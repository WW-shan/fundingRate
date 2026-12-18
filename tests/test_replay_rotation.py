"""Account-level rotation rules on small, fully observable markets."""
import unittest

import numpy as np

from scripts.research.funding_replay_data import HOUR_MS


def market_fixture(apr):
    apr = np.asarray(apr, dtype=float)
    t, s, e = apr.shape
    names = [f'S{i}/USDT:USDT' for i in range(s)]
    exchanges = [f'e{i}' for i in range(e)]
    candles = {}
    funding = {}
    for symbol in names:
        for exchange in exchanges:
            candles[symbol, exchange] = {h * HOUR_MS: [100, 102, 98, 100, 1000]
                                          for h in range(-24, t + 12)}
            funding[symbol, exchange] = (np.array([], dtype=np.int64), np.array([]))
    return dict(times=np.arange(t) * HOUR_MS, symbols=names, exchanges=exchanges,
                apr=apr, eligible=np.isfinite(apr), candles=candles, funding=funding,
                volumes={}, metadata={})


class RotationTests(unittest.TestCase):
    def api(self):
        from scripts.research.replay_rotation import ReplayEngine, Scenario
        return ReplayEngine, Scenario

    def test_exit_releases_slot_before_new_ranked_entry(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0], [10, 0]],
                                 [[1, 0], [30, 0]],
                                 [[1, 0], [30, 0]]])
        events = Engine(market).replay(Scenario(entry_apr=5, exit_apr=2, max_hold_h=8))
        self.assertEqual([e['symbol'] for e in events], ['S0/USDT:USDT', 'S1/USDT:USDT'])
        self.assertEqual(events[0]['exit_reason'], 'spread_exit')
        self.assertEqual(events[0]['exit_decision_ts'], events[1]['entry_decision_ts'])
        self.assertEqual(events[0]['entry_ts'], HOUR_MS)
        self.assertEqual(events[0]['exit_ts'], 2 * HOUR_MS)

    def test_direction_flip_exits_even_before_minimum_hold(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[-5, 0]], [[-5, 0]]])
        events = Engine(market).replay(Scenario(entry_apr=5, exit_apr=0, min_hold_h=8))
        self.assertEqual(events[0]['exit_reason'], 'direction_flip')
        self.assertEqual(events[0]['hold_h'], 1)

    def test_double_slot_may_allow_same_symbol_only_when_configured(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[40, 0, 30, 10]], [[40, 0, 30, 10]]])
        engine = Engine(market)
        a = engine.replay(Scenario(entry_apr=5, slots=2, distinct_symbols=False))
        b = engine.replay(Scenario(entry_apr=5, slots=2, distinct_symbols=True))
        self.assertEqual(len(a), 2)
        self.assertEqual(len(b), 1)
        self.assertTrue(set([a[0]['short'], a[0]['long']]).isdisjoint([a[1]['short'], a[1]['long']]))

    def test_missing_price_keeps_selected_candidate_and_marks_invalid(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0], [10, 0]], [[20, 0], [10, 0]]])
        del market['candles']['S0/USDT:USDT', 'e0'][HOUR_MS]
        events = Engine(market).replay(Scenario(entry_apr=5))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['symbol'], 'S0/USDT:USDT')
        self.assertFalse(events[0]['valid'])
        self.assertIn('missing_entry_price', events[0]['invalid_reason'])

    def test_equal_base_quantity_and_strict_cashflow_boundaries(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[20, 0]], [[-1, 0]]])
        # Entry at hour 1, exit at hour 3: entry/exit settlements excluded.
        for ex, p in [('e0', 200), ('e1', 100)]:
            market['candles']['S0/USDT:USDT', ex] = {h*HOUR_MS: [p,p,p,p,100]
                                                               for h in range(-24,15)}
        market['candles']['S0/USDT:USDT', 'e0'][3*HOUR_MS][0] = 210
        market['candles']['S0/USDT:USDT', 'e1'][3*HOUR_MS][0] = 110
        market['funding']['S0/USDT:USDT','e0'] = (np.array([HOUR_MS,2*HOUR_MS,3*HOUR_MS]), np.array([.1,.01,.1]))
        market['funding']['S0/USDT:USDT','e1'] = (np.array([2*HOUR_MS]),np.array([.005]))
        e = Engine(market).replay(Scenario(entry_apr=5))[0]
        self.assertTrue(e['valid'])
        self.assertAlmostEqual(e['price_bps'],0)
        self.assertAlmostEqual(e['short_funding_bps'], .01*200/150*10000)
        self.assertAlmostEqual(e['long_funding_bps'], -.005*100/150*10000)
        self.assertAlmostEqual(e['funding_bps'],100)

    def test_unknown_mid_position_candle_does_not_produce_valid_risk(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]],[[20,0]],[[20,0]],[[20,0]]])
        del market['candles']['S0/USDT:USDT','e0'][2*HOUR_MS]
        e = Engine(market).replay(Scenario(entry_apr=5))[0]
        self.assertFalse(e['valid'])
        self.assertIn('missing_path_price',e['invalid_reason'])

    def test_same_timestamp_conflicting_funding_rates_invalidate_cashflow(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]], [[20,0]], [[20,0]], [[20,0]]])
        market['funding_conflicts'] = {
            ('S0/USDT:USDT', 'e0'): np.array([2*HOUR_MS], dtype=np.int64)}
        e = Engine(market).replay(Scenario(entry_apr=5, min_hold_h=2, max_hold_h=2))[0]
        self.assertFalse(e['valid'])
        self.assertTrue(e['funding_ambiguity_audit'])
        self.assertIn('ambiguous_funding_rate', e['invalid_reason'])

    def test_summary_groups_same_timestamp_realized_pnl_and_marks_censoring(self):
        from scripts.research.replay_rotation import Scenario, summarize, monthly_summary
        events = [dict(valid=True, gross_bps=100, hold_h=1, window_censored=False,
                       exit_ts=1000, entry_ts=1000, funding_bps=50, price_bps=50),
                  dict(valid=True, gross_bps=-50, hold_h=1, window_censored=False,
                       exit_ts=1000, entry_ts=1000, funding_bps=0, price_bps=-50),
                  dict(valid=True, gross_bps=-30, hold_h=1, window_censored=True,
                       exit_ts=2000, entry_ts=2000, funding_bps=0, price_bps=-30)]
        summary = summarize(events, Scenario(), 0, 10, {})
        self.assertEqual(summary['realized_max_drawdown_bps'], 30)
        self.assertEqual(summary['censored_n'],1)
        self.assertEqual(summary['completed_n'],2)
        self.assertEqual(summary['completed_sum_bps'],50)
        self.assertTrue(summary['has_entry_exit_hysteresis'])
        rows = monthly_summary(events, 0)
        self.assertEqual(rows[0]['entry_month'],'1970-01')
        self.assertEqual(rows[0]['sum_bps'],20)

    def test_discrete_core_grid_has_all_cases_and_no_duplicates(self):
        from scripts.research.replay_rotation import Scenario, core_scenarios
        cases = list(core_scenarios())
        self.assertEqual(len(cases),3456)
        self.assertEqual(len(set(cases)),3456)
        self.assertEqual(sum(c.exit_apr>=c.entry_apr for c in cases),216)
        self.assertIn(Scenario(entry_apr=100), cases)  # 10,000% APR
        self.assertIn(Scenario(entry_apr=200), cases)  # 20,000% APR

    def test_interaction_grid_is_unique_and_covers_filter_crosses(self):
        from dataclasses import replace
        from itertools import product
        import math
        from scripts.research.replay_rotation import (Scenario, ablation_scenarios,
                                                       core_scenarios, interaction_scenarios)
        prior = {replace(case, family='')
                 for cases in (core_scenarios(), ablation_scenarios()) for case in cases}
        cases = list(interaction_scenarios())
        identities = {replace(case, family='') for case in cases}
        self.assertEqual(len(cases), 3216)
        self.assertEqual(len(identities), len(cases))
        self.assertTrue(identities.isdisjoint(prior))
        self.assertEqual({case.family for case in cases}, {'interaction'})
        # Every requested combination is either new or already represented.
        expected = {Scenario(entry_apr=entry, exit_apr=exit_apr,
                             min_hold_h=minimum, max_hold_h=maximum,
                             slots=allocation[0], distinct_symbols=allocation[1],
                             confirmation_h=confirmation, volatility_max=volatility,
                             basis_max_bps=basis, volume_min_usd=volume, family='')
                    for entry, exit_apr, minimum, maximum, allocation, confirmation, volatility, basis, volume
                    in product((10, 20, 30, 50, 100, 200), (0, 1, 5), (1, 4), (24, 72),
                               ((1, True), (2, False), (2, True)), (1, 2),
                               (math.inf, .4), (math.inf, 50), (500_000, 5_000_000))}
        self.assertEqual(len(expected), 3456)
        self.assertEqual(identities, expected - prior)
        self.assertTrue(all(case.exit_apr < case.entry_apr for case in cases))

    def test_settlement_scenario_grid_covers_declared_cross_product(self):
        from scripts.research.replay_rotation import settlement_scenarios
        cases = list(settlement_scenarios())
        self.assertEqual(len(cases), 32)
        self.assertEqual(len(set(cases)), 32)
        self.assertEqual({case.entry_apr for case in cases}, {10, 20, 50, 100})
        self.assertEqual({case.exit_mode for case in cases},
                         {'settlement_1', 'settlement_2', 'settlement_3', 'settlement_5'})
        self.assertEqual({case.slots for case in cases}, {1, 2})

    def test_settlement_hold_grid_covers_declared_cross_product(self):
        from scripts.research.replay_rotation import settlement_hold_scenarios
        cases = list(settlement_hold_scenarios())
        self.assertEqual(len(cases), 32)
        self.assertEqual(len(set(cases)), 32)
        self.assertTrue(all(case.exit_mode.startswith('settlement_hold_') for case in cases))

    def test_settlement_risk_grid_covers_stop_levels(self):
        from scripts.research.replay_rotation import settlement_risk_scenarios
        cases = list(settlement_risk_scenarios())
        self.assertEqual(len(cases), 96)
        self.assertEqual({case.basis_stop_bps for case in cases}, {25, 50, 100})

    def test_entry_end_manages_existing_hold_without_late_entries(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]],[[20,0]],[[20,0]],[[20,0]],[[20,0]]])
        events = Engine(market).replay(Scenario(entry_apr=5,max_hold_h=2), entry_end_ms=0)
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]['exit_reason'],'max_hold')
        self.assertFalse(events[0]['window_censored'])
        self.assertEqual(events[0]['exit_decision_ts'],2*HOUR_MS)

    def test_confirmation_needs_both_historical_eligible_legs(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]],[[20,0]],[[20,0]]])
        market['eligible'][0,0,1]=False
        events = Engine(market).replay(Scenario(entry_apr=5,confirmation_h=2))
        self.assertEqual(events,[])

    def test_volume_filter_uses_latest_duplicate_like_eligibility_and_capacity(self):
        from scripts.research.funding_replay_data import DAY_MS
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]],[[20,0]],[[20,0]]])
        for exchange in market['exchanges']:
            market['volumes']['S0/USDT:USDT', exchange] = (
                np.array([-DAY_MS, -DAY_MS]), np.array([10_000_000, 1_000_000]))
        self.assertEqual(Engine(market).replay(Scenario(entry_apr=5, volume_min_usd=5_000_000)), [])

    def test_delayed_entry_is_not_evaluated_before_it_fills(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]],[[-10,0]],[[-10,0]],[[-10,0]],[[-10,0]]])
        e = Engine(market).replay(Scenario(entry_apr=5,execution_delay_h=2),entry_end_ms=0)[0]
        self.assertEqual(e['entry_ts'],2*HOUR_MS)
        self.assertEqual(e['exit_decision_ts'],2*HOUR_MS)
        self.assertEqual(e['exit_ts'],4*HOUR_MS)
        self.assertEqual(e['exit_reason'],'direction_flip')

    def test_settlement_count_exit_waits_for_both_legs_to_settle(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[20, 0]], [[20, 0]], [[20, 0]],
                                 [[20, 0]], [[20, 0]], [[20, 0]], [[20, 0]]])
        market['funding']['S0/USDT:USDT', 'e0'] = (
            np.array([2, 3]) * HOUR_MS, np.array([.001, .001]))
        market['funding']['S0/USDT:USDT', 'e1'] = (
            np.array([5, 6]) * HOUR_MS, np.array([.001, .001]))
        event = Engine(market).replay(Scenario(entry_apr=5, max_hold_h=7,
                                               exit_mode='settlement_2'))[0]
        self.assertEqual(event['exit_reason'], 'settlement_count')
        self.assertEqual(event['exit_decision_ts'], 6 * HOUR_MS)
        self.assertEqual(event['hold_h'], 6)

    def test_settlement_count_does_not_count_events_before_entry_fill(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[20, 0]], [[20, 0]], [[20, 0]],
                                 [[20, 0]], [[20, 0]], [[20, 0]]])
        market['funding']['S0/USDT:USDT', 'e0'] = (
            np.array([HOUR_MS, 2*HOUR_MS, 3*HOUR_MS]) , np.array([.001, .001, .001]))
        market['funding']['S0/USDT:USDT', 'e1'] = (
            np.array([HOUR_MS, 2*HOUR_MS, 3*HOUR_MS]) , np.array([.001, .001, .001]))
        event = Engine(market).replay(Scenario(entry_apr=5, max_hold_h=5,
                                               exit_mode='settlement_2'))[0]
        self.assertEqual(event['exit_reason'], 'settlement_count')
        self.assertEqual(event['exit_decision_ts'], 3 * HOUR_MS)
        self.assertEqual(event['hold_h'], 3)

    def test_settlement_hold_carries_through_negative_spread(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[-5, 0]], [[-5, 0]], [[-5, 0]],
                                 [[-5, 0]], [[-5, 0]], [[-5, 0]]])
        market['funding']['S0/USDT:USDT', 'e0'] = (
            np.array([2, 3]) * HOUR_MS, np.array([.001, .001]))
        market['funding']['S0/USDT:USDT', 'e1'] = (
            np.array([2, 3]) * HOUR_MS, np.array([.001, .001]))
        event = Engine(market).replay(Scenario(entry_apr=5, max_hold_h=6,
                                               exit_mode='settlement_hold_2'))[0]
        self.assertEqual(event['exit_reason'], 'settlement_count')
        self.assertEqual(event['exit_decision_ts'], 3 * HOUR_MS)

    def test_settlement_hold_still_exits_at_max_holding_time(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[-5, 0]], [[-5, 0]], [[-5, 0]],
                                 [[-5, 0]], [[-5, 0]], [[-5, 0]]])
        event = Engine(market).replay(Scenario(entry_apr=5, max_hold_h=3,
                                               exit_mode='settlement_hold_5'))[0]
        self.assertEqual(event['exit_reason'], 'max_hold')
        self.assertEqual(event['hold_h'], 3)

    def test_unavailable_rate_still_exits_in_settlement_hold_mode(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[np.nan, 0]], [[np.nan, 0]]])
        market['funding']['S0/USDT:USDT', 'e0'] = (np.array([], dtype=np.int64), np.array([]))
        market['funding']['S0/USDT:USDT', 'e1'] = (np.array([], dtype=np.int64), np.array([]))
        event = Engine(market).replay(Scenario(entry_apr=5, max_hold_h=6,
                                               exit_mode='settlement_hold_2'))[0]
        self.assertEqual(event['exit_reason'], 'signal_unavailable')

    def test_settlement_hold_basis_stop_exits_after_pair_price_loss(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20, 0]], [[-5, 0]], [[-5, 0]], [[-5, 0]]])
        market['candles']['S0/USDT:USDT', 'e0'][HOUR_MS][3] = 102
        market['candles']['S0/USDT:USDT', 'e1'][HOUR_MS][3] = 98
        event = Engine(market).replay(Scenario(entry_apr=5, max_hold_h=6,
                                               exit_mode='settlement_hold_2',
                                               basis_stop_bps=100))[0]
        self.assertEqual(event['exit_reason'], 'basis_stop')
        self.assertEqual(event['exit_decision_ts'], 2 * HOUR_MS)

    def test_stale_signal_is_valid_exit_with_coverage_warning(self):
        from scripts.research.replay_rotation import summarize
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]],[[np.nan,0]],[[np.nan,0]]])
        scenario = Scenario(entry_apr=5)
        events = Engine(market).replay(scenario)
        self.assertEqual(events[0]['exit_reason'],'signal_unavailable')
        self.assertTrue(events[0]['valid'])
        self.assertEqual(events[0]['invalid_reason'],'')
        summary = summarize(events,scenario,36,2,{})
        self.assertEqual(summary['signal_unavailable_exit_n'],1)
        self.assertTrue(summary['data_gaps_warning'])
        self.assertTrue(summary['complete'])

    def test_extended_funding_interval_is_audit_warning_not_missing_price(self):
        Engine, Scenario = self.api()
        market = market_fixture([[[20,0]],[[20,0]],[[20,0]],[[20,0]],[[20,0]]])
        market['funding']['S0/USDT:USDT','e0'] = (
            np.array([-2,-1,3])*HOUR_MS,np.array([.001,.001,.001]))
        e = Engine(market).replay(Scenario(entry_apr=5))[0]
        self.assertTrue(e['valid'])
        self.assertTrue(e['funding_gap_audit'])
        self.assertIn('short:extended_settlement_gap',e['funding_gap_audit_reasons'])
        self.assertEqual(e['invalid_reason'],'')


if __name__ == '__main__':
    unittest.main()
