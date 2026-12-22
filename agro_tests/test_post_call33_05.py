"""33, часть 5/6. Матрица 33:7–11. Префикс test_post_call33_05.Decision.

К15–16 R-014 F16 ARCH15/19 PRD8–10 QA22/25/26: test_rules (column, gap, reverse, audit).
К17–19 R-014/046/047 F16 ARCH20 PRD1–7/11 FAIL24–26 QA27–30: test_e19 (case),
    test_e20 (case=goods/later), test_refusal (order=local).
К23–24 R-047/150 F06 ARCH22 PRD12–16/19 FAIL21/23 QA31/33/34: test_e20 (case).
К9/20 V-13 R-150 VТ2 F16 ARCH16/17 PRD24–26/44 FAIL30/31 QA4/5/35/36:
    test_vat (failures, slot, neighbor). Только неполнота и её влияние на решение.
К5/21 M-37 R-150 F15 ARCH4/18 PRD36/41 FAIL2/13/15 QA1/2/8: test_hangup (case).
К22 R-047 F05 ARCH21 PRD20/21/23 FAIL20 QA37/38: test_retry (line, reverse, limit, short).
К26 R-048 F07 ARCH24 PRD28–30 FAIL17 QA40/42: test_refusal (order).

Вход: начальное намерение набора в SQLite, события и реплики предметного ядра.
Срез, факты, очередь вопросов, исход линии, ограничения и работа Post-Call —
продуктовые. Не проверяются сеть, звук, распознавание и применение решения.
"""

import json
import time
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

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
from agrobot.refusals import RefusalStore
from agrobot.storage import begin_write, connect


ACTOR = dict(owner_id='union', campaign_id='supply')
RUN = dict(ACTOR, run_id='offers-survey')
LINE = dict(profile_id='survey-line', source='local')
REVIEW = 'manager_review'
TODAY, LATER = 'callback_evening', 'schedule_date'
OUT, EMPTY, FUTURE, BUSY, GOODS = 'Вне профиля', 'Нет запаса', 'Ожидается', 'Вернуться', 'Партии'
W = dict(item_id='W', product='пшеница', volume=40, price=15000, vat='включён',
         quality='фуражная', shipment='самовывоз')
B = dict(item_id='B', product='ячмень', volume=12, price=12500, vat='без НДС',
         quality='фуражный', shipment='доставка')


def encoded(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)


def eq(field, value):
    return dict(op='eq', field=field, value=value)


def survey():
    schema = agro_schema()
    schema['fields'].extend([dict(key='availability', type='string'), dict(key='in_meeting', type='boolean'),
                             dict(key='reply', type='string'), dict(key='rates', type='array<object>',
                                                                  fields=[dict(key='price', type='number')])])
    funnel = dict(stages=[OUT, EMPTY, FUTURE, BUSY, GOODS], positions_field='offers', busy_rule_id='AG-BUSY-04',
                  rules=[dict(rule_id='AG-BUSY-04', when=eq('in_meeting', True), stage=BUSY),
                         dict(rule_id='stock', when=eq('availability', 'Есть'), stage=GOODS),
                         dict(rule_id='empty', when=eq('availability', 'Пусто'), stage=EMPTY),
                         dict(rule_id='harvest', when=eq('availability', 'Позже'), stage=FUTURE)],
                  triggers=[dict(rule_id='date', when=eq('availability', 'Позже'), next_action=LATER)],
                  refusal_routes=dict(non_target=dict(rule_id='local', stage=OUT, scope='campaign'),
                                      do_not_call=dict(rule_id='stop', stage=None, scope='owner')))
    return schema, funnel


class Decision(unittest.TestCase):
    def publish(self, blocks, version=0):
        profile = dict(identity=dict(name='Анна', organization='Кооператив', position='Закупщик'),
                       role='Опрос', voice='local', language='ru', skills=['order'], dids=['out'],
                       knowledge_base='', timezone='UTC', limit=2)
        managers = {} if version else dict(buyer=dict(profile=profile, expected_version=0))
        campaign = dict(manager_id='buyer', blocks=blocks, expected_version=version)
        changes = dict(managers=managers, campaigns=dict(supply=campaign))
        rights = dict(blocked=False, dids=profile['dids'], skills=profile['skills'], kb_versions=self.versions)
        store = PublicationStore(self.db)
        check = store.preview('union', changes, rights)
        self.assertEqual(check['errors'], [])
        self.assertEqual(store.publish('union', uuid4().hex, check['token'], rights)['status'], 'config_published')
        return store.confirm(store.reserve('union', 'supply', rights), rights)

    def select_contact(self, actor):
        data = f'Телефон,Фирма,Зона\n+1 (202) 555-0168,Агро-Юг,{self.zone.key}'
        mapping = dict(phone='Телефон', enterprise='Фирма', timezone='Зона')
        with closing(ImportStore(self.path, now)) as store:
            check = store.preview_import(actor, 'csv', data, mapping, self.schema)
            cid, = store.commit_import(actor, check['import_id'])['contact_ids']
            job, = store.select_contacts(actor, RUN['run_id'], [cid])
            self.assertEqual(job['status'], 'selected')
            return job

    def start(self, card, *, stage=None, config=None, limit=2, short=False, answered=True, orders=False):
        directory = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
        self.path = Path(directory) / 'decision.db'
        self.db = self.enterContext(closing(connect(self.path)))
        self.gate = Lock()
        # Реальный допуск сейчас и заведомо будущие 18:40 в той же местной дате.
        self.zone = ZoneInfo('Europe/Moscow')
        if datetime.now(self.zone).hour >= 18:
            self.zone = ZoneInfo('Asia/Kamchatka')
        delivery = dict(days=list(range(1, 8)), window_start='00:00', window_end='19:00',
                        evening_start='18:00', timezone='UTC', line_id=LINE['profile_id'], did='out',
                        limit=2, weight=1, attempt_limit=limit, busy_minutes=5, no_answer_minutes=9)
        schema, funnel = config or survey()
        dialogue = dict(role='Опрос', goal='Условия', script='Узнать условия', branches={},
                        objections={}, knowledge_base='')
        tools, documents = [], []
        if orders:
            schema['fields'].extend([dict(key='sku', type='string'), dict(key='rate', type='number')])
            dialogue.update(source_id='book', knowledge_base='book')
            documents.append(dict(id='book', commercial=True, format='csv',
                                  content='resource,period,price,unit\nW-17,июнь,15000,₽/т\nB-17,июнь,13000,₽/т'))
            tools.append(dict(id='order', skill='order', kind='rest', mode='write', method='POST',
                              url='https://supplier.invalid/order', secret_ref='orders', inputs=['sku', 'rate'],
                              params=dict(resource='sku', price='rate'), consent_required=True,
                              result_paths=dict(status='status', external_id='order.id'), success_status='saved',
                              retry_policy='none', idempotency_header='Order-Key', conflict_policy='stop'))
        with closing(KnowledgeStore(self.path)) as kb:
            self.versions = dict(buyer=kb.publish('manager', 'buyer', 0, []),
                                 supply=kb.publish('campaign', 'supply', 0, documents))
        self.cfg = self.publish(dict(schema=schema, funnel=funnel, dialogue=dialogue,
                                     delivery=delivery, actions=dict(tools=tools)))
        self.schema = self.cfg['blocks']['schema']
        job = self.select_contact(ACTOR)
        self.cid = job['contact_id']
        base = dict(version=5, schema=self.schema, card=deepcopy(card), facts={}, questions=[])
        previous = None
        if orders:
            # Получаем прежнюю цену с источником из другой сессии того же контакта.
            self.session('previous', 'old-line', 'old-session', dict(base, version=4))
            self.price(12500, 'old-price', 'old-yes')
            base, previous = self.state, self.queue.snapshot()
        self.assertEqual(base['version'], 5)
        stored = dict(base['card'], facts=base['facts'], card_version=base['version'],
                      line='queued', action=None, activity='active')
        if stage is not None:
            stored['stage'] = stage
        self.reserve(job['job_id'], stored, short)
        self.event('line', status='dial_started', **LINE)
        if answered:
            self.event('line', status='answered', **LINE)
            call, = self.db.execute('SELECT call_id FROM attempt_calls WHERE attempt_id=?',
                                    (self.key['attempt_id'],)).fetchone()
            self.session(self.key['attempt_id'], self.key['line_id'], call, base, previous)
            self.evidence = dict(timezone=self.zone.key, transcript_ref='TR', delivery_ref='DL', recording_ref='REC')

    def reserve(self, jid, card, short):
        limits = dict.fromkeys(('owner', 'platform', 'manager', 'campaign', 'oats', 'did', 'compute'), 2)
        delivery = self.cfg['delivery']
        params = dict(LINE, selection=[self.cid], starts_at=now(), snapshot_id=self.cfg['snapshot_id'],
                      manager_id=self.cfg['manager_id'], delivery=delivery, did=self.cfg['did'], resource_limits=limits,
                      pause_minutes=3, **{k: delivery[k] for k in ('busy_minutes', 'no_answer_minutes', 'attempt_limit')})
        if short:
            params['ends_at'] = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
        with self.db as db:
            begin_write(db)
            run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                VALUES(:owner_id,:campaign_id,:run_id,:settings,'running') RETURNING *''',
                dict(RUN, settings=encoded(params))).fetchone()
            resources.bind(db, run)
            db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,?)',
                       (run['id'], self.cid, encoded(card)))
            job = db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                SELECT ?,job_id,contact_id,'initial',?,plan_version FROM active_plans WHERE job_id=? RETURNING *''',
                (run['id'], now(), jid)).fetchone()
            self.assertEqual(resources.reserve(db, run, job, uuid4().hex, datetime.now(UTC)), 'applied')
            claim = dict(db.execute('''SELECT job_id,reservation_id,admission_version,claim_version
                FROM reservations WHERE job_id=?''', (jid,)).fetchone())
            # Исходное намерение до первого события. Никакой квитанции провайдера.
            aid, line, at = uuid4().hex, uuid4().hex, now()
            self.key = dict(claim, scope=RUN, attempt_id=aid, line_id=line)
            payload = dict(claim, snapshot_id=self.cfg['snapshot_id'], plan_version=job['plan_version'], revision=1)
            cmd = dict(scope=RUN, kind='dispatch', payload=payload, command_id=uuid4().hex, occurred_at=at,
                       expected_version=claim['admission_version'], cause_id=claim['reservation_id'])
            db.execute('''INSERT INTO attempts(run,job_id,contact_id,attempt_id,line_id,previous_line,status,
                dispatch_result,dispatched_at) VALUES(?,?,?,?,?,'queued','queued','unknown',?)''',
                (run['id'], jid, self.cid, aid, line, at))
            db.execute("UPDATE attempt_jobs SET attempt_id=?,state='dispatched' WHERE job_id=?", (aid, jid))
            version, = db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=? RETURNING version',
                                  (run['id'],)).fetchone()
            db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,received_at,
                applied_at,request_key,request,attempt_id,line_id) VALUES(?,?,?,'dispatch','applied',?,?,?,?,?,?,?)''',
                (uuid4().hex, run['id'], version, at, at, now(), 'command:' + cmd['command_id'], encoded(cmd), aid, line))

    def event(self, kind, *, at=None, **data):
        event = dict(self.key, kind=kind, event_id=uuid4().hex, occurred_at=at or now(), **data)
        receipt = completion.apply(self.db, ACTOR, event)
        self.assertEqual(receipt['outcome'], 'applied', (kind, receipt))
        return event

    def session(self, aid, line, call, base, previous=None):
        self.session_key = dict(attempt_id=aid, line_id=line, session_id=call)
        self.address = dict(ACTOR, contact_id=str(self.cid), **self.session_key)
        self.queue = QuestionSession(**self.address, previous=previous)
        self.state = restore_facts(dict(base, **self.address), questions=self.queue)
        self.origin = time.monotonic_ns()
        self.last = None

    def say(self, turn, text, revision=1):
        time.sleep(0.002)  # Разные ходы должны различаться и в целых миллисекундах.
        self.last = dict(turn_id=turn, quote=text, revision=revision,
                         time_ms=(time.monotonic_ns() - self.origin) // 1_000_000)
        return self.last

    def observe(self, field, value, source, *, kind='confirmed', unit=None, **extra):
        event = dict(self.address, event_id=uuid4().hex, base_version=self.state['version'], field=field,
                     kind=kind, value=value, source=source, unit=unit, **extra)
        self.state = apply_fact(self.state, event, questions=self.queue)
        return event

    def ask(self, field, item, source, text, *, response=None, base=False, interrupted=False, waiting=False):
        origin = dict(turn_id=source['turn_id'], revision=source['revision'], text=source['quote'])
        question = Question(uuid4().hex, 'offers' if item else None, item, field, origin, source['turn_id'],
                            'base' if base else 'clarification')
        ctx = Context(True, False, False, set(), (), False)
        self.queue.apply(Event('enqueue', question), ctx, **self.session_key)
        selected = self.queue.select(set()).active
        self.assertEqual(selected.question_id, question.question_id)
        pair = response or uuid4().hex, len(self.queue.state.history) + 1
        link = dict(question_id=question.question_id, response_id=pair[0], generation=pair[1])
        self.assertFalse(self.gate.locked())
        self.assertTrue(self.queue.commit_audio(selected, pair, set(), self.gate.acquire,
                                                text=text, card_version=self.state['version']))
        try:
            self.queue.apply(Event('playback_started', **link), ctx, **self.session_key)
            end = 'playback_aborted' if interrupted else 'playback_done'
            self.queue.apply(Event(end, **link), ctx, **self.session_key)
        finally:
            self.gate.release()
        if waiting:
            self.assertEqual(self.queue.playback_status(question.question_id, pair), 'waiting')
            return link
        if not interrupted:
            self.queue.apply(Event('processed', **link), ctx, **self.session_key)
        record = self.queue.state.history[-1]
        self.assertEqual((record.response_id, record.status), (pair[0], 'aborted' if interrupted else 'processed'))
        return link

    def take(self, *, loss=False, reason='remote_hangup'):
        view = dict(self.address, call_id=self.address['session_id'], snapshot_id=self.cfg['snapshot_id'],
                    facts_state=self.state, card_version=self.state['version'], **self.evidence)
        with self.gate:
            saved = completion.capture(self.db, ACTOR, self.key, view=view, questions=self.queue)
        self.assertEqual(saved['outcome'], 'applied')
        turn = dict(call_id=view['call_id'], session_id=view['session_id'], playback_epoch=1,
                    turn_id='lost' if loss else self.last['turn_id'] if self.last else 'quiet')
        state = 'input_loss' if loss else 'speech' if self.last else 'no_speech'
        self.event('input_closed', **turn, state=state, last_sequence=25)
        if state == 'speech':
            self.event('final', **turn, text=self.last['quote'], revision=self.last['revision'])
        self.event('line', status='line_ended', end_reason=reason, **LINE)
        packet = completion.take(self.db, ACTOR, RUN)
        self.assertIsInstance(packet, dict)
        self.assertEqual((packet['capture_id'], packet['snapshot_id']), (saved['event_id'], self.cfg['snapshot_id']))
        self.assertEqual(packet['asr'], 'review' if loss else 'received' if self.last else 'no_speech')
        return packet

    def decide(self, packet, actor=ACTOR):
        self.assertTrue(hasattr(post_call, 'decide'), 'Нет agrobot.post_call.decide(db, actor, packet)')
        before = encoded([packet, actor])
        changes = self.db.total_changes
        version = self.db.execute('PRAGMA data_version').fetchone()[0]
        try:
            return post_call.decide(self.db, actor, packet)
        finally:
            self.assertEqual(encoded([packet, actor]), before)
            self.assertEqual(self.db.total_changes, changes, 'decide изменил локальную БД')
            self.assertEqual(self.db.execute('PRAGMA data_version').fetchone()[0], version)
            self.assertFalse(self.db.in_transaction)

    def check(self, packet, stage, action, rule, *, line='answered', refusal='active', reason=None, urgent=None):
        decision = self.decide(packet)
        self.assertIsInstance(decision, dict)
        self.assertLessEqual({'technical_status', 'stage', 'next_action', 'refusal_status', 'rule_id',
                              'reason', 'urgent', 'plan'}, decision.keys())
        self.assertEqual((decision['technical_status'], decision['stage'], decision['next_action'],
                          decision['refusal_status']), (line, stage, action, refusal))
        self.assertEqual(decision['rule_id'], rule)
        self.assertIsInstance(decision['reason'], str)
        self.assertTrue(decision['reason'].strip())
        if reason is not None:
            self.assertEqual(decision['reason'], reason)
        self.assertIs(type(decision['urgent']), bool)
        if urgent is not None or action != REVIEW:
            self.assertIs(decision['urgent'], urgent if urgent is not None else False)
        plan = decision['plan']
        if action in (REVIEW, 'complete'):
            self.assertIsNone(plan)
            self.assertIsNone(decision.get('callback_at'))
            if action == REVIEW:
                self.assertNotIn(decision['reason'], ('complete', 'agreed_slot', 'confirmed'))
        else:
            self.assertIsInstance(plan, dict)
            self.assertEqual(plan['next_action'], action)
            if action == 'retry':
                self.assertIsNone(plan.get('callback_at'))
            else:
                target = datetime.fromisoformat(plan['callback_at'])
                self.assertEqual(target.utcoffset(), timedelta(0))
                self.assertEqual(target, self.target)
                self.assertEqual(target.astimezone(self.zone).strftime('%H:%M'), self.hour)
                if self.zone.key == 'Europe/Moscow' and self.hour == '18:40':
                    self.assertEqual(target.strftime('%H:%M'), '15:40')
                if 'time_agreement' in plan:
                    proof = plan['time_agreement']
                    self.assertEqual([proof[k] for k in ('change_ref', 'readback_ref', 'confirmation_ref')],
                                     ['U2', 'R2', 'U3'])
                    self.assertEqual((proof['local_date'], proof['timezone']), (self.day, self.zone.key))
                    self.assertEqual(datetime.fromisoformat(proof['T']), target)
        original = deepcopy(decision)
        self.assertEqual(self.decide(packet), original)
        self.assertEqual(decision, original)
        saved = completion.state(self.db, ACTOR, self.key)
        self.assertEqual((saved['background'], saved['decision_id'], saved['packet']), ('running', None, packet))
        return decision

    def test_rules(self):
        for column in ('days', 'period_days'):
            for gap, reverse, audit in [('none', False, False), ('empty', False, False), ('term', False, False),
                                        ('pickup', False, False), ('term', True, False), ('none', False, True)]:
                with self.subTest(column=column, gap=gap, reverse=reverse, audit=audit):
                    fields = [dict(key=column, type='number', required_for_completion=True),
                              dict(key='pickup', type='boolean', required_for_completion=True)]
                    schema = dict(fields=[dict(key='rentals', type='array<object>', fields=fields),
                                          dict(key='audit', type='boolean'), dict(key='status', type='string')])
                    rules = [dict(rule_id='term', when=dict(op='any_null', field='rentals.' + column), stage='Срок'),
                             dict(rule_id='pickup', when=dict(op='any_null', field='rentals.pickup'), stage='Выдача'),
                             dict(rule_id='regular', when=eq('status', 'Принято'), stage='Оформление')]
                    funnel = dict(stages=['Оформление', 'Срок', 'Выдача'], rules=rules[::-1] if reverse else rules,
                                  triggers=[dict(rule_id='inspect', when=eq('audit', True), next_action=REVIEW)])
                    rows = [] if gap == 'empty' else [{'item_id': 'A', column: 3, 'pickup': True},
                                                     {'item_id': 'B', column: None, 'pickup': False}]
                    if gap == 'pickup':
                        rows[1]['pickup'] = None
                    self.start(dict(rentals=rows, audit=audit), config=(schema, funnel))
                    if rows and gap != 'term':
                        self.observe(column, 0, self.say('duration', '0'), table_key='rentals', item_id='B')
                    self.observe('status', 'Принято', self.say('status', 'Принято'))
                    packet = self.take()
                    later = deepcopy(self.cfg['blocks'])
                    later['funnel']['rules'].reverse()
                    later['funnel']['triggers'][0]['when']['value'] = False
                    self.assertNotEqual(self.publish(later, 1)['snapshot_id'], packet['snapshot_id'])
                    missing = gap in ('term', 'pickup')
                    self.assertIs(post_call.project(self.db, ACTOR, packet)['complete'], not missing)
                    rid = gap if missing and not reverse else 'regular'
                    stage = {'term': 'Срок', 'pickup': 'Выдача', 'regular': 'Оформление'}[rid]
                    self.check(packet, stage, REVIEW if missing or audit else 'complete', rid)

    def test_e19(self):
        for case in ('busy', 'evening', 'field', 'silent', 'machine', 'previous', 'empty', 'future',
                     'reserve', 'tariff', 'stock', 'renamed', 'previous_stock'):
            with self.subTest(case=case):
                prior = {'previous': EMPTY, 'previous_stock': GOODS}.get(case)
                schema, funnel = survey()
                positions = 'lots' if case == 'renamed' else 'offers'
                schema['fields'][0]['key'] = funnel['positions_field'] = positions
                card = {positions: [W, B] if case in ('stock', 'renamed', 'previous_stock') else []}
                if case == 'tariff':
                    card['rates'] = [dict(item_id='P2', price=700)]
                self.start(card, stage=prior, config=(schema, funnel))
                if case in ('silent', 'machine', 'previous'):
                    packet = self.take(reason='answering_machine' if case == 'machine' else 'remote_hangup')
                    self.check(packet, prior, REVIEW, None)
                elif case in ('empty', 'future'):
                    value = 'Пусто' if case == 'empty' else 'Позже'
                    self.observe('availability', value, self.say('U1', value))
                    packet = self.take()
                    self.assertEqual(post_call.project(self.db, ACTOR, packet)['card']['offers'], [])
                    if case == 'empty':
                        self.check(packet, EMPTY, 'complete', 'empty', reason='complete')
                    else:
                        self.check(packet, FUTURE, REVIEW, 'harvest')
                else:
                    if case in ('stock', 'renamed'):
                        self.observe('availability', 'Есть', self.say('goods', 'Есть'))
                    if case == 'reserve':
                        self.state, _ = bind_lot(self.state, table_key='offers', fragment_id='lot',
                                                 source=self.say('maybe', 'Может быть ячмень'))
                    if case == 'evening':
                        self.say('U1', 'Перезвоните вечером')
                        self.evidence['evening_request'] = 'TR:U1'
                    elif case == 'field':
                        self.observe('in_meeting', True, self.say('U1', 'Да'))
                    else:
                        self.say('U1', 'Я сейчас занят')
                        self.evidence.update(busy_reported=True, busy_source='TR:U1')
                    packet = self.take()
                    self.assertEqual((packet['time_proposals'], packet['time_agreement'], packet['callback_at']),
                                     ([], None, None))
                    if case == 'busy':
                        self.assertEqual((packet['busy_source'], packet['evening_request']), ('TR:U1', None))
                    stage, rule = {'stock': (GOODS, 'stock'), 'renamed': (GOODS, 'stock'),
                                   'previous_stock': (GOODS, None)}.get(case, (BUSY, 'AG-BUSY-04'))
                    self.check(packet, stage, REVIEW, rule, urgent=True,
                               reason='busy_without_agreed_time' if case == 'busy' else None)

    def agree(self, case='valid', *, occupied=False, tomorrow=False):
        # Вход capture — редакции в формате build_promise; выдача R2 и цитата
        # U3 связаны также в независимом журнале QuestionSession и apply_fact.
        self.day = (datetime.now(self.zone).date() + timedelta(days=int(tomorrow))).isoformat()
        self.hour = {'edge': '18:59', 'closed': '19:00'}.get(case, '18:40')
        local = datetime.fromisoformat(self.day + 'T' + self.hour).replace(tzinfo=self.zone)
        self.target = local.astimezone(UTC)
        if occupied:
            self.evidence.update(busy_reported=True, busy_source='TR:U1', evening_request='TR:U1')
        first = self.say('U1', 'Занят, перезвоните вечером' if occupied else 'Давайте назначим звонок')
        r1 = self.ask('reply', None, first, 'В 18:30?', response='R1')
        change = self.say('U2', 'Лучше в ' + self.hour)
        self.observe('reply', change['quote'], change, **r1)
        text = f"Перезвонить {self.day} в {self.hour}, {self.zone.key}?"
        r2 = self.ask('reply', None, change, text, response='R2', interrupted=case == 'aborted', waiting=case == 'no_u3')
        prior = dict(local_date=self.day, local_time='18:30', timezone=self.zone.key,
                     repeated=True, confirmed=False, readback_ref=r1['response_id'])
        latest = dict(local_date=self.day, local_time=self.hour, timezone=self.zone.key, change_ref=change['turn_id'],
                      readback_ref=r2['response_id'], repeated=True, confirmed=True)
        if case != 'no_u3':
            answer = self.say('U3', 'Нет' if case == 'negative' else 'Да')
            latest['confirmation_ref'] = answer['turn_id']
            if case != 'aborted':
                self.observe('reply', answer['quote'], answer, **r2)
        if case == 'aborted':
            self.observe('reply', None, r2, kind='unknown', reason='playback_aborted', **r2)
        edits = {'stale': dict(readback_ref='R1'), 'empty': dict(confirmation_ref=''), 'orphan': dict(confirmation_ref='U77'),
                 'list': dict(confirmation_ref=['U3']), 'same_turn': dict(confirmation_ref='U2'),
                 'zone': dict(timezone='UTC'), 'month': dict(local_date='август'), 'no_repeat': dict(repeated=False)}
        latest.update(edits.get(case, {}))
        if case == 'flags':
            latest = dict(local_date=self.day, local_time=self.hour, timezone=self.zone.key,
                          repeated=True, confirmed=True, allowed=True)
        revisions = [prior, latest]
        self.evidence.update(time_proposals=revisions, callback_at=self.target.isoformat(),
                             time_agreement=dict(agreed_at=now(), revisions=revisions))
        if case == 'candidate':
            self.evidence.pop('time_agreement')

    def test_e20(self):
        for case in ('valid', 'tomorrow', 'goods', 'later', 'plain', 'no_u3', 'negative', 'aborted', 'no_repeat', 'stale', 'orphan',
                     'same_turn', 'list', 'empty', 'flags', 'candidate', 'zone', 'month', 'edge', 'closed', 'limit'):
            with self.subTest(case=case):
                self.start(dict(offers=[W, B] if case == 'goods' else []), limit=1 if case == 'limit' else 2)
                if case in ('later', 'goods'):
                    value = 'Позже' if case == 'later' else 'Есть'
                    self.observe('availability', value, self.say('stock', value))
                self.agree(case, occupied=case not in ('later', 'plain'), tomorrow=case in ('later', 'tomorrow'))
                packet = self.take()
                log = packet['question_state']
                r2 = log['active'] if case == 'no_u3' else log['history'][-1]
                status = {'aborted': 'aborted', 'no_u3': 'waiting'}.get(case, 'processed')
                self.assertEqual((r2['response_id'], r2['status']), ('R2', status))
                projected = post_call.project(self.db, ACTOR, packet)
                if status == 'processed':
                    self.assertEqual(projected['facts']['reply']['source'], self.last)
                    self.assertEqual(projected['facts']['reply']['value'], 'Нет' if case == 'negative' else 'Да')
                stage, rule = {'goods': (GOODS, 'stock'), 'later': (FUTURE, 'harvest'),
                               'plain': (None, None)}.get(case, (BUSY, 'AG-BUSY-04'))
                if case in ('valid', 'goods', 'plain', 'edge'):
                    self.check(packet, stage, TODAY, rule)
                elif case in ('tomorrow', 'later'):
                    self.check(packet, stage, LATER, rule)
                else:
                    self.check(packet, stage, REVIEW, rule, urgent=True)

    def test_vat(self):
        for failures, slot, neighbor in [(0, False, False), (1, False, False), (0, True, False),
                                         (1, True, False), (1, True, True), (2, True, False)]:
            with self.subTest(failures=failures, slot=slot, neighbor=neighbor):
                rows = [dict(W, item_id='P1'), dict(B, item_id='P2', vat=None)]
                self.start(dict(offers=rows))
                self.observe('availability', 'Есть', self.say('stock', 'Есть'))
                if slot:
                    self.agree()
                if neighbor:
                    link = self.ask('vat', 'P1', self.last, 'P1, НДС включён?')
                    self.observe('vat', None, self.say('NW', 'Не знаю'), kind='unknown', reason='unknown_answer',
                                 table_key='offers', item_id='P1', **link)
                for index in range(3):
                    cut = failures == 0 or failures == 1 and index == 2
                    link = self.ask('vat', 'P2', self.last, 'P2, НДС включён?', base=index == 0, interrupted=cut)
                    source = link if cut else self.say('N' + str(index), 'Не знаю')
                    event = self.observe('vat', None, source, kind='unknown', table_key='offers', item_id='P2',
                                         reason='playback_aborted' if cut else 'unknown_answer', **link)
                    self.state = apply_fact(self.state, event, questions=self.queue)
                    if cut:
                        break
                packet = self.take()
                projection = post_call.project(self.db, ACTOR, packet)
                self.assertEqual(projection['card']['offers'], rows)
                self.assertEqual(projection['missing'], ['offers/P2/vat'])
                fact = projection['facts']['offers/P2/vat']
                self.assertEqual((fact['value'], fact['clarifications'], fact['source']), (None, failures, source))
                pending = [(q['table_key'], q['item_id'], q['field']) for q in projection['questions']
                           if q['status'] == 'planned']
                self.assertEqual(pending, [('offers', 'P2', 'vat')] if failures < 2 else [])
                action = TODAY if slot and failures < 2 else REVIEW
                self.check(packet, GOODS, action, 'stock', urgent=True if slot and failures == 2 else None)

    def price(self, amount, turn, yes):
        statement = self.say(turn, f'B, цена {amount} ₽/т', revision=2)
        link = self.ask('price', 'B', statement, statement['quote'] + ', верно?')
        self.observe('price', amount, statement, table_key='offers', item_id='B', unit='₽/т',
                     answer=self.say(yes, 'Да, верно'), **link)

    def claim_order(self):
        with closing(KnowledgeStore(self.path)) as kb:
            hits = kb.search('-17', commercial=True, source_id='book', manager_id='buyer', campaign_id='supply',
                             manager_version=self.versions['buyer'], campaign_version=self.versions['supply'])
        ref, _ = knowledge_reference(hits, 'Цена B-17 в июне?', True, binding=bound_address(dict(resource='B-17')))
        self.assertEqual(ref['resource'], 'B-17')
        fact = self.state['facts']['offers/B/price']
        answer = fact['source']['answer']
        delta = dict(before=fact['history'][-1]['value'], value=fact['value'], unit=fact['unit'], confirmation=answer)
        data = dict(topic_id='purchase', tool_id='order', card_version=5, delta=delta, reference=ref,
                    address=dict(table_key='offers', item_id='B', field='price'), resource=ref['resource'],
                    inputs=dict(sku=ref['resource'], rate=fact['value']), terms=dict(period=ref['period'], unit=ref['unit']))
        readback = self.ask('reply', None, answer, 'Оформить заявку на B-17 по 13000 ₽/т?', response='R8')
        proposal = dict(data, response_id=readback['response_id'], delivery='playback_done', turn_id=answer['turn_id'],
                        revision=answer['revision'])
        data['consent'] = dict(proposal=proposal, final=self.say('U9', 'Оформляйте заявку'))
        cmd = dict(scope=dict(RUN, attempt_id=self.key['attempt_id']), kind='prepare', command_id=uuid4().hex,
                   cause_id=readback['response_id'], expected_version=0, occurred_at=now(), payload=data)
        ops = OperationStore(self.db)
        prepared = ops.prepare(ACTOR, cmd)
        self.assertEqual(prepared['state'], 'prepared', prepared)
        current = PublicationStore(self.db).current(**ACTOR)
        rights = dict(ACTOR, blocked=False, skills=current['profile']['skills'], tools=current['blocks']['actions']['tools'])
        ticket = ops.claim(ACTOR, prepared['idempotency_key'], live=rights, current=data)
        self.assertEqual(ticket['state'], 'sent', ticket)
        return ticket

    def test_hangup(self):
        for case in ('clear', 'unknown', 'slot', 'pending_slot', 'recovered', 'loss', 'unit', 'other'):
            with self.subTest(case=case):
                self.start(dict(offers=[W, B], availability='Есть'), stage=GOODS, orders=True)
                self.price(13000, 'U7', 'U8')
                ticket = self.claim_order() if case in ('unknown', 'pending_slot', 'recovered') else None
                if case not in ('clear', 'unknown'):
                    self.agree()
                packet = self.take(loss=case == 'loss')
                if case in ('unit', 'other'):
                    # Правка оператора после отбоя, без изменения числа и источника цены.
                    with self.db as db:
                        begin_write(db)
                        raw, = db.execute('SELECT card FROM attempt_cards WHERE contact_id=?', (self.cid,)).fetchone()
                        card = json.loads(raw)
                        if case == 'unit':
                            card['facts']['offers/B/price']['unit'] = '₽/кг'
                        else:
                            card['offers'][0]['quality'] = 'продовольственная'
                        card['card_version'] += 1
                        db.execute('UPDATE attempt_cards SET card=? WHERE contact_id=?', (encoded(card), self.cid))
                projection = post_call.project(self.db, ACTOR, packet)
                self.assertIs(projection['complete'], True)
                self.assertEqual(bool(projection['conflicts']), case == 'unit')
                self.assertEqual(projection['card']['offers'][1]['price'], 12500 if case == 'unit' else 13000)
                if ticket:
                    op, = packet['operations']
                    key = ticket['idempotency_key']
                    self.assertEqual((op['idempotency_key'], op['state'], op['external_id'], op['tool_refs']),
                                     (key, 'unknown', None, [ticket['tool_call_id']]))
                    self.assertEqual(op['consent']['final']['turn_id'], 'U9')
                    store = OperationStore(self.db)
                    self.assertEqual(store.get(ACTOR, key)['state'], 'sent')
                    if case == 'recovered':
                        time.sleep(3.01)  # Реальное истечение срока выданного права, без внешнего запроса.
                        with closing(OperationStore(self.path)) as reopened:
                            later = reopened.recover(ACTOR, key)
                            self.assertGreater(later['version'], op['version'])
                            self.assertEqual(reopened.at_hangup(ACTOR, dict(RUN, attempt_id=packet['attempt_id'])),
                                             packet['operations'])
                else:
                    self.assertEqual(packet['operations'], [])
                action = {'clear': 'complete', 'slot': TODAY, 'other': TODAY}.get(case, REVIEW)
                self.check(packet, GOODS, action, 'stock', urgent=True if action == REVIEW and case != 'unknown' else None)
                if case == 'loss':
                    self.assertEqual(completion.state(self.db, ACTOR, self.key)['hold_reason'], 'asr_review')

    def test_retry(self):
        for line, reverse, limit, short in [('busy', False, 2, False), ('busy', True, 2, False),
                                            ('no_answer', True, 2, False), ('no_answer', False, 2, False),
                                            ('busy', False, 1, False), ('no_answer', True, 2, True),
                                            ('rejected', False, 2, False), ('failed', True, 2, False)]:
            with self.subTest(line=line, reverse=reverse, limit=limit, short=short):
                self.start(dict(offers=[], availability='Позже'), stage=EMPTY, answered=False, limit=limit, short=short)
                self.event('line', status='ringing', **LINE)
                outcome_at = now()
                time.sleep(0.002)
                end_at = now()
                events = [dict(status=line, at=outcome_at), dict(status='line_ended', at=end_at, end_reason=line)]
                for data in reversed(events) if reverse else events:
                    original = self.event('line', **LINE, **data)
                    self.assertEqual(completion.apply(self.db, ACTOR, original)['outcome'], 'applied')
                packet = completion.take(self.db, ACTOR, RUN)
                self.assertEqual((packet['technical_status'], packet['ended_at']), (line, end_at))
                for field in ('call_id', 'recording_ref', 'transcript_ref'):
                    self.assertIsNone(packet[field])
                    self.assertEqual(packet['missing'][field], 'not_connected')
                self.assertEqual(self.db.execute('SELECT spent FROM attempt_cards').fetchone()[0], 1)
                jobs = self.db.execute('''SELECT j.* FROM attempt_jobs j JOIN active_plans p
                    USING(job_id,contact_id,plan_version) WHERE j.contact_id=?''', (self.cid,)).fetchall()
                retry = line in ('busy', 'no_answer') and limit > 1 and not short
                if retry:
                    job, = jobs
                    due = datetime.fromisoformat(end_at) + timedelta(minutes=5 if line == 'busy' else 9)
                    self.assertEqual((job['basis'], job['state'], datetime.fromisoformat(job['due_at'])),
                                     ('retry', 'waiting', due))
                    self.assertNotEqual(job['job_id'], packet['job_id'])
                else:
                    self.assertEqual(jobs, [])
                decision = self.check(packet, EMPTY, 'retry' if retry else REVIEW, None, line=line)
                if retry:
                    plan = decision['plan']
                    if 'job_id' in plan:
                        self.assertEqual(plan['job_id'], job['job_id'])
                    if 'due_at' in plan:
                        self.assertEqual(datetime.fromisoformat(plan['due_at']), due)

    def refuse(self, reason):
        quote = 'Не звоните' if reason == 'do_not_call' else 'Не производим и не продаём сельхозпродукцию'
        event = dict(scope=RUN, contact_id=self.cid, attempt_id=self.key['attempt_id'], reason=reason,
                     quote=quote, occurred_at=now(), event_id=uuid4().hex)
        store = RefusalStore(self.db, now)
        result = store.apply_refusal(ACTOR, event)
        self.assertEqual(result['outcome'], 'applied')
        self.assertEqual(store.apply_refusal(ACTOR, event), result)
        return result['refusal_id']

    def test_refusal(self):
        for order in ('active', 'local', 'ban', 'local_then_ban', 'ban_then_local', 'late', 'late_loss', 'goods'):
            with self.subTest(order=order):
                goods = order == 'goods'
                self.start(dict(offers=[W, B] if goods else []), stage=EMPTY)
                other = self.select_contact(dict(ACTOR, campaign_id='other'))
                independent = self.select_contact(dict(ACTOR, owner_id='other'))
                if goods:
                    self.observe('availability', 'Есть', self.say('stock', 'Есть'))
                self.agree(occupied=True)
                if order in ('local', 'local_then_ban'):
                    self.say('U4', 'Не производим и не продаём сельхозпродукцию')
                    local_id = self.refuse('non_target')
                if order in ('ban', 'ban_then_local', 'goods'):
                    self.say('U4', 'Не звоните')
                packet = self.take(loss=order == 'late_loss')
                if order in ('late', 'late_loss', 'local_then_ban'):
                    self.assertEqual(packet['refusal_status'], 'refused_non_target' if order == 'local_then_ban' else 'active')
                    ban_id = self.refuse('do_not_call')
                    if order == 'local_then_ban':
                        self.assertEqual(ban_id, local_id)
                if order == 'ban_then_local':
                    self.refuse('non_target')
                active = {r[0] for r in self.db.execute('SELECT job_id FROM active_plans')}
                self.assertIn(independent['job_id'], active)
                self.assertEqual(other['job_id'] in active, order in ('active', 'local'))
                rows = RefusalStore(self.db, now).list_refusals(ACTOR, RUN)
                if order == 'active':
                    self.assertEqual(rows, [])
                    self.check(packet, BUSY, TODAY, 'AG-BUSY-04')
                    for actor in (dict(ACTOR, owner_id='other'), dict(ACTOR, campaign_id='other')):
                        with self.subTest(actor=actor):
                            try:
                                result = self.decide(packet, actor)
                            except (PermissionError, ValueError):
                                continue
                            self.assertFalse(result and (result.get('plan') or result.get('next_action')))
                    self.check(packet, BUSY, TODAY, 'AG-BUSY-04')
                else:
                    reason = 'non_target' if order == 'local' else 'do_not_call'
                    refusal, = rows
                    self.assertEqual((refusal['reason'], refusal['attempt_id'], refusal['contact_id']),
                                     (reason, packet['attempt_id'], self.cid))
                    stage = OUT if order == 'local' else GOODS if goods else EMPTY
                    self.check(packet, stage, REVIEW, 'local' if order == 'local' else 'stop',
                               refusal='refused_' + reason, reason=reason, urgent=True)
