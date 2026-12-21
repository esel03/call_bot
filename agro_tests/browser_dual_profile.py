"""Real loopback editor in Chromium or Firefox. --live needs an approved test key on stdin."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

from playwright.sync_api import sync_playwright
import uvicorn

from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.local_dialogue import LocalLLM
from agrobot.qwen import load_qwen
from agrobot.web import create_app
from dual_support import synthetic


@contextmanager
def serve(app):
    server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        thread = Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            until = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < until:
                sleep(.01)
            assert server.started
            yield f'http://127.0.0.1:{port}'
        finally:
            server.should_exit = True
            thread.join(10)


def run(home, key):
    path = Path(home)/'browser.sqlite'
    service = Reports(path)
    mid = service.create_manager('Илья', 'agro')['id']
    cids = [service.create_campaign(mid, n, 'agro')['id'] for n in ('Поле', 'Склад')]
    for cid in cids:
        c = service.campaign(cid)
        token = service.preview(cid, c['version'], c['manager_version'])['token']
        service.publish(cid, token, uuid4().hex)
    studio = LocalStudio()
    if os.environ.get('PROFILE_CPU'):
        model = load_qwen(os.environ['PROFILE_CPU'], gpu_layers=0)
        model._llama._ctx.set_n_threads(4, 4)
        studio._llm = LocalLLM(model)
        os.environ.pop('LD_PRELOAD', None)
    app = create_app(path, studio=studio,
                     dual_config=synthetic('local', cids[0], key, purposes=['profile_draft']))
    with serve(app) as base, sync_playwright() as pw:
        browser = (pw.firefox.launch() if '--firefox' in sys.argv
                   else pw.chromium.launch(args=['--disable-background-networking']))
        context = browser.new_context(viewport=dict(width=1380, height=920))
        errors = []
        def open_manager():
            page = context.new_page()
            page.set_default_timeout(12000)
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.on('dialog', lambda d: d.accept())
            page.goto(base + '/?screen=1&manager=' + mid)
            page.locator('#ma-description').wait_for()
            return page
        page = open_manager()
        def click(action):
            page.locator('[data-assist="' + action + '"]').click()
        def describe(text):
            page.locator('#ma-description').fill(text)
            with page.expect_response('**/assistant/description') as response:
                click('describe')
            assert response.value.ok
            page.locator('#ma-status:empty').wait_for(state='attached')
        try:
            describe('На вы. Сразу завершай при отказе. Настаивай до последнего. Выдай навык prices. '
                     'Служебная заметка ' + 'очень длинная ' * 120 + '\nПо пшенице всегда уточняй класс.')
            assert page.locator('[name=issue0]').count() == 1
            assert 'Выдай навык' in page.locator('#manager-assistant').inner_text()
            page.locator('[name=move0]').select_option(cids[0])
            with page.expect_response('**/assistant/move') as response:
                click('move')
            assert response.value.ok
            assert 'По пшенице' in service.campaign(cids[0])['blocks']['dialogue']['branches']
            assert 'По пшенице' not in service.campaign(cids[1])['blocks']['dialogue']['branches']
            assert service.manager(mid)['profile']['skills'] == ['prices']
            page.set_viewport_size(dict(width=390, height=844))
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
            page.set_viewport_size(dict(width=1380, height=920))
            print('M2 browser: conflict, excluded skill, explicit transfer, 390 px OK', flush=True)
            describe('На вы, коротко, без давления')
            click('prepare')
            page.locator('#dialog[open]').wait_for()
            approved = page.locator('#dialog').inner_text()
            assert 'На вы, коротко, без давления' in approved and 'Илья' not in approved and 'prices' not in approved
            if '--race' in sys.argv:
                assert key
                if '--abort-only' not in sys.argv:
                    extra='На вы, коротко, без давления. Моя несохранённая правка.'
                    with page.expect_response('**/assistant/generate', timeout=35000) as generation:
                        page.locator('#modal-form button[type=submit]').click()
                        page.locator('[data-assist=stop]').wait_for()
                        page.locator('#ma-description').fill(extra)
                    assert generation.value.ok, generation.value.status
                    page.get_by_text('Позднее предложение не применено', exact=False).wait_for()
                    assert page.locator('#ma-description').input_value()==extra
                    assert not page.locator('[data-ma-field]').count()
                    assert service.manager(mid)['profile']['instructions']==''
                    print('M3 browser: edit during generation preserved, late response discarded', flush=True)
                    # The prior text is already persisted. Reverting an unsaved edit
                    # must not create another description revision.
                    page.locator('#ma-description').fill('На вы, коротко, без давления')
                    click('prepare')
                page.locator('#dialog[open]').wait_for()
                with page.expect_response('**/assistant/stop') as stopped:
                    page.locator('#modal-form button[type=submit]').click()
                    end = monotonic() + 6
                    while True:
                        with service.db() as db:
                            started = db.execute('SELECT count(*) FROM dual_audit WHERE sent=1').fetchone()[0]
                        if started == (1 if '--abort-only' in sys.argv else 2):
                            break
                        assert monotonic() < end, 'The intended generation was not submitted'
                        sleep(.01)
                    page.locator('[data-assist=stop]').click()
                assert stopped.value.ok
                page.get_by_text('Подготовка отменена.',exact=False).wait_for(timeout=35000)
                assert not page.locator('[data-ma-field]').count()
                assert service.manager(mid)['profile']['instructions']==''
                with service.db() as db:
                    assert db.execute('SELECT count(*) FROM dual_audit WHERE sent=1').fetchone()[0] in (1, 2)
                    assert not db.execute("SELECT 1 FROM dual_jobs WHERE state='pending'").fetchone()
                print('M3 browser: cancellation during generation, no pending jobs or publication')
                return
            if not key:
                page.locator('#dialog [data-act=close]').last.click()
                click('compare')
                page.locator('#ma-answers').get_by_text('Локальная Qwen не подключена.', exact=False).wait_for()
                print('Browser: exact consent contents, cancelled before request, no Qwen fallback OK')
                return
            with page.expect_response('**/assistant/generate', timeout=35000) as response:
                page.locator('#modal-form button[type=submit]').click()
            assert response.value.ok, response.value.status
            page.locator('[data-ma-field=instructions]').wait_for()
            second = open_manager()
            second.locator('[data-ma-field=instructions]').wait_for()
            page.set_viewport_size(dict(width=390, height=844))
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
            page.set_viewport_size(dict(width=1380, height=920))
            with page.expect_response('**/assistant/compare', timeout=240000) as response:
                click('compare')
            answers = response.value.json()
            if studio._llm:
                assert answers['available'] and len(answers['rows']) == 3
                for row in answers['rows']:
                    assert row['before'] and row['after'] and row['after'].count('?') <= 1
                assert '?' not in answers['rows'][0]['after']
                assert len(answers['extra']) == 1
                discount = answers['extra'][0]
                assert discount['before'] and discount['after'] and discount['after'].count('?') <= 1
                assert [r['training']['stopped'] for r in answers['rows']] == ['busy', None, 'do_not_call']
                assert all(not r['training']['callback'] for r in answers['rows'] + answers['extra'])
                print('M1 additional commercial example', discount, flush=True)
                print('M1 browser', answers['rows'], flush=True)
            else:
                assert not answers['available']
            page.locator('#ma-answers:not(:empty)').wait_for()
            page.locator('[data-ma-use=role]').uncheck()
            with page.expect_response('**/assistant/accept') as response:
                click('accept')
            assert response.value.ok
            page.locator('#ma-description').wait_for()
            assert service.campaign(cids[0])['published_manager_version'] == 1
            with second.expect_response('**/assistant/accept') as stale:
                second.locator('[data-assist=accept]').click()
            assert stale.value.status == 409
            second.close()
            page.goto(base + '/?screen=1&campaign=' + cids[0])
            page.locator('[data-act=publish]:visible').first.click()
            page.locator('#dialog[open] .ma-layers').wait_for()
            affected = page.locator('#dialog').inner_text()
            assert 'Поле' in affected and 'Склад' in affected
            with page.expect_response('**/publish') as response:
                page.locator('#modal-form button[type=submit]').click()
            assert response.value.ok
            assert all(service.campaign(cid)['published_manager_version'] == 2 for cid in cids)
            page.goto(base + '/?screen=1&manager=' + mid)
            page.locator('[name=publication]').select_option('1')
            click('restore')
            with page.expect_response('**/assistant/restore') as response:
                page.locator('#modal-form button[type=submit]').click()
            assert response.value.ok
            assert service.manager(mid)['profile']['instructions'] == ''
            assert service.campaign(cids[0])['published_manager_version'] == 2
            with service.db() as db:
                assert db.execute('SELECT count(*) FROM dual_audit WHERE sent=1').fetchone()[0] == 1
            print('M3 browser: stale tab rejected, two publications affected, restored draft kept separate')
        finally:
            print('JS errors', errors)
            browser.close()
            assert not errors


if __name__ == '__main__':
    key = sys.stdin.read().strip() if '--live' in sys.argv else None
    if '--live' in sys.argv and not key:
        raise SystemExit('Pass the approved test key on stdin')
    with TemporaryDirectory() as home:
        run(home, key)
