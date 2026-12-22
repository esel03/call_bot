"""Этап 26: переходы после прерывания, финала и истечения бюджета."""
import unittest

import test_question_integration as integration
from agrobot import local_dialogue, question_state as q
from agrobot.question_session import QuestionSession
from test_audio_pipeline import pcm, raw, settle
from test_interruption_review25 import player
from test_local_dialogue import BASE, KNOWN, UNIT, answer, line, propose
from test_question_integration import addressed, location
from test_question_session import CONTACT, address, apply


def expired(session, addr, event, speaking=False):
    return session.apply(event, q.Context(True, speaking, False, set(), (), True), **addr)


class Review26(unittest.IsolatedAsyncioTestCase):
    connected = integration.QuestionIntegrationTests.connected
    enqueue = integration.QuestionIntegrationTests.enqueue
    permit = integration.QuestionIntegrationTests.permit
    play = integration.QuestionIntegrationTests.play
    pair = ('response', 7)

    def interrupted(self, end='playback_aborted'):
        addr = address(1)
        s = QuestionSession(**CONTACT, **addr)
        row = q.Question('p', 'grain', 'A', 'price', 'local', 't1', 'base')
        apply(q, s, addr, 'enqueue', question=row)
        self.assertEqual(apply(q, s, addr, 'select'), (q.Effect('selected', 'p'),))
        self.assertEqual(apply(q, s, addr, 'commit', 'p', self.pair), (q.Effect('play', 'p'),))
        for kind in ('playback_started', end):
            self.assertEqual(apply(q, s, addr, kind, 'p', self.pair), ())
        self.assertIsNone(s.state.active)
        self.assertFalse(s.state.queue)
        return s

    def test_reevaluation_before_finish(self):
        for end in ('playback_aborted', 'delivery_unknown'):
            for retry, facts, resolved in [(False, (), ()), (False, ('crop',), ('p',)),
                                           (True, (), ('p',)), (True, ('crop',), ())]:
                with self.subTest(end=end, retry=retry, facts=facts):
                    s = self.interrupted(end)
                    addr = address(2 if retry else 1)
                    if retry:
                        s = QuestionSession(**CONTACT, **addr, previous=s.snapshot())
                    self.assertEqual(apply(q, s, addr, 'finish', facts=facts), ())
                    self.assertFalse(s.state.finished or s.state.active or s.state.recap_used)
                    apply(q, s, addr, 'reevaluate', 'p', self.pair, resolved=resolved)
                    if resolved:
                        self.assertEqual(apply(q, s, addr, 'finish'), (q.Effect('finish'),))
                    else:
                        self.assertEqual(apply(q, s, addr, 'select'), (q.Effect('selected', 'p'),))
            with self.subTest(budget=end):
                self.assertEqual(expired(self.interrupted(end), address(1), q.Event('finish')),
                                 (q.Effect('finish_incomplete'),))

    def test_expired_answer_owner(self):
        addr = address(1)
        for kind, key, response, epoch in [('finish', None, None, None),
                                            ('processed', 'other', *self.pair),
                                            ('processed', 'p', 'foreign', 7),
                                            ('processed', 'p', 'response', 6)]:
            with self.subTest(event=kind, key=key, response=response, epoch=epoch):
                s = self.interrupted()
                self.assertEqual(expired(s, addr, q.Event('finish'), True), ())
                self.assertTrue(s.state.expired)
                self.assertEqual(apply(q, s, addr, kind, key, (response, epoch),
                                       human=kind == 'processed'), ())
                self.assertFalse(s.state.finished)
                self.assertEqual(apply(q, s, addr, 'processed', 'p', self.pair),
                                 (q.Effect('finish_incomplete'),))
                self.assertTrue(s.state.finished and s.state.incomplete)
                self.assertEqual(s.state.statuses['p'], 'aborted')
                self.assertEqual(apply(q, s, addr, 'finish'), ())

    async def playing(self, r, row):
        pair = await self.play(r, await self.permit(r, row))
        self.assertEqual(apply(q, r.questions, r.addr, 'playback_started', row['question_id'], pair), ())
        self.assertEqual(r.questions.state.active.status, 'playing')
        return pair

    async def test_terminal_effects(self):
        base, unit = addressed(BASE), addressed(UNIT)
        for end in ('direct', 'interrupt', 'close'):
            with self.subTest(end=end):
                async with self.connected(base) as r:
                    pair = await self.playing(r, base)
                    self.enqueue(r, unit, 'clarification')
                    self.assertEqual(expired(r.questions, r.addr, q.Event('finish')), ())
                    effects = ()
                    if end == 'direct':
                        effects = apply(q, r.questions, r.addr, 'playback_aborted', base['question_id'], pair)
                    elif end == 'interrupt':
                        self.assertTrue(await r.dialog.cancel(*pair))
                    else:
                        await r.pipe.close()
                    await settle()
                    self.assertTrue(r.questions.state.finished and r.questions.state.incomplete)
                    self.assertEqual(r.questions.state.post_call, (unit['question_id'],))
                    # Observe public notifications, not the state change in isolation.
                    effects += apply(q, r.questions, r.addr, 'finish')
                    effects += tuple(q.Effect(e['kind'], e.get('question_id')) for e in r.dialog.trace
                                     if e['kind'] in ('post_call', 'finish_incomplete'))
                    self.assertEqual(effects, (q.Effect('post_call', unit['question_id']),
                                               q.Effect('finish_incomplete')))
                    self.assertEqual(apply(q, r.questions, r.addr, 'finish'), ())

    async def test_own_playback(self):
        base = addressed(BASE)
        for mode in ('quiet', 'owner', 'revoked', 'cancel'):
            with self.subTest(mode=mode):
                async with self.connected(base) as r:
                    pair = await self.playing(r, base)
                    if mode != 'quiet':
                        r.state['robot_speaking'] = True
                    if mode == 'revoked':
                        r.state['can_speak'] = False
                    if mode == 'cancel':
                        self.assertTrue(await r.dialog.cancel(*pair))
                    await r.clock.advance(19)
                    self.assertEqual(r.wire.attempts, [raw(31)])
                    await r.clock.advance(1)
                    if mode in ('quiet', 'owner'):
                        self.assertEqual(r.wire.attempts, [raw(31), raw(32)])
                        self.assertEqual(r.questions.state.active.status, 'playing')
                        self.assertEqual(apply(q, r.questions, r.addr, 'playback_done', base['question_id'], pair),
                                         (q.Effect('wait_answer', base['question_id']),))
                    else:
                        self.assertEqual(r.wire.attempts, [raw(31)])

    async def test_addressed_correction(self):
        old = addressed(dict(question_id='old', field='amount', text='Ячмень, двадцать тонн, верно?'))
        text = 'нет, две'
        for mode in ('repeat', 'source', 'value', 'selected', 'valid'):
            with self.subTest(mode=mode):
                async with self.connected(old) as r:
                    player(r)
                    pair = await self.playing(r, old)
                    self.assertTrue(await r.dialog.cancel(*pair))
                    await r.clock.advance(100)
                    self.assertEqual(r.questions.state.statuses['old'], 'aborted')
                    apply(q, r.questions, r.addr, 'reevaluate', 'old', pair)
                    r.final.update(turn_id='correction', playback_epoch=8, text=text)
                    r.state.update(turn_id='correction', playback_epoch=8, final_text=text)
                    row = old
                    if mode != 'repeat':
                        source = dict(turn_id='correction', revision=2 if mode == 'source' else 3, text=text)
                        fresh = dict(old, question_id='check', source=source, text='Ячмень, две тонны, верно?')
                        row = dict(fresh, text=old['text']) if mode == 'value' else fresh
                        rows = [row]
                        if mode == 'selected':
                            row = dict(fresh, question_id='stale', text=old['text'])
                            rows.append(row)  # queue priority differs from input order
                        for item in reversed(rows):
                            try:
                                self.enqueue(r, item, 'clarification')
                            except ValueError as exc:
                                self.fail(f'Не принят структурированный источник финала: {exc}')
                        r.state['clarifications'] = rows
                    r.llm.result = answer(row)
                    r.tts.frames = [pcm(71)]
                    result = await propose(r)
                    if 'draft' in result:
                        auth = await r.dialog.authorize(result['draft'])
                        if 'permit' in auth:
                            await r.dialog.play(auth['permit'])
                            await settle()
                    valid = mode == 'valid'
                    self.assertEqual(r.tts.calls, [old['text']] + ([row['text']] if valid else []))
                    self.assertEqual(r.wire.attempts, [raw(31)] + ([raw(71)] if valid else []))
                    if valid:
                        self.assertEqual(r.llm.calls[-1]['clarifications'][0]['source'], source)

    async def test_final_without_selection(self):
        base, unit = addressed(BASE), addressed(UNIT)
        for change in ({}, {'text': 'Другая цена'}, {'revision': 4}):
            with self.subTest(change=change):
                async with self.connected(base, resolved=[location(base)]) as r:
                    self.assertEqual((await propose(r, text=''))['reason'], 'invalid_final')
                    self.assertEqual((await propose(r))['reason'], 'no_selection')
                    self.assertFalse(r.questions.state.queue)
                    self.enqueue(r, unit, 'clarification')
                    r.state['clarifications'] = [unit]
                    r.final.update(change)
                    r.state.update(final_text=r.final['text'], revision=r.final['revision'])
                    result = await propose(r)
                    if change:
                        self.assertEqual(result, dict(status='review', reason='conflicting_final'))
                    else:
                        self.assertNotIn('draft', result)
                    self.assertFalse(r.llm.calls or r.tts.calls or r.wire.attempts or r.questions.state.active)
                    r.state.update(turn_id='t2', playback_epoch=8)
                    r.final.update(turn_id='t2', playback_epoch=8)
                    await self.play(r, await self.permit(r, unit))

    async def test_legacy_resolved(self):
        price, unit = addressed(KNOWN[1]), addressed(UNIT)
        for base, clarifications in [(price, [unit]), (unit, [price])]:
            with self.subTest(base=base['field']):
                async with line() as (r, _):
                    r.connect(local_dialogue)
                    r.state.update(question=base, clarifications=clarifications, resolved=['price'])
                    result = await propose(r)
                    request, = r.llm.calls
                    self.assertEqual(request['question'], None if base == price else unit)
                    self.assertEqual(request['clarifications'], [unit] if base == price else [])
                    self.assertEqual(result['draft']['question_id'], unit['question_id'])
                    self.assertFalse(r.tts.calls or r.wire.attempts)
        async with self.connected(price, resolved=[location(addressed(price, 'B'))]) as r:
            await self.play(r, await self.permit(r, price))
