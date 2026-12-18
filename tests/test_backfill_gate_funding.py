import unittest

from scripts.research.backfill_gate_funding import fetch_gate_funding


class CursorFundingTests(unittest.TestCase):
    def test_actual_cursor_exhausts_capped_and_short_pages(self):
        class Client:
            def __init__(self):
                self.cursors = []

            def get(self, venue, url, params):
                self.cursors.append(params['to'])
                # An API may cap below the requested limit and change intervals.
                rows = [dict(t=t, r=str(-t/10000)) for t in (1, 3, 4, 9)
                        if params['from'] <= t <= params['to']]
                return list(reversed(rows))[:2]

        client = Client()
        values, audit = fetch_gate_funding(client, 'TEST_USDT', 0, 9000)
        self.assertEqual(values, {9000: -.0009, 4000: -.0004, 3000: -.0003, 1000: -.0001})
        self.assertEqual(client.cursors, [9, 3, 0])
        self.assertEqual(audit['pages'], 3)
        self.assertTrue(audit['exhausted'])

    def test_endpoint_cannot_supply_future_or_ignore_cursor(self):
        class Client:
            def get(self, *args):
                return [dict(t=10, r='.01')]

        with self.assertRaisesRegex(ValueError, 'exceeds requested cursor'):
            fetch_gate_funding(Client(), 'TEST_USDT', 0, 9000)

    def test_conflicting_official_timestamps_stay_unknown(self):
        class Client:
            def get(self, venue, url, params):
                return ([dict(t=1, r='.01'), dict(t=1, r='.02')]
                        if params['to'] else [])

        values, audit = fetch_gate_funding(Client(), 'TEST_USDT', 0, 1000)
        self.assertEqual(values, {})
        self.assertEqual(audit['conflicting_timestamps'], 1)


if __name__ == '__main__':
    unittest.main()
