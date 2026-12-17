"""Independent capacity and isolated-margin stress for public-data replays.

This is an OHLC/quote-volume proxy, not an exchange liquidation engine. Both
legs hold one unit of the same base asset. Profit on another venue is never
available as collateral. All sizing inputs precede the entry decision.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

from scripts.research.funding_replay_data import DAY_MS, HOUR_MS


def entry_capacity(market: dict, symbol: str, short: str, long: str,
                   decision_ms: int, participation: float = .01) -> dict[str, float]:
    """Use only the immediately previous full UTC day's quote USD volume.

    A constant intraday volume profile is an assumption, not evidence that a
    market order would fill. The returned amount is per-leg USD per hour.
    """
    if not 0 < participation <= 1:
        raise ValueError('participation must be in (0, 1]')
    day_ms = decision_ms // DAY_MS * DAY_MS - DAY_MS
    result: dict[str, float] = {}
    for venue in (short, long):
        ts, usd = market['volumes'].get((symbol, venue), ([], []))
        idx = int(np.searchsorted(ts, day_ms, side='right')) - 1
        amount = float(usd[idx]) if idx >= 0 and int(ts[idx]) == day_ms else math.nan
        result[f'{venue}_previous_day_usd'] = amount
    values = list(result.values())
    capacity = min(values) / 24 * participation if all(np.isfinite(values)) else math.nan
    result['per_leg_usd_per_hour_proxy'] = capacity
    # USD limits on the two venues differ. Match base units using prices
    # already known at the decision, never a later execution price.
    base_limits, prices = [], []
    previous_bar = (decision_ms // HOUR_MS - 1) * HOUR_MS
    for venue in (short, long):
        bar = market['candles'].get((symbol, venue), {}).get(previous_bar)
        price = float(bar[3]) if bar is not None and len(bar) >= 4 else math.nan
        if not np.isfinite(price) or price <= 0:
            price = math.nan
        prices.append(price)
        result[f'{venue}_known_close'] = price
        usd_per_hour = result[f'{venue}_previous_day_usd'] / 24 * participation
        result[f'{venue}_usd_per_hour_proxy'] = usd_per_hour
        base_limits.append(usd_per_hour / price)
    matched = min(base_limits) if all(np.isfinite(base_limits)) else math.nan
    result['matched_base_per_hour_proxy'] = matched
    result['average_leg_usd_per_hour_proxy'] = matched * sum(prices) / 2
    return result


def stress_trade(market: dict, symbol: str, short: str, long: str,
                 entry_ms: int, exit_ms: int, leverage: float = 1,
                 reserve_fraction: float = 0, maintenance_rate: float = .02,
                 cost_bps: float = 36) -> dict[str, Any]:
    """Check each venue's collateral against adverse hourly extremes.

    Collateral per venue = that leg's entry notional * (1/leverage + reserve).
    Maintenance is a fixed fraction of *current* notional. The exogenous
    round-trip cost is split into four equal fees on entry notional: one entry
    and one reserved exit fee on each venue. No transfers or cross-venue
    netting occur. Funding uses the last
    finished hourly close preceding its actual settlement; entry/exit-time
    settlements are excluded. Within a bar only funding known at bar open is
    credited. Intrahour debits are applied before the adverse extreme and
    credits after it: unknown intrahour ordering cannot hide a possible breach.

    Hourly high/low are trade prices, not historical mark prices; crossing this
    proxy is not a measured liquidation, and not crossing is not a guarantee.
    """
    if leverage <= 0 or reserve_fraction < 0 or not 0 <= maintenance_rate < 1 or cost_bps < 0:
        raise ValueError('invalid leverage, reserve, maintenance or cost')
    if entry_ms % HOUR_MS or exit_ms % HOUR_MS or exit_ms <= entry_ms:
        raise ValueError('entry and exit must be increasing hourly boundaries')
    fee = cost_bps / 4 / 10000
    details = {}
    for venue, side in ((short, 1), (long, -1)):
        candles = market['candles'].get((symbol, venue), {})
        start = candles.get(entry_ms)
        if start is None or len(start) < 4 or not np.isfinite(start[0]) or start[0] <= 0:
            return {'valid': False, 'reason': f'missing_entry_price:{venue}'}
        entry = float(start[0])
        collateral = entry * (1 / leverage + reserve_fraction)
        series = market['funding'].get((symbol, venue))
        if series is None:
            return {'valid': False, 'reason': f'missing_funding_series:{venue}'}
        timestamps, rates = series
        first = int(np.searchsorted(timestamps, entry_ms, side='right'))
        last = int(np.searchsorted(timestamps, exit_ms, side='left'))
        funding_events = []
        for ts, rate in zip(timestamps[first:last], rates[first:last]):
            previous_bar = (int(ts) // HOUR_MS - 1) * HOUR_MS
            bar = candles.get(previous_bar)
            if bar is None or not np.isfinite(bar[3]) or bar[3] <= 0:
                return {'valid': False, 'reason': f'missing_funding_price:{venue}:{int(ts)}'}
            funding_events.append((int(ts), side * float(rate) * float(bar[3])))
        event_index = 0
        cash = 0.0
        min_surplus = math.inf
        breach_ms = None
        max_adverse = 0.0
        for hour in range(entry_ms, exit_ms, HOUR_MS):
            bar = candles.get(hour)
            if bar is None or len(bar) < 4 or not all(np.isfinite(bar[:4])):
                return {'valid': False, 'reason': f'missing_risk_bar:{venue}:{hour}'}
            if min(bar[:4]) <= 0 or bar[1] < max(bar[0], bar[3]) or bar[2] > min(bar[0], bar[3]):
                return {'valid': False, 'reason': f'invalid_risk_bar:{venue}:{hour}'}
            while event_index < len(funding_events) and funding_events[event_index][0] <= hour:
                cash += funding_events[event_index][1]
                event_index += 1
            intrahour_debits = sum(amount for ts, amount in funding_events[event_index:]
                                   if ts < hour + HOUR_MS and amount < 0)
            adverse_price = float(bar[1] if side == 1 else bar[2])
            pnl = side * (entry - adverse_price)
            max_adverse = max(max_adverse, -pnl / entry)
            equity = collateral - fee * entry + cash + intrahour_debits + pnl
            required = maintenance_rate * adverse_price + fee * entry
            surplus = (equity - required) / entry
            min_surplus = min(min_surplus, surplus)
            if surplus <= 0 and breach_ms is None:
                breach_ms = hour
        # Include the actual exit open, including a gap beyond the preceding
        # bar's range, but never include extrema after the position is closed.
        exit_bar = candles.get(exit_ms)
        if exit_bar is None or not np.isfinite(exit_bar[0]) or exit_bar[0] <= 0:
            return {'valid': False, 'reason': f'missing_exit_price:{venue}'}
        while event_index < len(funding_events):
            cash += funding_events[event_index][1]
            event_index += 1
        price = float(exit_bar[0])
        exit_pnl = side * (entry - price)
        max_adverse = max(max_adverse, -exit_pnl / entry)
        surplus = (collateral - fee * entry + cash + exit_pnl
                   - maintenance_rate * price - fee * entry) / entry
        min_surplus = min(min_surplus, surplus)
        if surplus <= 0 and breach_ms is None:
            breach_ms = exit_ms
        details[venue] = {
            'side': 'short' if side == 1 else 'long',
            'entry_notional_per_base': entry,
            'entry_fee_per_base': fee * entry,
            'exit_fee_reserve_per_base': fee * entry,
            'total_fees_per_base': 2 * fee * entry,
            'initial_collateral_per_base': collateral,
            'max_adverse_fraction': max_adverse,
            'min_surplus_fraction_entry_notional': min_surplus,
            'breach_ms': breach_ms,
        }
    average_entry_notional = sum(x['entry_notional_per_base'] for x in details.values()) / 2
    fees_per_base = sum(x['total_fees_per_base'] for x in details.values())
    return {
        'valid': True, 'reason': '', 'leverage': leverage,
        'reserve_fraction': reserve_fraction, 'maintenance_rate': maintenance_rate,
        'breached': any(x['breach_ms'] is not None for x in details.values()),
        'min_surplus_fraction_entry_notional': min(x['min_surplus_fraction_entry_notional'] for x in details.values()),
        'max_adverse_fraction': max(x['max_adverse_fraction'] for x in details.values()),
        'fees_bps_on_average_entry_notional': fees_per_base / average_entry_notional * 10000,
        'venues': details,
    }
