"""26а–в: область playback, повтор прерванной сверки и судьба заменённого ID."""
import unittest
from copy import deepcopy
from functools import partial
from unittest.mock import patch

import test_question_review26 as review
from agrobot import local_dialogue as dialogue, question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import pcm, raw, settle
from test_interruption_review25 import player
from test_local_dialogue import answer, line, propose
from test_question_integration import addressed
from test_question_session import CONTACT, address, apply


OLD = 'Ячмень, двадцать тонн, верно?'
ENDS = ('playback_aborted', 'delivery_unknown')
PAIR = ('r', 7)


def correction(r, text='нет, две'):
    r.final.update(turn_id='correction', playback_epoch=8, text=text)
    r.state.update(turn_id='correction', playback_epoch=8, final_text=text)
    r.tts.frames = [pcm(71)]


class History26(unittest.IsolatedAsyncioTestCase):
    connected = review.Review26.connected
    enqueue = review.Review26.enqueue
    permit = review.Review26.permit
    play = review.Review26.play
    playing = review.Review26.playing

    def previous(self, field, end, busy, cancelled=False):
        s = QuestionSession(**CONTACT, **address(1))
        send = partial(apply, q, s, address(1))
        row = q.Question('old', 'grain', 'A', field, 'local', 't1', 'base')
        send('enqueue', question=row)
        self.assertEqual(send('select'), (q.Effect('selected', 'old'),))
        self.assertEqual(send('commit', 'old', PAIR), (q.Effect('play', 'old'),))
        send('playback_started', 'old', PAIR)
        self.assertEqual(s.state.statuses['old'], 'playing')
        if end:
            send(end, 'old', PAIR)
        if cancelled:
            send('reevaluate', 'old', PAIR)
            self.assertEqual(send('select'), (q.Effect('selected', 'old'),))
            self.assertEqual(send('commit', 'old', ('skip', 8), allowed=False), ())
            self.assertEqual(s.state.history[-1].status, 'cancelled')
        if busy:
            s = QuestionSession(**CONTACT, **address(2), previous=s.snapshot())
        return s.snapshot()

    def test_retry_playback_scope(self):
        for end in (*ENDS, None):  # snapshot while still playing also becomes unknown
            for busy in (False, True):
                with self.subTest(end=end, busy=busy):
                    snap = self.previous('amount', end, busy)
                    retry = QuestionSession(**CONTACT, **address(3), previous=snap)
                    send = partial(apply, q, retry, address(3))
                    reason = 'aborted' if end == ENDS[0] else 'delivery_unknown'
                    self.assertEqual([(h.question_id, h.response_id, h.generation, h.status)
                                      for h in retry.state.history], [('old', *PAIR, reason)])
                    send('reevaluate', 'old', PAIR)
                    self.assertEqual(send('select'), (q.Effect('selected', 'old'),))
                    effects = send('commit', 'old', PAIR)
                    self.assertEqual((effects, retry.state.statuses['old']),
                                     ((q.Effect('play', 'old'),), 'committed'))
                    send('playback_started', 'old', PAIR)
                    before = retry.state
                    self.assertEqual(apply(q, retry, address(1), 'playback_done', 'old', PAIR), ())
                    self.assertEqual(retry.state, before)
                    send('playback_aborted', 'old', PAIR)
                    send('reevaluate', 'old', PAIR)
                    self.assertEqual(send('select'), (q.Effect('selected', 'old'),))
                    self.assertEqual(send('commit', 'old', PAIR), ())
                    self.assertEqual(send('commit', 'old', ('r', 8)), (q.Effect('play', 'old'),))
                    later = QuestionSession(**CONTACT, **address(4), previous=retry.snapshot())
                    self.assertEqual([h.status for h in later.state.history],
                                     [reason, 'aborted', 'delivery_unknown'])
                    again = partial(apply, q, later, address(4))
                    again('reevaluate', 'old', ('r', 8))
                    self.assertEqual(again('select'), (q.Effect('selected', 'old'),))
                    self.assertEqual(again('commit', 'old', ('r', 8)), (q.Effect('play', 'old'),))

    async def replay(self, r, row, allowed):
        correction(r, 'повторите вопрос' if allowed else 'нет, две')
        r.llm.result = answer(row)
        counts = len(r.llm.calls), len(r.tts.calls), len(r.wire.attempts)
        with patch.object(r.pipe, 'bind_dialogue_epoch', wraps=r.pipe.bind_dialogue_epoch) as bind:
            result = await propose(r)
            if 'draft' in result:
                auth = await r.dialog.authorize(result['draft'])
                if 'permit' in auth:
                    await r.dialog.play(auth['permit'])
                    await settle()
            llm, tts, wire = counts
            observed = (len(r.llm.calls) - llm, bind.called, r.tts.calls[tts:],
                        r.wire.attempts[wire:] == [raw(71)], len(r.wire.attempts) - wire)
            self.assertEqual(observed, (1, True, [row['text']], True, 1) if allowed
                             else (0, False, [], False, 0))
        if not allowed:
            self.assertEqual(result['status'], 'rejected')
            self.assertIsNone(r.questions.state.active)
            self.assertEqual(r.questions.state.statuses['old'], 'planned')
            self.assertFalse(any(h.status in ('processed', 'done') for h in r.questions.state.history))

    async def test_interrupted_replay_admission(self):
        for end in ENDS:
            for field, text, allowed, cancelled in (
                    ('amount', 'Сколько тонн?', True, False), ('price', 'Какая цена?', True, False),
                    ('amount', OLD, False, False), ('amount', OLD, False, True)):
                with self.subTest(end=end, text=text, cancelled=cancelled):
                    old = addressed(dict(question_id='old', field=field, text=text))
                    snap = self.previous(field, end, True, cancelled)
                    async with line() as (r, pool):
                        r.questions = QuestionSession(**CONTACT, **r.addr, previous=snap)
                        r.state.update(question=old, clarifications=[], resolved=[])
                        r.dialog = dialogue.DialogueSession(
                            r.pipe, pool, dialogue.LocalLLM(r.llm), dialogue.LocalTTS(r.tts), **r.addr,
                            current=lambda: deepcopy(r.state), clock_ms=lambda: r.clock.now,
                            timeout_ms=1500, questions=r.questions)
                        apply(q, r.questions, r.addr, 'reevaluate', 'old', PAIR)
                        self.assertEqual(r.questions.state.queue, ('old',))
                        await self.replay(r, old, allowed)
        for field, text in (('amount', 'Какой объём?'), ('amount', 'Тысяча тонн?'),
                            ('amount', 'Полторы тонны?'), ('amount', 'Тонна с четвертью?'),
                            ('amount', 'Около полусотни?'), ('price', 'По полмиллиона за партию?')):
            with self.subTest(current=text):
                old = addressed(dict(question_id='old', field=field, text=text))
                async with self.connected(old) as r:
                    player(r)
                    pair = await self.playing(r, old)
                    self.assertTrue(await r.dialog.cancel(*pair))
                    await r.clock.advance(100)
                    self.assertEqual(r.questions.state.statuses['old'], 'aborted')
                    apply(q, r.questions, r.addr, 'reevaluate', 'old', pair)
                    await self.replay(r, old, text == 'Какой объём?')

    async def test_correction_old_requeued(self):
        old = addressed(dict(question_id='old', field='amount', text=OLD))
        for early in (False, True):
            for end in ('reject', 'playback_done', *ENDS):
                with self.subTest(early=early, end=end):
                    async with self.connected(old) as r:
                        player(r)
                        send = partial(apply, q, r.questions, r.addr)
                        pair = await self.playing(r, old)
                        self.assertTrue(await r.dialog.cancel(*pair))
                        await r.clock.advance(100)
                        if early:
                            send('reevaluate', 'old', pair)
                        correction(r)
                        source = dict(turn_id='correction', revision=3, text='нет, две')
                        new = dict(old, question_id='check', source=source, text='Ячмень, две тонны, верно?')
                        self.enqueue(r, dict(old, question_id='other', item_id='B'), 'base')
                        self.enqueue(r, new, 'clarification')
                        r.state['clarifications'] = [new]
                        r.llm.result = answer(new)
                        draft = (await propose(r))['draft']
                        self.assertEqual(draft['question_id'], 'check')
                        permit = (await r.dialog.authorize(draft))['permit']
                        initial = 'planned' if early else 'aborted'
                        self.assertEqual(r.questions.state.statuses['old'], initial)
                        before = r.questions.state
                        if end == 'reject':
                            with patch.object(r.pipe, 'commit', return_value=False) as commit:
                                result = await r.dialog.play(permit)
                            commit.assert_called_once()
                            self.assertEqual(result['reason'], 'commit_rejected')
                            self.assertEqual(r.questions.state.statuses['old'], initial)
                            self.assertEqual(r.questions.state.queue, before.queue)
                            self.assertEqual(r.wire.attempts, [raw(31)])
                            self.assertEqual(r.tts.calls, [OLD])
                            continue
                        await r.dialog.play(permit)
                        committed = r.questions.state
                        await settle()
                        self.assertEqual(r.wire.attempts, [raw(31), raw(71)])
                        current = (permit['response_id'], permit['playback_epoch'])
                        send('playback_started', 'check', current)
                        effects = send(end, 'check', current)
                        if end == 'playback_done':
                            self.assertEqual(effects, (q.Effect('wait_answer', 'check'),))
                            send('processed', 'check', current)
                        else:
                            self.assertEqual(effects, ())
                            send('reevaluate', 'check', current)
                        send('reevaluate', 'old', pair)
                        retry = QuestionSession(**CONTACT, **address(4), previous=r.questions.snapshot())
                        again = partial(apply, q, retry, address(4))
                        again('reevaluate', 'old', pair)
                        expected = 'other' if end == 'playback_done' else 'check'
                        selected = again('select')
                        self.assertEqual([(s.statuses['old'], 'old' in s.queue)
                                          for s in (committed, r.questions.state, retry.state)],
                                         [('superseded', False)] * 3)
                        self.assertEqual(selected, (q.Effect('selected', expected),))
                        self.assertIn('other', retry.state.queue)
                        self.assertEqual(retry.state.history[0], before.history[0])
                        self.assertEqual(retry.state.history[0].status, 'aborted')
