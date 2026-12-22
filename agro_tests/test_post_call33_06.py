"""33/6. Применение, PRD:199–201,307–327, матрица 33:7–12.

Префикс test_post_call33_06.Finalize. Fxx = AC-F-xx.
К6/7/28 R-061/150 M-37 F15 AC-MP-12 ARCH5/6/25 PRD38/39 FAIL14/22 QA11/14/43:
    test_parallel_replay (actor, change, две выдачи решения и следующий контакт).
К16/18/23–25 R-014/046/047/150 F06/16 ARCH19/20/22/23 PRD8/12–18 FAIL21/24 QA25/30–34:
    test_promise (case, field, неверный час именно в выданной R2).
К22/25 R-047/150 F05 ARCH21/23 PRD20–23 FAIL20 QA37–39: test_retry (line, reverse, limit).
К26–28 R-048/061 F07/15 ARCH24/25 PRD28–32 FAIL17–19/22 QA40–43: test_refusal (order).
К10–15/19/21 R-011/013/014/046/150 M-37 F14/15/16 ARCH8–15/18 PRD33–36 FAIL13/15/29
    QA1–3/18–20/24/28: test_revision (edit, recovery, порядок партий, смена поля).
К5/9/20 M-37 V-13 R-150 AC-MP-12 VТ2 F16 ARCH4/16/17 PRD24–26/41/44 FAIL30/31 QA4/5/35/36:
    test_incomplete (slot, loss, clarification). Только сохранение неполного результата.
К29 R-150 F15 ARCH26 PRD40 FAIL16 QA44: test_rollback (ban, SQLITE_FULL и новое соединение).

Начальная граница — намерение передачи в SQLite, входы ядра линии и диалога.
Не доказывает набор, звук, распознавание, генерацию или внешний ответ на запись.
"""

import json
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from uuid import uuid4
from zoneinfo import ZoneInfo

from agrobot import completion, post_call, resources, scheduler
from agrobot.commands import cancel_plans
from agrobot.facts import apply_fact, restore_facts
from agrobot.imports import ImportStore
from agrobot.knowledge import KnowledgeStore
from agrobot.lot_fields import agro_schema
from agrobot.operations import OperationStore, now
from agrobot.publication import PublicationStore
from agrobot.question_session import QuestionSession
from agrobot.question_state import Context, Event, Question
from agrobot.read_references import bound_address, knowledge_reference
from agrobot.refusals import RefusalStore
from agrobot.registry import PhoneRegistry
from agrobot.storage import begin_write, connect


ACTOR = dict(owner_id='cooperative', campaign_id='grain')
RUN = dict(ACTOR, run_id='purchase')
LINE = dict(profile_id='survey', source='local')
OTHER = dict(ACTOR, campaign_id='seeds')
OUTSIDE = dict(ACTOR, owner_id='export')
BUSY, GOODS, EMPTY, OUT = 'Связаться позже', 'Предложения', 'Нет товара', 'Другой профиль'
TODAY, LATER, REVIEW = 'callback_evening', 'schedule_date', 'manager_review'
P1 = dict(item_id='P1', product='ячмень', volume=20, price=12000, quality='фуражный',
          vat='включён', shipment='самовывоз')
P2 = dict(item_id='P2', product='ячмень', volume=12, price=14000, quality='пивоваренный',
          vat='без НДС', shipment='доставка')


def encoded(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def indexed(rows):
    return {row['item_id']: row for row in rows}


class Finalize(unittest.TestCase):
    def publish(self, version=0):
        profile = dict(identity=dict(name='Лев', organization='Кооператив', position='Закупщик'),
                       role='Закупки', voice='local', language='ru', skills=['order'], dids=['out'],
                       knowledge_base='', timezone='UTC', limit=1)
        managers = {} if version else dict(buyer=dict(profile=profile, expected_version=0))
        changes = dict(managers=managers, campaigns=dict(grain=dict(manager_id='buyer', blocks=self.blocks,
                                                                   expected_version=version)))
        rights = dict(blocked=False, dids=profile['dids'], skills=profile['skills'], kb_versions=self.versions)
        store = PublicationStore(self.db)
        preview = store.preview(ACTOR['owner_id'], changes, rights)
        self.assertEqual(preview['errors'], [])
        result = store.publish(ACTOR['owner_id'], uuid4().hex, preview['token'], rights)
        self.assertEqual(result['status'], 'config_published')
        return store.confirm(store.reserve(ACTOR['owner_id'], ACTOR['campaign_id'], rights), rights)

    def select(self, actor, pair=False):
        text = f'Номер,Фирма,Зона\n+12025550144,Агро-Юг,{self.zone.key}'
        if pair:
            text += f'\n+12025550145,Поля,{self.zone.key}'
        mapping = dict(phone='Номер', enterprise='Фирма', timezone='Зона')
        with closing(ImportStore(self.path, now)) as store:
            preview = store.preview_import(actor, 'csv', text, mapping, self.cfg['blocks']['schema'])
            receipt = store.commit_import(actor, preview['import_id'])
            jobs = store.select_contacts(actor, RUN['run_id'], receipt['contact_ids'])
        self.assertEqual([j['status'] for j in jobs], ['selected'] * (2 if pair else 1))
        if actor == ACTOR:
            self.imported = receipt
        return jobs

    def start(self, *, rows=(), stage=None, pair=False, answered=True, limit=2, pause=0,
              field='stock', order=False):
        directory = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
        self.path = Path(directory) / 'apply.db'
        self.reopen()
        # Выбираем контакт с открытым окном сейчас и будущим местным вечером.
        self.zone = ZoneInfo('Europe/Moscow')
        if datetime.now(self.zone).hour >= 17:
            self.zone = ZoneInfo('Asia/Kamchatka')
        self.field = field
        schema = agro_schema()
        schema['fields'].extend(dict(key=k, type='string') for k in
                                ('enterprise', 'phone', 'timezone', field, 'answer', 'notes', 'sku'))
        schema['fields'].extend([dict(key='rate', type='number'), dict(key='meeting', type='boolean'),
                                 dict(key='delivery_rates', type='array<object>',
                                      fields=[dict(key='price', type='number')])])
        funnel = dict(stages=[BUSY, GOODS, EMPTY, OUT], positions_field='offers', busy_rule_id='meeting-rule',
                      rules=[dict(rule_id='meeting-rule', stage=BUSY, when=dict(op='eq', field='meeting', value=True)),
                             dict(rule_id='available', stage=GOODS, when=dict(op='eq', field=field, value='Есть')),
                             dict(rule_id='empty', stage=EMPTY, when=dict(op='eq', field=field, value='Пусто'))],
                      refusal_routes=dict(non_target=dict(scope='campaign', stage=OUT, rule_id='outside'),
                                          do_not_call=dict(scope='owner', stage=None, rule_id='stop')))
        delivery = dict(days=list(range(1, 8)), window_start='00:00', window_end='19:00', evening_start='18:00',
                        timezone='UTC', line_id=LINE['profile_id'], did='out', limit=1, weight=1,
                        busy_minutes=5, no_answer_minutes=9, attempt_limit=limit)
        dialogue = dict(role='Закупки', goal='Условия', script='Узнать условия', branches={},
                        objections={}, knowledge_base='')
        docs, tools = [], []
        if order:
            dialogue.update(source_id='book', knowledge_base='book')
            docs.append(dict(id='book', format='csv', commercial=True,
                             content='resource,period,price,unit\nW-17,июнь,15000,₽/т\nB-17,июнь,13000,₽/т'))
            tools.append(dict(id='order', skill='order', kind='rest', mode='write', method='POST',
                              url='https://supplier.invalid/order', secret_ref='orders', inputs=['sku', 'rate'],
                              params=dict(resource='sku', price='rate'), consent_required=True,
                              result_paths=dict(status='status', external_id='order.id'), success_status='saved',
                              retry_policy='none', idempotency_header='Order-Key', conflict_policy='stop'))
        with closing(KnowledgeStore(self.path)) as kb:
            self.versions = dict(buyer=kb.publish('manager', 'buyer', 0, []),
                                 grain=kb.publish('campaign', 'grain', 0, docs))
        self.blocks = dict(schema=schema, funnel=funnel, dialogue=dialogue, delivery=delivery, actions=dict(tools=tools))
        self.cfg = self.publish()
        jobs = self.select(ACTOR, pair)
        delivery = self.cfg['delivery']
        params = dict(LINE, selection=[j['contact_id'] for j in jobs], starts_at=now(), delivery=delivery,
                      snapshot_id=self.cfg['snapshot_id'], manager_id=self.cfg['manager_id'], did=self.cfg['did'],
                      resource_limits=dict.fromkeys(('platform', 'owner', 'manager', 'campaign', 'oats', 'did', 'compute'), 1),
                      pause_minutes=pause, **{k: delivery[k] for k in ('busy_minutes', 'no_answer_minutes', 'attempt_limit')})
        self.base = dict(offers=list(rows), delivery_rates=[dict(item_id='P2', price=700)] if rows else [],
                         meeting=False, rate=0)
        card = dict(self.base, line='queued', stage=stage, action=None, activity='active', card_version=5)
        with self.db as db:
            begin_write(db)
            run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                VALUES(:owner_id,:campaign_id,:run_id,:settings,'running') RETURNING *''',
                dict(RUN, settings=encoded(params))).fetchone()
            resources.bind(db, run)
            for item in jobs:
                db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,?)',
                           (run['id'], item['contact_id'], encoded(card)))
                db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                    SELECT ?,job_id,contact_id,'initial',?,plan_version FROM active_plans WHERE job_id=?''',
                    (run['id'], now(), item['job_id']))
        self.dial(answered)

    def reopen(self):
        self.db = self.enterContext(closing(connect(self.path)))

    def dial(self, answered=True):
        with self.db as db:
            begin_write(db)
            run = db.execute('SELECT * FROM attempt_runs').fetchone()
            pick = scheduler.select_next(db, datetime.now(UTC))
            job = db.execute('SELECT * FROM attempt_jobs WHERE job_id=?', (pick['job_id'],)).fetchone()
            self.cid = job['contact_id']
            self.assertEqual(resources.reserve(db, run, job, uuid4().hex, datetime.now(UTC)), 'applied')
            claim = dict(db.execute('''SELECT job_id,reservation_id,admission_version,claim_version
                FROM reservations WHERE job_id=?''', (job['job_id'],)).fetchone())
            # Начало предметной пробы: намерение записано, исход передачи ещё неизвестен.
            aid, line, at = uuid4().hex, uuid4().hex, now()
            self.key = dict(claim, scope=RUN, attempt_id=aid, line_id=line)
            data = dict(claim, snapshot_id=self.cfg['snapshot_id'], plan_version=job['plan_version'], revision=1)
            cmd = dict(scope=RUN, kind='dispatch', payload=data, command_id=uuid4().hex, occurred_at=at,
                       expected_version=claim['admission_version'], cause_id=claim['reservation_id'])
            db.execute('''INSERT INTO attempts(run,job_id,contact_id,attempt_id,line_id,previous_line,status,
                dispatch_result,dispatched_at) VALUES(?,?,?,?,?,'queued','queued','unknown',?)''',
                (run['id'], job['job_id'], self.cid, aid, line, at))
            db.execute("UPDATE attempt_jobs SET attempt_id=?,state='dispatched' WHERE job_id=?", (aid, job['job_id']))
            version, = db.execute('UPDATE attempt_runs SET version=version+1 RETURNING version').fetchone()
            db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,received_at,
                applied_at,request_key,request,attempt_id,line_id) VALUES(?,?,?,'dispatch','applied',?,?,?,?,?,?,?)''',
                (uuid4().hex, run['id'], version, at, at, now(), 'command:' + cmd['command_id'], encoded(cmd), aid, line))
        self.send('line', status='dial_started', **LINE)
        if answered:
            self.send('line', status='answered', **LINE)
            call, = db.execute('SELECT call_id FROM attempt_calls WHERE attempt_id=?', (aid,)).fetchone()
            self.session = dict(attempt_id=aid, line_id=line, session_id=call)
            self.address = dict(ACTOR, contact_id=str(self.cid), **self.session)
            self.queue = QuestionSession(**self.address)
            base = dict(self.address, schema=self.cfg['blocks']['schema'], version=5,
                        card=deepcopy(self.base), facts={}, questions=[])
            self.facts = restore_facts(base, questions=self.queue)
            self.evidence = dict(timezone=self.zone.key, transcript_ref='TR-' + call,
                                 recording_ref='REC-' + call, delivery_ref='DL-' + call)
            self.origin = time.monotonic_ns()
            self.last = None

    def send(self, kind, *, at=None, **data):
        event = dict(self.key, event_id=uuid4().hex, kind=kind, occurred_at=at or now(), **data)
        receipt = completion.apply(self.db, ACTOR, event)
        self.assertEqual(receipt['outcome'], 'applied', (kind, receipt))
        return event

    def say(self, turn, text, revision=1):
        time.sleep(0.002)  # Разделить цитаты в целых миллисекундах реальной сессии.
        self.last = dict(turn_id=turn, quote=text, revision=revision,
                         time_ms=(time.monotonic_ns() - self.origin) // 1_000_000)
        return self.last

    def observe(self, field, value, source, *, kind='confirmed', unit=None, **details):
        event = dict(self.address, field=field, kind=kind, source=source, unit=unit, value=value,
                     base_version=self.facts['version'], event_id=uuid4().hex, **details)
        self.facts = apply_fact(self.facts, event, questions=self.queue)
        return event

    def ask(self, field, origin, text, response, *, item=None, interrupted=False, base=False):
        source = dict(turn_id=origin['turn_id'], revision=origin['revision'], text=origin['quote'])
        q = Question(uuid4().hex, 'offers' if item else None, item, field, source, origin['turn_id'],
                     'base' if base else 'clarification')
        ctx = Context(True, False, False, set(), (), False)
        self.queue.apply(Event('enqueue', q), ctx, **self.session)
        selected = self.queue.select(set()).active
        self.assertEqual(selected.question_id, q.question_id)
        pair = response, len(self.queue.state.history) + 1
        link = dict(question_id=q.question_id, response_id=response, generation=pair[1])
        gate = Lock()
        self.assertTrue(self.queue.commit_audio(selected, pair, set(), gate.acquire,
                                                text=text, card_version=self.facts['version']))
        try:
            self.queue.apply(Event('playback_started', **link), ctx, **self.session)
            self.queue.apply(Event('playback_aborted' if interrupted else 'playback_done', **link), ctx, **self.session)
        finally:
            gate.release()
        if not interrupted:
            self.queue.apply(Event('processed', **link), ctx, **self.session)
        return link

    def agree(self, *, hour='18:40', tomorrow=False, spoken=None, field='answer'):
        day = (datetime.now(self.zone).date() + timedelta(days=int(tomorrow))).isoformat()
        local = datetime.fromisoformat(day + 'T' + hour).replace(tzinfo=self.zone)
        self.target = local.astimezone(UTC)
        first = self.say('U1', 'Я занят, перезвоните вечером')
        ref = self.evidence['transcript_ref'] + ':U1'
        r1 = self.ask(field, first, 'В 18:30?', 'R1')
        change = self.say('U2', 'Лучше в ' + hour)
        self.observe(field, change['quote'], change, **r1)
        r2 = self.ask(field, change, f'Перезвонить {day} в {spoken or hour}, {self.zone.key}?', 'R2')
        assent = self.say('U3', 'Да')
        self.observe(field, assent['quote'], assent, **r2)
        revisions = [dict(local_date=day, local_time='18:30', timezone=self.zone.key, repeated=True,
                          confirmed=False, readback_ref=r1['response_id']),
                     dict(local_date=day, local_time=hour, timezone=self.zone.key, repeated=True, confirmed=True,
                          change_ref=change['turn_id'], readback_ref=r2['response_id'], confirmation_ref=assent['turn_id'])]
        self.evidence.update(busy_reported=True, busy_source=ref, evening_request=ref, time_proposals=revisions,
                             callback_at=self.target.isoformat(), time_agreement=dict(agreed_at=now(), revisions=revisions))

    def close_line(self, *, loss=False):
        call = self.session['session_id']
        view = dict(self.address, call_id=call, facts_state=self.facts, card_version=self.facts['version'],
                    snapshot_id=self.cfg['snapshot_id'], **self.evidence)
        saved = completion.capture(self.db, ACTOR, self.key, view=view, questions=self.queue)
        self.assertEqual(saved['outcome'], 'applied')
        address = dict(call_id=call, session_id=call, playback_epoch=1, turn_id='lost' if loss else self.last['turn_id'])
        self.send('input_closed', state='input_loss' if loss else 'speech', last_sequence=18, **address)
        if not loss:
            self.send('final', text=self.last['quote'], revision=self.last['revision'], **address)
        self.send('line', status='line_ended', end_reason='remote_hangup', **LINE)
        self.send('voice_drained', call_id=call, session_id=call)
        state = completion.state(self.db, ACTOR, self.key)
        self.assertEqual((state['background'], state['packet']['capture_id']), ('queued', saved['event_id']))
        return state['packet']

    def take(self):
        packet = completion.take(self.db, ACTOR, RUN)
        self.assertIsInstance(packet, dict)
        state = completion.state(self.db, ACTOR, packet)
        self.assertEqual((state['packet'], state['background'], state['decision_id']), (packet, 'running', None))
        return packet

    def card(self, cid):
        row, = self.db.execute('SELECT card,spent FROM attempt_cards WHERE contact_id=?', (cid,)).fetchall()
        self.assertEqual(row['spent'], 1)
        return json.loads(row['card'])

    def active(self, cid):
        return self.db.execute('SELECT * FROM active_plans WHERE contact_id=?', (cid,)).fetchall()

    def jobs(self, cid):
        return [dict(j) for j in self.db.execute('SELECT * FROM attempt_jobs WHERE contact_id=? ORDER BY rowid', (cid,))]

    def effects(self):
        tables = ('attempt_runs', 'attempt_cards', 'attempt_jobs', 'active_plans', 'attempts', 'attempt_calls',
                  'campaign_contacts', 'recipients', 'reservations', 'reservation_progress', 'refusals',
                  'operation_calls', 'operation_events', 'scheduler_state')
        state = {t: list(self.db.execute(f'SELECT * FROM {t} ORDER BY rowid')) for t in tables}
        state['applied'] = list(self.db.execute("SELECT * FROM attempt_events WHERE kind='result_applied' AND outcome='applied'"))
        return state

    def require_api(self):
        self.assertTrue(hasattr(post_call, 'finalize'), 'Нет agrobot.post_call.finalize(db, actor, packet)')

    def finalize(self, packet):
        self.require_api()
        before = encoded(packet)
        result = post_call.finalize(self.db, ACTOR, packet)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(encoded(packet), before)
        return result

    def denied(self, packet, actor=ACTOR):
        before = self.effects()
        try:
            result = post_call.finalize(self.db, actor, packet)
        except (ValueError, PermissionError):
            pass
        else:
            self.assertIsInstance(result, dict)
            self.assertNotEqual(result.get('outcome'), 'applied')
            for name in ('decision_id', 'json_ref', 'plan_ref', 'card', 'facts', 'axes', 'next_action'):
                self.assertIsNone(result.get(name), name)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.effects(), before)

    def replay(self, packet, result):
        before = self.effects()
        with closing(connect(self.path)) as db:
            repeated = post_call.finalize(db, ACTOR, packet)
            self.assertFalse(db.in_transaction)
        self.assertEqual(encoded(repeated), encoded(result))
        self.assertEqual(self.effects(), before)

    def applied(self, packet, result, stage, action, rule, *, refusal='active', reason=None, urgent=None):
        cid = packet['contact_id']
        expected = packet['technical_status'], stage, action, refusal
        self.assertIsInstance(result, dict)
        self.assertIsInstance(result['decision_id'], str)
        self.assertTrue(result['decision_id'].strip())
        self.assertTrue(result['json_ref'])
        self.assertNotIsInstance(result['json_ref'], bool)
        axes = result.get('axes', result)
        self.assertEqual(tuple(axes[k] for k in ('technical_status', 'stage', 'next_action', 'refusal_status')), expected)
        card = self.card(cid)
        self.assertEqual(tuple(card.get(k) for k in ('line', 'stage', 'action', 'activity')), expected)
        versions = result.get('versions', result)
        version = versions.get('card_version', versions.get('card'))
        self.assertIs(type(version), int)
        self.assertEqual(version, card['card_version'])
        self.assertGreaterEqual(version, 5)
        self.assertIs(card['meeting'], False)
        self.assertIs(type(card['rate']), int)
        self.assertEqual(card['rate'], 0)
        state = completion.state(self.db, ACTOR, packet)
        self.assertEqual((state['decision_id'], state['background'], state['packet']),
                         (result['decision_id'], 'done', packet))
        journal, = self.db.execute('''SELECT * FROM attempt_events WHERE attempt_id=? AND kind='result_applied'
            AND outcome='applied' ''', (packet['attempt_id'],)).fetchall()
        self.assertEqual(journal['line_id'], packet['line_id'])
        event = json.loads(journal['request'])
        self.assertEqual(event['decision_id'], result['decision_id'])
        for k in ('occurred_at', 'received_at', 'applied_at'):
            stamp = datetime.fromisoformat(journal[k])
            self.assertEqual(stamp.utcoffset(), timedelta(0))
            self.assertGreaterEqual(stamp, datetime.fromisoformat(packet['ended_at']))
        if 'version' in result:
            self.assertEqual(result['version'], journal['version'])
        if 'json_ref' in event:
            self.assertEqual(event['json_ref'], result['json_ref'])
        for key, value in (('rule_id', rule), ('reason', reason), ('urgent', urgent)):
            if value is not None:
                self.assertEqual(card.get(key, event.get(key, result.get(key))), value, key)
        jobs = self.jobs(cid)
        self.assertEqual(jobs[0]['job_id'], packet['job_id'])
        self.assertIn(jobs[0]['state'], ('finished', 'cancelled'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM attempts WHERE contact_id=?', (cid,)).fetchone()[0], 1)
        if action in ('complete', REVIEW):
            self.assertIsNone(result.get('plan_ref'))
            self.assertTrue(result.get('reason') or result.get('plan_reason'))
            self.assertIsNone(card.get('callback_at'))
            self.assertEqual(self.active(cid), [])
            self.assertFalse([j for j in jobs[1:] if j['state'] != 'cancelled'])
        else:
            current, = self.active(cid)
            successor, = jobs[1:]
            self.assertEqual((current['job_id'], current['plan_version'], current['run_id'], current['spent']),
                             (successor['job_id'], packet['plan_version'] + 1, RUN['run_id'], 1))
            self.assertEqual((successor['plan_version'], successor['basis'], successor['state'], successor['attempt_id']),
                             (current['plan_version'], action, 'waiting', None))
            link = result['plan_ref']
            self.assertEqual(link['job_id'] if isinstance(link, dict) else link, successor['job_id'])
            self.assertEqual(versions.get('plan_version', versions.get('plan')), current['plan_version'])
            if isinstance(link, dict) and 'plan_version' in link:
                self.assertEqual(link['plan_version'], current['plan_version'])
        return card

    def check_due(self, job, target):
        params = json.loads(self.db.execute('SELECT settings FROM attempt_runs').fetchone()[0])
        card = self.card(job['contact_id'])
        bounds = scheduler.promise_bounds(self.db, job, card, params)
        if job['basis'] == 'retry':
            self.assertEqual(bounds, {})
        else:
            self.assertEqual(bounds, dict(promised_at=target, time_agreement=card['time_agreement']))
        result = scheduler.tick(self.db, RUN, job['job_id'], *scheduler.run_policy(params), {}, datetime.now(UTC))
        self.assertEqual((result['decision'], result['dial_not_before'], result['next_check_at']), ('wait', target, None))
        log = self.db.execute('SELECT * FROM admission_decided WHERE job_id=? ORDER BY rowid DESC',
                              (job['job_id'],)).fetchone()
        self.assertEqual((log['plan_version'], log['spent_before'], log['spent_after'], log['limiter']),
                         (job['plan_version'], 1, 1, 'due_at' if job['basis'] == 'retry' else 'promised_at'))
        self.assertEqual(json.loads(log['axes_before']), json.loads(log['axes_after']))
        self.assertEqual(self.card(job['contact_id']), card)

    def test_parallel_replay(self):
        self.start(pair=True)
        self.agree()
        first = self.close_line()
        self.require_api()
        self.denied(first)  # Есть квитанция приёма, но ещё нет права применения.
        packet = self.take()
        self.assertEqual(packet, first)
        self.dial()
        self.observe(self.field, 'Пусто', self.say('U1', 'Пусто'))
        second = self.close_line()
        self.assertNotEqual(second['contact_id'], packet['contact_id'])
        self.assertIsNone(completion.take(self.db, ACTOR, RUN))
        self.denied(second)
        for actor in (OTHER, OUTSIDE):
            with self.subTest(actor=actor, done=False):
                self.denied(packet, actor)
        for change in (dict(attempt_id=second['attempt_id']), dict(claim_version=packet['claim_version'] + 1),
                       dict(event_id=uuid4().hex), dict(ban_applied=0)):
            with self.subTest(change=change):
                self.denied(dict(packet, **change))
        gate = Barrier(2, timeout=10)

        def apply_once():
            with closing(connect(self.path)) as db:
                gate.wait()
                return post_call.finalize(db, ACTOR, packet)

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(apply_once) for _ in range(2)]
            left, right = [p.result() for p in pending]
        self.assertEqual(encoded(left), encoded(right))
        self.assertEqual(first, packet)
        self.applied(packet, left, BUSY, TODAY, 'meeting-rule')
        for actor in (OTHER, OUTSIDE):
            with self.subTest(actor=actor, done=True):
                self.denied(packet, actor)
        self.denied(dict(packet, event_id=uuid4().hex))
        self.denied(dict(packet, ban_applied=0))
        next_packet = self.take()
        self.assertEqual(next_packet, second)
        # Новый захват того же получателя чужой кампанией не принадлежит старому решению.
        peer, = self.select(OTHER)
        cid = peer['contact_id']
        version, = self.db.execute('SELECT version FROM campaign_contacts WHERE contact_id=?', (cid,)).fetchone()
        payload = dict(source='queue', manager_id='buyer', job_id=peer['job_id'], run_id=peer['run_id'],
                       missing=dict.fromkeys(('manager_version', 'config_version', 'plan_version', 'reservation_id',
                                              'reservation_version', 'attempt_id'), 'before_admission'))
        command = dict(scope=dict(OTHER, contact_id=cid), command_id=uuid4().hex, cause_id=peer['job_id'],
                       occurred_at=now(), expected_version=version, kind='claim', payload=payload)
        with closing(PhoneRegistry(self.path)) as registry:
            self.assertEqual(registry.claim(OTHER, command)['outcome'], 'applied')
            self.assertGreater(registry.history(OTHER, cid)[-1]['claim_version'], packet['claim_version'])
            self.replay(packet, left)
            self.assertEqual(registry.admission(OTHER, cid)['reason'], 'busy')
        other = self.finalize(next_packet)
        self.applied(next_packet, other, EMPTY, 'complete', 'empty')
        for key in ('decision_id', 'json_ref'):
            self.assertNotEqual(left[key], other[key])
        self.assertIsNone(completion.take(self.db, ACTOR, RUN))

    def test_promise(self):
        for case, field in [('today', 'answer'), ('today', 'notes'), ('tomorrow', 'answer'), ('edge', 'answer'),
                            ('wrong_hour', 'answer'), ('wrong_hour', 'notes'), ('no_hour', 'answer')]:
            with self.subTest(case=case, field=field):
                self.start()
                if case == 'no_hour':
                    self.say('U1', 'Сейчас занят')
                    self.evidence.update(busy_reported=True, busy_source=self.evidence['transcript_ref'] + ':U1')
                else:
                    self.agree(hour='18:59' if case == 'edge' else '18:40', tomorrow=case == 'tomorrow',
                               spoken='18:30' if case == 'wrong_hour' else None, field=field)
                self.close_line()
                packet = self.take()
                action = {'no_hour': REVIEW, 'wrong_hour': REVIEW, 'tomorrow': LATER}.get(case, TODAY)
                # Публикация изменяет правило для новых вызовов, но не для полученного пакета.
                if case == 'today' and field == 'answer':
                    policy = self.blocks['funnel']
                    policy['rules'][0].update(rule_id='new-rule', stage=EMPTY)
                    policy['busy_rule_id'] = 'new-rule'
                    self.assertNotEqual(self.publish(self.cfg['config_version'])['snapshot_id'], packet['snapshot_id'])
                self.assertEqual(post_call.decide(self.db, ACTOR, packet)['next_action'], action)
                result = self.finalize(packet)
                reason = {'no_hour': 'busy_without_agreed_time', 'wrong_hour': 'agreement_mismatch'}.get(case)
                card = self.applied(packet, result, BUSY, action, 'meeting-rule', reason=reason, urgent=action == REVIEW)
                if action != REVIEW:
                    job = self.jobs(self.cid)[1]
                    self.assertEqual(job['due_at'], card['callback_at'])
                    self.assertEqual(datetime.fromisoformat(job['due_at']), self.target)
                    proof = card['time_agreement']
                    self.assertEqual([proof[k] for k in ('change_ref', 'readback_ref', 'confirmation_ref')],
                                     ['U2', 'R2', 'U3'])
                    local = self.target.astimezone(self.zone)
                    self.assertEqual((proof['local_date'], proof['local_time'], proof['timezone'], proof['offset']),
                                     (local.date().isoformat(), local.strftime('%H:%M'), self.zone.key, local.isoformat()[-6:]))
                    self.assertEqual(proof['agreed_at'], packet['time_agreement']['agreed_at'])
                    self.assertEqual(datetime.fromisoformat(proof['T']), self.target)
                    self.assertEqual(datetime.fromisoformat(proof['D']), self.target + timedelta(minutes=1 if case == 'edge' else 5))
                    if self.zone.key == 'Europe/Moscow' and case != 'edge':
                        self.assertEqual(self.target.strftime('%H:%M'), '15:40')
                    self.check_due(job, self.target)
                    # Изолированно: корректная дата не делает другую цитату доказательством.
                    params = json.loads(self.db.execute('SELECT settings FROM attempt_runs').fetchone()[0])
                    for bad in ('R1', '', ['R2']):
                        with self.subTest(readback=bad):
                            changed = dict(card, time_agreement=dict(proof, readback_ref=bad))
                            self.assertIsNone(scheduler.promise_bounds(self.db, job, changed, params)['time_agreement'])
                self.replay(packet, result)

    def test_retry(self):
        for line, reverse, limit, ban in [('busy', False, 2, False), ('busy', True, 2, False),
                                          ('no_answer', True, 2, False), ('no_answer', False, 2, False),
                                          ('busy', False, 1, False), ('rejected', True, 2, False),
                                          ('busy', False, 2, True)]:
            with self.subTest(line=line, reverse=reverse, limit=limit, ban=ban):
                self.start(answered=False, stage=EMPTY, limit=limit, pause=3)
                self.send('line', status='ringing', **LINE)
                outcome_at = now()
                time.sleep(0.002)
                end = now()
                events = [dict(status=line, at=outcome_at), dict(status='line_ended', end_reason=line, at=end)]
                for data in reversed(events) if reverse else events:
                    event = self.send('line', **LINE, **data)
                    self.assertEqual(completion.apply(self.db, ACTOR, event)['outcome'], 'applied')
                packet = self.take()
                self.assertEqual((packet['technical_status'], packet['ended_at']), (line, end))
                for key in ('call_id', 'recording_ref', 'transcript_ref'):
                    self.assertIsNone(packet[key])
                    self.assertEqual(packet['missing'][key], 'not_connected')
                jobs = self.jobs(self.cid)
                retry = line in ('busy', 'no_answer') and limit > 1
                self.assertEqual(len(jobs), 2 if retry else 1)
                if retry:
                    target = datetime.fromisoformat(end) + timedelta(minutes=5 if line == 'busy' else 9)
                    self.assertEqual(datetime.fromisoformat(jobs[1]['due_at']), target)
                if ban:
                    # Отдельная граница: общий запрет, не отказ в несостоявшемся разговоре.
                    with self.db as db:
                        begin_write(db)
                        source = db.execute('''SELECT owner_id,recipient_id FROM campaign_contacts
                            JOIN recipients USING(recipient_id) WHERE contact_id=?''', (self.cid,)).fetchone()
                        cancelled, stop = cancel_plans(db, source, now=now())
                    self.assertEqual((cancelled, stop), ([jobs[1]['job_id']], False))
                    jobs = self.jobs(self.cid)
                    self.assertEqual(jobs[1]['state'], 'cancelled')
                result = self.finalize(packet)
                self.applied(packet, result, EMPTY, 'retry' if retry and not ban else REVIEW, None)
                self.assertEqual(self.jobs(self.cid), jobs)
                self.assertEqual(self.db.execute('SELECT spent FROM attempt_runs').fetchone()[0], 1)
                self.assertIsNone(self.db.execute('SELECT 1 FROM attempt_calls').fetchone())
                if retry and not ban:
                    self.check_due(jobs[1], target)
                self.replay(packet, result)

    def refuse(self, packet, reason='do_not_call'):
        quote = 'Не звоните' if reason == 'do_not_call' else 'Мы не продаём зерно'
        event = dict(scope=RUN, event_id=uuid4().hex, occurred_at=now(), attempt_id=packet['attempt_id'],
                     contact_id=packet['contact_id'], reason=reason, quote=quote)
        store = RefusalStore(self.db, now)
        result = store.apply_refusal(ACTOR, event)
        self.assertEqual(result['outcome'], 'applied')
        self.assertEqual(store.apply_refusal(ACTOR, event), result)
        return result

    def test_refusal(self):
        for order in ('local', 'owner', 'escalate', 'after'):
            with self.subTest(order=order):
                self.start(stage=EMPTY)
                neighbor, = self.select(OTHER)
                independent, = self.select(OUTSIDE)
                self.agree()
                self.close_line()
                packet = self.take()
                self.assertEqual(packet['refusal_status'], 'active')
                self.assertEqual(post_call.decide(self.db, ACTOR, packet)['next_action'], TODAY)
                if order == 'after':
                    result = self.finalize(packet)
                    self.applied(packet, result, BUSY, TODAY, 'meeting-rule')
                    job = self.jobs(self.cid)[1]
                    self.check_due(job, self.target)
                local = order == 'local'
                refused = self.refuse(packet, 'non_target' if local or order == 'escalate' else 'do_not_call')
                if order == 'escalate':
                    self.assertEqual(self.refuse(packet)['refusal_id'], refused['refusal_id'])
                self.assertFalse(self.active(self.cid))
                reason = 'non_target' if local else 'do_not_call'
                if order != 'after':
                    result = self.finalize(packet)
                    self.applied(packet, result, OUT if local else EMPTY, REVIEW, 'outside' if local else 'stop',
                                 refusal='refused_' + reason, reason=reason, urgent=True)
                else:
                    self.assertIn(job['job_id'], refused['cancelled_job_ids'])
                    self.assertEqual(self.jobs(self.cid)[1]['state'], 'cancelled')
                    self.assertIsNone(self.db.execute('SELECT 1 FROM scheduler_state WHERE job_id=?', (job['job_id'],)).fetchone())
                self.replay(packet, result)
                card = self.card(self.cid)
                self.assertEqual((card['action'], card['activity'], card.get('callback_at')), (REVIEW, 'refused_' + reason, None))
                self.assertFalse(self.active(self.cid))
                row, = RefusalStore(self.db, now).list_refusals(ACTOR, RUN)
                self.assertEqual((row['refusal_id'], row['attempt_id'], row['contact_id'], row['reason']),
                                 (refused['refusal_id'], packet['attempt_id'], self.cid, reason))
                if order != 'after':
                    self.assertEqual((row['audio_ref'], row['transcript_ref'], row['complete']),
                                     (packet['recording_ref'], packet['transcript_ref'], True))
                for peer, survives in ((neighbor, local), (independent, True)):
                    self.assertEqual([p['job_id'] for p in self.active(peer['contact_id'])],
                                     [peer['job_id']] if survives else [])
                    self.assertEqual(self.db.execute('SELECT non_target FROM campaign_contacts WHERE contact_id=?',
                                                     (peer['contact_id'],)).fetchone()[0], 0)

    def claim_order(self):
        with closing(KnowledgeStore(self.path)) as kb:
            hits = kb.search('-17', commercial=True, source_id='book', manager_id='buyer', campaign_id='grain',
                             manager_version=self.versions['buyer'], campaign_version=self.versions['grain'])
        ref, _ = knowledge_reference(hits, 'Цена B-17 в июне?', True, binding=bound_address(dict(resource='B-17')))
        self.assertEqual(ref['resource'], 'B-17')
        fact = self.facts['facts']['offers/B/price']
        answer = fact['source']['answer']
        old = self.card(self.cid)
        delta = dict(before=indexed(old['offers'])['B']['price'], value=fact['value'], unit=fact['unit'], confirmation=answer)
        data = dict(topic_id='purchase', tool_id='order', card_version=old['card_version'], delta=delta, reference=ref,
                    address=dict(table_key='offers', item_id='B', field='price'), resource=ref['resource'],
                    inputs=dict(sku=ref['resource'], rate=fact['value']), terms=dict(period=ref['period'], unit=ref['unit']))
        link = self.ask('answer', answer, 'Оформить заявку на B-17 по 13000 ₽/т?', 'R8')
        proposal = dict(data, response_id=link['response_id'], delivery='playback_done',
                        turn_id=answer['turn_id'], revision=answer['revision'])
        data['consent'] = dict(proposal=proposal, final=self.say('U9', 'Оформляйте заявку'))
        cmd = dict(scope=dict(RUN, attempt_id=self.key['attempt_id']), kind='prepare', command_id=uuid4().hex,
                   cause_id=link['response_id'], expected_version=0, occurred_at=now(), payload=data)
        ops = OperationStore(self.db)
        prepared = ops.prepare(ACTOR, cmd)
        self.assertEqual(prepared['state'], 'prepared', prepared)
        current = PublicationStore(self.db).current(**ACTOR)
        rights = dict(ACTOR, blocked=False, skills=current['profile']['skills'], tools=current['blocks']['actions']['tools'])
        ticket = ops.claim(ACTOR, prepared['idempotency_key'], live=rights, current=data)
        self.assertEqual(ticket['state'], 'sent', ticket)
        return ticket

    def edit_quality(self, item):
        # Независимая правка карточки: меняется только качество, не цена.
        with self.db as db:
            begin_write(db)
            current = self.card(self.cid)
            indexed(current['offers'])[item]['quality'] = 'семенной'
            current['card_version'] += 1
            db.execute('UPDATE attempt_cards SET card=? WHERE contact_id=?', (encoded(current), self.cid))
        return current

    def test_revision(self):
        for edit, recovery, reverse, field in [('none', None, False, 'stock'), ('P1', None, False, 'stock'),
                                               ('P2', None, False, 'stock'), ('P1', None, False, 'inventory'),
                                               ('P1', None, True, 'inventory'), ('P2', None, True, 'inventory'),
                                               ('none', 'plain', False, 'stock'), ('none', 'pending', False, 'stock'),
                                               ('none', 'slot_only', False, 'stock'),
                                               ('none', 'before', False, 'stock'), ('none', 'after', False, 'stock')]:
            with self.subTest(edit=edit, recovery=recovery, reverse=reverse, field=field):
                rows = [P1, P2]
                if recovery:
                    rows = [dict(P1, item_id='W', product='пшеница', price=15000, volume=40),
                            dict(P2, item_id='B', price=12500, quality='фуражный')]
                left, right = rows
                item = right['item_id']
                self.start(rows=rows[::-1] if reverse else rows, field=field, order=bool(recovery))
                self.observe(field, 'Есть', self.say('stock-turn', 'Есть'))
                amount = 13000 if recovery else 14500
                text = f'{item}, цена {amount} ₽/т'
                quote = self.say('U7' if recovery else 'U4', text, revision=2)
                link = self.ask('price', quote, text + ', верно?', 'price-check', item=item)
                answer = self.say('U8' if recovery else 'U5', 'Да, верно')
                self.observe('price', amount, quote, table_key='offers', item_id=item, answer=answer, unit='₽/т', **link)
                ticket = self.claim_order() if recovery in ('pending', 'before', 'after') else None
                if recovery not in ('plain', 'pending'):
                    self.agree()
                self.close_line()
                packet = self.take()
                if edit != 'none':
                    self.edit_quality(edit)
                if ticket:
                    op, = packet['operations']
                    key = ticket['idempotency_key']
                    self.assertEqual((op['tool_refs'], op['state'], op['external_id']), ([ticket['tool_call_id']], 'unknown', None))
                    self.assertEqual(OperationStore(self.db).get(ACTOR, key)['state'], 'sent')
                    if recovery == 'before':
                        time.sleep(3.01)
                        self.assertGreater(OperationStore(self.db).recover(ACTOR, key)['version'], op['version'])
                    live = OperationStore(self.db).get(ACTOR, key)
                else:
                    self.assertEqual(packet['operations'], [])
                conflict = edit == 'P2'
                action = REVIEW if ticket or conflict else 'complete' if recovery == 'plain' else TODAY
                self.assertEqual(post_call.decide(self.db, ACTOR, packet)['next_action'], action)
                result = self.finalize(packet)
                if ticket:
                    self.assertEqual(OperationStore(self.db).get(ACTOR, key), live)
                reason = 'fact_conflict' if conflict else 'operation_unknown' if ticket else None
                card = self.applied(packet, result, GOODS, action, 'available', reason=reason)
                self.assertGreater(card['card_version'], 5 + int(edit != 'none'))
                imported, = self.imported['rows']
                for k in ('enterprise', 'phone', 'timezone'):
                    self.assertEqual(card[k], imported[k])
                    self.assertEqual(card['facts'][k]['source'], dict(import_id=self.imported['import_id'],
                                                                     row_number=imported['row_number']))
                self.assertEqual(card[field], 'Есть')
                lots = indexed(card['offers'])
                self.assertEqual(len(card['offers']), 2)
                self.assertEqual(lots[left['item_id']], dict(left, quality='семенной') if edit == 'P1' else left)
                self.assertEqual(lots[item], dict(right, quality='семенной') if conflict else dict(right, price=amount))
                self.assertEqual(card['delivery_rates'], [dict(item_id='P2', price=700)])
                path = f'offers/{item}/price'
                if conflict:
                    issue, = card.get('conflicts', result.get('conflicts', []))
                    self.assertEqual((issue['path'], issue['base_version'], issue['current_version']), (path, 5, 6))
                    self.assertEqual(issue['current']['value']['quality'], 'семенной')
                    self.assertEqual(issue['proposed'][-1]['value'], amount)
                    self.assertEqual(issue['proposed'][-1]['source']['statement'], quote)
                else:
                    fact = card['facts'][path]
                    self.assertEqual((fact['value'], fact['unit'], fact['confirmation']), (amount, '₽/т', 'confirmed'))
                    self.assertEqual((fact['source']['statement'], fact['source']['answer']), (quote, answer))
                    self.assertEqual([h['value'] for h in fact['history']], [right['price']])
                edited = None
                if recovery is None and edit == 'none':
                    edited = self.edit_quality('P2')
                    self.assertGreater(edited['card_version'], card['card_version'])
                if recovery == 'after':
                    time.sleep(3.01)
                    self.assertGreater(OperationStore(self.db).recover(ACTOR, key)['version'], op['version'])
                self.replay(packet, result)
                if edited is not None:
                    self.assertEqual(self.card(self.cid), edited)
                if ticket:
                    store = OperationStore(self.db)
                    self.assertEqual(store.at_hangup(ACTOR, dict(RUN, attempt_id=packet['attempt_id'])), packet['operations'])
                    self.assertEqual(store.get(ACTOR, key)['state'], 'sent' if recovery == 'pending' else 'unknown')
                self.assertEqual([r[0] for r in self.db.execute('SELECT tool_call_id FROM operation_calls')],
                                 [ticket['tool_call_id']] if ticket else [])

    def test_incomplete(self):
        for slot, loss, clarification in [(False, False, False), (True, False, False), (True, True, False),
                                          (True, False, True)]:
            with self.subTest(slot=slot, loss=loss, clarification=clarification):
                self.start(rows=[P1, dict(P2, vat=None)])
                self.observe(self.field, 'Есть', self.say('stock', 'Есть'))
                if slot:
                    self.agree()
                if clarification:
                    for turn in ('initial', 'retry'):
                        link = self.ask('vat', self.last, 'P2, НДС включён?', 'tax-' + turn, item='P2', base=turn == 'initial')
                        self.observe('vat', None, self.say(turn, 'Не знаю'), kind='unknown', reason='unknown_answer',
                                     item_id='P2', table_key='offers', **link)
                cut = self.ask('vat', self.last, 'P2, как указать НДС?', 'tax-cut', item='P2',
                               interrupted=True, base=not clarification)
                self.observe('vat', None, cut, kind='unknown', reason='playback_aborted',
                             item_id='P2', table_key='offers', **cut)
                self.close_line(loss=loss)
                packet = self.take()
                action = TODAY if slot and not loss else REVIEW
                self.assertEqual(post_call.decide(self.db, ACTOR, packet)['next_action'], action)
                result = self.finalize(packet)
                card = self.applied(packet, result, GOODS, action, 'available', reason='asr_review' if loss else None)
                self.assertEqual(indexed(card['offers']), {'P1': P1, 'P2': dict(P2, vat=None)})
                tax = card['facts']['offers/P2/vat']
                self.assertEqual((tax['value'], tax['confirmation'], tax['reason'], tax['source'], tax['clarifications']),
                                 (None, 'unknown', 'playback_aborted', cut, int(clarification)))
                pending = [q for q in card['questions'] if q['status'] == 'planned']
                self.assertEqual([(q['table_key'], q['item_id'], q['field']) for q in pending], [('offers', 'P2', 'vat')])
                if loss:
                    state = completion.state(self.db, ACTOR, packet)
                    self.assertEqual((state['hold_reason'], state['claim_returned_at']), ('asr_review', None))
                self.assertIsNone(self.db.execute('SELECT 1 FROM operation_calls').fetchone())
                self.replay(packet, result)

    def test_rollback(self):
        for ban in ('none', 'before_failure', 'before_recovery'):
            with self.subTest(ban=ban):
                self.start()
                # Даже одно новое поле больше страницы: фиксации неизбежно нужно место.
                size, = self.db.execute('PRAGMA page_size').fetchone()
                notes = 'Партии: ' + ', '.join(f'А-{n}' for n in range(size))
                self.observe('notes', notes, self.say('details', notes))
                self.agree()
                self.close_line()
                packet = self.take()
                if ban == 'before_failure':
                    refusal = self.refuse(packet)
                self.db.execute('VACUUM')
                self.assertEqual(self.db.execute('PRAGMA freelist_count').fetchone()[0], 0)
                pages, = self.db.execute('PRAGMA page_count').fetchone()
                self.assertEqual(self.db.execute(f'PRAGMA max_page_count={pages}').fetchone()[0], pages)
                before = self.effects()
                self.require_api()
                try:
                    failed = post_call.finalize(self.db, ACTOR, packet)
                except sqlite3.Error as exc:
                    self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_FULL)
                else:
                    self.assertNotEqual(failed['outcome'], 'applied')
                    self.assertIsNone(failed.get('decision_id'))
                self.assertFalse(self.db.in_transaction)
                self.db.close()
                self.reopen()
                self.assertEqual(self.effects(), before)
                state = completion.state(self.db, ACTOR, self.key)
                self.assertEqual((state['packet'], state['background'], state['decision_id'], state['claim_returned_at']),
                                 (packet, 'running', None, None))
                self.assertEqual(self.db.execute('SELECT holder,claim_version FROM recipients').fetchone()[:],
                                 (self.cid, packet['claim_version']))
                self.assertIsNone(completion.take(self.db, ACTOR, RUN))
                if ban == 'before_recovery':
                    refusal = self.refuse(packet)
                # Повтор из сохранённой работы, без перевыдачи пакета или смены фонового статуса тестом.
                recovered = state['packet']
                result = self.finalize(recovered)
                if ban == 'none':
                    card = self.applied(packet, result, BUSY, TODAY, 'meeting-rule')
                    self.check_due(self.jobs(self.cid)[1], self.target)
                else:
                    card = self.applied(packet, result, None, REVIEW, 'stop', refusal='refused_do_not_call')
                    row, = RefusalStore(self.db, now).list_refusals(ACTOR, RUN)
                    self.assertEqual(row['refusal_id'], refusal['refusal_id'])
                    self.assertEqual(self.db.execute('SELECT banned FROM recipients').fetchone()[0], 1)
                self.assertEqual(card['notes'], notes)
                self.assertEqual(card['facts']['notes']['history'], [])
                self.replay(packet, result)
