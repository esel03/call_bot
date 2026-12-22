"""30/05–10. Независимые метки БЗ, источники, реальные очереди Media и Speech."""
import asyncio
import unittest
from contextlib import closing
from copy import deepcopy

from agrobot import local_dialogue
from agrobot.knowledge import KnowledgeStore
from agrobot.interruption_target import PlaybackKey
from test_audio_pipeline import raw, settle
from test_local_dialogue import line, propose
from test_speech_integration import VOICE
from test_read_tools30 import Bench, DATA

WAIT = 'Секунду, уточню информацию'
C1 = 'K-7 июнь Колос 15000 руб/т'
C2 = 'K-7 июнь Поле 13500 руб/т'
INFO = 'Склад открыт до шестнадцати часов.'


def doc(text, fmt='markdown', key='price', commercial=True):
    return dict(id=key, format=fmt, content=text, commercial=commercial)


def seed(kb):
    kb.publish('manager', 'M1', 0, [doc('Раздел\n\n' + INFO, commercial=False), doc('K-7 99999', key='other')])
    kb.publish('campaign', 'C1', 0, [doc('описание\n' + C1, 'csv'), doc('K-7 88888', key='other')])
    kb.publish('campaign', 'C2', 0, [doc('{"rows":["' + C2 + '"]}', 'json')])


def hit(owner='C1', version=1, fragment=C1, locator='row:2'):
    return dict(owner_id=owner, scope='manager' if owner == 'M1' else 'campaign', version=version,
                document_id='price', locator=locator, fragment=fragment, commercial=owner != 'M1')


class Index(unittest.TestCase):
    def test_isolation(self):
        with closing(KnowledgeStore(':memory:')) as kb:
            seed(kb)

            def search(cid='C1', version=1, source='price', query='K-7', manager='M1', commercial=True):
                return kb.search(query, manager_id=manager, manager_version=1, campaign_id=cid,
                                 campaign_version=version, commercial=commercial, source_id=source)

            for fmt, content in (('csv', 'a,b\n1,2\n3'), ('json', '{"x":1,"x":2}'), ('markdown', ' \n ')):
                with self.subTest(fmt=fmt):
                    with self.assertRaises(ValueError):
                        kb.publish('campaign', 'C1', 1, [doc(content, fmt)])
                    self.assertEqual(search(), [hit()])
                    self.assertEqual(search(version=2), [])
            self.assertEqual(kb.publish('campaign', 'C1', 1, [doc('K-7 июль 16000')]), 2)
            self.assertEqual(search(version=2), [hit(version=2, fragment='K-7 июль 16000', locator='block:1')])
            self.assertEqual(search(), [hit()])
            self.assertEqual(search('C2'), [hit('C2', 1, C2, '$["rows"][0]')])
            self.assertEqual(search(query='Склад', commercial=False), [hit('M1', 1, INFO, 'block:2')])
            for opts in (dict(source=None), dict(source='missing'), dict(cid='C3'), dict(query='Поле'),
                         dict(query='Склад', commercial=False, manager='M2'), dict(commercial=False)):
                with self.subTest(opts=opts):
                    self.assertEqual(search(**opts), [])


async def until(check, timeout=1.6):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(.005)


async def frames(r, previous=0):
    await until(lambda: len(r.wire.sent) > previous)
    await r.clock.advance(20)
    await until(lambda: len(r.wire.sent) >= previous + 2)
    sent = r.wire.sent[previous:]
    return [data for _, data in sent]


class Conversation(Bench, unittest.IsolatedAsyncioTestCase):
    def lookup(self, r, query='K-7', commercial=True):
        return r.reads.lookup(deepcopy(r.final), topic_id='price', address=r.address,
                              query=query, commercial=commercial)

    async def test_parallel_sources(self):
        seed(self.kb)
        async with self.rig() as a, self.rig('B', 'C2') as b:
            self.kb.publish('campaign', 'C1', 1, [doc('K-7 июнь Поздний 11111')])
            first, second = await asyncio.gather(self.lookup(a), self.lookup(b))
            for r, out, expected, other in ((a, first, hit(), 'Поле'),
                                            (b, second, hit('C2', 1, C2, '$["rows"][0]'), 'Колос')):
                for key, value in expected.items():
                    self.assertEqual(out['reference'][key], value)
                self.assertEqual(await frames(r), [raw(31), raw(32)])
                text, = r.tts.calls
                self.assertIn(expected['fragment'].split()[2], text)
                self.assertIn(expected['fragment'].split()[3], text.replace(' ', ''))
                for marker in (WAIT, other, '99999', '88888', '11111'):
                    self.assertNotIn(marker, text)
                self.assertFalse(r.secrets)
        self.assertEqual(self.web.requests, [])

    async def test_search_only(self):
        seed(self.kb)
        for query, source, commercial, valid in (('Склад', 'price', False, True), ('Поле', 'price', True, False),
                                                 ('K-7', None, True, False), ('K-7', 'missing', True, False),
                                                 ('', 'price', True, False), ('K-7', 'price', False, False)):
            with self.subTest(query=query, source=source, commercial=commercial):
                async with self.rig(source=source) as r:
                    if not commercial:
                        r.final['text'] = 'До скольких открыт склад?'
                    out = await self.lookup(r, query, commercial)
                    if valid:
                        for k, v in hit('M1', 1, INFO, 'block:2').items():
                            self.assertEqual(out['reference'][k], v)
                        self.assertEqual(await frames(r), [raw(31), raw(32)])
                        self.assertIn(INFO, r.tts.calls[0])
                    else:
                        self.denied(out)
                        self.assertFalse(r.wire.sent or r.tts.calls)
                    self.assertNotIn(WAIT, r.tts.calls)
        self.assertFalse(self.web.requests)

    async def test_conflict(self):
        # Два уже известных источника в разном порядке перед выпуском ответа.
        for diff in ({}, {'price': 14000}, {'resource': 'K-8', 'price': 14000},
                     {'period': 'май', 'price': 14000}, {'unit': 'руб/кг', 'price': 14}):
            for reverse in (True, False):
                with self.subTest(diff=diff, reverse=reverse):
                    async with self.rig() as r:
                        values = DATA | diff
                        text = '{resource} {period} Колос {price} {unit}'.format(**values)
                        refs = [hit() | DATA, hit(fragment=text, locator='row:3') | values]
                        r.state['references'] = refs[::-1] if reverse else refs
                        self.web.ok()
                        out = await self.read(r)
                        if diff == {'price': 14000}:
                            self.denied(out)
                            self.assertFalse(r.tts.calls or r.wire.sent)
                        else:
                            self.checked(out)
                            self.assertEqual(await frames(r), [raw(31), raw(32)])
                            self.assertIn('15000', r.tts.calls[0].replace(' ', ''))

    async def test_pending_input(self):
        async with self.rig() as r:
            task, gate = await self.begin(r)
            r.model.ready = True
            await asyncio.wait_for(r.frame(VOICE, turn='t2'), .5)
            self.assertFalse(task.done())
            self.assertTrue(any(e.get('turn_id') == 't2' and e['kind'] == 'speech_started' for e in r.events), r.events)
            r.valid = False
            gate.set()
            self.denied(await task)
            self.assertFalse(r.tts.calls or r.wire.sent)


class Draft(unittest.IsolatedAsyncioTestCase):
    async def test_model_cannot_authorize(self):
        for change in (None, dict(tool_call_id='foreign'), dict(link='other'), dict(price=99999)):
            with self.subTest(change=change):
                async with line() as (r, _):
                    r.connect(local_dialogue)
                    r.final['text'] = 'Какая справочная цена K-7 за июнь?'
                    ref = dict(DATA, tool_call_id='verified', link='K-7:verified')
                    r.state.update(clarifications=[], references=[] if change is None else [ref])
                    r.llm.result = dict(kind='reference', text='Цена 15000 руб/т.', question_id=None,
                                        references=[ref | (change or {})])
                    out = await propose(r)
                    self.assertFalse(out.get('draft') or out.get('permit'))
                    self.assertFalse(r.tts.calls or r.wire.sent)


class Media(Bench, unittest.IsolatedAsyncioTestCase):
    async def test_automatic_deadline(self):
        async with self.rig(wall=True) as r:
            gate, ready = self.web.ok(hold=True, partial=True)
            loop = asyncio.get_running_loop()
            start = loop.time()
            task = asyncio.create_task(self.read(r, timeout_ms=1800))
            self.addAsyncCleanup(self.drain, task, gate)
            await asyncio.wait_for(ready.wait(), .5)
            await until(lambda: bool(r.wire.sent))
            self.assertGreater(loop.time() - start, 1)
            self.assertEqual(await frames(r), [raw(31), raw(32)])
            out = await asyncio.wait_for(task, 1.1)
            self.assertLess(loop.time() - start, 2.1)
            self.assertGreaterEqual(loop.time() - start, 1.79)
            self.denied(out)
            self.assertIn('timeout', (out['status'], out['reason']))
            gate.set()
            await asyncio.sleep(.03)
            self.assertEqual(r.tts.calls, [WAIT])
            self.assertEqual(len(r.wire.sent), 2)

    async def test_last_byte(self):
        for elapsed in (2990, 3000, 3010):
            with self.subTest(elapsed=elapsed):
                async with self.rig(str(elapsed)) as r:
                    r.on_secret = lambda: setattr(r.clock, 'now', 500)
                    task, gate = await self.begin(r, partial=True)
                    self.assertFalse(task.done())
                    r.clock.now = 500 + elapsed
                    gate.set()
                    out = await task
                    if elapsed < 3000:
                        self.checked(out)
                    else:
                        self.denied(out)
                        self.assertIn('timeout', (out['status'], out['reason']))
                        self.assertFalse(r.wire.sent or r.tts.calls)

    async def test_prompt_wire(self):
        for busy in ('free', 'release', 'response'):
            with self.subTest(busy=busy):
                async with self.rig(busy) as r:
                    r.state['can_speak'] = busy == 'free'
                    task, gate = await self.begin(r)
                    for now in (990, 1000, 1001, 1010):
                        await r.clock.advance(now - r.clock.now)
                        if now <= 1000 or busy != 'free':
                            self.assertFalse(r.wire.sent or r.tts.calls)
                    if busy == 'response':
                        gate.set()
                        await settle()
                        r.state['can_speak'] = True
                        await task
                        self.assertNotIn(WAIT, r.tts.calls)
                        continue
                    r.state['can_speak'] = True
                    self.assertEqual(await frames(r), [raw(31), raw(32)])
                    self.assertGreater(r.wire.sent[0][0], 1000)
                    self.assertEqual(r.tts.calls, [WAIT])
                    self.assertFalse(task.done())
                    await r.clock.advance(200)
                    gate.set()
                    self.assertEqual(await frames(r, 2), [raw(31), raw(32)])
                    self.checked(await task)
                    self.assertEqual(len(r.tts.calls), 2)
                    self.assertIn('15000', r.tts.calls[1].replace(' ', ''))
                    self.assertLess(r.wire.sent[1][0], r.wire.sent[2][0])
                    commits = [e for e in r.pipe.stats().trace if e.kind == 'commit']
                    self.assertEqual(len(commits), 2)
                    self.assertNotEqual(commits[0].response_id, commits[1].response_id)
                    self.assertEqual({e.session_id for e in commits}, {busy})

    async def test_stop(self):
        for when in ('before', 'synthesis', 'frame', 'after', 'tts_fault'):
            with self.subTest(when=when):
                async with self.rig(when) as r:
                    if when == 'synthesis':
                        r.tts.release.clear()
                    r.tts.fail = when == 'tts_fault'
                    task, gate = await self.begin(r)
                    await r.clock.advance(990 if when == 'before' else 1010)
                    if when in ('synthesis', 'tts_fault'):
                        await until(r.tts.entered.is_set)
                    elif when == 'frame':
                        await until(lambda: bool(r.wire.sent))
                        commit, = [e for e in r.pipe.stats().trace if e.kind == 'commit']
                        key = PlaybackKey(when, 't1', commit.response_id, commit.epoch)
                        self.assertTrue(r.pipe.interrupt(key, speech_started_ms=r.clock.now))
                        self.assertGreater(r.pipe.minimum_epoch, commit.epoch)
                    elif when == 'after':
                        await frames(r)
                    if when != 'frame':
                        r.state['active'] = False
                        await asyncio.wait_for(r.reads.close(), .5)
                        r.state['active'] = True
                    r.tts.release.set()
                    gate.set()
                    self.denied(await task)
                    await r.clock.advance(3100)
                    heard = {'frame': [raw(31)], 'after': [raw(31), raw(32)]}.get(when, [])
                    self.assertEqual([x[1] for x in r.wire.sent], heard)
                    if when == 'before':
                        self.assertEqual(r.tts.calls, [])
                    if when != 'frame':
                        self.denied(await self.read(r, 'late'))
                    self.assertFalse(r.calls)

    async def test_wait_owner(self):
        for machine, reverse in ((True, False), (False, False), (False, True)):
            with self.subTest(machine=machine, reverse=reverse):
                async with self.rig() as r:
                    start = await r.arm(machine)
                    await r.clock.advance(start + 7900 - r.clock.now)
                    first, one = await self.begin(r, 'first')
                    second, two = await self.begin(r, 'second')
                    if not machine:
                        await r.reads.cancel('second' if reverse else 'first')
                        await r.send('question_delivered', start + 7950)
                        self.assertFalse(any(e.get('timer') for e in r.events if e['kind'] == 'question_delivered'
                                             and e['at_ms'] == start + 7950))
                    for elapsed in (7990, 8000, 8010):
                        await r.send('tick', start + elapsed)
                        self.assertEqual(r.calls, [('lA', start + 8010)] if machine and elapsed > 8000 else [])
                    await r.reads.cancel('first')
                    await r.reads.cancel('second')
                    one.set()
                    two.set()
                    for out in await asyncio.gather(first, second):
                        self.denied(out)
                    self.assertFalse(r.wire.sent)
                    if machine:
                        self.assertTrue(any(e.get('reason') == 'hangup_machine' for e in r.events))
                        continue
                    await r.send('tick', 17000)
                    self.assertEqual(r.calls, [])
                    await r.send('question_delivered', 17100)
                    for now in (25090, 25100, 25110, 25120):
                        await r.send('tick', now)
                        self.assertEqual(r.calls, [] if now <= 25100 else [('lA', 25110)])
                    self.assertTrue(any(e.get('reason') == 'hangup_silence' for e in r.events))
