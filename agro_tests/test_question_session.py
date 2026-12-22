"""26а–в. Одна очередь на адрес, перенос только контекста контакта."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
import unittest

from test_question_state import api


CONTACT = dict(owner_id='O', campaign_id='C', contact_id='K')


def address(n):
    return dict(attempt_id=f'a{n}', session_id=f's{n}', line_id=f'l{n}')


def session_class(case):
    try:
        from agrobot.question_session import QuestionSession
    except ModuleNotFoundError as e:
        if e.name != 'agrobot.question_session':
            raise
        case.fail('Нет agrobot/question_session.py')
    return QuestionSession


def apply(q, session, addr, kind, key=None, pair=(None, None), *, question=None,
          resolved=(), facts=(), allowed=True, human=False):
    event = q.Event(kind, question, key, *pair)
    context = q.Context(allowed, human, False, set(resolved), facts, False)
    return session.apply(event, context, **addr)


class QuestionSessionTests(unittest.TestCase):
    def setUp(self):
        self.Session = session_class(self)
        self.q = api(self)
        self.old = self.q.Question('unit', 'grain', 'A', 'unit', 'local', 't1', 'clarification')
        self.pair = ('r', 7)

    def start(self, n=1):
        s = self.Session(**CONTACT, **address(n))
        self.assertEqual(apply(self.q, s, address(n), 'enqueue', question=self.old), ())
        return s

    def playing(self):
        s = self.start()
        self.assertEqual(apply(self.q, s, address(1), 'select'), (self.q.Effect('selected', 'unit'),))
        self.assertEqual(apply(self.q, s, address(1), 'commit', 'unit', self.pair),
                         (self.q.Effect('play', 'unit'),))
        self.assertEqual(apply(self.q, s, address(1), 'playback_started', 'unit', self.pair), ())
        self.assertEqual(s.state.statuses['unit'], 'playing')
        return s

    def test_retry_after_busy(self):
        for end, status in [('playback_aborted', 'aborted'), ('delivery_unknown', 'delivery_unknown')]:
            with self.subTest(end=end):
                s = self.playing()
                self.assertEqual(apply(self.q, s, address(1), end, 'unit', self.pair), ())
                snap = s.snapshot()
                apply(self.q, s, address(1), 'reevaluate', 'unit', self.pair, resolved=('unit',))
                busy = self.Session(**CONTACT, **address(2), previous=snap)
                retry = self.Session(**CONTACT, **address(3), previous=busy.snapshot())
                self.assertIsNone(retry.state.active)
                self.assertFalse(retry.state.recap_used or retry.state.finished or retry.state.expired)
                self.assertIn(self.old, tuple(retry.state.questions.values()) if hasattr(
                    retry.state.questions, 'values') else retry.state.questions)
                self.assertEqual([(a.question_id, a.response_id, a.generation, a.status)
                                  for a in retry.state.history], [('unit', 'r', 7, status)])
                before = deepcopy(retry.state)
                for event in ('playback_done', 'ack', 'processed'):
                    self.assertEqual(apply(self.q, retry, address(1), event, 'unit', self.pair), ())
                self.assertEqual(retry.state, before)
                self.assertEqual(apply(self.q, retry, address(3), 'reevaluate', 'unit', self.pair), ())
                self.assertEqual(apply(self.q, retry, address(3), 'select', allowed=False), ())
                self.assertEqual(apply(self.q, retry, address(3), 'select'),
                                 (self.q.Effect('selected', 'unit'),))
                self.assertEqual(apply(self.q, retry, address(3), 'commit', 'unit', ('new', 8)),
                                 (self.q.Effect('play', 'unit'),))
                self.assertIsNone(busy.state.active)
                self.assertNotIn('unit', s.state.queue)

    def test_snapshot_scope(self):
        snap = self.playing().snapshot()
        for key in CONTACT:
            with self.subTest(key=key):
                scope = CONTACT | {key: 'other'}
                with self.assertRaises(ValueError):
                    self.Session(**scope, **address(2), previous=snap)
                neighbor = self.Session(**scope, **address(2))
                self.assertEqual(neighbor.state, self.q.State())
        retry = self.Session(**CONTACT, **address(2), previous=snap)
        self.assertIsNone(retry.state.active)
        self.assertNotEqual(retry.state.statuses['unit'], 'playing')

    def test_recap_per_attempt(self):
        s = self.Session(**CONTACT, **address(1))
        facts = ('ячмень',)
        apply(self.q, s, address(1), 'finish', facts=facts)
        key = s.state.active.question_id
        for event in ('commit', 'playback_started', 'playback_aborted'):
            apply(self.q, s, address(1), event, key, self.pair, facts=facts)
        self.assertTrue(s.state.recap_used)
        self.assertEqual(apply(self.q, s, address(1), 'finish'), (self.q.Effect('finish'),))
        retry = self.Session(**CONTACT, **address(2), previous=s.snapshot())
        self.assertFalse(retry.state.finished or retry.state.recap_used or retry.state.active)
        self.assertEqual(apply(self.q, retry, address(2), 'finish', facts=facts),
                         (self.q.Effect('recap', retry.state.active.question_id, facts),))

    def test_address_and_concurrent_done(self):
        s, other = self.playing(), self.start(2)
        before = deepcopy(s.state)
        for key, value in address(2).items():
            with self.subTest(key=key):
                self.assertEqual(apply(self.q, s, address(1) | {key: value},
                                       'playback_done', 'unit', self.pair), ())
                self.assertEqual(s.state, before)
        barrier = Barrier(4, timeout=3)

        def done(_):
            barrier.wait()
            return apply(self.q, s, address(1), 'playback_done', 'unit', self.pair)

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(done, range(4)))
        self.assertCountEqual(results, [(), (), (), (self.q.Effect('wait_answer', 'unit'),)])
        self.assertEqual(s.state.statuses['unit'], 'waiting')
        self.assertEqual(other.state.statuses['unit'], 'planned')
        self.assertEqual(apply(self.q, other, address(2), 'select'), (self.q.Effect('selected', 'unit'),))
