"""Verify the deployed Studio's same-origin requests. No call is confirmed.

Run with a public demo's HTTPS origin and campaign ID; select an installed
Playwright browser via --browser. Uses the real Studio client and server.
"""
import argparse
import re
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def verify(origin, campaign, browser_name):
    endpoint = f'{origin}/api/campaigns/{campaign}/browser-phone'
    with sync_playwright() as pw:
        browser = getattr(pw, browser_name).launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(12000)
            page.goto(f'{origin}/?screen=2&campaign={campaign}&tab=contacts')
            page.locator('#bp-panel').wait_for()
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url == endpoint) as result:
                page.evaluate("""async () => {
                  try {
                    await api(campaign('/browser-phone'), 'POST', {confirm:false,contact_ids:[]});
                  } catch { return; }
                  throw Error('Unconfirmed command accepted');
                }""")
            response = result.value
            headers = response.request.all_headers()
            assert response.status == 422, f'Expected application validation, got {response.status}'
            assert response.json()['detail']['message'] == 'Подтвердите действие в интерфейсе'
            assert headers.get('origin') == origin
            assert headers.get('referer', '') in ('', origin, origin + '/')
            assert headers.get('x-csrf-token')
            assert response.request.post_data_json == {'confirm': False, 'contact_ids': []}
            print(f'{browser_name}: origin present, no URL parameters disclosed, unconfirmed call rejected')
        finally:
            browser.close()


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('origin')
    args.add_argument('campaign')
    args.add_argument('--browser', choices=('firefox', 'chromium'), default='firefox')
    options = args.parse_args()
    base = options.origin.rstrip('/')
    url = urlsplit(base)
    if (url.scheme != 'https' or not url.hostname or url.username or url.password
            or url.path or url.query or url.fragment or not re.fullmatch('[a-zA-Z0-9_-]+', options.campaign)):
        args.error('Expected an HTTPS origin and a single campaign ID')
    verify(base, options.campaign, options.browser)
