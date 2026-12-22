"""27.3, 27.6, 27.7: продолжения сценариев после первой обработки."""
import unittest
from copy import deepcopy

from agrobot.question_session import QuestionSession
from test_facts27 import Call, SCOPE, apply, qs, speech
from test_fact_evidence27 import ambiguous, lots
from test_fact_review27 import deliver, failure, planned


def pending(c):
    return [q for q in c.result()['questions'] if q['field'] == 'price' and q['status'] == 'planned']


def enqueue(c, q):
    question = qs.Question(q['question_id'], 'offers', None, 'price', 'local', 'U3', q['kind'])
    apply(qs, c.session, c.addr, 'enqueue', question=question)


def outcome(c, link, end='playback_done', second=50):
    done = end == 'playback_done'
    source = speech(f'U{second}', 'Не знаю', second) if done else link
    return dict(c.event('price', None, None, source, 'unknown', item=None,
                        reason='unknown_answer' if done else end, **link), **c.addr)


class FactTransitions(unittest.TestCase):
    def test_address_retry_after_processed(self):
        for end in ('playback_done', 'playback_aborted', 'delivery_unknown'):
            with self.subTest(end=end):
                c = lots(self)
                ambiguous(c, 'U3')
                original = planned(c, 'price')
                before = c.result()
                first = deliver(c, original, 'По какой партии цена?')
                event = outcome(c, first)
                c.submit(event)
                after = c.result()
                c.submit(event)
                self.assertEqual(c.result(), after)
                enqueue(c, original)
                self.assertIsNone(c.session.select(set()))
                self.assertEqual(len(pending(c)), 1)
                retry = pending(c)[0]
                enqueue(c, retry)
                selection = c.session.select(set())
                selected = selection.active if selection else None
                self.assertIsNotNone(selected, f"Недоступен переспрос {retry['question_id']}")
                self.assertEqual(selected.question_id, retry['question_id'])
                self.assertNotEqual(selected.question_id, first['question_id'])
                self.assertEqual(retry['source'], original['source'])
                link = dict(question_id=retry['question_id'], response_id='retry', generation=2)
                self.assertTrue(c.session.commit_audio(selected, ('retry', 2), set(), lambda: True,
                                                       text='Уточните партию?'))
                c.send('playback_started', link)
                c.send(end, link)
                if end == 'playback_done':
                    c.send('processed', link)
                c.submit(outcome(c, link, end, 55))
                out = c.result()
                for key in ('card', 'facts'):
                    self.assertEqual(out[key], before[key])
                self.assertEqual([q['outcome'] for q in out['questions'] if q.get('response_id')],
                                 ['failed', 'failed' if end == 'playback_done' else 'interrupted'])
                self.assertEqual(len(pending(c)), 1)
                c.confirmed(c.price(turn='U60', yes='U61', second=60))
                self.assertEqual(pending(c), [])

    def test_address_ambiguity_after_partial_resolution(self):
        for first, other in (('U3', 'U4'), ('U4', 'U3'), ('U3', None)):
            for linked in (False, True) if other else (False,):
                with self.subTest(first=first, other=other, linked=linked):
                    c = lots(self)
                    sources = {t: ambiguous(c, t) for t in (('U3', 'U4') if other else ('U3',))}
                    expected = deepcopy(c.state['card'])
                    if other:
                        c.confirmed(dict(c.price(turn=first), source=sources[first]))
                        expected['offers'][1]['price'] = 14500
                    self.assertEqual(len(pending(c)), 1)
                    remaining = pending(c)[0]
                    self.assertEqual(remaining['source']['turn_id'], other or first)
                    event = c.price(item='P1', turn=other if linked else 'U7', yes='U8', second=60)
                    if linked:
                        event['source'] = sources[other]
                    c.confirmed(event)
                    expected['offers'][0]['price'] = 14500
                    self.assertEqual(c.result()['card'], expected)
                    self.assertEqual(pending(c), [remaining] if other and not linked else [])
                    if linked or not other:
                        row, = [q for q in c.result()['questions'] if q['question_id'] == remaining['question_id']]
                        self.assertEqual((row['status'], row['resolved_item_id'], row['resolved_by']),
                                         ('resolved', 'P1', event['event_id']))

    def test_unknown_as_text(self):
        for field, real in (('shipment', 'Самовывоз'), ('company', 'ООО «Не знаю границ»')):
            for prior in (False, True):
                with self.subTest(field=field, prior=prior):
                    c = Call(self)
                    address = {}
                    path = 'offers/P2/shipment'
                    if field == 'company':
                        c.schema['fields'].append(dict(key=field, type='string', ask_in_call=True))
                        c.state['card'][field] = None
                        address = dict(table_key=None, item=None)
                        path = field
                    if prior:
                        c.submit(c.event(field, real, None, speech('U1', real), **address))
                        self.assertEqual(c.result()['facts'][path]['value'], real)
                    before = deepcopy(c.state)
                    try:
                        c.submit(c.event(field, 'Не знаю', None, speech('U2', 'Не знаю', 12), **address))
                    except ValueError:
                        self.assertEqual(c.state, before)
                    out = c.result()
                    self.assertEqual(out['card'], before['card'])
                    if prior:
                        self.assertEqual(out['facts'][path], before['facts'][path])
                    else:
                        self.assertTrue(any(q['field'] == field and q['status'] == 'planned'
                                            for q in out['questions']))
                        if c.state != before:
                            fact = out['facts'][path]
                            self.assertEqual((fact['confirmation'], fact['value']), ('unknown', None))
                            self.assertTrue(fact['reason'])
                        c.submit(c.event(field, real, None, speech('U3', real, 20), **address))
                        self.assertEqual(c.result()['facts'][path]['value'], real)

    def test_same_revision_conflict(self):
        for field, values in (('shipment', ('Самовывоз', 'Доставка')), ('price', (13000, 12500))):
            for old, new in (values, values[::-1]):
                for revision in (2, 3):
                    with self.subTest(field=field, old=old, revision=revision):
                        c = lots(self)
                        price = field == 'price'
                        unit = '₽/т' if price else None
                        kind = 'candidate' if price else 'confirmed'
                        def observation(value, rev, item='P2'):
                            quote = f'{item}: {value} ₽/т' if price else value
                            return c.event(field, value, unit, speech('U7', quote, 42, rev), kind, item)

                        original = observation(old, 2)
                        c.submit(original)
                        snapshot = deepcopy(c.state)
                        c.submit(original)
                        self.assertEqual(c.state, snapshot)
                        c.submit(observation(new, 2, 'P1'))
                        change = observation(new, revision)
                        if revision == 2:
                            before = deepcopy(c.state)
                            try:
                                c.submit(change)
                            except ValueError:
                                pass
                            unchanged = c.state == before
                            if price:
                                wrong = c.price(new, turn='U7', yes='U8')
                                try:
                                    c.submit(wrong)
                                except ValueError:
                                    pass
                            self.assertEqual((unchanged, c.state['card']['offers'][1][field]),
                                             (True, 14000 if price else old))
                            self.assertEqual(c.state, before)
                            valid = original
                        else:
                            c.submit(change)
                            valid = change
                        if price:
                            c.confirmed(dict(c.price(valid['value'], turn='U7', yes='U9'), source=valid['source']))
                        self.assertEqual(c.result()['card']['offers'][1][field], valid['value'])
                        self.assertEqual(c.result()['card']['offers'][0][field], 12000 if price else new)

    def test_address_attempt_restore(self):
        for resolve in (False, True):
            with self.subTest(resolve=resolve):
                c = lots(self)
                c.submit(failure(c, 'T1', 10))
                ambiguous(c, 'U3')
                q = planned(c, 'price')
                enqueue(c, q)
                prior = c.session.snapshot()
                scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
                c.session = QuestionSession(owner_id='O', previous=prior, **scope)
                c.addr.update({k: scope[k] for k in c.addr})
                c.state.update(scope)
                before = c.result()
                self.assertEqual(before['facts']['offers/P2/vat']['clarifications'], 0)
                selected = c.session.select(set()).active
                self.assertIsNotNone(selected)
                self.assertEqual(selected.question_id, q['question_id'])
                link = dict(question_id=q['question_id'], response_id='restored', generation=19)
                event = outcome(c, link)
                c.reject(event)
                self.assertTrue(c.session.commit_audio(selected, ('restored', 19), set(), lambda: True,
                                                       text='По какой партии цена?'))
                for action in ('playback_started', 'playback_done', 'processed'):
                    c.send(action, link)
                self.assertEqual(c.session.state.history[-1].status, 'processed')
                c.reject(dict(event, generation=18))
                if resolve:
                    c.confirmed(dict(c.price(turn='U7', yes='U8', second=60), **c.addr))
                    self.assertEqual(pending(c), [])
                    self.assertTrue(any(row['status'] == 'resolved' and row.get('resolved_item_id') == 'P2'
                                        for row in c.result()['questions']))
                else:
                    try:
                        c.submit(event)
                    except ValueError as exc:
                        self.fail(f'Доставленный вопрос A19 отклонён: {exc}')
                    out = c.result()
                    c.submit(event)
                    self.assertEqual(c.result(), out)
                    for key in ('facts', 'card'):
                        self.assertEqual(out[key], before[key])
                    rows = [r for r in out['questions'] if r.get('response_id') == 'restored']
                    self.assertEqual([(r['attempt_id'], r['outcome'], r['answer']) for r in rows],
                                     [('A19', 'failed', event['source'])])
                    self.assertEqual([(r['attempt_id'], r['source']) for r in pending(c)], [('A19', q['source'])])
