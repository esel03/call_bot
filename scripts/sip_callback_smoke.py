"""Run one isolated, synthetic, real SIP callback and pause its future successor."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time

import httpx

from sip_stand_smoke import command_id, request, result_summary, start_campaign


FIXTURES = ('+12025550193', '+12025550191', '+12025550190')


def main(output, timeout, fixture):
    if (os.environ.get('CALL_BOT_MODE') != 'live'
            or fixture not in os.environ.get('CALL_BOT_ALLOWED_TARGETS', '').split(',')):
        raise RuntimeError('The dedicated local callback fixture must be authorized')
    report = {}
    with httpx.Client(auth=(os.environ.get('CALL_BOT_ADMIN_USER', 'admin'),
                            os.environ['CALL_BOT_ADMIN_PASSWORD']), timeout=10) as client:
        tree = request(client, 'GET', '/api/tree')
        if not tree['studio']['dial']:
            raise RuntimeError('Live dialer unavailable')
        client.headers.update({'x-csrf-token': tree['csrf'], 'content-type': 'application/json'})
        cid, run_id = start_campaign(client, [fixture], manager_name='Анна' if fixture == '+12025550190' else None)
        path = '/api/campaigns/' + cid
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                report = result_summary(client, cid, run_id)
                if any(attempt.get('result_axes') for attempt in report['attempts']):
                    break
                time.sleep(2)
            queue = request(client, 'GET', path + '/queue?run_id=' + run_id)
            report['successors_before_pause'] = [job for job in queue['jobs'] if job['basis'] == 'schedule_date']
        finally:
            # Preserve the accepted promise/job for inspection, but prevent this
            # synthetic recipient from automatically receiving its future call.
            queue = request(client, 'GET', path + '/queue?run_id=' + run_id)
            if 'campaign' not in queue['pauses']:
                request(client, 'POST', path + '/commands', dict(kind='pause', level='campaign',
                        version=queue['version'], run_id=run_id, command_id=command_id()))
            queue = request(client, 'GET', path + '/queue?run_id=' + run_id)
            report.update(campaign_id=cid, run_id=run_id, fixture=fixture, post_test_state=queue['state'],
                          pause_levels=queue['pauses'], successors_after_pause=[job for job in queue['jobs']
                          if job['basis'] == 'schedule_date'])
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
            print(json.dumps(report, ensure_ascii=False), flush=True)
    attempts = report.get('attempts', [])
    assert len(attempts) == 1 and attempts[0]['status'] == 'answered', 'One answered attempt required'
    result = attempts[0]
    assert result['recording_state'] == 'ready' and len(result['tracks']) == 2, 'Expected both actual recordings'
    assert all(t['digest_matches'] and t['sample_rate'] == 16000 and t['frames'] > 0 for t in result['tracks'])
    assert sum(u['speaker'] == 'customer' for u in result['transcript']) >= 2, 'Expected actual callback and assent'
    assert result['result_axes']['next_action'] == 'schedule_date', 'Confirmed callback not demonstrated'
    jobs = report['successors_before_pause']
    assert len(jobs) == 1, 'Expected exactly one successor job'
    due = datetime.fromisoformat(jobs[0]['due_at']).astimezone(timezone.utc)
    expected_date = (datetime.fromisoformat(result['ended_at']).astimezone(timezone.utc) + timedelta(days=1)).date()
    assert (due.date(), due.hour, due.minute) == (expected_date, 18, 30), 'Unexpected promised slot'
    assert report['post_test_state'] == 'paused' and 'campaign' in report['pause_levels']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('/tmp/callbot-sip-callback.json'))
    parser.add_argument('--timeout', type=int, default=90)
    parser.add_argument('--fixture', choices=FIXTURES, default=FIXTURES[0])
    args = parser.parse_args()
    main(args.output, args.timeout, args.fixture)
