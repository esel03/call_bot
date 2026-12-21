"""Replay real terminal events and an expired Post-Call lease on a disposable DB copy."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import time
from uuid import uuid4

from agrobot.autonomous import LineEvents
from agrobot.storage import connect
from integration.postcall import LivePostCallWorker


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def state(db, aid):
    attempt = dict(db.execute('SELECT * FROM attempts WHERE attempt_id=?', (aid,)).fetchone())
    scope = attempt['run'], attempt['contact_id']
    queries = {
        'card': ('SELECT * FROM attempt_cards WHERE run=? AND contact_id=?', scope),
        'results': ('SELECT * FROM post_call_results WHERE attempt_id=?', (aid,)),
        'jobs': ('SELECT * FROM attempt_jobs WHERE run=? AND contact_id=? ORDER BY job_id', scope),
        'packet': ('''SELECT * FROM reservation_progress WHERE run=? AND json_extract(packet,'$.attempt_id')=?''',
                   (scope[0], aid)),
    }
    rows = {key: [dict(row) for row in db.execute(sql, params)] for key, (sql, params) in queries.items()}
    rows['attempt'] = attempt
    return rows


def snapshot(copied, aid):
    with closing(connect(copied)) as db:
        return state(db, aid)


def main(path, aid):
    # This command must never replay into the authoritative server DB. The host
    # acceptance script creates and removes a uniquely named private copy.
    path = path.resolve()
    if path.name != 'clone.sqlite' or not path.parent.name.startswith('acceptance-recovery-'):
        raise ValueError('A disposable acceptance DB is required')
    live = Path('/state/live.sqlite').resolve()
    if path == live or not path.is_file() or path.samefile(live):
        raise ValueError('The authoritative DB must not be changed')
    with closing(sqlite3.connect(f'{live.as_uri()}?mode=ro', uri=True)) as source, closing(connect(path)) as db:
        source.row_factory = sqlite3.Row
        initial = db.execute('SELECT * FROM attempts WHERE attempt_id=?', (aid,)).fetchone()
        assert initial and initial['started_at'] and not initial['ended_at'], 'Need actual preterminal snapshot'
        assert initial['status'] in ('dialing', 'ringing')
        owner = db.execute('SELECT owner_id FROM attempt_runs WHERE id=?', (initial['run'],)).fetchone()[0]
        watermark = db.execute('SELECT max(rowid) FROM attempt_events WHERE attempt_id=?', (aid,)).fetchone()[0]
        events = [json.loads(row[0]) for row in source.execute('''SELECT request FROM attempt_events
            WHERE attempt_id=? AND rowid>? AND kind='on_call_event' AND outcome='applied' ORDER BY rowid''',
            (aid, watermark))]
        assert events and any(event['status'] in ('no_answer', 'line_ended') for event in events)
    replay = LineEvents(path, owner)
    receipts = [replay(event) for event in events]
    assert all(receipt['outcome'] == 'applied' for receipt in receipts), 'Actual terminal replay failed'
    saved = snapshot(path, aid)
    assert saved['attempt']['status'] == 'no_answer' and saved['attempt']['ended_at']
    assert not saved['results'] and len(saved['packet']) == 1 and saved['packet'][0]['background'] == 'queued'

    class NoVoiceOrExtraction:
        def extract_sync(self, *_):
            raise AssertionError('No-answer recovery must not call a model')

    epoch = time()
    stale = LivePostCallWorker(NoVoiceOrExtraction(), lease_seconds=1, clock=lambda: epoch)
    restarted = LivePostCallWorker(NoVoiceOrExtraction(), lease_seconds=15, clock=lambda: epoch + 2)
    with closing(connect(path)) as db:
        stale._install(db)
        first = dict(stale._claim(db, owner))
        second = dict(restarted._claim(db, owner))
    assert json.loads(first['packet'])['attempt_id'] == aid == json.loads(second['packet'])['attempt_id']
    assert first['packet'] == second['packet'] and second['callbot_generation'] == first['callbot_generation'] + 1
    assert second['callbot_tries'] == first['callbot_tries'] + 1
    # The former owner returns late after the new owner has obtained its lease.
    assert stale._perform(str(path), first) is None
    assert not snapshot(path, aid)['results']
    decision_id = restarted._perform(str(path), second)
    assert decision_id
    committed = snapshot(path, aid)
    assert len(committed['results']) == 1 and committed['results'][0]['decision_id'] == decision_id
    assert len([job for job in committed['jobs'] if job['basis'] == 'retry']) == 1
    with closing(connect(path)) as db:
        assert restarted._claim(db, owner) is None, 'Completed work was claimed twice'

    terminal = next(event for event in reversed(events) if event['status'] in ('no_answer', 'line_ended'))
    exact = replay(terminal)
    exact_again = replay(terminal)
    assert exact == exact_again and exact['outcome'] == 'applied'
    repeated = replay(dict(terminal, event_id='acceptance-duplicate-' + uuid4().hex))
    conflicting = replay(dict(terminal, status='busy' if terminal['status'] != 'busy' else 'no_answer'))
    after = snapshot(path, aid)
    assert conflicting['outcome'] == 'reconcile', 'Conflicting terminal ID must require reconciliation'
    assert committed == after, 'Duplicate/conflicting event changed business state'
    assert len(after['results']) == 1
    print(encoded(dict(attempt_id=aid, actual_events=[dict(status=event['status'],
                  occurred_at=event['occurred_at'], event_id=event['event_id']) for event in events],
                  replay_receipts=receipts, preterminal_status=initial['status'],
                  packet_digest=sha256(first['packet'].encode()).hexdigest(),
                  expired_generation=first['callbot_generation'], reclaimed_generation=second['callbot_generation'],
                  stale_finalize_blocked=True, decision_id=decision_id, decision_count=1,
                  successor_count=1, exact_replay=exact, second_id_replay=repeated,
                  conflicting_replay=conflicting, business_state_unchanged=True,
                  authoritative_database_changed=False, result='passed')))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--clone', type=Path, required=True)
    parser.add_argument('--attempt', required=True)
    args = parser.parse_args()
    main(args.clone, args.attempt)
