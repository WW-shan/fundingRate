import csv
import json

from scripts.research.audit_minute_history import audit
from scripts.research.backfill_minutes import expected
from scripts.research import backfill_gate_minutes


def test_gate_absent_bars_are_distinguished_from_missing_source(tmp_path):
    archive = tmp_path / 'archive'
    archive.mkdir()
    (archive / 'markets.json').write_text(json.dumps({'gate': [{'symbol': 'X/USDT:USDT', 'id': 'X_USDT'}]}))
    signals = tmp_path / 'signals.csv'
    with signals.open('w', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=['symbol', 'target_ms', 'short', 'long'])
        writer.writeheader()
        writer.writerow({'symbol': 'X/USDT:USDT', 'target_ms': 3_600_000, 'short': 'gate', 'long': 'binance'})
    root = tmp_path / 'minutes'
    source = tmp_path / 'gate_source'
    source.mkdir()
    minutes = expected(3_600_000)
    blocks = {minute // 600_000 * 600 for minute in minutes}
    for block in blocks:
        (source / f'X_USDT-{block}.json').write_text(json.dumps(['trades', {}]))

    report = audit(archive, root, signals, source)
    gate = report['coverage']['gate']
    assert gate['missing_unique_minutes'] == len(minutes)
    assert gate['source_covered_no_bar_minutes'] == len(minutes)
    assert gate['missing_source_minutes'] == 0

    (source / 'X_USDT-3600.json').write_text(json.dumps(['trades', {'3600': [1, 1, 1, 1, 5]}]))
    gate = audit(archive, root, signals, source)['coverage']['gate']
    assert gate['missing_source_minutes'] == 1
    assert gate['source_covered_no_bar_minutes'] == len(minutes) - 1

    # One absent 10-minute source block leaves its missing minutes explicitly unverified.
    (source / f'X_USDT-{min(blocks)}.json').unlink()
    report = audit(archive, root, signals, source)
    gate = report['coverage']['gate']
    assert gate['missing_source_minutes'] > 0
    assert gate['source_covered_no_bar_minutes'] + gate['missing_source_minutes'] == len(minutes)


def test_offline_archive_lookup_never_requests_missing_month(tmp_path, monkeypatch):
    def unexpected_request(url):
        raise AssertionError(url)

    monkeypatch.setattr(backfill_gate_minutes, 'get', unexpected_request)
    assert backfill_gate_minutes.archive((tmp_path, 'X_USDT', '202001'), cached_only=True) is None
