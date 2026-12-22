"""20f, R-060: устойчивость ключа события линии на HTTP/WS-стенде."""
import unittest
from datetime import datetime, timedelta
from itertools import product

import test_ari_evidence as ari


class AriEventKeys(unittest.TestCase):
    def send(self, t, frame):
        t.pbx.emit(frame)
        event, receipt = t.events.get(timeout=3)
        self.assertEqual((event.get('event_id'), event.get('sequence')),
                         (frame.get('event_id'), frame.get('sequence')))
        return receipt

    def check_retry(self, t, busy, allowed):
        jid = ari.retry(t, 'BUSY')
        t.f.now = datetime.fromisoformat(busy['timestamp']) + timedelta(minutes=5)
        result = t.f.execute(jid, t.f.command(jid))
        self.assertEqual(result['outcome'] == 'applied', allowed, result)
        t.places(int(allowed))
        self.assertEqual(len(t.pbx.requests('POST')), 1)

    def test_sequence_key_collision(self):
        for busy_first, collision in product((False, True), repeat=2):
            with self.subTest(busy_first=busy_first, collision=collision), ari.call() as t:
                codes = ('BUSY', 'PROGRESS') if busy_first else ('PROGRESS', 'BUSY')
                first, second = [t.frame('Dial', 'X', 'Down', dialstatus=code,
                                         sequence=2 if collision else seq)
                                 for seq, code in enumerate(codes, 2)]
                busy = first if busy_first else second
                del busy['event_id']
                receipt = self.send(t, first)
                self.assertEqual(receipt['outcome'], 'applied' if busy_first else 'ignored')
                before = t.state()
                self.assertEqual(self.send(t, first), receipt)
                self.assertEqual(t.state()['journal'], before['journal'])
                result = self.send(t, second)
                after = t.state()
                self.assertEqual((after['run']['spent'], after['calls']), (1, []))
                if collision:
                    with self.subTest(effect='journal'):
                        self.assertEqual((result['outcome'], ari.disputes(t)),
                                         ('reconcile', [second.get('event_id')]))
                    for key in ('attempts', 'jobs', 'cards', 'resources'):
                        self.assertEqual(after[key], before[key], key)
                    if busy_first:
                        self.check_retry(t, busy, False)
                    else:
                        t.places(1)
                else:
                    self.assertEqual(result['outcome'], 'ignored' if busy_first else 'applied')
                    self.assertEqual(self.send(t, second), result)
                    self.assertEqual(ari.disputes(t), [])
                    self.check_retry(t, busy, True)

    def test_invalid_time_reconcile(self):
        for stamp in ('2026-01-01T10:00:00', None, 'not-a-time', 'exact-replay'):
            with self.subTest(timestamp=stamp), ari.call() as t:
                busy = t.frame('Dial', 'outcome', 'Down', dialstatus='BUSY')
                t.receive(busy, 'busy')
                before = t.state()
                replay = stamp == 'exact-replay'
                changed = busy.copy()
                if not replay:
                    changed['dialstatus'] = 'ANSWER'
                    if stamp is None:
                        del changed['timestamp']
                    else:
                        changed['timestamp'] = stamp
                t.pbx.emit(changed)
                # Барьер в том же WS: пропуск спорного кадра не приводит к таймауту теста.
                t.pbx.emit(t.frame('ChannelStateChange', 'barrier', 'Ringing'))
                event, receipt = t.events.get(timeout=3)
                if event.get('event_id') == 'outcome':
                    event, receipt = t.events.get(timeout=3)
                self.assertEqual((event.get('event_id'), receipt['outcome']), ('barrier', 'late'))
                after = t.state()
                for key in ('attempts', 'calls', 'jobs', 'cards', 'resources', 'run'):
                    self.assertEqual(after[key], before[key], key)
                with self.subTest(effect='journal'):
                    self.assertEqual(ari.disputes(t), [] if replay else ['outcome'])
                    if not replay:
                        entry, = [e for e in after['journal'] if e['outcome'] == 'reconcile']
                        self.assertEqual((entry['attempt_id'], entry['line_id']), (t.aid, t.channel))
                        self.assertIn(entry['request'].get('occurred_at'), (None, stamp))
                self.check_retry(t, busy, replay)
