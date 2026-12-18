"""Tests for paired turnover limits and venue contract-volume conversion."""
import unittest

from scripts.research.analyze_minute_capacity import (
    entry_checkpoints, is_binance_usdt_perpetual, paired_fill, turnover_usd,
)


class MinuteCapacityTests(unittest.TestCase):
    def test_entry_checkpoints_are_exact_minute_aligned_and_include_endpoints(self):
        target = 1_800_000
        for batches in (1, 2, 4, 8, 30):
            times = entry_checkpoints(target, batches)
            self.assertEqual(len(times), batches)
            self.assertEqual(times[0], target - 30 * 60_000)
            if batches > 1:
                self.assertEqual(times[-1], target - 60_000)
            self.assertTrue(all(ts % 60_000 == 0 for ts in times))

    def test_base_volume_is_converted_to_quote_notional(self):
        specs = {('binance', 'BTC/USDT:USDT'): {'unit': 'base'}}
        self.assertEqual(turnover_usd('binance', 'BTC/USDT:USDT', [60_000, 1, 2, .5, 2, 3], specs), 6)

    def test_contract_multiplier_respects_multiplier_currency(self):
        specs = {
            ('okx', 'BTC/USDT:USDT'): {
                'unit': 'contracts', 'multiplier': .01, 'multiplier_ccy': 'BTC'},
            ('okx', 'ETH/USDT:USDT'): {
                'unit': 'contracts', 'multiplier': 10, 'multiplier_ccy': 'USDT'},
        }
        self.assertEqual(turnover_usd('okx', 'BTC/USDT:USDT', [60_000, 1, 2, .5, 2, 3], specs), .06)
        self.assertEqual(turnover_usd('okx', 'ETH/USDT:USDT', [60_000, 1, 2, .5, 2, 3], specs), 30)

    def test_binance_includes_standard_and_tradfi_usdt_perpetuals(self):
        base = {'quoteAsset': 'USDT'}
        self.assertTrue(is_binance_usdt_perpetual(base | {'contractType': 'PERPETUAL'}))
        self.assertTrue(is_binance_usdt_perpetual(base | {'contractType': 'TRADIFI_PERPETUAL'}))
        self.assertFalse(is_binance_usdt_perpetual(base | {'contractType': 'CURRENT_QUARTER'}))
        self.assertFalse(is_binance_usdt_perpetual({'quoteAsset': 'USDC', 'contractType': 'PERPETUAL'}))

    def test_equal_split_exits_cannot_concentrate_one_minute_capacity(self):
        fill = paired_fill(100, [100], [100, 0, 0, 0, 0], 'split5')
        self.assertEqual(fill, 20)

    def test_pair_fill_is_limited_by_both_venues_and_each_tranche(self):
        fill = paired_fill(100, [10, 20], [100], 'single')
        self.assertEqual(fill, 30)


if __name__ == '__main__':
    unittest.main()
