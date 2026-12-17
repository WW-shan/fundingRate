import unittest

from scripts.research.backfill_replay_funding import fetch_settled


class Client:
    def __init__(self, rows, cap=100):
        self.rows, self.cap, self.calls = rows, cap, []

    def get(self, params):
        self.calls.append(params)
        # OKX returns the most recent page older than the upper bound.
        found = [r for r in self.rows if int(r['fundingTime']) < params['after']]
        return sorted(found, key=lambda r: int(r['fundingTime']), reverse=True)[:self.cap]


def row(hour, rate='0.001'):
    return dict(instId='TEST-USDT-SWAP', fundingTime=str(hour*3_600_000), realizedRate=rate)


class FundingCursorTests(unittest.TestCase):
    def test_interval_changes_do_not_skip_settlements(self):
        hours = [0, 8, 16, 20, 24, 25, 26, 27, 28]
        client = Client([row(h) for h in hours], cap=3)
        result, calls = fetch_settled(client, 'TEST-USDT-SWAP', 0, 28*3_600_000, limit=3)
        self.assertEqual([r[0]//3_600_000 for r in result], hours)
        self.assertEqual(calls, 3)
        self.assertEqual([c['after'] for c in client.calls], [28*3_600_000+1, 26*3_600_000, 20*3_600_000])
        self.assertTrue(all('before' not in c for c in client.calls))

    def test_short_page_is_not_assumed_exhausted(self):
        client = Client([row(h) for h in range(5)], cap=2)
        result, calls = fetch_settled(client, 'TEST-USDT-SWAP', 0, 5*3_600_000)
        self.assertEqual(len(result), 5)
        self.assertEqual(calls, 3)

    def test_exact_bounds_and_unknown_history(self):
        client = Client([row(h) for h in (4, 8, 12)])
        result, _ = fetch_settled(client, 'TEST-USDT-SWAP', 5*3_600_000, 8*3_600_000)
        self.assertEqual(result, [(8*3_600_000, .001)])
        empty, _ = fetch_settled(client, 'TEST-USDT-SWAP', 9*3_600_000, 10*3_600_000)
        self.assertEqual(empty, [])

    def test_missing_realized_rate_is_never_filled_from_prediction(self):
        bad = row(0)
        bad['realizedRate'], bad['fundingRate'] = '', '0.3'
        with self.assertRaises(ValueError):
            fetch_settled(Client([bad]), 'TEST-USDT-SWAP', 0, 3_600_000)

    def test_repeated_or_wrong_instrument_page_fails(self):
        class Repeating:
            def get(self, params):
                return [row(1)]
        with self.assertRaisesRegex(ValueError, 'cursor bounds'):
            fetch_settled(Repeating(), 'TEST-USDT-SWAP', 0, 2*3_600_000)
        with self.assertRaisesRegex(ValueError, 'instrument'):
            fetch_settled(Client([row(0)]), 'OTHER-USDT-SWAP', 0, 3_600_000)


if __name__ == '__main__':
    unittest.main()
