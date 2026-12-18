"""Frozen entry screens on the existing matched top-1 opportunity cohort.

Only synchronized hourly closes fully completed by the decision are visible.
The next-hour entry open and future outcomes never determine acceptance.
This is a retrospective price proxy experiment, not executable quote evidence.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path

import numpy as np

try:
    from .analyze_pair_next_funding import WINDOWS, ms
    from .funding_replay_data import HOUR_MS, load_market
except ImportError:
    from analyze_pair_next_funding import WINDOWS, ms
    from funding_replay_data import HOUR_MS, load_market

RULES = ('baseline', 'gap_le_0', 'gap_le_25', 'gap_le_50', 'funding_covers_36_plus_gap')
COSTS_BPS = (21, 36, 50)
SMALL_N = 30


def truth(value):
    return value is True or str(value).lower() == 'true'


def number(value):
    try:
        return float(value)
    except (ValueError, TypeError):
        return math.nan


def causal_basis(row, candles):
    """Read exactly the preceding hourly candle, with no stale fallback.

    Candles are keyed by opening timestamp, values are [O,H,L,C,V]. A candle
    opening at decision-HOUR_MS closes at decision. Future/open prices unused.
    """
    decision = int(row['decision_ms'])
    source_open = decision - HOUR_MS
    values = {}
    for leg in ('short', 'long'):
        series = candles.get((row['symbol'], row[f'{leg}_exchange']), {})
        candle = series.get(source_open)
        close = number(candle[3]) if candle is not None and len(candle) > 3 else math.nan
        values[f'basis_{leg}_visible_close'] = close
    short, long = values['basis_short_visible_close'], values['basis_long_visible_close']
    known = math.isfinite(short) and math.isfinite(long) and short > 0 and long > 0
    values.update(
        basis_source_candle_open_ms=source_open,
        basis_source_close_available_ms=decision,
        basis_known=known,
        basis_gap_bps=(long-short)/((long+short)/2)*10000 if known else math.nan,
    )
    return values


def screen(rule, gap, predicted_funding_bps, known):
    if rule not in RULES:
        raise ValueError(f'Unknown rule: {rule}')
    if rule == 'baseline':
        return True
    if not known or not math.isfinite(gap):
        return False
    if rule == 'funding_covers_36_plus_gap':
        return math.isfinite(predicted_funding_bps) and predicted_funding_bps >= 36+max(0, gap)
    return gap <= {'gap_le_0': 0, 'gap_le_25': 25, 'gap_le_50': 50}[rule]


def enrich(rows, candles):
    result = []
    for original in rows:
        row = {**original, **causal_basis(original, candles)}
        for rule in RULES:
            row[f'accept_{rule}'] = screen(rule, row['basis_gap_bps'],
                                          number(row['predicted_funding_bps']), row['basis_known'])
        result.append(row)
    return result


def metrics(rows, cost):
    n = len(rows)
    funding = np.array([number(r['funding_bps']) for r in rows])
    price = np.array([number(r['price_bps']) for r in rows])
    gross = funding+price
    net = gross-cost
    if n and not np.isfinite(np.r_[funding, price]).all():
        raise ValueError('Non-finite PnL in accepted common-complete cohort')
    positive = net[net > 0]
    best = float(positive.max()) if len(positive) else 0.0
    out = dict(n=n, small_n=n < SMALL_N)
    for label, values in [('funding', funding), ('price', price), ('gross', gross), ('net', net)]:
        out[f'mean_{label}_bps'] = float(values.mean()) if n else math.nan
        out[f'median_{label}_bps'] = float(np.median(values)) if n else math.nan
    out.update(
        net_win_fraction=float((net > 0).mean()) if n else math.nan,
        net_p10_bps=float(np.quantile(net, .1)) if n else math.nan,
        net_cvar10_bps=float(np.sort(net)[:max(1, math.ceil(n*.1))].mean()) if n else math.nan,
        sum_net_bps=float(net.sum()) if n else math.nan,
        max_winner_net_bps=best if n else math.nan,
        max_winner_share_positive_profit=best/float(positive.sum()) if len(positive) else math.nan,
        max_winner_over_net_sum=best/float(net.sum()) if n and net.sum() > 0 else math.nan,
    )
    return out


def summarize(rows):
    output = []
    groups = sorted({(r['window'], int(r['hold_h'])) for r in rows})
    for window, hold in groups:
        raw = [r for r in rows if r['window'] == window and int(r['hold_h']) == hold]
        common = [r for r in raw if truth(r['common_complete_all_holds'])]
        known = [r for r in common if truth(r['basis_known'])]
        for rule in RULES:
            accepted = [r for r in common if truth(r[f'accept_{rule}'])]
            for cost in COSTS_BPS:
                output.append(dict(
                    window=window, hold_h=hold, rule=rule, cost_bps=cost,
                    raw_top1_opportunities=len(raw), common_complete_opportunities=len(common),
                    common_complete_fraction=len(common)/len(raw) if raw else math.nan,
                    basis_known_common=len(known),
                    basis_known_fraction=len(known)/len(common) if common else math.nan,
                    accepted_fraction_of_common=len(accepted)/len(common) if common else math.nan,
                    accepted_fraction_of_raw=len(accepted)/len(raw) if raw else math.nan,
                    **metrics(accepted, cost),
                ))
    return output


def write_csv(path, rows):
    if not rows:
        raise ValueError(f'No rows for {path}')
    with path.open('w', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', default='/tmp/fundingrate-replay-corrected')
    parser.add_argument('--events', type=Path, default=Path('docs/research/artifacts/pair_fixed_hold_events.csv'))
    parser.add_argument('--out-dir', type=Path, default=Path('docs/research/artifacts'))
    args = parser.parse_args()
    with args.events.open(newline='') as handle:
        source = list(csv.DictReader(handle))
    if not source:
        raise ValueError('Input event file is empty')
    # Loader preserves full candle sources; a one-hour array avoids rebuilding
    # multi-month APR tensors that this matched event experiment does not use.
    start = ms(WINDOWS['train'][0])
    market = load_market(args.data_dir, start, start)
    rows = enrich(source, market['candles'])
    summary = summarize(rows)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    events_path = args.out_dir/'pair_entry_basis_events.csv'
    summary_path = args.out_dir/'pair_entry_basis_summary.csv'
    write_csv(events_path, rows)
    write_csv(summary_path, summary)
    price_manifest = [dict(path=str(p.relative_to(args.data_dir)), sha256=digest(p))
                      for p in sorted(Path(args.data_dir).glob('ohlcv/*/*.json*'))]
    source_metadata = args.events.with_name('pair_fixed_hold_metadata.json')
    metadata = dict(
        windows=WINDOWS, input_rows=len(source),
        input_episodes=len({r['episode'] for r in source}),
        horizons_h=sorted({int(r['hold_h']) for r in source}),
        frozen_rules=list(RULES), costs_bps=COSTS_BPS, small_n_threshold=SMALL_N,
        gate_funding_cost_bps=36,
        signal='Existing top1 ranking unchanged; rejected top1 never replaced',
        price_visibility='exact candles[decision_ms-HOUR_MS][3], fully closed at decision; no stale fallback',
        gap_definition='(long_close-short_close)/mean(close)*10000; positive means long expensive and short cheap',
        gate_forecast='input predicted_funding_bps is last settled rate projected on causal historical schedule; not historical exchange predicted funding',
        cohort='common_complete_all_holds unchanged; all input rows and original flags retained',
        unknown_basis='baseline accepts; all four basis screens reject; known coverage reported',
        pnl='equal base q; per mean single-leg entry notional; fixed 21/36/50 bps costs; cash return on two unlevered legs is half',
        cvar10='mean worst ceil(n*0.1) net outcomes',
        concentration='largest positive net / sum positive net; also largest positive net / net sum if positive',
        sum_net_warning='sum_net_bps is an event statistic, not account profit; events can overlap and use different notionals',
        limitations=[
            'Exploratory already-seen test window, not an independent holdout; thresholds are not tuned after this run',
            'Hourly paired closes are proxies, not tradable bid/ask; basis may change before next-hour entry',
            'No live book fills, capacity, margin, liquidation, ADL, wallet occupation or transfers',
            'Common-complete cohort selects source observability ex post; raw and common coverage retained',
            'Episodes are correlated; small-n and concentration require caution',
        ],
        sha256=dict(input_events=digest(args.events),
                    input_metadata=digest(source_metadata) if source_metadata.exists() else None,
                    script=digest(Path(__file__)),
                    loader=digest(Path(__file__).with_name('funding_replay_data.py')),
                    output_events=digest(events_path), output_summary=digest(summary_path),
                    price_manifest=hashlib.sha256(json.dumps(price_manifest, sort_keys=True).encode()).hexdigest()),
        price_source_manifest=price_manifest,
    )
    (args.out_dir/'pair_entry_basis_metadata.json').write_text(json.dumps(metadata, indent=2)+'\n')
    print(json.dumps(dict(rows=len(rows), episodes=metadata['input_episodes'], summary_rows=len(summary),
                          events=str(events_path), summary=str(summary_path)), indent=2))


if __name__ == '__main__':
    main()
