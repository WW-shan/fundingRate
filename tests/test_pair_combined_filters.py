import math

import pytest

from scripts.research.analyze_pair_combined_filters import (
    EXIT_RULES, build_events, metrics, screen, summarize,
)


def inputs():
    entries, exits = [], []
    for episode, gap, common in [('a', -10, True), ('b', 20, True), ('missing', -10, False)]:
        identity = dict(window='train', episode=episode, decision_ms=0, entry_ms=3600000,
                        symbol='COIN', short_exchange='S', long_exchange='L')
        for hold in (2, 4, 8):
            base_gross = 100 if episode == 'a' else -50
            entries.append(dict(identity, hold_h=hold, strict_valid=True,
                                common_complete_all_holds=common, entry_apr_spread_ratio=20,
                                predicted_funding_bps=0 if hold == 2 else 100,
                                basis_known=True, basis_gap_bps=gap,
                                basis_source_close_available_ms=0, gross_bps=base_gross))
            for stop, take in {('', ''), *((s, t) for h, s, t in EXIT_RULES if h == hold)}:
                extra = 10 if take else 0
                exits.append(dict(identity, max_hold_h=hold, stop_bps=stop, take_bps=take,
                                  strict_valid=True, exit_ms=(hold+1)*3600000, exit_reason='time',
                                  censored=False, gross_bps=base_gross+extra,
                                  funding_bps=20, price_bps=base_gross+extra-20))
    return entries, exits


def test_matching_horizon_signal_is_used_and_all_episodes_retained():
    events = build_events(*inputs())
    assert len(events) == 3*15
    gate2 = [r for r in events if r['entry_rule'] == 'funding_covers_36_plus_gap' and r['max_hold_h'] == 2]
    gate4 = [r for r in events if r['entry_rule'] == 'funding_covers_36_plus_gap' and r['max_hold_h'] == 4]
    assert not any(r['accepted'] for r in gate2)
    assert all(r['accepted'] for r in gate4)
    missing = [r for r in events if r['episode'] == 'missing']
    assert len(missing) == 15
    assert not any(r['accepted_common'] for r in missing)


def test_entry_screen_is_unchanged_by_realized_outcomes_and_cost_is_frozen():
    signal = dict(basis_known=True, basis_gap_bps=10, predicted_funding_bps=46,
                  basis_source_close_available_ms=0, decision_ms=0, gross_bps=-10000)
    assert screen('funding_covers_36_plus_gap', signal)
    signal.update(gross_bps=10000, funding_bps=-10000, price_bps=20000)
    assert screen('funding_covers_36_plus_gap', signal)
    signal['predicted_funding_bps'] = 45.99
    assert not screen('funding_covers_36_plus_gap', signal)


def test_future_basis_is_rejected_and_unknown_baseline_is_allowed():
    signal = dict(basis_known=True, basis_gap_bps=-1, predicted_funding_bps=100,
                  basis_source_close_available_ms=1, decision_ms=0)
    with pytest.raises(ValueError, match='unavailable'):
        screen('gap_le_0', signal)
    signal['basis_known'] = False
    assert screen('baseline', signal)
    assert not screen('gap_le_0', signal)


def test_same_accepted_exit_delta_is_distinct_from_entry_composition():
    summary = summarize(build_events(*inputs()))
    row = next(r for r in summary if r['entry_rule'] == 'gap_le_0' and
               r['max_hold_h'] == 2 and r['cost_bps'] == 36)
    assert row['raw_opportunity_n'] == 3
    assert row['common_paired_n'] == 2
    assert row['common_accepted_n'] == 1
    assert row['accepted_fraction_of_common'] == .5
    assert row['baseline_unfiltered_common_mean_net_bps'] == -11
    assert row['baseline_same_accepted_mean_net_bps'] == 64
    assert row['entry_composition_mean_difference_bps'] == 75
    assert row['same_accepted_exit_mean_delta_bps'] == 10
    assert row['mean_net_bps'] == 74
    assert row['small_n']


def test_invalid_exit_is_retained_and_excluded_from_common_pair():
    entry, exits = inputs()
    target = next(r for r in exits if r['episode'] == 'a' and
                  r['max_hold_h'] == 4 and r['stop_bps'] == '50')
    target.update(strict_valid=False, censored=True)
    events = build_events(entry, exits)
    selected = [r for r in events if r['episode'] == 'a' and
                r['max_hold_h'] == 4 and r['stop_bps'] == '50']
    assert len(selected) == 3
    assert all(r['censored'] and not r['common_eligible'] for r in selected)


def test_duplicate_or_mismatched_input_is_not_silently_joined():
    entry, exits = inputs()
    with pytest.raises(ValueError, match='Duplicate'):
        build_events(entry+[entry[0]], exits)
    entry[0]['gross_bps'] += 1
    with pytest.raises(ValueError, match='PnL mismatch'):
        build_events(entry, exits)


def test_concentration_and_remove_best_metrics_include_losses():
    result = metrics([100, 50, -200])
    assert result['max_winner_share_positive_profit'] == 2/3
    assert result['mean_without_best_net_bps'] == -75
    assert result['cvar10_net_bps'] == -200
    assert math.isnan(metrics([])['mean_net_bps'])
    assert math.isnan(metrics([100])['mean_without_best_net_bps'])
