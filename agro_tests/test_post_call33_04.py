"""33, часть 4/6, матрица 33:8. Имена после test_post_call33_04.Projection.

К10 R-011 F15 ARCH8 PRD33 QA18: test_contact (product, actor).
К11 R-011 F15 ARCH9 FAIL27 QA19: test_omission_and_withdrawal (change, sparse).
К12 R-013 F14 ARCH10/11 PRD34 FAIL28 QA20: test_e18 (reverse, separate_request).
К13 R-013 F14 ARCH12/13 PRD27 QA21/23: test_unconfirmed (evidence), test_e18.
К14 R-013 F15 ARCH14 PRD35 FAIL29 QA3/24: test_e17_merge (edit, order, before_capture).
К15 R-013 F16 ARCH15 PRD10 QA22/26: test_rental (field, case).
К9/20 V-13 VТ2 F16 ARCH16/17 PRD24–26/44 FAIL30/31 QA4/5/35/36:
    test_incomplete (failures, neighbor). Только данные и свидетельства, не решение.

Граница входа — исходные строки SQLite до начала набора и синтетические
события предметного ядра. Не проверяются отправка dial, звук и распознавание.
Пакет берётся целиком из take. Результат не записывается вместо продукта.
"""

import json
import time
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

from agrobot import completion, post_call, resources
from agrobot.facts import apply_fact, restore_facts
from agrobot.imports import ImportStore
from agrobot.knowledge import KnowledgeStore
from agrobot.lot_fields import agro_schema, bind_lot
from agrobot.operations import OperationStore, now
from agrobot.publication import PublicationStore
from agrobot.question_session import QuestionSession
from agrobot.question_state import Context, Event, Question
from agrobot.read_references import bound_address, knowledge_reference
from agrobot.schema import validate_card
from agrobot.storage import begin_write, connect


ACTOR = dict(owner_id='south', campaign_id='grain')
SCOPE = dict(ACTOR, run_id='purchase')
LINE = dict(profile_id='survey', source='local')
COMPANY = 'ООО «Агро-Юг»'
W = dict(item_id='W', product='пшеница', quality='фуражная', shipment='самовывоз',
         volume=40, price=15000, vat='включён')
B = dict(item_id='B', product='ячмень', quality='фуражный', shipment='доставка',
         volume=12, price=12500, vat='без НДС')


def encoded(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def by_id(rows):
    result = {row['item_id']: row for row in rows}
    if len(result) != len(rows):
        raise AssertionError('Повтор item_id в таблице')
    return result


def data_values(data):
    # Контракт не навязывает способ вложения двух версий в conflicts.
    if isinstance(data, dict):
        data = list(data.values())
    if isinstance(data, list):
        return [v for part in data for v in data_values(part)]
    return [data]


class Projection(unittest.TestCase):
    def publish(self, schema, version=0, mapping=None, *, order=False):
        delivery = dict(days=list(range(1, 8)), window_start='00:00', window_end='23:59',
                        evening_start='18:00', timezone='UTC', line_id=LINE['profile_id'], did='out',
                        weight=1, limit=2, attempt_limit=2, busy_minutes=5, no_answer_minutes=9)
        profile = dict(identity=dict(name='Анна', organization='Юг', position='Менеджер'), role='Опрос',
                       language='ru', voice='local', skills=['order'] if order else [], dids=['out'],
                       knowledge_base='', timezone='UTC', limit=2)
        dialogue = dict(role='Опрос', goal='Условия', script='Уточнить условия', branches={},
                        objections={}, knowledge_base='')
        tools = []
        if order:
            dialogue.update(source_id='rates', knowledge_base='rates')
            tools.append(dict(id='request', skill='order', mode='write', kind='rest', method='POST',
                              url='https://procurement.invalid/order', secret_ref='orders',
                              inputs=['article', 'rate'], params=dict(resource='article', price='rate'),
                              result_paths=dict(status='status', external_id='order.id'), success_status='saved',
                              consent_required=True, retry_policy='none', idempotency_header='Order-Key',
                              conflict_policy='stop'))
        blocks = dict(schema=schema, funnel=dict(stages=['Опрос']), dialogue=dialogue,
                      delivery=delivery, actions=dict(tools=tools))
        campaign = dict(expected_version=version, manager_id='buyer', blocks=blocks, field_mapping=mapping or {})
        edits = dict(campaigns={'grain': campaign}, managers={})
        if not version:
            edits['managers']['buyer'] = dict(expected_version=0, profile=profile)
        live = dict(blocked=False, dids=profile['dids'], skills=profile['skills'], kb_versions=self.versions)
        with closing(PublicationStore(self.path)) as store:
            preview = store.preview('south', edits, live)
            self.assertEqual(preview['errors'], [])
            receipt = store.publish('south', uuid4().hex, preview['token'], live)
            self.assertEqual(receipt['status'], 'config_published')
            return store.confirm(store.reserve('south', 'grain', live), live)

    def upload(self, actor, company):
        source = ('Организация,Телефон,Пояс\nСевер,+1 (202) 555-0141,UTC\n'
                  f'{company},+1 (202) 555-0142,{self.zone}')
        mapping = dict(phone='Телефон', enterprise='Организация', timezone='Пояс')
        with closing(ImportStore(self.path, now)) as store:
            check = store.preview_import(actor, 'csv', source, mapping, self.schema)
            self.assertEqual(check['accepted'], 2)
            return store.commit_import(actor, check['import_id'])

    def start(self, schema, card, *, prior_prices=False, order=False, draft=None):
        folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
        self.path = Path(folder) / 'projection.db'
        self.db = self.enterContext(closing(connect(self.path)))
        self.zone = 'Europe/Moscow' if datetime.now(UTC).hour >= 22 else 'UTC'
        rates = dict(id='rates', format='csv', commercial=True,
                     content='resource,period,price,unit\nW-17,июнь,15000,₽/т\nB-17,июнь,13000,₽/т')
        with closing(KnowledgeStore(self.path)) as kb:
            self.versions = dict(buyer=kb.publish('manager', 'buyer', 0, []),
                                 grain=kb.publish('campaign', 'grain', 0, [rates] if order else []))
        self.cfg = self.publish(schema, order=order)
        self.schema = self.cfg['blocks']['schema']
        self.receipt = self.upload(ACTOR, COMPANY)
        self.cid = self.receipt['rows'][1]['contact_id']
        with closing(ImportStore(self.path, now)) as store:
            selected, = store.select_contacts(ACTOR, SCOPE['run_id'], [self.cid])
        self.assertEqual(selected['status'], 'selected')
        self.slot = Lock()
        base = dict(version=5, card=deepcopy(card), facts={}, questions=[], schema=self.schema)
        previous = None
        if prior_prices:
            # Источник прежних цен — отдельная сессия фактов этого контакта.
            self.session('previous', 'previous-line', 'previous-session', dict(base, version=3))
            for row in (W, B):
                self.price(row['item_id'], row['price'], 'old-' + row['item_id'], 'yes-' + row['item_id'])
            previous, base = self.questions.snapshot(), self.state
        self.assertEqual(base['version'], 5)
        self.base = base
        stored = dict(base['card'], card_version=base['version'], line='queued', activity='active', action=None)
        if base['facts']:
            stored['facts'] = base['facts']
        self.reserve(selected['job_id'], stored)
        self.send('line', status='dial_started', **LINE)
        self.send('line', status='answered', **LINE)
        call, = self.db.execute('SELECT call_id FROM attempt_calls WHERE attempt_id=?',
                                (self.key['attempt_id'],)).fetchone()
        if draft is not None:
            # Вход диалога может быть неполным. Черновое значение само по себе не факт.
            base = dict(version=base['version'], card=draft, facts={}, questions=[], schema=self.schema)
        self.session(self.key['attempt_id'], self.key['line_id'], call, base, previous)

    def reserve(self, job_id, card):
        limits = dict.fromkeys(('platform', 'owner', 'manager', 'campaign', 'did', 'oats', 'compute'), 2)
        settings = dict(LINE, selection=[self.cid], starts_at=now(), delivery=self.cfg['delivery'],
                        snapshot_id=self.cfg['snapshot_id'], manager_id=self.cfg['manager_id'],
                        did=self.cfg['did'], resource_limits=limits, attempt_limit=2,
                        pause_minutes=3, busy_minutes=5, no_answer_minutes=9)
        with self.db as db:
            begin_write(db)
            run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                VALUES(:owner_id,:campaign_id,:run_id,:settings,'running') RETURNING *''',
                dict(SCOPE, settings=encoded(settings))).fetchone()
            resources.bind(db, run)
            db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,?)',
                       (run['id'], self.cid, encoded(card)))
            job = db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                SELECT ?,job_id,contact_id,'initial',?,plan_version FROM active_plans WHERE job_id=? RETURNING *''',
                (run['id'], now(), job_id)).fetchone()
            self.assertEqual(resources.reserve(db, run, job, uuid4().hex, datetime.now(UTC)), 'applied')
            generation = dict(db.execute('''SELECT job_id,reservation_id,admission_version,claim_version
                FROM reservations WHERE job_id=?''', (job_id,)).fetchone())
            # Входное намерение до любых событий линии. Срез на допуске формирует reserve.
            at, aid, line = now(), uuid4().hex, uuid4().hex
            payload = dict(generation, plan_version=job['plan_version'], snapshot_id=self.cfg['snapshot_id'], revision=1)
            cmd = dict(scope=SCOPE, kind='dispatch', payload=payload, occurred_at=at, command_id=uuid4().hex,
                       expected_version=generation['admission_version'], cause_id=generation['reservation_id'])
            db.execute('''INSERT INTO attempts(run,job_id,contact_id,attempt_id,line_id,previous_line,
                status,dispatch_result,dispatched_at) VALUES(?,?,?,?,?,'queued','queued','unknown',?)''',
                (run['id'], job_id, self.cid, aid, line, at))
            db.execute("UPDATE attempt_jobs SET attempt_id=?,state='dispatched' WHERE job_id=?", (aid, job_id))
            version, = db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=? RETURNING version',
                                  (run['id'],)).fetchone()
            db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,received_at,
                applied_at,request_key,request,attempt_id,line_id) VALUES(?,?,?,'dispatch','applied',?,?,?,?,?,?,?)''',
                (uuid4().hex, run['id'], version, at, at, now(), 'command:' + cmd['command_id'], encoded(cmd), aid, line))
        self.key = dict(generation, scope=SCOPE, attempt_id=aid, line_id=line)

    def session(self, attempt, line, session, state, previous=None):
        self.origin = time.monotonic_ns()
        self.address = dict(ACTOR, contact_id=str(self.cid), attempt_id=attempt, session_id=session, line_id=line)
        self.questions = QuestionSession(**self.address, previous=previous)
        self.state = restore_facts(dict(state, **self.address), questions=self.questions)

    def send(self, kind, **fields):
        event = dict(self.key, kind=kind, event_id=uuid4().hex, occurred_at=now(), **fields)
        result = completion.apply(self.db, ACTOR, event)
        self.assertEqual(result['outcome'], 'applied', (result, kind))

    def cite(self, turn, text, revision=1):
        # Разные фрагменты и ответы датируем фактическим временем сессии.
        time.sleep(0.002)
        return dict(turn_id=turn, quote=text, revision=revision,
                    time_ms=(time.monotonic_ns() - self.origin) // 1_000_000)

    def observe(self, field, value, source, *, kind='confirmed', unit=None, **details):
        event = dict(self.address, field=field, value=value, source=source, unit=unit, kind=kind,
                     event_id=uuid4().hex, base_version=self.state['version'], **details)
        self.state = apply_fact(self.state, event, questions=self.questions)
        return event

    def ask(self, table, item, field, statement, text, *, kind='clarification', interrupted=False):
        session = self.questions
        source = dict(turn_id=statement['turn_id'], revision=statement['revision'], text=statement['quote'])
        question = Question(uuid4().hex, table, item, field, source, source['turn_id'], kind)
        scope = {k: self.address[k] for k in ('attempt_id', 'line_id', 'session_id')}
        context = Context(True, False, False, set(), (), False)
        session.apply(Event('enqueue', question), context, **scope)
        selection = session.select(set()).active
        self.assertEqual(selection.question_id, question.question_id)
        pair = uuid4().hex, len(session.state.history) + 1
        # Захват общего с capture слота до окончания выдачи вопроса. Входы —
        # события очереди, а не утверждение о реальном воспроизведении звука.
        self.assertFalse(self.slot.locked())
        self.assertTrue(session.commit_audio(selection, pair, set(), self.slot.acquire,
                                             text=text, card_version=self.state['version']))
        self.assertTrue(self.slot.locked())
        link = dict(question_id=question.question_id, response_id=pair[0], generation=pair[1])
        try:
            session.apply(Event('playback_started', **link), context, **scope)
            session.apply(Event('playback_aborted' if interrupted else 'playback_done', **link), context, **scope)
        finally:
            self.slot.release()
        if not interrupted:
            session.apply(Event('processed', **link), context, **scope)
        record = session.state.history[-1]
        self.assertEqual((record.text, record.status), (text, 'aborted' if interrupted else 'processed'))
        return link

    def price(self, item, value, turn, yes, *, table='offers', revision=1, source=None, answer=None,
              unit='₽/т', **details):
        source = source or self.cite(turn, f'{item}, цена {value} {unit}', revision)
        link = self.ask(table, item, 'price', source, f'{item}, цена {value} {unit}, верно?')
        answer = answer or self.cite(yes, 'Да, верно')
        self.observe('price', value, source, unit=unit, table_key=table, item_id=item,
                     answer=answer, **details, **link)
        return answer

    def take(self, final):
        call = self.address['session_id']
        view = dict(self.address, call_id=call, facts_state=self.state, card_version=self.state['version'],
                    snapshot_id=self.cfg['snapshot_id'], timezone=self.zone)
        with self.slot:
            saved = completion.capture(self.db, ACTOR, self.key, view=view, questions=self.questions)
        self.assertEqual(saved['outcome'], 'applied')
        turn = dict(turn_id=final['turn_id'], call_id=call, session_id=call, playback_epoch=1)
        self.send('input_closed', **turn, state='speech', last_sequence=10)
        self.send('final', **turn, revision=final['revision'], text=final['quote'])
        self.send('line', status='line_ended', end_reason='remote_hangup', **LINE)
        packet = completion.take(self.db, ACTOR, SCOPE)
        self.assertIsInstance(packet, dict)
        self.assertEqual(packet['contact_id'], self.cid)
        self.assertEqual(packet['capture_id'], saved['event_id'])
        self.assertEqual(encoded(packet['facts_state']), encoded(self.state))
        return packet

    def project(self, packet, actor=ACTOR):
        self.assertTrue(hasattr(post_call, 'project'), 'Нет agrobot.post_call.project(db, actor, packet)')
        before = encoded([actor, packet])
        changes = self.db.total_changes
        version = tuple(self.db.execute('PRAGMA data_version').fetchone())
        try:
            result = post_call.project(self.db, actor, packet)
        finally:
            self.assertEqual(encoded([actor, packet]), before)
            self.assertEqual(self.db.total_changes, changes, 'Проекция записала данные')
            self.assertEqual(tuple(self.db.execute('PRAGMA data_version').fetchone()), version)
            self.assertFalse(self.db.in_transaction)
        return result

    def result(self, packet):
        projected = self.project(packet)
        self.assertIsInstance(projected, dict)
        self.assertLessEqual({'card', 'facts', 'questions', 'lot_bindings', 'missing', 'complete', 'conflicts'},
                             projected.keys())
        self.assertIsInstance(projected['card'], dict)
        self.assertIsInstance(projected['facts'], dict)
        self.assertIsInstance(projected['questions'], list)
        self.assertIsInstance(projected['lot_bindings'], list)
        self.assertIs(type(projected['complete']), bool)
        self.assertIsNone(projected['card'].get('consent'))
        self.assertIsNone(projected.get('consent'))
        if 'operations' in projected:
            self.assertEqual(projected['operations'], packet['operations'])
        self.assertEqual(encoded(self.project(packet)), encoded(projected))
        self.assertEqual(completion.state(self.db, ACTOR, self.key)['packet'], packet)
        self.assertEqual([r[0] for r in self.db.execute('SELECT tool_call_id FROM operation_calls')],
                         packet['tool_refs'])
        self.assertEqual([r[0] for r in self.db.execute('SELECT job_id FROM attempt_jobs')], [packet['job_id']])
        return projected

    def test_contact(self):
        for product in (None, 'овёс'):
            with self.subTest(product=product):
                self.check_contact(product)

    def check_contact(self, product):
        schema = agro_schema()
        schema['fields'].extend(dict(key=k, type='string', required_for_completion=True)
                                for k in ('enterprise', 'phone', 'timezone'))
        self.start(schema, dict(offers=[]))
        strangers = (dict(ACTOR, campaign_id='other'), dict(ACTOR, owner_id='other'))
        for actor in strangers:
            self.assertNotIn(self.cid, self.upload(actor, 'Соседняя компания')['contact_ids'])
        with closing(ImportStore(self.path, now)) as store:
            other, = store.select_contacts(ACTOR, 'other-run', [self.cid])
            self.assertEqual((other['status'], other['job_id']), ('already_active', self.key['job_id']))
        final = self.cite('U1', product or 'На складе сейчас пусто')
        if product:
            self.state, item = bind_lot(self.state, table_key='offers', source=final, fragment_id='grain')
            self.observe('product', product, final, table_key='offers', item_id=item, fragment_id='grain')
        packet = self.take(final)
        row = self.receipt['rows'][1]
        projected = self.result(packet)
        if product:
            lot, = projected['card']['offers']
            self.assertEqual((lot['item_id'], lot['product']), (item, product))
            self.assertEqual(projected['facts'][f'offers/{item}/product']['source'], final)
            self.assertCountEqual(projected['missing'], [f'offers/{item}/{key}' for key in
                                                         ('volume', 'price', 'vat', 'quality', 'shipment')])
        else:
            self.assertEqual(projected['card']['offers'], [])
            self.assertFalse(projected['missing'])
        self.assertIs(projected['complete'], product is None)
        self.assertFalse(projected['conflicts'])
        for field in ('enterprise', 'phone', 'timezone'):
            self.assertEqual(projected['card'][field], row[field])
            fact = projected['facts'][field]
            self.assertEqual(fact['value'], row[field])
            link = encoded(fact['source'])
            self.assertIn(self.receipt['import_id'], link)
            self.assertRegex(link.replace(self.receipt['import_id'], ''), rf"(?<!\d){row['row_number']}(?!\d)")
        self.assertNotIn('Соседняя компания', encoded(projected))
        for actor in strangers:
            with self.subTest(actor=actor):
                try:
                    denied = self.project(packet, actor)
                except (ValueError, PermissionError):
                    continue
                self.assertFalse(denied and (denied.get('card') or denied.get('facts')))
                self.assertNotIn(COMPANY, encoded(denied))
        self.assertEqual(self.result(packet), projected)

    def test_omission_and_withdrawal(self):
        for change, sparse in (('omitted', True), ('withdrawn', True), ('withdrawn', False), ('renewed', True)):
            with self.subTest(change=change, sparse=sparse):
                draft = dict(offers=[dict(item_id='B')]) if sparse else None
                self.start(agro_schema(), dict(offers=[W, B]), prior_prices=True, draft=draft)
                last = self.cite('U1', 'Других условий нет')
                if change != 'omitted':
                    last = self.cite('U2', 'Отзываю цену по B')
                    self.observe('price', None, last, kind='unknown', reason='withdrawn',
                                 table_key='offers', item_id='B')
                if change == 'renewed':
                    last = self.price('B', 13200, 'U3', 'U4')
                packet = self.take(last)
                projected = self.result(packet)
                expected = {'omitted': 12500, 'withdrawn': None, 'renewed': 13200}[change]
                self.assertEqual(by_id(projected['card']['offers']), {'W': W, 'B': dict(B, price=expected)})
                self.assertFalse(projected['conflicts'])
                path = 'offers/B/price'
                fact = projected['facts'][path]
                old = self.base['facts'][path]
                self.assertEqual(fact['value'], expected)
                self.assertEqual(projected['missing'], [path] if expected is None else [])
                self.assertIs(projected['complete'], expected is not None)
                if change == 'omitted':
                    self.assertEqual(fact['source'], old['source'])
                else:
                    self.assertEqual([f['source'] for f in fact['history'] if f['value'] == 12500], [old['source']])
                    if change == 'withdrawn':
                        self.assertEqual((fact['reason'], fact['source']), ('withdrawn', last))
                    else:
                        self.assertEqual(fact['source']['answer'], last)

    def test_e18(self):
        for reverse, separate_request in ((False, False), (True, False), (True, True)):
            with self.subTest(reverse=reverse, separate_request=separate_request):
                schema = agro_schema()
                schema['fields'].append(dict(key='delivery_rates', type='array<object>',
                                             fields=[dict(key='price', type='number')]))
                self.start(schema, dict(offers=[], delivery_rates=[dict(item_id='P1', price=650)]))
                mentions = []
                for quality, amount in [('фуражный', 12000), ('пивоваренный', 14000)]:
                    fragment = self.cite('U1', f'{quality} ячмень {amount} ₽/т')
                    self.state, item = bind_lot(self.state, table_key='offers', source=fragment, fragment_id=quality)
                    mentions.append((item, quality, amount, fragment))
                first, second = [m[0] for m in mentions]
                self.assertNotEqual(first, second)
                assent = self.cite('U2', 'Верно')
                for item, quality, amount, source in mentions[::-1] if reverse else mentions:
                    address = dict(table_key='offers', item_id=item, fragment_id=quality)
                    self.observe('product', 'ячмень', dict(source, quote='ячмень'), **address)
                    self.observe('quality', quality, dict(source, quote=quality), **address)
                    self.price(item, amount, 'U1', 'U2', source=dict(source, quote=f'{amount} ₽/т'),
                               answer=assent, fragment_id=quality)
                tariff = self.cite('U3', '700 ₽/т')
                self.state, rate_id = bind_lot(self.state, table_key='delivery_rates', source=tariff, fragment_id='rate')
                self.assertEqual(rate_id, second)
                self.price(rate_id, 700, 'U3', 'U3a', table='delivery_rates', source=tariff, fragment_id='rate')
                original = deepcopy(self.state['facts'])
                final = self.price(second, 14500, 'U4', 'U5')
                if separate_request:
                    final = self.cite('U6', 'Оформляйте заявку по пивоваренному')
                packet = self.take(final)
                self.assertEqual(packet['operations'], [])
                projected = self.result(packet)
                self.assertFalse(projected['conflicts'])
                self.assertCountEqual(projected['lot_bindings'], self.state['lot_bindings'])
                self.assertIs(projected['complete'], False)
                self.assertCountEqual(projected['missing'], [f'offers/{i}/{f}' for i in (first, second)
                                                            for f in ('volume', 'shipment', 'vat')])
                rows = by_id(projected['card']['offers'])
                self.assertEqual(set(rows), {first, second})
                self.assertEqual([(rows[i]['product'], rows[i]['quality'], rows[i]['price']) for i in (first, second)],
                                 [('ячмень', 'фуражный', 12000), ('ячмень', 'пивоваренный', 14500)])
                self.assertEqual(by_id(projected['card']['delivery_rates'])[rate_id]['price'], 700)
                target = f'offers/{second}/price'
                for path, old in original.items():
                    actual = projected['facts'][path]
                    if path != target:
                        self.assertEqual((actual['value'], actual['source']), (old['value'], old['source']))
                self.check_price(projected, target, 14500, 'U4', 'U5', original[target])

    def check_price(self, projected, path, value, turn, assent, old):
        fact = projected['facts'][path]
        self.assertEqual((fact['confirmation'], fact['value'], fact['unit']), ('confirmed', value, '₽/т'))
        source = fact['source']
        self.assertEqual((source['statement']['turn_id'], source['answer']['turn_id']), (turn, assent))
        self.assertEqual(source, self.state['facts'][path]['source'])
        self.assertEqual([(h['value'], h['unit'], h['source']) for h in fact['history']],
                         [(old['value'], old['unit'], old['source'])])

    def test_unconfirmed(self):
        for evidence in ('ambiguous', 'candidate', 'empty_draft', 'priced_draft', 'interrupted', 'confirmed'):
            with self.subTest(evidence=evidence):
                other = dict(W, product='ячмень', quality='пивоваренный')
                draft = None
                if evidence in ('empty_draft', 'priced_draft'):
                    draft = dict(offers=[dict(item_id='B')])
                    if evidence == 'priced_draft':
                        draft['offers'][0]['price'] = 14500
                self.start(agro_schema(), dict(offers=[other, B]), prior_prices=True, draft=draft)
                item = None if evidence == 'ambiguous' else 'B'
                source = self.cite('U4', 'Ячмень 14500 ₽/т' if item is None else 'B, цена 14500 ₽/т')
                event = self.observe('price', 14500, source, unit='₽/т', kind='candidate',
                                     table_key='offers', item_id=item)
                last = source
                if evidence == 'interrupted':
                    link = self.ask('offers', item, 'price', source, 'B, цена 14500 ₽/т?', interrupted=True)
                    self.observe('price', None, link, table_key='offers', item_id=item,
                                 kind='unknown', reason='playback_aborted', **link)
                if evidence == 'confirmed':
                    last = self.price(item, 14500, 'U4', 'U5', source=source)
                projected = self.result(self.take(last))
                rows = by_id(projected['card']['offers'])
                self.assertEqual(rows['W'], other)
                path = 'offers/B/price'
                if evidence == 'confirmed':
                    self.assertEqual(rows['B'], dict(B, price=14500))
                    self.check_price(projected, path, 14500, 'U4', 'U5', self.base['facts'][path])
                else:
                    self.assertEqual(rows['B'], B)
                    self.assertEqual(projected['facts'][path]['source'], self.base['facts'][path]['source'])
                    self.assertFalse(projected['facts'][path]['history'])
                if item is None:
                    self.assertTrue(any(q.get('item_id') is None and q['table_key'] == 'offers'
                                        and q['field'] == 'price' and q['status'] == 'planned'
                                        and q.get('event_id') == event['event_id'] for q in projected['questions']))

    def request(self, confirmation):
        # До входа Post-Call — только локальные prepare и выдача права отправки.
        with closing(KnowledgeStore(self.path)) as kb:
            hits = kb.search('-17', manager_id='buyer', manager_version=self.versions['buyer'],
                             campaign_id='grain', campaign_version=self.versions['grain'],
                             commercial=True, source_id='rates')
        ref, _ = knowledge_reference(hits, 'Цена B-17 в июне?', True, binding=bound_address(dict(resource='B-17')))
        fact = self.state['facts']['offers/B/price']
        delta = dict(before=fact['history'][-1]['value'], value=fact['value'], unit=fact['unit'],
                     confirmation=confirmation)
        data = dict(topic_id='order', tool_id='request', address=dict(table_key='offers', item_id='B', field='price'),
                    reference=ref, resource=ref['resource'], inputs=dict(article=ref['resource'], rate=fact['value']),
                    terms=dict(period=ref['period'], unit=ref['unit']), card_version=self.base['version'], delta=delta)
        proposal = dict(data, delivery='playback_done', response_id='R8', turn_id=confirmation['turn_id'],
                        revision=confirmation['revision'])
        final = self.cite('U9', 'Оформляйте')
        data['consent'] = dict(proposal=proposal, final=final)
        cmd = dict(scope=dict(SCOPE, attempt_id=self.key['attempt_id']), command_id=uuid4().hex, kind='prepare',
                   occurred_at=now(), expected_version=0, cause_id=proposal['response_id'], payload=data)
        ops = OperationStore(self.db)
        prepared = ops.prepare(ACTOR, cmd)
        self.assertEqual(prepared['state'], 'prepared', prepared)
        rights = dict(ACTOR, blocked=False, skills=self.cfg['profile']['skills'], tools=self.cfg['blocks']['actions']['tools'])
        sent = ops.claim(ACTOR, prepared['idempotency_key'], live=rights, current=data)
        self.assertEqual(sent['state'], 'sent', sent)
        return final, sent['tool_call_id']

    def edit(self, field):
        # Отдельный писатель правит ровно один реквизит актуальной карточки.
        # Правка оператора — вход проверки слияния, не доработка пакета.
        with closing(connect(self.path)) as writer, writer:
            begin_write(writer)
            run, raw = writer.execute('SELECT run,card FROM attempt_cards WHERE contact_id=?', (self.cid,)).fetchone()
            card = json.loads(raw)
            item = 'W' if field == 'other' else 'B'
            row = by_id(card['offers'])[item]
            path = f'offers/{item}/price'
            if field == 'reorder':
                card['offers'].reverse()
            elif field == 'tariff':
                by_id(card['delivery_rates'])['B']['price'] = 730
            elif field == 'product':
                row['product'] = 'овёс'
            else:
                current = card['facts'][path]
                if field == 'unit':
                    current['unit'] = '₽/кг'
                else:
                    current['value'] = row['price'] = 15700 if field == 'other' else 12800
                current['source'] = dict(operator='reviewer', edit_id=uuid4().hex, edited_at=now())
            card['card_version'] += 1
            updated = writer.execute('''UPDATE attempt_cards SET card=? WHERE run=? AND contact_id=? AND card=?''',
                                     (encoded(card), run, self.cid, raw))
            self.assertEqual(updated.rowcount, 1)
        return card

    def test_e17_merge(self):
        for edit, order, before_capture in [(None, False, False), (None, True, False),
                                            ('other', False, False), ('tariff', False, False),
                                            ('reorder', False, False), ('price', False, False),
                                            ('unit', False, False), ('unit', False, True),
                                            ('product', False, False)]:
            with self.subTest(edit=edit, order=order, before_capture=before_capture):
                schema = agro_schema()
                schema['fields'].extend([dict(key='article', type='string'), dict(key='rate', type='number'),
                                         dict(key='delivery_rates', type='array<object>',
                                              fields=[dict(key='price', type='number')])])
                self.start(schema, dict(offers=[W, B], delivery_rates=[dict(item_id='B', price=700)]),
                           prior_prices=True, order=True)
                last = self.price('B', 13000, 'U7', 'U8', revision=2)
                if order:
                    last, tool_id = self.request(last)
                # Та же версия 6 у двух ветвей не означает равенства их полей.
                if before_capture:
                    current = self.edit(edit)
                packet = self.take(last)
                if edit and not before_capture:
                    current = self.edit(edit)
                self.assertEqual(packet['tool_refs'], [tool_id] if order else [])
                if order:
                    self.assertEqual(packet['operations'][0]['state'], 'unknown')
                projected = self.result(packet)
                rows = by_id(projected['card']['offers'])
                self.assertEqual(set(rows), {'W', 'B'})
                self.assertEqual(rows['W'], dict(W, price=15700) if edit == 'other' else W)
                self.assertEqual(projected['card']['delivery_rates'],
                                 [dict(item_id='B', price=730 if edit == 'tariff' else 700)])
                w_path, path = 'offers/W/price', 'offers/B/price'
                w = current['facts'][w_path] if edit == 'other' else self.base['facts'][w_path]
                self.assertEqual(projected['facts'][w_path]['source'], w['source'])
                if edit in (None, 'other', 'reorder', 'tariff'):
                    self.assertFalse(projected['conflicts'])
                    self.assertIs(projected['complete'], True)
                    self.assertEqual(rows['B'], dict(B, price=13000))
                    self.check_price(projected, path, 13000, 'U7', 'U8', self.base['facts'][path])
                else:
                    self.assertEqual(rows['B'], by_id(current['offers'])['B'])
                    actual = projected['facts'][path]
                    for key in ('value', 'unit', 'source'):
                        self.assertEqual(actual[key], current['facts'][path][key])
                    conflicts = projected['conflicts']
                    self.assertTrue(conflicts)
                    if path not in encoded(conflicts):
                        for key in ('offers', 'B', 'price'):
                            self.assertIn(encoded(key), encoded(conflicts))
                    values = data_values(conflicts)
                    for value in (13000, '₽/т', {'unit': '₽/кг', 'price': 12800, 'product': 'овёс'}[edit]):
                        self.assertIn(value, values)

    def test_rental(self):
        for field in ('days', 'period_days'):
            for case in ('zero', 'unknown', 'bad_enum', 'no_zone', 'bool_days'):
                with self.subTest(field=field, case=case):
                    columns = [dict(key='model', type='string', required_for_completion=True),
                               dict(key=field, type='number', required_for_completion=True, label='Срок'),
                               dict(key='pickup', type='datetime', required_for_completion=True),
                               dict(key='level', type='enum', options=['А', 'Б'], required_for_completion=True),
                               dict(key='detail', type='string', ask_in_call=True)]
                    schema = dict(fields=[dict(key='delivery_needed', type='boolean', required_for_completion=True),
                                          dict(key='rentals', type='array<object>', fields=columns),
                                          dict(key='extras', type='array<object>', fields=[])])
                    self.start(schema, dict(rentals=[], extras=[]))
                    self.observe('delivery_needed', False, self.cite('D', 'Нет'))
                    ids = []
                    for index, model in enumerate(('Т-6', 'Т-60')):
                        source = self.cite('M' + str(index), model)
                        self.state, item = bind_lot(self.state, table_key='rentals', source=source, fragment_id=model)
                        ids.append(item)
                        address = dict(table_key='rentals', item_id=item)
                        if index:
                            before = encoded(self.state)
                            for bad in ([], ''):
                                with self.subTest(model=bad), self.assertRaises(ValueError):
                                    self.observe('model', bad, source, **address)
                                self.assertEqual(encoded(self.state), before)
                        self.observe('model', model, source, fragment_id=model, **address)
                        level = 'В' if index and case == 'bad_enum' else 'А'
                        self.observe('level', level, self.cite('L' + str(index), level), **address)
                        pickup = '2027-02-14T16:00:00' + ('' if index and case == 'no_zone' else '+03:00')
                        self.observe('pickup', pickup, self.cite('T' + str(index), pickup), **address)
                        if index and case == 'unknown':
                            final = self.cite('S1', 'Не знаю')
                            self.observe(field, None, final, kind='unknown', reason='not_known', **address)
                        else:
                            value = 3 if not index else (False if case == 'bool_days' else 0)
                            final = self.cite('S' + str(index), 'Нет' if value is False else str(value))
                            self.observe(field, value, final, **address)
                    packet = self.take(final)
                    if case in ('bad_enum', 'no_zone', 'bool_days'):
                        with self.assertRaises(ValueError):
                            validate_card(self.schema, self.state['card'])
                        try:
                            rejected = self.project(packet)
                        except ValueError:
                            continue
                        self.assertFalse(rejected.get('complete'))
                        self.assertTrue(rejected.get('conflicts') or rejected.get('missing') or rejected.get('reason'))
                        if rejected.get('card'):
                            validate_card(self.schema, rejected['card'])
                        continue
                    new_schema = deepcopy(schema)
                    other = 'period_days' if field == 'days' else 'days'
                    new_schema['fields'][1]['fields'][1]['key'] = other
                    later = self.publish(new_schema, 1, {f'rentals/{field}': f'rentals/{other}'})
                    self.assertNotEqual(later['snapshot_id'], packet['snapshot_id'])
                    projected = self.result(packet)
                    self.assertFalse(projected['conflicts'])
                    card = projected['card']
                    self.assertIs(card['delivery_needed'], False)
                    self.assertIs(projected['facts']['delivery_needed']['value'], False)
                    self.assertEqual(card['extras'], [])
                    self.assertNotIn('offers', card)
                    rows = by_id(card['rentals'])
                    self.assertEqual(set(rows), set(ids))
                    self.assertEqual(rows[ids[0]][field], 3)
                    second = rows[ids[1]]
                    self.assertEqual(second['model'], 'Т-60')
                    self.assertEqual((second['level'], second['pickup']), ('А', '2027-02-14T16:00:00+03:00'))
                    self.assertNotIn(other, second)
                    path = f'rentals/{ids[1]}/{field}'
                    self.assertEqual(projected['missing'], [path] if case == 'unknown' else [])
                    self.assertIs(projected['complete'], case == 'zero')
                    self.assertEqual(projected['facts'][path]['source'], final)
                    if case == 'zero':
                        self.assertIs(type(second[field]), int)
                        self.assertEqual(second[field], 0)
                        self.assertIs(type(projected['facts'][path]['value']), int)
                        self.assertEqual(projected['facts'][path]['value'], 0)
                    else:
                        self.assertIsNone(second[field])
                        self.assertEqual(projected['facts'][path]['reason'], 'not_known')

    def test_incomplete(self):
        for failures, neighbor in ((0, False), (1, False), (1, True), (2, False)):
            with self.subTest(failures=failures, neighbor=neighbor):
                rows = [dict(W, item_id='P1'), dict(B, item_id='P2', vat=None)]
                self.start(agro_schema(), dict(offers=rows))
                last = self.cite('U1', 'Ячмень')
                if neighbor:
                    # Несостоявшаяся поправка НДС первой партии не относится ко второй.
                    link = self.ask('offers', 'P1', 'vat', last, 'P1, НДС включён?')
                    last = self.cite('NW', 'Не знаю')
                    self.observe('vat', None, last, kind='unknown', reason='unknown_answer',
                                 table_key='offers', item_id='P1', **link)
                outcomes = []
                for n in range(3):
                    interrupted = failures == 0 or failures == 1 and n == 2
                    link = self.ask('offers', 'P2', 'vat', last, 'P2, НДС включён?',
                                    kind='clarification' if n else 'base', interrupted=interrupted)
                    if not interrupted:
                        last = self.cite('N' + str(n), 'Не знаю')
                    event = self.observe('vat', None, link if interrupted else last, kind='unknown',
                                         reason='playback_aborted' if interrupted else 'unknown_answer',
                                         table_key='offers', item_id='P2', **link)
                    self.state = apply_fact(self.state, event, questions=self.questions)
                    outcomes.append((link['question_id'], 'interrupted' if interrupted else 'failed'))
                    if interrupted:
                        break
                projected = self.result(self.take(last))
                self.assertEqual(by_id(projected['card']['offers']), by_id(rows))
                path = 'offers/P2/vat'
                self.assertEqual(projected['missing'], [path])
                self.assertIs(projected['complete'], False)
                self.assertFalse(projected['conflicts'])
                fact = projected['facts'][path]
                self.assertIsNone(fact['value'])
                self.assertEqual((fact['confirmation'], fact['clarifications']), ('unknown', failures))
                self.assertEqual((fact['reason'], fact['source']), (event['reason'], event['source']))
                records = [q for q in projected['questions'] if q.get('outcome') and q.get('item_id') == 'P2']
                self.assertEqual([q['outcome'] for q in projected['questions'] if q.get('outcome')
                                  and q.get('item_id') == 'P1'], ['failed'] if neighbor else [])
                self.assertCountEqual([(q['question_id'], q['outcome']) for q in records], outcomes)
                for q in records:
                    self.assertEqual((q['table_key'], q['item_id'], q['field']), ('offers', 'P2', 'vat'))
                    self.assertEqual(q['attempt_id'], self.key['attempt_id'])
                    if q['outcome'] == 'interrupted':
                        self.assertIsNone(q['answer'])
                        self.assertEqual((q['response_id'], q['generation']), (link['response_id'], link['generation']))
