"""Verify a real local ringing timeout and its durable bounded retry job."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import time

import httpx

from sip_stand_smoke import command_id, request, result_summary, start_campaign


FIXTURE = '+12025550189'


def main(output, timeout):
    if (os.environ.get('CALL_BOT_MODE') != 'live'
            or FIXTURE not in os.environ.get('CALL_BOT_ALLOWED_TARGETS', '').split(',')):
        raise RuntimeError('The dedicated local unanswered fixture must be authorized')
    report = {}
    with httpx.Client(auth=(os.environ.get('CALL_BOT_ADMIN_USER', 'admin'),
                            os.environ['CALL_BOT_ADMIN_PASSWORD']), timeout=10) as client:
        tree = request(client, 'GET', '/api/tree')
        if not tree['studio']['dial']:
            raise RuntimeError('Live dialer unavailable')
        client.headers.update({'x-csrf-token': tree['csrf'], 'content-type': 'application/json'})
        cid, run_id = start_campaign(client, [FIXTURE], manager_name='Тест недозвона')
        path = '/api/campaigns/' + cid
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                report = result_summary(client, cid, run_id)
                if any(attempt.get('result_axes') for attempt in report['attempts']):
                    break
                time.sleep(2)
            queue = request(client, 'GET', path + '/queue?run_id=' + run_id)
            report['retry_before_pause'] = [job for job in queue['jobs'] if job['basis'] == 'retry']
        finally:
            queue = request(client, 'GET', path + '/queue?run_id=' + run_id)
            if 'campaign' not in queue['pauses']:
                request(client, 'POST', path + '/commands', dict(kind='pause', level='campaign',
                        version=queue['version'], run_id=run_id, command_id=command_id()))
            queue = request(client, 'GET', path + '/queue?run_id=' + run_id)
            report.update(fixture=FIXTURE, campaign_id=cid, run_id=run_id,
                          pause_levels=queue['pauses'], post_test_state=queue['state'],
                          retry_after_pause=[job for job in queue['jobs'] if job['basis'] == 'retry'])
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
            print(json.dumps(report, ensure_ascii=False), flush=True)
    attempts = report.get('attempts', [])
    assert len(attempts) == 1, 'Expected exactly one completed fixture attempt before pause'
    attempt = attempts[0]
    assert attempt['status'] == 'no_answer' and attempt['result_axes']['technical_status'] == 'no_answer'
    assert not attempt.get('answered_at') and attempt['recording_state'] == 'no_answer'
    assert not attempt['tracks'] and not attempt['transcript'] and not attempt['has_refusal']
    assert attempt['result_axes']['next_action'] == 'retry', 'Expected bounded retry decision'
    retries = report['retry_before_pause']
    assert len(retries) == 1, 'Expected exactly one retry job'
    assert datetime.fromisoformat(retries[0]['due_at']) > datetime.fromisoformat(attempt['ended_at'])
    assert 'campaign' in report['pause_levels'] and report['post_test_state'] == 'paused'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('/tmp/callbot-sip-no-answer.json'))
    parser.add_argument('--timeout', type=int, default=75)
    args = parser.parse_args()
    main(args.output, args.timeout)
