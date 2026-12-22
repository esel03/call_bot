"""27.3–6. Реальные переходы QuestionSession, локальные часы и слот."""
from copy import deepcopy
import unittest

from agrobot.funnel import preview
from test_facts27 import Call, FUNNEL, SCOPE, require_facts, speech
from agrobot.question_session import QuestionSession
from test_funnel import slot


VAT = 'offers/P2/vat'
PRICE = 'offers/P2/price'


class StandTests(unittest.TestCase):
    def test_delivery_and_slot_control(self):
        c = Call(self)
        link = c.play('vat', 'P2: НДС?', kind='base', end='playback_aborted')
        c.send('playback_done', link)
        c.play('vat', 'P2: уточните НДС?')
        self.assertEqual([a.status for a in c.session.state.history], ['aborted', 'processed'])
        result = preview(c.schema, FUNNEL, c.state['card'],
                         dict(technical_status='answered', stage='start', slot=slot()))
        self.assertEqual((result['stage'], result['next_action']), ('goods', 'callback_evening'))


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        require_facts(self)

    def test_prior_attempt_cannot_confirm(self):
        c = Call(self)
        old = c.price()
        scope = dict(SCOPE, attempt_id='A19', session_id='S19', line_id='L19')
        c.session = QuestionSession(owner_id='O', previous=c.session.snapshot(), **scope)
        c.addr.update({k: scope[k] for k in c.addr})
        c.state.update(scope)
        c.reject(dict(old, **scope))
        fresh = c.price(turn='U7', yes='U8', second=55)
        fresh.update(scope)
        c.confirmed(fresh)

    def test_fresh_readback_after_interruption(self):
        for end in ('playback_aborted', 'delivery_unknown'):
            for order in [('playback_done', 'playback_aborted'), ('playback_aborted', 'playback_done')]:
                with self.subTest(end=end, order=order):
                    c = Call(self)
                    old = deepcopy(c.confirmed(c.price(12500, turn='U1', yes='U2', second=5)))
                    broken = c.price(12800, end=end, second=18)
                    broken['answer'] = speech('U5', 'Угу', 22)
                    c.submit(c.event('price', 13000, '₽/т', speech('U7', 'P2: 13000 ₽/т', 42, 2),
                                     'candidate'))
                    for kind in order:
                        c.send(kind, broken)
                    c.send('processed', broken)
                    c.reject(broken)
                    self.assertEqual(c.result()['facts'][PRICE], old)
                    self.assertEqual(c.result()['card']['offers'][0]['price'], 12500)
                    fresh = c.price(13000, turn='U7', yes='U8')
                    fresh['answer'] = speech('U8', 'Да', 52)
                    new = c.confirmed(fresh)
                    prior, = new['history']
                    self.assertEqual((prior['value'], prior['source']), (12500, old['source']))
                    self.assertEqual(new['clarifications'], 0)
                    self.assertEqual([a.status for a in c.session.state.history],
                                     ['processed', 'aborted' if end == 'playback_aborted'
                                      else 'delivery_unknown', 'processed'])

    def test_no_done_before_playing(self):
        for start in (False, True):
            with self.subTest(start=start):
                c = Call(self)
                e = c.price(start=start, end=None if start else 'playback_done')
                c.reject(e)
                if not start:
                    c.send('playback_started', e)
                c.send('playback_done', e)
                c.send('processed', e)
                c.confirmed(e)

    def unknown(self, c, n, item='P2', kind='clarification', end='playback_done'):
        link = c.play('vat', f'{item}: уточните НДС?', item, kind=kind, end=end)
        interrupted = end != 'playback_done'
        source = link if interrupted else speech(f'V{c.n}', 'Не знаю', 46 + c.n)
        reason = end if interrupted else 'unknown_answer'
        e = c.event('vat', None, None, source, 'unknown', item, reason=reason, **link)
        c.submit(e)
        out = c.result()
        fact = out['facts'][f'offers/{item}/vat']
        self.assertEqual((fact['confirmation'], fact['reason'], fact['clarifications']),
                         ('unknown', reason, n))
        self.assertIsNone(fact['value'])
        self.assertIsNone(next(r for r in out['card']['offers'] if r['item_id'] == item)['vat'])
        for k, v in source.items():
            self.assertEqual(fact['source'][k], v)
        self.assertTrue(any(q['question_id'] == link['question_id'] and q['item_id'] == item
                            and q['field'] == 'vat' for q in out['questions']))
        return e

    def test_interrupted_retry_and_late_failure(self):
        for late_first in (True, False):
            with self.subTest(late_first=late_first):
                c = Call(self)
                self.unknown(c, 0, kind='base', end='playback_aborted')
                first = self.unknown(c, 1)
                before = deepcopy(c.state)
                c.submit(first)
                self.assertEqual(c.state, before)
                last = self.unknown(c, 1, end='playback_aborted')
                late = dict(last, event_id='late', base_version=c.state['version'],
                            reason='unknown_answer', source=speech('U9', 'Не знаю', 56))
                if late_first:
                    c.reject(late)
                c.send('playback_done', last)
                c.send('processed', last)
                if not late_first:
                    c.reject(late)
                out = c.result(hangup=True)
                self.assertEqual(out['facts'][VAT]['clarifications'], 1)
                self.assertEqual((out['next_action'], out['reason'], out['plan']),
                                 ('manager_review', 'unfinished', None))
                self.assertEqual(c.result(hangup=True, slot=slot())['next_action'], 'callback_evening')

    def test_slot_threshold_by_position_and_refusal(self):
        c = Call(self, ('P1', 'P2'))
        self.unknown(c, 0, kind='base')
        self.unknown(c, 1, 'P1')
        self.unknown(c, 1)
        one = c.result(slot=slot())
        self.assertEqual((one['stage'], one['next_action'], one['reason'], one['plan']),
                         ('goods', 'callback_evening', 'agreed_slot',
                          dict(next_action='callback_evening', callback_at=slot()['callback_at'])))
        second = self.unknown(c, 2)
        two = c.result(slot=slot())
        self.assertEqual(two['facts']['offers/P1/vat']['clarifications'], 1)
        self.assertEqual((two['stage'], two['next_action'], two['reason'], two['plan']),
                         ('goods', 'manager_review', 'mandatory_review', None))
        c.submit(second)
        self.assertEqual(c.result(slot=slot()), two)
        stop = c.result(slot=slot(), refusal_reason='do_not_call')
        self.assertEqual((stop['refusal_status'], stop['scope'], stop['reason'], stop['plan']),
                         ('refused_do_not_call', 'owner', 'do_not_call', None))

    def test_shipment_question_and_completion(self):
        c = Call(self)
        price = deepcopy(c.confirmed(c.price()))
        self.unknown(c, 0, kind='base')
        out = c.result()
        question, = [q for q in out['questions'] if q['field'] == 'shipment']
        self.assertEqual((question['table_key'], question['item_id']), ('offers', 'P2'))
        self.assertEqual(out['missing'], [VAT])
        link = c.play('shipment', 'P2: как отгружаете?', kind='base', qid=question['question_id'])
        src = speech('U9', 'Самовывоз', 60)
        c.submit(c.event('shipment', 'Самовывоз', None, src, **link))
        after = c.result()
        self.assertEqual(after['facts'][PRICE], price)
        self.assertEqual(after['facts']['offers/P2/shipment']['clarifications'], 0)
        self.assertEqual(after['card']['offers'][0]['shipment'], 'Самовывоз')
        self.assertIsNone(after['card']['offers'][0]['vat'])
        self.assertFalse(after['complete'])
        self.assertEqual(after['missing'], [VAT])
        self.assertFalse(any(q['field'] == 'shipment' and q.get('status') == 'planned'
                             for q in after['questions']))

    def test_no_rows_is_separate(self):
        for required in (True, False):
            with self.subTest(required=required):
                c = Call(self, ())
                c.schema['fields'][0]['required_for_completion'] = required
                out = c.result()
                self.assertEqual(out['card'], {'offers': []})
                self.assertEqual(out['questions'], [])
                self.assertEqual(out['missing'], ['offers'] if required else [])
                self.assertIs(out['complete'], not required)
