"""Training freeze and equal-base analysis invariants on small CSV archives."""
import contextlib
from dataclasses import asdict
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from scripts.research.analyze_rotation import _selected_events, analyze, freeze
from scripts.research.funding_replay_data import DAY_MS, HOUR_MS
from scripts.research.replay_rotation import Scenario


class AnalyzeRotationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='funding-analysis-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.train, self.test, self.output = (self.root / p for p in ('train', 'test', 'out'))
        self.decision = 20 * DAY_MS
        self.scenario_id = 'core_00000'
        self.scenario = Scenario(entry_apr=20, min_hold_h=4, slots=2, distinct_symbols=False)
        self.write_window(self.train, self.decision, 10)
        self.write_window(self.test, self.decision + 48 * HOUR_MS, 1)

    def write_window(self, directory, start, n):
        directory.mkdir(exist_ok=True)
        summaries = [dict(scenario_id=self.scenario_id, **asdict(self.scenario),
                          cost_bps=cost, n=n, valid_n=n, invalid_n=0,
                          complete=True, censored_n=0,
                          has_entry_exit_hysteresis=True, mean_drop_best_bps=50,
                          sum_bps=n * (100-cost) if n else np.nan,
                          valid_subset_sum_bps=n * (100-cost) if n else np.nan,
                          funding_gap_audit_n=0, funding_ambiguity_audit_n=0,
                          deployed_two_leg_cash_return_bps=n*(100-cost)/(2*self.scenario.slots) if n else np.nan,
                          return_per_active_leg_notional_hour_bps=(100-cost) if n else np.nan)
                     for cost in (21, 36, 50)]
        pd.DataFrame(summaries).to_csv(directory / 'rotation_summary.csv', index=False)
        if n:
            event_rows = [dict(scenario_id=self.scenario_id, symbol='AAA/USDT:USDT',
                               short='gate', long='okx', entry_decision_ts=start+i*HOUR_MS,
                               entry_ts=start+(i+1)*HOUR_MS, exit_ts=start+(i+2)*HOUR_MS,
                               gross_bps=100, net36_bps=64, valid=True, window_censored=False,
                               signal_unavailable_exit=False, funding_gap_audit=False,
                               funding_ambiguity_audit=False, data_gaps_warning=False,
                               invalid_reason='') for i in range(n)]
            pd.DataFrame(event_rows).to_csv(directory / 'rotation_events.csv', index=False)
            events = pd.DataFrame(event_rows)
            event_months = pd.to_datetime(events.entry_ts, unit='ms', utc=True).dt.strftime('%Y-%m')
            monthly_rows = []
            for month, indices in events.groupby(event_months).groups.items():
                count = len(indices)
                monthly_rows.append(dict(scenario_id=self.scenario_id, cost_bps=36,
                                         entry_month=month, n=count, valid_n=count, invalid_n=0,
                                         censored_n=0, complete=True, sum_bps=count*64,
                                         valid_subset_sum_bps=count*64))
            pd.DataFrame(monthly_rows).to_csv(directory / 'rotation_monthly.csv', index=False)
        else:
            (directory / 'rotation_events.csv').write_text('')
            (directory / 'rotation_monthly.csv').write_text('')
        (directory / 'rotation_metadata.json').write_text(json.dumps(
            dict(entry_start_ms=start, observation_end_ms=start+20*HOUR_MS)))

    def frozen(self):
        with contextlib.redirect_stdout(io.StringIO()):
            freeze(self.train, self.output)
        return json.loads((self.output / 'replay_selection.json').read_text())

    def market(self):
        symbol = 'AAA/USDT:USDT'
        return dict(
            volumes={(symbol, venue): (np.array([self.decision-DAY_MS, self.decision,
                                                self.decision+DAY_MS, self.decision+2*DAY_MS]),
                                       np.full(4, 2_400_000.)) for venue in ('gate', 'okx')},
            candles={(symbol, venue): {self.decision+h*HOUR_MS: [price]*4+[1]
                                       for h in range(-1, 100)}
                     for venue, price in (('gate', 200), ('okx', 100))})

    def run_analysis(self):
        risk = dict(valid=True, breached=False, max_adverse_fraction=.1,
                    min_surplus_fraction_entry_notional=.5)
        with patch('scripts.research.analyze_rotation.load_market', return_value=self.market()), \
             patch('scripts.research.analyze_rotation.stress_trade', return_value=risk) as stress, \
             contextlib.redirect_stdout(io.StringIO()):
            analyze(self.train, self.test, self.root, self.output)
        return stress.call_count

    def test_freeze_uses_training_only_and_serializes_infinite_limits(self):
        first = self.frozen()
        self.assertEqual({x['scenario_id'] for x in first['selections']}, {self.scenario_id})
        parameters = first['selections'][0]['parameters']
        self.assertIs(parameters['distinct_symbols'], False)
        self.assertIsNone(parameters['volatility_max'])
        self.assertIsNone(parameters['basis_max_bps'])
        self.assertEqual(len(first['train_files_sha256']), 4)
        later = pd.read_csv(self.test / 'rotation_summary.csv')
        later['sum_bps'] = 1e12
        later.to_csv(self.test / 'rotation_summary.csv', index=False)
        self.assertEqual(first['selections'], self.frozen()['selections'])

    def test_analysis_matches_base_capacity_preserves_booleans_and_caches_risk(self):
        self.frozen()
        selected = _selected_events(self.train, {self.scenario_id})
        self.assertTrue(selected.valid.all())
        self.assertEqual(set(selected.invalid_reason), {''})
        calls = self.run_analysis()
        # One stress per unique trade and margin tuple, irrespective of labels.
        self.assertEqual(calls, 11 * 4 * 4 * 3)
        capacity = pd.read_csv(self.output / 'replay_capacity_grid.csv')
        row = capacity[(capacity.window == 'train') & (capacity.participation == .01)
                       & (capacity.average_leg_target_usd == 1000)
                       & (capacity.execution_window_min == 60)].iloc[0]
        # $1,000/h each venue supports five equal base units: $750 average leg.
        self.assertAlmostEqual(row.fill_minutes_p50, 80)
        self.assertEqual(row.fits_n, 0)
        detail = pd.read_csv(self.output / 'replay_capacity_events.csv')
        self.assertTrue((detail.matched_base_per_hour_proxy == 5).all())
        self.assertTrue((detail.average_leg_usd_per_hour_proxy == 750).all())

    def test_zero_trade_window_retains_capacity_and_margin_rows(self):
        self.write_window(self.test, self.decision + 48 * HOUR_MS, 0)
        self.frozen()
        self.run_analysis()
        capacity = pd.read_csv(self.output / 'replay_capacity_grid.csv').query(
            "window == 'test'")
        margin = pd.read_csv(self.output / 'replay_margin_stress.csv').query(
            "window == 'test'")
        self.assertEqual(len(capacity), 3 * 4 * 6)
        self.assertEqual(len(margin), 4 * 4 * 3)
        self.assertTrue((capacity.n == 0).all())
        self.assertTrue(capacity.fits_fraction_all.isna().all())
        self.assertTrue((margin.n == 0).all())
        self.assertTrue(margin.min_surplus_fraction.isna().all())

    def test_all_test_cost_rows_must_match_frozen_parameters(self):
        self.frozen()
        later = pd.read_csv(self.test / 'rotation_summary.csv')
        later.loc[later.cost_bps == 50, 'entry_apr'] = 999
        later.to_csv(self.test / 'rotation_summary.csv', index=False)
        with self.assertRaisesRegex(ValueError, 'Rule parameters changed'):
            self.run_analysis()

    def test_each_frozen_training_artifact_is_checked(self):
        for filename in ('rotation_summary.csv', 'rotation_monthly.csv',
                         'rotation_events.csv', 'rotation_metadata.json'):
            with self.subTest(filename=filename):
                self.frozen()
                path = self.train / filename
                original = path.read_bytes()
                path.write_bytes(original+b'\n')
                with self.assertRaisesRegex(ValueError, 'Training output changed'):
                    self.run_analysis()
                path.write_bytes(original)

    def test_missing_training_events_after_freeze_is_rejected(self):
        self.frozen()
        (self.train / 'rotation_events.csv').unlink()
        with self.assertRaisesRegex(ValueError, 'Training output missing.*rotation_events.csv'):
            self.run_analysis()

    def test_freeze_excludes_rules_with_funding_coverage_warnings(self):
        summary_path = self.train / 'rotation_summary.csv'
        summary = pd.read_csv(summary_path)
        summary.loc[summary.cost_bps == 36, 'funding_gap_audit_n'] = 1
        summary.to_csv(summary_path, index=False)
        frozen = self.frozen()
        self.assertEqual(frozen['selections'], [])

    def test_event_aggregate_must_match_training_summary_and_monthly(self):
        path = self.train / 'rotation_events.csv'
        events = pd.read_csv(path)
        events.loc[0, 'gross_bps'] += 1
        events.to_csv(path, index=False)
        self.frozen()
        with self.assertRaisesRegex(ValueError, 'summary sum_bps'):
            self.run_analysis()

    def test_training_execution_buffer_must_end_before_test_starts(self):
        self.frozen()
        metadata_path = self.test / 'rotation_metadata.json'
        metadata = json.loads(metadata_path.read_text())
        metadata['entry_start_ms'] = self.decision + 21 * HOUR_MS
        metadata_path.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(ValueError, 'overlap'):
            self.run_analysis()


if __name__ == '__main__':
    unittest.main()
