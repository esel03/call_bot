"""27.1–3,7. События — словари, facts индексируется путями validate_card.
source — исходная реплика, answer — ответ на доставленную сверку.
"""
from copy import deepcopy
import json
import unittest

from agrobot import question_state as qs
from agrobot.question_session import QuestionSession
from agrobot.schema import validate_card
from test_question_session import apply
from test_schema import table


SCOPE = dict(campaign_id='AG', contact_id='C8', attempt_id='A18', session_id='S18', line_id='L18')
FUNNEL = dict(stages=['start', 'goods'], positions_field='offers', rules=[
    dict(rule_id='stock', when=dict(op='any_null', field='offers.vat'), stage='goods')])


def speech(turn, quote, second=4, revision=1):
    return dict(turn_id=turn, quote=quote, revision=revision, time_ms=second * 1000)


class Call:
    def __init__(self, case, items=('P2',), rates=False):
        self.case = case
        self.session = QuestionSession(owner_id='O', **SCOPE)
        self.addr = {k: SCOPE[k] for k in ('attempt_id', 'session_id', 'line_id')}
        self.schema = dict(fields=[table(dict(key='volume', type='number'),
            dict(key='price', type='number'), dict(key='vat', type='enum',
            options=['включён', 'без НДС'], required_for_completion=True),
            dict(key='shipment', type='string', ask_in_call=True))])
        card = dict(offers=[dict(item_id=i, price=None, volume=None, vat=None, shipment=None)
                            for i in items])
        if rates:
            self.schema['fields'].append(table(dict(key='price', type='number'), key='delivery_rates'))
            card['delivery_rates'] = [dict(item_id='P2', price=None)]
        self.state = dict(**SCOPE, version=0, card=card, facts={}, questions=[])
        self.n = 0

    def send(self, kind, link):
        return apply(qs, self.session, self.addr, kind, link['question_id'],
                     (link['response_id'], link['generation']))

    def play(self, field, text, item='P2', table_key='offers', kind='clarification',
             end='playback_done', start=True, qid=None, turn='U4'):
        self.n += 1
        key = qid or f'Q{self.n}'
        link = dict(question_id=key, response_id=f'R{self.n}', generation=self.n)
        q = qs.Question(key, table_key, item, field, 'local', turn, kind)
        apply(qs, self.session, self.addr, 'enqueue', question=q)
        selected = self.session.select(set()).active
        self.case.assertEqual(selected.question_id, key)
        self.case.assertTrue(self.session.commit_audio(selected, (link['response_id'], self.n),
                                                       set(), lambda: True, text=text))
        if start:
            self.send('playback_started', link)
        if end:
            self.send(end, link)
        if start and end == 'playback_done':
            self.case.assertEqual(self.session.state.active.status, 'waiting')
            self.send('processed', link)
            self.case.assertEqual(self.session.state.history[-1].status, 'processed')
        return link

    def event(self, field, value, unit, source, kind='confirmed', item='P2',
              table_key='offers', **extra):
        return dict(**SCOPE, event_id=f'E{self.state["version"]}-{self.n}-{kind}',
                    base_version=self.state['version'], table_key=table_key, item_id=item,
                    field=field, value=value, unit=unit, source=source, kind=kind, **extra)

    def submit(self, event):
        from agrobot.facts import apply_fact
        before = deepcopy(self.state)
        new = apply_fact(self.state, deepcopy(event), questions=self.session)
        self.case.assertEqual(self.state, before)
        self.state = new

    def reject(self, event):
        before = deepcopy(self.state)
        try:
            self.submit(event)
        except ValueError:
            pass
        self.case.assertEqual(self.state, before)

    def result(self, **context):
        from agrobot.facts import fact_result
        ctx = dict(stage='start', technical_status='answered', **context)
        out = fact_result(self.state, schema=self.schema, funnel=deepcopy(FUNNEL), context=ctx)
        self.case.assertEqual(json.loads(json.dumps(out, allow_nan=False)), out)
        checked = validate_card(self.schema, out['card'])
        for k in ('complete', 'missing', 'card'):
            self.case.assertEqual(out[k], checked[k])
        return out

    def price(self, value=14500, item='P2', table_key='offers', turn='U4', yes='U5',
              text=None, end='playback_done', start=True, unit='₽/т', second=42):
        source = speech(turn, f'{item}: {value} {unit or ""}', second, 2)
        link = self.play('price', text or f'{item}: {value} ₽/т, верно?', item, table_key,
                         end=end, start=start, turn=turn)
        return self.event('price', value, unit, source, item=item, table_key=table_key,
                          answer=speech(yes, 'Да', second + 3), **link)

    def confirmed(self, event):
        version = self.state['version']
        self.submit(event)
        self.case.assertEqual(self.state['version'], version + 1)
        out = self.result()
        table_key, item, field = (event[k] for k in ('table_key', 'item_id', 'field'))
        row, = [r for r in out['card'][table_key] if r['item_id'] == item]
        self.case.assertEqual(row[field], event['value'])
        fact = out['facts'][f'{table_key}/{item}/{field}']
        for key in ('value', 'unit'):
            self.case.assertEqual(fact[key], event[key])
        self.case.assertEqual(fact['confirmation'], 'confirmed')
        self.case.assertEqual(fact['source']['statement'], event['source'])
        self.case.assertEqual(fact['source']['answer'], event['answer'])
        return fact


class FactTests(unittest.TestCase):
    def setUp(self):
        require_facts(self)

    def test_volume_not_arithmetic(self):
        c = Call(self)
        c.submit(c.event('volume', 10, 'т', speech('U1', '30 т, 20 забрали'), 'candidate'))
        self.assertIsNone(c.result()['card']['offers'][0]['volume'])
        src = speech('U2', 'Доступно 8 тонн по P2', 10)
        for text in ('P2: 8?', 'P2: 10 т?', 'P2: 8 кг?'):
            with self.subTest(text=text):
                other = Call(self)
                link = other.play('volume', text, turn='U2')
                other.reject(other.event('volume', 8, 'т', src, answer=speech('U3', 'Да', 12), **link))
        link = c.play('volume', 'P2: доступно 8 т?', turn='U2')
        c.confirmed(c.event('volume', 8, 'т', src, answer=speech('U3', 'Да', 15), **link))

    def test_separate_price_and_tax(self):
        for vat in ('без НДС', 'включён'):
            with self.subTest(vat=vat):
                c = Call(self)
                c.submit(c.event('price', 12500, None, speech('U1', '12500'), 'candidate'))
                c.submit(c.event('price', None, None, speech('U2', 'За что — не знаю', 7),
                                 'unknown', reason='unknown_unit'))
                self.assertIsNone(c.result()['card']['offers'][0]['price'])
                missing = c.result()['facts']['offers/P2/price']
                self.assertEqual((missing['value'], missing['unit'], missing['reason']),
                                 (None, None, 'unknown_unit'))
                price = c.price(12500)
                c.confirmed(price)
                c.reject(dict(price, event_id='tax', base_version=c.state['version'],
                              field='vat', value=vat, unit=None, source=speech('U4', vat)))
                self.assertIsNone(c.result()['card']['offers'][0]['vat'])
                src = speech('U6', f'P2: {vat}', 47)
                link = c.play('vat', f'P2: {vat}?', turn='U6')
                c.confirmed(c.event('vat', vat, None, src, answer=speech('U7', 'Да', 50), **link))
                before = c.result()
                self.assertTrue(before['complete'])
                c.submit(c.event('price', 10000, '₽/т', dict(tool_call_id='KB1'), 'reference'))
                after = c.result()
                self.assertEqual(after['card'], before['card'])
                self.assertEqual(after['facts']['offers/P2/price'], before['facts']['offers/P2/price'])

    def test_price_readback_and_consent(self):
        cases = [('unit', None), ('unit', '₽'), ('unit', '/т'), ('text', 'P2: 14500?'),
                 ('text', 'P2: 14500 ₽?'), ('text', 'P2: 14500 ₽/кг?'),
                 ('text', 'P2: 14000 ₽/т?'), ('text', 'P1: 14500 ₽/т?'),
                 ('answer', None), ('answer', speech('U5', 'Нет', 45)),
                 ('source', None), ('value', True)]
        for key, bad in cases:
            with self.subTest(key=key, bad=bad):
                c = Call(self, ('P1', 'P2'))
                e = c.price(**({key: bad} if key in ('text', 'unit') else {}))
                if key not in ('unit', 'text'):
                    e[key] = bad
                c.reject(e)
                c.confirmed(c.price())

    def test_scope_and_version(self):
        for k in (*SCOPE, 'question_id', 'response_id', 'generation', 'base_version',
                  'item_id', 'table_key', 'field'):
            with self.subTest(key=k):
                c = Call(self, ('P1', 'P2'), rates=True)
                e = c.price()
                bad = dict(generation=2, base_version=4, item_id='P1', table_key='delivery_rates',
                           field='volume').get(k, 'other')
                c.reject(dict(e, **{k: bad}))
                c.confirmed(e)

    def test_e18_exact_replacement(self):
        for items in [('P1', 'P2'), ('P2', 'P1')]:
            with self.subTest(items=items):
                c = Call(self, items, rates=True)
                for item in items:
                    c.confirmed(c.price(12000 if item == 'P1' else 14000, item,
                                        turn='U1', yes='U2', second=4))
                c.confirmed(c.price(700, table_key='delivery_rates', turn='U3', yes='U3a', second=20))
                before = c.result()
                key = 'offers/P2/price'
                e = c.price()
                c.reject(dict(e, event_id='order', answer=speech('U6', 'Оформляйте заявку', 50)))
                new = c.confirmed(e)
                old, = new['history']
                for k in ('value', 'unit', 'source', 'confirmation'):
                    self.assertEqual(old[k], before['facts'][key][k])
                expected = deepcopy(before['card'])
                expected['offers'][items.index('P2')]['price'] = 14500
                after = c.result()
                self.assertEqual(after['card'], expected)
                self.assertEqual(after['facts'], {**before['facts'], key: new})
                self.assertNotIn('U6', json.dumps(new['source']))
                c.submit(e)
                c.reject(dict(e, value=9999, base_version=c.state['version']))
                c.reject(dict(c.price(15000, turn='U7', yes='U8', second=55),
                              base_version=e['base_version']))
                self.assertEqual(c.result(), after)

    def test_ambiguous_address(self):
        c = Call(self, ('P1', 'P2'))
        before = c.result()['card']
        c.submit(c.event('price', 14500, '₽/т', speech('U4', 'Ячмень 14500 ₽/т'),
                         'candidate', item=None))
        out = c.result()
        self.assertEqual(out['card'], before)
        self.assertTrue(any(q['field'] == 'price' and q.get('item_id') is None
                            for q in out['questions']))
        c.confirmed(c.price())

    def test_scalar_has_no_position(self):
        c = Call(self, ())
        c.schema['fields'].append(dict(key='company', type='string'))
        e = c.event('company', 'Агро-Юг', None, speech('U1', 'Агро-Юг'),
                    item=None, table_key=None)
        c.submit(e)
        result = c.result()
        self.assertEqual(result['card'], dict(company='Агро-Юг', offers=[]))
        self.assertEqual(result['facts']['company']['value'], 'Агро-Юг')


def require_facts(case):
    try:
        import agrobot.facts
    except ModuleNotFoundError as error:
        if error.name != 'agrobot.facts':
            raise
        case.fail('Нет agrobot/facts.py: нужны apply_fact и fact_result')
