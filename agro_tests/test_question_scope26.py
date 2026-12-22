"""26а–в,д: границы действия поправки по адресу и источнику."""
import unittest
from copy import deepcopy
from functools import partial

import test_question_corrections26 as fixes
import test_question_history26 as history
from agrobot import local_dialogue as dialogue, question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import pcm, raw, settle
from test_interruption_review25 import player
from test_local_dialogue import UNIT, answer, line, propose
from test_question_integration import addressed
from test_question_session import CONTACT, apply


class Scope26(unittest.IsolatedAsyncioTestCase):
    q = q
    connected = history.History26.connected
    enqueue = history.History26.enqueue
    permit = history.History26.permit
    play = history.History26.play
    playing = history.History26.playing
    previous = history.History26.previous
    add_revision = fixes.Corrections26.add_revision
    replace = fixes.Corrections26.replace

    async def test_unrelated_block(self):
        unit = addressed(UNIT, 'B')
        for end in history.ENDS:
            for busy in (False, True):
                with self.subTest(end=end, busy=busy):
                    async with line() as (r, pool):
                        snap = self.previous('amount', end, busy=True) if busy else None
                        r.questions = QuestionSession(**CONTACT, **r.addr, previous=snap)
                        r.state.update(question=fixes.OLD, clarifications=[], resolved=[])
                        r.dialog = dialogue.DialogueSession(
                            r.pipe, pool, dialogue.LocalLLM(r.llm), dialogue.LocalTTS(r.tts),
                            **r.addr, current=lambda: deepcopy(r.state), clock_ms=lambda: r.clock.now,
                            timeout_ms=1500, questions=r.questions)
                        send = partial(apply, q, r.questions, r.addr)
                        if not busy:
                            self.enqueue(r, fixes.OLD, 'base')
                            send('select')
                            send('commit', 'old', history.PAIR)
                            send('playback_started', 'old', history.PAIR)
                            send(end, 'old', history.PAIR)
                        before = r.questions.state
                        reason = 'aborted' if end == 'playback_aborted' else end
                        self.assertEqual(before.history[-1].status, reason)
                        history.correction(r, 'По второй партии цена 14 800')
                        self.enqueue(r, unit, 'clarification')
                        r.state['clarifications'] = [unit]
                        r.llm.result = answer(unit)
                        result = await propose(r)
                        if 'draft' not in result:
                            retry = await propose(r)
                            self.fail(f'Ожидался q-unit партии B: {result}, повтор {retry}, '
                                      f'вызовов модели: {len(r.llm.calls)}')
                        self.assertEqual(result['draft']['question_id'], 'q-unit')
                        self.assertEqual(r.llm.calls[-1]['clarifications'][0], unit)
                        auth = await r.dialog.authorize(result['draft'])
                        self.assertIn('permit', auth)
                        await r.dialog.play(auth['permit'])
                        await settle()
                        state = r.questions.state
                        self.assertEqual(state.statuses['q-unit'], 'committed')
                        self.assertEqual(state.statuses['old'], before.statuses['old'])
                        self.assertEqual(state.history, before.history)
                        self.assertEqual(r.tts.calls, [unit['text']])
                        self.assertEqual(r.wire.attempts, [raw(71)])

    async def test_stale_sibling(self):
        for reject in (True, False):
            with self.subTest(reject=reject):
                async with self.connected(fixes.OLD) as r:
                    player(r)
                    send = partial(apply, q, r.questions, r.addr)
                    pair = await self.playing(r, fixes.OLD)
                    self.assertTrue(await r.dialog.cancel(*pair))
                    await r.clock.advance(100)
                    send('reevaluate', 'old', pair)
                    history.correction(r)
                    other = dict(fixes.OLD, item_id='B', question_id='other')
                    self.enqueue(r, other, 'base')
                    stale = self.add_revision(r, 'stale', history.OLD)
                    check = self.add_revision(r, 'check', fixes.TWO)
                    r.state['clarifications'] = [check, stale]
                    before = r.questions.state
                    current = await self.replace(r, 'old', 'check', reject)
                    self.assertIn('other', r.questions.state.queue)
                    if reject:
                        self.assertEqual(r.questions.state.statuses['stale'], before.statuses['stale'])
                        self.assertEqual(r.tts.calls, [history.OLD])
                        self.assertEqual(r.wire.attempts, [raw(31)])
                        continue
                    self.assertEqual(r.wire.attempts, [raw(31), raw(71)])
                    send('playback_started', 'check', current)
                    self.assertEqual(send('playback_done', 'check', current),
                                     (q.Effect('wait_answer', 'check'),))
                    send('processed', 'check', current)
                    self.assertEqual(r.questions.state.statuses['check'], 'processed')
                    await r.clock.advance(100)
                    r.final.update(turn_id='next', playback_epoch=9, text='дальше')
                    r.state.update(turn_id='next', playback_epoch=9, final_text='дальше', question=other)
                    r.tts.frames = [pcm(81)]
                    r.llm.result = answer(stale)
                    result = await propose(r)
                    if 'draft' in result:
                        auth = await r.dialog.authorize(result['draft'])
                        if 'permit' in auth:
                            await r.dialog.play(auth['permit'])
                            await settle()
                    self.assertEqual((r.tts.calls, len(r.wire.attempts), raw(81) in r.wire.attempts),
                                     ([history.OLD, fixes.TWO], 2, False))
                    self.assertIn('other', r.questions.state.queue)
