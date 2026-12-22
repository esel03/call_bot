"""20e–20g: граница запуска, запоздалый ответ и коллизии ключа через ARI WS."""
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import product

import test_ari_evidence as ari
import test_telephony as tel
from test_time_settings import at


@contextmanager
def limited_call(limit):
    t = tel.TelephoneTests()
    try:
        t.setUp()
        adapter = t.adapter
        t.adapter = lambda cfg, *args: adapter(dict(cfg, event_timeout=900), *args)
        t.setup_line(ends_at=limit.isoformat())
        t.originate()
        t.receive(t.frame('Dial', 'start', 'Dialing', dialstatus='', sequence=1), 'dial_started')
        yield t
    finally:
        t.doCleanups()


class AriLimits(unittest.TestCase):
    def test_retry_run_end(self):
        for code, phase in product(ari.OUTCOMES, ('inside', 'end_first', 'equal', 'beyond', 'reserved', 'sent', 'other')):
            interval = timedelta(minutes=ari.OUTCOMES[code][1])
            original = at(12) + interval + 2 * ari.SECOND
            limit = original + (2 if phase == 'inside' else 1) * ari.SECOND
            with self.subTest(code=code, phase=phase), limited_call(limit) as t:
                dial, end = ari.pair(t, code, True)
                if phase == 'beyond':
                    t.f.now += ari.SECOND
                    end['timestamp'] = t.f.now.isoformat()
                if phase == 'end_first':
                    t.receive(end, 'line_ended')
                t.receive(dial, ari.OUTCOMES[code][0])
                if phase != 'end_first':
                    jid = ari.retry(t, code)
                    self.assertEqual(datetime.fromisoformat(t.f.job(jid)['due_at']), original)
                    self.assertEqual(t.state()['cards'][0]['action'], 'retry')
                    if phase in ('reserved', 'sent'):
                        t.f.now = original
                        t.j = jid
                        t.reserve()
                        if phase == 'sent':
                            self.assertEqual(t.send()['outcome'], 'applied')
                            sent = t.state()
                    if phase == 'other':
                        other, = t.f.group('other', [2], snapshot_id=t.config['snapshot_id'])
                        t.f.ok(other)
                        held = t.f.snap(other)['reservations']
                    t.receive(end, 'line_ended')
                s = t.state()
                self.assertEqual((s['run']['spent'], s['calls'], ari.disputes(t)), (1, [], []))
                self.assertEqual(datetime.fromisoformat(s['attempts'][0]['ended_at']),
                                 datetime.fromisoformat(end['timestamp']))
                if phase == 'sent':
                    for key in ('jobs', 'reservations', 'resources', 'cards'):
                        self.assertEqual(s[key], sent[key])
                    self.assertEqual(s['attempts'][-1], sent['attempts'][-1])
                    self.assertEqual(len(t.pbx.requests('POST')), 2)
                    continue
                if phase == 'inside':
                    t.f.now = limit - ari.SECOND
                    t.f.ok(jid)
                    t.places(1)
                    continue
                if phase == 'other':
                    self.assertEqual(t.f.snap(other)['reservations'], held)
                self.assertEqual(len(t.pbx.requests('POST')), 1)
                plans = t.sql('SELECT job_id FROM active_plans WHERE contact_id=?', t.cid)
                active = [j['state'] for j in s['jobs'] if j['basis'] == 'retry'
                          and j['state'] in ('waiting', 'held', 'reserved', 'admitted')]
                self.assertEqual((s['cards'][0]['action'], plans, active, t.f.claim(t.j)[0]),
                                 ('manager_review', [], [], None))
                t.places(int(phase == 'other'))

    def test_first_answer_after_end(self):
        for kind, order in product(('Dial', 'ChannelStateChange'), ('normal', 'late', 'ringing', 'outside', 'wrong_seq')):
            with self.subTest(kind=kind, order=order), ari.call() as t:
                seq = 2
                if order == 'ringing':
                    t.receive(t.frame('ChannelStateChange', 'ring', 'Ringing', sequence=seq), 'ringing')
                    seq += 1
                extra = {'dialstatus': 'ANSWER'} if kind == 'Dial' else {}
                answer = t.frame(kind, 'answer', 'Up', sequence=seq, **extra)
                end = t.frame('ChannelDestroyed', 'end', 'Down', cause=16, sequence=seq + 1)
                if order != 'normal':
                    t.receive(end, 'line_ended')
                    t.places(0)
                if order == 'outside':
                    t.f.now += ari.SECOND
                    answer['timestamp'] = t.f.now.isoformat()
                if order == 'wrong_seq':
                    answer['sequence'] = seq + 2
                receipt = ari.deliver(t, answer)
                if order == 'normal':
                    t.receive(end, 'line_ended')
                calls = t.state()['calls']
                self.assertEqual(ari.deliver(t, answer), receipt)
                s = t.state()
                t.places(0)
                self.assertEqual(s['calls'], calls)
                self.assertEqual(datetime.fromisoformat(s['attempts'][0]['ended_at']),
                                 datetime.fromisoformat(end['timestamp']))
                self.assertEqual((s['run']['spent'], len(t.pbx.requests('POST'))), (1, 1))
                if order in ('outside', 'wrong_seq'):
                    self.assertEqual((receipt['outcome'], calls, ari.disputes(t)), ('reconcile', [], ['answer']))
                    continue
                self.assertEqual((receipt['outcome'], s['attempts'][0]['status'], len(calls), ari.disputes(t)),
                                 ('applied', 'answered', 1, []))
                self.assertTrue(calls[0]['call_id'])
                self.assertEqual(calls[0]['attempt_id'], t.aid)
                self.assertEqual(datetime.fromisoformat(calls[0]['answered_at']), datetime.fromisoformat(answer['timestamp']))

    def test_progress_key_conflict(self):
        for progress, collision in product(('PROGRESS', 'PROCEEDING', 'Down', 'Dialing'), (False, True)):
            with self.subTest(progress=progress, collision=collision), ari.call() as t:
                busy = progress in ('PROGRESS', 'PROCEEDING')
                if busy:
                    original = t.frame('Dial', 'mid', 'Down', dialstatus='BUSY')
                    changed = dict(original, dialstatus=progress)
                else:
                    original = t.frame('ChannelStateChange', 'mid', 'Up')
                    changed = dict(original, channel=dict(original['channel'], state=progress))
                if not collision:
                    original['event_id'] = 'original'
                t.receive(original, 'busy' if busy else 'answered')
                before = t.state()
                t.pbx.emit(changed)
                # Поздние гудки служат барьером даже при пропуске промежуточного кадра.
                barrier = t.frame('ChannelStateChange', 'barrier', 'Ringing')
                self.assertEqual(ari.deliver(t, barrier)['outcome'], 'late')
                after = t.state()
                for key in ('attempts', 'calls', 'jobs', 'run', 'cards', 'resources'):
                    self.assertEqual(after[key], before[key], key)
                disputes = ari.disputes(t)
                if busy:
                    jid = ari.retry(t, 'BUSY')
                    t.f.now = datetime.fromisoformat(original['timestamp']) + timedelta(minutes=5)
                    result = t.f.execute(jid, t.f.command(jid))
                    self.assertEqual((disputes, result['outcome'] == 'applied'),
                                     (['mid'], False) if collision else ([], True))
                    t.places(int(not collision))
                else:
                    self.assertEqual(disputes, ['mid'] if collision else [])
                self.assertEqual(len(t.pbx.requests('POST')), 1)
