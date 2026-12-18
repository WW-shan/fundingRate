"""Freeze training-only comparisons, then audit their later replay and sizing.

This script never chooses a rule using the later window. Volume participation
and hourly margin extremes are transparent proxies, not a fill/liquidation
simulator. See rotation-scenario-grid.md for the interpretation of each unit.
"""
from __future__ import annotations

import argparse
from dataclasses import fields
from datetime import datetime, timezone
import hashlib
from itertools import product
import json
import math
from pathlib import Path
import sys

import numpy as np
import pandas as pd

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.research.funding_replay_data import HOUR_MS, load_market
from scripts.research.replay_risk import entry_capacity, stress_trade
from scripts.research.replay_rotation import Scenario


TRAIN_FILES = ('rotation_summary.csv', 'rotation_monthly.csv', 'rotation_events.csv',
               'rotation_metadata.json')
EVENT_COLUMNS = ('scenario_id', 'symbol', 'short', 'long', 'entry_ts', 'exit_ts', 'entry_decision_ts')
MONTHLY_COLUMNS = ('scenario_id', 'cost_bps', 'entry_month', 'n', 'sum_bps')


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _json_value(value):
    if isinstance(value, dict):
        return {k: _json_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def freeze(train_dir, output):
    """Write the selection manifest BEFORE opening the later-window results."""
    source = Path(train_dir)
    summary = pd.read_csv(source / 'rotation_summary.csv')
    monthly = pd.read_csv(source / 'rotation_monthly.csv')
    base = summary[(summary.cost_bps == 36) & summary.complete
                   & (summary.censored_n == 0) & (summary.n >= 10)
                   & (summary.funding_gap_audit_n == 0)
                   & (summary.funding_ambiguity_audit_n == 0)
                   & summary.has_entry_exit_hysteresis
                   & (summary.execution_delay_h == 1)].copy()
    high = base[base.entry_apr >= 10]
    core = high[high.family == 'core']
    months = monthly[monthly.cost_bps == 36].groupby('scenario_id').agg(
        months=('entry_month', 'nunique'), worst_month=('sum_bps', 'min'), min_month_n=('n', 'min'))
    robustness = high.merge(months, left_on='scenario_id', right_index=True)
    robustness = robustness[(robustness.months >= 3) & (robustness.worst_month > 0)
                            & (robustness.min_month_n >= 3) & (robustness.mean_drop_best_bps > 0)]
    selectors = {
        'best_core_total': (core, 'sum_bps'),
        'best_core_efficiency': (core, 'return_per_active_leg_notional_hour_bps'),
        'best_core_deployed_cash_return': (core, 'deployed_two_leg_cash_return_bps'),
        'best_core_positive_exit': (core[core.exit_apr > 0], 'return_per_active_leg_notional_hour_bps'),
        'best_core_two_slots': (core[core.slots == 2], 'return_per_active_leg_notional_hour_bps'),
        'best_core_max24h': (core[core.max_hold_h == 24], 'return_per_active_leg_notional_hour_bps'),
        'best_filtered_total': (high[high.family.isin(['basis', 'volatility', 'confirmation', 'volume', 'cooldown', 'interaction'])], 'sum_bps'),
        'best_filtered_efficiency': (high[high.family.isin(['basis', 'volatility', 'confirmation', 'volume', 'cooldown', 'interaction'])], 'return_per_active_leg_notional_hour_bps'),
        'best_fixed_short_carry': (high[(high.family == 'fixed_hold') & (high.max_hold_h <= 8)], 'return_per_active_leg_notional_hour_bps'),
        'best_robust_by_efficiency': (robustness, 'return_per_active_leg_notional_hour_bps'),
        'best_core_1000apr': (core[core.entry_apr == 10], 'return_per_active_leg_notional_hour_bps'),
        'best_core_2000apr': (core[core.entry_apr == 20], 'return_per_active_leg_notional_hour_bps'),
        'best_core_3000apr': (core[core.entry_apr == 30], 'return_per_active_leg_notional_hour_bps'),
        'best_core_5000apr': (core[core.entry_apr == 50], 'return_per_active_leg_notional_hour_bps'),
        'best_core_10000apr': (core[core.entry_apr == 100], 'return_per_active_leg_notional_hour_bps'),
        'best_core_20000apr': (core[core.entry_apr == 200], 'return_per_active_leg_notional_hour_bps'),
        'control_500apr': (base[(base.family == 'core') & (base.entry_apr == 5)], 'return_per_active_leg_notional_hour_bps'),
        'previous_report_rule': (core[(core.entry_apr == 20) & (core.exit_apr == 0)
                                    & (core.min_hold_h == 4) & (core.max_hold_h == 72)
                                    & (core.slots == 1)], 'return_per_active_leg_notional_hour_bps'),
    }
    selections = []
    for label, (candidates, metric) in selectors.items():
        if candidates.empty:
            continue
        row = candidates.sort_values([metric, 'scenario_id'], ascending=[False, True]).iloc[0]
        selections.append(dict(label=label, scenario_id=row.scenario_id,
                               parameters={f.name: row[f.name] for f in fields(Scenario)},
                               selected_metric=metric, train_metric_value=row[metric],
                               train_sum_bps=row.sum_bps, train_n=row.n))
    manifest = dict(created_utc=datetime.now(timezone.utc).isoformat(),
                    train_summary_sha256=_digest(source / 'rotation_summary.csv'),
                    train_files_sha256={name: _digest(source / name) for name in TRAIN_FILES},
                    selection_basis='Training only, 36bps, complete archived-price replay, uncensored, n>=10, no funding-gap/ambiguous-rate audit, entry>exit, delay=1. Named total-return selectors maximize sum_bps; others maximize return per active leg notional hour, ties by scenario_id. Entry>=1000% except labeled 500% control.',
                    robustness_screen='All three entry months positive, >=3 trades in each, positive mean after deleting best trade; descriptive screen, not a statistical significance test.',
                    robustness_screen_passed=len(robustness),
                    robustness_scenario_ids=sorted(robustness.scenario_id.tolist()),
                    training=dict(json.loads((source / 'rotation_metadata.json').read_text())),
                    selections=selections)
    output.mkdir(parents=True, exist_ok=True)
    (output / 'replay_selection.json').write_text(json.dumps(_json_value(manifest), indent=2, allow_nan=False) + '\n')
    print(json.dumps(dict(frozen_rules=len(set(x['scenario_id'] for x in selections)),
                          comparisons=len(selections), robustness_passed=len(robustness)), indent=2))


def _selected_events(directory, ids):
    try:
        chunks = pd.read_csv(Path(directory) / 'rotation_events.csv', chunksize=50_000, keep_default_na=False)
        parts = [chunk[chunk.scenario_id.isin(ids)].copy() for chunk in chunks]
    except pd.errors.EmptyDataError:
        parts = []
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=EVENT_COLUMNS)


def _as_bool(value):
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ('true', '1'):
            return True
        if lowered in ('false', '0'):
            return False
    raise ValueError(f'Expected a boolean event/summary value, got {value!r}')


def _assert_same_number(actual, expected, context):
    if pd.isna(expected):
        if not pd.isna(actual):
            raise ValueError(f'{context}: expected missing aggregate, got {actual!r}')
        return
    try:
        matches = np.isclose(float(actual), float(expected), rtol=1e-10, atol=1e-8)
    except (TypeError, ValueError, OverflowError):
        matches = False
    if not matches:
        raise ValueError(f'{context}: {actual!r} != {expected!r}')


def _validate_window_artifacts(window, summary, monthly, events, scenario_ids):
    """Reject event files that do not reproduce their summary aggregates."""
    for scenario_id in sorted(scenario_ids):
        scenario_events = events[(events.window == window)
                                 & (events.scenario_id == scenario_id)]
        cost_rows = summary[(summary.window == window)
                            & (summary.scenario_id == scenario_id)
                            & (summary.cost_bps == 36)]
        if len(cost_rows) != 1:
            raise ValueError(f'{window} scenario {scenario_id}: expected one cost=36 summary row, found {len(cost_rows)}')
        row = cost_rows.iloc[0]
        count = len(scenario_events)
        valid = (scenario_events['valid'].map(_as_bool).to_numpy(dtype=bool)
                 if count else np.array([], dtype=bool))
        valid_n = int(valid.sum())
        censored_n = (int(scenario_events['window_censored'].map(_as_bool).sum())
                      if count else 0)
        if int(row['n']) != count:
            raise ValueError(f'{window} scenario {scenario_id}: event count {count} != summary n {int(row["n"])}')
        if 'valid_n' in row and int(row['valid_n']) != valid_n:
            raise ValueError(f'{window} scenario {scenario_id}: valid event count {valid_n} != summary valid_n {int(row["valid_n"])}')
        if 'invalid_n' in row and int(row['invalid_n']) != count - valid_n:
            raise ValueError(f'{window} scenario {scenario_id}: invalid event count mismatch')
        if 'complete' in row and _as_bool(row['complete']) != (valid_n == count):
            raise ValueError(f'{window} scenario {scenario_id}: summary complete flag disagrees with selected events')
        if 'censored_n' in row and int(row['censored_n']) != censored_n:
            raise ValueError(f'{window} scenario {scenario_id}: censored event count mismatch')
        for summary_column, event_column in (
                ('signal_unavailable_exit_n', 'signal_unavailable_exit'),
                ('funding_gap_audit_n', 'funding_gap_audit'),
                ('funding_ambiguity_audit_n', 'funding_ambiguity_audit')):
            if summary_column in row:
                if event_column not in scenario_events:
                    raise ValueError(f'{window} scenario {scenario_id}: events lack {event_column}')
                audited_n = int(scenario_events[event_column].map(_as_bool).sum()) if count else 0
                if int(row[summary_column]) != audited_n:
                    raise ValueError(f'{window} scenario {scenario_id}: {event_column} count mismatch')
        if 'data_gaps_warning' in row:
            expected_warning = bool((~valid).any())
            for event_column in ('signal_unavailable_exit', 'funding_gap_audit', 'funding_ambiguity_audit'):
                if event_column in scenario_events and count:
                    expected_warning |= bool(scenario_events[event_column].map(_as_bool).any())
            if _as_bool(row['data_gaps_warning']) != expected_warning:
                raise ValueError(f'{window} scenario {scenario_id}: data_gaps_warning disagrees with events')

        if count:
            if 'gross_bps' not in scenario_events:
                raise ValueError(f'{window} scenario {scenario_id}: events lack gross_bps required for aggregate validation')
            gross = pd.to_numeric(scenario_events['gross_bps'], errors='coerce').to_numpy(dtype=float)
            if np.any(valid & ~np.isfinite(gross)):
                raise ValueError(f'{window} scenario {scenario_id}: valid event has non-finite gross_bps')
            valid_subset = float(np.sum(gross[valid] - 36)) if valid_n else math.nan
            total = valid_subset if valid_n == count and count else math.nan
        else:
            valid_subset = math.nan
            total = math.nan
        _assert_same_number(row['sum_bps'], total,
                            f'{window} scenario {scenario_id} summary sum_bps')
        if 'valid_subset_sum_bps' in row:
            _assert_same_number(row['valid_subset_sum_bps'], valid_subset,
                                f'{window} scenario {scenario_id} summary valid_subset_sum_bps')

        month_rows = monthly[(monthly.window == window)
                             & (monthly.scenario_id == scenario_id)
                             & (monthly.cost_bps == 36)]
        if month_rows.entry_month.duplicated().any():
            raise ValueError(f'{window} scenario {scenario_id}: duplicate monthly aggregate rows')
        if count:
            event_months = pd.to_datetime(scenario_events['entry_ts'].astype('int64'),
                                          unit='ms', utc=True).dt.strftime('%Y-%m')
            month_groups = {month: indices for month, indices in scenario_events.groupby(event_months).groups.items()}
        else:
            month_groups = {}
        rows_by_month = {str(r.entry_month): r for _, r in month_rows.iterrows()}
        if set(rows_by_month) != set(month_groups):
            raise ValueError(f'{window} scenario {scenario_id}: monthly rows do not match event entry months')
        for month, indices in month_groups.items():
            members = scenario_events.loc[indices]
            member_valid = members['valid'].map(_as_bool).to_numpy(dtype=bool)
            member_gross = pd.to_numeric(members['gross_bps'], errors='coerce').to_numpy(dtype=float)
            member_count = len(members)
            member_valid_n = int(member_valid.sum())
            monthly_row = rows_by_month[month]
            if int(monthly_row['n']) != member_count:
                raise ValueError(f'{window} scenario {scenario_id} month {month}: event count mismatch')
            if 'valid_n' in monthly_row and int(monthly_row['valid_n']) != member_valid_n:
                raise ValueError(f'{window} scenario {scenario_id} month {month}: valid event count mismatch')
            if 'invalid_n' in monthly_row and int(monthly_row['invalid_n']) != member_count - member_valid_n:
                raise ValueError(f'{window} scenario {scenario_id} month {month}: invalid event count mismatch')
            if 'censored_n' in monthly_row:
                member_censored = int(members['window_censored'].map(_as_bool).sum())
                if int(monthly_row['censored_n']) != member_censored:
                    raise ValueError(f'{window} scenario {scenario_id} month {month}: censored event count mismatch')
            if 'complete' in monthly_row and _as_bool(monthly_row['complete']) != (member_valid_n == member_count):
                raise ValueError(f'{window} scenario {scenario_id} month {month}: complete flag disagrees with events')
            monthly_valid_subset = float(np.sum(member_gross[member_valid] - 36))
            monthly_total = (monthly_valid_subset
                             if member_valid_n == member_count and member_count else math.nan)
            _assert_same_number(monthly_row['sum_bps'], monthly_total,
                                f'{window} scenario {scenario_id} month {month} sum_bps')
            if 'valid_subset_sum_bps' in monthly_row:
                _assert_same_number(monthly_row['valid_subset_sum_bps'], monthly_valid_subset,
                                    f'{window} scenario {scenario_id} month {month} valid_subset_sum_bps')


def analyze(train_dir, test_dir, data_dir, output):
    selection_path = output / 'replay_selection.json'
    manifest = json.loads(selection_path.read_text())
    hashes = manifest.get('train_files_sha256')
    if hashes is None:
        raise ValueError('Selection manifest lacks training artifact hashes; explicitly refreeze before evaluating')
    for name in TRAIN_FILES:
        path = Path(train_dir) / name
        if not path.is_file():
            raise ValueError(f'Training output missing after selection freeze: {name}; explicitly refreeze before evaluating a new test run')
        if _digest(path) != hashes.get(name):
            raise ValueError(f'Training output changed after selection freeze: {name}; explicitly refreeze before evaluating a new test run')
    ids = {x['scenario_id'] for x in manifest['selections']}
    datasets = {'train': Path(train_dir), 'test': Path(test_dir)}
    metadata = {key: json.loads((p / 'rotation_metadata.json').read_text()) for key, p in datasets.items()}
    summaries, selected, months = [], [], []
    for window, directory in datasets.items():
        table = pd.read_csv(directory / 'rotation_summary.csv')
        table.insert(0, 'window', window)
        summaries.append(table)
        chosen = _selected_events(directory, ids)
        chosen.insert(0, 'window', window)
        selected.append(chosen)
        try:
            mm = pd.read_csv(directory / 'rotation_monthly.csv')
        except pd.errors.EmptyDataError:
            mm = pd.DataFrame(columns=MONTHLY_COLUMNS)
        mm.insert(0, 'window', window)
        months.append(mm)
    summary = pd.concat(summaries, ignore_index=True)
    monthly = pd.concat(months, ignore_index=True)
    events = pd.concat(selected, ignore_index=True)
    for window in datasets:
        _validate_window_artifacts(window, summary, monthly, events, ids)
    max_delay = int(summary.loc[summary.window == 'train', 'execution_delay_h'].max())
    if metadata['train']['observation_end_ms'] + max_delay * HOUR_MS >= metadata['test']['entry_start_ms']:
        raise ValueError('Training observations plus maximum execution delay overlap the test entry window')
    for item in manifest['selections']:
        expected = item['parameters']
        rows = summary[(summary.window == 'test') & (summary.scenario_id == item['scenario_id'])]
        if rows.empty:
            raise ValueError(f"Missing frozen test rule {item['scenario_id']}")
        for _, row in rows.iterrows():
            for name, value in expected.items():
                actual = row[name]
                if value is None and isinstance(actual, (float, np.floating)) and np.isposinf(actual):
                    continue
                if actual != value:
                    raise ValueError(f'Rule parameters changed: {name}: {actual} != {value}')
    summary.to_csv(output / 'replay_grid_summary.csv', index=False)
    monthly.to_csv(output / 'replay_grid_monthly.csv', index=False)
    comparison_rows = []
    for item in manifest['selections']:
        rows = summary[summary.scenario_id == item['scenario_id']].copy()
        rows.insert(0, 'label', item['label'])
        comparison_rows.append(rows)
    pd.concat(comparison_rows, ignore_index=True).to_csv(output / 'replay_frozen_comparisons.csv', index=False)
    events.to_csv(output / 'replay_selected_events.csv.gz', index=False, compression={'method': 'gzip', 'mtime': 0})
    pd.concat(months, ignore_index=True).query('scenario_id in @ids').to_csv(output / 'replay_selected_monthly.csv', index=False)
    market = load_market(data_dir, min(x['entry_start_ms'] for x in metadata.values()),
                         max(x['observation_end_ms'] for x in metadata.values()))
    capacity_rows, margin_rows, detail_rows = [], [], []
    risk_cache = {}
    for window, scenario_id in product(datasets, sorted(ids)):
        members = events[(events.window == window) & (events.scenario_id == scenario_id)]
        for participation in (.01, .03, .05):
            capacities = []
            for event in members.to_dict('records'):
                cap = entry_capacity(market, event['symbol'], event['short'], event['long'],
                                     int(event['entry_decision_ts']), participation)
                capacities.append(cap['average_leg_usd_per_hour_proxy'])
                if participation == .01:
                    detail_rows.append(dict(window=window, scenario_id=scenario_id,
                                            **{k: event[k] for k in ('symbol','short','long','entry_ts','exit_ts','entry_decision_ts')}, **cap))
            capacities = np.array(capacities)
            known = np.isfinite(capacities) & (capacities > 0)
            for notional, minutes in product((100, 300, 1000, 3000), (5, 15, 30, 60, 120, 240)):
                waits = notional / capacities[known] * 60
                capacity_rows.append(dict(window=window, scenario_id=scenario_id,
                    participation=participation, average_leg_target_usd=notional, execution_window_min=minutes,
                    n=len(members), known_n=int(known.sum()),
                    fits_n=int((waits <= minutes).sum()),
                    fits_fraction_all=float((waits <= minutes).sum()/len(members)) if len(members) else math.nan,
                    fill_minutes_p50=float(np.median(waits)) if len(waits) else math.nan,
                    fill_minutes_p90=float(np.quantile(waits,.9)) if len(waits) else math.nan,
                    fill_minutes_max=float(np.max(waits)) if len(waits) else math.nan))
        for leverage, reserve, maintenance in product((1, 2, 3, 5), (0, .25, .5, 1), (.005, .02, .05)):
            results = []
            for event in members.to_dict('records'):
                key = (event['symbol'],event['short'],event['long'],int(event['entry_ts']),int(event['exit_ts']),leverage,reserve,maintenance)
                if key not in risk_cache:
                    risk_cache[key] = stress_trade(market, *key[:3], *key[3:5], leverage=leverage,
                                                   reserve_fraction=reserve, maintenance_rate=maintenance, cost_bps=36)
                results.append(risk_cache[key])
            valid = [r for r in results if r['valid']]
            adverse = [r['max_adverse_fraction']*100 for r in valid]
            margin_rows.append(dict(window=window, scenario_id=scenario_id, leverage=leverage,
                reserve_fraction=reserve, maintenance_rate=maintenance, cost_bps=36, n=len(results),
                valid_n=len(valid), invalid_n=len(results)-len(valid),
                possible_breach_n=sum(r['breached'] for r in valid),
                min_surplus_fraction=min((r['min_surplus_fraction_entry_notional'] for r in valid),default=math.nan),
                max_leg_adverse_p50_pct=float(np.median(adverse)) if adverse else math.nan,
                max_leg_adverse_p90_pct=float(np.quantile(adverse,.9)) if adverse else math.nan,
                max_leg_adverse_max_pct=max(adverse,default=math.nan)))
    pd.DataFrame(capacity_rows).to_csv(output / 'replay_capacity_grid.csv', index=False)
    pd.DataFrame(margin_rows).to_csv(output / 'replay_margin_stress.csv', index=False)
    pd.DataFrame(detail_rows).to_csv(output / 'replay_capacity_events.csv', index=False)
    archive_root = Path(data_dir)
    archive_manifest = archive_root / 'assembly_manifest.csv'
    archive_audit = archive_root / 'assembly_audit.json'
    data_provenance = None
    if archive_manifest.is_file() and archive_audit.is_file():
        audit = json.loads(archive_audit.read_text())
        manifest_hash = _digest(archive_manifest)
        if manifest_hash != audit.get('manifest_sha256'):
            raise ValueError('Corrected data archive manifest does not match its audit')
        manifest = pd.read_csv(archive_manifest)
        data_provenance = dict(assembly_manifest_sha256=manifest_hash,
                               assembly_audit_sha256=_digest(archive_audit),
                               manifest_files=len(manifest),
                               file_rows=manifest.groupby('kind').size().to_dict(),
                               data_rows=manifest.groupby('kind')['rows'].sum().to_dict(),
                               start_inclusive_ms=audit['start_inclusive_ms'],
                               quote_end_exclusive_ms=audit['quote_end_exclusive_ms'],
                               funding_end_inclusive_ms=audit['funding_end_inclusive_ms'])
    stats = dict(windows=metadata, data_provenance=data_provenance, unique_frozen_rules=len(ids), selected_event_rows=len(events),
                 summary_rows=len(summary), monthly_rows=len(monthly),
                 capacity_rows=len(capacity_rows), margin_rows=len(margin_rows),
                 margin_cache_entries=len(risk_cache),
                 capacity='Previous complete UTC day quoteUSD / 24 * participation; equal-base matching at previous fully ended hourly close; constant within-day volume and stationary execution prices assumed; not historical depth or a simulated sliced fill.',
                 margin='Independent venue wallets, equal base quantity; constant MMR 0.5/2/5%; intrahour negative funding before adverse extreme, positive after; trade-price OHLC, not mark; possible breaches are stress flags, no invented liquidation price or ADL probability.',
                 no_liquidation_adjusted_pnl='Grid profits assume both legs held to strategy exit even when margin proxy breaches; never interpret a breached row as executable at that collateral.',
                 selection='Frozen training comparisons only; full later grid retained for sensitivity disclosure, no test-window reoptimization.',
                 files_sha256={f'{w}_{name}':_digest(directory/name) for w,directory in datasets.items()
                               for name in ('rotation_summary.csv','rotation_monthly.csv',
                                             'rotation_events.csv','rotation_metadata.json')})
    (output / 'replay_analysis_metadata.json').write_text(json.dumps(_json_value(stats), indent=2, allow_nan=False)+'\n')
    print(json.dumps({k:v for k,v in stats.items() if not isinstance(v,dict)}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['freeze','analyze'])
    parser.add_argument('--train-dir', required=True)
    parser.add_argument('--test-dir')
    parser.add_argument('--data-dir')
    parser.add_argument('--output-dir', required=True)
    args = parser.parse_args()
    output = Path(args.output_dir)
    output.mkdir(parents=True, exist_ok=True)
    if args.action == 'freeze':
        freeze(args.train_dir, output)
    else:
        if not args.test_dir or not args.data_dir:
            parser.error('analyze requires --test-dir and --data-dir')
        analyze(args.train_dir,args.test_dir,args.data_dir,output)


if __name__ == '__main__':
    main()
