"""32. Карта 01-plan:24–50 → test_completion32.<класс>.<метод> (в скобках — subTest).

01 R-045 F5 PRD1                     Reservations.test_contact_locked
02 R-045 F4/F5 PRD2–4                Completion.test_line_sequence (ring)
03 R-045 F5 PRD5                     Completion.test_no_connection (status,order)
04 R-045 F5 PRD6–8                   Completion.test_review (status,limit,end)
05 R-045 F4/F5 ARCH19 PRD9,12        Completion.test_line_sequence (late)
06 R-045 F5 PRD10–11                 Completion.test_event_key (key), test_no_connection
07 R-059 F4 ARCH18 PRD13–14          Completion.test_confirmed_end (prior)
08 R-059 F4 PRD15–16                 Completion.test_confirmed_end (prior)
09 R-059 F4 PRD17–18                 Completion.test_wrong_line (field,value)
10 M-29 P16 ARCH1,2,7 QA17           Completion.test_two_marks (first), test_concurrent_marks
11 M-29 P16 ARCH3 FAIL15             Completion.test_confirmed_end (до voice_drained)
12 M-29 R-059 F5 ARCH4,5 PRD19–20    Completion.test_no_connection, test_answer_after_end
13 M-29 P16 ARCH8,9                  Completion.test_limit_after_return (kind)
14 N-19 M-29 NТ8 ARCH6 FAIL16,17 QA19 Reservations.test_reuse, Completion.test_old_check
15 N-19 NТ8 ARCH15 FAIL1,2           Deadlines.test_threshold, Completion.test_heartbeat
16 N-19 NТ8 FAIL3–6                  Reservations.test_time, Completion.test_heartbeat
17 N-19 P12 NТ8 ARCH16 FAIL7–9       Completion.test_restart, Reservations.test_reuse
18 N-19 P12 NТ8 FAIL10–13            Completion.test_restart (status), test_line_sequence
19 N-19 NТ8 ARCH17 FAIL14            Completion.test_checked_end
20 M-37 P12 ARCH21 QA4               Completion.test_operation_cutoff
21 M-37 P12 QA1–3                    Completion.test_target (field,value,before)
22 M-37 P12 PRD22 ARCH20 QA7–10      Deadlines.test_threshold, Completion.test_receipt_time
23 M-37 P12 QA5,6                    Completion.test_input (state)
24 M-37 N-14 NТ6 ARCH22 QA11,14,15   Completion.test_late_final (text)
25 N-14 NТ6 P16 ARCH13,14 PRD21 QA12,13 FAIL18 Completion.test_release_gates (gate),
                                       test_other_campaign, Reservations.test_human_end (human)
26 M-30 P16 ARCH10,11 QA18           Completion.test_background, Reservations.test_one_place
27 M-30 M-37 P16 ARCH12 QA16         Completion.test_replay, test_late_final

F4/F5 = AC-F-04/05, P12/P16 = AC-MP-12/16. Изолированная граница —
сохранённое намерение до подтверждения старта. Не доказывает dispatch → ARI,
DELETE, окончание инференса, перенос кадров и распознавание. Проверяются
входные события предметного ядра, а не получение их из внешних систем.
"""

import json
import time
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

from agrobot.delivery import update_time, validate_time
from agrobot.knowledge import KnowledgeStore
from agrobot.operations import OperationStore
from agrobot.publication import PublicationStore
from agrobot.read_references import bound_address, knowledge_reference
from agrobot.registry import PhoneRegistry
from agrobot.resources import balances, bind, release, reserve, set_limit
from agrobot.scheduler import select_next, tick
from agrobot.storage import begin_write, connect


COMMON = {'platform', 'owner', 'manager', 'campaign', 'run'}
LINE = {'oats', 'did'}
ALL = COMMON | LINE | {'compute'}
PHONE = '+1 202 555 01'
SOURCE = dict(profile_id='pbx32', source='ari32')
QUESTION = 'Сколько зерна осталось?'


def stamp():
    return datetime.now(UTC).isoformat()


def moment(value):
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def wait_until(deadline):
    remaining = (moment(deadline) - datetime.now(UTC)).total_seconds()
    if remaining > 0:
        time.sleep(remaining)


def fresh(test):
    folder = test.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
    path = Path(folder) / 'completion.sqlite'
    db = test.enterContext(closing(connect(path)))
    test.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
    return path, db, test.enterContext(closing(PhoneRegistry(path)))


def publication(test, actor, delivery):
    """Настоящие версии БЗ, права, конфигурация и закреплённый снимок."""
    owner, campaign = actor['owner_id'], actor['campaign_id']
    manager = 'buyer-' + owner
    profile = dict(identity=dict(name='Анна', organization='Зерно', position='Закупщик'),
                   role='Менеджер', language='ru', voice='local', timezone=delivery['timezone'],
                   skills=['order'], knowledge_base='', dids=[delivery['did']], limit=delivery['limit'])
    tool = dict(id='order', skill='order', mode='write', kind='rest', method='POST',
                url='https://orders.invalid/submit', secret_ref='orders',
                inputs=['lot', 'price'], params=dict(resource='lot', price='price'),
                result_paths=dict(status='status', external_id='order.id'), success_status='done',
                consent_required=True, retry_policy='none', idempotency_header='Idempotency-Key',
                conflict_policy='stop')
    blocks = dict(dialogue=dict(role='Закупка', goal='Цена', script='Сверить цену', branches={},
                                objections={}, knowledge_base='rates', source_id='rates'),
                  schema=dict(fields=[dict(key='lot', type='string'), dict(key='price', type='number')]),
                  funnel=dict(stages=['Б2']), actions=dict(tools=[tool]), delivery=delivery)
    versions = {}
    with closing(KnowledgeStore(test.path)) as kb:
        versions[manager] = kb.publish('manager', manager, 0, [])
        versions[campaign] = kb.publish('campaign', campaign, 0, [dict(
            id='rates', format='csv', commercial=True,
            content='resource,period,unit,price\nЯчмень,май,₽/т,13000\nОвёс,июнь,₽/т,13000')])
    rights = dict(skills=profile['skills'], dids=profile['dids'], blocked=False, kb_versions=versions)
    changes = dict(managers={manager: dict(expected_version=0, profile=profile)},
                   campaigns={campaign: dict(expected_version=0, manager_id=manager, blocks=blocks)})
    with closing(PublicationStore(test.path)) as pub:
        preview = pub.preview(owner, changes, rights)
        test.assertEqual(preview['errors'], [])
        test.assertEqual(pub.publish(owner, uuid4().hex, preview['token'], rights)['status'], 'config_published')
        snapshot = pub.confirm(pub.reserve(owner, campaign, rights), rights)
        test.assertEqual(snapshot['delivery'], delivery)
        return snapshot


def queue(test, *numbers, owner='A', campaign='grain', capacity=4, limit=2, end=None, pause=3,
          publish=True):
    """Начальные данные очереди. Никаких записей мест, исходов, звонков или событий линии."""
    actor = dict(owner_id=owner, campaign_id=campaign)
    scope = dict(actor, run_id='run-' + campaign)
    contacts = [test.registry.attach(owner, campaign, PHONE + f'{i:02}')[1] for i in numbers]
    zone = 'UTC' if datetime.now(UTC).hour < 22 else 'Europe/Moscow'
    delivery = dict(days=list(range(1, 8)), timezone=zone, window_start='00:00', window_end='23:59',
                    evening_start='18:00', did='D32', line_id=SOURCE['profile_id'], weight=1,
                    attempt_limit=limit, busy_minutes=5, no_answer_minutes=9, limit=capacity)
    snap = publication(test, actor, delivery) if publish else None
    start = datetime.now(UTC)
    params = dict(SOURCE, manager_id='buyer-' + owner, selection=contacts, starts_at=start.isoformat(),
                  did=delivery['did'], resource_limits=dict.fromkeys(ALL - {'run'}, capacity),
                  limit=capacity, attempt_limit=limit, busy_minutes=5, no_answer_minutes=9,
                  delivery=delivery, pause_minutes=pause)
    if end is not None:
        params['ends_at'] = (start + timedelta(minutes=end)).isoformat()
    if snap:
        params['snapshot_id'] = snap['snapshot_id']
    people = []
    with test.db as db:
        begin_write(db)
        run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state,version)
            VALUES(?,?,?,?,'running',?) RETURNING *''',
            (owner, campaign, scope['run_id'], json.dumps(params), 1 + len(contacts))).fetchone()
        bind(db, run)
        for cid in contacts:
            jid = f'job-{cid:04}'
            initial = dict(stage='Б2', line='queued', action=None, activity='active', card_version=5,
                           price=12600, context=dict(question=QUESTION))
            db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,?)',
                       (run['id'], cid, json.dumps(initial)))
            db.execute('INSERT INTO active_plans(contact_id,run_id,job_id) VALUES(?,?,?)',
                       (cid, scope['run_id'], jid))
            db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                VALUES(?,?,?,'initial',?,1)''', (run['id'], jid, cid, params['starts_at']))
            people.append(dict(actor=actor, scope=scope, run=run['id'], cid=cid, job_id=jid,
                               delivery=delivery, snap=snap, pause=pause))
    return people


def job(db, p):
    return db.execute('SELECT * FROM attempt_jobs WHERE run=:run AND job_id=:job_id', p).fetchone()


def run_row(db, p):
    return db.execute('SELECT * FROM attempt_runs WHERE id=:run', p).fetchone()


def card(db, p):
    row = db.execute('SELECT card FROM attempt_cards WHERE run=:run AND contact_id=:cid', p).fetchone()
    return json.loads(row[0])


def person(db, p):
    return dict(db.execute('''SELECT r.* FROM recipients r JOIN campaign_contacts USING(recipient_id)
        WHERE contact_id=:cid''', p).fetchone())


def plan(db, p):
    return db.execute('SELECT * FROM active_plans WHERE contact_id=:cid', p).fetchone()


def attempt(db, p):
    return db.execute('SELECT * FROM attempts WHERE run=:run AND job_id=:job_id', p).fetchone()


def calls(db, p):
    return [dict(r) for r in db.execute('SELECT * FROM attempt_calls WHERE run=:run AND contact_id=:cid', p)]


def place_set(db, p):
    return [row[0] for row in db.execute('''SELECT kind FROM resource_places JOIN resource_limits USING(resource_key)
        JOIN reservations USING(run,reservation_id,admission_version)
        WHERE run=:run AND job_id=:job_id AND released_at IS NULL ORDER BY kind''', p)]


def allocation(db, p):
    held = list(db.execute('SELECT * FROM reservations WHERE run=:run AND job_id=:job_id ORDER BY admission_version', p))
    return person(db, p), held, place_set(db, p), job(db, p), attempt(db, p), calls(db, p), card(db, p), plan(db, p)


def poll_job(db, p, settings=None):
    if settings is None:
        settings = dict(version=0, values=dict(pause_minutes=p['pause']))
    return tick(db, p['scope'], p['job_id'], p['delivery'], settings, {}, datetime.now(UTC))


def configure(test, p, **changes):
    row = test.db.execute('SELECT * FROM owner_time WHERE owner_id=:owner_id', p['actor']).fetchone()
    old = (dict(version=row['version'], values=json.loads(row['time_values'])) if row else
           dict(version=0, values=validate_time(dict(pause_minutes=p['pause']))))
    new = update_time(old, changes, old['version'])
    poll_job(test.db, p, new)
    saved = test.db.execute('SELECT * FROM owner_time WHERE owner_id=:owner_id', p['actor']).fetchone()
    test.assertEqual((saved['version'], json.loads(saved['time_values'])), (new['version'], new['values']))
    return new


def acquire(db, p, rid):
    with db:
        begin_write(db)
        return reserve(db, run_row(db, p), job(db, p), rid, datetime.now(UTC))


def hold(test, p):
    rid = 'res-' + p['job_id']
    test.assertEqual(acquire(test.db, p, rid), 'applied')
    return reservation(test, p)


def reservation(test, p):
    db = test.db
    row = db.execute('''SELECT * FROM reservations WHERE run=:run AND job_id=:job_id
                        AND released_at IS NULL''', p).fetchone()
    test.assertEqual(row['reservation_id'], 'res-' + p['job_id'])
    test.assertEqual(person(db, p)['holder'], p['cid'])
    test.assertCountEqual(place_set(db, p), ALL)
    key = {k: row[k] for k in ('job_id', 'reservation_id', 'claim_version', 'admission_version')}
    return dict(p, key=dict(key, scope=p['scope']), acquired=row['reserved_at'])


def unreserve(db, p):
    with db:
        begin_write(db)
        return release(db, run_row(db, p), job(db, p), p['key']['reservation_id'],
                       p['key']['claim_version'], datetime.now(UTC))


def previous_end(test, p, human):
    """История регистрации номера до текущего допуска, через команды PhoneRegistry."""
    actor = p['actor']
    scope = dict(actor, contact_id=p['cid'])
    context = dict(manager_id='buyer-A', manager_version=1, config_version=1, run_id='previous',
                   job_id='previous-job', plan_version=1, reservation_id='earlier', reservation_version=1,
                   attempt_id=uuid4().hex, source='registry')
    request = dict(kind='claim', scope=scope, expected_version=0, command_id=uuid4().hex,
                   cause_id='earlier', occurred_at=stamp(), payload=context)
    claimed = test.registry.claim(actor, request)
    test.assertEqual(claimed['outcome'], 'applied')
    held = test.registry.history(actor, p['cid'])[-1]
    proof = dict(context, human=human, ended_at=stamp(), call_id=uuid4().hex,
                 claim_version=held['claim_version'])
    finish = dict(kind='release', scope=scope, expected_version=claimed['version'], command_id=uuid4().hex,
                  cause_id=claimed['event_id'], occurred_at=stamp(), payload=proof)
    released = test.registry.release(actor, finish)
    test.assertEqual(released['outcome'], 'applied')
    test.assertEqual(test.registry.release(actor, finish), released)
    start, end = test.registry.history(actor, p['cid'])
    test.assertEqual(start, held)
    test.assertEqual(end['ended_at'], proof['ended_at'])
    test.assertEqual(end['human_ends'], {actor['campaign_id']: proof['ended_at']} if human else {})
    return end['ended_at']


def intent(test, p):
    """Вход из хранилища до старта: локальное намерение с выделенным ID линии.

    Это не проверка создания намерения. Нет ответа оператора, исхода, расхода,
    call_id, данных закрытия, отметок сверки или команд возврата в исходной БД.
    """
    db = test.db
    held = p if 'key' in p else hold(test, p)
    key = held['key']
    aid, line, eid = uuid4().hex, uuid4().hex, uuid4().hex
    payload = dict(job_id=p['job_id'], reservation_id=key['reservation_id'],
                   admission_version=key['admission_version'], claim_version=key['claim_version'],
                   plan_version=job(db, p)['plan_version'], snapshot_id=p['snap']['snapshot_id'], revision=1)
    at = stamp()
    command = dict(scope=p['scope'], command_id=uuid4().hex, kind='dispatch', payload=payload,
                   cause_id=key['reservation_id'], expected_version=run_row(db, p)['version'], occurred_at=at)
    with db:
        begin_write(db)
        db.execute('''UPDATE attempt_jobs SET state='dispatched',attempt_id=? WHERE run=? AND job_id=?''',
                   (aid, p['run'], p['job_id']))
        db.execute('''INSERT INTO attempts(run,job_id,contact_id,attempt_id,previous_line,status,
                       line_id,dispatched_at,dispatch_result) VALUES(?,?,?,?,'queued','queued',?,?,'unknown')''',
                   (p['run'], p['job_id'], p['cid'], aid, line, at))
        version, = db.execute('UPDATE attempt_runs SET version=version+1 WHERE id=:run RETURNING version', p).fetchone()
        db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,received_at,
                       applied_at,request_key,request,attempt_id,line_id) VALUES(?,?,?,'dispatch','applied',?,?,?,?,?,?,?)''',
                   (eid, p['run'], version, at, at, stamp(), 'command:' + command['command_id'],
                    json.dumps(command, sort_keys=True), aid, line))
        db.execute("INSERT INTO dispatch_receipts(event_id,reason) VALUES(?,'eligible')", (eid,))
    return dict(held, attempt_id=aid, line_id=line)


def operation_command(test, p):
    """Локальная команда с адресом из БЗ. Не обращается к REST."""
    origin_ns = time.monotonic_ns()
    snap = p['snap']
    manager, campaign = snap['manager_id'], snap['campaign_id']
    versions = snap['kb_versions']
    with closing(KnowledgeStore(test.path)) as kb:
        hits = kb.search('Ячмень', manager_id=manager, manager_version=versions[manager],
                         campaign_id=campaign, campaign_version=versions[campaign],
                         commercial=True, source_id=snap['source_id'])
    ref, _ = knowledge_reference(hits, 'Цена ячменя?', True, binding=bound_address(dict(resource='Ячмень')))
    test.assertEqual((ref['period'], ref['price']), ('май', '13000'))
    address = dict(table_key=None, item_id=None, field='price')
    fact = dict(turn_id='U8', revision=1, quote='Да, верно', time_ms=(time.monotonic_ns() - origin_ns) // 1_000_000)
    delta = dict(before=12600, value=int(ref['price']), confirmation=fact, unit=ref['unit'])
    terms = dict(unit=ref['unit'], period=ref['period'])
    offer = dict(delivery='playback_done', response_id=uuid4().hex, turn_id='U8', revision=1,
                 resource=ref['resource'], address=address, delta=delta, terms=terms, card_version=5)
    time.sleep(0.002)
    assent = dict(turn_id='U9', revision=1, quote='Оформляйте', time_ms=(time.monotonic_ns() - origin_ns) // 1_000_000)
    data = dict(topic_id='grain', tool_id='order', address=address, terms=terms, delta=delta, card_version=5,
                inputs=dict(lot=ref['resource'], price=delta['value']), resource=ref['resource'],
                consent=dict(proposal=offer, final=assent), reference=ref)
    return dict(command_id=uuid4().hex, cause_id=offer['response_id'], kind='prepare', expected_version=0,
                scope=dict(p['scope'], attempt_id=p['attempt_id']), payload=data, occurred_at=stamp())


class Reservations(unittest.TestCase):
    def setUp(self):
        self.path, self.db, self.registry = fresh(self)

    def test_contact_locked(self):
        first, = queue(self, 1)
        held = hold(self, first)
        p, q = queue(self, 1, 2, campaign='feed', publish=False)
        before = allocation(self.db, p)
        cursor = self.db.execute('SELECT * FROM queue_cursor').fetchone()
        result = poll_job(self.db, p)
        self.assertEqual((result['decision'], result['reason'], result['dial_not_before']),
                         ('wait', 'contact_locked', None))
        audit = self.db.execute('SELECT * FROM admission_decided WHERE run=:run AND job_id=:job_id', p).fetchone()
        due = moment(audit['conflict_at']) + timedelta(minutes=15)
        self.assertEqual((audit['limiter'], moment(audit['next_check_at']), result['next_check_at']),
                         ('contact_locked', due, due))
        self.assertEqual((audit['spent_before'], audit['spent_after'], audit['axes_after']), (0, 0, audit['axes_before']))
        self.assertEqual(acquire(self.db, p, 'other'), 'blocked')
        self.assertEqual(allocation(self.db, p), before)
        self.assertEqual(poll_job(self.db, p)['next_check_at'], due)
        self.assertEqual(self.db.execute('SELECT * FROM queue_cursor').fetchone(), cursor)
        self.assertEqual(select_next(self.db, datetime.now(UTC))['job_id'], q['job_id'])
        self.assertEqual(unreserve(self.db, held), 'applied')
        self.assertEqual(poll_job(self.db, p)['reason'], 'recheck_pending')
        self.assertIsNone(person(self.db, p)['holder'])

    def test_human_end(self):
        for human in (False, True):
            with self.subTest(human=human):
                if human:
                    self.path, self.db, self.registry = fresh(self)
                p, = queue(self, 1, pause=0)
                ended = previous_end(self, p, human)
                other, = queue(self, 1, campaign='feed', pause=0, publish=False)
                self.assertEqual(poll_job(self.db, p)['decision'], 'ready')
                decision = poll_job(self.db, other)
                self.assertIsNone(decision['next_check_at'])
                if human:
                    self.assertEqual((decision['decision'], decision['reason']), ('wait', 'cross_campaign_minutes'))
                    self.assertEqual(decision['dial_not_before'], moment(ended) + timedelta(minutes=60))
                    self.assertEqual(acquire(self.db, other, 'blocked'), 'blocked')
                    self.assertIsNone(person(self.db, other)['holder'])
                    self.assertEqual(place_set(self.db, other), [])
                    hold(self, p)
                else:
                    self.assertEqual(decision['decision'], 'ready')
                    hold(self, other)
                self.assertEqual(run_row(self.db, other)['spent'], 0)

    def test_one_place(self):
        p, = queue(self, 1, capacity=1)
        q, = queue(self, 2, campaign='wheat', capacity=1, publish=False)
        for item in (p, q):
            self.assertEqual(poll_job(self.db, item)['decision'], 'ready')
        self.assertEqual(select_next(self.db, datetime.now(UTC))['job_id'], p['job_id'])
        untouched = allocation(self.db, q)
        self.assertEqual(compete_for_place(self.path, p, q), ['applied', 'blocked'])
        held = reservation(self, p)
        self.assertEqual(allocation(self.db, q), untouched)
        self.assertIsNone(select_next(self.db, datetime.now(UTC)))
        self.assertEqual({b['kind']: b['used'] for b in balances(self.db, p['run'])}, dict.fromkeys(ALL, 1))
        self.assertEqual({b['kind']: b['used'] for b in balances(self.db, q['run'])},
                         {kind: int(kind not in ('campaign', 'run')) for kind in ALL})
        self.assertEqual(unreserve(self.db, held), 'applied')
        self.assertEqual(select_next(self.db, datetime.now(UTC))['job_id'], q['job_id'])
        current = hold(self, q)
        self.assertIsNone(person(self.db, p)['holder'])
        self.assertEqual(place_set(self.db, p), [])
        self.assertEqual({b['kind']: b['used'] for b in balances(self.db, q['run'])}, dict.fromkeys(ALL, 1))
        for item in (p, q):
            self.assertEqual((run_row(self.db, item)['spent'], plan(self.db, item)['spent']), (0, 0))
            self.assertIsNone(attempt(self.db, item))
        self.assertEqual(unreserve(self.db, current), 'applied')

    def test_reuse(self):
        p, = queue(self, 1)
        old = hold(self, p)
        self.assertEqual(unreserve(self.db, old), 'applied')
        self.assertEqual(unreserve(self.db, old), 'blocked')
        self.assertIsNone(person(self.db, p)['holder'])
        self.assertEqual(place_set(self.db, p), [])
        current = hold(self, p)
        self.assertEqual(current['key']['reservation_id'], old['key']['reservation_id'])
        for field in ('claim_version', 'admission_version'):
            self.assertGreater(current['key'][field], old['key'][field])
        before = allocation(self.db, current)
        with closing(connect(self.path)) as db:
            self.assertEqual(unreserve(db, old), 'blocked')
            self.assertEqual(allocation(db, current), before)
            self.assertEqual(run_row(db, p)['spent'], 0)
            self.assertEqual(unreserve(db, current), 'applied')
        self.assertIsNone(person(self.db, p)['holder'])
        self.assertTrue(all(b['used'] == 0 for b in balances(self.db, p['run'])))

    def test_time(self):
        p, = queue(self, 1)
        with warnings.catch_warnings(record=True) as issued:
            warnings.simplefilter('always')
            earlier = configure(self, p, stale_seconds=11)
            self.assertEqual(issued, [])
            self.assertEqual(earlier['values']['asr_final_seconds'], 3)
            latest = configure(self, p, stale_seconds=10)
            self.assertTrue(any('heartbeat' in str(w.message) for w in issued))
        poll_job(self.db, p, earlier)
        values = self.db.execute('SELECT version,time_values FROM owner_time').fetchone()
        self.assertEqual((values[0], json.loads(values[1])), (latest['version'], latest['values']))
        self.assertIsNone(person(self.db, p)['holder'])
        self.assertEqual(place_set(self.db, p), [])

    def test_intent_is_not_a_call(self):
        p, = queue(self, 1)
        p = intent(self, p)
        command = operation_command(self, p)
        with closing(OperationStore(self.path)) as store:
            self.assertEqual(store.prepare(p['actor'], command)['outcome'], 'forbidden')
            self.assertEqual(store.events(p['actor'], command['scope']), [])
        self.assertEqual(unreserve(self.db, p), 'blocked')
        self.assertEqual(poll_job(self.db, p)['decision'], 'hold')
        self.assertCountEqual(place_set(self.db, p), ALL)
        self.assertEqual(person(self.db, p)['holder'], p['cid'])
        self.assertEqual(card(self.db, p)['line'], 'queued')
        self.assertEqual(run_row(self.db, p)['spent'], 0)
        self.assertEqual(calls(self.db, p), [])
        self.assertIsNone(attempt(self.db, p)['ended_at'])


class Deadlines(unittest.TestCase):
    def setUp(self):
        try:
            from agrobot.reconciliation_deadlines import asr_deadline, reservation_deadline
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.reconciliation_deadlines':
                raise
            self.fail('Нет agrobot.reconciliation_deadlines: расчёты N-19 и M-37')
        self.final_due = asr_deadline
        self.check_due = reservation_deadline

    def test_threshold(self):
        # Фактические отметки системных часов с секундным разрешением, в мс.
        # Одно ожидание для обеих границ. Ни срок, ни будущее время не передаём как now.
        start = int(time.time()) * 1000
        limit, expired = self.check_due(acquired_ms=start, last_activity_ms=None, now_ms=start)
        self.assertIs(type(limit), int)
        self.assertEqual(limit - start, 60000)
        self.assertIs(expired, False)
        self.assertEqual(self.final_due(ended_ms=start, final_received_ms=None, now_ms=start),
                         (start + 3000, 'waiting'))
        time.sleep(0.2)
        early = time.time_ns() // 1_000_000
        self.assertLess(early, start + 3000)
        self.assertEqual(self.check_due(acquired_ms=start, last_activity_ms=early, now_ms=early),
                         (early + 60000, False))
        wait_until(datetime.fromtimestamp(start / 1000 + 3, UTC))
        edge = int(time.time()) * 1000
        self.assertEqual(edge - start, 3000, 'Для пробы нужен замер в секунду границы')
        self.assertEqual(self.check_due(acquired_ms=start, last_activity_ms=None, now_ms=edge, timeout_s=3),
                         (edge, True))
        self.assertEqual(self.check_due(acquired_ms=start, last_activity_ms=early, now_ms=edge, timeout_s=3),
                         (early + 3000, False))
        time.sleep(0.002)
        late = time.time_ns() // 1_000_000
        for received, expected in ((None, 'review'), (early, 'received'), (edge, 'received'), (late, 'review')):
            with self.subTest(received=received):
                self.assertEqual(self.final_due(ended_ms=start, final_received_ms=received, now_ms=late),
                                 (edge, expected))
        self.assertEqual(self.final_due(ended_ms=start, now_ms=edge, final_received_ms=edge), (edge, 'received'))
        self.assertEqual(self.final_due(ended_ms=start, now_ms=edge, final_received_ms=None), (edge, 'review'))
        self.assertEqual(self.final_due(ended_ms=start, now_ms=late, final_received_ms=edge, timeout_s=1),
                         (start + 1000, 'review'))


def event(db, p, kind, **fields):
    data = dict(p['key'], kind=kind, event_id=uuid4().hex, occurred_at=stamp())
    if 'attempt_id' in p:
        data.update(attempt_id=p['attempt_id'], line_id=p['line_id'])
        connected = calls(db, p)
        if connected:
            data['call_id'] = connected[0]['call_id']
    if kind == 'line':
        data.update(SOURCE)
    if kind in ('input_closed', 'partial', 'final'):
        data.update(session_id=data['call_id'], turn_id='U10', playback_epoch=1)
    if kind == 'input_closed':
        data.update(last_sequence=17, state='speech')
    if kind in ('partial', 'final'):
        data.update(revision=2, text='Спасибо')
    data.update(fields)
    return data


def submit_event(path, barrier, core, actor, data):
    with closing(connect(path)) as db:
        barrier.wait(timeout=10)
        return core.apply(db, actor, data)


def compete(path, barrier, p):
    with closing(connect(path)) as db:
        barrier.wait(timeout=10)
        return acquire(db, p, 'res-' + p['job_id'])


def compete_for_place(path, first, second):
    gate = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(compete, path, gate, candidate) for candidate in (first, second)]
        return [task.result(timeout=15) for task in jobs]


class Completion(unittest.TestCase):
    def setUp(self):
        try:
            import agrobot.completion as completion
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.completion':
                raise
            self.fail('Нет agrobot.completion: apply, poll, state, take для этапа 32')
        self.core = completion

    def create(self, *numbers, **params):
        self.path, self.db, self.registry = fresh(self)
        people = queue(self, *numbers, **params)
        if people[0]['pause'] != 3:
            configure(self, people[0], pause_minutes=people[0]['pause'])
        return people

    def view(self, p):
        result = self.core.state(self.db, p['actor'], p['key'])
        self.assertLessEqual({'line_ended', 'voice_drained', 'last_activity_at', 'check_at', 'check_id',
                              'asr_due_at', 'asr', 'hold_reason', 'packet', 'background'}, result.keys())
        return result

    def send(self, p, data, expected='applied'):
        receipt = self.core.apply(self.db, p['actor'], data)
        self.assertLessEqual({'event_id', 'version', 'outcome'}, receipt.keys())
        if expected is not None:
            self.assertEqual(receipt['outcome'], expected, (data, receipt))
        if receipt['outcome'] == 'applied':
            self.assertIs(type(receipt['version']), int)
            self.assertTrue(receipt['event_id'])
        return receipt

    def deliver(self, p, kind, **fields):
        data = event(self.db, p, kind, **fields)
        self.send(p, data)
        return data

    def line(self, p, status):
        return self.deliver(p, 'line', status=status)

    def connected(self, p):
        p = intent(self, p)
        self.line(p, 'dial_started')
        self.line(p, 'answered')
        self.assertEqual(len(calls(self.db, p)), 1)
        return p

    def poll(self, p):
        result = self.core.poll(self.db, p['actor'], p['scope'])
        self.assertIsInstance(result, list)
        return result

    def take(self, p):
        return self.core.take(self.db, p['actor'], p['scope'])

    def packet(self, p):
        packet = self.take(p)
        self.assertIsInstance(packet, dict)
        self.assertEqual(packet, self.view(p)['packet'])
        self.assertTrue(packet['event_id'])
        self.assertEqual(packet['attempt_id'], p['attempt_id'])
        self.assertEqual(packet['line_id'], p['line_id'])
        record = attempt(self.db, p)
        self.assertEqual(packet['technical_status'], record['status'])
        for key in ('started_at', 'ended_at'):
            self.assertIsNotNone(record[key])
            self.assertEqual(moment(packet[key]), moment(record[key]))
        return packet

    def decide(self, p, resolved=True):
        return self.deliver(p, 'result_applied', decision_id=uuid4().hex, resolved=resolved)

    def keeping(self, p):
        r = person(self.db, p)
        self.assertEqual((r['holder'], r['claim_version']), (p['cid'], p['key']['claim_version']))
        self.assertFalse(self.registry.admission(p['actor'], p['cid'])['allowed'])

    def resources(self, p, expected, other=()):
        self.assertCountEqual(place_set(self.db, p), expected)
        used = {b['kind']: b['used'] for b in balances(self.db, p['run'])}
        self.assertEqual(used, {kind: int(kind in expected) + int(kind in other) for kind in ALL})

    def axes(self, p, status, action, spent):
        saved = card(self.db, p)
        self.assertEqual((saved['line'], saved['action'], saved['stage'], saved['activity']),
                         (status, action, 'Б2', 'active'))
        self.assertEqual(saved['context'], dict(question=QUESTION))
        row = self.db.execute('SELECT spent FROM attempt_cards WHERE run=:run AND contact_id=:cid', p).fetchone()
        self.assertEqual((row[0], run_row(self.db, p)['spent']), (spent, spent))
        self.assertEqual(attempt(self.db, p)['status'], status)

    def test_line_sequence(self):
        for ring in (False, True):
            with self.subTest(ring=ring):
                p, = self.create(1)
                p = intent(self, p)
                self.axes(p, 'queued', None, 0)
                started = self.line(p, 'dial_started')
                self.axes(p, 'dialing', None, 1)
                self.send(p, dict(started, event_id=uuid4().hex), 'duplicate')
                if ring:
                    self.line(p, 'ringing')
                    self.axes(p, 'ringing', None, 1)
                self.assertEqual(calls(self.db, p), [])
                answered = self.line(p, 'answered')
                self.axes(p, 'answered', None, 1)
                call, = calls(self.db, p)
                self.assertTrue(call['call_id'])
                self.assertEqual((call['attempt_id'], moment(call['answered_at'])),
                                 (p['attempt_id'], moment(answered['occurred_at'])))
                self.assertFalse(card(self.db, p).get('human'))
                before = allocation(self.db, p)
                self.send(p, dict(answered, event_id=uuid4().hex), 'duplicate')
                for late in ('ringing', 'busy', 'failed'):
                    with self.subTest(late=late):
                        self.send(p, event(self.db, p, 'line', status=late), 'late' if late == 'ringing' else 'reconcile')
                        self.assertEqual(allocation(self.db, p), before)
                        self.assertIsNone(self.take(p))
                self.axes(p, 'answered', None, 1)

    def test_no_connection(self):
        for status, minutes in (('busy', 5), ('no_answer', 9)):
            for order in ('status', 'end'):
                with self.subTest(status=status, order=order):
                    p, = self.create(1)
                    p = intent(self, p)
                    self.line(p, 'dial_started')
                    self.line(p, 'ringing')
                    outcome = event(self.db, p, 'line', status=status, sequence=3)
                    time.sleep(0.002)
                    end = event(self.db, p, 'line', status='line_ended', sequence=4)
                    first, last = (outcome, end) if order == 'status' else (end, outcome)
                    ack = self.send(p, first)
                    self.assertEqual(self.send(p, first), ack)
                    self.assertIsNone(self.take(p))
                    self.assertEqual(self.db.execute('SELECT count(*) FROM attempt_jobs').fetchone()[0], 1)
                    self.keeping(p)
                    if order == 'status':
                        self.assertIsNone(attempt(self.db, p)['ended_at'])
                        self.assertFalse(self.view(p)['line_ended'])
                        self.assertTrue(LINE | COMMON <= set(place_set(self.db, p)))
                    else:
                        self.resources(p, ALL - LINE)
                        self.assertFalse(self.view(p)['voice_drained'])
                    self.send(p, last)
                    self.axes(p, status, 'retry', 1)
                    self.resources(p, set())
                    self.keeping(p)
                    self.assertEqual(calls(self.db, p), [])
                    self.assertEqual(moment(attempt(self.db, p)['ended_at']), moment(end['occurred_at']))
                    retry, = self.db.execute("SELECT * FROM attempt_jobs WHERE basis='retry'")
                    self.assertNotEqual(retry['job_id'], p['job_id'])
                    self.assertEqual(retry['job_id'], plan(self.db, p)['job_id'])
                    self.assertEqual((retry['attempt_id'], retry['plan_version'], retry['contact_id']), (None, 2, p['cid']))
                    self.assertEqual(moment(retry['due_at']), moment(end['occurred_at']) + timedelta(minutes=minutes))
                    self.assertEqual(acquire(self.db, dict(p, job_id=retry['job_id']), 'early'), 'blocked')
                    self.send(p, dict(outcome, event_id=uuid4().hex), 'duplicate')
                    self.send(p, event(self.db, p, 'line', status='ringing'), 'late')
                    self.assertEqual(list(self.db.execute("SELECT * FROM attempt_jobs WHERE basis='retry'")), [retry])
                    packet = self.packet(p)
                    for name in ('call_id', 'recording_ref', 'transcript_ref'):
                        self.assertIsNone(packet[name])
                    self.assertEqual(packet['operations'], [])
                    self.assertEqual(self.db.execute('SELECT count(*) FROM attempts').fetchone()[0], 1)

    def test_review(self):
        for status, limit, end in (('busy', 1, None), ('no_answer', 2, 4),
                                   ('rejected', 2, None), ('failed', 2, None)):
            with self.subTest(status=status, limit=limit, end=end):
                p, = self.create(1, limit=limit, end=end)
                p = intent(self, p)
                self.line(p, 'dial_started')
                self.line(p, status)
                self.line(p, 'line_ended')
                self.axes(p, status, 'manager_review', 1)
                self.assertIsNone(plan(self.db, p))
                self.assertEqual(list(self.db.execute("SELECT * FROM attempt_jobs WHERE basis='retry'")), [])
                self.assertEqual(list(self.db.execute('SELECT * FROM refusals')), [])
                self.assertFalse(person(self.db, p)['banned'])
                self.assertEqual(calls(self.db, p), [])
                self.resources(p, set())
                if status == 'failed':
                    diagnostic = self.db.execute('''SELECT request FROM attempt_events WHERE attempt_id=:attempt_id
                        AND json_extract(request,'$.status')='failed' AND outcome='applied' ''', p).fetchone()
                    self.assertEqual(json.loads(diagnostic[0])['line_id'], p['line_id'])

    def test_answer_after_end(self):
        p, = self.create(1)
        p = intent(self, p)
        self.line(p, 'dial_started')
        answer = event(self.db, p, 'line', status='answered', sequence=2)
        end = self.deliver(p, 'line', status='line_ended', sequence=3)
        self.assertIsNone(self.take(p))
        self.resources(p, ALL - LINE)
        self.send(p, answer)
        self.axes(p, 'answered', None, 1)
        self.assertEqual(len(calls(self.db, p)), 1)
        self.assertEqual(attempt(self.db, p)['ended_at'], end['occurred_at'])
        self.resources(p, ALL - LINE)
        self.keeping(p)

    def test_event_key(self):
        for key in ('unique', 'missing', 'boolean', 'collision'):
            with self.subTest(key=key):
                p, = self.create(1)
                p = intent(self, p)
                self.deliver(p, 'line', status='dial_started', sequence=0)
                data = event(self.db, p, 'line', status='answered')
                del data['event_id']
                if key != 'missing':
                    data['sequence'] = {'unique': 1, 'boolean': True, 'collision': 0}[key]
                if key == 'unique':
                    reply = self.send(p, data)
                    self.assertEqual(self.send(p, data), reply)
                    self.assertEqual(len(calls(self.db, p)), 1)
                    self.send(p, dict(data, status='busy'), 'reconcile')
                    self.axes(p, 'answered', None, 1)
                else:
                    self.send(p, data, 'reconcile')
                    self.assertEqual(calls(self.db, p), [])
                    self.axes(p, 'dialing', None, 1)
                self.resources(p, ALL)
                self.keeping(p)

    def test_confirmed_end(self):
        for prior in (None, 'requested', 'timeout', 'disconnected'):
            with self.subTest(prior=prior):
                p, = self.create(1)
                p = self.connected(p)
                if prior:
                    self.send(p, event(self.db, p, 'line', status=prior), None)
                    self.poll(p)
                    self.assertIsNone(attempt(self.db, p)['ended_at'])
                    self.assertIsNone(person(self.db, p)['last_ended_at'])
                    self.assertFalse(self.view(p)['line_ended'])
                    self.resources(p, ALL)
                    self.assertIsNone(self.take(p))
                end = self.line(p, 'line_ended')
                self.assertEqual(attempt(self.db, p)['ended_at'], end['occurred_at'])
                self.assertTrue(self.view(p)['line_ended'])
                self.assertFalse(self.view(p)['voice_drained'])
                self.resources(p, ALL - LINE)
                self.keeping(p)
                self.assertEqual(self.db.execute("SELECT count(*) FROM attempt_events WHERE kind='dispatch'").fetchone()[0], 1)

    def test_wrong_line(self):
        p, q = self.create(1, 2)
        p = self.connected(p)
        q = self.connected(q)
        valid = event(self.db, p, 'line', status='line_ended')
        original = allocation(self.db, p), allocation(self.db, q)
        for field, value in (('source', 'other'), ('profile_id', 'foreign'), ('line_id', q['line_id']),
                             ('attempt_id', q['attempt_id']), ('call_id', calls(self.db, q)[0]['call_id']),
                             ('job_id', q['job_id']), ('reservation_id', q['key']['reservation_id']),
                             ('admission_version', q['key']['admission_version']), ('claim_version', True),
                             ('admission_version', float(p['key']['admission_version'])), ('line_id', []),
                             ('line_id', ''), ('occurred_at', p['acquired'])):
            with self.subTest(field=field, value=value):
                data = dict(valid, event_id=uuid4().hex)
                data[field] = value
                self.assertNotEqual(self.send(p, data, None)['outcome'], 'applied')
                self.assertEqual((allocation(self.db, p), allocation(self.db, q)), original)
        foreign = dict(p['actor'], owner_id='B')
        self.assertEqual(self.core.apply(self.db, foreign, valid)['outcome'], 'forbidden')
        self.assertEqual((allocation(self.db, p), allocation(self.db, q)), original)
        self.send(p, valid)
        self.resources(p, ALL - LINE, ALL)
        self.assertEqual(allocation(self.db, q), original[1])

    def test_two_marks(self):
        for first in ('line', 'voice_drained'):
            with self.subTest(first=first):
                p, q = self.create(1, 2, capacity=2)
                p, q = self.connected(p), self.connected(q)
                neighbor = allocation(self.db, q)
                marks = [event(self.db, p, 'line', status='line_ended'), event(self.db, p, 'voice_drained')]
                if first != 'line':
                    marks.reverse()
                self.resources(p, ALL, ALL)
                for step, data in enumerate(marks):
                    after = set() if step else ALL - (LINE if first == 'line' else {'compute'})
                    ack = self.send(p, data)
                    self.resources(p, after, ALL)
                    self.keeping(p)
                    before = allocation(self.db, p)
                    self.assertEqual(self.send(p, data), ack)
                    self.send(p, dict(data, event_id=uuid4().hex), None)
                    self.assertEqual(allocation(self.db, p), before)
                    self.assertEqual(allocation(self.db, q), neighbor)
                    view = self.view(p)
                    self.assertEqual(bool(view['line_ended']), bool(step) or first == 'line')
                    self.assertEqual(bool(view['voice_drained']), bool(step) or first == 'voice_drained')
                    self.resources(p, after, ALL)
                with closing(connect(self.path)) as db:
                    self.assertEqual(place_set(db, p), [])
                    self.assertCountEqual(place_set(db, q), ALL)
                    self.assertEqual(run_row(db, p)['spent'], 2)

    def together(self, *entries):
        gate = Barrier(len(entries))
        with ThreadPoolExecutor(max_workers=len(entries)) as pool:
            jobs = [pool.submit(submit_event, self.path, gate, self.core, p['actor'], data) for p, data in entries]
            return [work.result(timeout=15) for work in jobs]

    def test_concurrent_marks(self):
        p, = self.create(1)
        p = self.connected(p)
        self.deliver(p, 'input_closed', state='no_speech')
        end = event(self.db, p, 'line', status='line_ended')
        drained = event(self.db, p, 'voice_drained')
        a, b, repeated = self.together((p, end), (p, drained), (p, end.copy()))
        self.assertEqual(a, repeated)
        self.assertEqual((a['outcome'], b['outcome']), ('applied', 'applied'))
        self.resources(p, set())
        self.keeping(p)
        self.assertEqual(self.packet(p)['call_id'], end['call_id'])
        self.assertIsNone(self.take(p))
        self.assertEqual(attempt(self.db, p)['ended_at'], end['occurred_at'])

    def test_limit_after_return(self):
        for kind in ('did', 'compute'):
            with self.subTest(kind=kind):
                p, q = self.create(1, 2, capacity=2)
                p = self.connected(p)
                q = hold(self, q)
                self.line(p, 'line_ended')
                row, = [b for b in balances(self.db, p['run']) if b['kind'] == kind]
                with self.db:
                    begin_write(self.db)
                    result = set_limit(self.db, row['resource_key'], 1, row['version'], datetime.now(UTC))
                self.assertEqual(result['outcome'], 'applied')
                self.assertEqual(result['revoked'], [] if kind == 'did' else [q['key']['reservation_id']])
                self.assertEqual(acquire(self.db, p, 'again'), 'blocked')
                self.assertEqual(unreserve(self.db, p), 'blocked')
                self.assertNotEqual(job(self.db, p)['state'], 'waiting')
                self.resources(p, ALL - LINE, ALL if kind == 'did' else ())
                self.keeping(p)
                self.deliver(p, 'voice_drained')
                if kind == 'compute':
                    self.assertIsNone(person(self.db, q)['holder'])
                    q = hold(self, q)
                self.keeping(q)
                self.resources(p, set(), ALL)

    def test_heartbeat(self):
        p, q, settings_job = self.create(1, 2, 3)
        p = hold(self, p)
        q = hold(self, q)
        origin = moment(p['acquired'])
        deadline = moment(self.view(p)['check_at'])
        quiet = moment(q['acquired'])
        self.assertEqual(moment(self.view(q)['check_at']), quiet + timedelta(seconds=60))
        self.assertGreater(deadline, origin + timedelta(seconds=59))
        self.assertEqual(deadline, origin + timedelta(seconds=60))
        self.assertEqual(self.poll(p), [])
        wait_until(origin + timedelta(seconds=10))
        beat = event(self.db, p, 'heartbeat')
        self.assertEqual(moment(self.view(p)['check_at']), deadline)
        first = self.send(p, beat)
        confirmed = moment(self.view(p)['last_activity_at'])
        self.assertGreaterEqual(confirmed, origin + timedelta(seconds=10))
        self.assertEqual(moment(self.view(p)['check_at']), confirmed + timedelta(seconds=60))
        configure(self, settings_job, stale_seconds=20)
        self.assertEqual(self.poll(p), [])
        self.assertEqual(moment(self.view(p)['check_at']), confirmed + timedelta(seconds=20))
        self.assertEqual(moment(self.view(q)['check_at']), quiet + timedelta(seconds=20))
        self.deliver(p, 'heartbeat')
        recent = moment(self.view(p)['last_activity_at'])
        self.assertGreater(recent, confirmed)
        self.assertEqual(self.send(p, beat), first)
        self.assertEqual(moment(self.view(p)['check_at']), recent + timedelta(seconds=20))
        with self.assertWarnsRegex(UserWarning, 'heartbeat'):
            configure(self, settings_job, stale_seconds=10)
        wait_until(quiet + timedelta(seconds=10))
        pending, = self.poll(p)
        self.assertTrue(pending['event_id'])
        self.assertTrue(self.view(q)['check_id'])
        self.assertIsNone(self.view(p)['check_id'])
        self.assertEqual(moment(self.view(p)['check_at']), recent + timedelta(seconds=10))
        self.resources(p, ALL, ALL)
        self.keeping(q)
        self.keeping(p)

    def short_check(self, p):
        with self.assertWarnsRegex(UserWarning, 'heartbeat'):
            configure(self, p, stale_seconds=1)

    def due(self, *people):
        self.assertEqual(self.poll(people[0]), [])
        times = [moment(self.view(p)['check_at']) for p in people]
        for p, due in zip(people, times):
            self.assertIsNone(self.view(p)['check_id'])
            self.assertEqual(due, moment(self.view(p)['last_activity_at'] or p['acquired']) + timedelta(seconds=1))
        wait_until(max(times))
        checks = self.poll(people[0])
        self.assertEqual(len(checks), len(people))
        for receipt in checks:
            self.assertTrue(receipt['event_id'])
            self.assertIs(type(receipt['version']), int)
        ids = [self.view(p)['check_id'] for p in people]
        self.assertTrue(all(ids))
        self.assertEqual(len(set(ids)), len(people))
        for p in people:
            self.keeping(p)
            self.assertCountEqual(place_set(self.db, p), ALL)
        return ids

    def test_old_check(self):
        p, = self.create(1)
        self.short_check(p)
        old = hold(self, p)
        check, = self.due(old)
        # У этого поколения нет даже намерения; отмена под версией исключает передачу.
        answer = event(self.db, old, 'reconciliation', check_id=check, status='not_sent')
        self.assertEqual(unreserve(self.db, old), 'applied')
        current = hold(self, p)
        self.assertGreater(current['key']['claim_version'], old['key']['claim_version'])
        self.assertGreater(current['key']['admission_version'], old['key']['admission_version'])
        before = allocation(self.db, current)
        deadline = self.view(current)['check_at']
        for data in (answer, event(self.db, old, 'heartbeat'), event(self.db, old, 'voice_drained'),
                     event(self.db, current, 'reconciliation', check_id=check, status='not_sent')):
            with self.subTest(kind=data['kind'], version=data['admission_version']):
                self.assertNotEqual(self.send(current, data, None)['outcome'], 'applied')
                self.assertEqual(allocation(self.db, current), before)
                self.assertEqual(self.view(current)['check_at'], deadline)
        for field in ('admission_version', 'claim_version'):
            with self.subTest(stale=field):
                data = event(self.db, current, 'heartbeat')
                data[field] = old['key'][field]
                self.assertNotEqual(self.send(current, data, None)['outcome'], 'applied')
                self.assertEqual(self.view(current)['check_at'], deadline)
                self.assertEqual(allocation(self.db, current), before)
        new_check, = self.due(current)
        self.assertNotEqual(new_check, check)
        before = allocation(self.db, current)
        wrong = event(self.db, current, 'reconciliation', check_id=check, status='not_sent')
        self.assertNotEqual(self.send(current, wrong, None)['outcome'], 'applied')
        self.assertEqual(self.view(current)['check_id'], new_check)
        self.assertEqual(allocation(self.db, current), before)
        self.assertEqual(run_row(self.db, current)['spent'], 0)
        self.assertIsNone(self.take(current))

    def test_restart(self):
        unknown, active, unsent = self.create(1, 2, 3)
        self.short_check(unknown)
        unknown, active, unsent = intent(self, unknown), intent(self, active), hold(self, unsent)
        self.line(active, 'dial_started')
        self.db.close()
        self.db = self.enterContext(closing(connect(self.path)))
        a, b, c = self.due(unknown, active, unsent)
        for p, check, status in ((unknown, b, 'not_sent'), (unknown, a, 'not_sent'),
                                 (unknown, a, 'unknown'), (active, b, 'active')):
            with self.subTest(status=status, check=check):
                data = event(self.db, p, 'reconciliation', check_id=check, status=status)
                if status == 'not_sent':
                    data['proven'] = True
                self.send(p, data, None)
                self.keeping(p)
                self.assertCountEqual(place_set(self.db, p), ALL)
                self.assertIsNone(attempt(self.db, p)['ended_at'])
                self.assertEqual(unreserve(self.db, p), 'blocked')
        self.assertTrue(self.view(unknown)['hold_reason'])
        self.assertIsNone(attempt(self.db, unknown)['started_at'])
        self.assertEqual(run_row(self.db, unknown)['spent'], 1)
        self.assertEqual(acquire(self.db, unknown, 'second'), 'blocked')
        self.assertEqual(self.db.execute("SELECT count(*) FROM attempt_events WHERE kind='dispatch'").fetchone()[0], 2)
        self.assertIsNone(self.take(unknown))
        self.assertIsNone(attempt(self.db, unsent))
        self.deliver(unsent, 'reconciliation', check_id=c, status='not_sent')
        self.assertEqual(place_set(self.db, unsent), [])
        self.assertIsNone(person(self.db, unsent)['holder'])
        self.assertEqual(job(self.db, unsent)['state'], 'waiting')
        self.assertEqual(plan(self.db, unsent)['spent'], 0)
        self.assertEqual(unreserve(self.db, unsent), 'blocked')
        start = self.line(unknown, 'dial_started')
        self.send(unknown, dict(start, event_id=uuid4().hex), 'duplicate')
        self.assertEqual(run_row(self.db, unknown)['spent'], 2)
        self.assertEqual(attempt(self.db, unknown)['started_at'], start['occurred_at'])
        self.keeping(unknown)

    def test_checked_end(self):
        p, = self.create(1)
        self.short_check(p)
        p = self.connected(p)
        self.deliver(p, 'input_closed')
        end = event(self.db, p, 'line', status='line_ended')
        check, = self.due(p)
        self.send(p, event(self.db, p, 'reconciliation', status='ended', check_id=check), None)
        self.assertIsNone(attempt(self.db, p)['ended_at'])
        self.resources(p, ALL)
        self.send(p, end)
        self.resources(p, ALL - LINE)
        self.keeping(p)
        self.assertEqual(moment(self.view(p)['asr_due_at']), moment(end['occurred_at']) + timedelta(seconds=3))
        self.deliver(p, 'final')
        self.deliver(p, 'voice_drained')
        self.packet(p)
        self.decide(p)
        self.keeping(p)
        q, = queue(self, 1, campaign='second', publish=False)
        for repeat in (False, True):
            with self.subTest(repeat=repeat):
                if repeat:
                    self.send(p, dict(end, event_id=uuid4().hex), 'duplicate')
                self.assertEqual(attempt(self.db, p)['ended_at'], end['occurred_at'])
                decision = poll_job(self.db, q)
                self.assertIsNone(decision['next_check_at'])
                self.assertNotEqual(decision['decision'], 'ready')
                self.assertEqual(decision['dial_not_before'], moment(end['occurred_at']) + timedelta(minutes=3))

    def test_operation_cutoff(self):
        p, = self.create(1)
        configure(self, p, asr_final_seconds=10)
        p = self.connected(p)
        actor = p['actor']
        cmd = operation_command(self, p)
        scope = cmd['scope']
        with closing(PublicationStore(self.path)) as pub:
            current = pub.current(actor['owner_id'], actor['campaign_id'])
        live = dict(actor, skills=current['profile']['skills'], tools=current['blocks']['actions']['tools'],
                    blocked=False)
        with closing(OperationStore(self.path)) as store:
            origin = store.conversation(actor, scope, p['snap'])
            self.assertEqual(origin['reservation_version'], p['key']['admission_version'])
            self.assertEqual(origin['call_id'], calls(self.db, p)[0]['call_id'])
            prepared = store.prepare(actor, cmd)
            self.assertEqual(prepared['state'], 'prepared')
            key = prepared['idempotency_key']
            sent = store.claim(actor, key, live=live, current=cmd['payload'])
            self.assertEqual(sent['state'], 'sent')
            self.assertTrue(sent['tool_call_id'])
            closed = self.deliver(p, 'input_closed')
            end = self.line(p, 'line_ended')
            self.assertEqual(self.view(p)['asr'], 'waiting')
            self.assertIsNone(self.take(p))
            cut = store.at_hangup(actor, scope)
            original, = cut
            self.assertEqual((original['version'], original['state'], original['review'], original['external_id']),
                             (sent['version'], 'unknown', True, None))
            self.assertEqual(original['tool_call_id'], sent['tool_call_id'])
            self.assertIsNone(original['next'])
            self.assertIsNone(original['pending_id'])
            self.assertFalse(store.audible(actor, key, sent))
            with self.assertRaisesRegex(ValueError, 'inactive_call'):
                store.conversation(actor, scope, p['snap'])
        # Реальное истечение билета, не успешный ответ внешнего API.
        wait_until(moment(end['occurred_at']) + timedelta(seconds=3))
        with closing(OperationStore(self.path)) as store:
            later = store.recover(actor, key)
            self.assertGreater(later['version'], original['version'])
            self.assertEqual(store.events(actor, scope)[-1]['kind'], 'operation_reconciled')
            self.assertEqual(store.at_hangup(actor, scope), cut)
            self.assertNotEqual(store.get(actor, key), original)
            self.assertNotEqual(store.claim(actor, key, live=live, current=cmd['payload'])['outcome'], 'applied')
        # На момент сборки текущая версия уже другая, в пакете нужна версия на отбой.
        self.assertIsNone(self.take(p))
        self.deliver(p, 'final')
        self.deliver(p, 'voice_drained')
        packet = self.packet(p)
        self.assertEqual(packet['operations'], cut)
        self.assertEqual(packet['last_sequence'], closed['last_sequence'])
        self.assertEqual(packet['call_id'], origin['call_id'])
        self.send(p, dict(closed, last_sequence=18, event_id=uuid4().hex), None)
        self.assertEqual(self.db.execute('SELECT count(*) FROM operation_calls').fetchone()[0], 1)
        self.assertEqual(self.view(p)['packet'], packet)
        self.assertIsNone(self.take(p))

    def test_target(self):
        for before in (True, False):
            with self.subTest(before=before):
                p, q = self.create(1, 2, pause=0)
                p, q = self.connected(p), self.connected(q)
                self.deliver(q, 'input_closed')
                self.deliver(q, 'final', text='Продолжим позже')
                self.deliver(p, 'input_closed')
                if before:
                    self.deliver(p, 'final')
                    self.assertIsNone(self.take(p))
                end = self.line(p, 'line_ended')
                if not before:
                    self.assertEqual(self.view(p)['asr'], 'waiting')
                    self.assertIsNone(self.take(p))
                    self.keeping(p)
                    neighbor = self.view(q)
                    for field, value in (('turn_id', 'U9'), ('session_id', calls(self.db, q)[0]['call_id']),
                                         ('playback_epoch', 0), ('playback_epoch', True), ('revision', False),
                                         ('text', ['Не звоните']), ('text', ''), ('turn_id', None), ('kind', 'partial')):
                        with self.subTest(field=field, value=value):
                            data = event(self.db, p, 'final', revision=1, text='Не звоните')
                            data[field] = value
                            self.send(p, data, None)
                            self.assertEqual(self.view(p)['asr'], 'waiting')
                            self.assertIsNone(self.take(p))
                            self.assertEqual(self.view(q), neighbor)
                            self.assertFalse(person(self.db, p)['banned'])
                            self.assertEqual(list(self.db.execute('SELECT * FROM refusals')), [])
                    wait_until(moment(end['occurred_at']) + timedelta(milliseconds=200))
                    self.deliver(p, 'final', text='Не звоните')
                    self.assertTrue(person(self.db, p)['banned'])
                    self.assertIsNone(plan(self.db, p))
                    self.assertFalse(person(self.db, q)['banned'])
                self.assertEqual(self.view(p)['asr'], 'received')
                self.assertEqual(bool(person(self.db, p)['banned']), not before)
                packet = self.packet(p)
                self.assertEqual(packet['call_id'], end['call_id'])
                self.assertEqual(packet['last_sequence'], 17)
                self.assertNotIn('Продолжим позже', json.dumps(packet, ensure_ascii=False))
                self.keeping(q)

    def test_receipt_time(self):
        early, late, delayed, settings_job = self.create(1, 2, 3, 4, pause=0)
        early, late, delayed = self.connected(early), self.connected(late), self.connected(delayed)
        for p in (early, late, delayed):
            self.deliver(p, 'input_closed')
        first, second = self.line(early, 'line_ended'), self.line(late, 'line_ended')
        third = event(self.db, delayed, 'line', status='line_ended')
        self.assertEqual(moment(self.view(late)['asr_due_at']), moment(second['occurred_at']) + timedelta(seconds=3))
        self.deliver(early, 'final')
        in_transit = event(self.db, late, 'final')
        configure(self, settings_job, asr_final_seconds=1)
        self.poll(late)
        self.assertEqual(self.view(late)['asr'], 'waiting')
        self.assertEqual(moment(self.view(late)['asr_due_at']), moment(second['occurred_at']) + timedelta(seconds=1))
        wait_until(moment(third['occurred_at']) + timedelta(seconds=1))
        arrived = self.send(late, in_transit, None)
        self.send(delayed, third)
        self.poll(late)
        self.assertEqual(self.view(early)['asr'], 'received')
        self.assertEqual(self.view(early)['packet']['ended_at'], first['occurred_at'])
        for p in (late, delayed):
            with self.subTest(delivery=p['job_id']):
                self.assertEqual(self.view(p)['asr'], 'review')
                self.assertTrue(self.view(p)['hold_reason'])
                self.keeping(p)
        issued = self.view(late)['packet']
        self.assertIsNotNone(issued)
        self.assertEqual(self.send(late, in_transit, None), arrived)
        self.assertEqual(self.view(late)['packet'], issued)
        self.keeping(late)

    def test_input(self):
        for state in ('no_speech', 'no_input', 'input_loss', 'conflict'):
            with self.subTest(state=state):
                p, = self.create(1, pause=0)
                p = self.connected(p)
                if state == 'conflict':
                    self.deliver(p, 'input_closed')
                    self.deliver(p, 'final')
                    self.send(p, event(self.db, p, 'final', text='Есть предложение'), None)
                else:
                    self.deliver(p, 'input_closed', state=state)
                self.line(p, 'line_ended')
                self.deliver(p, 'voice_drained')
                self.resources(p, set())
                self.keeping(p)
                self.packet(p)
                if state == 'no_speech':
                    self.assertNotIn(self.view(p)['asr'], ('review', 'waiting'))
                    self.decide(p)
                    self.poll(p)
                    self.assertIsNone(person(self.db, p)['holder'])
                else:
                    self.assertEqual(self.view(p)['asr'], 'review')
                    self.assertTrue(self.view(p)['hold_reason'])
                    self.send(p, event(self.db, p, 'result_applied', decision_id=uuid4().hex, resolved=True), None)
                    self.poll(p)
                    self.keeping(p)
                    self.assertFalse(person(self.db, p)['banned'])
                    self.assertIsNone(select_next(self.db, datetime.now(UTC)))

    def test_late_final(self):
        for text in ('Спасибо', 'Не звоните'):
            with self.subTest(text=text):
                p, = self.create(1, pause=0)
                self.short_check(p)
                old = hold(self, p)
                check, = self.due(old)
                stale = event(self.db, old, 'reconciliation', check_id=check, status='not_sent')
                self.assertEqual(unreserve(self.db, old), 'applied')
                configure(self, p, stale_seconds=60, asr_final_seconds=1)
                p = self.connected(p)
                self.assertNotEqual(p['key']['claim_version'], old['key']['claim_version'])
                other, = queue(self, 1, campaign='feed', publish=False)
                self.assertEqual(poll_job(self.db, other)['reason'], 'contact_locked')
                foreign, = queue(self, 1, owner='B', publish=False)
                foreign = hold(self, foreign)
                outside = allocation(self.db, foreign)
                self.deliver(p, 'input_closed')
                end = self.line(p, 'line_ended')
                self.deliver(p, 'voice_drained')
                self.keeping(p)
                self.assertIsNone(self.take(p))
                wait_until(moment(end['occurred_at']) + timedelta(seconds=1))
                self.poll(p)
                self.assertEqual(self.view(p)['asr'], 'review')
                packet = self.packet(p)
                self.decide(p, resolved=False)
                self.keeping(p)
                late = event(self.db, p, 'final', text=text)
                rejected, accepted = self.together((old, stale), (p, late))
                self.assertNotEqual(rejected['outcome'], 'applied')
                self.assertTrue(accepted['event_id'])
                self.assertEqual(self.send(p, late, None), accepted)
                self.assertEqual(self.view(p)['packet'], packet)
                self.assertIsNone(self.take(p))
                self.assertEqual(allocation(self.db, foreign), outside)
                self.assertEqual(card(self.db, other)['activity'], 'active')
                self.assertEqual(person(self.db, other)['recipient_id'], person(self.db, p)['recipient_id'])
                self.assertFalse(person(self.db, foreign)['banned'])
                self.keeping(p)
                if text == 'Не звоните':
                    self.assertTrue(person(self.db, other)['banned'])
                    self.assertEqual(card(self.db, p)['activity'], 'refused_do_not_call')
                    for item in (p, other):
                        self.assertIsNone(plan(self.db, item))
                        self.assertIsNone(card(self.db, item).get('callback_at'))
                        self.assertEqual(card(self.db, item)['action'], 'manager_review')
                        self.assertFalse(self.registry.admission(item['actor'], item['cid'])['allowed'])
                    self.assertIsNone(self.db.execute('''SELECT next_check_at FROM scheduler_state
                        WHERE run=:run AND job_id=:job_id AND next_check_at IS NOT NULL''', other).fetchone())
                    refusal, = self.db.execute('SELECT * FROM refusals')
                    self.assertEqual((refusal['attempt_id'], refusal['reason'], refusal['quote']),
                                     (p['attempt_id'], 'do_not_call', text))
                    self.send(p, dict(late, event_id=uuid4().hex), None)
                    self.assertEqual(list(self.db.execute('SELECT * FROM refusals')), [refusal])
                    self.assertEqual(acquire(self.db, other, 'after-ban'), 'blocked')
                else:
                    self.assertFalse(person(self.db, p)['banned'])
                    self.assertEqual(list(self.db.execute('SELECT * FROM refusals')), [])
                    self.assertEqual(plan(self.db, other)['job_id'], other['job_id'])
                    self.assertNotEqual(poll_job(self.db, other)['decision'], 'ready')

    def test_release_gates(self):
        for gate in ('final', 'decision', 'pause'):
            with self.subTest(gate=gate):
                pause = 3 if gate == 'pause' else 0
                p, settings_job = self.create(1, 2, pause=pause)
                configure(self, settings_job, pause_minutes=pause)
                p = self.connected(p)
                self.deliver(p, 'input_closed')
                end = self.line(p, 'line_ended')
                if gate == 'final':
                    premature = event(self.db, p, 'result_applied', decision_id=uuid4().hex, resolved=True)
                    self.send(p, premature, None)
                    self.poll(p)
                    self.assertIsNone(self.take(p))
                    self.keeping(p)
                    other, = queue(self, 1, campaign='next', pause=0, publish=False)
                    pending = poll_job(self.db, other)
                    self.assertNotEqual(pending['decision'], 'ready')
                    self.assertIsNone(pending['next_check_at'])
                    self.assertEqual(acquire(self.db, other, 'unchecked'), 'blocked')
                self.deliver(p, 'final')
                self.deliver(p, 'voice_drained')
                self.packet(p)
                self.resources(p, set())
                self.keeping(p)
                if gate == 'decision':
                    self.poll(p)
                    self.keeping(p)
                    self.assertIsNone(self.take(p))
                decision = self.decide(p)
                self.poll(p)
                if gate == 'pause':
                    self.keeping(p)
                    other, = queue(self, 1, campaign='next', publish=False)
                    held = poll_job(self.db, other)
                    self.assertIsNone(held['next_check_at'])
                    self.assertEqual(held['dial_not_before'], moment(end['occurred_at']) + timedelta(minutes=3))
                    self.assertEqual(acquire(self.db, other, 'too-soon'), 'blocked')
                    configure(self, settings_job, pause_minutes=0)
                    self.poll(p)
                self.assertIsNone(person(self.db, p)['holder'])
                self.assertGreater(person(self.db, p)['claim_version'], p['key']['claim_version'])
                self.assertEqual(attempt(self.db, p)['ended_at'], end['occurred_at'])
                self.assertNotEqual(job(self.db, p)['state'], 'waiting')
                self.assertEqual(card(self.db, p)['line'], 'answered')
                self.assertEqual(run_row(self.db, p)['spent'], 1)
                if gate == 'final':
                    self.assertTrue(self.registry.admission(other['actor'], other['cid'])['allowed'])
                    self.assertEqual(poll_job(self.db, other)['decision'], 'ready')
                    current = hold(self, other)
                    self.assertGreater(current['key']['claim_version'], p['key']['claim_version'])
                    before = allocation(self.db, current)
                    self.send(p, decision)
                    self.poll(p)
                    self.assertEqual(allocation(self.db, current), before)

    def test_other_campaign(self):
        p, = self.create(1, pause=0)
        actor = p['actor']
        first_end = previous_end(self, p, True)
        p = intent(self, p)
        self.line(p, 'dial_started')
        self.line(p, 'busy')
        end = self.line(p, 'line_ended')
        self.packet(p)
        self.decide(p)
        self.poll(p)
        self.assertIsNone(person(self.db, p)['holder'])
        other, = queue(self, 1, campaign='feed', pause=0, publish=False)
        result = poll_job(self.db, other)
        self.assertEqual(result['reason'], 'cross_campaign_minutes')
        self.assertEqual(result['dial_not_before'], moment(first_end) + timedelta(minutes=60))
        self.assertNotEqual(result['dial_not_before'], moment(end['occurred_at']) + timedelta(minutes=60))
        self.assertIsNone(result['next_check_at'])
        self.assertEqual(acquire(self.db, other, 'before-cross'), 'blocked')
        self.assertEqual(self.registry.history(actor, p['cid'])[-1]['human_ends'], {actor['campaign_id']: first_end})
        self.assertEqual(run_row(self.db, other)['spent'], 0)

    def test_background(self):
        p, q, r = self.create(1, 2, 3, capacity=1, pause=0)
        p = self.connected(p)
        self.deliver(p, 'input_closed', state='no_speech')
        self.line(p, 'line_ended')
        self.assertEqual(acquire(self.db, q, 'early'), 'blocked')
        self.deliver(p, 'voice_drained')
        first = self.packet(p)
        self.keeping(p)
        self.resources(p, set())
        self.assertTrue(self.view(p)['background'])
        self.assertEqual(select_next(self.db, datetime.now(UTC))['job_id'], q['job_id'])
        self.assertEqual(compete_for_place(self.path, q, r), ['applied', 'blocked'])
        self.assertIsNone(person(self.db, r)['holder'])
        self.assertEqual(place_set(self.db, r), [])
        self.assertIsNone(attempt(self.db, r))
        q = self.connected(reservation(self, q))
        self.resources(q, ALL)
        self.keeping(q)
        self.assertNotEqual(first['call_id'], calls(self.db, q)[0]['call_id'])
        self.deliver(q, 'input_closed')
        self.deliver(q, 'final', text='Есть ячмень')
        self.line(q, 'line_ended')
        self.deliver(q, 'voice_drained')
        self.assertEqual(self.view(q)['asr'], 'received')
        self.assertIsNotNone(self.view(q)['packet'])
        self.assertNotEqual(self.view(q)['background'], self.view(p)['background'])
        self.assertIsNone(self.take(q))
        self.keeping(p)
        self.keeping(q)
        self.assertEqual(self.view(p)['packet'], first)
        self.decide(p)
        second = self.packet(q)
        self.assertNotEqual(second['event_id'], first['event_id'])
        self.assertEqual(run_row(self.db, p)['spent'], 2)
        self.assertIsNone(self.take(q))

    def test_replay(self):
        p, q = self.create(1, 2, capacity=1, pause=0)
        p = self.connected(p)
        self.deliver(p, 'input_closed')
        end = self.line(p, 'line_ended')
        final = self.deliver(p, 'final')
        drained = self.deliver(p, 'voice_drained')
        first = self.packet(p)
        decision = event(self.db, p, 'result_applied', resolved=True, decision_id=uuid4().hex)
        ack = self.send(p, decision)
        self.poll(p)
        self.assertIsNone(person(self.db, p)['holder'])
        q = self.connected(q)
        before = allocation(self.db, q)
        history = allocation(self.db, p)
        self.db.close()
        self.db = self.enterContext(closing(connect(self.path)))
        for data in (end, final, drained, decision):
            with self.subTest(kind=data['kind']):
                reply = self.send(p, data, None)
                if data == decision:
                    self.assertEqual(reply, ack)
                self.assertEqual(self.view(p)['packet'], first)
                self.assertIsNone(self.take(p))
                self.assertEqual(allocation(self.db, p), history)
                self.assertEqual(allocation(self.db, q), before)
        for change in (dict(resolved=False), dict(event_id=uuid4().hex, decision_id=uuid4().hex)):
            with self.subTest(change=change):
                self.send(p, dict(decision, **change), 'conflict')
                self.assertEqual(self.view(p)['packet'], first)
                self.assertEqual(allocation(self.db, q), before)
                self.assertIsNone(self.take(p))
        self.resources(q, ALL)
        self.keeping(q)
        self.assertEqual(run_row(self.db, p)['spent'], 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM attempt_cards WHERE contact_id=:cid', p).fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM attempts WHERE contact_id=:cid', p).fetchone()[0], 1)
        self.assertLessEqual(self.db.execute('''SELECT count(*) FROM attempt_jobs WHERE contact_id=:cid
            AND state IN ('waiting','reserved','admitted')''', p).fetchone()[0], 1)
