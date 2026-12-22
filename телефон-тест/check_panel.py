"""Exercise manual routing and cancellation through a disposable loopback Studio.

Run with TEST_ENTRY, TEST_CAMPAIGN and TEST_CONTACT_IDS set in the test namespace:
    python -IB телефон-тест/check_panel.py /tmp/panel-shots
Only the two imported laboratory numbers below are accepted. No SIP or microphone.
"""
import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ORIGIN = 'http://127.0.0.1:8765'
FIRST, SECOND = '+12025550103', '+12025550104'


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def open_session(context):
    entry = Path(os.environ['TEST_ENTRY']).read_text('ascii').strip()
    check(re.fullmatch(r'cookie:[a-f0-9]{64}', entry), 'Invalid lab session file')
    context.add_cookies([dict(name='agrobot_owner_session', value=entry[7:],
                              url=ORIGIN + '/', httpOnly=True, sameSite='Strict')])


def run(context, folder, campaign, contacts):
    open_session(context)
    endpoint = f'{ORIGIN}/api/campaigns/{campaign}/browser-phone'
    errors, posts, rings = [], [], []

    def snapshot():
        response = context.request.get(endpoint, max_redirects=0)
        check(response.ok, f'Laboratory preflight HTTP {response.status}')
        return response.json()

    def shot(tab, name):
        check(tab.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'),
              f'Horizontal overflow on {name}')
        tab.screenshot(path=folder / f'{name}.png', full_page=True)

    def ws_opened(socket):
        if urlsplit(socket.url).path != '/phone-test/ws':
            return

        def receive(frame):
            if isinstance(frame, str):
                payload = json.loads(frame)
                if payload.get('state') == 'ringing':
                    rings.append((payload.get('number'), payload.get('call_id')))

        socket.on('framereceived', receive)

    def on_request(request):
        if request.method == 'POST':
            posts.append(request.url)

    before = snapshot()
    by_number = {item['phone']: item['contact_id'] for item in before['contacts'] if item['phone'] in (FIRST, SECOND)}
    check(set(by_number) == {FIRST, SECOND}
          and set(by_number.values()) == contacts, 'Unexpected lab contacts')
    check(not before.get('reason') and all(v['status'] == 'offline' for v in before['contacts'])
          and not any(v['active'] for v in before['calls']), 'Laboratory is busy or unavailable')
    history = {v['call_id'] for v in before['calls']}

    page = context.new_page()
    page.on('pageerror', lambda exc: errors.append(exc.name))
    page.on('request', on_request)
    page.goto(f'{ORIGIN}/?screen=2&campaign={campaign}')
    page.locator('[data-act=tab][data-id=contacts]').click()
    panel = page.locator('#bp-panel')
    start = panel.locator('[data-act=q-browser-call]')
    expect(start).to_be_disabled()
    link = page.locator('a[href="/phone-test/"][target="_blank"]')
    with context.expect_page() as popup:
        link.click()
    phone = popup.value
    phone.on('websocket', ws_opened)
    phone.on('pageerror', lambda exc: errors.append(exc.name))
    phone.wait_for_url(ORIGIN + '/phone-test/**')
    check(phone.evaluate('window.opener === null'), 'Handset can control Studio tab')

    def register(number):
        phone.locator('#phone-number').fill(number)
        phone.locator('#register').click()
        phone.locator(f'[data-number="{number}"][data-state="ready"]').wait_for()

    register(FIRST)
    page.bring_to_front()
    selected = [page.locator(f'input[data-contact="{by_number[n]}"]') for n in (FIRST, SECOND)]
    for box in selected:
        box.check()
    panel.locator('[data-act=browser-refresh]').click()
    expect(panel.locator('#bp-info')).to_contain_text('Готовы 1 из 2')
    shot(page, 'panel-01-selected')
    start.click()
    form = page.locator('#modal-form')
    expect(form.locator('.bp-confirm')).to_contain_text('Готовы 1 из 2')
    for number, status in ((FIRST, 'Готов'), (SECOND, 'Не в сети')):
        expect(form.locator('.bp-call').filter(has_text=number)).to_contain_text(status)
    check(not form.locator('input:checked').count(), 'Unexpected permission enabled')
    check(not posts and not rings, 'An action was sent before operator confirmation')
    shot(page, 'panel-02-confirm')

    def response_for(method, suffix=''):
        return lambda r: r.url == endpoint + suffix and r.request.method == method

    with page.expect_response(response_for('POST'), timeout=30000) as dial:
        form.locator('button[type=submit]').click()
    check(dial.value.ok, f'Browser call HTTP {dial.value.status}')
    body = dial.value.request.post_data_json
    check(body.get('contact_ids') == [by_number[FIRST]] and body.get('confirm') is True
          and 'source_id' not in body and not body.get('check_stock'), 'Wrong contacts or permissions')
    new = [v for v in dial.value.json()['calls'] if v['call_id'] not in history]
    check(len(new) == 1 and new[0]['phone'] == FIRST and new[0]['status'] == 'ringing',
          'Unexpected call routing')
    call_id = new[0]['call_id']
    phone.locator(f'[data-number="{FIRST}"][data-state="ringing"]').wait_for()
    stop = panel.locator('[data-act=browser-stop]')
    expect(stop).to_have_attribute('data-id', call_id)
    expect(panel.locator('.bp-call').first).to_contain_text('Идёт вызов')
    # Wait for the Studio's own poll without clicking refresh.
    with page.expect_response(response_for('GET'), timeout=8000) as poll:
        shot(phone, 'panel-03-incoming')
    check(poll.value.ok and any(v['call_id'] == call_id and v['active']
                                for v in poll.value.json()['calls']), 'Automatic refresh failed')
    shot(page, 'panel-04-ringing')
    with page.expect_response(response_for('POST', '/stop')) as cancel:
        stop.click()
    check(cancel.value.ok and cancel.value.request.post_data_json == {'call_id': call_id},
          'Wrong cancellation request')
    expect(stop).to_have_count(0)
    latest = panel.locator('.bp-call').first
    expect(latest).to_contain_text(FIRST)
    expect(latest).to_contain_text('Отменён')
    for box in selected:
        expect(box).to_be_checked()
    phone.locator(f'[data-number="{FIRST}"][data-state="ready"]').wait_for()
    shot(page, 'panel-05-cancelled')

    # A formerly offline number must not be dialled when it connects later.
    phone.locator('#stand').click()
    register(SECOND)
    page.reload()
    page.locator('[data-act=tab][data-id=contacts]').click()
    expect(latest).to_contain_text('Отменён')
    page.wait_for_timeout(4500)
    after = snapshot()
    added = [v for v in after['calls'] if v['call_id'] not in history]
    check(len(added) == 1 and added[0]['call_id'] == call_id and added[0]['status'] == 'cancelled'
          and not added[0]['active'] and all(v['status'] == ('ready' if v['phone'] in (FIRST, SECOND) else 'offline') for v in after['contacts']),
          'Call was repeated or a test number remained busy')
    check(posts == [endpoint, endpoint + '/stop'] and rings == [(FIRST, call_id)],
          'Duplicate ringing or unexpected Studio action')
    check(not errors, f'JavaScript errors: {errors}')
    shot(phone, 'panel-06-no-redial')
    return dict(ok=True, selected=2, ringing=1, cancelled=1, repeat=0, automatic_poll=True,
                reload_checked=True, late_registration_checked=True, observation_ms=4500)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('screenshots', type=Path)
    folder = parser.parse_args().screenshots.resolve()
    source = Path(__file__).resolve().parent
    check(source.name != 'телефон-тест' or not folder.is_relative_to(source.parent),
          'Keep screenshots outside the repository')
    campaign = os.environ['TEST_CAMPAIGN']
    check(re.fullmatch(r'[A-Za-z0-9_-]{1,128}', campaign), 'Invalid campaign ID')
    ids = os.environ['TEST_CONTACT_IDS'].split(',')
    check(len(ids) == 2 and all(v.isdecimal() for v in ids)
          and len(set(map(int, ids))) == 2, 'Expected two distinct contact IDs')
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            context = browser.new_context(viewport={'width': 1360, 'height': 850})
            context.set_default_timeout(12000)
            print(json.dumps(run(context, folder, campaign, set(map(int, ids)))))
        finally:
            browser.close()


if __name__ == '__main__':
    main()
