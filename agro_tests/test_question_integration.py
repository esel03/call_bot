"""26б–д. DialogueSession + AudioPipeline, локальные часы и синтетическая речь.
Адрес в resolved — словарь table_key/item_id/field, без привязки к тексту.
"""
from contextlib import asynccontextmanager
from copy import deepcopy
import unittest
from unittest.mock import patch

from agrobot import local_dialogue as dialogue
from test_audio_pipeline import blocked, raw, settle
from test_local_dialogue import BASE, CONTEXT, KNOWN, UNIT, answer, line, propose
from test_question_session import CONTACT, apply, session_class
from test_question_state import api


def addressed(row, item='A', table='grain'):
    return dict(row, table_key=table, item_id=item, source='local')


def location(row):
    return {k: row[k] for k in ('table_key', 'item_id', 'field')}


class QuestionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def enqueue(self, r, row, kind):
        q = self.q.Question(row['question_id'], row['table_key'], row['item_id'], row['field'],
                            row['source'], r.final['turn_id'], kind)
        self.assertEqual(apply(self.q, r.questions, r.addr, 'enqueue', question=q), ())

    @asynccontextmanager
    async def connected(self, base, clarifications=(), resolved=()):
        Session = session_class(self)
        self.q = api(self)
        async with line() as (r, pool):
            r.questions = Session(**CONTACT, **r.addr)
            r.state.update(question=base, clarifications=list(clarifications), resolved=list(resolved))
            self.enqueue(r, base, 'base')
            for row in clarifications:
                self.enqueue(r, row, 'clarification')
            r.dialog = dialogue.DialogueSession(
                r.pipe, pool, dialogue.LocalLLM(r.llm), dialogue.LocalTTS(r.tts), **r.addr,
                current=lambda: deepcopy(r.state), clock_ms=lambda: r.clock.now,
                timeout_ms=1500, questions=r.questions)
            yield r

    async def permit(self, r, row):
        r.llm.result = answer(row)
        result = await propose(r)
        self.assertIn('draft', result, result)
        key = row['question_id']
        self.assertEqual(result['draft']['question_id'], key)
        self.assertEqual(r.questions.state.active.question_id, key)
        self.assertEqual(r.questions.state.statuses[key], 'selected')
        authorized = await r.dialog.authorize(result['draft'])
        self.assertIn('permit', authorized, authorized)
        self.assertFalse(r.tts.calls or r.wire.attempts)
        return authorized['permit']

    async def play(self, r, permit):
        result = await r.dialog.play(permit)
        pair = (permit['response_id'], permit['playback_epoch'])
        self.assertEqual(result.get('response_id'), pair[0], result)
        await settle()
        a = r.questions.state.active
        self.assertEqual((a.question_id, a.response_id, a.generation, a.status),
                         (permit['question_id'], *pair, 'committed'))
        self.assertEqual(r.wire.attempts, [raw(31)])
        return pair

    async def test_stand_control(self):
        async with line() as (r, _):
            r.connect(dialogue)
            draft = (await propose(r))['draft']
            permit = (await r.dialog.authorize(draft))['permit']
            await r.dialog.play(permit)
            await settle()
            await r.clock.advance(20)
            self.assertEqual(r.wire.attempts, [raw(31), raw(32)])
            self.assertNotIn('playback_done', [t.kind for t in r.pipe.stats().trace])

    async def test_two_fields_one_final(self):
        known = [addressed(row) for row in KNOWN]
        for table, lot in [('grain', 'B'), ('other', 'A')]:
            with self.subTest(table=table, lot=lot):
                next_row = addressed(dict(KNOWN[1], question_id='remaining',
                                          text='А какая цена у второй партии?'), lot, table)
                async with self.connected(next_row, known, map(location, known)) as r:
                    async with blocked(r.pool) as background:
                        permit = await self.permit(r, next_row)
                        self.assertFalse(background[0].done())
                    request, = r.llm.calls
                    self.assertEqual((request['final'], request['context'], request['question'],
                                      request['clarifications']), (r.final, CONTEXT, next_row, []))
                    before = deepcopy(r.questions.state)
                    self.assertNotIn('draft', await propose(r))
                    self.assertEqual(r.questions.state, before)
                    self.assertEqual(len(r.llm.calls), 1)
                    self.assertFalse({'q-crop', 'q-price'} & set(before.queue))
                    await self.play(r, permit)
                    self.assertEqual(r.tts.calls, [next_row['text']])

    async def test_player_boundary(self):
        unit = addressed(UNIT)
        for outcome in ('done', 'interrupt', 'close', 'close_sent'):
            with self.subTest(outcome=outcome):
                async with self.connected(addressed(BASE), [unit]) as r:
                    pair = await self.play(r, await self.permit(r, unit))
                    key = unit['question_id']

                    def player(kind):
                        return apply(self.q, r.questions, r.addr, kind, key, pair)

                    self.assertEqual(player('playback_started'), ())
                    await r.clock.advance(19)
                    self.assertEqual(r.wire.attempts, [raw(31)])
                    if outcome in ('done', 'close_sent'):
                        await r.clock.advance(1)
                        self.assertEqual(r.wire.attempts, [raw(31), raw(32)])
                        self.assertEqual(r.questions.state.statuses[key], 'playing')
                    if outcome == 'done':
                        self.assertEqual(player('playback_done'), (self.q.Effect('wait_answer', key),))
                        self.assertEqual(player('playback_done'), ())
                        self.assertEqual(r.questions.state.statuses[key], 'waiting')
                        self.assertEqual(player('processed'), ())
                        self.assertEqual(r.questions.state.statuses[key], 'processed')
                        continue
                    if outcome == 'interrupt':
                        self.assertTrue(await r.dialog.cancel(*pair))
                        await r.clock.advance(20)
                        self.assertEqual(r.wire.attempts, [raw(31)])
                        reason = 'aborted'
                    else:
                        await r.pipe.close()
                        reason = 'delivery_unknown'
                    self.assertIsNone(r.questions.state.active)
                    self.assertEqual(r.questions.state.statuses[key], reason)
                    self.assertEqual([(a.question_id, a.response_id, a.generation, a.status)
                                      for a in r.questions.state.history], [(key, *pair, reason)])
                    before = deepcopy(r.questions.state)
                    for event in ('playback_done', 'ack', 'processed'):
                        self.assertEqual(player(event), ())
                        self.assertEqual(r.questions.state, before)

    async def test_precommit_guard_and_recovery(self):
        base, unit = addressed(BASE), addressed(UNIT)
        for cause in ('commit', 'can_speak', 'active', 'card_version', 'resolved', 'priority'):
            with self.subTest(cause=cause):
                async with self.connected(base) as r:
                    permit = await self.permit(r, base)
                    old = deepcopy(r.state)
                    if cause == 'priority':
                        self.enqueue(r, unit, 'clarification')  # очередь изменилась, снимок ещё нет
                    elif cause == 'resolved':
                        r.state['resolved'] = [location(base)]
                    elif cause == 'card_version':
                        r.state['card_version'] += 1
                    elif cause != 'commit':
                        r.state[cause] = False
                    with patch.object(r.pipe, 'commit', return_value=False) as commit:
                        result = await r.dialog.play(permit)
                        if cause == 'commit':
                            commit.assert_called_once()
                            self.assertEqual(result['reason'], 'commit_rejected')
                        else:
                            commit.assert_not_called()
                    self.assertTrue(result['reason'])
                    self.assertIsNone(r.questions.state.active)
                    self.assertFalse(r.tts.calls or r.wire.attempts or r.pipe.stats().synthesis)
                    self.assertTrue(all(a.status == 'cancelled' for a in r.questions.state.history))
                    if cause == 'resolved':
                        self.assertNotIn(base['question_id'], r.questions.state.queue)
                        continue
                    r.state = old
                    r.state.update(turn_id='t2', playback_epoch=8)
                    r.final.update(turn_id='t2', playback_epoch=8)
                    if cause == 'priority':
                        r.state['clarifications'] = [unit]
                    row = unit if cause == 'priority' else base
                    await self.play(r, await self.permit(r, row))
