"""Reproducible hourly cross-exchange funding rotation research.

This replays LAST SETTLED rates, not historical predicted funding. Both legs
hold the same base quantity. Price/funding PnL is normalized by their average
entry price (one average leg's notional); divide by two for deployed two-leg
cash return. Exact entry and exit timestamp settlements are both excluded.
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from itertools import combinations, product
import json
import math
from pathlib import Path
import sys
import time

import numpy as np

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.research.funding_replay_data import HOUR_MS, DAY_MS, funding_schedule_timestamps, load_market


@dataclass(frozen=True)
class Scenario:
    entry_apr: float = 20
    exit_apr: float = 0
    min_hold_h: int = 1
    max_hold_h: int = 72
    slots: int = 1
    distinct_symbols: bool = True
    execution_delay_h: int = 1
    exit_mode: str = 'threshold'
    confirmation_h: int = 1
    cooldown_h: int = 0
    volume_min_usd: float = 500_000
    volatility_max: float = math.inf
    basis_max_bps: float = math.inf
    basis_stop_bps: float = math.inf
    family: str = 'core'

    def validate(self):
        if self.slots not in (1, 2):
            raise ValueError('slots must be 1 or 2')
        if min(self.min_hold_h, self.max_hold_h, self.execution_delay_h, self.confirmation_h) < 1:
            raise ValueError('hold, delay, and confirmation hours must be positive')
        if self.min_hold_h > self.max_hold_h:
            raise ValueError('minimum hold cannot exceed maximum hold')
        if self.entry_apr < 0 or self.exit_apr < 0:
            raise ValueError('APR thresholds must be nonnegative ratios')


def core_scenarios():
    """3,456 structural cases; costs are evaluated separately after execution."""
    for entry, exit_apr, minimum, maximum, allocation in product(
            (5, 10, 15, 20, 30, 50, 100, 200), (0, .5, 1, 2, 5, 10),
            (1, 2, 4, 8, 12, 24), (24, 48, 72, 168), ((1, True), (2, False), (2, True))):
        yield Scenario(entry, exit_apr, minimum, maximum, *allocation)


def ablation_scenarios():
    """Single-factor changes, each around eight entry-threshold baselines."""
    for entry in (5, 10, 15, 20, 30, 50, 100, 200):
        base = Scenario(entry_apr=entry, min_hold_h=4, family='baseline')
        yield base
        for hold in (1, 2, 4, 8, 12, 24, 48, 72, 168):
            yield replace(base, min_hold_h=hold, max_hold_h=hold, exit_mode='fixed', family='fixed_hold')
        for mode in ('relative_.25', 'relative_.5', 'relative_.75', 'rank_1', 'rank_3'):
            yield replace(base, exit_mode=mode, family='exit_mode')
        for confirmation in (2, 4):
            yield replace(base, confirmation_h=confirmation, family='confirmation')
        for limit in (.2, .4, .8):
            yield replace(base, volatility_max=limit, family='volatility')
        for limit in (25, 50, 100):
            yield replace(base, basis_max_bps=limit, family='basis')
        for volume in (1_000_000, 5_000_000):
            yield replace(base, volume_min_usd=volume, family='volume')
        for cooldown in (4, 8, 24):
            yield replace(base, cooldown_h=cooldown, family='cooldown')
        for delay in (2, 4):
            yield replace(base, execution_delay_h=delay, family='execution_delay')


def interaction_scenarios():
    """3,456 filter/allocation combinations; 3,216 new execution cases.

    The family label is provenance, not a strategy parameter. Omit combinations
    already covered by core or ablation, comparing every other Scenario field.
    """
    seen = {replace(case, family='')
            for cases in (core_scenarios(), ablation_scenarios()) for case in cases}
    for entry, exit_apr, minimum, maximum, allocation, confirmation, volatility, basis, volume in product(
            (10, 20, 30, 50, 100, 200), (0, 1, 5), (1, 4), (24, 72),
            ((1, True), (2, False), (2, True)), (1, 2),
            (math.inf, .4), (math.inf, 50), (500_000, 5_000_000)):
        case = Scenario(entry_apr=entry, exit_apr=exit_apr,
                        min_hold_h=minimum, max_hold_h=maximum,
                        slots=allocation[0], distinct_symbols=allocation[1],
                        confirmation_h=confirmation, volatility_max=volatility,
                        basis_max_bps=basis, volume_min_usd=volume, family='interaction')
        identity = replace(case, family='')
        if identity not in seen:
            seen.add(identity)
            yield case


def settlement_scenarios():
    """Hold until each leg has received N post-entry settlements.

    APR thresholds retain the user's high-APR focus (1,000% to 10,000%). The
    existing hourly signal, venue-disjoint greedy allocation, and execution
    proxy stay fixed so this isolates settlement-count holding and slot count.
    """
    for entry, settlements, slots in product((10, 20, 50, 100), (1, 2, 3, 5), (1, 2)):
        yield Scenario(entry_apr=entry, exit_apr=0, min_hold_h=1, max_hold_h=168,
                       slots=slots, distinct_symbols=True, execution_delay_h=1,
                       exit_mode=f'settlement_{settlements}', confirmation_h=1,
                       family='settlement_count')


def settlement_hold_scenarios():
    """Carry through APR decay/direction flips until N settlements or max hold.

    Signal unavailability and the maximum 168-hour holding limit still exit.
    This isolates the user's proposal to keep carrying after the APR spread
    decays, rather than the default immediate direction-flip exit.
    """
    for entry, settlements, slots in product((10, 20, 50, 100), (1, 2, 3, 5), (1, 2)):
        yield Scenario(entry_apr=entry, exit_apr=0, min_hold_h=1, max_hold_h=168,
                       slots=slots, distinct_symbols=True, execution_delay_h=1,
                       exit_mode=f'settlement_hold_{settlements}', confirmation_h=1,
                       family='settlement_hold')


def settlement_risk_scenarios():
    """Carry through APR reversal but exit on signed pair-price loss.

    Stops are evaluated from the latest fully closed hourly futures candles.
    They are coarse backtest controls, not intrabar executable stop prices.
    """
    for entry, settlements, slots, stop in product(
            (10, 20, 50, 100), (1, 2, 3, 5), (1, 2), (25, 50, 100)):
        yield Scenario(entry_apr=entry, exit_apr=0, min_hold_h=1, max_hold_h=168,
                       slots=slots, distinct_symbols=True, execution_delay_h=1,
                       exit_mode=f'settlement_hold_{settlements}', confirmation_h=1,
                       basis_stop_bps=stop, family='settlement_risk')


class ReplayEngine:
    def __init__(self, market):
        self.market = market
        self.times = market['times']
        self.symbols, self.exchanges = market['symbols'], market['exchanges']
        self.apr = market['apr']
        self.pairs = list(combinations(range(len(self.exchanges)), 2))
        self.candidates = []
        self.rank_lookup = []
        self.outcome_cache = {}
        self.filter_cache = {}
        self.last_counts = {}
        self._build_rankings()

    def _build_rankings(self):
        """Keep every eligible pair. No price availability enters ranking."""
        for ti, _ in enumerate(self.times):
            rows = []
            for pi, (a, b) in enumerate(self.pairs):
                eligible = self.market['eligible'][ti, :, a] & self.market['eligible'][ti, :, b]
                si = np.flatnonzero(eligible)
                for s in si:
                    diff = float(self.apr[ti, s, a] - self.apr[ti, s, b])
                    if math.isfinite(diff):
                        short, long = (a, b) if diff >= 0 else (b, a)
                        rows.append((abs(diff), int(s), short, long, pi))
            rows.sort(key=lambda r: (-r[0], r[1], r[4]))
            self.candidates.append(rows)
            self.rank_lookup.append({(r[1], r[2], r[3]): i + 1 for i, r in enumerate(rows)})

    def _signal_filter(self, ti, candidate, scenario):
        spread, si, short, long, _ = candidate
        if scenario.confirmation_h > 1:
            start = ti - scenario.confirmation_h + 1
            if start < 0:
                return 'confirmation'
            values = self.apr[start:ti+1, si, short] - self.apr[start:ti+1, si, long]
            eligible = (self.market['eligible'][start:ti+1, si, short]
                        & self.market['eligible'][start:ti+1, si, long])
            if not np.all(eligible & np.isfinite(values) & (values >= scenario.entry_apr)):
                return 'confirmation'
        if scenario.volume_min_usd > 500_000:
            day = int(self.times[ti]) // DAY_MS * DAY_MS - DAY_MS
            for ei in (short, long):
                series = self.market.get('volumes', {}).get((self.symbols[si], self.exchanges[ei]))
                if series is None:
                    return 'volume_unknown'
                timestamps, volumes = series
                index = np.searchsorted(timestamps, day, side='right') - 1
                if index < 0 or timestamps[index] != day or volumes[index] < scenario.volume_min_usd:
                    return 'volume'
        if math.isfinite(scenario.volatility_max) or math.isfinite(scenario.basis_max_bps):
            key = (ti, si, short, long)
            if key not in self.filter_cache:
                prices, vol = [], []
                for ei in (short, long):
                    candles = self.market['candles'].get((self.symbols[si], self.exchanges[ei]), {})
                    closes = [candles.get(int(self.times[ti]) - h * HOUR_MS, [None]*5)[3] for h in range(25, 0, -1)]
                    if any(x is None or not math.isfinite(float(x)) or float(x) <= 0 for x in closes):
                        vol.append(math.nan)
                    else:
                        vol.append(float(np.std(np.diff(np.log(closes)), ddof=1) * math.sqrt(24)))
                    prices.append(candles.get(int(self.times[ti]) - HOUR_MS, [None]*5)[3])
                basis = math.nan
                if all(p is not None and math.isfinite(float(p)) and p > 0 for p in prices):
                    basis = abs(prices[0]-prices[1]) / ((prices[0]+prices[1])/2) * 10000
                self.filter_cache[key] = (vol, basis)
            vol, basis = self.filter_cache[key]
            if math.isfinite(scenario.volatility_max):
                if not all(math.isfinite(x) for x in vol):
                    return 'volatility_unknown'
                if max(vol) > scenario.volatility_max:
                    return 'volatility'
            if math.isfinite(scenario.basis_max_bps):
                if not math.isfinite(basis):
                    return 'basis_unknown'
                if basis > scenario.basis_max_bps:
                    return 'basis'
        return None

    def _both_legs_settled_n_times(self, position, decision_ts, count):
        """Require N new settlement events on each leg after the entry fill.

        Settlement timestamps are historical realized events. The exit order is
        still evaluated on the hourly decision clock and then uses the existing
        delayed-open execution proxy.
        """
        entry_ts = int(self.times[position['entry_i']]) + position['execution_delay_h'] * HOUR_MS
        for ei in (position['short'], position['long']):
            series = self.market['funding'].get((self.symbols[position['si']], self.exchanges[ei]))
            if series is None:
                return False
            stamps = series[0]
            first = np.searchsorted(stamps, entry_ts, side='right')
            last = np.searchsorted(stamps, int(decision_ts), side='right')
            if last - first < count:
                return False
        return True

    def _signed_pair_price_pnl_bps(self, position, decision_ts):
        """Mark equal-base pair price PnL from entry open to last closed hour.

        For short venue s and long venue l, pair price PnL is proportional to
        (P_s_entry - P_l_entry) - (P_s_now - P_l_now).
        """
        si = position['si']
        entry_ts = int(self.times[position['entry_i']]) + position['execution_delay_h'] * HOUR_MS
        mark_ts = int(decision_ts) - HOUR_MS
        values = []
        for ei in (position['short'], position['long']):
            candles = self.market['candles'].get((self.symbols[si], self.exchanges[ei]), {})
            entry = candles.get(entry_ts, [None]*5)[0]
            mark = candles.get(mark_ts, [None]*5)[3]
            if entry is None or mark is None:
                return math.nan
            if not math.isfinite(float(entry)) or not math.isfinite(float(mark)) or entry <= 0 or mark <= 0:
                return math.nan
            values.append((float(entry), float(mark)))
        basis_entry = values[0][0] - values[1][0]
        basis_now = values[0][1] - values[1][1]
        denominator = (values[0][0] + values[1][0]) / 2
        return (basis_entry - basis_now) / denominator * 10000

    def replay(self, scenario, entry_end_ms=None):
        scenario.validate()
        if entry_end_ms is None:
            entry_end_ms = int(self.times[-1])
        if not int(self.times[0]) <= entry_end_ms <= int(self.times[-1]):
            raise ValueError('entry_end_ms must lie inside the observation window')
        positions, events, cooldown = [], [], {}
        counts = {'raw_qualifying_candidates': 0, 'filter_rejected': 0, 'eligible_after_filter': 0, 'selected': 0}
        end_i = len(self.times) - 1
        for ti, timestamp in enumerate(self.times):
            survivors = []
            for position in positions:
                # Orders are precommitted and reserve both venues immediately.
                # A strategy exit is evaluated only once the entry has filled.
                if ti < position['fill_i']:
                    if ti == end_i:
                        events.append(self._event(position, ti, 'window_end', scenario.execution_delay_h))
                    else:
                        survivors.append(position)
                    continue
                # Both entry and exit execute after the same delay. This age
                # is the holding time if an exit is ordered at this decision.
                age = ti - position['entry_i']
                signed = float(self.apr[ti, position['si'], position['short']] - self.apr[ti, position['si'], position['long']])
                reason = None
                if not math.isfinite(signed):
                    reason = 'signal_unavailable'
                elif signed < 0 and not scenario.exit_mode.startswith('settlement_hold_'):
                    reason = 'direction_flip'
                elif age >= scenario.max_hold_h:
                    reason = 'max_hold'
                elif math.isfinite(scenario.basis_stop_bps):
                    pair_price_pnl = self._signed_pair_price_pnl_bps(position, timestamp)
                    if math.isfinite(pair_price_pnl) and pair_price_pnl <= -scenario.basis_stop_bps:
                        reason = 'basis_stop'
                if reason is None and scenario.exit_mode.startswith('settlement_'):
                    settlement_count = int(scenario.exit_mode.split('_')[-1])
                    if (age >= scenario.min_hold_h
                            and self._both_legs_settled_n_times(position, timestamp, settlement_count)):
                        reason = 'settlement_count'
                elif reason is None and age >= scenario.min_hold_h:
                    if scenario.exit_mode == 'threshold' and signed < scenario.exit_apr:
                        reason = 'spread_exit'
                    elif scenario.exit_mode.startswith('relative_') and signed < position['entry_spread'] * float(scenario.exit_mode.split('_')[1]):
                        reason = 'relative_exit'
                    elif scenario.exit_mode.startswith('rank_'):
                        rank = self.rank_lookup[ti].get((position['si'], position['short'], position['long']), math.inf)
                        if rank > int(scenario.exit_mode.split('_')[1]):
                            reason = 'rank_exit'
                if ti == end_i:
                    reason = reason or 'window_end'
                if reason:
                    event = self._event(position, ti, reason, scenario.execution_delay_h)
                    events.append(event)
                    cooldown[(position['si'], *sorted((position['short'], position['long'])))] = ti + scenario.cooldown_h
                else:
                    survivors.append(position)
            positions = survivors
            if ti == end_i or int(timestamp) > entry_end_ms:
                continue
            used_venues = {p[k] for p in positions for k in ('short', 'long')}
            used_symbols = {p['si'] for p in positions}
            for rank, candidate in enumerate(self.candidates[ti], 1):
                spread, si, short, long, pair_id = candidate
                if spread < scenario.entry_apr:
                    break
                counts['raw_qualifying_candidates'] += 1
                rejection = self._signal_filter(ti, candidate, scenario)
                if rejection:
                    counts['filter_rejected'] += 1
                    counts['rejected_' + rejection] = counts.get('rejected_' + rejection, 0) + 1
                    continue
                counts['eligible_after_filter'] += 1
                if len(positions) >= scenario.slots:
                    continue
                if short in used_venues or long in used_venues:
                    continue
                if scenario.distinct_symbols and si in used_symbols:
                    continue
                if ti < cooldown.get((si, *sorted((short, long))), -1):
                    continue
                positions.append({'entry_i': ti, 'fill_i': ti + scenario.execution_delay_h,
                                  'execution_delay_h': scenario.execution_delay_h,
                                  'si': si, 'short': short, 'long': long,
                                  'entry_spread': spread, 'entry_rank': rank, 'pair_id': pair_id})
                used_venues.update((short, long))
                used_symbols.add(si)
                counts['selected'] += 1
        self.last_counts = counts
        return events

    def _event(self, position, exit_i, reason, delay):
        si, short, long = position['si'], position['short'], position['long']
        entry_decision = int(self.times[position['entry_i']])
        exit_decision = int(self.times[exit_i])
        entry_ts, exit_ts = entry_decision + delay * HOUR_MS, exit_decision + delay * HOUR_MS
        key = (si, short, long, entry_ts, exit_ts)
        if key not in self.outcome_cache:
            self.outcome_cache[key] = self._outcome(si, short, long, entry_ts, exit_ts)
        result = dict(self.outcome_cache[key])
        result.update({'entry_decision_ts': entry_decision, 'exit_decision_ts': exit_decision,
                       'entry_ts': entry_ts, 'exit_ts': exit_ts, 'hold_h': (exit_ts-entry_ts)/HOUR_MS,
                       'symbol': self.symbols[si], 'short': self.exchanges[short], 'long': self.exchanges[long],
                       'entry_apr_spread': position['entry_spread'], 'entry_rank': position['entry_rank'],
                       'exit_reason': reason, 'window_censored': reason == 'window_end',
                       'signal_unavailable_exit': reason == 'signal_unavailable'})
        result['data_gaps_warning'] = (not result['valid'] or result['signal_unavailable_exit']
                                       or result['funding_gap_audit']
                                       or result['funding_ambiguity_audit'])
        return result

    @staticmethod
    def _funding_coverage_audit(timestamps, entry_ts, exit_ts):
        """Flag unverifiable settlement coverage without inventing cashflows.

        A gap longer than the prior observed schedule's staleness tolerance
        may be a collection gap OR a legitimate funding-interval change. It is
        an audit warning, never proof of a missing payment. Future source rows
        are used only to audit the covered segment, never to select a trade.
        """
        reasons = set()
        timestamps = funding_schedule_timestamps(timestamps)
        if not len(timestamps) or int(timestamps[0]) > entry_ts:
            reasons.add('unverified_prior_schedule')
        start = max(0, int(np.searchsorted(timestamps, entry_ts, side='right')) - 1)
        stop = int(np.searchsorted(timestamps, exit_ts, side='left'))
        for i in range(start, stop):
            segment_end = min(exit_ts, int(timestamps[i+1]) if i+1 < len(timestamps) else exit_ts)
            if segment_end <= max(entry_ts, int(timestamps[i])):
                continue
            if i == 0:
                reasons.add('unverified_prior_schedule')
                continue
            interval_h = math.floor((int(timestamps[i])-int(timestamps[i-1])) / HOUR_MS + .5)
            if not 1 <= interval_h <= 24:
                reasons.add('unverified_prior_schedule')
                continue
            expiry = int(timestamps[i]) + max(1.5*interval_h*HOUR_MS, interval_h*HOUR_MS+600_000)
            if segment_end > max(expiry, entry_ts):
                reasons.add('extended_settlement_gap')
        return sorted(reasons)

    def _outcome(self, si, short, long, entry_ts, exit_ts):
        result = {k: math.nan for k in ('price_bps', 'short_funding_bps', 'long_funding_bps',
                                       'funding_bps', 'gross_bps', 'net36_bps', 'short_max_adverse_pct',
                                       'long_max_adverse_pct', 'max_leg_adverse_pct')}
        reasons = []
        funding_audit = []
        for leg, ei in zip(('short', 'long'), (short, long)):
            series = self.market['funding'].get((self.symbols[si], self.exchanges[ei]))
            audit = ['missing_series'] if series is None else self._funding_coverage_audit(series[0], entry_ts, exit_ts)
            funding_audit.extend(leg+':'+reason for reason in audit)
        result['funding_gap_audit'] = bool(funding_audit)
        result['funding_gap_audit_reasons'] = ';'.join(funding_audit)
        funding_ambiguity = []
        for leg, ei in zip(('short', 'long'), (short, long)):
            conflicts = self.market.get('funding_conflicts', {}).get(
                (self.symbols[si], self.exchanges[ei]), np.array([], dtype=np.int64))
            if len(conflicts) and np.any((conflicts > entry_ts) & (conflicts < exit_ts)):
                funding_ambiguity.append(leg + ':same_timestamp_rate_conflict')
        result['funding_ambiguity_audit'] = bool(funding_ambiguity)
        result['funding_ambiguity_audit_reasons'] = ';'.join(funding_ambiguity)
        if funding_ambiguity:
            reasons.append('ambiguous_funding_rate')
        paths, entry, exit_prices = [], [], []
        for ei in (short, long):
            candles = self.market['candles'].get((self.symbols[si], self.exchanges[ei]), {})
            paths.append(candles)
            for ts, target, label in ((entry_ts, entry, 'entry'), (exit_ts, exit_prices, 'exit')):
                value = candles.get(ts, [None]*5)[0]
                if value is None or not math.isfinite(float(value)) or value <= 0:
                    reasons.append('missing_' + label + '_price')
                    target.append(math.nan)
                else:
                    target.append(float(value))
        if all(math.isfinite(p) for p in entry + exit_prices):
            denominator = sum(entry)/2
            result['price_bps'] = (entry[0]-exit_prices[0] + exit_prices[1]-entry[1])/denominator*10000
            for leg, (ei, candles) in enumerate(zip((short, long), paths)):
                series = self.market['funding'].get((self.symbols[si], self.exchanges[ei]))
                funding_amount = 0.0
                if series is None:
                    reasons.append('missing_funding_series')
                else:
                    timestamps, rates = series
                    first = np.searchsorted(timestamps, entry_ts, side='right')
                    last = np.searchsorted(timestamps, exit_ts, side='left')
                    for event_ts, rate in zip(timestamps[first:last], rates[first:last]):
                        # Latest FULLY ENDED hourly candle. For 02:00:00.001,
                        # 01:00 close is known; 02:00 close would look forward.
                        close_ts = (int(event_ts)//HOUR_MS - 1)*HOUR_MS
                        mark = candles.get(close_ts, [None]*5)[3]
                        if mark is None or not math.isfinite(float(mark)) or mark <= 0:
                            reasons.append('missing_settlement_price')
                            continue
                        funding_amount += float(rate)*float(mark)
                result[('short_funding_bps', 'long_funding_bps')[leg]] = funding_amount/denominator*10000*(1 if leg == 0 else -1)
                adverse = []
                for ts in range(entry_ts, exit_ts, HOUR_MS):
                    bar = candles.get(ts)
                    if bar is None or any(not math.isfinite(float(bar[k])) or bar[k] <= 0 for k in (1, 2)):
                        reasons.append('missing_path_price')
                        continue
                    adverse.append(max(0, (bar[1]-entry[leg])/entry[leg] if leg == 0 else (entry[leg]-bar[2])/entry[leg]))
                # The actual exit open can be worse than the preceding bar.
                adverse.append(max(0, (exit_prices[leg]-entry[leg])/entry[leg] if leg == 0 else (entry[leg]-exit_prices[leg])/entry[leg]))
                result[('short_max_adverse_pct','long_max_adverse_pct')[leg]] = max(adverse, default=0)*100
            result['funding_bps'] = result['short_funding_bps'] + result['long_funding_bps']
            result['gross_bps'] = result['price_bps'] + result['funding_bps']
            result['net36_bps'] = result['gross_bps'] - 36
            result['max_leg_adverse_pct'] = max(result['short_max_adverse_pct'], result['long_max_adverse_pct'])
        result['valid'] = not reasons
        result['invalid_reason'] = ';'.join(sorted(set(reasons)))
        return result


def summarize(events, scenario, cost_bps, hours, counts):
    valid = [e for e in events if e['valid']]
    values = np.array([e['gross_bps'] - cost_bps for e in valid])
    capital_hours = sum(e['hold_h'] for e in events)
    summary = asdict(scenario) | dict(cost_bps=cost_bps, n=len(events), valid_n=len(valid),
                                    invalid_n=len(events)-len(valid), complete=len(events)==len(valid),
                                    censored_n=sum(e['window_censored'] for e in events),
                                    completed_n=sum(not e['window_censored'] for e in events),
                                    has_entry_exit_hysteresis=scenario.entry_apr>scenario.exit_apr, **counts)
    summary.update(
        signal_unavailable_exit_n=sum(e.get('signal_unavailable_exit', e.get('exit_reason')=='signal_unavailable') for e in events),
        funding_gap_audit_n=sum(e.get('funding_gap_audit', False) for e in events),
        funding_ambiguity_audit_n=sum(e.get('funding_ambiguity_audit', False) for e in events),
        price_coverage_invalid_n=sum(any('price' in reason for reason in e.get('invalid_reason','').split(';')) for e in events),
        funding_series_invalid_n=sum('missing_funding_series' in e.get('invalid_reason','').split(';') for e in events),
        execution_class='next_hour_open_proxy' if scenario.execution_delay_h==1 else 'precommitted_order_sensitivity')
    summary['data_gaps_warning'] = bool(summary['invalid_n'] or summary['signal_unavailable_exit_n']
                                        or summary['funding_gap_audit_n']
                                        or summary['funding_ambiguity_audit_n'])
    for label in ('mean_bps','median_bps','p10_bps','p90_bps','worst_bps','best_bps','sum_bps','mean_drop_best_bps','cvar10_bps'):
        summary[label] = math.nan
    if len(values):
        summary.update(mean_bps=float(values.mean()), median_bps=float(np.median(values)),
                       p10_bps=float(np.quantile(values,.1)), p90_bps=float(np.quantile(values,.9)),
                       worst_bps=float(values.min()), best_bps=float(values.max()), sum_bps=float(values.sum()),
                       mean_drop_best_bps=float((values.sum()-values.max())/(len(values)-1)) if len(values)>1 else math.nan,
                       cvar10_bps=float(np.sort(values)[:max(1, math.ceil(len(values)*.1))].mean()),
                       funding_mean_bps=float(np.mean([e['funding_bps'] for e in valid])),
                       price_mean_bps=float(np.mean([e['price_bps'] for e in valid])))
    summary.update(capital_time_hours=capital_hours, avg_active_slots=capital_hours/max(hours,1),
                   per_reserved_slot_sum_bps=summary['sum_bps']/scenario.slots,
                   deployed_two_leg_cash_return_bps=summary['sum_bps']/(2*scenario.slots),
                   five_venue_prefunded_return_bps=summary['sum_bps']/5,
                   return_per_active_leg_notional_hour_bps=summary['sum_bps']/capital_hours if capital_hours else math.nan)
    completed = [e for e in events if not e['window_censored']]
    summary['completed_sum_bps'] = sum(e['gross_bps']-cost_bps for e in completed) if all(e['valid'] for e in completed) else math.nan
    summary['censored_sum_bps'] = sum(e['gross_bps']-cost_bps for e in events if e['window_censored'] and e['valid'])
    # Group simultaneous closes: arbitrary order of two leg-pair realizations
    # must not invent an intratimestamp peak or drawdown. This is NOT MTM DD.
    realized = {}
    for event in valid:
        realized[event['exit_ts']] = realized.get(event['exit_ts'],0) + event['gross_bps']-cost_bps
    cumulative, peak, drawdown = 0., 0., 0.
    for ts in sorted(realized):
        cumulative += realized[ts]
        peak = max(peak,cumulative)
        drawdown = max(drawdown,peak-cumulative)
    summary['realized_max_drawdown_bps'] = drawdown if summary['complete'] else math.nan
    if not summary['complete']:
        # Preserve valid-subset diagnostics, never rank an incomplete run as a
        # full strategy return. Invalid selected candidates are never replaced.
        summary['valid_subset_sum_bps'] = summary['sum_bps']
        for label in ('sum_bps','per_reserved_slot_sum_bps','deployed_two_leg_cash_return_bps',
                      'five_venue_prefunded_return_bps','return_per_active_leg_notional_hour_bps'):
            summary[label] = math.nan
    return summary


def monthly_summary(events, cost_bps):
    """Attribute whole trades to their entry month, not cashflow month."""
    groups = {}
    for event in events:
        month = datetime.fromtimestamp(event['entry_ts']/1000,tz=timezone.utc).strftime('%Y-%m')
        groups.setdefault(month,[]).append(event)
    rows = []
    for month, members in sorted(groups.items()):
        values = [e['gross_bps']-cost_bps for e in members if e['valid']]
        complete = len(values)==len(members)
        rows.append(dict(entry_month=month,n=len(members),valid_n=len(values),invalid_n=len(members)-len(values),
                         censored_n=sum(e['window_censored'] for e in members),complete=complete,
                         sum_bps=sum(values) if complete else math.nan,valid_subset_sum_bps=sum(values),
                         mean_bps=float(np.mean(values)) if values else math.nan,
                         median_bps=float(np.median(values)) if values else math.nan))
    return rows


def _iso_ms(value):
    parsed = datetime.fromisoformat(value.replace('Z','+00:00'))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp()*1000)


def _write_rows(path, rows):
    keys = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('w',newline='',encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=keys)
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--start', default='2026-09-19T00:00:00Z')
    parser.add_argument('--entry-end', help='inclusive last entry-decision time; defaults to --end')
    parser.add_argument('--end', default='2026-12-17T16:00:00Z',
                        help='inclusive last position-management decision; execution prices must extend beyond it')
    parser.add_argument('--mode', choices=('core','ablation','interaction','settlement','settlement_hold','settlement_risk','all'), default='core')
    parser.add_argument('--limit', type=int, help='smoke-test only: first N scenarios')
    args = parser.parse_args(argv)
    start_ms, end_ms = _iso_ms(args.start), _iso_ms(args.end)
    entry_end_ms = _iso_ms(args.entry_end) if args.entry_end else end_ms
    if any(ts % HOUR_MS for ts in (start_ms, entry_end_ms, end_ms)):
        parser.error('start, entry-end, and end must be exact hourly timestamps')
    if not start_ms <= entry_end_ms <= end_ms:
        parser.error('require start <= entry-end <= end')
    start = time.monotonic()
    output = Path(args.output_dir)
    output.mkdir(parents=True,exist_ok=True)
    market = load_market(args.data_dir, start_ms, end_ms)
    engine = ReplayEngine(market)
    cases = []
    if args.mode in ('core','all'):
        cases.extend(core_scenarios())
    if args.mode in ('ablation','all'):
        cases.extend(ablation_scenarios())
    if args.mode in ('interaction','all'):
        cases.extend(interaction_scenarios())
    if args.mode in ('settlement','all'):
        cases.extend(settlement_scenarios())
    if args.mode in ('settlement_hold','all'):
        cases.extend(settlement_hold_scenarios())
    if args.mode in ('settlement_risk','all'):
        cases.extend(settlement_risk_scenarios())
    if args.limit is not None:
        cases = cases[:args.limit]
    summaries, monthly = [], []
    event_path = output/'rotation_events.csv'
    event_writer = None
    with event_path.open('w',newline='',encoding='utf-8') as f:
        for index, case in enumerate(cases):
            case_id = f'{case.family}_{index:05d}'
            events = engine.replay(case, entry_end_ms=entry_end_ms)
            for event in events:
                row = dict(scenario_id=case_id,**asdict(case),**event)
                if event_writer is None:
                    event_writer=csv.DictWriter(f,fieldnames=list(row))
                    event_writer.writeheader()
                event_writer.writerow(row)
            costs = (21,36,50) if case.family in ('core','interaction','settlement_count','settlement_hold','settlement_risk') else (36,)
            for cost in costs:
                summaries.append(dict(scenario_id=case_id,**summarize(events,case,cost,
                                      (int(market['times'][-1])-int(market['times'][0]))/HOUR_MS,engine.last_counts)))
                monthly.extend(dict(scenario_id=case_id,cost_bps=cost,**row) for row in monthly_summary(events,cost))
            if (index+1)%100==0:
                print(f'{index+1}/{len(cases)} scenarios in {time.monotonic()-start:.1f}s',flush=True)
    _write_rows(output/'rotation_summary.csv',summaries)
    _write_rows(output/'rotation_monthly.csv',monthly)
    metadata = dict(market['metadata'], scenarios=len(cases), summary_rows=len(summaries),
                    entry_start_ms=start_ms, entry_end_ms=entry_end_ms, observation_end_ms=end_ms,
                    entry_window='inclusive entry decisions from start through entry-end; final observation decision never opens a new trade',
                    observation_window='after entry-end, existing positions remain managed by the same rules until end; only still-open tails are window_end censored',
                    outcome_cache_entries=len(engine.outcome_cache), elapsed_seconds=time.monotonic()-start,
                    rule='full market hourly signed APR, greedy rank allocation; exits before new entries; completely disjoint venues',
                    execution='all orders at decision + execution_delay_h hourly open; simultaneous paired fills assumed; pending entries reserve venues and cannot receive strategy exit decisions before entry fills; no cancellations',
                    turnover='exit decision frees venues for a contingent replacement entry at that SAME decision; both execute at the same future timestamp, close then open, with no capital transfer latency or partial fills',
                    holding_time='execution-to-execution hours; at exit decision, projected holding time equals exit_decision-entry_decision because entry and exit share the same delay; no strategy exits before entry fill',
                    delayed_orders='delay>1 cases are precommitted-order sensitivity only, excluded from primary next-hour-open interpretation; administrative window_end can schedule the final censoring close of a still-pending order',
                    execution_buffer='source candles are not truncated by end; required through end + the largest scenario execution delay',
                    funding='entry_ts < settlement_ts < exit_ts; q times previous fully ended hour close proxy, not actual mark',
                    pnl='equal base q; denominator q*(short_entry+long_entry)/2; bps are single-average-leg notional',
                    capital='two-leg deployed cash=2*N*slots; five-venue pre-fund proxy=5*N; no leverage or margin buffer model',
                    prices='missing entry, exit, funding-close or path candle invalidates selected event and full run; never substitute lower rank',
                    signal_gaps='signal_unavailable is a legitimate stale/unavailable-signal exit, not an invalid price cashflow event; counted separately with data_gaps_warning',
                    funding_coverage='funding_gap_audit flags unknown prior schedule or a settlement gap beyond prior interval staleness tolerance; may be interval changes or collection gaps; no missing payment is invented; complete means archived-price cashflows calculable, not proven gap-free history',
                    threshold='threshold mode exits below cutoff; negative signed spread exits immediately except settlement_hold, which continues through negative spread; unavailable signals and max holding time still exit in both settlement modes',
                    drawdown='realized only, grouped by exit timestamp; not a mark-to-market equity drawdown',
                    monthly='whole trade attributed to entry month, not settlement cashflow month',
                    censoring='window_end forces next-open exit; censored_n/sum and completed_n/sum are separately reported',
                    grid_hysteresis='exit>=entry sensitivity cases retained but has_entry_exit_hysteresis=False; exclude from primary selection',
                    limitations=['settled funding signal is not predicted funding', 'no historical book or ADL',
                                 'hourly trade-price OHLCV is not funding mark price', 'costs are exogenous round-trip bps',
                                 'no liquidation or market impact execution simulation', 'window_end exits are censored'])
    (output/'rotation_metadata.json').write_text(json.dumps(metadata,indent=2,allow_nan=False)+'\n',encoding='utf-8')
    print(json.dumps(dict(scenarios=len(cases),summary_rows=len(summaries),output_dir=str(output),elapsed_seconds=metadata['elapsed_seconds']),indent=2))


if __name__ == '__main__':
    main()
