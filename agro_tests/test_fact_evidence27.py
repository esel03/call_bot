"""27.3–5,7: порядок свидетельств, адреса и содержание реплик."""
import unittest
from copy import deepcopy

import test_fact_review27 as review
import test_question_corrections26 as voice
from test_facts27 import Call, speech
from test_fact_integration27 import VAT
from test_funnel import slot


def lots(case):
    c = Call(case, ('P1', 'P2'), rates=True)
    c.schema['fields'][0]['fields'].append(dict(key='product', type='string'))
    for row, price in zip(c.state['card']['offers'], (12000, 14000)):
        row.update(product='Ячмень', price=price)
    c.state['card']['delivery_rates'][0]['price'] = 700
    return c


def ambiguous(c, turn):
    source = speech(turn, '14500 ₽/т', 42 if turn == 'U4' else 32, 2)
    c.submit(c.event('price', 14500, '₽/т', source, 'candidate', item=None))
    return source


class FactEvidence(unittest.IsolatedAsyncioTestCase):
    connected = voice.Corrections26.connected
    enqueue = voice.Corrections26.enqueue
    permit = voice.Corrections26.permit
    play = voice.Corrections26.play
    playing = voice.Corrections26.playing

    def test_failure_order(self):
        for order in ((0, 1), (1, 0)):
            with self.subTest(order=order):
                c = Call(self)
                events = [review.failure(c, 'T1', 10), review.failure(c, 'T2', 20)]
                errors = []
                for i in order:
                    event = dict(events[i], base_version=c.state['version'])
                    try:
                        c.submit(event)
                    except ValueError as exc:
                        errors.append((event['question_id'], str(exc)))
                        continue
                    before = deepcopy(c.state)
                    c.submit(event)
                    self.assertEqual(c.state, before)
                out = c.result(slot=slot())
                self.assertEqual((out['facts'][VAT]['clarifications'], out['reason'], out['plan'], errors),
                                 (2, 'mandatory_review', None, []))
                self.assertIsNone(out['card']['offers'][0]['vat'])
                self.assertCountEqual([q['answer'] for q in out['questions'] if q['field'] == 'vat'],
                                      [e['source'] for e in events])

    def test_source_revision_regression(self):
        for field in ('price', 'shipment'):
            for first, last, turn in ((1, 2, 'U7'), (2, 1, 'U8'), (2, 1, 'U7')):
                with self.subTest(field=field, revisions=(first, last), turn=turn):
                    c = Call(self)
                    price = field == 'price'
                    values = (12500, 13000) if price else ('Доставка', 'Самовывоз')
                    stale = turn == 'U7' and last < first
                    for index, (rev, key) in enumerate(((first, 'U7'), (last, turn))):
                        value = values[rev - 1]
                        quote = f'P2: {value} ₽/т' if price else value
                        source = speech(key, quote, 42 if key == 'U7' else 46, rev)
                        event = c.event(field, value, '₽/т' if price else None, source,
                                        'candidate' if price else 'confirmed')
                        try:
                            c.submit(event)
                        except ValueError:
                            if not (index and stale):
                                raise
                    if price:
                        fresh = dict(c.price(value, turn=key, second=source['time_ms'] // 1000), source=source)
                        if stale:
                            before = deepcopy(c.state)
                            try:
                                c.submit(fresh)
                            except ValueError:
                                pass
                            self.assertIsNone(c.result()['card']['offers'][0]['price'])
                            self.assertEqual(c.state, before)
                            c.confirmed(c.price(13000, turn='U7', yes='U9'))
                        else:
                            c.confirmed(fresh)
                    else:
                        expected = speech('U7', 'Самовывоз', 42, 2) if stale else source
                        out = c.result()
                        self.assertEqual(out['card']['offers'][0][field], expected['quote'])
                        self.assertEqual(out['facts']['offers/P2/shipment']['source'], expected)

    async def test_spoken_lot_disambiguation(self):
        for prefix in ('P2:', 'Ячмень,'):
            with self.subTest(prefix=prefix):
                c = lots(self)
                expected = deepcopy(c.state['card'])
                old = voice.addressed(dict(question_id='old', field='price',
                                           text=f'{prefix} 12500 ₽/т, верно?'), 'P2', 'offers')
                async with self.connected(old) as r:
                    r.state['card'] = deepcopy(expected)
                    voice.player(r)
                    pair = await self.playing(r, old)
                    self.assertTrue(await r.dialog.cancel(*pair))
                    await r.clock.advance(100)
                    voice.apply(self.q, r.questions, r.addr, 'reevaluate', 'old', pair)
                    change = 'нет, 13000 ₽/т'
                    voice.history.correction(r, change)
                    src = {k: r.final[k] for k in ('turn_id', 'revision', 'text')}
                    check = dict(old, question_id='check', source=src, text=f'{prefix} 13000 ₽/т, верно?')
                    self.enqueue(r, check, 'clarification')
                    r.state['clarifications'].append(check)
                    r.llm.result = voice.answer(check)
                    if prefix == 'P2:':
                        pair = await voice.Corrections26.replace(self, r, 'old', 'check')
                        expected['offers'][1]['price'] = 13000
                    else:
                        result = await voice.propose(r)
                        if 'draft' in result:
                            result = await r.dialog.authorize(result['draft'])
                        if 'permit' in result:
                            permit = result['permit']
                            await r.dialog.play(permit)
                            await voice.settle()
                            pair = permit['response_id'], permit['playback_epoch']
                        with self.subTest(stage='selection'):
                            self.assertNotIn(check['text'], r.tts.calls)
                        if r.questions.state.statuses.get('check') != 'committed':
                            continue
                    for action in ('playback_started', 'playback_done', 'processed'):
                        voice.apply(self.q, r.questions, r.addr, action, 'check', pair)
                    self.assertEqual(r.questions.state.history[-1].status, 'processed')
                    c.session = r.questions
                    scope = dict(voice.CONTACT, **r.addr)
                    c.state.update(scope, version=r.state['card_version'])
                    event = c.event('price', 13000, '₽/т', speech(src['turn_id'], change, 10, src['revision']),
                                    question_id='check', response_id=pair[0], generation=pair[1],
                                    answer=speech('yes', 'Да', 15))
                    event.update(scope)
                    if prefix == 'P2:':
                        c.confirmed(event)
                    else:
                        try:
                            c.submit(event)
                        except ValueError:
                            pass
                    self.assertEqual(c.result()['card'], expected)

    def test_address_question_outcome(self):
        for end in ('playback_aborted', 'delivery_unknown', 'playback_done'):
            with self.subTest(end=end):
                c = lots(self)
                ambiguous(c, 'U3')
                before = c.result()
                q = review.planned(c, 'price')
                link = review.deliver(c, q, 'По какой партии цена?', end)
                done = end == 'playback_done'
                source = speech('U6', 'Не знаю', 50) if done else link
                event = c.event('price', None, None, source, 'unknown', item=None,
                                reason='unknown_answer' if done else end, **link)
                c.reject(dict(event, generation=link['generation'] + 1))
                try:
                    c.submit(event)
                except ValueError as exc:
                    self.fail(f"Исход {q['question_id']} отклонён: {exc}")
                out = c.result()
                for key in ('card', 'facts'):
                    self.assertEqual(out[key], before[key])
                history = [x for x in out['questions'] if x['question_id'] == q['question_id']
                           and x.get('response_id') == link['response_id']]
                self.assertEqual(len(history), 1)
                row = history[0]
                self.assertEqual((row['item_id'], row['generation'], row['status'], row['outcome'], row['answer']),
                                 (None, link['generation'], c.session.state.history[-1].status,
                                  'failed' if done else 'interrupted', source if done else None))
                c.submit(event)
                self.assertEqual(c.result(), out)

    def test_address_origin_link(self):
        for turn in ('U6', 'U4', 'U3'):
            with self.subTest(turn=turn):
                c = lots(self)
                sources = {key: ambiguous(c, key) for key in ('U3', 'U4')}
                ids = {q['source']['turn_id']: q['question_id'] for q in c.result()['questions']
                       if q['field'] == 'price'}
                self.assertEqual(set(ids), set(sources))
                expected = deepcopy(c.state['card'])
                expected['offers'][1]['price'] = 14500
                event = c.price(turn=turn)
                event['source'] = sources.get(turn, speech(turn, '14500 ₽/т', 42, 2))
                c.confirmed(event)
                out = c.result()
                self.assertEqual(out['card'], expected)
                rows = {q['question_id']: q for q in out['questions']}
                for key, qid in ids.items():
                    row = rows[qid]
                    self.assertEqual(row['status'], 'resolved' if key == turn else 'planned')
                    if key == turn:
                        self.assertEqual((row['resolved_item_id'], row['resolved_by']), ('P2', event['event_id']))

    def test_unverified_scalar(self):
        for field, kind, value in (('rate', 'number', 700), ('available', 'boolean', True)):
            with self.subTest(kind=kind):
                c = Call(self, ())
                c.schema['fields'].append(dict(key=field, type=kind))
                c.state['card'][field] = None
                before = deepcopy(c.state)
                event = c.event(field, value, None, speech('U4', 'Не знаю'), item=None, table_key=None)
                try:
                    c.submit(event)
                except ValueError:
                    pass
                out = c.result()
                self.assertIsNone(out['card'][field])
                self.assertEqual(c.state, before)
