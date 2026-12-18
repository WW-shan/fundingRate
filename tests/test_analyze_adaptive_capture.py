import csv
import gzip

import numpy as np
import pytest

from scripts.research import analyze_adaptive_capture as adaptive
from scripts.research.analyze_minute_capture import MIN


def test_persistence_uses_previous_distinct_settlement_before_decision(monkeypatch):
    # Two records in the last settlement cluster, and a future record. None of
    # these can reverse the direction of the previous distinct settlement.
    times = np.array([0, 60*MIN, 60*MIN+1000, 120*MIN])
    rates = {'A': np.array([.02, -.01, .01, -.05]),
             'B': np.array([.01, .01, 0., .05])}
    monkeypatch.setattr(adaptive, 'funding', lambda _, ex, sym: (times, rates[ex], set()))
    signal = dict(short='A', long='B', symbol='X', decision_ms=65*MIN, forecast_bps=36)
    assert adaptive.rate_filters(None, signal)['persistent']
    rates['A'][0] = 0
    assert not adaptive.rate_filters(None, signal)['persistent']
    signal['decision_ms'] = 5*MIN
    assert not adaptive.rate_filters(None, signal)['persistent']


def test_recheck_skipped_and_unfilled_slices_stay_cash(monkeypatch, tmp_path):
    (tmp_path/'minute_signals.csv').write_text(
        'target_ms,symbol,short,long,window,slot\n3600000,X,A,B,train,1\n')
    (tmp_path/'assembly_manifest.csv').touch()
    monkeypatch.setattr(adaptive, 'PLANS', [(5, 4)])
    monkeypatch.setattr(adaptive, 'SPREADS', {'bounded': (-200, 200)})
    monkeypatch.setattr(adaptive, 'EXITS', ('1',))
    monkeypatch.setattr(adaptive, 'rate_filters', lambda *_: {'all': True})
    prior = {-5: (100, 100), -4: (100, 103), -3: (100, 100), -1: (100, 100)}
    # Avoid -4 despite a tradable bar. -3 passes the filter but cannot fill.
    paired = {-5: (100, 100), -4: (100, 80), -1: (100, 100), 1: (100, 100)}
    monkeypatch.setattr(adaptive, 'load_pair', lambda *_: (paired, prior, [(0, 1)], False))
    adaptive.run(tmp_path, tmp_path, tmp_path)
    with gzip.open(tmp_path/'adaptive_capture_summary.csv.gz', 'rt') as file:
        rows = list(csv.DictReader(file))
    row = next(r for r in rows if r['mode'] == 'top' and r['first_only'] == 'False')
    assert float(row['fill']) == pytest.approx(.5)
    assert float(row['total36']) == pytest.approx((100 - 36) * .5)
