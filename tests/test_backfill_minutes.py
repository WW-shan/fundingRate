"""Minute-window boundary, overlap, validity and repair regressions."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.research import backfill_minutes as m


class MinuteHistoryTests(unittest.TestCase):
    def test_inclusive_window_and_only_confirmed_okx(self):
        start, end = 1000 * m.MIN, 1130 * m.MIN
        row = ['1', '2', '.5', '1.5', '4', '4000', '5000']
        payload = {'code': '0', 'data': [
            [str(end), *row, '1'], [str(end - m.MIN), *row, '0'],
            [str(start), *row, '1'], [str(start - m.MIN), *row, '1']]}
        result = m.parse('okx', payload, start, end)
        self.assertEqual(sorted(result), [start, end])
        self.assertEqual(result[start][-1], 4)
        self.assertEqual(m.query('okx', 'ONE-USDT-SWAP', start, end)[1]['after'], end + 1)
        self.assertEqual(m.query('bitget', 'ONEUSDT', start, end)[1]['endTime'], end + m.MIN)

    def test_corrupt_response_is_not_usable_history(self):
        row = [m.MIN, 1, 2, .5, 1.5, 0]
        self.assertEqual(m.parse('binance', [row], 0, m.MIN)[m.MIN], row)
        for bad in [[row, row], [[1, *row[1:]]], [[m.MIN, 1, 2, 3, 4, 5]]]:
            with self.subTest(rows=bad), self.assertRaises(ValueError):
                m.parse('binance', bad, 0, m.MIN)

    def test_overlapping_windows_fetch_once_and_repair_only_the_gap(self):
        targets = [120 * m.MIN, 180 * m.MIN, 240 * m.MIN]
        first = targets[0] - m.HALF
        last = targets[-1] + m.HALF
        missing = first + m.MIN

        def fetch(_, __, start, end, ___):
            return {ts: [ts, 1, 2, .5, 1.5, 1] for ts in range(start, end + 1, m.MIN)}

        with tempfile.TemporaryDirectory() as directory, patch.object(m, 'fetch', side_effect=fetch) as get:
            key = Path(directory), 'bitget', 'ONE/USDT:USDT'
            m.update(*key, targets, 'ONEUSDT', None)
            self.assertEqual([(c.args[2], c.args[3]) for c in get.call_args_list],
                             [(first, first + 199 * m.MIN), (first + 200 * m.MIN, last)])
            path = m.path_for(*key, targets[0])
            rows = m.read_cache(path, targets[0])
            self.assertEqual(len(rows), 131)
            rows.pop(missing)
            path.write_text(json.dumps(list(rows.values())))
            get.reset_mock()
            m.update(*key, targets, 'ONEUSDT', None)
            get.assert_called_once_with('bitget', 'ONEUSDT', missing, missing, None)
            self.assertEqual(len(m.read_cache(path, targets[0])), 131)
