"""20e–20g: независимые часы исхода и конца, реальные HTTP/WS на loopback."""
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import product

import test_telephony as tel


OUTCOMES = {'BUSY': ('busy', 5), 'NOANSWER': ('no_answer', 9)}
SECOND = timedelta(seconds=1)


@contextmanager
def call(disputed=False):
    t = tel.TelephoneTests()
    try:
        t.setUp()
        adapter = t.adapter
        # Перемотка к retry не должна запускать отдельную проверку тайм-аута.
        t.adapter = lambda cfg, *args: adapter(dict(cfg, event_timeout=900), *args)
        # При споре нелинейные ресурсы первой попытки остаются занятыми.
        t.setup_line(capacity=2 if disputed else 1)
        t.originate()
        start = t.frame('Dial', 'start', 'Dialing', dialstatus='', sequence=1)
        if disputed:
            raw = start.copy()
            del raw['event_id'], raw['sequence']
            t.pbx.emit(raw)
            _, receipt = t.events.get(timeout=3)
            t.assertEqual((receipt['outcome'], t.state()['run']['spent']), ('reconcile', 0))
            t.places(1)
        t.receive(start, 'dial_started')
        yield t
    finally:
        t.doCleanups()


def pair(t, code, numbered=False):
    dial = t.frame('Dial', 'outcome', 'Down', dialstatus=code)
    end = t.frame('ChannelDestroyed', 'end', 'Down', cause=17 if code == 'BUSY' else 19)
    if numbered:
        dial['sequence'], end['sequence'] = 2, 3
    return dial, end


def deliver(t, frame):
    t.pbx.emit(frame)
    while True:
        event, receipt = t.events.get(timeout=3)
        if event.get('event_id') == frame['event_id']:
            return receipt
        # Известный промежуточный кадр может быть пропущен или журналирован.
        t.assertEqual(event.get('event_id'), 'mid')


def retry(t, code):
    state = t.state()
    t.assertEqual((state['run']['spent'], state['calls'], len(state['attempts'])), (1, [], 1))
    t.assertEqual(state['attempts'][0]['status'], OUTCOMES[code][0])
    jobs = [j for j in state['jobs'] if j['basis'] == 'retry']
    t.assertEqual(len(jobs), 1)
    jid = jobs[0]['job_id']
    t.f.jobs[jid] = t.f.jobs[t.j]
    return jid


def disputes(t):
    return [e['request'].get('event_id') for e in t.state()['journal'] if e['outcome'] == 'reconcile']


class AriEvidence(unittest.TestCase):
    def test_outcome_clock(self):
        for code, reverse, numbered in product(OUTCOMES, (False, True), (False, True)):
            with self.subTest(code=code, end_first=reverse, numbered=numbered), call() as t:
                dial, end = pair(t, code, numbered)
                if reverse:
                    deliver(t, end)
                result = deliver(t, dial)
                if not reverse:
                    deliver(t, end)
                self.assertEqual(deliver(t, dial), result)
                again = deliver(t, dict(dial, event_id='copy'))
                self.assertEqual((result['outcome'], again['outcome'], disputes(t)),
                                 ('applied', 'duplicate', []))
                jid = retry(t, code)
                t.places(0)
                t.f.now += timedelta(minutes=OUTCOMES[code][1])
                t.f.ok(jid)
                claim = t.f.claim(jid)
                deliver(t, dict(end, event_id='previous-generation'))
                t.places(1)
                self.assertEqual(t.f.claim(jid), claim)
                self.assertEqual(len(t.pbx.requests('POST')), 1)
        for fault in ('zero', 'early', 'changed', 'conflict'):
            with self.subTest(fault=fault), call() as t:
                dial, end = pair(t, 'BUSY', True)
                if fault == 'early':
                    bad = dict(end, timestamp=(t.f.now - 3 * SECOND).isoformat())
                elif fault == 'zero':
                    deliver(t, end)
                    bad = dict(dial, sequence=0)
                else:
                    deliver(t, dial)
                    bad = dict(dial, dialstatus='NOANSWER', event_id='other' if fault == 'conflict' else 'outcome')
                before = t.state()
                self.assertEqual(deliver(t, bad)['outcome'], 'reconcile')
                after = t.state()
                for key in ('attempts', 'jobs', 'resources', 'run'):
                    self.assertEqual(after[key], before[key], key)

    def test_retry_end_bound(self):
        for code, phase in product(OUTCOMES, ('before', 'at', 'after', 'reserved', 'sent', 'replacement')):
            with self.subTest(code=code, phase=phase), call() as t:
                dial, end = pair(t, code)
                deliver(t, dial)
                jid = retry(t, code)
                ended = t.f.now
                due = ended + timedelta(minutes=OUTCOMES[code][1])
                if phase in ('reserved', 'sent'):
                    t.f.now = due - SECOND
                    t.j = jid
                    t.reserve()
                    if phase == 'sent':
                        self.assertEqual(t.send()['outcome'], 'applied')
                if phase == 'replacement':
                    # Снимок после смены действующего плана на другой job.
                    t.sql('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                             SELECT run,'replacement',contact_id,basis,due_at,plan_version+1
                             FROM attempt_jobs WHERE job_id=?''', jid)
                    t.sql("UPDATE attempt_jobs SET state='cancelled' WHERE job_id=?", jid)
                    t.sql('UPDATE active_plans SET job_id=?, plan_version=plan_version+1 WHERE contact_id=?',
                          'replacement', t.cid)
                    plan = t.sql('SELECT * FROM active_plans')
                before = t.state()
                deliver(t, end)
                if phase in ('sent', 'replacement'):
                    after = t.state()
                    for key in ('jobs', 'reservations', 'resources', 'cards'):
                        self.assertEqual(after[key], before[key], key)
                    if phase == 'sent':
                        self.assertEqual(after['attempts'][-1], before['attempts'][-1])
                        self.assertEqual(len(t.pbx.requests('POST')), 2)
                    else:
                        self.assertEqual(t.sql('SELECT * FROM active_plans'), plan)
                    continue
                if phase == 'reserved':
                    cmd = dict(t.cmd, expected_version=t.state()['version'])
                    result = t.send(cmd)
                    self.assertEqual((result['outcome'] == 'applied', len(t.pbx.requests('POST'))), (False, 1))
                else:
                    t.f.now = due + {'before': -1, 'at': 0, 'after': 1}[phase] * SECOND
                    if phase == 'before':
                        t.f.deny(jid)
                        t.places(0)
                        t.f.now = due
                    t.f.ok(jid)
                    t.places(1)
                self.assertEqual(retry(t, code), jid)
                self.assertEqual(datetime.fromisoformat(t.state()['attempts'][0]['ended_at']), ended)
                self.assertEqual(datetime.fromisoformat(t.f.job(jid)['due_at']), due)

    def test_disputed_line_release(self):
        for code, reverse in product(OUTCOMES, (False, True)):
            with self.subTest(code=code, end_first=reverse), call(disputed=True) as t:
                dial, end = pair(t, code)
                claim = t.f.claim(t.j)
                if reverse:
                    receipt = deliver(t, end)
                    t.places(0)
                    deliver(t, dial)
                else:
                    deliver(t, dial)
                    t.places(1)
                    receipt = deliver(t, end)
                t.places(0)
                self.assertEqual(deliver(t, end), receipt)
                jid = retry(t, code)
                self.assertEqual(t.f.claim(jid), claim)
                self.assertEqual(claim[0], t.cid)
                self.assertTrue(disputes(t))
                t.f.now += timedelta(minutes=10)
                t.f.deny(jid)
                other, = t.f.group('other', [2], snapshot_id=t.config['snapshot_id'])
                t.f.ok(other)
                held = t.f.snap(other)['reservations']
                deliver(t, dict(end, event_id='repeat-end'))
                t.places(1)
                self.assertEqual(t.f.snap(other)['reservations'], held)
                self.assertEqual(t.f.claim(jid), claim)

    def test_answer_evidence(self):
        for reverse, late, numbered in product((False, True), repeat=3):
            with self.subTest(up_first=reverse, late=late, numbered=numbered), call() as t:
                answer = t.frame('Dial', 'answer', 'Up', dialstatus='ANSWER')
                up = t.frame('ChannelStateChange', 'up', 'Up')
                end = t.frame('ChannelDestroyed', 'end', 'Down', cause=16)
                if numbered:
                    answer['sequence'], up['sequence'], end['sequence'] = 2, 3, 4
                first, second = (up, answer) if reverse else (answer, up)
                t.receive(first, 'answered')
                cid = t.state()['calls'][0]['call_id']
                if late:
                    t.receive(end, 'line_ended')
                result = deliver(t, second)
                self.assertEqual(deliver(t, second), result)
                if not late:
                    t.receive(end, 'line_ended')
                state = t.state()
                self.assertEqual([c['call_id'] for c in state['calls']], [cid])
                self.assertEqual((state['run']['spent'], state['attempts'][0]['status']), (1, 'answered'))
                t.places(0)
                self.assertEqual(disputes(t), [])
        for fault in ('early', 'late', 'changed', 'busy'):
            with self.subTest(fault=fault), call() as t:
                t.receive(t.frame('ChannelStateChange', 'up', 'Up'), 'answered')
                if fault == 'late':
                    t.receive(t.frame('ChannelDestroyed', 'end', 'Down', cause=16), 'line_ended')
                bad = t.frame('Dial', 'up' if fault == 'changed' else 'bad', 'Up',
                              dialstatus='BUSY' if fault == 'busy' else 'ANSWER')
                if fault == 'early':
                    bad['timestamp'] = (t.f.now - 3 * SECOND).isoformat()
                before = t.state()
                self.assertEqual(deliver(t, bad)['outcome'], 'reconcile')
                after = t.state()
                for key in ('calls', 'attempts', 'jobs', 'run', 'resources'):
                    self.assertEqual(after[key], before[key], key)

    def test_dial_progress(self):
        for code, progress, late in product(OUTCOMES, ('PROGRESS', 'PROCEEDING', 'BROKEN'), (False, True)):
            with self.subTest(code=code, progress=progress, late=late), call() as t:
                mid = t.frame('Dial', 'mid', 'Dialing', dialstatus=progress)
                dial = t.frame('Dial', 'result', 'Down', dialstatus=code)
                if not late:
                    t.pbx.emit(mid)
                receipt = deliver(t, dial)
                if late:
                    t.pbx.emit(mid)
                    # Повтор служит барьером WS, даже если mid не передан ядру.
                    self.assertEqual(deliver(t, dial), receipt)
                jid = retry(t, code)
                t.f.now += timedelta(minutes=OUTCOMES[code][1])
                self.assertEqual(datetime.fromisoformat(t.f.job(jid)['due_at']), t.f.now)
                result = t.f.execute(jid, t.f.command(jid))
                self.assertEqual(len(t.pbx.requests('POST')), 1)
                if progress == 'BROKEN':
                    self.assertEqual(disputes(t), ['mid'])
                    self.assertNotEqual(result['outcome'], 'applied')
                else:
                    self.assertEqual((disputes(t), result['outcome']), ([], 'applied'))
                    t.places(1)
