"""Этап 29: границы передачи, локального ответа и владения задачей."""
import asyncio
from copy import deepcopy
from threading import Event
import unittest
from unittest.mock import patch

from agrobot import deepseek
from agrobot.dialog_check import DialogCheckSession
import test_dialog_check29 as bg
from test_dialog_check_policy29 import PURPOSES
from test_facts27 import speech
from test_lot_review28 import reserve


class Wire:
    """Барьер либо внутри connect, либо после POST; shutdown снимает ожидание."""
    def __init__(self, connecting=False):
        self.connecting = connecting
        self.sock = self
        self.entered, self.release, self.closed = Event(), Event(), Event()
        self.posts = []

    def connect(self):
        if self.connecting:
            self.entered.set()
            self.release.wait(5)

    def request(self, method, target, body, headers):
        self.posts.append(method)

    def getresponse(self):
        self.entered.set()
        self.release.wait(5)
        raise ConnectionError('offline')

    def shutdown(self, how):
        self.release.set()

    def close(self):
        self.release.set()
        self.closed.set()


class Review(unittest.IsolatedAsyncioTestCase):
    until = bg.Background.until
    sent = bg.Background.sent
    complete = bg.Background.complete

    def rig(self, r=None, https=False):
        r = r or bg.Rig(self)
        if https:
            client = deepseek.DeepSeekClient('https://example.invalid/chat', 'dummy', timeout=5)
            r.session = DialogCheckSession(questions=r.q, client=client, policy=lambda: deepcopy(r.rights),
                current=r.current, publish=r.publish, clock_ms=lambda: r.now, timeout_ms=1000)
        else:
            r.start(DialogCheckSession)
        self.addCleanup(r.stop)
        return r

    async def test_egress_fence(self):
        for purpose in PURPOSES:
            for change in ('allowed', 'revoked', 'closed', 'deadline'):
                with self.subTest(purpose=purpose, change=change):
                    wire = Wire(connecting=True)
                    with patch.object(deepseek, 'HTTPSConnection', return_value=wire):
                        r = self.rig(https=True)
                        self.assertTrue(r.submit(purpose))
                        await self.until(wire.entered.is_set)
                        if change == 'revoked':
                            r.rights['permissions']['fields'] = False
                        elif change == 'closed':
                            r.session.close()
                        elif change == 'deadline':
                            r.now = 1000
                        wire.release.set()
                        await self.until(lambda: wire.closed.is_set() and r.rows('outbound'))
                    self.assertEqual(wire.posts, ['POST'] if change == 'allowed' else [])
                    self.assertFalse(r.c.state['facts'] or r.q.state.queue)
                    if change == 'revoked':
                        self.assertFalse(r.rows('outbound')[0]['allowed'])

    async def test_disclosure_composition(self):
        for restart, texts in ((False, ('НДС включён.', 'Без НДС.')),
                               (True, ('НДС включён.', 'Без НДС.')),
                               (True, ('Цена 14800 рублей.', 'Цена 12345 рублей.'))):
            for order in (PURPOSES, PURPOSES[::-1]):
                with self.subTest(restart=restart, texts=texts, order=order):
                    r = self.rig()
                    r.addr['field'] = 'price' if texts[0].startswith('Цена') else 'vat'
                    r.cloud.result = dict(proposals=[])
                    r.cloud.release.set()
                    for i, purpose in enumerate(order):
                        if i and restart:
                            # Замена обработчика, не отбой: владелец, попытка и очередь прежние.
                            self.addCleanup(r.session.close)
                            r.start(DialogCheckSession)
                        r.final.update(text=texts[i], turn_id=f'U{i}', at_ms=42000 + i * 1000)
                        r.submit(purpose)
                        await self.until(lambda: len(r.rows('outbound')) > i)
                    self.assertEqual(([e['allowed'] for e in r.rows('outbound')], len(r.cloud.calls)),
                                     ([True, False], 1))
                    self.assertEqual(r.cloud.calls[0][1]['fragment'], texts[0])

    def connect(self, a, pool, two=False):
        r = self.rig(bg.Rig(self, bg.call(self, ()) if two else None, scope=bg.SCOPE | a.addr))
        r.final.update(turn_id='t1', revision=3)
        a.final = r.final
        base = bg.addressed(bg.BASE, 'P2', 'offers')
        bg.apply(bg.qs, r.q, a.addr, 'enqueue', question=bg.qs.Question(
            base['question_id'], 'offers', 'P2', base['field'], 'local', 't1', 'base'))
        a.llm.result = bg.answer(base)
        r.view.update(question=base, references=[], playback_epoch=7)
        a.state = r.view
        a.dialog = bg.local.DialogueSession(a.pipe, pool, bg.local.LocalLLM(a.llm), bg.local.LocalTTS(a.tts),
            **a.addr, current=r.current, clock_ms=lambda: a.clock.now, timeout_ms=1500,
            questions=r.q, check_session=r.session)
        return r

    async def test_fast_result_silence(self):
        for during in (True, False):
            for clarify in (False, True):
                with self.subTest(during_generation=during, clarify=clarify):
                    async with bg.line() as (a, pool):
                        r = self.connect(a, pool)
                        if not clarify:
                            r.cloud.result.pop('question')
                        if during:
                            a.llm.release.clear()
                        task = asyncio.create_task(bg.propose(a))
                        await self.until(a.llm.entered.is_set)
                        if not during:
                            self.assertIn('draft', await task)
                        await self.until(r.cloud.entered.is_set)
                        self.assertEqual(await self.complete(r), 'eligible')
                        self.assertEqual(r.current()['card_version'], 1)
                        wanted = a.state['clarifications'][0] if clarify else a.state['question']
                        a.llm.release.set()
                        result = await task
                        if 'draft' in result:
                            result = await a.dialog.authorize(result['draft'])
                        if 'permit' not in result and clarify:
                            a.llm.result = bg.answer(wanted)
                            retry = await bg.propose(a)
                            self.assertIn('draft', retry, (result, retry))
                            result = await a.dialog.authorize(retry['draft'])
                        self.assertIn('permit', result)
                        self.assertEqual(result['permit']['question_id'], wanted['question_id'])
                        await a.dialog.play(result['permit'])
                        await bg.settle()
                        self.assertEqual(a.wire.attempts, [bg.raw(31)])
                        self.assertEqual(len(r.cloud.calls), 1)

    async def test_candidate_evidence(self):
        for field, text, value, unit in (('price', 'Цена 14800 рублей за тонну.', 14800, '₽/т'),
                                         ('volume', 'Объём 8 тонн.', 8, 'т')):
            for cloud in (False, True):
                with self.subTest(field=field, cloud=cloud):
                    r = self.rig()
                    r.final['text'] = text
                    r.addr['field'] = field
                    if cloud:
                        start = text.index(str(value))
                        r.cloud.result = dict(proposals=[dict(field=field, value=value, quote=str(value),
                            source_start=start, source_end=start + len(str(value)))])
                        await self.sent(r)
                        self.assertEqual(await self.complete(r), 'eligible')
                        candidate, = r.c.state['events'].values()
                        self.assertEqual((candidate['kind'], candidate['field'], candidate['value']),
                                         ('candidate', field, value))
                        self.assertIsNone(r.c.result()['card']['offers'][0][field])
                    link = r.c.play(field, f'P2: {value} {unit}, верно?')
                    event = r.c.event(field, value, unit, speech('U4', text, 42, 2),
                                      answer=speech('U5', 'Да', 45), **link)
                    try:
                        r.c.confirmed(event)
                    except ValueError as exc:
                        self.fail(f'Локальная сверка {field} той же редакции отклонена: {exc}')

    async def test_bound_fragment(self):
        for mode in ('direct', 'integrated', 'ambiguous'):
            with self.subTest(mode=mode):
                async with bg.line() as (a, pool):
                    r = self.connect(a, pool, two=True)
                    target = r.final['text']
                    first = target if mode == 'ambiguous' else 'Цена 12000 рублей.'
                    for key, quote in (('P1', first), ('P2', target)):
                        self.assertEqual(reserve(r.c, speech('t1', quote, 42, 3), key), key)
                    r.final['text'] = first + ' ' + target
                    version = r.c.state['version']
                    if mode == 'direct':
                        receipt = r.session.submit(r.final, purpose='dialog_check', address=r.addr, fragment=target)
                        self.assertTrue(receipt['request_id'], receipt)
                    else:
                        self.assertIn('draft', await bg.propose(a))
                    if mode != 'ambiguous':
                        await asyncio.to_thread(r.cloud.entered.wait, .4)
                    self.assertEqual([x[1] for x in r.cloud.calls], [] if mode == 'ambiguous' else
                                     [dict(fragment=target, lot='A', revision=version)])
                    self.assertFalse(r.c.state['facts'])
                    r.stop()

    async def test_worker_release(self):
        for cause in ('close', 'timeout'):
            with self.subTest(cause=cause):
                wires = [Wire() for _ in range(4)]
                owners = []
                with patch.object(deepseek, 'HTTPSConnection', side_effect=wires):
                    try:
                        for i, wire in enumerate(wires):
                            scope = dict(bg.SCOPE, attempt_id=f'A{i}', session_id=f'S{i}', line_id=f'L{i}')
                            r = self.rig(bg.Rig(self, scope=scope), https=True)
                            owners.append(r)
                            r.submit()
                            await self.until(wire.entered.is_set)
                            self.assertEqual(wire.posts, ['POST'])
                        for r in owners:
                            if cause == 'close':
                                r.session.close()
                            else:
                                r.now = 1000
                        await self.until(lambda: all(r.rows('outbound') for r in owners))
                        if cause == 'timeout':
                            self.assertTrue(all(r.rows('outbound')[0]['outcome'] == 'timeout' for r in owners))
                        try:
                            async with asyncio.timeout(.8):
                                while not all(w.closed.is_set() for w in wires):
                                    await asyncio.sleep(.005)
                        except TimeoutError:
                            pass  # Проверяем доступность пула до снятия барьеров стенда.
                        other = self.rig()
                        other.cloud.release.set()
                        other.submit()
                        await self.until(lambda: other.rows('outbound'))
                        self.assertEqual((other.rows('outbound')[0]['outcome'], len(other.cloud.calls),
                                          sum(w.closed.is_set() for w in wires)), ('eligible', 1, 4),
                                         other.rows('outbound')[0]['reason'])
                    finally:
                        for wire in wires:
                            wire.release.set()
                        await self.until(lambda: all(w.closed.is_set() for w in wires))

    async def test_late_remark(self):
        for kind, reply in (('valid', bg.RESULT), ('broken', '{"proposals":['),
                            ('offline', ConnectionError('offline')),
                            ('wrong_quote', dict(proposals=[dict(bg.PRICE, quote='12000')]))):
            with self.subTest(kind=kind):
                r = self.rig()
                r.cloud.result = deepcopy(reply)
                key = await self.sent(r)
                r.session.close()
                before = deepcopy((r.rows('post_call'), r.c.state, r.q.state))
                r.session.receive(key, deepcopy(reply))
                r.session.receive(key, deepcopy(reply))
                r.cloud.release.set()
                await self.until(r.cloud.done.is_set)
                await bg.settle()
                self.assertEqual((r.rows('post_call'), r.c.state, r.q.state), before)
                self.assertEqual(len(r.rows('remark')), int(kind == 'valid'))
                if kind == 'valid':
                    row, = r.rows('remark')
                    self.assertEqual((row['attempt_id'], row['request_id']), ('A18', key))
                    for token in ('offers', 'P2', 'price', '14800'):
                        self.assertIn(token, repr({k: v for k, v in row.items() if k != 'request_id'}))
