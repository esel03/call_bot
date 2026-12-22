"""26а,в–д: выясненное не возвращается при отказе вывода или перебивании."""
from functools import partial
import unittest
from unittest.mock import patch

import test_question_integration as integration
from agrobot import question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import settle
from test_local_dialogue import BASE
from test_question_integration import addressed, location
from test_question_session import CONTACT, address, apply


class Resolution26(unittest.IsolatedAsyncioTestCase):
    connected = integration.QuestionIntegrationTests.connected
    enqueue = integration.QuestionIntegrationTests.enqueue
    permit = integration.QuestionIntegrationTests.permit

    async def test_final_admission(self):
        base = addressed(BASE)
        other = dict(base, item_id='B', question_id='other')
        for cause, changes in [('current', {}), ('foreign', {'session_id': 'foreign'}),
                               ('stale', {'card_version': 3}), ('open', {})]:
            with self.subTest(cause=cause):
                async with self.connected(base) as r:
                    r.state.update(owner_id=CONTACT['owner_id'])
                    permit = await self.permit(r, base)
                    self.enqueue(r, other, 'base')
                    commit = r.pipe.commit

                    def revoke(*args, **kwargs):
                        r.state.update(can_speak=False, **changes)
                        if cause != 'open':
                            r.state['resolved'] = [location(base)]
                        return commit(*args, **kwargs)

                    with patch.object(r.pipe, 'commit', side_effect=revoke) as boundary:
                        result = await r.dialog.play(permit)
                        boundary.assert_called_once()
                    self.assertEqual(result['reason'], 'commit_rejected')
                    await settle()
                    self.assertFalse(r.tts.calls or r.wire.attempts or r.pipe.stats().synthesis)
                    state = r.questions.state
                    self.assertIsNone(state.active)
                    self.assertEqual([(a.question_id, a.status) for a in state.history],
                                     [('q-place', 'cancelled')])
                    retry = QuestionSession(**CONTACT, **address(2), previous=r.questions.snapshot())
                    expected = ('other',) if cause == 'current' else ('q-place', 'other')
                    selected = apply(q, retry, address(2), 'select')
                    self.assertEqual((state.queue, state.statuses['q-place'], selected),
                                     (expected, 'resolved' if cause == 'current' else 'planned',
                                      (q.Effect('selected', expected[0]),)))

    def test_interrupted_answer(self):
        pair = ('response', 7)
        for end, status in [('playback_aborted', 'aborted'), ('delivery_unknown', 'delivery_unknown')]:
            for order in ('before', 'after', 'after_busy', 'open'):
                with self.subTest(end=end, reevaluate=order):
                    session = QuestionSession(**CONTACT, **address(1))
                    send = partial(apply, q, session, address(1))
                    for key in ('A', 'B'):
                        row = q.Question(key, 'grain', key, 'price', 'local', 't1', 'base')
                        send('enqueue', question=row)
                    self.assertEqual(send('select'), (q.Effect('selected', 'A'),))
                    self.assertEqual(send('commit', 'A', pair), (q.Effect('play', 'A'),))
                    send('playback_started', 'A', pair)
                    self.assertEqual(send(end, 'A', pair, human=True), ())
                    interrupted = session.state
                    self.assertEqual(interrupted.answer_owner, ('A', *pair))
                    self.assertEqual([(a.question_id, a.response_id, a.generation, a.status)
                                      for a in interrupted.history], [('A', *pair, status)])
                    if order == 'before':
                        send('reevaluate', 'A', pair)
                    before = session.state
                    send('processed', 'A', ('response', 8), resolved={'A'})
                    self.assertEqual(session.state, before)
                    send('processed', 'A', pair, resolved=set() if order == 'open' else {'A'})
                    self.assertIsNone(session.state.answer_owner)
                    if order != 'after_busy':
                        send('reevaluate', 'A', pair)
                    busy = QuestionSession(**CONTACT, **address(2), previous=session.snapshot())
                    retry = QuestionSession(**CONTACT, **address(3), previous=busy.snapshot())
                    apply(q, retry, address(3), 'reevaluate', 'A', pair)
                    self.assertEqual(retry.state.history, interrupted.history)
                    self.assertEqual(retry.state.statuses['B'], 'planned')
                    expected = ('A', 'B') if order == 'open' else ('B',)
                    self.assertEqual((session.state.queue, retry.state.queue, retry.state.statuses['A']),
                                     (expected, expected, 'planned' if order == 'open' else 'resolved'))
                    self.assertEqual(apply(q, retry, address(3), 'select'),
                                     (q.Effect('selected', expected[0]),))
