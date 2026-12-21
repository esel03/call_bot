"""Штатное приложение, две вкладки, временная БД. --models загружает реальные веса на CPU."""
from contextlib import ExitStack
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from playwright.sync_api import sync_playwright

from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.dual import Dual
from agrobot.speed_settings import watch, read_settings
from agrobot.web import create_app
from browser_dual_profile import serve


def check(ctx, directory, studio):
    path = Path(directory)/'voice.sqlite'
    q = Reports(path)
    cid = q.create_campaign(q.create_manager('Илья','agro')['id'],'Учебная кампания','agro')['id']
    dual = Dual(path, q.owner)
    app = create_app(path, studio=studio, dual=dual)
    errors, changes = [], []
    def on_change():
        changes.append(read_settings(dual,cid,'browser',studio.speed_capabilities()))
    close = watch(dual, cid, 'browser', on_change)
    with serve(app) as base:
        url=base+'/?screen=1&campaign='+cid
        route=base+'/api/campaigns/'+cid+'/speed'
        def show():
            p=ctx.new_page()
            p.set_default_timeout(10000)
            p.on('pageerror', lambda e: errors.append(str(e)))
            p.goto(url)
            p.locator('[data-speed-open]').click()
            p.locator('.speed-panel').wait_for()
            return p
        a,b = show(),show()
        first=a.request.get(route).json()
        assert not first['enabled'] and not any(r['enabled'] for r in first['effective'].values())
        assert a.locator('[data-speed-channel]').count()==3
        a.locator('.speed-panel [name=enabled]').check()
        card=a.locator('[data-speed-channel=browser]')
        card.locator('[name=mode]').select_option('observe')
        for f in ('partial','text','audio','adaptive','plan'):
            card.locator('[name='+f+']').check()
        with a.expect_response(route) as response:
            a.locator('[data-speed-save]').click()
        assert response.value.ok
        data=response.value.json()
        assert data['channels']['browser']['mode']=='observe'
        assert data['effective']['browser']==changes[-1]
        a.locator('.speed-status').get_by_text('Настройки сохранены', exact=False).wait_for()
        if studio._llm:
            assert changes[-1]['audio'] and changes[-1]['mode']=='observe'
            card.locator('[data-speed-mode=observe]').wait_for()
        else:
            assert changes[-1]['mode']=='off' and len(changes[-1]['reasons'])==5
            assert 'Piper' in card.inner_text()
        with b.expect_response(route) as denied:
            b.locator('[data-speed-save]').click()
        assert denied.value.status==409
        with b.expect_response(route) as stop:
            b.locator('[data-speed-stop]').click()
        assert stop.value.ok and not stop.value.json()['enabled']
        assert len(changes)==2 and not changes[-1]['enabled']
        with a.expect_response(route) as stale:
            a.locator('[data-speed-save]').click()
        assert stale.value.status==409
        a.locator('[data-speed-reload]').click()
        a.get_by_text('Настройки обновлены.',exact=True).wait_for()
        for width in (320,390,768,1280):
            a.set_viewport_size(dict(width=width,height=850))
            assert a.evaluate("document.querySelector('#dialog').scrollWidth<=document.querySelector('#dialog').clientWidth+1"),width
        assert not a.request.get(route).json()['enabled']
        headers={'X-CSRF-Token':a.request.get(base+'/api/tree').json()['csrf']}
        app.state.public_demo=True
        assert a.request.get(route).status==404
        assert a.request.post(route,headers=headers,data={'disable':True}).status==404
        a.goto(url)
        a.locator('[data-act=publish]').first.wait_for()
        assert not a.locator('[data-speed-open]').count()
        assert not errors,errors
        with q.db() as db:
            for t in ('dual_jobs','dual_audit','attempts'):
                assert not db.execute('SELECT 1 FROM '+t).fetchone()
        close()
        print('Three channels, LOCAL_ONLY, two tabs, HTTP 409, immediate stop, public exclusion, four widths, no dial or provider OK')
        print('Detected hardware',studio.speed_capabilities(),flush=True)



def diagnose(ctx, directory, studio):
    """Реальные сессии, в том числе отмена Piper. Никакого подключения к линии."""
    from time import monotonic, sleep
    from uuid import uuid4
    from cloud.studio.phone_dialogue import PhoneDialogue

    assert all(studio.speed_capabilities().values())
    path = Path(directory)/'diagnose.sqlite'
    q = Reports(path)
    q.stock = None
    q.voices = tuple(studio.capabilities()['voices'])
    q.dual = Dual(path,q.owner)
    app = create_app(path,studio=studio,dual=q.dual)
    mid = q.create_manager('Илья','agro')['id']
    cid = q.create_campaign(mid,'Проверка режимов','agro')['id']
    draft = q.campaign(cid)
    q.publish(cid,q.preview(cid,draft['version'],draft['manager_version'])['token'],uuid4().hex)
    version = q.campaign(cid)['published_version']

    with serve(app) as base, ExitStack() as stack:
        def session(channel):
            call=PhoneDialogue(studio,q,cid,version,dual_example='vat',channel=channel)
            stack.callback(call.close)
            return call
        p = ctx.new_page()
        stack.callback(p.close)
        errors=[]
        p.on('pageerror',lambda e: errors.append(str(e)))
        p.set_default_timeout(10000)
        p.goto(base+'/?screen=1&campaign='+cid)
        p.locator('[data-speed-open]').click()
        url = base+'/api/campaigns/'+cid+'/speed'
        def apply(mode):
            for channel in ('studio','browser','engine'):
                card=p.locator('[data-speed-channel='+channel+']')
                card.locator('[name=mode]').select_option(mode)
                for key in ('partial','text','audio','plan','adaptive'):
                    card.locator('[name='+key+']').check()
            with p.expect_response(url) as saved:
                p.locator('[data-speed-save]').click()
            assert saved.value.ok
            states=saved.value.json()['effective']
            for channel,call in calls.items():
                target=states[channel]
                assert call.speed.flags==target and call.speed.mode==mode
                p.locator(f'[data-speed-channel={channel}] [data-speed-mode={mode}]').wait_for()
            engine=p.locator('[data-speed-channel=engine] [data-speed-mode=off]')
            assert states['engine']['reasons'] and 'Piper' in engine.inner_text()

        calls={channel:session(channel) for channel in ('studio','browser')}
        assert all(not call.speed.enabled for call in calls.values())
        p.locator('.speed-panel [name=enabled]').check()
        apply('observe')
        apply('active')
        stop = p.locator('[data-speed-stop]')
        stop.wait_for()
        active = calls['browser']
        active.prime()
        limit = monotonic()+5
        while not active.speed.counts['piper_start'] and monotonic()<limit:
            sleep(.002)
        with active.speed.lock:
            entries = tuple(active.speed.map.values())
            assert entries and active.speed.counts['piper_start']
            ended_before = active.speed.counts['piper_end']
        with p.expect_response(url) as halted:
            stop.click()
        assert halted.value.ok and not halted.value.json()['enabled']
        assert all(not call.speed.enabled and not call.speed.map and call.speed.draft is None
                   for call in calls.values())
        assert all(entry.stop.is_set() and entry.audio is None for entry in entries)
        limit = monotonic()+8
        while not active.speed.counts['piper_end'] and not active.speed.counts['miss'] and monotonic()<limit:
            sleep(.01)
        assert not active.speed.map and not active.speed.counts['first_sent']
        assert all(entry.audio is None for entry in entries)
        with p.expect_response(url) as refreshed:
            p.locator('[data-speed-reload]').click()
        assert refreshed.value.ok
        counts=refreshed.value.json()['counters']
        p.get_by_text('Настройки обновлены.',exact=True).wait_for()
        assert not counts['engine'] and not counts['studio']
        assert not counts['browser'].get('first_sent')
        assert counts['browser'].get('miss',0)==active.speed.counts['miss']
        assert all(type(total) is int and total>=0 for total in counts['browser'].values())
        for channel in ('studio','browser','engine'):
            details=p.locator(f'[data-speed-channel={channel}] details')
            assert details.count()==int(bool(counts[channel]))
            if counts[channel]:
                details.locator('summary').click()
                summary=details.inner_text()
                assert 'Промахи · '+str(counts[channel].get('miss',0)) in summary
                assert 'Воспроизведено полностью · 0' in summary
                assert 'Обычный ответ · 0' in summary and 'Ранний звук · 0' in summary
                assert all(k not in summary for k in (cid,mid,'Илья','Проверка режимов'))
        print('Diagnostics after reload',counts,flush=True)
        assert not session('browser').speed.enabled
        assert not session('studio').speed.enabled
        assert q.campaign(cid)['published_version']==version
        with q.db() as db:
            for t in ('attempt_jobs','attempts','attempt_cards','dual_jobs','dual_audit',
                      'refusals','refusal_events','refusal_holds'):
                assert not db.execute('SELECT 1 FROM '+t).fetchone(), t
        assert not errors,errors
        print('Live owners off / observe / active / off. Engine unavailable with reason. '
              'No dial, no provider, no refusal, no publication change.')
        print('Real Piper',dict(start=active.speed.counts['piper_start'],before_click=ended_before,
              finished=active.speed.counts['piper_end'],late_or_failed=active.speed.counts['miss'],
              empty_buffers=len(entries),sent=active.speed.counts['first_sent']),flush=True)


if __name__=='__main__':
    with ExitStack() as stack:
        d=stack.enter_context(TemporaryDirectory())
        if '--models' in sys.argv or '--diagnose' in sys.argv:
            from voice12_models import studio as models
            studio=stack.enter_context(models(SimpleNamespace(gpu_layers=0)))
        else:
            studio=LocalStudio()
        pw=stack.enter_context(sync_playwright())
        browser=pw.firefox.launch() if '--firefox' in sys.argv else pw.chromium.launch(args=['--disable-background-networking'])
        stack.callback(browser.close)
        check(browser.new_context(viewport=dict(width=1380,height=920)),d,studio)
        if '--diagnose' in sys.argv:
            diagnose(browser.new_context(viewport=dict(width=1380,height=920)),d,studio)
