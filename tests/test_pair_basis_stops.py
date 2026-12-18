from scripts.research.analyze_pair_basis_stops import (
    evaluate_episode, locate_exit, signed_component_bps,
)
from scripts.research.funding_replay_data import HOUR_MS


def test_signed_pair_component_has_adverse_and_favorable_directions():
    assert signed_component_bps(101, 99, 100, 100) == -200
    assert signed_component_bps(99, 101, 100, 100) == 200


def test_synchronous_common_market_volatility_does_not_trigger_basis_exit():
    h = HOUR_MS
    candles = {h: [100, 150, 50, 120, 1], 2*h: [120, 180, 60, 80, 1]}
    result = locate_exit(candles, candles, h, 100, 100, 3*h, 25, 25)
    assert result == (3*h, 'time', None, True)


def test_close_threshold_is_observed_and_executed_at_next_open_boundary():
    h = HOUR_MS
    candles_short = {h: [102, 103, 101, 102, 1]}
    candles_long = {h: [100, 101, 99, 100, 1]}
    result = locate_exit(candles_short, candles_long, h, 100, 100, h + 2*h, 100, 100)
    assert result == (2*h, 'stop_close_next_open', -200, True)


def test_future_bars_cannot_change_earlier_close_exit():
    h = HOUR_MS
    short = {h: [100, 101, 99, 98, 1], 2*h: [98, 200, 1, 200, 1]}
    long = {h: [100, 101, 99, 100, 1], 2*h: [100, 300, 1, 1, 1]}
    first = locate_exit(short, long, h, 100, 100, 4*h, 100, 100)
    short[2*h] = [98, 1000, 1, 1, 1]
    long.clear()
    long[h] = [100, 101, 99, 100, 1]
    assert first == (2*h, 'take_close_next_open', 200, True)
    assert locate_exit(short, long, h, 100, 100, 4*h, 100, 100) == first


def test_open_crossing_without_close_crossing_does_not_trigger():
    h = HOUR_MS
    short = {h: [102, 103, 99, 100, 1]}
    long = {h: [100, 101, 99, 100, 1]}
    assert locate_exit(short, long, h, 100, 100, 2*h, 100, 100) == (2*h, 'time', None, True)


def test_no_trigger_uses_fixed_exit_and_missing_bar_censors():
    h = HOUR_MS
    quiet = [100, 100.1, 99.9, 100, 1]
    candles = {h: quiet, h+h: quiet}
    assert locate_exit(candles, candles, h, 100, 100, h+2*h, 100, 100)[0:2] == (h+2*h, 'time')
    assert locate_exit({h: quiet}, {h: quiet}, h, 100, 100, h+2*h, 100, 100) == (None, 'missing_trigger_bar', None, False)


def test_missing_trigger_bar_remains_censored_in_episode_output():
    h = HOUR_MS
    quiet = [100, 100.1, 99.9, 100, 1]
    market = {'candles': {('A', 'short'): {h: quiet}, ('A', 'long'): {h: quiet}}}
    episode = {'si': 0, 'short': 0, 'long': 1, 'entry_ms': h,
               'symbol': 'A', 'short_exchange': 'short', 'long_exchange': 'long'}
    row = evaluate_episode(None, market, episode, 2, 100, 100)
    assert row['strict_valid'] is False
    assert row['censored'] is True
    assert row['invalid_reason'] == 'missing_trigger_bar'
    assert row['exit_ms'] == ''
