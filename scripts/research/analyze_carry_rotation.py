"""Hourly disjoint-venue rotation using causal settlement forecasts and signed basis."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
from dataclasses import dataclass
from functools import lru_cache
from itertools import product
from pathlib import Path

import numpy as np

if __package__:
    from .analyze_pair_next_funding import WINDOWS, ms, write_csv
    from .funding_replay_data import HOUR_MS as H, _online_funding_interval_hours, load_market
    from .replay_rotation import ReplayEngine
else:
    from analyze_pair_next_funding import WINDOWS, ms, write_csv
    from funding_replay_data import HOUR_MS as H, _online_funding_interval_hours, load_market
    from replay_rotation import ReplayEngine


PERIODS = {
    'train': WINDOWS['train'],
    'bridge_seen': ('2026-11-24T06:00:00Z', '2026-11-30T14:00:00Z'),
    'test_seen': WINDOWS['test_seen'],
}
ENTRIES = ('apr', 'top_cover', 'first_cover', 'best_net', 'half_net', 'favorable')
EXITS = ('fixed', 'apr500', 'cash', 'rotate', 'rotate36')
ALLOCATIONS = ('single', 'two', 'two_distinct')
COST = 36


@dataclass(frozen=True)
class Quote:
    key: tuple[int, int, int]  # symbol, short, long indices
    apr: float
    rank: int
    gap: float
    forecast: float

    def edge(self, rule):
        discount = 0.5 if rule == 'half_net' else 1
        return discount * self.forecast - max(self.gap, 0) - COST


@dataclass
class Position:
    quote: Quote
    decision: int
    release: int | None = None


def compatible(key, active, distinct):
    return all(not (set(key[1:]) & set(p.quote.key[1:]))
               and (not distinct or key[0] != p.quote.key[0]) for p in active)


def choose(quotes, rule, active, distinct, used):
    """Pick a compatible pair. top_cover explicitly forbids fallback."""
    for q in quotes:
        if q.key in used or not compatible(q.key, active, distinct):
            continue
        if rule == 'apr':
            return q
        if rule == 'favorable':
            if q.gap <= 0:
                return q
        elif math.isfinite(q.gap) and q.edge(rule) >= 0:
            return q
        if rule == 'top_cover':
            return None
    return None


def rotation_horizons(age, max_hold):
    """Return incumbent/candidate comparison hours within the incumbent cap."""
    remaining = max_hold - age
    if remaining <= 1:
        return None
    return remaining, remaining - 1


def projected_count(last_ms, step_h, start, end, include_start):
    """Snap schedule jitter to hourly boundaries. An incumbent owns the start tick."""
    tick = ((last_ms + H // 2) // H) * H
    step = int(step_h) * H
    first = tick + max(1, (start - tick + step - int(include_start)) // step) * step
    return max(0, (end - first + step - 1) // step)


class Rotation(ReplayEngine):
    def _build_rankings(self):
        # Discard subthreshold rows only after applying point-in-time eligibility.
        self.candidates = [[] for _ in self.times]
        for a, b in self.pairs:
            spreads = self.apr[:, :, a] - self.apr[:, :, b]
            valid = self.market['eligible'][:, :, a] & self.market['eligible'][:, :, b]
            for ti, si in np.argwhere(valid & (np.abs(spreads) >= 10)):
                value = float(spreads[ti, si])
                key = (int(si), a, b) if value >= 0 else (int(si), b, a)
                self.candidates[ti].append((abs(value), key))
        for rows in self.candidates:
            rows.sort(key=lambda x: (-x[0], x[1][0], sorted(x[1][1:])))

    def leg(self, si, ei):
        return self.symbols[si], self.exchanges[ei]

    @lru_cache(None)
    def intervals(self, leg):
        return _online_funding_interval_hours(self.market['funding'][leg][0])

    @lru_cache(None)
    def forecast(self, ti, key, delay, hold, incumbent=False):
        # The APR array expires stale rows. Indexing intervals at the last
        # visible event is causal even though the interval vector is cached.
        si, short, long = key
        t = int(self.times[ti])
        start = t + delay * H
        result = 0.0
        for sign, ei in ((1, short), (-1, long)):
            if not math.isfinite(self.apr[ti, si, ei]):
                return math.nan
            leg = self.leg(si, ei)
            stamps, rates = self.market['funding'][leg]
            i = int(np.searchsorted(stamps, t, side='right')) - 1
            count = projected_count(int(stamps[i]), self.intervals(leg)[i], start,
                                    start + hold * H, incumbent)
            result += sign * float(rates[i]) * count * 10000
        return result

    @lru_cache(None)
    def quotes(self, ti, hold, sorting):
        result = []
        t = int(self.times[ti])
        for rank, (spread, key) in enumerate(self.candidates[ti], 1):
            si, s, l = key
            closes = [self.market['candles'].get(self.leg(si, ei), {}).get(t-H)
                      for ei in (s, l)]
            gap = math.nan
            if all(bar and math.isfinite(bar[3]) and bar[3] > 0 for bar in closes):
                ps, pl = (bar[3] for bar in closes)
                gap = (pl-ps) * 20000 / (pl+ps)
            result.append(Quote(key, spread, rank, gap, self.forecast(ti, key, 1, hold)))
        if sorting in ('best_net', 'half_net'):
            result.sort(key=lambda q: -q.edge(sorting) if math.isfinite(q.gap) else math.inf)
        return result

    def outcome(self, p, ti, reason):
        si, short, long = p.quote.key
        row = self._event(dict(si=si, short=short, long=long, entry_i=p.decision,
                               entry_spread=p.quote.apr, entry_rank=p.quote.rank), ti, reason, 1)
        row['gap_bps'] = p.quote.gap
        row['forecast_bps'] = p.quote.forecast
        row['strict'] = row['valid'] and not row['funding_gap_audit'] and not row['funding_ambiguity_audit']
        return row

    def simulate(self, start, end, rule, mode, hold, allocation):
        distinct = allocation == 'two_distinct'
        slots = 1 if allocation == 'single' else 2
        active, events, used = [], [], set()
        sorting = rule if rule in ('best_net', 'half_net') else 'apr'
        for ti in range(start, end + hold + 1):
            # A closing pair still owns its venues at the decision that ordered
            # its exit. Only the next scan can select a replacement.
            active = [p for p in active if p.release is None or p.release > ti]
            quotes = self.quotes(ti, hold, sorting) if ti <= end else []
            used.intersection_update(q.key for q in quotes)
            while len(active) < slots:
                q = choose(quotes, rule, active, distinct, used)
                if q is None:
                    break
                active.append(Position(q, ti))
                used.add(q.key)
            for p in active:
                if p.decision == ti:
                    continue
                key = p.quote.key
                si, s, l = key
                remaining = hold - (ti - p.decision)
                reason = None
                if not remaining:
                    reason = 'limit'
                elif mode == 'apr500':
                    if not self.apr[ti, si, s] - self.apr[ti, si, l] >= 5:
                        reason = 'apr_below_or_stale'
                elif mode != 'fixed':
                    carry = self.forecast(ti, key, 1, remaining, incumbent=True)
                    if not math.isfinite(carry) or carry <= 0:
                        reason = 'nonpositive_or_stale'
                    elif mode.startswith('rotate') and ti < end:
                        other = [old for old in active if old is not p]
                        challenger = choose(quotes, rule, other, distinct, used)
                        if challenger is not None and math.isfinite(challenger.gap):
                            # Existing pair can stay until its configured cap.
                            # Its exit fills at t+1; a replacement fills at t+2.
                            # Compare each projected carry only through the
                            # incumbent's remaining cap, never a fresh full hold.
                            horizons = rotation_horizons(ti - p.decision, hold)
                            if horizons is not None:
                                keep_h, challenger_h = horizons
                                available = self.forecast(ti, challenger.key, 2, challenger_h)
                                keep = self.forecast(ti, key, 1, keep_h, incumbent=True)
                                premium = 36 if mode == 'rotate36' else 0
                                scale = .5 if rule == 'half_net' else 1
                                if (math.isfinite(available) and math.isfinite(keep)
                                        and scale * (available - keep) > COST + max(0, challenger.gap) + premium):
                                    reason = 'rotate'
                if reason:
                    p.release = ti + 1
                    events.append(self.outcome(p, ti, reason))
        entries = {e['entry_decision_ts'] for e in events}
        for e in events:
            e['reselected_at_release'] = e['exit_ts'] in entries
        return events


def summarize(events):
    clean = [r for r in events if r['strict']]
    net = np.array([r['net36_bps'] for r in clean])
    gross = np.array([r['gross_bps'] for r in clean])
    switches = [r for r in events if r['exit_reason'] == 'rotate']
    totals = {}
    for e in clean:
        totals[e['symbol']] = totals.get(e['symbol'], 0) + e['net36_bps']
    return dict(
        trades=len(events), strict_n=len(clean), symbols=len(totals),
        unpriced=sum(not e['valid'] for e in events),
        all_priced_net36_sum=sum(e['net36_bps'] for e in events if e['valid']),
        held_hours=sum(r['hold_h'] for r in events), rotations=len(switches),
        rotations_with_entry_at_release=sum(e['reselected_at_release'] for e in switches),
        forecast_sum=sum(e['forecast_bps'] for e in clean),
        funding_sum=sum(e['funding_bps'] for e in clean),
        price_sum=sum(e['price_bps'] for e in clean),
        net21_sum=sum(gross-21), net36_sum=sum(net), net50_sum=sum(gross-50),
        net36_mean=np.mean(net) if len(net) else math.nan,
        net36_median=np.median(net) if len(net) else math.nan,
        net36_p10=np.quantile(net, .1) if len(net) else math.nan,
        win_rate=np.mean(net>0) if len(net) else math.nan,
        without_best_trade=sum(net)-max(net) if len(net)>1 else math.nan,
        without_best_symbol=sum(net)-max(totals.values()) if len(totals)>1 else math.nan,
        max_leg_adverse_pct=max((e['max_leg_adverse_pct'] for e in clean), default=math.nan))


def run(data_dir, output):
    output.mkdir(parents=True, exist_ok=True)
    engine = Rotation(load_market(data_dir, ms(PERIODS['train'][0]), ms(PERIODS['test_seen'][1])+9*H))
    summaries, writer = [], None
    detail = output/'carry_rotation_events.csv.gz'
    summary = output/'carry_rotation_summary.csv'
    with gzip.GzipFile(str(detail), 'wb', mtime=0) as stream, io.TextIOWrapper(stream, newline='') as f:
        for window, (start, end) in PERIODS.items():
            begin = int(np.searchsorted(engine.times, ms(start)))
            finish = int(np.searchsorted(engine.times, ms(end)))
            for rule, mode, hold, allocation in product(ENTRIES, EXITS, (2, 4, 8), ALLOCATIONS):
                key = dict(window=window, entry=rule, exit=mode, max_h=hold, allocation=allocation)
                events = engine.simulate(begin, finish, rule, mode, hold, allocation)
                summaries.append(dict(**key, **summarize(events)))
                for e in events:
                    row = dict(**key, **e)
                    if writer is None:
                        writer = csv.DictWriter(f, list(row))
                        writer.writeheader()
                    writer.writerow(row)
            print(window, len(summaries), flush=True)
    write_csv(summary, summaries)
    metadata = dict(windows_utc=PERIODS, scenario_windows=len(summaries),
                    input_manifest_sha256=hashlib.sha256((data_dir/'assembly_manifest.csv').read_bytes()).hexdigest(),
                    outputs_sha256={f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in (detail, summary)},
                    units='bps per average leg, fixed size, no wallet simulation',
                    signal='last settled APR difference >=1000%, prior day turnover >=500k per leg',
                    execution='next hourly open, reserve through exit fill, one entry per consecutive eligible pair run',
                    audit='net metrics use strict trades except all_priced_net36_sum, missing data never change selection')
    (output/'carry_rotation_metadata.json').write_text(json.dumps(metadata, indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    args = parser.parse_args()
    run(args.data_dir, args.output_dir)
