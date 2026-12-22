"""27.3, 27.7: редакции после unknown и confirmed, выбор адресного вопроса."""
import unittest
from copy import deepcopy

from test_facts27 import Call, apply, qs, speech
from test_fact_evidence27 import ambiguous, lots
from test_fact_transitions27 import pending


PRICE = 'offers/P2/price'


def candidate(c, value, revision):
    source = speech('U7', f'P2: {value} ₽/т', 42, revision)
    c.submit(c.event('price', value, '₽/т', source, 'candidate'))
    return source


class FactRevisions(unittest.TestCase):
    def test_unknown_revision_barrier(self):
        for reason in ('playback_aborted', 'delivery_unknown', 'unknown_unit'):
            with self.subTest(reason=reason):
                c = Call(self)
                original = candidate(c, 12500, 1)
                if reason == 'unknown_unit':
                    link = {}
                    source = speech('U7', 'P2: 12500, единицу не знаю', 42, 2)
                else:
                    link = c.play('price', 'P2: 12500 ₽/т, верно?', turn='U7', end=reason)
                    source = link
                c.submit(c.event('price', None, None, source, 'unknown', reason=reason, **link))
                fact = c.result()['facts'][PRICE]
                self.assertEqual((fact['confirmation'], fact['value'], fact['reason'],
                                  fact['source'], fact['clarifications']),
                                 ('unknown', None, reason, source, 0))
                event = dict(c.price(12500, turn='U7', yes='U8'), source=original)
                if reason != 'unknown_unit':
                    c.confirmed(event)
                    continue
                before = deepcopy(c.state)
                try:
                    c.submit(event)
                except ValueError:
                    pass
                self.assertIsNone(c.result()['card']['offers'][0]['price'])
                self.assertEqual(c.state, before)
                fresh = candidate(c, 13000, 3)
                c.confirmed(dict(c.price(13000, turn='U7', yes='U9'), source=fresh,
                                 answer=speech('U9', 'Да', 49)))

    def test_revised_confirmed_readback(self):
        c = Call(self)
        original = candidate(c, 12500, 1)
        first = dict(c.price(12500, turn='U7', yes='U8'), source=original)
        previous = c.confirmed(first)
        revised = candidate(c, 13000, 2)
        self.assertEqual(c.result()['facts'][PRICE], previous)
        c.reject(c.event('price', 13000, '₽/т', revised, answer=speech('U9', 'Да', 49)))
        event = dict(c.price(13000, turn='U7', yes='U9'), answer=speech('U9', 'Да', 49))
        self.assertEqual(event['source'], revised)
        c.reject(dict(event, answer=first['answer']))
        try:
            fact = c.confirmed(event)
        except ValueError as exc:
            self.fail(f'После новой сверки U7 rev2 и согласия U9 ожидалась цена 13000: {exc}')
        self.assertEqual([row['value'] for row in fact['history']], [12500])
        self.assertEqual(fact['history'][0]['source'], previous['source'])
        self.assertEqual(fact['source']['question_id'], event['question_id'])
        after = c.result()
        c.submit(event)
        self.assertEqual(c.result(), after)

    def test_address_queue_resolution(self):
        for closed, remaining in (('U3', 'U4'), ('U4', 'U3')):
            with self.subTest(closed=closed):
                c = lots(self)
                expected = deepcopy(c.state['card'])
                sources = {turn: ambiguous(c, turn) for turn in ('U3', 'U4')}
                plans = {q['source']['turn_id']: q for q in pending(c)}
                # Завершить аудио сверки, но поставить оба вопроса до обработки ответа.
                event = dict(c.price(turn=closed), source=sources[closed])
                for turn in ('U3', 'U4'):
                    q = plans[turn]
                    question = qs.Question(q['question_id'], 'offers', None, 'price',
                                           'local', turn, q['kind'])
                    apply(qs, c.session, c.addr, 'enqueue', question=question)
                self.assertEqual(len(c.session.state.queue), 2)
                c.confirmed(event)
                expected['offers'][1]['price'] = 14500
                self.assertEqual(pending(c), [plans[remaining]])
                resolved = {q['question_id'] for q in c.result()['questions']
                            if q['status'] == 'resolved' and q.get('resolved_by') == event['event_id']}
                self.assertEqual(resolved, {plans[closed]['question_id']})
                selected = c.session.select(resolved)
                self.assertIsNotNone(selected)
                key = plans[remaining]['question_id']
                self.assertEqual(selected.active.question_id, key)
                link = dict(question_id=key, response_id='address', generation=2)
                self.assertTrue(c.session.commit_audio(selected.active, ('address', 2), resolved,
                                                       lambda: True, text='По какой партии цена?'))
                for kind in ('playback_started', 'playback_done', 'processed'):
                    c.send(kind, link)
                self.assertIsNone(c.session.select(resolved), 'Закрытый вопрос снова выбран')
                self.assertEqual(c.session.state.statuses[plans[closed]['question_id']], 'resolved')
                self.assertEqual(c.result()['card'], expected)
