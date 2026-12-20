import csv
import io
import json
from zipfile import ZipFile
from datetime import date

import pytest
from filelock import FileLock
import store


def test_rollback_then_resume_after_interruption(isolated_store, monkeypatch):
    with pytest.raises(ValueError):
        with store.transaction():
            store.save_settings({'x': 2})
            raise ValueError
    assert 'x' not in store.load_settings()
    original = store._write_json

    def fail_second(path, payload):
        if path == store.LEDGER_PATH:
            raise OSError('interrupted')
        original(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(store, '_write_json', fail_second)
        with pytest.raises(OSError):
            with store.transaction():
                store.save_schedule(date(2026, 1, 1), 'B', False, {})
                store.save_ledger({'days_recorded': 1})
    with store.transaction():
        assert '2026-01-01' in store.load_schedules()
        assert store.load_ledger()['days_recorded'] == 1
    assert not (isolated_store / '.718.pending.json').exists()


def test_calendar_keeps_long_leave(client):
    uid = store.active_users()[0].id
    values = dict(user_id=uid, start='2026-02-01', end='2026-02-04')
    assert client.post('/vacations', data=values).status_code == 200
    assert client.post('/strikeforce', data=values).status_code == 409
    assert client.post('/calendar/cell', data=dict(user_id=uid, date_str='2026-02-02')).status_code == 409
    assert not store.load_outings()
    assert len(store.load_vacations()) == 1


def test_lock(client, isolated_store):
    with FileLock(str(isolated_store / '.718.lock')):
        assert client.post('/schedules/wipe').status_code == 409


def test_exports(client):
    day = '2026-05-01'
    assert client.post('/schedule/' + day + '/generate').status_code == 200
    response = client.get('/exports/backup.zip')
    with ZipFile(io.BytesIO(response.content)) as z:
        assert day in json.loads(z.read('schedules.json'))
        assert day in json.loads(z.read('ledger.json'))['recorded_dates']
        assert set(z.namelist()) <= store.data_files().keys()
    store.save_schedule(date(2026, 5, 4), 'A', False, {'=SUM(1)': [(0, 0)]})
    export = client.get('/exports/duty.csv?start=2026-05-04')
    rows = list(csv.reader(io.StringIO(export.content.decode('utf-8-sig'))))
    assert len(rows) == 2 and rows[1][-1] == "'=SUM(1)"


def test_history_follows_rename_and_alerts_after_leave(client):
    user, other = store.active_users()[:2]
    day = '2026-05-04'
    url = f'/schedule/{day}'
    client.post(url + '/generate')
    edit = f'/users/{user.id}/edit'
    assert client.post(edit, data={'name': other.name}).status_code == 409
    assert client.post(edit, data={'name': '변경된 이름', 'active': 'on'}).status_code == 200
    assert user.name not in store.load_ledger()['work_count']
    assert '변경된 이름' in store.load_schedules()[day]['assignments']
    assert client.post(f'/users/{user.id}/delete').status_code == 409
    client.post('/calendar/cell', data={'user_id': user.id, 'date_str': day})
    assert '편성 후 대원' in client.get(url).text
    assert client.post(url + '/generate').status_code == 200
    assert '편성 후 대원' not in client.get(url).text
    assert store.load_ledger()['days_recorded'] == 1


def test_locked_and_swapped_shifts(client):
    from web_app import revision
    import domain
    from copy import deepcopy
    day = '2026-05-04'
    url = '/schedule/' + day + '/generate'
    client.post(url)
    saved = store.load_schedules()[day]
    name = next(iter(saved['assignments']))
    assert client.post(url, data={'version': revision(saved), 'locked': name}).status_code == 200
    current = store.load_schedules()[day]
    assert current['assignments'][name] == saved['assignments'][name]
    before = deepcopy(current)
    shifts = [(n, p) for n, rows in domain.invert_schedule(current['assignments'])[1] for p in rows]
    i, j = next((i,j) for i,(a,x) in enumerate(shifts) for j,(b,y) in enumerate(shifts)
                if a != b and x[0] == y[0] and x[1] != y[1])
    data = {'version': revision(before), 'first': i, 'second': j}
    assert client.post(url, data=data).status_code == 200
    after = store.load_schedules()[day]
    assert shifts[j][1] in after['assignments'][shifts[i][0]]
    assert client.post(url, data=data).status_code == 409
    assert store.load_schedules()[day] == after
    assert store.load_ledger()['days_recorded'] == 1
