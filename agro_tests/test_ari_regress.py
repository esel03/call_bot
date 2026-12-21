"""Этап 20: регрессии первой проверки, только HTTP/WS loopback."""
import json
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from itertools import product
from time import monotonic, sleep

import test_telephony as tel
from ari_loopback import Handler
from agrobot.dispatch import DispatchStore


class FaultHandler(Handler):
    def reply(self, data, status=200):
        if self.command == 'GET' and '/channels/' in self.path and self.server.offline:
            return super().reply({}, 503)
        if self.server.slow == 'body':
            raw = json.dumps(data).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            for byte in raw[:4]:
                sleep(0.4)
                self.wfile.write(bytes([byte]))
            self.wfile.write(raw[4:])
            return
        super().reply(data, status)

    def end_headers(self):
        if self.server.slow == 'phases':
            sleep(0.8)  # проверка endpoint, затем WS upgrade
        if self.command == self.server.slow and '/events' not in self.path:
            # Каждая пауза меньше секунды, весь ответ дольше срока.
            self.flush_headers()
            for _ in range(4):
                sleep(0.4)
                self.wfile.write(b'X-Part: ok\r\n')
        super().end_headers()


@contextmanager
def session(**kwargs):
    t = tel.TelephoneTests()
    try:
        t.setUp()
        t.setup_line(**kwargs)
        t.pbx.offline = False
        t.pbx.slow = None
        t.pbx.RequestHandlerClass = FaultHandler
        yield t
    finally:
        t.doCleanups()


def start(t):
    t.receive(t.frame('Dial', 'start', 'Dialing', dialstatus=''), 'dial_started')


def checks(t):
    return sum(path == '/ari/channels/' + t.channel for path, _ in t.pbx.requests('GET'))


class AriRegression(unittest.TestCase):
    def deliver(self, t, frame):
        t.pbx.emit(frame)
        while True:
            event, result = t.events.get(timeout=3)
            if event.get('event_id') == frame['event_id']:
                return result
            self.assertEqual(event.get('event_id'), 'progress')

    def retry(self, t, status):
        s = t.state()
        self.assertEqual((s['run']['spent'], s['calls'], len(s['attempts'])), (1, [], 1))
        self.assertEqual(s['attempts'][0]['status'], status)
        t.places(0)
        retries = [j for j in s['jobs'] if j['basis'] == 'retry']
        self.assertEqual(len(retries), 1)
        job = retries[0]
        due = t.f.now + timedelta(minutes=5 if status == 'busy' else 9)
        self.assertEqual(datetime.fromisoformat(job['due_at']), due)
        t.f.jobs[job['job_id']] = t.f.jobs[t.j]
        t.f.now = due
        t.f.ok(job['job_id'])
        self.assertEqual(len(t.pbx.requests('POST')), 1)

    def test_terminal_destroyed(self):
        for code, order in product(('BUSY', 'NOANSWER'), ('control', 'dial', 'destroy')):
            with self.subTest(code=code, first=order), session() as t:
                t.originate()
                start(t)
                t.receive(t.frame('ChannelStateChange', 'r', 'Ringing'), 'ringing')
                dial = t.frame('Dial', 'outcome', 'Down', dialstatus=code)
                end = dict(type='ChannelDestroyed', application='qa', event_id='end',
                           channel=dial['peer'], timestamp=dial['timestamp'], cause=17 if code == 'BUSY' else 19)
                frames = {'control': [dial], 'dial': [dial, end], 'destroy': [end, dial]}[order]
                results = [self.deliver(t, frame)['outcome'] for frame in frames]
                self.retry(t, 'busy' if code == 'BUSY' else 'no_answer')
                self.assertNotIn('reconcile', results)

    def test_progress(self):
        for state, code in product(('Dialing', 'Down'), ('BUSY', 'NOANSWER')):
            with self.subTest(state=state, code=code), session() as t:
                t.originate()
                t.pbx.emit(t.frame('ChannelStateChange', 'progress', state))
                r = self.deliver(t, t.frame('Dial', 'start', 'Dialing', dialstatus=''))
                self.assertEqual(r['outcome'], 'applied')
                status = 'busy' if code == 'BUSY' else 'no_answer'
                t.receive(t.frame('Dial', 'end', 'Down', dialstatus=code), status)
                self.retry(t, status)
                self.assertNotIn('reconcile', [e['outcome'] for e in t.state()['journal']])

    def test_preanswer_end(self):
        for local, ring in product((False, True), repeat=2):
            with self.subTest(local=local, ring=ring), session() as t:
                t.originate()
                start(t)
                if ring:
                    t.receive(t.frame('ChannelStateChange', 'r', 'Ringing'), 'ringing')
                if local:
                    t.line.hangup(t.channel)
                self.assertEqual([p for p, _ in t.pbx.requests('DELETE')],
                                 ['/ari/channels/' + t.channel] if local else [])
                self.assertIsNone(t.state()['attempts'][0]['ended_at'])
                t.places(1)
                end = t.frame('ChannelDestroyed', 'end', 'Down', cause=16)
                receipt = self.deliver(t, end)
                self.assertEqual(self.deliver(t, end), receipt)
                s = t.state()
                self.assertEqual((s['calls'], s['run']['spent'], len(s['jobs'])), ([], 1, 1))
                self.assertIsNotNone(s['attempts'][0]['ended_at'], receipt)
                self.assertEqual(datetime.fromisoformat(s['attempts'][0]['ended_at']), t.f.now)
                t.places(0)

    def test_reconcile_recovery(self):
        for ban in (False, True):
            with self.subTest(ban=ban), session(source=('A', tel.d.PHONE) if ban else None) as t:
                t.pbx.offline = t.pbx.drop = True
                t.originate()
                self.assertEqual(t.state()['attempts'][0]['dispatch_result'], 'unknown')
                self.assertEqual(checks(t), 1)
                if ban:
                    self.assertTrue(t.ban()['stop_required'])
                    self.assertEqual(checks(t), 2)
                before = checks(t)
                t.line.close()
                t.pbx.offline = t.pbx.drop = False
                t.pbx.channels[t.channel]['state'] = 'Ringing'
                t.f.now += timedelta(minutes=1)
                t.line = t.client(t.pbx)
                t.ready(t.line)
                with closing(DispatchStore(t.f.path, t.f.clock, t.line, t.rights)):
                    pass
                self.assertEqual(len(t.pbx.requests('POST')), 1)
                self.assertEqual(len(t.pbx.requests('DELETE')), int(ban))
                self.assertEqual(t.state()['run']['spent'], 0)
                t.places(1)
                self.assertEqual(checks(t), before + 1)

    def test_event_deadline(self):
        for started in (False, True):
            with self.subTest(started=started), session() as t:
                t.originate()
                if started:
                    start(t)
                origin = t.f.now
                counts = []
                for micros in (1999999, 2000000, 2000001):
                    t.f.now = origin + timedelta(microseconds=micros)
                    until = monotonic() + (0.25 if micros != 2000000 else 2.3)
                    while monotonic() < until and not checks(t):
                        t.pbx.emit(dict(type='ChannelStateChange', application='qa', channel=dict(id='other', state='Up')))
                        t.pbx.ws.sendall(b'\x89\x00')
                        sleep(0.05)
                    counts.append(checks(t))
                    t.places(1)
                    self.assertEqual(t.state()['run']['spent'], int(started))
                    self.assertIsNone(t.state()['attempts'][0]['ended_at'])
                if started:
                    t.receive(t.frame('ChannelStateChange', 'r', 'Ringing'), 'ringing')
                else:
                    start(t)
                self.assertEqual(t.state()['run']['spent'], 1)
                self.assertEqual(len(t.pbx.requests('POST')), 1)
                self.assertEqual(counts, [0, 1, 1])

    def test_operation_deadline(self):
        for operation, delay in [('connect', 'GET'), ('connect', 'body'), ('connect', 'phases'),
                                 ('hangup', 'DELETE')]:
            with self.subTest(operation=operation, delay=delay), session() as t:
                if operation == 'hangup':
                    t.originate()
                else:
                    t.line.close()
                    t.line = t.client(t.pbx)
                t.pbx.slow = delay
                begin = monotonic()
                if operation == 'connect':
                    failed = not t.line.connect()['ready']
                else:
                    try:
                        t.line.hangup(t.channel)
                    except OSError:
                        failed = True
                    else:
                        failed = False
                elapsed = monotonic() - begin
                t.pbx.slow = None
                if operation == 'connect':
                    t.ready(t.line)
                    self.assertEqual(t.pbx.requests('POST'), [])
                else:
                    t.places(1)
                    self.assertIsNone(t.state()['attempts'][0]['ended_at'])
                    self.assertEqual(len(t.pbx.requests('DELETE')), 1)
                self.assertLess(elapsed, 1.3, operation)
                self.assertTrue(failed)

    def test_frame_identity(self):
        for field in ('cause', 'dialstring'):
            with self.subTest(field=field), session() as t:
                t.originate()
                if field == 'cause':
                    start(t)
                    t.receive(t.frame('ChannelStateChange', 'answer', 'Up'), 'answered')
                    frame = t.frame('ChannelDestroyed', 'id', 'Down', cause=16)
                    changed = dict(frame, cause=17)
                else:
                    endpoint = t.pbx.requests('POST')[0][1]['endpoint']
                    frame = t.frame('Dial', 'id', 'Dialing', dialstatus='', dialstring=endpoint)
                    changed = dict(frame, dialstring=endpoint.replace(tel.d.PHONE, tel.d.OTHER))
                original = self.deliver(t, frame)
                self.assertEqual(original['outcome'], 'applied')
                self.assertEqual(self.deliver(t, frame), original)
                before = t.state()
                result = self.deliver(t, changed)
                after = t.state()
                for key in ('attempts', 'calls', 'jobs', 'resources', 'cards', 'run'):
                    self.assertEqual(after[key], before[key], key)
                self.assertEqual(len(t.pbx.requests('POST')), 1)
                self.assertEqual(result['outcome'], 'reconcile')
