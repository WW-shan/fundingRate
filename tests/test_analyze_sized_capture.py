import math
import unittest

from scripts.research.analyze_sized_capture import account, base_volume, simulate
from scripts.research.check_sized_candidate import MIN, execution_models, prior_liquidity, reserve


class SizedCaptureTests(unittest.TestCase):
    def test_liquidity_filter_counts_inactive_minutes_and_ignores_entry_bar(self):
        caps = {-50: 1., -48: 2., -45: 1000.}
        prior = {m+1: (10., 10.) for m in caps}
        self.assertEqual(prior_liquidity(caps, prior), 0.)

    def test_close_execution_keeps_position_through_start_of_exit_minute(self):
        opens = {m: (99., 99.) for m in (-46, -45, 1)}
        prior = {m+1: (100., 100.) for m in opens}
        models = {(p, v): (bars, times, limits) for p, v, bars, times, limits in
                  execution_models(opens, prior, [(MIN, 1.)], {-46: .2, -45: 5., 1: 2.})}
        bars, events, caps = models['close', 'prior_cap']
        self.assertEqual(caps[-45], .2)
        self.assertEqual(caps[1], 0.)
        for price, expected in [('open', 0.), ('close', 1.)]:
            bars, events, _ = models[price, 'current']
            trade = account(0, 1., [(-45, 1., *bars[-45])], [(1, 1., *bars[1])], events, bars)
            self.assertEqual(trade['gross_usd'], expected)

    def test_slot_stays_reserved_through_exit_and_indefinitely_for_residual(self):
        locks = {}
        reserve(locks, 'a', 60*MIN, {'status': 'closed', 'last_exit': 15})
        self.assertEqual(locks['a'], 120*MIN - 45*MIN)
        reserve(locks, 'b', 60*MIN, {'status': 'residual', 'last_exit': 65})
        self.assertEqual(locks['b'], math.inf)

    def test_contract_volume_converts_to_base(self):
        bar = [0, 10., 11., 9., 10., 5.]
        self.assertEqual(base_volume('gate', 'X/USDT:USDT', bar,
                                     {'gate|X/USDT:USDT': {'unit':'contracts','multiplier':.1}}), .5)
        self.assertEqual(base_volume('okx', 'X/USDT:USDT', bar,
                                     {'okx|X/USDT:USDT': {'unit':'contracts','multiplier':10.,'multiplier_ccy':'USDT'}}), 5.)
        self.assertEqual(base_volume('binance', 'X/USDT:USDT', bar, {}), 5.)

    def test_missing_prior_close_is_retained_as_no_anchor(self):
        result = simulate(10, 25., 1, 'single', {}, {}, [], {})
        self.assertEqual(result['status'], 'no_anchor')
        self.assertTrue(math.isnan(result['net36_usd']))

    def test_exit_volume_does_not_retroactively_shrink_entry(self):
        paired = {m: (100., 100.) for m in range(-30, 66)}
        caps = {m: .01 if m <= 5 else 0. for m in paired}
        result = simulate(10, 100., 1, 'single', paired, {-30: (100, 100)}, [], caps)
        self.assertEqual(result['status'], 'residual')
        self.assertAlmostEqual(result['fill'], .3)
        self.assertAlmostEqual(result['residual_usd'], 29.)
        self.assertTrue(math.isnan(result['gross_bps']))

    def test_strict_does_not_chase_and_retries_share_cashflow_accounting(self):
        paired = {m: (100., 100.) for m in (-45, -44, -43, 1, 2)}
        caps = {m: .5 for m in paired}
        prior = {-45: (100, 100), -44: (100, 110), -43: (100, 100)}
        for mode, amount in [('T-45_strict', .5), ('T-45_retry', 1.)]:
            result = simulate(10, 100., 1, mode, paired, prior, [(0, 1.)], caps)
            self.assertEqual(result['status'], 'closed')
            self.assertEqual(result['fill'], amount)
            self.assertAlmostEqual(result['net36_usd'], amount * .64)
            unknown = simulate(10, 100., 1, mode, paired, prior, [(0, math.nan)], caps)
            self.assertEqual(unknown['status'], 'ambiguous')
            self.assertTrue(math.isnan(unknown['net36_usd']))

    def test_final_exit_excludes_unknown_later_cashflows_even_for_large_quantities(self):
        paired = {m: (1e-6, 1e-6) for m in range(-30, 6)}
        caps = {m: 1e9 for m in paired}
        result = simulate(10, 1000., 30, 'split5', paired, {-30: paired[-30]},
                          [(5*60000, math.nan)], caps)
        self.assertEqual(result['status'], 'closed')
        self.assertAlmostEqual(result['net36_usd'], -3.6)
