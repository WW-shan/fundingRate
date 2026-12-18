"""Frozen 3-entry x 5-exit interaction check using existing episode artifacts.

This compares conditional event outcomes, not a portfolio or executable replay.
Entry screens read only the decision-time basis and the matching hold forecast.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
from pathlib import Path

import numpy as np

ENTRY_RULES = ('baseline', 'gap_le_0', 'funding_covers_36_plus_gap')
EXIT_RULES = ((2, '', '25'), (4, '', '25'), (4, '50', '25'),
              (8, '', ''), (4, '', ''))
COSTS = (21, 36, 50)
SMALL_N = 30


def truth(value):
    return value is True or str(value).lower() == 'true'


def number(value):
    try:
        return float(value)
    except (ValueError, TypeError):
        return math.nan


def screen(entry_rule, signal):
    """Frozen decision-time gate; realized outcomes never enter this function."""
    if entry_rule not in ENTRY_RULES:
        raise ValueError(entry_rule)
    if entry_rule == 'baseline':
        return True
    gap = number(signal['basis_gap_bps'])
    if not truth(signal['basis_known']) or not math.isfinite(gap):
        return False
    if int(signal['basis_source_close_available_ms']) > int(signal['decision_ms']):
        raise ValueError('Basis source was unavailable at decision')
    if entry_rule == 'gap_le_0':
        return gap <= 0
    funding = number(signal['predicted_funding_bps'])
    return math.isfinite(funding) and funding >= 36 + max(0, gap)


def unique_index(rows, key):
    result = {}
    for row in rows:
        k = key(row)
        if k in result:
            raise ValueError(f'Duplicate input key: {k}')
        result[k] = row
    return result


def build_events(entry_rows, exit_rows):
    signals = unique_index(entry_rows, lambda r: (r['episode'], int(r['hold_h'])))
    exits = unique_index(exit_rows, lambda r: (r['episode'], int(r['max_hold_h']),
                                              str(r['stop_bps']), str(r['take_bps'])))
    episodes = sorted({r['episode'] for r in entry_rows})
    if {r['episode'] for r in exit_rows} != set(episodes):
        raise ValueError('Input episode universes differ')
    events = []
    for entry_rule in ENTRY_RULES:
        for hold, stop, take in EXIT_RULES:
            config = f'{entry_rule}__h{hold}_stop{stop or "none"}_take{take or "none"}'
            for episode in episodes:
                signal = signals[(episode, hold)]
                outcome = exits[(episode, hold, stop, take)]
                base = exits[(episode, hold, '', '')]
                for key in ('window', 'decision_ms', 'entry_ms', 'symbol',
                            'short_exchange', 'long_exchange'):
                    if not str(signal[key]) == str(outcome[key]) == str(base[key]):
                        raise ValueError(f'Input identity mismatch: {episode} {key}')
                # Detect joining a stale fixed-hold artifact or changed PnL basis.
                if truth(signal['strict_valid']) and truth(base['strict_valid']):
                    if not math.isclose(number(signal['gross_bps']), number(base['gross_bps']),
                                        rel_tol=1e-10, abs_tol=1e-8):
                        raise ValueError(f'Fixed-hold baseline PnL mismatch: {episode}')
                accepted = screen(entry_rule, signal)
                common_fixed = truth(signal['common_complete_all_holds'])
                paired_valid = truth(outcome['strict_valid']) and truth(base['strict_valid'])
                common = common_fixed and paired_valid
                row = {k: signal[k] for k in (
                    'window', 'episode', 'decision_ms', 'entry_ms', 'symbol',
                    'short_exchange', 'long_exchange', 'entry_apr_spread_ratio',
                    'predicted_funding_bps', 'basis_known', 'basis_gap_bps',
                    'basis_source_close_available_ms')}
                row.update(config=config, entry_rule=entry_rule, max_hold_h=hold,
                           stop_bps=stop, take_bps=take, accepted=accepted,
                           common_complete_all_holds=common_fixed,
                           exit_strict_valid=truth(outcome['strict_valid']),
                           baseline_strict_valid=truth(base['strict_valid']),
                           paired_strict_valid=paired_valid, common_eligible=common,
                           accepted_common=accepted and common,
                           exit_ms=outcome['exit_ms'], exit_reason=outcome['exit_reason'],
                           censored=truth(outcome['censored']),
                           exit_invalid_reason=outcome.get('invalid_reason', ''),
                           baseline_exit_ms=base['exit_ms'])
                for field in ('gross_bps', 'funding_bps', 'price_bps'):
                    row[field] = number(outcome.get(field))
                    row[f'baseline_{field}'] = number(base.get(field))
                for cost in COSTS:
                    row[f'net{cost}_bps'] = row['gross_bps'] - cost
                    row[f'baseline_net{cost}_bps'] = row['baseline_gross_bps'] - cost
                    row[f'exit_delta_net{cost}_bps'] = row[f'net{cost}_bps'] - row[f'baseline_net{cost}_bps']
                events.append(row)
    return events


def mean(values):
    return float(np.mean(values)) if len(values) else math.nan


def metrics(values):
    values = np.array(values, dtype=float)
    positive = values[values > 0]
    max_winner = float(max(positive)) if len(positive) else 0.0
    return dict(mean_net_bps=mean(values), median_net_bps=float(np.median(values)) if len(values) else math.nan,
                p10_net_bps=float(np.quantile(values, .1)) if len(values) else math.nan,
                cvar10_net_bps=mean(np.sort(values)[:max(1, math.ceil(len(values)*.1))]),
                win_fraction=mean(values > 0), max_winner_net_bps=max_winner,
                max_winner_share_positive_profit=max_winner / float(sum(positive)) if len(positive) else math.nan,
                mean_without_best_net_bps=mean(np.delete(values, np.argmax(values))) if len(values) > 1 else math.nan)


def summarize(events):
    rows = []
    for window, config in sorted({(r['window'], r['config']) for r in events}):
        raw = [r for r in events if (r['window'], r['config']) == (window, config)]
        common = [r for r in raw if r['common_eligible']]
        selected = [r for r in common if r['accepted']]
        fixed = [r for r in raw if r['common_complete_all_holds']]
        for cost in COSTS:
            values = [r[f'net{cost}_bps'] for r in selected]
            paired_base = [r[f'baseline_net{cost}_bps'] for r in selected]
            unfiltered_base = [r[f'baseline_net{cost}_bps'] for r in common]
            result = dict(window=window, config=config, entry_rule=raw[0]['entry_rule'],
                          max_hold_h=raw[0]['max_hold_h'], stop_bps=raw[0]['stop_bps'],
                          take_bps=raw[0]['take_bps'], cost_bps=cost,
                          raw_opportunity_n=len(raw), raw_accepted_n=sum(r['accepted'] for r in raw),
                          common_fixed_n=len(fixed), common_paired_n=len(common),
                          common_exit_invalid_n=len(fixed)-len(common),
                          common_accepted_n=len(selected), small_n=len(selected) < SMALL_N,
                          accepted_fraction_of_common=len(selected)/len(common) if common else math.nan,
                          accepted_fraction_of_raw=len(selected)/len(raw) if raw else math.nan,
                          basis_known_common_n=sum(truth(r['basis_known']) for r in common),
                          mean_funding_bps=mean([r['funding_bps'] for r in selected]),
                          mean_price_bps=mean([r['price_bps'] for r in selected]),
                          baseline_same_accepted_mean_net_bps=mean(paired_base),
                          baseline_unfiltered_common_mean_net_bps=mean(unfiltered_base),
                          entry_composition_mean_difference_bps=mean(paired_base)-mean(unfiltered_base),
                          same_accepted_exit_mean_delta_bps=mean([r[f'exit_delta_net{cost}_bps'] for r in selected]))
            result.update(metrics(values))
            result.update({f'baseline_same_accepted_{k}': v for k, v in metrics(paired_base).items() if k != 'mean_net_bps'})
            rows.append(result)
    return rows


def read_csv(path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', newline='', encoding='utf-8') as f:
        return list(csv.DictReader(f))


def write_csv(path, rows):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'wt', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact-dir', type=Path, default=Path('docs/research/artifacts'))
    args = parser.parse_args()
    directory = args.artifact_dir
    entry_path = directory/'pair_entry_basis_events.csv'
    exit_path = directory/'pair_basis_stop_events.csv.gz'
    events = build_events(read_csv(entry_path), read_csv(exit_path))
    summary = summarize(events)
    event_path = directory/'pair_combined_filters_events.csv.gz'
    summary_path = directory/'pair_combined_filters_summary.csv'
    write_csv(event_path, events)
    write_csv(summary_path, summary)
    metadata = dict(
        entry_rules=ENTRY_RULES, exit_rules=[dict(max_hold_h=h, stop_bps=s, take_bps=t) for h,s,t in EXIT_RULES],
        configuration_n=len(ENTRY_RULES)*len(EXIT_RULES), event_rows=len(events), summary_rows=len(summary),
        episode_n=len({r['episode'] for r in events}), costs_bps=COSTS, small_n_threshold=SMALL_N,
        purpose='Frozen interaction check; no threshold retuning or best-configuration selection',
        entry='matching max-hold decision-time basis and forecast; baseline accepts all; gap_le_0 requires known gap<=0; funding gate requires known gap and predicted_funding_bps>=36+max(0,gap)',
        forecast='unit-price funding forecast from visible last-settled rates and causal historical schedule, not exchange historical predicted rates or precisely equal-base settlement-price-weighted funding',
        common_cohort='fixed input common_complete_all_holds AND both rule outcome and corresponding no-stop/no-take max-hold baseline strict-valid; every raw episode retained per configuration',
        comparison='baseline_unfiltered_common uses all common episodes; baseline_same_accepted uses the identical accepted episodes. entry_composition difference changes the trade subset; same_accepted_exit delta changes exit only on identical accepted episodes. Do not interpret composition difference as a paired trade improvement.',
        pnl='equal base quantity; bps per mean single-leg entry notional; return on two unlevered legs is half; fixed 21/36/50bps cost sensitivity, not measured fills',
        concentration='largest positive net / total positive net; mean_without_best removes one largest realized outcome; CVaR10 mean worst ceil(0.1*n)',
        limitations=['Exploratory already-seen windows, correlated and possibly overlapping episodes; not independent holdout or account profit',
                     'Common-complete data observability is determined ex post, never an entry signal',
                     'Hourly synchronized-close trigger then next-open proxy assumes zero real boundary latency; no intrahour stop guarantee',
                     'No executable bid/ask, L2, capacity, partial fills, wallet occupation, margin, liquidation or ADL replay',
                     'Rejecting top1 does not select a replacement opportunity; fixed hold forecast can overstate carry if an earlier exit triggers'],
        sha256={str(path.name):sha(path) for path in (
            entry_path, exit_path, directory/'pair_entry_basis_metadata.json',
            directory/'pair_basis_stop_metadata.json', Path(__file__), event_path, summary_path)})
    (directory/'pair_combined_filters_metadata.json').write_text(json.dumps(metadata, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({k:metadata[k] for k in ('configuration_n','episode_n','event_rows','summary_rows')}, indent=2))


if __name__ == '__main__':
    main()
