"""Real loopback UI, transient SQLite and a finalized call. No live dial or external service."""
from contextlib import closing
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from playwright.sync_api import sync_playwright
import agrobot
from agrobot import post_call
from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.drafts import DraftStore
from agrobot.dual import Dual
from agrobot.web import create_app
from browser_dual_profile import serve
from dual_support import synthetic
from test_dual_final import existing, work


def updated_case(case):
    dual, scope, snap, packet = work(case, confirmed=True)
    with case.db as db:
        db.execute("""UPDATE attempt_cards SET card=json_set(card,'$.offers[0].price',18450,'$.card_version',6)
                      WHERE contact_id=?""", (case.cid,))
    post_call.finalize(case.db, existing.ACTOR, packet, dual=dual)
    owner, cid, mid = 'cooperative', 'grain', 'buyer'
    # Existing core-only test campaigns have no web editor metadata.
    with closing(DraftStore(case.path)) as drafts:
        drafts.create_manager(owner, mid, case.cfg['profile'])
        drafts.create_campaign(owner, cid, mid, case.blocks)
    service = Reports(case.path, owner_id=owner)
    with service.db(True) as db:
        db.execute('INSERT INTO web_campaigns VALUES(?,?,?,?)', (owner, cid, 'Учебное зерно', 'agro'))
    return create_app(case.path, owner_id=owner, dual=dual)


def check_report(browser):
    case = existing.Finalize()
    try:
        app = updated_case(case)
        with serve(app) as base:
            context = browser.new_context(viewport=dict(width=1380, height=920))
            errors = []

            def open_reports():
                page = context.new_page()
                page.set_default_timeout(10000)
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.goto(base + '/?campaign=grain&screen=3')
                page.locator('[data-dual-open=reports]').click()
                page.locator('.ds-decision[open]').wait_for()
                return page

            first, stale = open_reports(), open_reports()
            report = first.locator('.ds-report')
            text = ''.join(report.inner_text().split())
            assert '18450' in text and '15200' in text and 'Расхождение' in text, text
            first.locator('.ds-proof summary').first.click()
            assert '15200' in first.locator('.ds-proof blockquote').first.inner_text()
            first.locator('.ds-review textarea').fill('Сохранить ручную правку оператора')
            first.locator('.ds-review select[name=d0]').select_option('keep')
            with first.expect_response('**/decisions/*') as response:
                first.locator('[data-dual-note]').click()
            assert response.value.ok
            first.get_by_text('Сохранить ручную правку оператора', exact=False).wait_for()
            stale.locator('.ds-review textarea').fill('Вторая вкладка')
            with stale.expect_response('**/decisions/*') as response:
                stale.locator('[data-dual-note]').click()
            assert response.value.status == 409
            assert case.card(case.cid)['offers'][0]['price'] == 18450
            assert case.db.execute('SELECT count(*) FROM dual_annotations').fetchone()[0] == 1
            first.locator('[data-dual-tab=audit]').click()
            first.locator('.ds-audit').first.wait_for()
            assert 'Сохранить ручную правку оператора' not in first.locator('.ds-panel').inner_text()
            first.locator('[data-dual-tab=reports]').click()
            first.set_viewport_size(dict(width=390, height=844))
            assert first.evaluate("document.querySelector('#dialog').scrollWidth<=document.querySelector('#dialog').clientWidth+1")
            assert not errors, errors
            context.close()
            print('Report, quote, conflict, annotation versions, 409 and audit OK', flush=True)
    finally:
        case.doCleanups()


def check_access(browser, home):
    path = Path(home) / 'test.sqlite'
    service = Reports(path)
    mid = service.create_manager('Илья', 'agro')['id']
    cid = service.create_campaign(mid, 'Проверка', 'agro')['id']
    dual = Dual(path, 'local', config=synthetic('local', cid))
    service.stock, service.dual = None, dual
    studio = LocalStudio()
    app = create_app(path, studio=studio, dual=dual)
    # Same modules installed by the cloud build. No call is initiated.
    root = Path(__file__).resolve().parents[1]
    agrobot.__path__.append(str(root/'cloud/studio'))
    runpy.run_path(str(root/'телефон-тест/app.py'))['install'](app, service, studio)
    with serve(app) as base:
        page = browser.new_page(viewport=dict(width=1380, height=920))
        page.set_default_timeout(10000)
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('dialog', lambda d: d.accept())
        page.goto(base + '/?campaign=' + cid + '&screen=1')
        page.locator('[data-dual-open=access]').click()
        page.locator('.ds-op').first.wait_for()
        assert page.locator('.ds-op').count() == 4
        for op in ('profile_draft', 'call_plan', 'turn_review', 'call_review'):
            target = '' if op == 'profile_draft' else cid
            with page.expect_response('**/dual') as response:
                page.locator('[data-dual-disable=' + op + ']').click()
            assert response.value.ok and not dual.options(op, target)['enabled']
            with page.expect_response('**/dual') as response:
                page.locator('[data-dual-save=' + op + ']').click()
            assert response.value.ok and dual.options(op, target)['enabled']
            page.locator('[data-dual-disable=' + op + ']').wait_for()
        page.locator('[data-dual-op=turn_review] summary').click()
        page.locator('[data-dual-op=turn_review] input[value=text]').uncheck()
        with page.expect_response('**/dual') as response:
            page.locator('[data-dual-save=turn_review]').click()
        assert response.value.ok
        assert 'text' not in dual.options('turn_review', cid)['fields']
        assert 'text' in dual.options('call_review', cid)['fields']
        page.set_viewport_size(dict(width=390, height=844))
        assert page.evaluate("document.querySelector('#dialog').scrollWidth<=document.querySelector('#dialog').clientWidth+1")
        page.set_viewport_size(dict(width=1380, height=920))
        page.keyboard.press('Escape')
        service.publish(cid, service.preview(cid, 1, 1)['token'], uuid4().hex)
        csv = 'phone,company\n+12025550144,Учебная'
        ready = service.preview_import(cid, 'csv', csv, dict(phone='phone', enterprise='company'))
        service.commit_import(cid, ready['import_id'])
        # Public mode must close the assistant even with an otherwise active synthetic policy.
        headers = {'X-CSRF-Token': page.request.get(base + '/api/tree').json()['csrf']}
        assistant = base + '/api/managers/' + mid + '/assistant'
        form = dict(version=1, revision=0, description='Коротко')
        saved = page.request.post(assistant + '/description', data=form, headers=headers)
        assert saved.ok
        request = dict(version=1, revision=saved.json()['revision'], choices=[], selection=[0])
        inspect = page.request.post(assistant + '/inspect', data=request, headers=headers)
        assert inspect.ok
        app.state.public_demo = True
        assert page.request.get(assistant).json()['enabled'] is False
        rejected = page.request.post(assistant + '/generate',
            data=dict(request, event=uuid4().hex, consent=inspect.json()), headers=headers)
        assert rejected.status == 404
        assert page.request.post(assistant + '/inspect', data=request, headers=headers).status == 404
        print('Public profile preparation denied before queuing, including a previously confirmed request', flush=True)
        page.goto(base + '/?campaign=' + cid + '&screen=1')
        page.locator('[data-act=publish]').first.wait_for()
        assert not page.locator('[data-dual-open]').count()
        assert page.request.get(base + '/api/campaigns/' + cid + '/dual').status == 404
        page.goto(base + '/?campaign=' + cid + '&screen=2&tab=contacts')
        page.locator('[data-contact]').first.check()
        page.locator('[data-act=q-browser-call]').click()
        select = page.locator('[name=dual_example]')
        page.locator('#dialog[open],#notice:not([hidden])').first.wait_for()
        if not select.count():
            raise AssertionError((page.locator('#notice').inner_text(),page.locator('#dialog').inner_text(),errors))
        select.select_option('repeat')
        assert page.locator('#modal-form [type=submit]').is_disabled()
        page.locator('#modal-form [data-act=browser-refresh]').click()
        page.locator('#modal-form [name=dual_example]').wait_for()
        assert select.input_value() == 'repeat'
        select.select_option('vat')
        select.select_option('empty')
        page.keyboard.press('Escape')
        assert not errors, errors
        with service.db() as db:
            assert db.execute('SELECT count(*) FROM dual_audit WHERE sent=1').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM attempts').fetchone()[0] == 0
        print('Four permission switches, field narrowing, public exclusion, three examples, no dial OK', flush=True)
        page.close()


if __name__ == '__main__':
    with TemporaryDirectory() as home, sync_playwright() as pw:
        browser = (pw.firefox.launch() if '--firefox' in sys.argv
                   else pw.chromium.launch(args=['--disable-background-networking']))
        try:
            check_report(browser)
            check_access(browser, home)
        finally:
            browser.close()
