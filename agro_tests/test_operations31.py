"""31. Локальная часть T-CORE-07. Имена после test_operations31. в 01-plan:21–41.

01 R-037 ARCH1,5                  Routes.test_campaign_declaration
02 R-037 ARCH2,3                  Routes.test_preview_and_bad_field
03 R-039                          Routes.test_bound_rows, Routes.test_hours, Ledger.test_consent
04 R-039 ARCH6                    Ledger.test_consent
05 R-037/039/081 ARCH4,7,8 PRD13 FAIL2  Ledger.test_gate, Ledger.test_end_before_claim
06 R-081 ARCH9,12 QA5             Routes.test_post, Ledger.test_full_input
07 R-081 M-23 ARCH10,11,13 FAIL1 PRD11 QA3  Ledger.test_one_ticket
08 R-084 M-23 ARCH20 PRD15 FAIL7 QA2   Proof.test_binding
09 R-084 PRD14,17 FAIL6 QA12      Proof.test_result_id
10 R-084 FAIL4,5                  Ledger.test_deadline (только истечение)
11 R-081/084 ARCH14 FAIL3,8 QA6   Ledger.test_deadline
12 R-081 ARCH15 PRD12 FAIL9,10    Ledger.test_no_retry_permit
13 R-082 PRD1–3 FAIL12 QA7,8      Ledger.test_no_retry_permit
14 R-082/083 PRD4,7,8             Routes.test_new_options, Ledger.test_no_replacement
15 R-083 ARCH16 PRD9,10 FAIL13 QA9  Ledger.test_no_replacement
16 R-082/083 PRD5,6 FAIL14 QA10   Routes.test_new_options, Ledger.test_no_replacement
17 R-084 PRD16 FAIL11 QA11        Proof.test_two_results
18 M-23 ARCH17–19 FAIL20 QA4,16   Ledger.test_origin, Ledger.test_deadline
19 M-23/26 ARCH21,22 PRD19 QA1,18–20 Ledger.test_isolation, Proof.test_crossed
20 M-26 R-084 FAIL15–17,19 QA13,15 Ledger.test_gate, Ledger.test_end_before_claim, Ledger.test_isolation
21 M-26 PRD18 FAIL18 QA14         Proof.test_crossed, Ledger.test_isolation

01–17: AC-F-12; 07,15,19–20: AC-MP-15; 18–19: AC-MP-17; 20–21: VA-05.
Границы: нет вызова линии, модели, сети, озвучивания или ответов поставщика.
В частности, 13–16 проверяют запрет замены БЕЗ доказательства и чтение БЗ,
не получение 409. Proof — чистая сверка локальных транзакций, не WriteSession.
"""

import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

from agrobot.drafts import DraftStore
from agrobot.knowledge import KnowledgeStore
from agrobot.publication import PublicationStore
from agrobot.read_references import compatible, knowledge_reference
from agrobot.registry import PhoneRegistry
from agrobot.resources import bind, reserve
from agrobot.schema import validate_card
from agrobot.storage import connect
from agrobot.tools import authorize_tool, available_tools, preview_tool


OWNER = 'tenant-31'
MANAGER = 'purchasing'
HEADER = 'resource,period,unit,price,stock,slot'
ROW = 'K-7,май,₽/т,13000,5,10:00'
NEIGHBOR = 'K-8,июнь,USD/т,13000,7,11:00'


def utc_now():
    return datetime.now(UTC).isoformat()


def encoded(data):
    # В Python False == 0. Для проверки сохранённого входа это разные значения.
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)


def catalog(*lines):
    return [dict(id='rates', format='csv', commercial=True,
                 content='\n'.join((HEADER, *lines)))]


def tool_for(cid, *, kind='webhook', selector='sku', mode='write'):
    write = mode == 'write'
    paths = dict(status='result.phase')
    if write:
        paths['external_id'] = 'result.booking.number'
    return dict(id='book', skill='booking', kind=kind, mode=mode, method='POST',
                url=f'https://{cid.lower()}.invalid/book', secret_ref='access-' + cid,
                inputs=[selector, 'price', 'slot', 'discount', 'pickup'],
                params=dict(resource=selector, amount='price', at='slot'),
                result_paths=paths, success_status='reserved', consent_required=write,
                retry_policy='same_key' if write else 'none',
                idempotency_header='X-Reservation-Key' if write else None,
                conflict_policy='reconfirm')


def blocks_for(tool):
    columns = [dict(key=name, type='string') for name in ('sku', 'article', 'slot')]
    columns.extend([dict(key='price', type='number'), dict(key='discount', type='number'),
                    dict(key='pickup', type='boolean')])
    columns.extend(dict(key=table, type='array<object>', fields=[dict(key='price', type='number')])
                   for table in ('offers', 'fees'))
    return dict(dialogue=dict(role='Закупка', goal='Заявка', script='Уточнить условия',
                              branches={}, objections={}, knowledge_base='rates', source_id='rates'),
                schema=dict(fields=columns), funnel=dict(stages=['Открыта']),
                actions=dict(tools=[dict(skill='booking'), tool]), delivery=dict(did='D31'))


def open_area(self, *, kind='webhook', selector='sku'):
    folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
    self.path = Path(folder) / 'local.sqlite'
    self.db = self.enterContext(closing(connect(self.path)))
    self.kb = self.enterContext(closing(KnowledgeStore(self.path)))
    self.pub = self.enterContext(closing(PublicationStore(self.path)))
    self.registry = self.enterContext(closing(PhoneRegistry(self.path)))
    # Реальное местное время должно попадать внутрь рабочего окна даже в 23:59 UTC.
    zone = 'UTC' if datetime.now(UTC).hour < 22 else 'Europe/Moscow'
    profile = dict(identity=dict(name='Кира', organization='Склад', position='Закупщик'),
                   role='Менеджер', language='ru', voice='local', timezone=zone,
                   skills=['booking'], knowledge_base='', dids=['D31'], limit=4)
    versions = {MANAGER: self.kb.publish('manager', MANAGER, 0, [])}
    with closing(DraftStore(self.path)) as drafts:
        manager = drafts.create_manager(OWNER, MANAGER, profile)
        changes = dict(managers={MANAGER: dict(expected_version=0, profile=manager['profile'])},
                       campaigns={})
        for cid in ('C1', 'C2'):
            versions[cid] = self.kb.publish('campaign', cid, 0, catalog(ROW, NEIGHBOR))
            spec = tool_for(cid, kind=kind, selector=selector)
            draft = drafts.create_campaign(OWNER, cid, MANAGER, blocks_for(spec))
            changes['campaigns'][cid] = dict(expected_version=0, manager_id=draft['manager_id'],
                                             blocks=draft['blocks'])
    self.rights = dict(skills=['booking'], dids=['D31'], kb_versions=versions, blocked=False)
    preview = self.pub.preview(OWNER, changes, self.rights)
    self.assertEqual(preview['errors'], [])
    receipt = self.pub.publish(OWNER, uuid4().hex, preview['token'], self.rights)
    self.assertEqual(receipt['status'], 'config_published')
    self.snapshots = {}
    for cid in changes['campaigns']:
        reservation = self.pub.reserve(OWNER, cid, self.rights)
        snap = self.pub.confirm(reservation, self.rights)
        self.assertEqual(snap['campaign_id'], cid)
        self.snapshots[cid] = snap


def find_rate(kb, snap, query, text):
    mid, cid = snap['manager_id'], snap['campaign_id']
    versions = snap['kb_versions']
    hits = kb.search(query.split()[0], manager_id=mid, manager_version=versions[mid],
                     campaign_id=cid, campaign_version=versions[cid], commercial=True,
                     source_id=snap['source_id'])
    return knowledge_reference(hits, text, True, query)


def live_tools(pub, cid):
    view = pub.current(OWNER, cid)
    return dict(campaign_id=cid, skills=view['profile']['skills'],
                tools=view['blocks']['actions']['tools'], blocked=False)


class Routes(unittest.TestCase):
    def setUp(self):
        open_area(self)

    def test_campaign_declaration(self):
        inputs = dict(sku='K-7', price=13000, slot='10:00', discount=0, pickup=False)
        first = live_tools(self.pub, 'C1')
        second = live_tools(self.pub, 'C2')
        selected, = available_tools(first['skills'], first['tools'])
        self.assertEqual(selected, tool_for('C1'))
        key = uuid4().hex
        for reason, live in [('skill_only', dict(first, tools=first['tools'][:1])),
                             ('no_skill', dict(first, skills=[])), ('other_campaign', second)]:
            with self.subTest(reason=reason):
                self.assertNotIn(selected, available_tools(live['skills'], live['tools']))
                with self.assertRaisesRegex(ValueError, 'skill|деклараци'):
                    authorize_tool(selected, live['skills'], live['tools'], inputs,
                                   consent=True, idempotency_key=key)
        for live in (second, first):
            with self.subTest(campaign=live['campaign_id']):
                own, = available_tools(live['skills'], live['tools'])
                req = authorize_tool(own, live['skills'], live['tools'], inputs,
                                     consent=True, idempotency_key=uuid4().hex)
                self.assertEqual(req['url'], tool_for(live['campaign_id'])['url'])
                self.assertNotIn('secret_ref', encoded(req))
                self.assertNotIn(own['secret_ref'], encoded(req))

    def test_preview_and_bad_field(self):
        before = self.pub.current(OWNER, 'C1')
        # Смотрим все таблицы реальной БД, включая добавляемые на 31-м этапе.
        tables = [row[0] for row in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name != 'publication_previews'")]
        state = {name: list(map(tuple, self.db.execute(f'SELECT * FROM "{name}"'))) for name in tables}
        for field in ('article', 'not_a_field'):
            with self.subTest(selector=field):
                tool = tool_for('C1', selector=field)
                edits = dict(managers={}, campaigns={'C1': dict(expected_version=before['config_version'],
                             manager_id=MANAGER, blocks=blocks_for(tool))})
                check = self.pub.preview(OWNER, edits, self.rights)
                if field == 'article':
                    self.assertEqual(check['errors'], [])
                    self.assertTrue(check['token'])
                    own, = available_tools(self.rights['skills'],
                                           check['effective']['C1']['blocks']['actions']['tools'])
                    view = preview_tool(own, dict(article='K-8', price=13000, slot='11:00',
                                                  discount=0, pickup=False))
                    self.assertEqual(view, dict(method='POST', url=tool['url'],
                                                params=dict(resource='K-8', amount=13000, at='11:00')))
                else:
                    self.assertIsNone(check['token'])
                    error, = check['errors']
                    self.assertEqual(error['campaign_id'], 'C1')
                    self.assertIn('actions.tools.inputs', error['field'])
                self.assertEqual(self.pub.current(OWNER, 'C1'), before)
                for name in tables:
                    self.assertEqual(list(map(tuple, self.db.execute(f'SELECT * FROM "{name}"'))),
                                     state[name], name)

    def test_post(self):
        for kind in ('rest', 'webhook'):
            for field, sku in (('sku', 'K-7'), ('article', 'K-7'), ('article', 'K-8')):
                for mode in ('read', 'write'):
                    with self.subTest(kind=kind, field=field, sku=sku, mode=mode):
                        tool = tool_for('C1', kind=kind, selector=field, mode=mode)
                        inputs = {field: sku, 'price': 13000, 'slot': '10:00', 'discount': 0, 'pickup': False}
                        validated = validate_card(blocks_for(tool)['schema'], inputs)['card']
                        key = uuid4().hex
                        request = authorize_tool(tool, ['booking'], [tool], validated,
                                                 consent=True, idempotency_key=key)
                        expected = dict(method='POST', url=tool['url'],
                                        params=dict(resource=sku, amount=13000, at='10:00'))
                        if mode == 'write':
                            expected['headers'] = {'X-Reservation-Key': key}
                            for assent in (False, None, 1, 'да'):
                                with self.subTest(consent=assent), self.assertRaisesRegex(ValueError, 'consent'):
                                    authorize_tool(tool, ['booking'], [tool], validated,
                                                   consent=assent, idempotency_key=key)
                            for bad in (None, '', '  ', [key], False):
                                with self.subTest(invalid_key=bad), self.assertRaises(ValueError):
                                    authorize_tool(tool, ['booking'], [tool], validated,
                                                   consent=True, idempotency_key=bad)
                        self.assertEqual(request, expected)

    def test_bound_rows(self):
        cases = [('K-7', 'K-8', 'т'), ('705', '809', 'час'), ('K-7', 'K-7', 'смена')]
        for left, right, measure in cases:
            rows = [f'{left},май,EUR/{measure},42,0,10:00', f'{right},июнь,USD/{measure},42,7,11:00']
            labels = [f'для {left} за май в EUR', f'для {right} за июнь в USD']
            for inverse in (False, True):
                version = self.kb.publish('campaign', 'C1', self.rights['kb_versions']['C1'],
                                          catalog(*(rows[::-1] if inverse else rows)))
                self.rights['kb_versions']['C1'] = version
                snap = self.pub.confirm(self.pub.reserve(OWNER, 'C1', self.rights), self.rights)
                for order in (labels, labels[::-1]):
                    text = 'Сравните цены ' + ' и '.join(order)
                    for i, line in enumerate(rows):
                        sku, period, unit, price, stock, slot = line.split(',')
                        with self.subTest(text=text, sku=sku, period=period, inverse=inverse):
                            ref, phrase = find_rate(self.kb, snap, f'{sku} {period}', text)
                            self.assertEqual((ref['owner_id'], ref['document_id'], ref['version']),
                                             ('C1', 'rates', version))
                            self.assertEqual((phrase, ref['fragment'], ref['locator']),
                                             (line, line, f'row:{3 - i if inverse else 2 + i}'))
                            self.assertEqual((ref['resource'], ref['period'], ref['unit'], ref['price'],
                                              ref['stock'], ref['slot']), (sku, period, unit, price, stock, slot))
                            if left != right:
                                wrong = 'июнь' if i == 0 else 'май'
                                with self.assertRaises(ValueError):
                                    find_rate(self.kb, snap, f'{sku} {wrong}', text)
                            else:
                                with self.assertRaises(ValueError):
                                    find_rate(self.kb, snap, sku, text)

    def test_new_options(self):
        original = self.snapshots['C1']
        question = 'Цена для K-7 за май?'
        a, _ = find_rate(self.kb, original, 'K-7', question)
        self.assertEqual((a['price'], a['slot'], a['stock']), ('13000', '10:00', '5'))
        for change, line, agrees in (
                ('slot', ROW.replace('10:00', '11:00'), False),
                ('zero', ROW.replace(',5,', ',0,'), False),
                ('absent', ROW.replace(',5,', ',,'), True), ('none', None, None)):
            with self.subTest(change=change):
                docs = catalog(NEIGHBOR, line) if line else catalog(NEIGHBOR)
                self.rights['kb_versions']['C1'] = self.kb.publish(
                    'campaign', 'C1', self.rights['kb_versions']['C1'], docs)
                snap = self.pub.confirm(self.pub.reserve(OWNER, 'C1', self.rights), self.rights)
                neighbor, _ = find_rate(self.kb, snap, 'K-8', 'Цена для K-8 за июнь?')
                self.assertEqual(neighbor['fragment'], NEIGHBOR)
                if line:
                    b, _ = find_rate(self.kb, snap, 'K-7', question)
                    self.assertGreater(b['version'], a['version'])
                    self.assertEqual((b['price'], b['fragment']), (a['price'], line))
                    self.assertIs(compatible(a, [neighbor, b]), agrees)
                    self.assertIs(compatible(b, [a, neighbor]), agrees)
                    if change == 'absent':
                        self.assertNotIn('stock', b)
                    if change == 'slot':
                        self.assertEqual((a['slot'], b['slot']), ('10:00', '11:00'))
                else:
                    with self.assertRaises(ValueError):
                        find_rate(self.kb, snap, 'K-7', question)
                self.assertEqual(find_rate(self.kb, original, 'K-7', question)[0], a)

    def test_hours(self):
        # Условия без цены: в смежной версии поменялся только час открытия склада.
        version = self.rights['kb_versions'][MANAGER]
        times = []
        for hour in ('10:00', '11:00'):
            doc = dict(id='hours', format='markdown', commercial=False,
                       content=f'Склад работает с {hour}.\n\nТерминал работает с 10:00.')
            version = self.kb.publish('manager', MANAGER, version, [doc])
            pair = []
            for subject in ('склад', 'терминал'):
                hits = self.kb.search(subject, manager_id=MANAGER, manager_version=version,
                                      campaign_id='C1', campaign_version=1, source_id='hours')
                ref, text = knowledge_reference(hits, f'Со скольких работает {subject}?', False)
                self.assertEqual((ref['scope'], ref['owner_id'], ref['version']), ('manager', MANAGER, version))
                self.assertEqual(text, doc['content'].split('\n\n')[len(pair)])
                self.assertNotIn('price', ref)
                pair.append(ref)
            times.append(pair)
        (old, adjacent), (new, unchanged) = times
        self.assertTrue(compatible(old, [adjacent, unchanged]))
        self.assertTrue(compatible(unchanged, [old, new, adjacent]))
        self.assertFalse(compatible(old, [adjacent, new]))
        self.assertFalse(compatible(new, [old, unchanged]))


def active_area(self, cid, *, connected=True):
    """Исходные строки попытки для изолированной проверки журнала, не тест ОАТС.

    attempts и dispatch недоступны для прямого прогона. Не создаём ни одной
    строки действий/свидетельств. Снимок, контакт, захват и резерв настоящие.
    """
    snap, db = self.snapshots[cid], self.db
    actor = dict(owner_id=OWNER, campaign_id=cid)
    scope = dict(actor, run_id='run-' + cid, attempt_id=uuid4().hex)
    phone = '+12025550131' if cid == 'C1' else '+12025550132'
    _, contact, _ = self.registry.attach(OWNER, cid, phone)
    jid, rid, line = uuid4().hex, uuid4().hex, uuid4().hex
    started = utc_now()
    delivery = dict(snap['delivery'], days=list(range(1, 8)), window_start='00:00',
                    window_end='23:59', evening_start='18:00')
    limits = dict.fromkeys(('platform', 'compute', 'owner', 'manager', 'campaign', 'did', 'oats'), 4)
    settings = dict(selection=[contact], manager_id=snap['manager_id'], snapshot_id=snap['snapshot_id'],
                    did=snap['did'], delivery=delivery, limit=4, resource_limits=limits, profile_id='local',
                    starts_at=started, attempt_limit=3, pause_minutes=3, busy_minutes=5, no_answer_minutes=9)
    card = dict(activity='active', line='queued', action=None, card_version=5,
                offers=[dict(item_id='B', price=12500)], fees=[dict(item_id='B', price=700)])
    with db:
        db.execute('BEGIN IMMEDIATE')
        run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state,version)
                            VALUES (?,?,?,?,'running',2) RETURNING *''',
                         (OWNER, cid, scope['run_id'], encoded(settings))).fetchone()
        bind(db, run)
        run_pk = run['id']
        db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,?)',
                   (run_pk, contact, encoded(card)))
        db.execute('INSERT INTO active_plans(contact_id,run_id,job_id) VALUES(?,?,?)',
                   (contact, scope['run_id'], jid))
        job = db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                            VALUES(?,?,?,'initial',?,1) RETURNING *''',
                         (run_pk, jid, contact, started)).fetchone()
        self.assertEqual(reserve(db, run, job, rid, datetime.now(UTC)), 'applied')
        held = db.execute('SELECT * FROM reservations WHERE run=? AND reservation_id=?',
                          (run_pk, rid)).fetchone()
        self.assertEqual(json.loads(held['snapshot'])['snapshot_id'], snap['snapshot_id'])
        aid = scope['attempt_id']
        bid = dict(job_id=jid, reservation_id=rid, admission_version=held['admission_version'],
                   claim_version=held['claim_version'], snapshot_id=snap['snapshot_id'],
                   plan_version=job['plan_version'], revision=1)
        at = utc_now()
        dispatch = dict(command_id=uuid4().hex, scope=dict(actor, run_id=scope['run_id']),
                        kind='dispatch', expected_version=held['admission_version'],
                        cause_id=rid, occurred_at=at, payload=bid)
        db.execute('''UPDATE attempt_jobs SET attempt_id=?,state=? WHERE run=? AND job_id=?''',
                   (aid, 'connected' if connected else 'started', run_pk, jid))
        db.execute('''INSERT INTO attempts(attempt_id,run,job_id,contact_id,previous_line,line_id,
                       dispatched_at,started_at,status) VALUES(?,?,?,?,'queued',?,?,?,?)''',
                   (aid, run_pk, jid, contact, line, at, utc_now(), 'answered' if connected else 'dialing'))
        db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,
                       received_at,applied_at,request_key,request,attempt_id,line_id)
                       VALUES(?,?,?,'dispatch','applied',?,?,?,?,?,?,?)''',
                   (uuid4().hex, run_pk, held['admission_version'] + 1, at, utc_now(), utc_now(),
                    'command:' + dispatch['command_id'], encoded(dispatch), aid, line))
        call = None
        if connected:
            call = uuid4().hex
            db.execute('INSERT INTO attempt_calls VALUES(?,?,?,?,?)', (call, run_pk, aid, contact, utc_now()))
        db.execute('UPDATE attempt_runs SET version=?,spent=1 WHERE id=?',
                   (held['admission_version'] + 2 + int(connected), run_pk))
        db.execute('UPDATE active_plans SET spent=1 WHERE contact_id=?', (contact,))
        db.execute("UPDATE attempt_cards SET spent=1,card=json_set(card,'$.line',?) WHERE run=?",
                   ('answered' if connected else 'dialing', run_pk))
    return dict(actor=actor, scope=scope, call_id=call, contact_id=contact, job_id=jid,
                reservation_id=rid, reservation_version=held['admission_version'],
                claim_version=held['claim_version'], plan_version=job['plan_version'],
                start=time.monotonic_ns(), snap=snap)


def proposal(kb, area, *, resource='K-7'):
    """Синтетические входы команды, не вывод ASR или модели. Ссылка — из БЗ целиком."""
    snap = area['snap']
    ref, _ = find_rate(kb, snap, resource, f'Цена для {resource}?')
    tool, = available_tools(snap['profile']['skills'], snap['blocks']['actions']['tools'])
    values = {tool['params']['resource']: ref['resource'], 'price': int(ref['price']),
              'slot': ref['slot'], 'discount': 0, 'pickup': False}
    inputs = validate_card(snap['blocks']['schema'], values)['card']
    address = dict(table_key='offers', item_id='B', field='price')
    fact = dict(turn_id='U8', revision=1, quote='Да, верно',
                time_ms=(time.monotonic_ns() - area['start']) // 1_000_000)
    delta = dict(before=12500, value=inputs['price'], unit=ref['unit'], confirmation=fact)
    terms = dict(period=ref['period'], unit=ref['unit'], slot=ref['slot'])
    offer = dict(response_id=uuid4().hex, turn_id=fact['turn_id'], revision=fact['revision'],
                 delivery='playback_done', address=address, resource=ref['resource'],
                 terms=terms, delta=delta, card_version=5)
    time.sleep(0.002)
    final = dict(turn_id='U9', revision=2, quote='Да, оформите заявку на этих условиях',
                 time_ms=(time.monotonic_ns() - area['start']) // 1_000_000)
    payload = dict(topic_id='order', tool_id=tool['id'], address=address, resource=ref['resource'],
                   card_version=5, inputs=inputs, delta=delta, terms=terms, reference=ref,
                   consent=dict(proposal=deepcopy(offer), final=final))
    return dict(command_id=uuid4().hex, kind='prepare', scope=area['scope'], expected_version=0,
                cause_id=offer['response_id'], occurred_at=utc_now(), payload=payload)


def race(store_type, path, barrier, area, cmd, live, key, *, wait_for_writer=False):
    with closing(store_type(path)) as session:
        barrier.wait(timeout=10)
        if wait_for_writer:
            barrier.wait(timeout=10)
        if key is None:
            return session.prepare(area['actor'], cmd)
        return session.claim(area['actor'], key, live=live, current=cmd['payload'])


def event_value(row, field):
    return row[field] if field in row else row['payload'][field]


class Ledger(unittest.TestCase):
    def setUp(self):
        open_area(self)
        self.area = active_area(self, 'C1')
        self.command = proposal(self.kb, self.area)
        try:
            from agrobot.operations import OperationStore
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.operations':
                raise
            self.fail('Нет agrobot.operations: нужен OperationStore для журнала T-CORE-07')
        self.store_type = OperationStore
        self.sessions = self.enterContext(ExitStack())
        self.reopen()

    def reopen(self):
        self.sessions.close()
        self.store = self.sessions.enter_context(closing(self.store_type(self.path)))

    def rows(self, area, kind):
        log = self.store.events(area['actor'], area['scope'])
        self.assertIsInstance(log, list)
        return [row for row in log if row['kind'] == kind]

    def prepared(self, area, cmd):
        original = deepcopy(cmd)
        receipt = self.store.prepare(area['actor'], cmd)
        self.assertEqual(encoded(cmd), encoded(original))
        self.assertEqual((receipt['outcome'], receipt['state']), ('applied', 'prepared'))
        self.assertFalse(receipt['review'])
        self.assertIn('next', receipt)
        self.assertIsNone(receipt['tool_call_id'])
        self.assertIsNone(receipt['external_id'])
        self.assertFalse(receipt.get('request'))
        key = receipt['idempotency_key']
        self.assertIsInstance(key, str)
        self.assertTrue(key.strip())
        self.assertTrue(receipt['event_id'])
        self.assertNotEqual(key, receipt['event_id'])
        self.assertIs(type(receipt['version']), int)
        row, = self.rows(area, 'operation_prepared')
        self.assertEqual((row['event_id'], event_value(row, 'idempotency_key')),
                         (receipt['event_id'], key))
        self.assertEqual(row['version'], receipt['version'])
        for name, value in cmd['payload'].items():
            self.assertEqual(encoded(event_value(row, name)), encoded(value), name)
        fp = event_value(row, 'input_fingerprint')
        self.assertIsInstance(fp, str)
        self.assertTrue(fp.strip())
        self.assertEqual(self.rows(area, 'operation_sent'), [])
        return key

    def send_claim(self, area, key, cmd):
        live = live_tools(self.pub, area['scope']['campaign_id'])
        sent = self.store.claim(area['actor'], key, live=live, current=cmd['payload'])
        self.check_ticket(area, key, cmd, sent)
        return sent

    def check_ticket(self, area, key, cmd, sent):
        self.assertEqual((sent['state'], sent['idempotency_key']), ('sent', key))
        self.assertTrue(sent['event_id'])
        self.assertNotEqual(sent['event_id'], key)
        tid = sent['tool_call_id']
        self.assertIsInstance(tid, str)
        self.assertTrue(tid.strip())
        self.assertNotIn(tid, (sent['event_id'], key, area['call_id']))
        self.assertIsNone(sent['external_id'])
        req = sent['request']
        self.assertEqual((req['method'], req['url']), ('POST', tool_for(area['scope']['campaign_id'])['url']))
        self.assertEqual(req['headers'], {'X-Reservation-Key': key})
        self.assertEqual(req['params'], dict(resource='K-7', amount=13000, at='10:00'))
        # С другого соединения уже видны K, T и даже не попавшие в params значения.
        with closing(self.store_type(self.path)) as second:
            state = second.get(area['actor'], key)
            self.assertEqual((state['state'], state['tool_call_id'], state['external_id']), ('sent', tid, None))
            events = second.events(area['actor'], area['scope'])
        record, = [e for e in events if e['kind'] == 'operation_sent']
        self.assertEqual(record['event_id'], sent['event_id'])
        prepared, = [e for e in events if e['kind'] == 'operation_prepared']
        self.assertLess(events.index(prepared), events.index(record))
        self.assertNotIn(prepared['event_id'], (tid, sent['event_id']))
        self.assertGreater(sent['version'], prepared['version'])
        self.assertEqual(event_value(record, 'tool_call_id'), tid)
        self.assertEqual(event_value(record, 'idempotency_key'), key)
        self.assertEqual(encoded(event_value(record, 'inputs')), encoded(cmd['payload']['inputs']))
        self.assertEqual(self.rows(area, 'operation_confirmed'), [])

    def test_consent(self):
        area, command = self.area, self.command
        u8 = command['payload']['delta']['confirmation']
        for change in ('fact', 'same_turn', 'no_proposal', 'no_final', 'aborted', 'unknown',
                       'quote', 'type', 'revision', 'earlier', 'table', 'wrong_slot', 'parent',
                       'reference', 'sku_list', 'sku_empty'):
            with self.subTest(change=change):
                bad = deepcopy(command)
                bad['command_id'] = uuid4().hex
                data = bad['payload']
                consent = data['consent']
                if change == 'fact':
                    consent['final'] = u8
                elif change == 'same_turn':
                    consent['final']['turn_id'] = u8['turn_id']
                elif change == 'no_proposal':
                    del consent['proposal']
                elif change == 'no_final':
                    del consent['final']
                elif change in ('aborted', 'unknown'):
                    consent['proposal']['delivery'] = 'playback_aborted' if change == 'aborted' else 'delivery_unknown'
                elif change in ('quote', 'type'):
                    consent['final']['quote'] = '  ' if change == 'quote' else ['Да']
                elif change == 'revision':
                    consent['final']['revision'] = False
                elif change == 'earlier':
                    consent['final']['time_ms'] = u8['time_ms']
                elif change == 'table':
                    data['address']['table_key'] = 'fees'
                elif change == 'wrong_slot':
                    data['terms']['slot'] = '11:00'
                elif change == 'parent':
                    data['parent_key'] = uuid4().hex
                elif change == 'reference':
                    data['reference'], _ = find_rate(self.kb, self.snapshots['C2'], 'K-7', 'Цена K-7 за май?')
                else:
                    data['inputs']['sku'] = ['K-7'] if change == 'sku_list' else ''
                denied = self.store.prepare(area['actor'], bad)
                self.assertNotEqual(denied['outcome'], 'applied')
                self.assertFalse(denied.get('idempotency_key'))
                self.assertEqual(self.rows(area, 'operation_prepared'), [])
                self.assertEqual(self.rows(area, 'operation_sent'), [])
        self.prepared(area, command)

    def test_gate(self):
        for reason in ('version', 'terms', 'consent', 'skill', 'route', 'table', 'topic', 'version+skill',
                       'owner', 'campaign', 'skill_only'):
            with self.subTest(reason=reason):
                open_area(self)
                area = active_area(self, 'C1')
                self.reopen()
                cmd = proposal(self.kb, area)
                key = self.prepared(area, cmd)
                before = self.rows(area, 'operation_prepared')
                live = live_tools(self.pub, 'C1')
                current = deepcopy(cmd['payload'])
                actor = area['actor'].copy()
                if 'version' in reason:
                    current['card_version'] += 1
                if reason in ('skill', 'version+skill'):
                    live['skills'] = []
                if reason == 'terms':
                    current['terms']['slot'] = '11:00'
                if reason == 'consent':
                    current['consent'] = None
                if reason == 'route':
                    live['tools'] = live_tools(self.pub, 'C2')['tools']
                if reason == 'skill_only':
                    live['tools'] = live['tools'][:1]
                if reason == 'owner':
                    actor['owner_id'] = 'another'
                if reason == 'campaign':
                    actor['campaign_id'] = 'C2'
                if reason == 'table':
                    current['address']['table_key'] = 'fees'
                if reason == 'topic':
                    current['topic_id'] = 'delivery'
                denied = self.store.claim(actor, key, live=live, current=current)
                self.assertFalse(denied.get('request'))
                if reason in ('owner', 'campaign'):
                    self.assertEqual(denied['outcome'], 'forbidden')
                    self.assertNotIn(key, encoded(denied))
                else:
                    self.assertNotEqual(denied['state'], 'sent')
                self.assertEqual(self.rows(area, 'operation_sent'), [])
                self.assertEqual(self.rows(area, 'operation_prepared'), before)
                self.assertIsNone(self.store.get(area['actor'], key)['external_id'])
                if reason in ('skill', 'owner', 'campaign'):
                    self.send_claim(area, key, cmd)

    def test_end_before_claim(self):
        area, cmd = self.area, self.command
        key = self.prepared(area, cmd)
        gate = Barrier(2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(race, self.store_type, self.path, gate, area, cmd,
                                 live_tools(self.pub, 'C1'), key, wait_for_writer=True)
            gate.wait(timeout=10)
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                self.db.execute('UPDATE attempts SET ended_at=? WHERE attempt_id=?',
                                (utc_now(), area['scope']['attempt_id']))
                gate.wait(timeout=10)
                # До commit соединение читателя ещё может видеть активную беседу.
                # При быстром отказе результат также проверяется ниже.
                finished, _ = wait([future], timeout=0.05)
                if finished:
                    self.assertFalse(future.result().get('request'))
            self.assertFalse(future.result(timeout=10).get('request'))
        self.assertEqual(self.rows(area, 'operation_sent'), [])
        self.assertIsNone(self.store.get(area['actor'], key)['external_id'])
        other = active_area(self, 'C2')
        second = proposal(self.kb, other)
        self.send_claim(other, self.prepared(other, second), second)

    def test_full_input(self):
        for kind, field in (('rest', 'article'), ('webhook', 'article'), ('webhook', 'sku')):
            with self.subTest(kind=kind, selector=field):
                open_area(self, kind=kind, selector=field)
                area = active_area(self, 'C1')
                self.reopen()
                cmd = proposal(self.kb, area)
                key = self.prepared(area, cmd)
                live = live_tools(self.pub, 'C1')
                for name, value in [('discount', 1), ('discount', False), ('discount', None),
                                    ('pickup', 0), ('pickup', None), (field, 'K-8')]:
                    with self.subTest(name=name, value=value):
                        current = deepcopy(cmd['payload'])
                        current['inputs'][name] = value
                        changed = dict(cmd, payload=current)
                        conflict = self.store.prepare(area['actor'], changed)
                        self.assertEqual(conflict['outcome'], 'conflict')
                        denied = self.store.claim(area['actor'], key, live=live, current=current)
                        self.assertFalse(denied.get('request'))
                        self.assertEqual(self.rows(area, 'operation_sent'), [])
                self.assertEqual(len(self.rows(area, 'operation_prepared')), 1)
                self.assertEqual(self.rows(area, 'operation_conflict'), [])
                self.send_claim(area, key, cmd)

    def test_one_ticket(self):
        area, cmd = self.area, self.command
        live = live_tools(self.pub, 'C1')
        with ThreadPoolExecutor(max_workers=2) as pool:
            for stage in ('prepare', 'claim'):
                gate = Barrier(2)
                futures = [pool.submit(race, self.store_type, self.path, gate, area, deepcopy(cmd),
                                       deepcopy(live), None if stage == 'prepare' else key) for _ in range(2)]
                results = [f.result(timeout=20) for f in futures]
                if stage == 'prepare':
                    saved, again = results
                    self.assertEqual(saved, again)
                    self.assertEqual(saved['state'], 'prepared')
                    key = saved['idempotency_key']
                    self.assertEqual(len(self.rows(area, 'operation_prepared')), 1)
                    self.assertEqual(self.rows(area, 'operation_sent'), [])
                else:
                    winners = [r for r in results if r.get('request')]
                    self.assertEqual(len(winners), 1)
                    self.check_ticket(area, key, cmd, winners[0])
        for replay in (cmd, dict(cmd, command_id=uuid4().hex)):
            with self.subTest(command_id=replay['command_id']):
                prior = self.store.prepare(area['actor'], replay)
                self.assertEqual(prior['idempotency_key'], key)
                self.assertFalse(prior.get('request'))
                if replay == cmd:
                    self.assertEqual(prior, saved)
                again = self.store.claim(area['actor'], key, live=live, current=cmd['payload'])
                self.assertFalse(again.get('request'))
                self.assertEqual(len(self.rows(area, 'operation_prepared')), 1)
                self.assertEqual(len(self.rows(area, 'operation_sent')), 1)

    def test_deadline(self):
        area, cmd = self.area, self.command
        actor = area['actor']
        key = self.prepared(area, cmd)
        sent = self.send_claim(area, key, cmd)
        # Реальное истечение срока локального билета. Отсутствие результата не есть 409.
        start = time.monotonic()
        time.sleep(3.01)
        self.assertGreaterEqual(time.monotonic() - start, 3)
        event = dict(kind='timeout', event_id=uuid4().hex, occurred_at=utc_now(),
                     idempotency_key=key, tool_call_id=sent['tool_call_id'])
        foreign = dict(event, event_id=uuid4().hex, tool_call_id=sent['event_id'])
        rejected = self.store.apply(actor, key, foreign)
        self.assertNotEqual(rejected['outcome'], 'applied')
        self.assertEqual(self.rows(area, 'operation_unknown'), [])
        self.assertFalse(rejected.get('request'))
        unknown = self.store.apply(actor, key, event)
        self.assertEqual((unknown['state'], unknown['external_id']), ('unknown', None))
        self.assertFalse(unknown.get('request'))
        self.assertEqual(unknown['next'], 'reconcile')
        self.assertEqual(self.rows(area, 'operation_conflict'), [])
        self.reopen()
        self.assertEqual(self.store.apply(actor, key, event), unknown)
        altered = dict(event, tool_call_id=sent['event_id'])
        self.assertEqual(self.store.apply(actor, key, altered)['outcome'], 'conflict')
        state = self.store.get(actor, key)
        self.assertEqual((state['state'], state['external_id']), ('unknown', None))
        self.assertEqual(len(self.rows(area, 'operation_unknown')), 1)
        self.assertEqual(self.rows(area, 'operation_confirmed'), [])
        self.attempt_retry(area, cmd, key)
        self.reject_alternative(area, key)

    def attempt_retry(self, area, cmd, key):
        actor = area['actor']
        original = self.rows(area, 'operation_sent')
        first, = original
        for change in ('none', 'rights', 'consent', 'version', 'all', 'restored'):
            with self.subTest(change=change):
                live = live_tools(self.pub, 'C1')
                current = deepcopy(cmd['payload'])
                if change in ('rights', 'all'):
                    live['skills'] = []
                if change in ('consent', 'all'):
                    current['consent'] = None
                if change in ('version', 'all'):
                    current['card_version'] += 1
                again = self.store.claim(actor, key, live=live, current=current)
                self.assertFalse(again.get('request'))
                self.assertEqual(self.rows(area, 'operation_sent'), original)
                saved = self.store.get(actor, key)
                self.assertIsNone(saved['external_id'])
                self.assertEqual(saved['idempotency_key'], key)
                self.assertEqual(saved['tool_call_id'], event_value(first, 'tool_call_id'))
                self.assertEqual(self.rows(area, 'operation_confirmed'), [])

    def test_no_retry_permit(self):
        area, cmd = self.area, self.command
        key = self.prepared(area, cmd)
        self.send_claim(area, key, cmd)
        self.reopen()
        self.attempt_retry(area, cmd, key)
        self.assertEqual(self.rows(area, 'operation_conflict'), [])
        self.assertEqual(len(self.rows(area, 'operation_prepared')), 1)

    def reject_alternative(self, area, key):
        # Отдельный контроль в той же версии: запрет не должен зависеть от смены БЗ.
        alternate = proposal(self.kb, area, resource='K-8')
        alternate['payload']['parent_key'] = key
        alternate['payload']['consent']['final'].update(turn_id='U11', quote='Оформите на 11:00')
        denied = self.store.prepare(area['actor'], alternate)
        self.assertNotEqual(denied['outcome'], 'applied')
        self.assertFalse(denied.get('request'))
        self.assertEqual(len(self.rows(area, 'operation_prepared')), 1)
        self.assertEqual(len(self.rows(area, 'operation_sent')), 1)

    def test_no_replacement(self):
        area, cmd = self.area, self.command
        key = self.prepared(area, cmd)
        self.send_claim(area, key, cmd)
        self.reject_alternative(area, key)
        neighbor = active_area(self, 'C2')
        independent = proposal(self.kb, neighbor, resource='K-8')
        self.assertNotEqual(self.prepared(neighbor, independent), key)
        history = self.rows(area, 'operation_prepared')
        self.rights['kb_versions']['C1'] = self.kb.publish(
            'campaign', 'C1', 1, catalog(NEIGHBOR, ROW.replace('10:00', '11:00')))
        fresh = self.pub.confirm(self.pub.reserve(OWNER, 'C1', self.rights), self.rights)
        for reason in ('missing_parent', 'old_consent', 'selection', 'no_exclusion'):
            with self.subTest(reason=reason):
                replacement = proposal(self.kb, dict(area, snap=fresh))
                data = replacement['payload']
                self.assertEqual((cmd['payload']['terms']['slot'], data['terms']['slot']), ('10:00', '11:00'))
                data['parent_key'] = 'no-such-key' if reason == 'missing_parent' else key
                if reason == 'old_consent':
                    data['consent'] = cmd['payload']['consent']
                elif reason == 'selection':
                    del data['consent']['final']
                else:
                    data['consent']['final'].update(turn_id='U11', quote='Да, оформите на 11:00')
                refused = self.store.prepare(area['actor'], replacement)
                self.assertNotEqual(refused['outcome'], 'applied')
                self.assertFalse(refused.get('request'))
                self.assertEqual(self.rows(area, 'operation_prepared'), history)
                self.assertEqual(len(self.rows(area, 'operation_sent')), 1)
                self.assertIsNone(self.store.get(area['actor'], key)['external_id'])

    def test_origin(self):
        area, cmd = self.area, self.command
        key = self.prepared(area, cmd)
        self.send_claim(area, key, cmd)
        log = self.store.events(area['actor'], area['scope'])
        view = self.pub.current(OWNER, 'C1')
        view['blocks']['dialogue']['goal'] = 'Изменённая цель'
        edits = dict(managers={}, campaigns={'C1': dict(manager_id=MANAGER, expected_version=1,
                                                       blocks=view['blocks'])})
        plan = self.pub.preview(OWNER, edits, self.rights)
        result = self.pub.publish(OWNER, uuid4().hex, plan['token'], self.rights)
        self.assertEqual(result['versions']['campaigns']['C1'], 2)
        self.assertEqual(self.store.events(area['actor'], area['scope']), log)
        self.assertEqual(len({entry['event_id'] for entry in log}), len(log))
        expected = dict(area['scope'], manager_id=MANAGER, manager_version=1, config_version=1)
        for field in ('contact_id', 'call_id', 'job_id', 'reservation_id', 'reservation_version',
                      'claim_version', 'plan_version'):
            expected[field] = area[field]
        for row in log:
            with self.subTest(event=row['kind']):
                for stamp in ('occurred_at', 'received_at', 'applied_at'):
                    self.assertEqual(datetime.fromisoformat(row[stamp]).utcoffset(), timedelta(0))
                self.assertLessEqual(datetime.fromisoformat(row['received_at']),
                                     datetime.fromisoformat(row['applied_at']))
                origin = row.get('scope', row)
                for name, value in area['scope'].items():
                    self.assertEqual(origin[name], value)
                # M-23 допускает ссылку вместо развёрнутых версий.
                chain, = self.db.execute('''SELECT r.owner_id,r.campaign_id,r.run_id,a.attempt_id,
                    a.contact_id,c.call_id,j.job_id,j.plan_version,b.reservation_id,
                    b.admission_version AS reservation_version,b.claim_version,
                    json_extract(s.body,'$.manager_id') AS manager_id,
                    json_extract(s.body,'$.manager_version') AS manager_version,
                    json_extract(s.body,'$.config_version') AS config_version
                    FROM attempts a JOIN attempt_runs r ON r.id=a.run JOIN attempt_calls c USING(attempt_id)
                    JOIN attempt_jobs j ON j.run=a.run AND j.job_id=a.job_id
                    JOIN attempt_events e ON e.attempt_id=a.attempt_id AND e.kind='dispatch'
                    JOIN reservations b ON b.run=a.run AND b.job_id=a.job_id
                      AND b.admission_version=json_extract(e.request,'$.payload.admission_version')
                    JOIN config_snapshots s ON s.owner_id=r.owner_id
                      AND s.snapshot_id=json_extract(e.request,'$.payload.snapshot_id')
                    WHERE a.attempt_id=?''', (origin['attempt_id'],))
                self.assertEqual(dict(chain), expected)
                for group in (row, origin, row.get('payload', {})):
                    for name in expected.keys() & group.keys():
                        self.assertEqual(group[name], expected[name], name)
        self.assertEqual(self.db.execute('SELECT count(*) FROM reservations').fetchone()[0], 1)
        pending = active_area(self, 'C2', connected=False)
        refused = self.store.prepare(pending['actor'], proposal(self.kb, pending))
        self.assertNotEqual(refused['outcome'], 'applied')
        self.assertEqual(self.rows(pending, 'operation_prepared'), [])
        for row in self.store.events(pending['actor'], pending['scope']):
            self.assertTrue(row['missing']['call_id'])

    def test_isolation(self):
        left, right = self.area, active_area(self, 'C2')
        first, second = self.command, proposal(self.kb, right)
        k1 = self.prepared(left, first)
        k2 = self.prepared(right, second)
        self.assertNotEqual(k1, k2)
        t2 = self.send_claim(right, k2, second)
        before = self.rows(right, 'operation_sent')
        with self.db:
            self.db.execute('UPDATE attempts SET ended_at=? WHERE attempt_id=?',
                            (utc_now(), right['scope']['attempt_id']))
        t1 = self.send_claim(left, k1, first)
        self.assertNotEqual(t1['tool_call_id'], t2['tool_call_id'])
        for own, away, key in ((left, right, k1), (right, left, k2)):
            scope = own['scope']
            for wrong in (away['actor'], dict(own['actor'], owner_id='unrelated')):
                for attempt in range(2):
                    with self.subTest(campaign=scope['campaign_id'], actor=wrong, attempt=attempt):
                        for hidden in (self.store.get(wrong, key), self.store.events(wrong, scope)):
                            self.assertEqual(hidden['outcome'], 'forbidden')
                            self.assertNotIn(key, encoded(hidden))
                            self.assertNotIn('quote', encoded(hidden))
            event, = self.rows(own, 'operation_prepared')
            self.assertEqual(event_value(event, 'reference')['owner_id'], scope['campaign_id'])
            self.assertEqual(event_value(event, 'idempotency_key'), key)
            self.assertEqual(event_value(event, 'consent')['final'],
                             (first if own is left else second)['payload']['consent']['final'])
        snapshot = [tuple(row) for row in self.db.execute('SELECT * FROM attempt_cards ORDER BY run')]
        plans = [tuple(row) for row in self.db.execute('SELECT * FROM active_plans ORDER BY contact_id')]
        retry = self.store.claim(right['actor'], k2, live=live_tools(self.pub, 'C2'), current=second['payload'])
        self.assertFalse(retry.get('request'))
        self.assertEqual(self.rows(right, 'operation_sent'), before)
        self.assertEqual(self.rows(right, 'operation_confirmed'), [])
        self.assertEqual([tuple(row) for row in self.db.execute('SELECT * FROM attempt_cards ORDER BY run')], snapshot)
        self.assertEqual([tuple(row) for row in self.db.execute('SELECT * FROM active_plans ORDER BY contact_id')], plans)
        self.assertEqual(self.store.get(left['actor'], k1)['tool_call_id'], t1['tool_call_id'])


class Proof(unittest.TestCase):
    """Чистый reconcile. Источник — сама SQLite, результат — ID сохранённого снимка.

    Здесь нет HTTP-статуса, преобразования провайдерского тела и вызова apply.
    Два независимых закрепления одной версии действительно создают разные ID.
    """

    def setUp(self):
        open_area(self)
        try:
            from agrobot.operation_evidence import Decision, Evidence, Intent, reconcile
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.operation_evidence':
                raise
            self.fail('Нет agrobot.operation_evidence: требуется сверка Intent и Evidence')
        self.intent_type = Intent
        self.record_type = Evidence
        self.result_type = Decision
        self.reconcile = reconcile

    def local_records(self, cid):
        view = self.pub.current(OWNER, cid)
        fp = sha256(encoded(view).encode()).hexdigest()
        key, session = uuid4().hex, uuid4().hex
        calls = (uuid4().hex, uuid4().hex)
        source = 'sqlite:config_snapshots'
        intent = self.intent_type(source, key, session, calls, cid, fp)
        records = []
        for tid in calls:
            reservation = self.pub.reserve(OWNER, cid, self.rights)
            snapshot = self.pub.confirm(reservation, self.rights)
            # completed означает завершённую локальную транзакцию: только после
            # проверки неизменённого результата на другом соединении.
            with closing(PublicationStore(self.path)) as reader:
                committed = reader.snapshot(OWNER, snapshot['snapshot_id'])
            self.assertEqual(committed, snapshot)
            self.assertEqual({name: committed[name] for name in view}, view)
            records.append(self.record_type(source, key, session, tid, committed['campaign_id'],
                                            fp, 'completed', committed['snapshot_id']))
        self.assertNotEqual(records[0].external_id, records[1].external_id)
        return intent, records[0], records[1]

    def decision(self, result, state, external_id=None, *, rejected=0, duplicates=0, late=False):
        self.assertIsInstance(result, self.result_type)
        self.assertEqual((result.state, result.external_id), (state, external_id))
        self.assertIs(type(result.rejected), int)
        self.assertIs(type(result.duplicates), int)
        self.assertEqual((result.rejected, result.duplicates), (rejected, duplicates))
        self.assertIs(result.late, late)

    def test_binding(self):
        intent, x, y = self.local_records('C1')
        eid, = self.db.execute('SELECT event_id FROM publication_events').fetchone()
        self.decision(self.reconcile(intent, [x]), 'confirmed', x.external_id)
        self.decision(self.reconcile(intent, [y]), 'confirmed', y.external_id)
        for field, other in [('source', 'sqlite:publication_events'), ('idempotency_key', x.call_id),
                             ('call_id', x.idempotency_key), ('tool_call_ids', (eid,)),
                             ('tool_call_ids', (y.tool_call_id,)), ('resource', 'C2'),
                             ('input_fingerprint', x.input_fingerprint + '0')]:
            with self.subTest(field=field, other=other):
                changed = replace(intent, **{field: other})
                self.decision(self.reconcile(changed, [x]), 'unknown', rejected=1)
        for field, value in [('source', ''), ('resource', '  '), ('tool_call_ids', ()),
                             ('tool_call_ids', (x.tool_call_id, x.tool_call_id))]:
            with self.subTest(invalid=field, value=value), self.assertRaises(ValueError):
                self.reconcile(replace(intent, **{field: value}), [x])

    def test_result_id(self):
        intent, x, _ = self.local_records('C1')
        self.decision(self.reconcile(intent, []), 'unknown')
        # Повреждение одного поля входной записи чистого валидатора, не ответ API.
        for field, value in [('external_id', None), ('external_id', ''), ('external_id', ' \t'),
                             ('external_id', [x.external_id]), ('external_id', False),
                             ('external_id', 0), ('status', 'pending')]:
            with self.subTest(field=field, value=value):
                broken = replace(x, **{field: value})
                self.decision(self.reconcile(intent, [broken]), 'unknown')
                self.decision(self.reconcile(intent, [broken, x]), 'confirmed', x.external_id)
        self.decision(self.reconcile(intent, [x]), 'confirmed', x.external_id)

    def test_two_results(self):
        intent, x, y = self.local_records('C1')
        for first, last in ((x, y), (y, x)):
            with self.subTest(order=first.tool_call_id):
                # Отдельная сверка того же ID с повторным чтением из SQLite.
                tid = uuid4().hex
                checked = self.pub.snapshot(OWNER, first.external_id)
                observation = self.record_type(first.source, first.idempotency_key, first.call_id, tid,
                                               checked['campaign_id'], first.input_fingerprint,
                                               'completed', checked['snapshot_id'])
                extended = replace(intent, tool_call_ids=(*intent.tool_call_ids, tid))
                self.decision(self.reconcile(extended, (observation, first)), 'confirmed',
                              first.external_id, duplicates=1)
                self.decision(self.reconcile(intent, (observation, first)), 'confirmed',
                              first.external_id, rejected=1)
                self.decision(self.reconcile(intent, (first, first)), 'confirmed', first.external_id, duplicates=1)
                self.decision(self.reconcile(intent, (first, last)), 'conflict')
                self.decision(self.reconcile(intent, (first, last, last, first)), 'conflict', duplicates=2)
                self.decision(self.reconcile(intent, ()), 'unknown')

    def test_crossed(self):
        left, x, _ = self.local_records('C1')
        right, y, _ = self.local_records('C2')
        self.decision(self.reconcile(right, [], call_ended=True), 'unknown')
        for rows in ((x, y, x), (y, x, x)):
            with self.subTest(first=rows[0].resource):
                self.decision(self.reconcile(left, rows), 'confirmed', x.external_id, rejected=1, duplicates=1)
                self.decision(self.reconcile(right, rows, call_ended=True), 'confirmed', y.external_id,
                              rejected=2, late=True)
                self.decision(self.reconcile(left, [x]), 'confirmed', x.external_id)
