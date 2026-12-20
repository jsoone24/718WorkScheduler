"""Run from the project root with Python Playwright and Chromium available."""
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from zipfile import ZipFile

from playwright.sync_api import sync_playwright


def rehearse(root, browser):
    env = dict(os.environ, SCHEDULER_DATA_DIR=str(root / 'data'))
    python = os.environ.get('SERVER_PYTHON', 'python')
    subprocess.run([python, 'seed_data.py'], env=env, check=True)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    process = subprocess.Popen([python, '-m', 'uvicorn', 'web_app:app',
                                '--port', str(port), '--log-level', 'warning'], env=env)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(url, timeout=1).close()
                break
            except OSError:
                time.sleep(.1)
        page = browser.new_page(viewport={'width':1100, 'height':800}, locale='ko-KR')
        page.set_default_timeout(15000)
        page.on('dialog', lambda dialog: dialog.accept())
        page.goto(url + '/calendar?start=2026-05-04&days=1')
        page.locator('.cell-empty[data-post]').first.click()
        page.wait_for_selector('.cell-vacation[data-post]')
        page.goto(url)
        page.fill('#apa_start', '2026-05-04')
        page.select_option('#apa_weeks', '1')
        page.click('form[action="/auto-plan-all"] button')
        page.locator('.result').wait_for()
        page.goto(url + '/schedule/2026-05-04')
        page.get_by_text('재생성', exact=True).click()
        page.wait_for_selector('.slot-grid')
        pdf = page.pdf(format='A4')
        assert pdf.startswith(b'%PDF')
        page.goto(url + '/schedules')
        for title in ['전체 근무표 CSV', '전체 자료 백업 (ZIP)']:
            with page.expect_download() as capture:
                page.get_by_text(title, exact=True).click()
            payload = capture.value.path().read_bytes()
            if title.endswith('CSV'):
                assert '2026-05-04' in payload.decode('utf-8-sig')
            else:
                with ZipFile(io.BytesIO(payload)) as z:
                    days = json.loads(z.read('schedules.json'))
                    book = json.loads(z.read('ledger.json'))
                    assert len(days) == 7 and set(days) == set(book['recorded_dates'])
                    assert book['days_recorded'] == 7
                    z.extractall(root / 'restored')
        if os.environ.get('REHEARSAL_SHOTS'):
            page.screenshot(path=os.environ['REHEARSAL_SHOTS']+'/week.png', full_page=True)
        for path in ('/', '/schedules', '/schedule/2026-05-04', '/ledger', '/calendar'):
            page.set_viewport_size({'width':375,'height':820})
            assert page.goto(url+path).ok
            print(path, page.evaluate('document.body.scrollWidth'))
        subprocess.run([python, '-c', 'import store; assert len(store.load_schedules()) == store.load_ledger()["days_recorded"] == 7'],
                       env=dict(env, SCHEDULER_DATA_DIR=str(root/'restored')), check=True)
        print('7 days, regeneration, PDF, CSV, ZIP restore passed')
    finally:
        process.terminate()
        process.wait(timeout=10)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which('chromium'))
        rehearse(Path(tmp), browser)
        browser.close()
