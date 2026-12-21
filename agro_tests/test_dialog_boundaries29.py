"""29: окно до первого кадра, отмена connect и проверка источника ответа."""
import asyncio
from copy import deepcopy
from threading import Event
import unittest
from unittest.mock import patch

from agrobot import deepseek
import test_dialog_check29 as bg
import test_dialog_regress29 as prior
from test_facts27 import speech


class Connecting(prior.Wire):
    def __init__(self, socket_ready):
        super().__init__(connecting=True)
        if not socket_ready:
            self.sock = None
        self.exited = Event()

    def connect(self):
        try:
            super().connect()
        finally:
            self.exited.set()


class Boundaries(unittest.IsolatedAsyncioTestCase):
    rig = prior.Review.rig
    connect = prior.Review.connect
    until = prior.Review.until
    sent = prior.Review.sent
    complete = prior.Review.complete

    async def test_committed_future_question(self):
        for question, candidate, revoke in ((False, True, False), (True, False, False),
                                            (True, True, False), (True, False, True)):
            with self.subTest(question=question, candidate=candidate, revoke=revoke):
                async with bg.line() as (a, pool):
                    r = self.connect(a, pool)
                    if not candidate:
                        r.cloud.result['proposals'] = []
                    if not question:
                        r.cloud.result.pop('question')
                    draft = (await bg.propose(a))['draft']
                    await self.until(r.cloud.entered.is_set)
                    permit = (await a.dialog.authorize(draft))['permit']
                    a.tts.release.clear()
                    task = asyncio.create_task(a.dialog.play(permit))
                    try:
                        await self.until(a.tts.entered.is_set)
                        active = r.q.state.active
                        self.assertEqual((active.status, active.question_id, a.wire.attempts),
                                         ('committed', permit['question_id'], []))
                        self.assertEqual(r.c.state['version'], 0)
                        self.assertEqual(await self.complete(r), 'eligible')
                        self.assertEqual(r.c.state['version'], int(candidate))
                        self.assertEqual(r.q.state.active, active)
                        if revoke:
                            r.view['can_speak'] = False
                    finally:
                        a.tts.release.set()
                        result = await task
                    await bg.settle()
                    self.assertEqual(len(r.view['clarifications']), int(question))
                    if question:
                        future = r.view['clarifications'][0]['question_id']
                        self.assertNotEqual(future, permit['question_id'])
                        self.assertIn(future, r.q.state.queue)
                    self.assertEqual(len(r.cloud.calls), 1)
                    self.assertEqual(len(a.wire.attempts), int(not revoke), result)
                    if not revoke:
                        self.assertEqual(a.wire.attempts[0], bg.raw(31))

    async def test_preconnect_cancellation(self):
        for socket_ready in (True, False):
            for cause in ('cancelled', 'timeout'):
                with self.subTest(socket_ready=socket_ready, cause=cause):
                    for batch in range(2):
                        wires = [Connecting(socket_ready) for _ in range(4)]
                        owners = []
                        with patch.object(deepseek, 'HTTPSConnection', side_effect=wires):
                            try:
                                for i, wire in enumerate(wires):
                                    tag = f'{batch}-{i}'
                                    scope = dict(bg.SCOPE, attempt_id='A'+tag, session_id='S'+tag, line_id='L'+tag)
                                    owner = self.rig(bg.Rig(self, scope=scope), https=True)
                                    owners.append(owner)
                                    owner.submit()
                                    await self.until(wire.entered.is_set)
                                for owner in owners:
                                    if cause == 'cancelled':
                                        owner.session.close()
                                    else:
                                        owner.now = 1000
                                await self.until(lambda: all(r.rows('outbound') for r in owners))
                                for owner in owners:
                                    row, = owner.rows('outbound')
                                    self.assertEqual((row['reason'], row['outcome']), (cause, 'denied'))
                                # Не снимаем барьер стенда до проверки реального выхода из connect.
                                try:
                                    async with asyncio.timeout(.6):
                                        await self.until(lambda: all(w.exited.is_set() and w.closed.is_set()
                                                                     for w in wires))
                                except TimeoutError:
                                    pass
                                other = self.rig()
                                other.cloud.release.set()
                                other.submit()
                                await self.until(lambda: other.rows('outbound'))
                                row, = other.rows('outbound')
                                observed = (sum(w.exited.is_set() for w in wires),
                                            sum(w.closed.is_set() for w in wires),
                                            row['outcome'], len(other.cloud.calls))
                            finally:
                                for wire in wires:
                                    wire.release.set()
                                await self.until(lambda: all(w.closed.is_set() and w.exited.is_set() for w in wires))
                                self.assertFalse(any(w.posts for w in wires))
                                await bg.settle()
                            self.assertEqual(observed, (4, 4, 'eligible', 1), row['reason'])

    async def test_unit_conflict(self):
        for field, value, unit, original, variants in (
                ('volume', 8, 'т', 'Объём 8 тонн.', (('Объём 8 кг.', True),)),
                ('price', 14800, '₽/т', 'Цена 14800 рублей за тонну.',
                 (('Цена 14800 рублей.', False), ('Цена 14800 рублей за партию.', True)))):
            for text, conflict in ((original, False), *variants):
                with self.subTest(text=text):
                    r = self.rig()
                    link = r.c.play(field, f'P2: {value} {unit}, верно?')
                    r.c.confirmed(r.c.event(field, value, unit, speech('U4', original, 42, 2),
                                            answer=speech('U5', 'Да', 45), **link))
                    r.addr['field'] = field
                    r.final.update(turn_id='U6', at_ms=48000, text=text)
                    quote = str(value)
                    start = text.index(quote)
                    r.cloud.result = dict(proposals=[dict(field=field, value=value, quote=quote,
                        source_start=start, source_end=start + len(quote))])
                    before = deepcopy(r.c.state)
                    await self.sent(r)
                    reason = await self.complete(r)
                    self.assertEqual(r.c.state, before)
                    self.assertEqual((reason, r.rows('draft_checked')[0]['review']),
                                     ('conflict' if conflict else 'eligible', conflict))

    async def test_question_source(self):
        for late in (False, True):
            for source, proposal in (('P2', False), ('P1', True), ('P1', False), (None, False)):
                with self.subTest(late=late, source=source, proposal=proposal):
                    r = self.rig(bg.Rig(self, bg.call(self, ('P1', 'P2'))))
                    r.c.submit(r.c.event('price', 14800, None, speech('U4', r.final['text'], 42, 2),
                                         'candidate', item=source))
                    if not proposal:
                        r.cloud.result['proposals'] = []
                    before = deepcopy(r.c.state)
                    queue = r.q.state
                    allowed = source == 'P2'
                    receipt = r.session.submit(r.final, purpose='dialog_check', address=r.addr,
                                               fragment=r.final['text'])
                    if not allowed and receipt['reason'] in ('invalid', 'foreign'):
                        self.assertFalse(r.cloud.calls)
                    else:
                        self.assertEqual(receipt['reason'], 'pending')
                        await self.until(r.cloud.entered.is_set)
                        if late:
                            r.session.close()
                            frozen = deepcopy(r.rows('post_call'))
                            key = receipt['request_id']
                            reason = r.session.receive(key, deepcopy(r.cloud.result))
                            r.cloud.release.set()
                            await self.until(r.cloud.done.is_set)
                            await bg.settle()
                            self.assertEqual(r.rows('post_call'), frozen)
                        else:
                            reason = await self.complete(r)
                        if allowed:
                            self.assertEqual(reason, 'ended' if late else 'eligible')
                    self.assertEqual(r.c.state, before)
                    self.assertEqual((len(r.view['clarifications']), len(r.rows('remark'))),
                                     (int(allowed and not late), int(allowed and late)))
                    if late or not allowed:
                        self.assertEqual(r.q.state, queue)
                    else:
                        self.assertIn(r.view['clarifications'][0]['question_id'], r.q.state.queue)
                    if allowed:
                        row, = r.rows('remark') if late else r.view['clarifications']
                        self.assertEqual((row['table_key'], row['item_id']), ('offers', 'P2'))
                    elif receipt['reason'] == 'pending':
                        self.assertIn(reason, ('invalid', 'foreign'))
