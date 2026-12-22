"""26а,в,д: адресная замена после busy и повторная поправка уточнения."""
import unittest
from copy import deepcopy
from functools import partial
from unittest.mock import patch

import test_question_history26 as history
from agrobot import local_dialogue as dialogue, question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import pcm, raw, settle
from test_interruption_review25 import player
from test_local_dialogue import answer, line, propose
from test_question_integration import addressed
from test_question_session import CONTACT, apply


OLD = addressed(dict(question_id='old', field='amount', text=history.OLD))
TWO = 'Ячмень, две тонны, верно?'
THREE = 'Ячмень, три тонны, верно?'


class Corrections26(unittest.IsolatedAsyncioTestCase):
    q = q
    previous = history.History26.previous
    connected = history.History26.connected
    enqueue = history.History26.enqueue
    permit = history.History26.permit
    play = history.History26.play
    playing = history.History26.playing

    def add_revision(self, r, key, text, revision=3):
        source = dict(turn_id=r.final['turn_id'], revision=revision, text=r.final['text'])
        row = dict(OLD, question_id=key, source=source, text=text)
        self.enqueue(r, row, 'clarification')
        r.state['clarifications'].append(row)
        r.llm.result = answer(row)
        return row

    async def replace(self, r, old, new, reject=False):
        before = r.questions.state
        result = await propose(r)
        if 'draft' not in result:
            self.fail(f'Нет актуальной замены: {result}; повтор: {await propose(r)}')
        draft = result['draft']
        self.assertEqual(draft['question_id'], new)
        auth = await r.dialog.authorize(draft)
        self.assertIn('permit', auth)
        permit = auth['permit']
        self.assertEqual(r.questions.state.statuses[old], before.statuses[old])
        if reject:
            with patch.object(r.pipe, 'commit', return_value=False) as commit:
                result = await r.dialog.play(permit)
            commit.assert_called_once()
            self.assertEqual(result['reason'], 'commit_rejected')
            self.assertIsNone(r.questions.state.active)
            self.assertEqual(r.questions.state.queue, before.queue)
            self.assertEqual(r.questions.state.statuses[old], before.statuses[old])
        else:
            await r.dialog.play(permit)
            await settle()
            state = r.questions.state
            self.assertEqual(state.statuses[new], 'committed')
            self.assertEqual(state.statuses[old], 'superseded')
            self.assertNotIn(old, state.queue)
            self.assertEqual(state.history, before.history)
        return permit['response_id'], permit['playback_epoch']

    async def test_retry_correction_context(self):
        for end in history.ENDS:
            for early in (False, True):
                for mode in ('reject', 'valid', 'value', 'source'):
                    with self.subTest(end=end, reevaluated=early, mode=mode):
                        snap = self.previous('amount', end, busy=True)
                        async with line() as (r, pool):
                            r.questions = QuestionSession(**CONTACT, **r.addr, previous=snap)
                            r.state.update(question=OLD, clarifications=[], resolved=[])
                            r.dialog = dialogue.DialogueSession(
                                r.pipe, pool, dialogue.LocalLLM(r.llm), dialogue.LocalTTS(r.tts),
                                **r.addr, current=lambda: deepcopy(r.state), clock_ms=lambda: r.clock.now,
                                timeout_ms=1500, questions=r.questions)
                            if early:
                                apply(q, r.questions, r.addr, 'reevaluate', 'old', history.PAIR)
                            history.correction(r)
                            self.add_revision(r, 'check', history.OLD if mode == 'value' else TWO,
                                              revision=2 if mode == 'source' else 3)
                            before = r.questions.state
                            if mode in ('value', 'source'):
                                result = await propose(r)
                                if 'draft' in result:
                                    auth = await r.dialog.authorize(result['draft'])
                                    if 'permit' in auth:
                                        await r.dialog.play(auth['permit'])
                                        await settle()
                                self.assertEqual((r.tts.calls, len(r.wire.attempts)), ([], 0))
                                self.assertIsNone(r.questions.state.active)
                                self.assertEqual(r.questions.state.statuses['old'], before.statuses['old'])
                            else:
                                await self.replace(r, 'old', 'check', mode == 'reject')
                                self.assertEqual(r.tts.calls, [TWO] if mode == 'valid' else [])
                                self.assertEqual(r.wire.attempts, [raw(71)] if mode == 'valid' else [])
                            self.assertEqual(r.questions.state.history[0], before.history[0])

    async def test_clarification_correction_priority(self):
        for mode in ('without_requeue', 'reject', 'valid'):
            with self.subTest(mode=mode):
                async with self.connected(OLD) as r:
                    player(r)
                    send = partial(apply, q, r.questions, r.addr)
                    pair = await self.playing(r, OLD)
                    self.assertTrue(await r.dialog.cancel(*pair))
                    await r.clock.advance(100)
                    send('reevaluate', 'old', pair)
                    history.correction(r)
                    self.add_revision(r, 'check', TWO)
                    current = await self.replace(r, 'old', 'check')
                    self.assertEqual(r.wire.attempts, [raw(31), raw(71)])
                    send('playback_started', 'check', current)
                    self.assertTrue(await r.dialog.cancel(*current))
                    await r.clock.advance(100)
                    self.assertEqual(r.questions.state.statuses['check'], 'aborted')
                    if mode != 'without_requeue':
                        send('reevaluate', 'check', current)
                        self.assertEqual(r.questions.state.queue, ('check',))
                    r.final.update(turn_id='third', playback_epoch=9, text='нет, три')
                    r.state.update(turn_id='third', playback_epoch=9, final_text='нет, три')
                    r.tts.frames = [pcm(81)]
                    self.add_revision(r, 'latest', THREE)
                    reject = mode == 'reject'
                    await self.replace(r, 'check', 'latest', reject)
                    self.assertEqual(r.questions.state.statuses['old'], 'superseded')
                    self.assertEqual(r.tts.calls, [history.OLD, TWO] + ([] if reject else [THREE]))
                    self.assertEqual(r.wire.attempts, [raw(31), raw(71)] + ([] if reject else [raw(81)]))
