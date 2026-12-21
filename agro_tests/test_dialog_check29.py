"""29. Локальная граница: policy()/current() → снимки, publish(event) → выход владельца.
submit/receive/close синхронны; только клиент ждёт барьер в рабочем потоке.
"""
import asyncio
from copy import deepcopy
import json
from threading import Event, get_ident
import unittest

from agrobot import local_dialogue as local, question_state as qs
from agrobot.question_session import QuestionSession
from test_audio_pipeline import raw, settle
from test_dialog_check_policy29 import PAYLOAD, PRICE, RESULT, policy
from test_facts27 import Call, FUNNEL, SCOPE
from test_local_dialogue import BASE, answer, line, propose
from test_lot_integration28 import call, check, scalar
from test_question_integration import addressed
from test_question_session import apply


class Cloud:
    def __init__(self):
        self.calls = []
        self.entered, self.release, self.done = Event(), Event(), Event()
        self.result = deepcopy(RESULT)

    def send(self, purpose, payload):
        self.calls.append((purpose, deepcopy(payload), get_ident()))
        self.entered.set()
        try:
            if not self.release.wait(3):
                raise TimeoutError('stand barrier')
            if isinstance(self.result, Exception):
                raise self.result
            return deepcopy(self.result)
        finally:
            self.done.set()

    def request_check(self, payload):
        return self.send('dialog_check', payload)

    def request_clarify(self, payload):
        return self.send('dialog_clarify', payload)


class Rig:
    def __init__(self, case, c=None, scope=SCOPE):
        self.c = c or Call(case)
        self.c.state.update(scope)
        self.c.addr = {k: scope[k] for k in self.c.addr}
        if scope != SCOPE:
            self.c.session = QuestionSession(owner_id='O', **scope)
        self.q = self.c.session
        self.cloud, self.events, self.now = Cloud(), [], 0
        self.rights = policy()
        self.final = dict(self.c.addr, kind='final', text=PAYLOAD['fragment'], at_ms=42000,
                          turn_id='U4', revision=2, playback_epoch=7)
        self.addr = dict(table_key='offers', item_id='P2', field='price', lot='A')
        self.view = dict(scope, owner_id='O', active=True, can_speak=True, human_speaking=False,
                         robot_speaking=False, resolved=[], clarifications=[], address=self.addr,
                         schema=self.c.schema, funnel=FUNNEL, context=dict(stage='start', technical_status='answered'),
                         operations=[dict(id='op', status='unknown')], consent=None, plan_version=4)
        self.on_read = None

    def current(self):
        snapshot = deepcopy(dict(self.view, turn_id=self.final['turn_id'], revision=self.final['revision'],
                                 final_text=self.final['text'], card_version=self.c.state['version'],
                                 facts_state=self.c.state))
        if self.on_read:
            hook, self.on_read = self.on_read, None
            hook()
        return snapshot

    def publish(self, event):
        if 'facts_state' in event:
            self.c.state = deepcopy(event['facts_state'])
        if 'clarifications' in event:
            self.view['clarifications'] = deepcopy(event['clarifications'])
        self.events.append(deepcopy(event))

    def rows(self, kind):
        return [e for e in self.events if e['kind'] == kind]

    def submit(self, purpose='dialog_check'):
        return self.session.submit(deepcopy(self.final), purpose=purpose, address=self.addr.copy(),
                                   fragment=self.final['text'])['request_id']

    def start(self, cls, rights=None):
        self.session = cls(questions=self.q, client=self.cloud, policy=rights or (lambda: deepcopy(self.rights)),
                           current=self.current, publish=self.publish, clock_ms=lambda: self.now, timeout_ms=1000)
        return self

    def stop(self):
        self.cloud.release.set()
        self.session.close()


def finish(case, r, heard):
    def send(kind, key=None):
        return apply(qs, r.q, r.c.addr, kind, key, ('recap-audio', 8), facts=heard)
    if heard:
        effect, = send('finish')
        case.assertEqual((effect.kind, effect.fact_ids), ('recap', heard))
        for kind in ('commit', 'playback_started', 'playback_done', 'processed'):
            send(kind, effect.question_id)
        case.assertEqual(len([a for a in r.q.state.history if a.is_recap]), 1)
    case.assertEqual(send('finish'), (qs.Effect('finish'),))
    case.assertTrue(r.q.state.finished)


def barley(case):
    c = call(case, ('P1', 'P2'), rates=True)
    vat = next(f for f in c.schema['fields'][0]['fields'] if f['key'] == 'vat')
    vat['required_for_completion'] = True
    for item, value in (('P1', 12000), ('P2', 14000)):
        scalar(c, item, 'product', 'ячмень')
        c.confirmed(check(c, item, 'price', value, '₽/т', 'U1', 'U2', 4))
    c.confirmed(c.price(700, table_key='delivery_rates', turn='U3', yes='U3a', second=12))
    return c


class Controls(unittest.TestCase):
    def test_local_correction(self):
        c = barley(self)
        before = deepcopy(c.state)
        c.confirmed(c.price())
        self.assertEqual(c.state['version'], before['version'] + 1)
        self.assertEqual(c.state['facts']['offers/P2/price']['value'], 14500)

    def test_local_fixture(self):
        for heard in ((), ('offers/P2/price',)):
            with self.subTest(heard=heard):
                r = Rig(self, barley(self) if heard else None)
                finish(self, r, heard)
                self.assertFalse(r.c.result()['complete'])
                self.assertFalse(r.cloud.calls)


class Background(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            from agrobot.dialog_check import DialogCheckSession
        except ModuleNotFoundError as e:
            if e.name != 'agrobot.dialog_check':
                raise
            self.fail('Нет agrobot.dialog_check.DialogCheckSession')
        self.cls = DialogCheckSession

    def rig(self, r=None, rights=None):
        r = (r or Rig(self)).start(self.cls, rights)
        self.addCleanup(r.stop)
        return r

    async def until(self, condition):
        async with asyncio.timeout(2):
            while not condition():
                await asyncio.sleep(.001)

    async def sent(self, r, purpose='dialog_check'):
        key = r.submit(purpose)
        self.assertTrue(key)
        await self.until(r.cloud.entered.is_set)
        self.assertFalse(r.cloud.done.is_set())
        self.assertNotEqual(r.cloud.calls[-1][2], get_ident())
        return key

    async def complete(self, r):
        r.cloud.release.set()
        await self.until(lambda: r.rows('draft_checked'))
        event, = r.rows('draft_checked')
        self.assertEqual(event['attempt_id'], r.c.addr['attempt_id'])
        self.assertEqual(len(r.cloud.calls), 1)
        return event['reason']

    async def test_local_frame_before_check(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                async with line() as (a, pool):
                    r = self.rig(Rig(self, scope=SCOPE | a.addr))
                    r.c.state['version'] = 1
                    r.final.update(turn_id='t1', revision=3)
                    a.final = r.final.copy()
                    base = addressed(BASE, 'P2', 'offers')
                    a.state.update(question=base, clarifications=[], resolved=[], card_version=1,
                                   final_text=r.final['text'])
                    apply(qs, r.q, a.addr, 'enqueue', question=qs.Question(
                        base['question_id'], 'offers', 'P2', base['field'], 'local', 't1', 'base'))
                    a.llm.result = answer(base)
                    a.dialog = local.DialogueSession(a.pipe, pool, local.LocalLLM(a.llm), local.LocalTTS(a.tts),
                        **a.addr, current=lambda: deepcopy(a.state), clock_ms=lambda: a.clock.now,
                        timeout_ms=1500, questions=r.q, check_session=r.session)
                    for bad in (dict(kind='partial'), dict(text=' '), dict(revision=True), dict(line_id='other')):
                        self.assertNotIn('draft', await propose(a, **bad))
                    self.assertFalse(r.cloud.calls)
                    if failure:
                        r.cloud.result = ConnectionError('offline')
                    draft = (await propose(a))['draft']
                    await self.until(r.cloud.entered.is_set)
                    self.assertNotIn('draft', await propose(a))
                    if failure:
                        self.assertEqual(await self.complete(r), 'error')
                    permit = (await a.dialog.authorize(draft))['permit']
                    await a.dialog.play(permit)
                    await settle()
                    self.assertEqual(a.wire.attempts, [raw(31)])
                    self.assertEqual(r.cloud.done.is_set(), failure)
                    self.assertEqual([x[:2] for x in r.cloud.calls], [('dialog_check', PAYLOAD)])
                    a.dialog.closed()
                    r.cloud.release.set()
                    await self.until(lambda: r.rows('post_call'))
                    self.assertFalse(r.c.state['facts'])

    async def test_outbound_and_recovery(self):
        for mode in ('LOCAL_ONLY', 'CLOUD_FILTERED', 'revoked', 'fault'):
            with self.subTest(mode=mode):
                reads = []
                def rights():
                    reads.append(1)
                    if mode == 'fault':
                        raise ValueError(PAYLOAD['fragment'])
                    p = policy()
                    if mode == 'revoked':
                        p['permissions']['fields'] = len(reads) == 1
                    else:
                        p['mode'] = mode
                    return p
                r = self.rig(rights=rights)
                r.session.submit(r.final, purpose='dialog_check', address=r.addr, fragment=r.final['text'])
                await self.until(lambda: r.rows('outbound'))
                e, = r.rows('outbound')
                self.assertFalse(e['allowed'])
                self.assertTrue(e['filter_version'] and e['outcome'] and e['reason'])
                self.assertEqual(e['purpose'], 'dialog_check')
                self.assertNotIn('14800', repr(e))
                self.assertFalse(r.cloud.calls or r.q.state.queue)
                mode = 'CLOUD_SYNTHETIC'
                r.final.update(turn_id='U5')
                await self.sent(r, 'dialog_clarify')
                await self.complete(r)
                self.assertEqual(r.cloud.calls[0][0], 'dialog_clarify')
                success = r.rows('outbound')[-1]
                self.assertEqual((success['mode'], success['purpose'], success['allowed']),
                                 ('CLOUD_SYNTHETIC', 'dialog_clarify', True))
                self.assertNotIn('14800', repr(success))

    async def test_combined_disclosure(self):
        # Два пятизначных блока в разных целях восстанавливают длинное число.
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                r = self.rig()
                r.cloud.result = dict(proposals=[])
                r.cloud.release.set()
                purposes = ['dialog_check', 'dialog_clarify']
                if reverse:
                    purposes.reverse()
                for i, purpose in enumerate(purposes):
                    r.final.update(text=('Цена 14800 рублей.', 'Цена 12345 рублей.')[i], turn_id=f'T{i}')
                    r.session.submit(r.final.copy(), purpose=purpose, address=r.addr.copy(),
                                     fragment=r.final['text'])
                    await self.until(lambda: len(r.rows('outbound')) > i)
                self.assertEqual([x['allowed'] for x in r.rows('outbound')], [True, False])
                self.assertEqual(len(r.cloud.calls), 1)
                self.assertNotIn('12345', repr(r.rows('outbound')))

    async def test_deadline_and_atomic_response(self):
        for ms, result, expected in ((999, RESULT, 'eligible'), (1000, RESULT, 'timeout'),
                (1001, RESULT, 'timeout'), (100, ValueError('truncated JSON'), 'error'),
                (100, dict(proposals=[PRICE, dict(PRICE, quote='12000')]), 'invalid'),
                (100, RESULT | {'tool_calls': ['dial']}, 'invalid')):
            with self.subTest(ms=ms, expected=expected, result=result):
                r = self.rig()
                before = deepcopy(r.c.state)
                key = await self.sent(r)
                r.now, r.cloud.result = ms, result
                self.assertEqual(await self.complete(r), expected)
                if expected == 'eligible':
                    self.assertEqual(r.c.state['version'], 1)
                    candidate, = r.c.state['events'].values()
                    self.assertEqual((candidate['kind'], candidate['value'], candidate['unit']),
                                     ('candidate', 14800, None))
                    self.assertIn('14800', candidate['source']['quote'])
                    self.assertEqual(r.c.state['card'], before['card'])
                else:
                    self.assertEqual(r.c.state, before)
                    self.assertFalse(r.q.state.queue)
                saved = deepcopy((r.c.state, r.q.state))
                r.session.receive(key, deepcopy(RESULT))
                self.assertEqual((r.c.state, r.q.state), saved)
                self.assertFalse(r.rows('dial') or r.rows('post_call'))

    async def test_unit_priority_and_commit(self):
        for resolved in (False, True):
            with self.subTest(resolved=resolved):
                r = self.rig()
                apply(qs, r.q, r.c.addr, 'enqueue', question=qs.Question(
                    'base', 'offers', 'P2', 'vat', 'local', 'U4', 'base'))
                r.view['human_speaking'] = True
                key = await self.sent(r)
                self.assertEqual(await self.complete(r), 'eligible')
                r.session.receive(key, deepcopy(RESULT))
                self.assertIsNone(r.q.state.active)
                self.assertEqual(len(r.q.state.queue), 2)
                row, = r.view['clarifications']
                self.assertEqual(row['text'], RESULT['question']['text'])
                self.assertFalse(r.q.state.history or r.c.state['facts'])
                r.view['human_speaking'] = False
                selected = r.q.select(set()).active
                self.assertEqual(row['question_id'], selected.question_id)
                q = r.q.state.questions[selected.question_id]
                self.assertEqual((q.kind, q.address), ('clarification', ('offers', 'P2', 'unit')))
                self.assertEqual((row['source'], row['table_key'], row['item_id'], row['field']),
                                 (q.source, *q.address))
                audio = []
                self.assertEqual(r.q.commit_audio(selected, ('r', 8), {q.address} if resolved else set(),
                                 lambda: audio.append('start') or True, text=row['text']), not resolved)
                self.assertEqual(audio, [] if resolved else ['start'])
                if resolved:
                    self.assertNotIn(q.question_id, r.q.state.queue)
                    self.assertEqual(r.q.select({q.address}).active.question_id, 'base')

    async def test_correction_race(self):
        for variant in ('conflict', 'before', 'between', 'wrong_quote'):
            with self.subTest(variant=variant):
                c = barley(self)
                r = self.rig(Rig(self, c))
                r.final.update(text='Цена 14500 рублей.')
                r.cloud.result = dict(proposals=[dict(PRICE, value=14500,
                    quote='12000' if variant == 'wrong_quote' else '14500')])
                original = deepcopy(c.state)
                key = await self.sent(r)
                def correct():
                    c.confirmed(c.price())
                if variant == 'before':
                    correct()
                if variant == 'between':
                    r.on_read = correct
                expected = {'wrong_quote': 'invalid', 'conflict': 'conflict'}.get(variant, 'stale')
                self.assertEqual(await self.complete(r), expected)
                if variant == 'conflict':
                    self.assertTrue(r.rows('draft_checked')[0]['review'])
                for path in ('offers/P1/price', 'delivery_rates/P2/price'):
                    self.assertEqual(c.state['facts'][path], original['facts'][path])
                if expected == 'stale':
                    self.assertEqual(c.state['version'], original['version'] + 1)
                    self.assertEqual(c.state['facts']['offers/P2/price']['value'], 14500)
                else:
                    self.assertEqual(c.state, original)
                saved = deepcopy(c.state)
                r.session.receive(key, r.cloud.result)
                self.assertEqual(c.state, saved)

    async def test_close_isolation_and_post_call(self):
        for late_first in (True, False):
            with self.subTest(late_first=late_first):
                a = self.rig(Rig(self, barley(self) if late_first else None))
                b = self.rig(Rig(self, scope=dict(SCOPE, campaign_id='C2', contact_id='K2',
                                                  attempt_id='B', session_id='SB', line_id='LB')))
                ka, kb = await self.sent(a), await self.sent(b)
                self.assertNotEqual(ka, kb)
                finish(self, a, ('offers/P2/price',) if late_first else ())
                before = deepcopy((a.c.state, a.view, a.q.state))
                a.session.close()
                a.session.close()
                post, = a.rows('post_call')
                self.assertEqual(post['result'], a.c.result())
                self.assertFalse(post['result']['complete'])
                self.assertIsNone(post['consent'])
                self.assertEqual(post['operations'], a.view['operations'])
                frozen = json.dumps(post, sort_keys=True, allow_nan=False)
                for r in ((a, b) if late_first else (b, a)):
                    r.cloud.release.set()
                    await self.until(lambda: r.rows('remark' if r is a else 'draft_checked'))
                a.session.receive(ka, deepcopy(RESULT))
                remark, = a.rows('remark')
                self.assertEqual((remark['attempt_id'], remark['request_id']), ('A18', ka))
                self.assertEqual(json.dumps(a.rows('post_call')[0], sort_keys=True), frozen)
                self.assertEqual((a.c.state, a.view, a.q.state), before)
                self.assertFalse(a.rows('dial') or b.rows('dial') or b.rows('remark'))
                self.assertEqual(b.c.state['version'], 1)
                event, = b.c.state['events'].values()
                self.assertEqual((event['attempt_id'], event['campaign_id']), ('B', 'C2'))
                self.assertEqual(len(b.q.state.queue), 1)
                self.assertNotIn('A18', repr(b.events))
                restored = Rig(self, scope=dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19'))
                restored.q = restored.c.session = QuestionSession(owner_id='O', previous=a.q.snapshot(),
                    **{k: restored.c.state[k] for k in SCOPE})
                self.rig(restored)
                prior = deepcopy((restored.c.state, restored.q.state))
                restored.session.receive(ka, deepcopy(RESULT))
                self.assertEqual((restored.c.state, restored.q.state), prior)
                self.assertFalse(restored.rows('remark') or restored.cloud.calls)
