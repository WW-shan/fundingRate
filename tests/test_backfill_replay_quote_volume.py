import unittest

from scripts.research.backfill_replay_quote_volume import DAY_MS, parse_quote_rows


class QuoteVolumeTests(unittest.TestCase):
    def test_official_quote_fields_not_contract_or_close_product(self):
        okx = [['0', '1', '3', '1', '2', '1000', '100', '123.45', '1']]
        gate = [dict(t=0, o='1', c='2', v=1000, sum='987.65')]
        self.assertEqual(parse_quote_rows('okx', okx, 0, DAY_MS), ({0: 123.45}, {}))
        self.assertEqual(parse_quote_rows('gate', gate, 0, DAY_MS), ({0: 987.65}, {}))

    def test_missing_quote_and_unfinished_values_remain_unknown(self):
        okx = [['0', '1', '3', '1', '2', '1000', '100', '123.45', '0']]
        gate = [dict(t=0, o='1', c='2', v=1000)]
        self.assertEqual(parse_quote_rows('okx', okx, 0, DAY_MS), ({}, {'unconfirmed': 1}))
        values, rejected = parse_quote_rows('gate', gate, 0, DAY_MS)
        self.assertEqual(values, {})
        self.assertEqual(sum(rejected.values()), 1)

    def test_validation_and_conflicting_duplicate_days(self):
        rows = [dict(t=0, sum='1'), dict(t=0, sum='2'),
                dict(t=1, sum='3'), dict(t=DAY_MS // 1000, sum='NaN'),
                dict(t=2*DAY_MS // 1000, sum='-1'),
                dict(t=3*DAY_MS // 1000, sum='0')]
        values, rejected = parse_quote_rows('gate', rows, 0, 4*DAY_MS)
        self.assertEqual(values, {3*DAY_MS: 0.0})
        self.assertEqual(rejected, {'conflicting_duplicate': 1, 'unaligned_day': 1, 'invalid_quote': 2})


if __name__ == '__main__':
    unittest.main()
