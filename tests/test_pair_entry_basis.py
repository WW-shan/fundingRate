"""Causality, direction, fixed thresholds and cohort checks for basis screens."""
import copy
import math

import pytest

from scripts.research.analyze_pair_entry_basis import (
    RULES, causal_basis, enrich, metrics, screen, summarize,
)
from scripts.research.funding_replay_data import HOUR_MS


def event(**changes):
    row = dict(window='train', episode='a', decision_ms=2*HOUR_MS,
               hold_h=1, symbol='X', short_exchange='S', long_exchange='L',
               predicted_funding_bps=40, common_complete_all_holds=True,
               funding_bps=60, price_bps=-10, strict_valid=True)
    row.update(changes)
    return row


def candles(short=100, long=101):
    return {('X', 'S'): {HOUR_MS: [500, 600, 50, short, 1],
                         2*HOUR_MS: [900, 900, 900, 900, 1],
                         3*HOUR_MS: [999, 999, 999, 999, 1]},
            ('X', 'L'): {HOUR_MS: [200, 300, 20, long, 1],
                         2*HOUR_MS: [10, 10, 10, 10, 1],
                         3*HOUR_MS: [1, 1, 1, 1, 1]}}


def test_screen_uses_previous_completed_close_not_next_entry_or_open():
    prices = candles()
    basis = causal_basis(event(), prices)
    assert basis['basis_gap_bps'] == pytest.approx(1/100.5*10000)
    assert basis['basis_source_candle_open_ms'] == HOUR_MS
    assert basis['basis_source_close_available_ms'] == 2*HOUR_MS
    other = copy.deepcopy(prices)
    for series in other.values():
        for ts, candle in series.items():
            if ts >= 2*HOUR_MS:
                candle[:] = [1234]*5
            else:
                candle[0] = 321
    assert basis == causal_basis(event(), other)


@pytest.mark.parametrize('missing', [None, 0, -1, math.nan, math.inf])
def test_missing_or_invalid_prior_close_is_not_forward_filled(missing):
    prices = candles()
    if missing is None:
        del prices[('X', 'L')][HOUR_MS]
    else:
        prices[('X', 'L')][HOUR_MS][3] = missing
    row = enrich([event()], prices)[0]
    assert row['basis_known'] is False
    assert row['accept_baseline'] is True
    assert all(row[f'accept_{rule}'] is False for rule in RULES[1:])


def test_direction_threshold_and_forecast_gate_are_frozen():
    assert screen('gap_le_0', 0, 0, True)
    assert screen('gap_le_0', -100, 0, True)
    assert not screen('gap_le_0', 1, 1000, True)
    assert screen('gap_le_25', 25, 0, True)
    assert not screen('gap_le_25', 25.01, 1000, True)
    assert screen('gap_le_50', 50, 0, True)
    assert not screen('gap_le_50', 50.01, 1000, True)
    assert screen('funding_covers_36_plus_gap', 25, 61, True)
    assert not screen('funding_covers_36_plus_gap', 25, 60.99, True)
    assert screen('funding_covers_36_plus_gap', -100, 36, True)
    assert not screen('funding_covers_36_plus_gap', -100, 35.99, True)
    assert not screen('funding_covers_36_plus_gap', 0, math.nan, True)


def test_summary_preserves_common_cohort_and_does_not_replace_rejected_top1():
    # Identical basis across holds, horizon-specific funding projection allowed.
    rows = [event(episode='a', hold_h=1, predicted_funding_bps=35),
            event(episode='a', hold_h=2, predicted_funding_bps=40),
            event(episode='b', hold_h=1, common_complete_all_holds=False,
                  funding_bps=99999),
            event(episode='b', hold_h=2, common_complete_all_holds=False,
                  funding_bps=99999)]
    output = summarize(enrich(rows, candles(100, 100)))
    def cell(hold, rule, cost):
        return next(r for r in output if r['hold_h'] == hold and r['rule'] == rule
                    and r['cost_bps'] == cost)
    first = cell(1, 'funding_covers_36_plus_gap', 36)
    assert first['n'] == 0
    assert first['raw_top1_opportunities'] == 2
    assert first['common_complete_opportunities'] == 1
    for cost in (21, 36, 50):
        second = cell(2, 'funding_covers_36_plus_gap', cost)
        assert second['n'] == 1
        assert second['mean_net_bps'] == 50-cost
        assert second['mean_funding_bps'] == 60
        assert second['mean_price_bps'] == -10
        assert second['accepted_fraction_of_raw'] == .5
        assert second['small_n'] is True


def test_enrichment_retains_original_invalid_flags_and_every_row():
    rows = [event(strict_valid=False, common_complete_all_holds=False,
                  invalid_reason='original reason')]
    output = enrich(rows, candles())
    assert len(output) == 1
    for field, value in rows[0].items():
        assert output[0][field] == value


def test_tail_statistics_and_concentration_do_not_hide_negative_total():
    rows = [event(funding_bps=0, price_bps=0) for _ in range(9)]
    rows.append(event(funding_bps=0, price_bps=100))
    values = metrics(rows, 36)
    assert values['mean_net_bps'] == -26
    assert values['net_win_fraction'] == .1
    assert values['net_p10_bps'] == -36
    assert values['net_cvar10_bps'] == -36
    assert values['max_winner_net_bps'] == 64
    assert values['max_winner_share_positive_profit'] == 1
    assert math.isnan(values['max_winner_over_net_sum'])
