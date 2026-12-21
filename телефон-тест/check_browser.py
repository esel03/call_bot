"""Run against a disposable loopback Studio with two pre-imported test contacts.

TEST_CAMPAIGN=<id> TEST_CONTACT_IDS=1,2 python check_browser.py http://127.0.0.1:PORT /tmp/shots
TEST_ENTRY can point to a protected file with a one-use ticket or cookie:<session>.
TEST_VOICE=1 adds a separate synthetic caller speaking through the real PBX.
No microphone is granted. Both calls use the browser's real listen-only controls.
"""
import argparse
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import sync_playwright

NUMBERS = ('+12025550103', '+12025550104')


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def wait(page, condition, message, seconds=15):
    until = time.monotonic() + seconds
    while not condition():
        check(time.monotonic() < until, message)
        page.wait_for_timeout(100)


def run(browser, origin, folder, campaign, contacts):
    operator = browser.new_context()
    context = browser.new_context(viewport={'width': 1360, 'height': 850})
    page = context.new_page()
    page.set_default_timeout(12000)
    endpoint = f'{origin}/api/campaigns/{campaign}/browser-phone'
    errors = []
    audio = dict.fromkeys(NUMBERS, 0)
    rings = {}

    def observe(ws):
        if urlsplit(ws.url).path != '/phone-test/ws':
            return
        number = None

        def sent(frame):
            nonlocal number
            if isinstance(frame, str):
                data = json.loads(frame)
                if data.get('op') == 'register':
                    number = data['number']

        def received(frame):
            if isinstance(frame, str):
                data = json.loads(frame)
                if data.get('state') == 'ringing':
                    rings[number] = data['call_id']
            elif number in audio and any(frame):
                audio[number] += len(frame)

        ws.on('framesent', sent)
        ws.on('framereceived', received)

    def shot(tab, name):
        check(tab.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'),
              f'Horizontal overflow on {name}')
        tab.screenshot(path=folder / f'{name}.png', full_page=True)

    def register(tab, number):
        tab.locator('#phone-number').fill(number)
        tab.locator('#register').click()

    def card(number, state):
        return page.locator(f'[data-number="{number}"][data-state="{state}"]')

    def content(response):
        check(response.ok, f'Studio HTTP {response.status}')
        return response.json()

    def snapshot():
        return content(operator.request.get(endpoint, max_redirects=0))

    def dial(numbers):
        before = snapshot()
        by_number = {item['phone']: item for item in before['contacts']}
        for number in numbers:
            check(by_number[number]['status'] == 'ready', 'Test contact not ready')
        body = {key: before[key] for key in ('config_version', 'manager_version')}
        body.update(command_id=str(uuid4()), confirm=True,
                    contact_ids=[by_number[n]['contact_id'] for n in numbers])
        content(operator.request.post(endpoint, data=body, max_redirects=0,
                                     headers={'Origin': origin, 'X-CSRF-Token': csrf}))
        for number in numbers:
            card(number, 'ringing').wait_for()
        check(len({rings[n] for n in numbers}) == len(numbers), 'Call IDs must be distinct')

    def matches(expected):
        calls = {call['call_id']: call for call in snapshot()['calls']}
        return all(rings[n] in calls and calls[rings[n]]['status'] == state
                   and calls[rings[n]]['phone'] == n
                   and calls[rings[n]]['contact_id'] == known[n] for n, state in expected.items())

    first, second = NUMBERS
    if entry := os.environ.get('TEST_ENTRY'):
        ticket = Path(entry).read_bytes().strip()
        if re.fullmatch(rb'cookie:[a-f0-9]{64}', ticket):
            operator.add_cookies([dict(name='agrobot_owner_session', url=origin + '/',
                                       value=ticket[7:].decode('ascii'), httpOnly=True, sameSite='Strict')])
        else:
            check(re.fullmatch(rb'[a-f0-9]{64}', ticket), 'Bad ticket file')
            response = operator.request.post(origin + '/_enter', data=ticket, max_redirects=0,
                                             headers={'Origin': origin, 'Content-Type': 'text/plain'})
            check(response.status == 204, 'Laboratory login failed')
        del ticket
        denied = context.request.get(origin + '/api/tree', max_redirects=0)
        check(denied.status in (401, 403), 'Anonymous handset has operator access')
    csrf = content(operator.request.get(origin + '/api/tree', max_redirects=0))['csrf']
    known = {c['phone']: c['contact_id'] for c in snapshot()['contacts'] if c['phone'] in NUMBERS}
    check(set(known) == set(NUMBERS) and sorted(known.values()) == sorted(contacts),
          'Expected two imported laboratory numbers')
    page.on('pageerror', lambda error: errors.append(error.name))
    page.on('websocket', observe)
    page.goto(origin + '/phone-test/#stand')
    for number in NUMBERS:
        register(page, number)
        card(number, 'ready').wait_for()
    shot(page, '01-ready')

    duplicate = browser.new_page(viewport={'width': 390, 'height': 844})
    duplicate.on('pageerror', lambda error: errors.append(error.name))
    duplicate.goto(origin + '/phone-test/#single')
    register(duplicate, first)
    duplicate.locator('#alert').wait_for()
    check('уже подключ' in duplicate.locator('#alert').inner_text().lower() and
          not duplicate.locator('[data-state=ready]').is_visible(), 'Duplicate number accepted')
    shot(duplicate, '02-duplicate-mobile')
    duplicate.reload()
    register(duplicate, '+12025550199')
    duplicate.locator('#alert').wait_for()
    check('не найден' in duplicate.locator('#alert').inner_text().lower(),
          'Non-imported phone was not rejected by the server')
    duplicate.close()

    dial(NUMBERS)
    check(matches({n: 'ringing' for n in NUMBERS}), 'Wrong ringing routes')
    shot(page, '03-ringing')
    for number in NUMBERS:
        card(number, 'ringing').locator('[data-act=listen]').click()
        card(number, 'connected').wait_for()
    wait(page, lambda: min(audio.values()) >= 6400, 'No inbound PCM on one of the calls', 45)
    check(matches({n: 'connected' for n in NUMBERS}), 'Calls not both connected')
    card(first, 'connected').locator('[data-act=focus]').click()
    wait(page, lambda: card(first, 'connected').get_attribute('data-focus') == 'true'
         and card(second, 'connected').get_attribute('data-focus') == 'false', 'Audio focus not isolated')
    shot(page, '04-listening')
    card(first, 'connected').locator('[data-act=hangup]').click()
    wait(page, lambda: matches({first: 'completed', second: 'connected'}), 'Call isolation failed')
    card(first, 'ready').wait_for()
    card(second, 'connected').wait_for()
    shot(page, '05-independent')
    card(second, 'connected').locator('[data-act=hangup]').click()
    wait(page, lambda: matches({n: 'completed' for n in NUMBERS}), 'Hangup not confirmed')
    card(second, 'ready').wait_for()
    # Reuse the now-free line, check refusal and ensure no extra call on the other line.
    previous = rings[first]
    page.set_viewport_size({'width': 390, 'height': 844})
    page.locator('#theme').click()
    dial([first])
    check(rings[first] != previous, 'New call reused an old ID')
    card(second, 'ready').wait_for()
    shot(page, '06-new-ring-mobile')
    card(first, 'ringing').locator('[data-act=reject]').click()
    wait(page, lambda: matches({first: 'rejected', second: 'completed'}), 'Refusal not confirmed')
    card(first, 'ready').wait_for()
    check(not errors, f'Browser errors: {errors}')
    context.close()
    until = time.monotonic() + 8
    while not set(NUMBERS) <= {c['phone'] for c in snapshot()['contacts'] if c['status'] == 'offline'}:
        check(time.monotonic() < until, 'Phones not released')
        time.sleep(.1)
    report = dict(ok=True, browser_calls=3, answered=2, rejected=1, non_silent_bytes=list(audio.values()),
                  duplicate_rejected=True, isolated=True, microphone=False, anonymous_registration=True)
    if os.environ.get('TEST_VOICE') == '1':
        from runpy import run_path
        voice = run_path(str(Path(__file__).with_name('check_voice.py')))
        report['voice'] = voice['run_voice'](operator.request, origin, campaign, csrf, first, known[first])
    operator.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('origin')
    parser.add_argument('screenshots', type=Path)
    args = parser.parse_args()
    origin = args.origin.rstrip('/')
    check(re.fullmatch(r'http://(?:localhost|127\.0\.0\.1|\[::1\]):[0-9]{1,5}', origin)
          and urlsplit(origin).port, 'Explicit HTTP loopback port required')
    campaign = os.environ['TEST_CAMPAIGN']
    check(re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', campaign), 'Invalid campaign ID')
    ids = [int(value) for value in os.environ['TEST_CONTACT_IDS'].split(',')]
    check(len(ids) == len(set(ids)) == 2, 'Two contact IDs required')
    folder = args.screenshots.resolve()
    source = Path(__file__).resolve().parent
    check(source.name != 'телефон-тест' or not folder.is_relative_to(source.parent),
          'Keep screenshots outside the repository')
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            print(json.dumps(run(browser, origin, folder, campaign, ids)))
        finally:
            browser.close()


if __name__ == '__main__':
    main()
