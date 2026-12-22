"""26а–ж: пауза ответа, смена очереди, прерванные значения и перенос выбора."""
import unittest
from functools import partial

import test_question_review26 as review
from agrobot import question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import pcm, raw, settle
from test_interruption_review25 import player
from test_local_dialogue import BASE, KNOWN, UNIT, answer, propose
from test_question_integration import addressed
from test_question_session import CONTACT, address, apply


class Transitions26(unittest.IsolatedAsyncioTestCase):
    connected = review.Review26.connected
    enqueue = review.Review26.enqueue
    permit = review.Review26.permit
    play = review.Review26.play
    playing = review.Review26.playing

    def test_answer_pause_before_finish(self):
        facts = ('ячмень',)
        pair = ('r', 7)
        for phase in ('playback_aborted', 'delivery_unknown', 'before_choice', 'before_commit', 'no_facts'):
            with self.subTest(phase=phase):
                s = QuestionSession(**CONTACT, **address(1))
                send = partial(apply, q, s, address(1))
                heard = () if phase == 'no_facts' else facts
                if phase not in ('before_choice', 'no_facts'):
                    recap, = send('finish', facts=facts)
                    key = recap.question_id
                    self.assertEqual(recap, q.Effect('recap', key, facts))
                interrupted = phase in ('playback_aborted', 'delivery_unknown')
                if interrupted:
                    self.assertEqual(send('commit', key, pair, facts=facts), (q.Effect('play', key, facts),))
                    self.assertEqual(send('playback_started', key, pair), ())
                    self.assertEqual(send(phase, key, pair, human=True), ())
                    self.assertEqual(send('processed', key, ('r', 6)), ())
                else:
                    self.assertEqual(send('ack', human=True), ())
                if phase == 'before_commit':
                    self.assertEqual(send('commit', key, pair, facts=facts), ())
                self.assertEqual(send('finish', facts=heard), ())
                self.assertFalse(s.state.finished or s.state.expired)
                self.assertEqual(s.state.recap_used, interrupted)
                self.assertEqual(send('processed', key, pair) if interrupted else send('processed'), ())
                if heard and not interrupted:
                    if not s.state.active:
                        choice, = send('finish', facts=facts)
                        self.assertEqual(choice, q.Effect('recap', choice.question_id, facts))
                    key = s.state.active.question_id
                    new = ('fresh', 8)
                    self.assertEqual(send('commit', key, new, facts=facts), (q.Effect('play', key, facts),))
                    self.assertEqual(send('playback_started', key, new), ())
                    self.assertEqual(send('playback_done', key, new), (q.Effect('wait_answer', key),))
                    self.assertEqual(send('processed', key, new), ())
                self.assertEqual(send('finish', facts=heard), (q.Effect('finish'),))
                self.assertEqual(send('finish', facts=heard), ())

    async def test_playing_queue_drift(self):
        base, price, unit = map(addressed, (BASE, KNOWN[1], UNIT))
        changes = {'question_id': 'other', 'item_id': 'B', 'field': 'crop', 'table_key': 'other',
                   'source': 'other', 'text': 'Уточните ещё раз?'}
        guards = {'can_speak': False, 'human_speaking': True, 'expired': True, 'turn_id': 'next',
                  'revision': 99, 'playback_epoch': 99, 'card_version': 99}
        for clarification in (False, True):
            for change in (None, *changes, *guards, 'cancel'):
                with self.subTest(clarification=clarification, change=change):
                    async with self.connected(base, [price] if clarification else []) as r:
                        row = price if clarification else base
                        key = row['question_id']
                        pair = await self.playing(r, row)
                        if not clarification:
                            self.enqueue(r, price, 'base')
                        self.enqueue(r, unit, 'clarification')
                        r.state.update(robot_speaking=False, clarifications=[price, unit] if clarification else [unit])
                        if change in changes:
                            altered = dict(row, **{change: changes[change]})
                            if clarification:
                                r.state['clarifications'][0] = altered
                            else:
                                r.state['question'] = altered
                        elif change in guards:
                            r.state[change] = guards[change]
                        elif change == 'cancel':
                            self.assertTrue(await r.dialog.cancel(*pair))
                        await r.clock.advance(19)
                        self.assertEqual(r.wire.attempts, [raw(31)])
                        await r.clock.advance(1)
                        if change:
                            self.assertEqual(r.wire.attempts, [raw(31)])
                            continue
                        self.assertEqual(r.wire.attempts, [raw(31), raw(32)])
                        send = partial(apply, q, r.questions, r.addr)
                        self.assertEqual(send('playback_done', key, pair), (q.Effect('wait_answer', key),))
                        self.assertEqual(send('processed', key, pair), ())
                        self.assertEqual(send('select'), (q.Effect('selected', unit['question_id']),))

    async def test_readback_detection(self):
        for field, text, final, allowed in (
                ('amount', 'Верно, что двадцать тонн?', 'нет, две', False),
                ('amount', 'Двадцать тонн?', 'нет, две', False),
                ('price', 'Цена 12 500 ₽/т верно?', 'нет, 13 500 за тонну', False),
                ('amount', 'Какой объём?', 'повторите вопрос', True)):
            with self.subTest(text=text):
                old = addressed(dict(question_id='old', field=field, text=text))
                async with self.connected(old) as r:
                    player(r)
                    pair = await self.playing(r, old)
                    self.assertTrue(await r.dialog.cancel(*pair))
                    await r.clock.advance(100)
                    self.assertEqual(r.questions.state.statuses['old'], 'aborted')
                    apply(q, r.questions, r.addr, 'reevaluate', 'old', pair)
                    self.assertEqual(r.questions.state.queue, ('old',))
                    r.final.update(turn_id='correction', playback_epoch=8, text=final)
                    r.state.update(turn_id='correction', playback_epoch=8, final_text=final)
                    r.llm.result = answer(old)
                    r.tts.frames = [pcm(71)]
                    result = await propose(r)
                    if 'draft' in result:
                        auth = await r.dialog.authorize(result['draft'])
                        if 'permit' in auth:
                            await r.dialog.play(auth['permit'])
                            await settle()
                    self.assertEqual((r.tts.calls, r.wire.attempts),
                                     ([text, text], [raw(31), raw(71)]) if allowed else ([text], [raw(31)]))

    def test_resolved_selection_restore(self):
        for mode in ('disconnect', 'late_commit', 'continue', 'unresolved', 'resolved_at_commit'):
            with self.subTest(mode=mode):
                s = QuestionSession(**CONTACT, **address(1))
                send = partial(apply, q, s, address(1))
                for item in ('A', 'B'):
                    row = q.Question(item, 'grain', item, 'amount', 'local', 't1', 'base')
                    self.assertEqual(send('enqueue', question=row), ())
                self.assertEqual(send('select'), (q.Effect('selected', 'A'),))
                if mode == 'resolved_at_commit':
                    self.assertEqual(send('commit', 'A', ('r', 7), resolved={'A'}), ())
                else:
                    self.assertEqual(send('ack', human=True), ())
                    self.assertEqual(send('processed', resolved=() if mode == 'unresolved' else {'A'}), ())
                if mode == 'late_commit':
                    self.assertEqual(send('commit', 'A', ('r', 7)), ())
                    self.assertEqual(s.state.statuses['A'], 'resolved')
                if mode == 'continue':
                    self.assertEqual(send('select'), (q.Effect('selected', 'B'),))
                    self.assertEqual(send('commit', 'B', ('new', 8)), (q.Effect('play', 'B'),))
                    continue
                snap = s.snapshot()
                with self.assertRaises(ValueError):
                    QuestionSession(**dict(CONTACT, contact_id='other'), **address(2), previous=snap)
                retry = QuestionSession(**CONTACT, **address(2), previous=snap)
                expected = ('A', 'B') if mode == 'unresolved' else ('B',)
                self.assertEqual(retry.state.queue, expected)
                self.assertIsNone(retry.state.active)
                if mode != 'unresolved':
                    self.assertIsNone(s.state.active)
                    self.assertEqual(retry.state.statuses['A'], 'resolved')
                    self.assertEqual(retry.state.history, snap.state.history)
                self.assertEqual(apply(q, retry, address(2), 'select'), (q.Effect('selected', expected[0]),))
