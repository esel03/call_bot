"""24а–ж. Local protocol doubles, real speech events, knowledge search and Media."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import tempfile
import threading
import unittest
from pathlib import Path

from agrobot import speech
from agrobot.audio_pipeline import InferencePool
from agrobot.knowledge import KnowledgeStore
from test_audio_pipeline import blocked, pcm, raw, settle
from test_speech_integration import Rig, VOICE, QUIET, revision


BASE = dict(question_id='q-place', field='place', text='Где находится склад?')
UNIT = dict(question_id='q-unit', field='unit', text='14 800 за тонну или за партию?')
KNOWN = [dict(question_id='q-crop', field='crop', text='Какая культура?'),
         dict(question_id='q-price', field='price', text='Какая цена?')]
CONTEXT = 'Закупаем зерно в Самарской области.'
TEXT = 'Ячмень, цена 14 800'
FACT = 'По справочнику склад принимает зерно до шестнадцати часов.'


def answer(q):
    return dict(kind='question', question_id=q['question_id'], text=q['text'], references=[])


def lookup():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
        store = KnowledgeStore(str(Path(tmp) / 'kb.db'))
        try:
            for scope, owner, text in [('manager', 'M', 'Памятка'), ('campaign', 'C', FACT)]:
                store.publish(scope, owner, 0, [dict(id='hours', format='markdown',
                                                     content=text, commercial=False)])
            hit, = store.search('склад', manager_id='M', manager_version=1,
                                campaign_id='C', campaign_version=1)
            return hit
        finally:
            store.close()


class Backend:
    def __init__(self, model, mode='streaming'):
        self.model, self.version, self.mode = model, model + '-v3', mode
        self.free_synthesis = True
        self.calls, self.threads = [], []
        self.entered, self.release, self.stopped = (threading.Event() for _ in range(3))
        self.release.set()
        self.result = answer(UNIT)
        self.frames = [pcm(31), pcm(32)]
        self.fail = False

    def capabilities(self):
        return dict(model=self.model, version=self.version, available=True, reason=None,
                    mode=self.mode, free_synthesis=self.free_synthesis)

    def run(self, value, cancel_event):
        self.calls.append(deepcopy(value))
        self.threads.append(threading.get_ident())
        self.signal = cancel_event
        self.entered.set()
        try:
            for _ in range(600):
                if self.release.is_set() or cancel_event.wait(.005):
                    break
            else:
                raise TimeoutError('stand barrier not released')
            if self.fail:
                raise RuntimeError('synthetic inference fault')
        finally:
            self.stopped.set()

    def generate(self, request, cancel_event):
        self.run(request, cancel_event)
        return deepcopy(self.result)  # deliberately late even after cancellation

    def synthesize(self, text, cancel_event):
        self.run(text, cancel_event)
        yield from self.frames


class Streaming(Backend):
    def synthesize(self, text, cancel_event):
        self.run(text, cancel_event)
        yield pcm(31)
        self.release.clear()
        self.waiting.set()
        if not self.release.wait(2):
            raise TimeoutError('no first frame before end')
        yield pcm(32)


@asynccontextmanager
async def line(name='A', mode='streaming', missing=None, timeout=1500):
    pool = InferencePool(2, 2)
    r = Rig(speech, pool, name, None, 8000, False, {})
    r.pool = pool
    r.llm, r.tts = Backend('dialog'), Backend('voice', mode)
    try:
        await r.pipe.start()
        r.final = dict(r.addr, kind='final', turn_id='t1', revision=3, text=TEXT,
                       playback_epoch=7, at_ms=0)
        r.state = dict(r.addr, turn_id='t1', revision=3, playback_epoch=7, active=True,
                       can_speak=True, card_version=4, question=deepcopy(BASE),
                       clarifications=deepcopy(KNOWN + [UNIT]), resolved=['crop', 'price'],
                       references=[])

        def connect(api):
            r.language = api.LocalLLM(None if missing == 'llm' else r.llm)
            r.voice = api.LocalTTS(None if missing == 'tts' else r.tts)
            r.dialog = api.DialogueSession(r.pipe, pool, r.language, r.voice, **r.addr,
                                           current=lambda: deepcopy(r.state),
                                           clock_ms=lambda: r.clock.now, timeout_ms=timeout)
        r.connect = connect
        yield r, pool
    finally:
        r.wire.send.set()
        r.llm.release.set()
        r.tts.release.set()
        await r.pipe.close()
        await pool.close()


async def spoken(r):
    r.model.ready = True
    r.model.tail = [revision(text=TEXT)]
    await r.frame(VOICE)
    for _ in range(20):
        await r.frame(QUIET)
    final, = [e for e in r.events if e['kind'] == 'final']
    return final


async def propose(r, **changes):
    args = {k: deepcopy(r.state[k]) for k in ('question', 'clarifications', 'resolved', 'references')}
    return await r.dialog.propose(deepcopy(r.final) | changes, context=CONTEXT, **args)


class Stand(unittest.IsolatedAsyncioTestCase):
    async def test_protocol_control(self):
        self.assertEqual(lookup()['fragment'], FACT)
        async with line() as (r, pool):
            self.assertEqual(await spoken(r), r.final | {'at_ms': r.clock.now})
            with_cancel = threading.Event()
            async with blocked(pool):
                result = await pool.run(r.llm.generate, {}, with_cancel)
                frames = await pool.run(list, r.tts.synthesize(result['text'], with_cancel))
            self.assertTrue(r.pipe.commit('t1', 'control', 7, mode='streaming'))
            for n, frame in enumerate(frames):
                self.assertTrue(r.pipe.enqueue('control', 7, n, frame))
            self.assertTrue(r.pipe.end('control', 7, 1))
            await settle()
            await r.clock.advance(20)
            self.assertEqual(r.wire.attempts, [raw(31), raw(32)])


class Dialogue(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import agrobot.local_dialogue as api
        self.api = api

    @asynccontextmanager
    async def rig(self, *args, **kwargs):
        async with line(*args, **kwargs) as (r, pool):
            r.connect(self.api)
            async with asyncio.timeout(4):
                yield r

    def result(self, value, key=None):
        self.assertTrue(value['status'], value)
        self.assertIn('reason', value)
        if key:
            self.assertTrue(value.get(key), value)
            return value[key]
        self.assertTrue(value['reason'], value)
        self.assertFalse(value.get('permit') or value.get('draft'), value)
        return value['reason']

    async def permit(self, r):
        draft = self.result(await propose(r), 'draft')
        self.assertEqual(draft['text'], r.llm.result['text'])
        return self.result(await r.dialog.authorize(draft), 'permit')

    def quiet(self, r):
        self.assertEqual((r.wire.attempts, r.calls, r.tts.calls), ([], [], []))
        self.assertIsNone(r.pipe.stats().synthesis)

    def no_done(self, r):
        for item in r.dialog.trace:
            self.assertNotIn(item['kind'], ('playback_done', 'question_asked', 'action', 'fact_written'))
        self.assertFalse(any(t.kind == 'playback_done' for t in r.pipe.stats().trace))

    async def output(self, r, permit):
        result = await r.dialog.play(permit)
        self.assertEqual(self.result(result, 'response_id'), permit['response_id'])
        await settle()
        await r.clock.advance(20)
        self.assertEqual(r.wire.attempts[-2:], [raw(31), raw(32)])
        self.assertEqual(r.tts.calls[-1], r.llm.result['text'])
        self.no_done(r)

    async def recover(self, r):
        r.state.update(turn_id='t2', playback_epoch=9)
        r.final.update(turn_id='t2', playback_epoch=9)
        await self.output(r, await self.permit(r))

    async def test_final_once(self):
        async with self.rig() as r:
            r.final = await spoken(r)
            r.llm.release.clear()
            async with blocked(r.pool) as background:
                first = asyncio.create_task(propose(r))
                self.assertTrue(await asyncio.to_thread(r.llm.entered.wait, 1))
                duplicate = self.result(await propose(r))
                for change in (dict(text='Цена другая'), dict(revision=4)):
                    with self.subTest(change=change):
                        conflict = await propose(r, **change)
                        self.assertNotEqual(self.result(conflict), duplicate)
                        self.assertIn('review', (conflict['status'], conflict['reason']))
                r.llm.release.set()
                draft = self.result(await first, 'draft')
                self.assertFalse(background[0].done())
            request, = r.llm.calls
            self.assertEqual((request['final'], request['context'], request['question'],
                              request['clarifications']), (r.final, CONTEXT, BASE, [UNIT]))
            self.quiet(r)
            await self.output(r, self.result(await r.dialog.authorize(draft), 'permit'))
            self.result(await propose(r))
            self.assertEqual(len(r.llm.calls), 1)

    async def test_final_scope(self):
        for key, wrong in dict(kind='partial', attempt_id='B', session_id='B', line_id='B',
                               turn_id='t0', revision=2, playback_epoch=6).items():
            with self.subTest(key=key):
                async with self.rig() as r:
                    self.result(await propose(r, **{key: wrong}))
                    self.assertFalse(r.llm.calls)
                    self.quiet(r)
                    await self.output(r, await self.permit(r))

    async def test_priority(self):
        for known, suggestion in [(False, UNIT), (False, BASE), (True, UNIT), (True, BASE),
                                  (True, KNOWN[0])]:
            with self.subTest(known=known, suggestion=suggestion):
                async with self.rig() as r:
                    if known:
                        r.state['resolved'].append('unit')
                        r.final['text'] += ' за тонну'
                    r.llm.result = answer(suggestion)
                    expected = BASE if known else UNIT
                    if suggestion == expected:
                        await self.output(r, await self.permit(r))
                    else:
                        await self.reject(r)
                    self.assertEqual(r.llm.calls[0]['clarifications'], [] if known else [UNIT])

    async def reject(self, r):
        reply = await propose(r)
        if reply.get('draft'):
            reply = await r.dialog.authorize(reply['draft'])
        self.result(reply)
        self.quiet(r)
        self.no_done(r)

    async def test_meaning(self):
        for change in [dict(text='Вы подтвердили цену за тонну.'), dict(text=BASE['text']),
                       dict(text='Tell me your price.'), dict(action='purchase'),
                       dict(kind='command'), dict(question_id='foreign')]:
            with self.subTest(change=change):
                async with self.rig() as r:
                    r.llm.result.update(change)
                    await self.reject(r)

    async def test_reference(self):
        hit = lookup()
        for case in ('valid', 'empty', 'expired', 'conflict', 'foreign', 'forged', 'supplier', 'revoked'):
            with self.subTest(case=case):
                async with self.rig() as r:
                    r.final['text'] = 'Мне неудобно утром. До скольких склад принимает зерно?'
                    r.state.update(clarifications=[], references=[hit.copy()])
                    r.llm.result = dict(kind='reference', question_id=None, text=FACT,
                                        references=[hit.copy()])
                    if case == 'empty':
                        r.state['references'] = []
                    elif case == 'expired':
                        r.state['references'][0]['expired'] = True
                    elif case == 'conflict':
                        r.state['references'].append(dict(hit, document_id='other',
                                                          fragment=FACT.replace('шестнадцати', 'десяти')))
                    elif case == 'foreign':
                        r.llm.result['references'][0]['owner_id'] = 'other'
                    elif case == 'forged':
                        r.llm.result['text'] = FACT.replace('шестнадцати', 'двадцати')
                        r.llm.result['references'][0]['fragment'] = r.llm.result['text']
                    elif case == 'supplier':
                        r.llm.result['text'] = 'Поставщик подтвердил цену 14 800 за тонну.'
                    if case == 'valid':
                        await self.output(r, await self.permit(r))
                        self.assertEqual(r.llm.calls[0]['references'], [hit])
                        self.assertIn(hit['locator'], [ref['locator'] for e in r.dialog.trace
                                                       for ref in e.get('references', [])])
                    elif case == 'revoked':
                        permit = await self.permit(r)
                        r.state['references'] = []
                        self.result(await r.dialog.play(permit))
                        self.quiet(r)
                    else:
                        await self.reject(r)

    async def test_owner(self):
        for stage in ('draft', 'permit'):
            for key in ('text', 'response_id', 'session_id', 'attempt_id', 'line_id'):
                with self.subTest(stage=stage, key=key):
                    async with self.rig() as r:
                        obj = self.result(await propose(r), 'draft')
                        fn = r.dialog.authorize
                        if stage == 'permit':
                            obj = self.result(await fn(obj), 'permit')
                            fn = r.dialog.play
                        obj[key] = 'подмена'
                        self.result(await fn(obj))
                        self.quiet(r)

    async def test_once_only(self):
        async with self.rig() as a, self.rig('B') as b:
            draft = self.result(await propose(a), 'draft')
            self.result(await a.dialog.play(draft))
            self.quiet(a)
            permit = self.result(await a.dialog.authorize(draft), 'permit')
            self.result(await a.dialog.authorize(draft))
            self.result(await b.dialog.play(permit))
            self.quiet(b)
            results = await asyncio.gather(a.dialog.play(permit), a.dialog.play(permit))
            self.assertEqual(sum(bool(x.get('response_id') and not x.get('reason')) for x in results), 1)
            await settle()
            await a.clock.advance(20)
            self.assertEqual(a.wire.attempts, [raw(31), raw(32)])
            self.assertEqual(a.tts.calls, [UNIT['text']])
            self.assertEqual(sum(t.kind == 'commit' for t in a.pipe.stats().trace), 1)
            await self.output(b, await self.permit(b))

    async def test_revalidate(self):
        for key, wrong in dict(active=False, can_speak=False, turn_id='old', revision=4,
                               playback_epoch=8, card_version=5, attempt_id='x', session_id='x',
                               line_id='x', resolved=['crop', 'price', 'unit']).items():
            for stage in ('before_commit', 'queued'):
                with self.subTest(key=key, stage=stage):
                    async with self.rig() as r:
                        permit = await self.permit(r)
                        if stage == 'queued':
                            await r.dialog.play(permit)
                            await settle()
                            self.assertEqual(r.wire.attempts, [raw(31)])
                            await r.clock.advance(19)
                        old, r.state[key] = r.state[key], wrong
                        if stage == 'before_commit':
                            self.result(await r.dialog.play(permit))
                            self.quiet(r)
                        else:
                            await r.clock.advance(1)
                            await r.clock.advance(20)
                            self.assertEqual(r.wire.attempts, [raw(31)])
                        self.no_done(r)
                        r.state[key] = old
                        self.result(await r.dialog.play(permit))
                        await self.recover(r)

    async def test_dynamic(self):
        for mode, price in [('streaming', '17 352'), ('whole_phrase', '18 149')]:
            with self.subTest(mode=mode):
                async with self.rig(mode=mode) as r:
                    for adapter, backend in [(r.language, r.llm), (r.voice, r.tts)]:
                        cap = adapter.capabilities()
                        self.assertIn('reason', cap)
                        self.assertEqual((cap['available'], cap['model'], cap['version']),
                                         (True, backend.model, backend.version))
                    self.assertEqual((cap['mode'], cap['free_synthesis']), (mode, True))
                    r.final['text'] = TEXT.replace('14 800', price)
                    q = r.state['clarifications'][-1]
                    q['text'] = UNIT['text'].replace('14 800', price)
                    r.llm.result = answer(q)
                    permit = await self.permit(r)
                    r.wire.send.clear()
                    task = asyncio.create_task(r.dialog.play(permit))
                    while not r.wire.attempts:
                        await asyncio.sleep(.001)
                    self.assertIsNone(r.pipe.stats().synthesis.first_sent_ms)
                    await r.clock.advance(11)
                    r.wire.send.set()
                    await task
                    await settle()
                    await r.clock.advance(20)
                    s = r.pipe.stats().synthesis
                    self.assertEqual((s.mode, s.turn_id, s.response_id, s.epoch, s.first_ready_ms,
                                      s.first_sent_ms), (mode, 't1', permit['response_id'], 7, 0, 11))
                    self.assertEqual(r.wire.sent, [(11, raw(31)), (31, raw(32))])
                    self.assertEqual(r.tts.calls, [q['text']])
                    for backend in (r.llm, r.tts):
                        self.assertNotIn(threading.get_ident(), backend.threads)
                        self.assertIn(backend.version, str(r.dialog.trace))
                    self.no_done(r)

    async def test_stream_before_end(self):
        async with line() as (r, pool):
            r.tts = Streaming('voice')
            r.tts.waiting = threading.Event()
            r.connect(self.api)
            permit = await self.permit(r)
            async with asyncio.TaskGroup() as group:
                group.create_task(r.dialog.play(permit))
                try:
                    self.assertTrue(await asyncio.to_thread(r.tts.waiting.wait, 1))
                    async with asyncio.timeout(1):
                        while not r.wire.sent:
                            await asyncio.sleep(.001)
                    self.assertEqual(r.wire.sent, [(0, raw(31))])
                    self.assertIsNone(r.pipe.stats().synthesis.finished_ms)
                finally:
                    r.tts.release.set()
            await r.clock.advance(20)
            self.assertEqual(r.wire.sent, [(0, raw(31)), (20, raw(32))])

    async def test_recording_is_not_free_synthesis(self):
        async with line() as (r, pool):
            r.tts.free_synthesis = False
            r.connect(self.api)
            self.assertFalse(r.voice.capabilities()['free_synthesis'])
            reply = await propose(r)
            if reply.get('draft'):
                reply = await r.dialog.authorize(reply['draft'])
            if reply.get('permit'):
                reply = await r.dialog.play(reply['permit'])
            self.result(reply)
            self.quiet(r)

    async def test_faults(self):
        for name in ('llm', 'tts'):
            reasons = {}
            for fault in ('missing', 'error', 'timeout'):
                with self.subTest(name=name, fault=fault):
                    async with self.rig(missing=name if fault == 'missing' else None, timeout=100) as r:
                        backend = getattr(r, name)
                        if fault == 'missing':
                            cap = (r.language if name == 'llm' else r.voice).capabilities()
                            self.assertFalse(cap['available'])
                            self.assertTrue(cap['reason'])
                        elif fault == 'error':
                            backend.fail = True
                        else:
                            backend.release.clear()
                        res = await propose(r)
                        if res.get('draft'):
                            res = await r.dialog.authorize(res['draft'])
                        if res.get('permit'):
                            res = await r.dialog.play(res['permit'])
                        reasons[fault] = self.result(res)
                        await settle()
                        self.assertFalse(r.wire.attempts)
                        self.no_done(r)
                        if fault == 'missing':
                            self.assertFalse(backend.calls)
                        else:
                            self.assertEqual(len(backend.calls), 1)
                            if fault == 'timeout':
                                self.assertTrue(backend.signal.is_set())
                            backend.fail = False
                            backend.release.set()
                            await self.recover(r)
            if len(reasons) == 3:
                self.assertEqual(len(set(reasons.values())), 3, reasons)

    async def test_stop(self):
        for stage in ('llm', 'tts', 'queued'):
            with self.subTest(stage=stage):
                async with self.rig() as r:
                    if stage == 'queued':
                        permit = await self.permit(r)
                        rid = permit['response_id']
                        await r.dialog.play(permit)
                        await settle()
                        self.assertEqual(r.wire.attempts, [raw(31)])
                    else:
                        backend = getattr(r, stage)
                        backend.release.clear()
                        if stage == 'tts':
                            permit = await self.permit(r)
                            task = asyncio.create_task(r.dialog.play(permit))
                        else:
                            task = asyncio.create_task(propose(r))
                        self.assertTrue(await asyncio.to_thread(backend.entered.wait, 1))
                        rid = next(e['response_id'] for e in r.dialog.trace if e.get('response_id'))
                    self.assertFalse(await r.dialog.cancel(rid, 6))
                    self.assertFalse(await r.dialog.cancel('foreign', 7))
                    if stage != 'queued':
                        self.assertFalse(backend.signal.is_set())
                    self.assertTrue(await r.dialog.cancel(rid, 7))
                    if stage != 'queued':
                        self.assertTrue(await asyncio.to_thread(backend.stopped.wait, 1))
                        self.assertTrue(backend.signal.is_set())
                        self.result(await task)
                        backend.release.set()
                    await r.clock.advance(40)
                    self.assertEqual(r.wire.attempts, [raw(31)] if stage == 'queued' else [])
                    self.assertFalse(await r.dialog.cancel(rid, 7))
                    self.result(await propose(r))
                    self.assertEqual(len(r.llm.calls), 1)
                    self.assertTrue(any('cancel' in e['kind'] and e.get('response_id') == rid
                                        for e in r.dialog.trace))
                    await self.recover(r)
