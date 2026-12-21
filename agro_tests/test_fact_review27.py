"""27.1–7: свидетельства, реальные локальные доставки и границы попытки."""
import unittest
from copy import deepcopy

import test_question_corrections26 as voice
from agrobot.question_session import QuestionSession
from test_facts27 import Call, SCOPE, speech
from test_fact_integration27 import VAT
from test_funnel import slot


def planned(c, field):
    row, = [q for q in c.result()['questions'] if q['status'] == 'planned' and q['field'] == field]
    return row


def deliver(c, q, text, end='playback_done'):
    try:
        return c.play(q['field'], text, q['item_id'], q['table_key'], q['kind'], end,
                      qid=q['question_id'], turn=f'T{c.n}')
    except ValueError as exc:
        c.case.fail(f"Недоставим вопрос {q['question_id']}: {exc}")


def failure(c, turn, second):
    link = c.play('vat', 'P2: уточните НДС?', turn=turn)
    return c.event('vat', None, None, speech(f'U{second}', 'Не знаю', second),
                   'unknown', reason='unknown_answer', **link)


class FactReview(unittest.IsolatedAsyncioTestCase):
    connected = voice.Corrections26.connected
    enqueue = voice.Corrections26.enqueue
    permit = voice.Corrections26.permit
    play = voice.Corrections26.play
    playing = voice.Corrections26.playing

    def test_assent_reuse(self):
        for field, value, unit, phrase in [('vat', 'без НДС', None, 'без НДС'),
                                           ('volume', 8, 'т', '8 т')]:
            for reuse in (False, True):
                with self.subTest(field=field, reuse=reuse):
                    c = Call(self)
                    price = c.confirmed(c.price())
                    link = c.play(field, f'P2: {phrase}, верно?', turn='U3')
                    answer = price['source']['answer'] if reuse else speech('U6', 'Да', 51)
                    event = c.event(field, value, unit, speech('U3', phrase, 38), answer=answer, **link)
                    if reuse:
                        c.reject(event)
                    else:
                        c.confirmed(event)

    def test_stale_delivery(self):
        for end in ('playback_done', 'playback_aborted', 'delivery_unknown'):
            with self.subTest(end=end):
                c = Call(self)
                old = c.price(12500, end=end)
                c.submit(c.event('price', 13000, '₽/т', speech('U7', 'P2: 13000 ₽/т', 50, 2),
                                 'candidate'))
                c.reject(dict(old, event_id='late', base_version=c.state['version']))
                c.confirmed(c.price(13000, turn='U7', yes='U8', second=50))

    async def test_dialogue_readback(self):
        cases = [('price', 'P2: 12500 ₽/т, верно?', 'нет, 13000 ₽/т', 'P2: 13000 ₽/т, верно?', 13000, '₽/т'),
                 ('amount', voice.history.OLD, 'нет, две', voice.TWO, 2, 'т'),
                 ('volume', 'P2: 20 т, верно?', 'нет, 2 т', 'P2: 2 т, верно?', 2, 'т'),
                 ('vat', 'P2: с НДС, верно?', 'нет, без НДС', 'P2: без НДС, верно?', 'без НДС', None)]
        for field, text, change, fresh, value, unit in cases:
            for stale in (False, True):
                with self.subTest(field=field, stale=stale):
                    old = voice.addressed(dict(question_id='old', field=field, text=text), 'P2', 'offers')
                    async with self.connected(old) as r:
                        voice.player(r)
                        pair = await self.playing(r, old)
                        self.assertTrue(await r.dialog.cancel(*pair))
                        await r.clock.advance(100)
                        voice.apply(self.q, r.questions, r.addr, 'reevaluate', 'old', pair)
                        voice.history.correction(r, change)
                        src = {k: r.final[k] for k in ('turn_id', 'revision', 'text')}
                        check = dict(old, question_id='check', source=src, text=text if stale else fresh)
                        self.enqueue(r, check, 'clarification')
                        r.state['clarifications'].append(check)
                        r.llm.result = voice.answer(check)
                        if stale:
                            result = await voice.propose(r)
                            if 'draft' in result:
                                auth = await r.dialog.authorize(result['draft'])
                                if 'permit' in auth:
                                    await r.dialog.play(auth['permit'])
                                    await voice.settle()
                            self.assertEqual(r.tts.calls, [text])
                            continue
                        pair = await voice.Corrections26.replace(self, r, 'old', 'check')
                        for action in ('playback_started', 'playback_done', 'processed'):
                            voice.apply(self.q, r.questions, r.addr, action, 'check', pair)
                        self.assertEqual(r.questions.state.history[-1].status, 'processed')
                        c = Call(self)
                        if field == 'amount':
                            c.schema['fields'][0]['fields'].append(dict(key=field, type='number'))
                        c.session = r.questions
                        scope = dict(voice.CONTACT, **r.addr)
                        c.state.update(scope, version=r.state['card_version'])
                        event = c.event(field, value, unit, speech(src['turn_id'], change, 10, src['revision']),
                                        question_id='check', response_id=pair[0], generation=pair[1],
                                        answer=speech('yes', 'Да', 15))
                        event.update(scope)
                        try:
                            c.confirmed(event)
                        except ValueError as exc:
                            self.fail(f'Доставленная сверка {fresh} отклонена: {exc}')

    def test_failure_evidence(self):
        for mode in ('fresh', 'repeat', 'question_turn'):
            with self.subTest(mode=mode):
                c = Call(self)
                first = failure(c, 'T1', 10)
                c.submit(first)
                second = failure(c, 'T2', 20)
                if mode == 'repeat':
                    second['source'] = first['source']
                elif mode == 'question_turn':
                    second['source']['turn_id'] = 'T2'
                before = deepcopy(c.state)
                try:
                    c.submit(second)
                except ValueError:
                    self.assertNotEqual(mode, 'fresh')
                out = c.result(slot=slot())
                actual = out['facts'][VAT]['clarifications'], out['reason'], out['plan']
                if mode == 'fresh':
                    self.assertEqual(actual, (2, 'mandatory_review', None))
                else:
                    self.assertEqual(actual, (1, 'agreed_slot', dict(next_action='callback_evening',
                                                                    callback_at=slot()['callback_at'])))
                    self.assertEqual(c.state, before)

    def test_retry_after_break(self):
        for end in ('playback_aborted', 'delivery_unknown'):
            with self.subTest(end=end):
                c = Call(self)
                fields = c.schema['fields'][0]['fields']
                next(f for f in fields if f['key'] == 'vat')['ask_in_call'] = True
                q = planned(c, 'vat')
                self.assertEqual(q['kind'], 'base')
                link = deliver(c, q, 'P2: НДС?', end)
                c.submit(c.event('vat', None, None, link, 'unknown', reason=end, **link))
                self.assertEqual(c.result()['facts'][VAT]['clarifications'], 0)
                retry = planned(c, 'vat')
                link = deliver(c, retry, 'P2: уточните НДС?')
                c.submit(c.event('vat', None, None, speech('U8', 'Не знаю', 30), 'unknown',
                                 reason='unknown_answer', **link))
                out = c.result(slot=slot())
                self.assertEqual((retry['kind'], out['facts'][VAT]['clarifications'], out['reason']),
                                 ('clarification', 1, 'agreed_slot'))

    def test_address_resolution(self):
        for play in (False, True):
            with self.subTest(play=play):
                c = Call(self, ('P1', 'P2'))
                for row in c.state['card']['offers']:
                    row.update(shipment='Самовывоз', vat='без НДС')
                self.assertEqual(c.result()['next_action'], 'complete')
                c.submit(c.event('price', 14500, '₽/т', speech('U3', 'Ячмень 14500 ₽/т'),
                                 'candidate', item=None))
                q = planned(c, 'price')
                if play:
                    deliver(c, q, 'По какой партии цена?')
                c.confirmed(c.price())
                out = c.result()
                self.assertIsNone(out['card']['offers'][0]['price'])
                self.assertEqual((out['next_action'], [x['question_id'] for x in out['questions']
                                                      if x['status'] == 'planned']), ('complete', []))

    async def test_scalar_question(self):
        for local in (False, True):
            with self.subTest(local=local):
                c = Call(self, ())
                c.schema['fields'].append(dict(key='company', type='string', ask_in_call=True))
                q = planned(c, 'company')
                self.assertEqual((q['table_key'], q['item_id']), (None, None))
                if local:
                    row = dict(q, source='local', text='Как называется предприятие?')
                    try:
                        async with self.connected(row) as r:
                            voice.player(r)
                            await self.playing(r, row)
                    except ValueError as exc:
                        self.fail(f'Локальный вопрос 1:1 отклонён: {exc}')
                    continue
                for i, kind in enumerate(('base', 'clarification')):
                    q = planned(c, 'company')
                    self.assertEqual(q['kind'], kind)
                    link = deliver(c, q, 'Как называется предприятие?')
                    c.submit(c.event('company', None, None, speech(f'U{i}', 'Не знаю', 10+i),
                                     'unknown', None, None, reason='unknown_answer', **link))
                    self.assertEqual(c.result()['facts']['company']['clarifications'], i)
                link = deliver(c, planned(c, 'company'), 'Как называется предприятие?')
                c.submit(c.event('company', 'Агро-Юг', None, speech('U3', 'Агро-Юг', 20),
                                 item=None, table_key=None, **link))
                out = c.result()
                self.assertEqual((out['card']['company'], out['facts']['company']['clarifications']),
                                 ('Агро-Юг', 1))

    def test_attempt_counter(self):
        c = Call(self)
        for turn, second in [('T1', 10), ('T2', 20)]:
            c.submit(failure(c, turn, second))
        prior = c.result(slot=slot())
        self.assertEqual((prior['facts'][VAT]['clarifications'], prior['reason']), (2, 'mandatory_review'))
        scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
        c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **scope)
        c.addr.update({k: scope[k] for k in c.addr})
        c.state.update(scope)
        out = c.result(slot=slot())
        self.assertEqual([q for q in out['questions'] if q['field'] == 'vat'],
                         [q for q in prior['questions'] if q['field'] == 'vat'])
        self.assertEqual((out['reason'], out['facts'][VAT]['clarifications']), ('agreed_slot', 0))
