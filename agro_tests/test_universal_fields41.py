"""Published field semantics and replay on the real question and fact state machines."""
from copy import deepcopy
from functools import partial
from dataclasses import asdict
import unittest

from agrobot.facts import apply_fact, observed_changes
from agrobot.field_values import field_spec, normalize_quote, render_readback
from agrobot.lot_fields import bind_lot, correct_lot_field, lot_snapshot
from agrobot.post_call import _merge
from agrobot.question_session import QuestionSession
from agrobot.question_state import Context, Event, Question
from agrobot.readback import correction_body
from agrobot.schema import validate_schema


COUNT = dict(key='quantity', label='Остаток', type='number', unit='шт',
             unit_aliases=['штука', 'штуки', 'штук'], confirmation='spoken',
             readback='По артикулу {article} осталось {value} {unit}, верно?',
             ask_in_call=True, required_for_completion=True)
TIME = dict(key='appointment', label='Время визита', type='datetime', confirmation='spoken')
ARTICLE = dict(key='article', type='string', question='Уточните артикул')
SCHEMA = dict(fields=[TIME, dict(key='spares', type='array<object>', fields=[ARTICLE, COUNT]),
                      dict(key='tools', type='array<object>', fields=[ARTICLE, COUNT])])
AT = '2026-12-19T23:25:00+00:00'
ZONE = 'Europe/Moscow'


class PublishedFieldTests(unittest.TestCase):
    def test_numeric_unit_is_evidence_not_a_default(self):
        for phrase, want in [('пять штук', 5), ('ноль штук', 0), ('14 шт.', 14), ('две штуки', 2),
                             ('сто двадцать пять штук', 125), ('1,25 шт', 1.25), ('8шт', 8)]:
            self.assertEqual(normalize_quote(COUNT, phrase), want)
        for ambiguous in ('пять', 'пять тонн', '5 или 6 штук', 'не знаю', 'нет данных',
                          'было 10 штук, осталось 5 штук', 'не пять штук', '', 'шт'):
            self.assertIsNone(normalize_quote(COUNT, ambiguous))
        self.assertEqual(normalize_quote(ARTICLE, '007-А'), '007-А')
        self.assertIs(normalize_quote(dict(type='boolean'), 'нет'), False)
        self.assertIsNone(normalize_quote(dict(type='boolean'), 'не уверен'))

    def test_datetime_uses_call_start_and_contact_zone(self):
        want = '2026-12-21T14:00:00+03:00'
        instant = normalize_quote(TIME, 'Завтра в 14', at=AT, timezone=ZONE)
        self.assertEqual(instant, want)
        self.assertIn('21 декабря 2026 года в 14:00 UTC+03:00', render_readback(TIME, instant))
        self.assertEqual(normalize_quote(TIME, 'Завтра в 14', at=AT, timezone='UTC'),
                         '2026-12-20T14:00:00+00:00')
        self.assertIsNone(normalize_quote(TIME, 'Завтра в 14', at=AT))
        for at in ('2026-03-28T12:00:00Z', '2026-10-24T12:00:00Z'):
            self.assertIsNone(normalize_quote(TIME, 'Завтра в 02:30', at=at, timezone='Europe/Berlin'))
        for ambiguous in ('в 14', 'завтра', 'завтра в 14 или 15', 'завтра в 25', '2026-12-20T14:00:00'):
            self.assertIsNone(normalize_quote(TIME, ambiguous, at=AT, timezone=ZONE))

    def test_schema_rejects_bad_bindings_and_unsafe_substitutions(self):
        validate_schema(SCHEMA)
        for template in ('{value} {unit} {appointment}', '{value.__class__} {unit}', '{value[0]} {unit}',
                         '{value:>400} {unit}', '{value} {unit} {spares/article}', '{value} {unit} {item_id}',
                         '{value}', '{article} {unit}', '{value!r} {unit}', '{value}{unit} {absent}'):
            with self.subTest(template=template), self.assertRaises(ValueError):
                validate_schema(dict(fields=[dict(key='stock', type='array<object>',
                                                 fields=[dict(COUNT, readback=template), ARTICLE])]))
        for changes in (dict(unit_aliases=['шт.', 'Шт.']), dict(confirmation='auto'),
                        dict(branch_values=['X']), dict(question=123), dict(unit='')):
            with self.assertRaises(ValueError):
                validate_schema(dict(fields=[ARTICLE, dict(COUNT, **changes)]))
        validate_schema(dict(fields=[dict(ARTICLE, branch_values=['Шиномонтаж', 'Балансировка'])]))
        with self.assertRaises(ValueError):
            render_readback(COUNT, 5, {})
        with self.assertRaises(ValueError):
            render_readback(COUNT, 5, {'article': None})
        with self.assertRaises(ValueError):
            render_readback(COUNT, False, {'article': '007-А'})

    def test_interrupted_readback_replaces_only_the_value(self):
        row = dict(item_id='R1', article='007-А')
        old = render_readback(COUNT, 5, row)
        new = render_readback(COUNT, 3, row)
        for stmt, prompt, expected in [('Нет, три штуки', new, '3 шт'), ('три', new, None),
                                        ('три штуки', old, None), ('три штуки', new.replace('А', 'Б'), None)]:
            self.assertEqual(correction_body('quantity', 'R1', old, prompt, stmt,
                                            table='spares', card=dict(spares=[row]), schema=SCHEMA), expected)


class TypedFactTests(unittest.TestCase):
    def setUp(self):
        self.address = dict(attempt_id='A1', session_id='S1', line_id='L1')
        self.scope = dict(self.address, owner_id='owner', campaign_id='warehouse', contact_id='C1')
        self.queue = QuestionSession(**self.scope)
        self.state = dict(self.scope, version=0, facts={}, questions=[], card={}, schema=deepcopy(SCHEMA),
                          started_at=AT, timezone=ZONE)
        self.n = 0

    def turn(self, text):
        self.n += 1
        return dict(turn_id=f'U{self.n}', quote=text, time_ms=self.n*1100, revision=1)

    def store(self, table, item, spec, value, source, **params):
        event = dict(self.scope, event_id=f'E{self.n}', base_version=self.state['version'],
                     table_key=table, item_id=item, field=spec['key'], value=value, unit=spec.get('unit'),
                     source=source, kind='confirmed', **params)
        self.state = apply_fact(self.state, event, questions=self.queue)

    def position(self, table, article):
        source = self.turn(article)
        self.state, item = bind_lot(self.state, table_key=table, fragment_id=article, source=source)
        self.store(table, item, ARTICLE, article, source)
        return item

    def confirm(self, table, item, spec, value, phrase, *, readback=None, answer='Да'):
        source = self.turn(phrase)
        row = (next(r for r in self.state['card'][table] if r['item_id'] == item)
               if table is not None else self.state['card'])
        text = readback or render_readback(spec, value, row)
        qid = f'Q{self.n}'
        question = Question(qid, table, item, spec['key'], dict(turn_id=source['turn_id'], revision=1,
                            text=phrase), source['turn_id'], 'clarification')
        context = Context(True, False, False, set(), (), False)
        self.queue.apply(Event('enqueue', question=question), context, **self.address)
        selected = self.queue.select(set()).active
        pair = f'R{self.n}', self.n
        self.assertTrue(self.queue.commit_audio(selected, pair, set(),
                        partial(self.queue.current, selected, set()), text=text, card_version=self.state['version']))
        for kind in ('playback_started', 'playback_done', 'processed'):
            self.queue.apply(Event(kind, None, qid, *pair), context, **self.address)
        self.store(table, item, spec, value, source, question_id=qid, response_id=pair[0],
                   generation=pair[1], answer=self.turn(answer))

    def project(self):
        queue = asdict(self.queue.snapshot().state)
        packet = dict(facts_state=self.state, question_state=queue, attempt_id='A1',
                      reservation_id='res1', admission_version=1, started_at=AT, timezone=ZONE)
        return _merge(packet, dict(blocks=dict(schema=SCHEMA, delivery=dict(timezone='UTC'))),
                      dict(card={}, contact=dict(timezone=ZONE)), {}, {}, {})

    def test_two_tables_corrections_and_post_call(self):
        first = self.position('spares', '007-А')
        second = self.position('spares', '007-Б')
        other = self.position('tools', 'X-7')
        self.assertEqual(first, other)
        self.confirm('spares', first, COUNT, 5, 'пять штук')
        self.confirm('spares', second, COUNT, 0, 'ноль штук')
        self.confirm('tools', other, COUNT, 2, 'две штуки')
        self.confirm('spares', second, COUNT, 3, 'Нет, три штуки')
        self.confirm(None, None, TIME, '2026-12-21T14:00:00+03:00', 'Завтра в 14')
        tables = lot_snapshot(self.state)
        self.assertEqual(tables['spares'][0]['quantity']['value'], 5)
        self.assertEqual(tables['tools'][0]['quantity']['value'], 2)
        revised = tables['spares'][1]['quantity']
        self.assertEqual((revised['value'], revised['unit']), (3, 'шт'))
        self.assertEqual(revised['history'][0]['value'], 0)
        self.assertEqual(revised['history'][0]['source']['statement']['quote'], 'ноль штук')
        self.assertEqual(revised['source']['answer']['quote'], 'Да')
        self.assertEqual(tables, correct_lot_field(tables, schema=SCHEMA, table_key='spares', item_id=second,
                         field='quantity', replacement={k:v for k,v in revised.items() if k != 'history'}))
        result = self.project()
        self.assertEqual(result['card'], self.state['card'])
        self.assertEqual(result['facts'][f'spares/{second}/quantity']['history'][0]['value'], 0)
        self.assertEqual(result['card']['appointment'], '2026-12-21T14:00:00+03:00')
        with self.assertRaises(ValueError):
            altered = deepcopy(SCHEMA)
            altered['fields'][1]['fields'][1]['confirmation'] = 'none'
            list(observed_changes(self.state, asdict(self.queue.snapshot().state), altered, 0))

    def test_bad_evidence_cannot_become_a_confirmation(self):
        item = self.position('spares', '007-А')
        previous = deepcopy(self.state)
        for phrase, params in [('пять штук', dict(answer='нет')), ('пять', {}), ('три штуки', {}),
                                ('пять штук', dict(readback='По артикулу 007-Б осталось 5 шт, верно?'))]:
            with self.assertRaises(ValueError):
                self.confirm('spares', item, COUNT, 5, phrase, **params)
            self.assertEqual(self.state, previous)
        self.assertIsNone(lot_snapshot(self.state)['spares'][0]['quantity']['value'])
        self.confirm('spares', item, COUNT, 5, 'пять штук')
        self.state['events'][self.state['facts'][f'spares/{item}/quantity']['event_id']]['source']['quote'] = '7 шт'
        with self.assertRaises(ValueError):
            self.project()

    def test_custom_field_names_do_not_change_semantics(self):
        schema = {'fields': [dict(key='price', type='string', confirmation='none'),
                             dict(key='vat', type='boolean', confirmation='none')]}
        self.state['schema'] = schema
        self.store(None, None, field_spec(schema, None, 'price'), 'арт-001', self.turn('арт-001'))
        self.store(None, None, field_spec(schema, None, 'vat'), False, self.turn('нет'))
        self.assertEqual(self.state['card'], dict(price='арт-001', vat=False))
