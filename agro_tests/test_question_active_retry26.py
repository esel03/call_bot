"""26а, 26б, 26г: выясненный адрес waiting не возвращается после busy."""
from dataclasses import replace
from functools import partial
import unittest

from agrobot import question_state as q
from agrobot.question_session import QuestionSession
from test_local_dialogue import BASE, propose
import test_question_integration as integration
from test_question_session import CONTACT, address, apply


class ActiveRetry26(unittest.IsolatedAsyncioTestCase):
    connected = integration.QuestionIntegrationTests.connected
    enqueue = integration.QuestionIntegrationTests.enqueue

    async def test_resolved_active_retry(self):
        pair = ('response', 6)
        for closed, processed, expected in (
            ('AB', False, ('C',)),
            ('AB', True, ('C',)),
            ('B', False, ('A', 'C')),
            ('A', False, ('B', 'C')),
        ):
            with self.subTest(closed=closed, processed=processed):
                rows = {k: dict(integration.addressed(BASE, k), question_id=k) for k in 'ABC'}
                async with self.connected(rows['A']) as r:
                    send = partial(apply, q, r.questions, r.addr)
                    self.assertEqual(send('select'), (q.Effect('selected', 'A'),))
                    self.assertEqual(send('commit', 'A', pair), (q.Effect('play', 'A'),))
                    self.assertEqual(send('playback_started', 'A', pair), ())
                    self.assertEqual(send('playback_done', 'A', pair), (q.Effect('wait_answer', 'A'),))
                    for key in 'BC':
                        self.enqueue(r, rows[key], 'base')
                    waiting = r.questions.state.active
                    text = {'AB': 'Первая партия в Казани, вторая в Самаре',
                            'A': 'Первая партия в Казани', 'B': 'Вторая партия в Самаре'}[closed]
                    r.final.update(text=text)
                    r.state.update(final_text=text, question=rows['C'],
                                   resolved=[integration.location(rows[k]) for k in closed])
                    self.assertEqual((await propose(r))['reason'], 'no_selection')
                    self.assertEqual((await propose(r))['reason'], 'duplicate_final')
                    self.assertEqual(send('processed', 'A', ('response', 7)), ())
                    state = r.questions.state
                    self.assertEqual((state.active, state.statuses['A']), (waiting, 'waiting'))
                    self.assertEqual(state.statuses['B'], 'resolved' if 'B' in closed else 'planned')
                    self.assertFalse(r.llm.calls or r.tts.calls or r.wire.attempts)
                    if processed:
                        self.assertEqual(send('processed', 'A', pair), ())
                        self.assertIsNone(r.questions.state.active)
                    busy = QuestionSession(**CONTACT, **address(2), previous=r.questions.snapshot())
                    retry = QuestionSession(**CONTACT, **address(3), previous=busy.snapshot())
                    replay = partial(apply, q, retry, address(3))
                    history = (replace(waiting, status='processed' if processed else 'done'),)
                    self.assertEqual(retry.state.history, history)
                    self.assertIsNone(retry.state.active)
                    before = retry.state.queue
                    self.assertNotIn('A', before)
                    self.assertEqual(replay('reevaluate', 'A', ('other', 6)), ())
                    self.assertEqual(retry.state.queue, before)
                    for _ in range(2):
                        self.assertEqual(replay('reevaluate', 'A', pair), ())
                    pending = retry.state.queue
                    selected = replay('select')
                    self.assertEqual(retry.state.history, history)
                    self.assertEqual((pending, selected), (expected, (q.Effect('selected', expected[0]),)))
