"""26а–д: время жизни поправки, доступность уточнения и отзыв допуска."""
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from functools import partial
import unittest

import test_question_corrections26 as fixes
import test_question_history26 as history
from agrobot import local_dialogue as dialogue, question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import pcm, raw, settle
from test_interruption_review25 import player
from test_local_dialogue import BASE, UNIT, answer, line, propose
from test_question_integration import addressed, location
from test_question_session import CONTACT, address, apply


@asynccontextmanager
async def next_turn(first, retry, text):
    async with (line('retry') if retry else nullcontext((first, first.pool))) as (r, pool):
        if retry:
            busy = QuestionSession(**CONTACT, **address(2), previous=first.questions.snapshot())
            r.questions = QuestionSession(**CONTACT, **r.addr, previous=busy.snapshot())
            r.state.update(question=fixes.OLD, clarifications=[], resolved=[])
            r.dialog = dialogue.DialogueSession(
                r.pipe, pool, dialogue.LocalLLM(r.llm), dialogue.LocalTTS(r.tts), **r.addr,
                current=lambda: deepcopy(r.state), clock_ms=lambda: r.clock.now,
                timeout_ms=1500, questions=r.questions)
        r.final.update(turn_id='next', playback_epoch=9, text=text)
        r.state.update(turn_id='next', playback_epoch=9, final_text=text)
        r.tts.frames = [pcm(81)]
        yield r


class Lifetime26(unittest.IsolatedAsyncioTestCase):
    connected = fixes.Corrections26.connected
    enqueue = fixes.Corrections26.enqueue
    permit = fixes.Corrections26.permit
    play = fixes.Corrections26.play
    playing = fixes.Corrections26.playing
    add_revision = fixes.Corrections26.add_revision
    replace = fixes.Corrections26.replace

    async def interrupt_old(self, r):
        player(r)
        pair = await self.playing(r, fixes.OLD)
        self.assertTrue(await r.dialog.cancel(*pair))
        await r.clock.advance(100)
        apply(q, r.questions, r.addr, 'reevaluate', 'old', pair)
        history.correction(r)

    async def attempt(self, r, row):
        r.llm.result = answer(row)
        result = await propose(r)
        if 'draft' in result:
            result = await r.dialog.authorize(result['draft'])
            if 'permit' in result:
                result = await r.dialog.play(result['permit'])
                await settle()
        return result

    async def test_source_lifetime(self):
        for mode in ('reject', 'hidden', 'late', 'retry', 'hidden_retry', 'other_item', 'revision'):
            with self.subTest(mode=mode):
                async with self.connected(fixes.OLD) as first:
                    await self.interrupt_old(first)
                    check = self.add_revision(first, 'check', fixes.TWO)
                    stale = dict(check, question_id='stale', text=history.OLD)
                    if mode == 'other_item':
                        stale['item_id'] = 'B'
                    if mode == 'revision':
                        stale['source'] = dict(check['source'], revision=4)
                    hidden = mode in ('reject', 'hidden', 'hidden_retry')
                    if hidden:
                        self.enqueue(first, stale, 'clarification')
                    pair = await self.replace(first, 'old', 'check', mode == 'reject')
                    if mode == 'reject':
                        self.assertEqual(first.questions.state.statuses['stale'], 'planned')
                        self.assertEqual(first.wire.attempts, [raw(31)])
                        self.assertEqual(first.tts.calls, [history.OLD])
                        continue
                    send = partial(apply, q, first.questions, first.addr)
                    send('playback_started', 'check', pair)
                    self.assertEqual(send('playback_done', 'check', pair), (q.Effect('wait_answer', 'check'),))
                    send('processed', 'check', pair)
                    await first.clock.advance(100)
                    self.assertEqual(first.wire.attempts, [raw(31), raw(71)])
                    log = first.questions.state.history
                    async with next_turn(first, mode.endswith('retry'), 'дальше') as r:
                        if not hidden:
                            row = q.Question('stale', stale['table_key'], stale['item_id'], stale['field'],
                                             stale['source'], stale['source']['turn_id'], 'clarification')
                            self.assertEqual(apply(q, r.questions, r.addr, 'enqueue', question=row), ())
                        r.state['clarifications'] = [stale]
                        before = r.questions.state
                        calls = len(r.tts.calls)
                        await self.attempt(r, stale)
                        allowed = mode in ('other_item', 'revision')
                        state = r.questions.state
                        self.assertEqual(state.history[:len(log)], log)
                        self.assertEqual((state.statuses['old'], state.statuses['check']),
                                         ('superseded', 'processed'))
                        self.assertEqual((r.tts.calls[calls:], raw(81) in r.wire.attempts,
                                          'stale' in before.queue),
                                         ([history.OLD], True, True) if allowed else ([], False, False))
                        if not allowed:
                            retry = QuestionSession(**CONTACT, **address(4), previous=r.questions.snapshot())
                            self.assertNotIn('stale', retry.state.queue)
                            self.assertIsNone(state.active)

    async def test_head_eligibility(self):
        unit = addressed(UNIT, 'B')
        closed = dict(unit, item_id='C', question_id='closed')
        for end in history.ENDS:
            for mode in ('visible', 'hidden', 'busy', 'closed', 'alone', 'fresh'):
                with self.subTest(end=end, mode=mode):
                    async with self.connected(fixes.OLD) as first:
                        await self.interrupt_old(first)
                        if mode == 'closed':
                            self.enqueue(first, closed, 'clarification')
                        check = self.add_revision(first, 'check', fixes.TWO)
                        pair = await self.replace(first, 'old', 'check')
                        send = partial(apply, q, first.questions, first.addr)
                        send('playback_started', 'check', pair)
                        if end == 'playback_aborted':
                            self.assertTrue(await first.dialog.cancel(*pair))
                        else:
                            send(end, 'check', pair)
                        await first.clock.advance(100)
                        log = first.questions.state.history
                        self.assertEqual(log[-1].status, 'aborted' if end == 'playback_aborted' else end)
                        text = 'нет, три' if mode == 'fresh' else 'По второй партии цена 14 800'
                        # A direct unknown-end event does not advance the local player's epoch.
                        retry = mode == 'busy' or (mode == 'fresh' and end == 'delivery_unknown')
                        async with next_turn(first, retry, text) as r:
                            apply(q, r.questions, r.addr, 'reevaluate', 'check', pair)
                            self.assertIn('check', r.questions.state.queue)
                            r.state['clarifications'] = [] if mode == 'hidden' else [check]
                            if mode == 'closed':
                                r.state['clarifications'].insert(0, closed)
                                r.state['resolved'] = [location(closed)]
                            calls = len(r.tts.calls)
                            if mode == 'alone':
                                await self.attempt(r, check)
                                self.assertEqual(r.tts.calls[calls:], [])
                                self.assertNotIn(raw(81), r.wire.attempts)
                                self.assertIsNone(r.questions.state.active)
                                continue
                            self.enqueue(r, unit, 'clarification')
                            r.state['clarifications'].append(unit)
                            if mode == 'fresh':
                                self.add_revision(r, 'latest', fixes.THREE)
                                await self.replace(r, 'check', 'latest')
                                self.assertEqual(r.tts.calls[calls:], [fixes.THREE])
                                self.assertIn('q-unit', r.questions.state.queue)
                                continue
                            result = await self.attempt(r, unit)
                            state = r.questions.state
                            self.assertEqual((state.statuses['q-unit'], r.tts.calls[calls:],
                                              raw(81) in r.wire.attempts),
                                             ('committed', [unit['text']], True), result)
                            self.assertEqual(r.llm.calls[-1]['clarifications'], [unit])
                            self.assertEqual(state.history, log)
                            self.assertEqual(state.statuses['check'], 'planned')
                            if mode == 'closed':
                                self.assertEqual(state.statuses['closed'], 'resolved')

    async def test_resolved_revocation(self):
        base = addressed(BASE)
        other = dict(base, item_id='B', question_id='other')
        trusted = dict(normal={}, denied=dict(can_speak=False), human=dict(human_speaking=True),
                       robot=dict(robot_speaking=True), expired=dict(expired=True))
        invalid = dict(inactive=dict(active=False), attempt=dict(attempt_id='foreign'),
                       session=dict(session_id='foreign'), line=dict(line_id='foreign'),
                       owner=dict(owner_id='foreign'), stale=dict(card_version=3),
                       malformed=dict(card_version='4'), revision=dict(revision=2))
        for stage in ('authorize', 'play'):
            for cause, changes in (trusted | invalid).items():
                with self.subTest(stage=stage, cause=cause):
                    async with self.connected(base) as r:
                        r.state.update(owner_id=CONTACT['owner_id'])
                        r.llm.result = answer(base)
                        draft = (await propose(r))['draft']
                        if stage == 'play':
                            permit = (await r.dialog.authorize(draft))['permit']
                        self.assertEqual(r.questions.state.active.question_id, 'q-place')
                        self.enqueue(r, other, 'base')
                        r.state.update(resolved=[location(base)], **changes)
                        if stage == 'authorize':
                            result = await r.dialog.authorize(draft)
                            self.assertEqual(result['reason'], 'stale_draft')
                        else:
                            result = await r.dialog.play(permit)
                            self.assertEqual(result['reason'], 'stale_permit')
                        await settle()
                        state = r.questions.state
                        self.assertIsNone(state.active)
                        self.assertFalse(r.tts.calls or r.wire.attempts or r.pipe.stats().synthesis)
                        self.assertEqual([a.status for a in state.history], ['cancelled'])
                        retry = QuestionSession(**CONTACT, **address(3), previous=r.questions.snapshot())
                        expected = ('other',) if cause in trusted else ('q-place', 'other')
                        self.assertEqual((state.queue, retry.state.queue, state.statuses['q-place']),
                                         (expected, expected, 'resolved' if cause in trusted else 'planned'))
                        self.assertEqual(apply(q, retry, address(3), 'select'),
                                         (q.Effect('selected', expected[0]),))
