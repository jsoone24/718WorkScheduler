from copy import deepcopy
from datetime import date

import domain
import ledger
import store


def test_replacement_removes_old_credits_and_preserves_other_days(isolated_store):
    a, b = store.active_users()[:2]
    book = store.load_ledger()
    ledger.update(book, {a.name: [(0, 0)]}, [a], 0, '2026-05-02')
    ledger.update(book, {a.name: [(0, 0)]}, [a], 0, '2026-05-01', [b])
    ledger.update(book, {b.name: [(1, 0), (2, 0)]}, [b], 0, '2026-05-01')
    assert book['sf_credit_slots'][b.name] == 0
    assert book['work_count'][a.name] == book['available_days'][a.name] == 1
    assert book['work_count'][b.name] == 2
    assert book['days_recorded'] == 2
    assert book['last_date'] == '2026-05-02'


def test_failed_replacement_preserves_both_files(isolated_store, monkeypatch):
    day = date(2026, 5, 1)
    active = store.active_users()
    assert domain.generate_and_persist(day, active)
    before = deepcopy((store.load_schedules(), store.load_ledger()))
    monkeypatch.setattr(domain, 'solve_day', lambda *a, **kw: None)
    assert domain.generate_and_persist(day, active) is None
    assert (store.load_schedules(), store.load_ledger()) == before


def test_legacy_day_stays_readable_and_unchanged(client):
    day = '2026-05-01'
    assert client.post('/schedule/'+day+'/generate').status_code == 200
    book = store.load_ledger()
    book.pop('daily_counts')
    store.save_ledger(book)
    before = store.load_schedules()
    assert '날짜별 통계' in client.get('/schedule/'+day).text
    assert client.post('/schedule/'+day+'/generate').status_code == 409
    assert store.load_schedules() == before and store.load_ledger() == book


def test_range_shows_failed_day(client, monkeypatch):
    monkeypatch.setattr(domain, 'solve_day', lambda *a, **kw: None)
    res = client.post('/schedules/generate-range', data={'start':'2026-05-01','end':'2026-05-01'})
    assert 'href="/schedule/2026-05-01"' in res.text
