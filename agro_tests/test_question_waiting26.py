"""26а–г: сохранность текста замены и выясненных адресов во время waiting."""
from functools import partial
import unittest

import test_question_corrections26 as fixes
import test_question_lifetime26 as lifetime
from agrobot import question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import raw
from test_local_dialogue import BASE, UNIT, answer, propose
from test_question_integration import addressed, location
from test_question_session import CONTACT, address, apply


class Waiting26(unittest.IsolatedAsyncioTestCase):
    connected = lifetime.Lifetime26.connected
    enqueue = lifetime.Lifetime26.enqueue
    permit = lifetime.Lifetime26.permit
    play = lifetime.Lifetime26.play
    playing = lifetime.Lifetime26.playing
    interrupt_old = lifetime.Lifetime26.interrupt_old
    add_revision = lifetime.Lifetime26.add_revision
    replace = lifetime.Lifetime26.replace
    attempt = lifetime.Lifetime26.attempt

    async def test_winner_text(self):
        for mode in ('original', 'independent', 'stale'):
            with self.subTest(mode=mode):
                async with self.connected(fixes.OLD) as first:
                    await self.interrupt_old(first)
                    check = self.add_revision(first, 'check', fixes.TWO)
                    pair = await self.replace(first, 'old', 'check')
                    send = partial(apply, q, first.questions, first.addr)
                    send('playback_started', 'check', pair)
                    self.assertEqual(send('playback_done', 'check', pair),
                                     (q.Effect('wait_answer', 'check'),))
                    self.assertEqual(first.wire.attempts, [raw(31), raw(71)])
                    async with lifetime.next_turn(first, True, 'дальше') as r:
                        restored = r.questions.state
                        self.assertEqual(restored.statuses['check'], 'done')
                        last = restored.history[-1]
                        self.assertEqual((last.question_id, last.status, last.text),
                                         ('check', 'done', fixes.TWO))
                        if mode == 'independent':
                            row = addressed(UNIT, 'B')
                            self.enqueue(r, row, 'clarification')
                        else:
                            row = check if mode == 'original' else dict(check, text=fixes.OLD['text'])
                            apply(q, r.questions, r.addr, 'reevaluate', 'check', pair)
                            self.assertIn('check', r.questions.state.queue)
                        r.state['clarifications'] = [row]
                        result = await self.attempt(r, row)
                        state = r.questions.state
                        self.assertEqual(state.history[:len(restored.history)], restored.history)
                        self.assertEqual(state.statuses['old'], 'superseded')
                        if mode == 'stale':
                            self.assertEqual((r.tts.calls, raw(81) in r.wire.attempts), ([], False), result)
                            self.assertFalse(r.wire.attempts)
                            self.assertIsNone(state.active)
                        else:
                            self.assertEqual((r.tts.calls, r.wire.attempts), ([row['text']], [raw(81)]), result)
                            self.assertEqual(state.statuses[row['question_id']], 'committed')

    async def test_resolved_while_waiting(self):
        a, b, c = [dict(addressed(BASE, item), question_id=item) for item in 'ABC']
        pair = ('response', 6)
        for order in ('processed_first', 'open', 'final_first'):
            with self.subTest(order=order):
                async with self.connected(a) as r:
                    send = partial(apply, q, r.questions, r.addr)
                    self.assertEqual(send('select'), (q.Effect('selected', 'A'),))
                    self.assertEqual(send('commit', 'A', pair), (q.Effect('play', 'A'),))
                    send('playback_started', 'A', pair)
                    self.assertEqual(send('playback_done', 'A', pair), (q.Effect('wait_answer', 'A'),))
                    for row in (b, c):
                        self.enqueue(r, row, 'base')
                    waiting = r.questions.state.active
                    self.assertEqual(waiting.status, 'waiting')
                    text = 'По второй партии пока не знаю' if order == 'open' else 'Вторая партия в Самаре'
                    r.final.update(text=text)
                    r.state.update(final_text=text, question=c, resolved=[] if order == 'open' else [location(b)])
                    r.llm.result = answer(c)
                    if order == 'processed_first':
                        send('processed', 'A', pair)
                        result = await propose(r)
                        self.assertEqual(result.get('draft', {}).get('question_id'), 'C', result)
                    else:
                        self.assertEqual((await propose(r))['reason'], 'no_selection')
                        self.assertEqual(r.questions.state.active, waiting)
                        self.assertEqual(r.questions.state.statuses['C'], 'planned')
                        send('processed', 'A', pair)
                        self.assertIsNone(r.questions.state.active)
                        self.assertFalse(r.llm.calls)
                    self.assertEqual((await propose(r))['reason'], 'duplicate_final')
                    self.assertFalse(r.tts.calls or r.wire.attempts)
                    state = r.questions.state
                    self.assertEqual(state.statuses['A'], 'processed')
                    retry = QuestionSession(**CONTACT, **address(3), previous=r.questions.snapshot())
                    expected = ('B', 'C') if order == 'open' else ('C',)
                    status = 'planned' if order == 'open' else 'resolved'
                    self.assertEqual((state.statuses['B'], retry.state.statuses['B'], retry.state.queue),
                                     (status, status, expected))
                    self.assertEqual(apply(q, retry, address(3), 'select'),
                                     (q.Effect('selected', expected[0]),))
