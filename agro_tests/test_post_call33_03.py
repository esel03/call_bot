"""33, часть 3/6. Имена после test_post_call33_03.Acceptance.

К7 R-061 AC-F-15 ARCH6 PRD38 FAIL11 QA14–15: test_identity (change, reverse),
    test_changed_input (field, change), test_second_event (also_changed).
К8 R-061 AC-F-15 ARCH7 FAIL12 QA17: test_lost_receipt, test_commit_failure.
К2 R-061 AC-F-05 ARCH3 PRD37 FAIL10 QA13: test_line_repeats (status, end_first).
К4–5 → К8 M-37 AC-MP-12 PRD41–42 QA8,10: test_poll_recovery, test_lost_receipt.

Вход локального ядра — сохранённое намерение до старта и события предметной
области. Не проверяет dispatch, канал или распознавание. Ни пакет для приёма,
ни факт конца, ни квитанция, ни очередь Post-Call не создаются в подготовке БД.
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
from threading import Barrier
from uuid import uuid4

from agrobot import completion, resources
from agrobot.facts import apply_fact
from agrobot.knowledge import KnowledgeStore
from agrobot.publication import PublicationStore
from agrobot.question_session import QuestionSession
from agrobot.registry import PhoneRegistry
from agrobot.storage import begin_write, connect


ACTOR = dict(owner_id='cooperative', campaign_id='shipping')
SCOPE = dict(ACTOR, run_id='pickup')
LINE = dict(source='local-line', profile_id='terms')


def stamp():
    return datetime.now(UTC).isoformat()


def encoded(data):
    # В отличие от ==, сохраняет разницу false, 0 и 0.0 на любой глубине.
    return json.dumps(data, sort_keys=True, allow_nan=False)


def event(key, kind, **data):
    return dict(key, kind=kind, event_id=uuid4().hex, occurred_at=stamp(), **data)


def line(key, status, **data):
    return event(key, 'line', status=status, **LINE, **data)


class Acceptance(unittest.TestCase):
    def setUp(self):
        try:
            import agrobot.post_call as post_call
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.post_call':
                raise
            post_call = None
        self.post = post_call

    def new_run(self, field='transport'):
        folder = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
        self.path = Path(folder) / 'accept.db'
        self.db = self.enterContext(closing(connect(self.path)))
        owner, campaign = ACTOR['owner_id'], ACTOR['campaign_id']
        with closing(PhoneRegistry(self.path)) as phones:
            self.contacts = [phones.attach(owner, campaign, '+1 (202) 555-' + suffix)[1]
                             for suffix in ('0162', '0163')]
        with closing(KnowledgeStore(self.path)) as kb:
            versions = {campaign: kb.publish('campaign', campaign, 0, []),
                        'agent': kb.publish('manager', 'agent', 0, [])}
        zone = 'Europe/Moscow' if datetime.now(UTC).hour >= 22 else 'UTC'
        delivery = dict(days=list(range(1, 8)), window_start='00:00', window_end='23:59',
                        evening_start='18:00', timezone=zone, line_id=LINE['profile_id'], did='out',
                        weight=1, limit=2, attempt_limit=2, busy_minutes=5, no_answer_minutes=9)
        profile = dict(identity=dict(name='Ира', organization='Кооператив', position='Логист'),
                       role='Логист', language='ru', voice='local', skills=[], dids=['out'],
                       knowledge_base='', timezone=zone, limit=2)
        columns = [dict(key=field, type='boolean'), dict(key='price', type='number')]
        schema = dict(fields=[dict(key='lots', type='array<object>', fields=columns)])
        blocks = dict(schema=schema, funnel=dict(stages=['Опрос']), delivery=delivery, actions=dict(tools=[]),
                      dialogue=dict(role='Логист', goal='Условия отгрузки', script='Уточнить доставку',
                                    knowledge_base='', branches={}, objections={}))
        edits = dict(managers={'agent': dict(expected_version=0, profile=profile)},
                     campaigns={campaign: dict(expected_version=0, manager_id='agent', blocks=blocks)})
        live = dict(blocked=False, dids=profile['dids'], skills=[], kb_versions=versions)
        with closing(PublicationStore(self.path)) as pub:
            preview = pub.preview(owner, edits, live)
            self.assertEqual(preview['errors'], [])
            self.assertEqual(pub.publish(owner, 'initial', preview['token'], live)['status'], 'config_published')
            self.config = pub.confirm(pub.reserve(owner, campaign, live), live)
        limits = dict.fromkeys(('platform', 'owner', 'manager', 'campaign', 'did', 'oats', 'compute'), 2)
        settings = dict(LINE, selection=self.contacts, starts_at=stamp(), delivery=self.config['delivery'],
                        snapshot_id=self.config['snapshot_id'], manager_id=self.config['manager_id'],
                        did=self.config['did'], resource_limits=limits, attempt_limit=2,
                        pause_minutes=3, busy_minutes=5, no_answer_minutes=9)
        with self.db as db:
            begin_write(db)
            run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                VALUES(:owner_id,:campaign_id,:run_id,:settings,'running') RETURNING *''',
                dict(SCOPE, settings=encoded(settings))).fetchone()
            resources.bind(db, run)

    def start(self, index=0):
        contact = self.contacts[index]
        job, attempt, channel = uuid4().hex, uuid4().hex, uuid4().hex
        card = dict(line='queued', action=None, activity='active', card_version=1,
                    lots=[dict(item_id='north', price=800), dict(item_id='south', price=800)])
        with self.db as db:
            begin_write(db)
            run = db.execute('SELECT * FROM attempt_runs').fetchone()
            db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,?)',
                       (run['id'], contact, encoded(card)))
            db.execute('INSERT INTO active_plans(contact_id,run_id,job_id) VALUES(?,?,?)',
                       (contact, SCOPE['run_id'], job))
            queued = db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                VALUES(?,?,?,'initial',?,1) RETURNING *''', (run['id'], job, contact, stamp())).fetchone()
            self.assertEqual(resources.reserve(db, run, queued, uuid4().hex, datetime.now(UTC)), 'applied')
            key = dict(db.execute('''SELECT job_id,reservation_id,admission_version,claim_version
                FROM reservations WHERE job_id=?''', (job,)).fetchone())
            at = stamp()
            payload = dict(key, plan_version=queued['plan_version'], snapshot_id=self.config['snapshot_id'], revision=1)
            intent = dict(scope=SCOPE, command_id=uuid4().hex, kind='dispatch', payload=payload,
                          occurred_at=at, cause_id=key['reservation_id'], expected_version=key['admission_version'])
            db.execute('''INSERT INTO attempts(attempt_id,run,job_id,contact_id,line_id,previous_line,
                status,dispatch_result,dispatched_at) VALUES(?,?,?,?,?,'queued','queued','unknown',?)''',
                (attempt, run['id'], job, contact, channel, at))
            db.execute("UPDATE attempt_jobs SET attempt_id=?,state='dispatched' WHERE job_id=?", (attempt, job))
            version, = db.execute('UPDATE attempt_runs SET version=version+1 RETURNING version').fetchone()
            db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,received_at,
                applied_at,request_key,request,attempt_id,line_id) VALUES(?,?,?,'dispatch','applied',?,?,?,?,?,?,?)''',
                (uuid4().hex, run['id'], version, at, at, stamp(), 'command:' + intent['command_id'],
                 encoded(intent), attempt, channel))
        key.update(scope=SCOPE, attempt_id=attempt, line_id=channel)
        self.apply(line(key, 'dial_started'))
        return key

    def apply(self, request, outcome='applied'):
        receipt = completion.apply(self.db, ACTOR, request)
        self.assertEqual(receipt['outcome'], outcome, receipt)
        return receipt

    def speech(self, key, *, field=None):
        origin = time.monotonic_ns()
        self.apply(line(key, 'answered'))
        call, cid, body = self.db.execute('''SELECT call_id,contact_id,card FROM attempt_calls
            JOIN attempt_cards USING(run,contact_id) WHERE attempt_id=?''', (key['attempt_id'],)).fetchone()
        if field:
            card = json.loads(body)
            address = dict(ACTOR, contact_id=str(cid), attempt_id=key['attempt_id'], line_id=key['line_id'],
                           session_id=call)
            questions = QuestionSession(**address)
            facts = dict(address, schema=self.config['blocks']['schema'], version=card['card_version'],
                         card=dict(lots=card['lots']), facts={}, questions=[])
            source = dict(turn_id='U1', revision=1, quote='Нет',
                          time_ms=(time.monotonic_ns() - origin) // 1_000_000)
            observation = dict(address, event_id=uuid4().hex, kind='confirmed', table_key='lots', item_id='south',
                               field=field, value=False, unit=None, source=source, base_version=facts['version'])
            updated = apply_fact(facts, observation, questions=questions)
            view = dict(address, call_id=call, facts_state=updated, delivery_ref='delivery:' + call)
            self.assertEqual(completion.capture(self.db, ACTOR, key, view=view, questions=questions)['outcome'], 'applied')
        turn = dict(key, call_id=call, session_id=call, turn_id='U1', playback_epoch=1)
        self.apply(event(turn, 'input_closed', state='speech', last_sequence=7))
        return turn

    def packet(self, key, status='answered'):
        self.assertFalse(self.db.in_transaction)
        with closing(connect(self.path)) as reader:
            state = completion.state(reader, ACTOR, key)
            self.assertTrue(state['line_ended'])
            self.assertEqual(state['background'], 'queued')
            self.assertIsNone(state['claim_returned_at'])
            result = state['packet']
            self.assertEqual(result['kind'], 'attempt_finished')
            self.assertTrue(result['event_id'])
            self.assertEqual({name: result[name] for name in key}, key)
            self.assertEqual(result['technical_status'], status)
            rows = reader.execute('''SELECT a.started_at,a.ended_at,a.status,c.spent,n.holder,n.claim_version
                FROM attempts a JOIN attempt_cards c USING(run,contact_id) JOIN campaign_contacts USING(contact_id)
                JOIN recipients n USING(recipient_id) WHERE a.attempt_id=?''', (key['attempt_id'],))
            self.assertEqual([tuple(r) for r in rows], [(result['started_at'], result['ended_at'], status, 1,
                                                       result['contact_id'], key['claim_version'])])
            return result

    def effects(self):
        # Вторая выдача может быть скрыта лимитом работника. Смотрим и саму очередь, и планы набора.
        return {table: [tuple(r) for r in self.db.execute(f'SELECT {fields} FROM {table} ORDER BY rowid')]
                for table, fields in [('reservation_progress', 'reservation_id,admission_version,queued_at,packet,'
                                       'background,decision_id,claim_returned_at'),
                                      ('attempt_cards', '*'), ('attempt_jobs', '*'), ('active_plans', '*'),
                                      ('attempts', '*'), ('attempt_calls', '*'), ('recipients', '*'),
                                      ('attempt_runs', 'spent')]}

    def accept(self, packet, actor=ACTOR):
        self.assertTrue(hasattr(self.post, 'accept'), 'Нет agrobot.post_call.accept(db, actor, packet)')
        before = encoded(packet)
        receipt = self.post.accept(self.db, actor, packet)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(encoded(packet), before)
        self.assertIsInstance(receipt, dict)
        return receipt

    def acknowledged(self, packet):
        receipt = self.accept(packet)
        self.assertIn(receipt['outcome'], ('applied', 'accepted'))
        self.assertIsInstance(receipt['event_id'], str)
        self.assertTrue(receipt['event_id'].strip())
        self.assertIs(type(receipt['version']), int)
        self.assertGreater(receipt['version'], 0)
        return receipt

    def journal(self, packet):
        return self.db.execute('''SELECT event_id,version,outcome,occurred_at,received_at,applied_at
            FROM attempt_events WHERE attempt_id=? AND line_id=? AND kind='attempt_finished'
            AND outcome IN ('applied','accepted')''', (packet['attempt_id'], packet['line_id'])).fetchall()

    def check_replay(self, packet, saved):
        self.assertEqual(len(saved), 1, 'Нужна запись приёма до первой явной повторной доставки')
        for value in saved[0][3:]:
            self.assertEqual(datetime.fromisoformat(value).tzinfo, UTC)
        ack = self.acknowledged(packet)
        self.assertEqual(tuple(saved[0][:3]), (ack['event_id'], ack['version'], ack['outcome']))
        self.assertEqual(self.journal(packet), saved)
        return ack

    def conflict(self, incoming, reason):
        result = self.accept(incoming)
        self.assertEqual(result['outcome'], 'conflict')
        self.assertEqual(result['reason'].upper(), reason)
        with closing(connect(self.path)) as reader:
            trace = reader.execute('''SELECT request FROM attempt_events WHERE attempt_id=? AND line_id=?
                AND outcome IN ('conflict','reconcile','review')''', (incoming['attempt_id'], incoming['line_id']))
            self.assertTrue(any(incoming['event_id'] in row[0] for row in trace), 'Нет следа конфликта на сверку')

    def test_identity(self):
        self.new_run()
        key = self.start()
        turn = self.speech(key, field='transport')
        self.apply(event(turn, 'final', text='Нет', revision=1))
        self.apply(line(key, 'line_ended', end_reason='remote_hangup'))
        original = self.packet(key)
        try:
            import agrobot.finish_identity as identity
        except ModuleNotFoundError as exc:
            if exc.name != 'agrobot.finish_identity':
                raise
            identity = None
        self.assertTrue(hasattr(identity, 'compare_finish'),
                        'Нет agrobot.finish_identity.compare_finish(accepted, incoming)')
        for change, expected in [('exact', 'DUPLICATE'), ('order', 'DUPLICATE'), ('delivery', 'DUPLICATE'),
                                 ('revision', 'CHANGED_INPUT'), ('rows', 'CHANGED_INPUT'), ('type', 'CHANGED_INPUT'),
                                 ('second', 'SECOND_EVENT_ID'), ('other', 'DIFFERENT_ATTEMPT')]:
            incoming = deepcopy(original)
            if change == 'order':
                incoming = dict(reversed(incoming.items()))
                incoming['final'] = dict(reversed(incoming['final'].items()))
            elif change == 'delivery':
                incoming['transport'] = dict(delivered_at=stamp(), retry=2)
            elif change == 'revision':
                incoming['final']['revision'] += 1
            elif change == 'rows':
                incoming['facts_state']['card']['lots'].reverse()
            elif change == 'type':
                incoming['facts_state']['facts']['lots/south/transport']['value'] = 0
            elif change == 'second':
                incoming['event_id'] = uuid4().hex
            elif change == 'other':
                incoming['attempt_id'] = uuid4().hex
            for reverse in (False, True):
                with self.subTest(change=change, reverse=reverse):
                    pair = (incoming, original) if reverse else (original, incoming)
                    before = encoded(pair)
                    self.assertEqual(identity.compare_finish(*pair), expected)
                    self.assertEqual(encoded(pair), before)

    def test_changed_input(self):
        for field, change in [('transport', 'route'), ('requires_delivery', 'route'), ('transport', 'fact_type'),
                              ('transport', 'source'), ('transport', 'ban_type'), ('transport', 'omitted'),
                              ('transport', 'delivery_ref'), ('transport', 'revision'), ('transport', 'received_at')]:
            with self.subTest(field=field, change=change):
                self.new_run(field)
                key = self.start()
                turn = self.speech(key, field=field)
                self.apply(event(turn, 'final', text='Нет', revision=1))
                self.apply(line(key, 'line_ended', end_reason='remote_hangup'))
                packet = self.packet(key)
                before = self.effects()
                changed = deepcopy(packet)
                state = changed['facts_state']
                fact = state['facts']['lots/south/' + field]
                self.assertIs(fact['value'], False)
                self.assertIs(changed['ban_applied'], False)
                self.assertIsNone(changed['callback_at'])
                if change == 'route':
                    state['card']['lots'][1][field] = True
                elif change == 'fact_type':
                    fact['value'] = 0
                elif change == 'source':
                    fact['source']['turn_id'] = 'U2'
                elif change == 'ban_type':
                    changed['ban_applied'] = 0
                elif change == 'omitted':
                    del changed['callback_at']
                elif change == 'delivery_ref':
                    changed['delivery_ref'] += ':other'
                elif change == 'received_at':
                    changed['final']['received_at'] = stamp()
                else:
                    changed['final']['revision'] += 1
                # Первая явная доставка уже конфликтна: _advance обязан принять оригинал сам.
                self.conflict(changed, 'CHANGED_INPUT')
                self.assertEqual(self.effects(), before)
                receipt = self.acknowledged(packet)
                self.assertEqual(self.accept(packet), receipt)
                self.assertEqual(self.effects(), before)
                self.assertEqual(encoded(completion.take(self.db, ACTOR, SCOPE)), encoded(packet))
                self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))

    def test_second_event(self):
        for also_changed in (False, True):
            with self.subTest(also_changed=also_changed):
                self.new_run()
                first, other = self.start(), self.start(1)
                for key in (first, other):
                    turn = self.speech(key)
                    self.apply(event(turn, 'final', text='Самовывоз', revision=1))
                    self.apply(line(key, 'line_ended', end_reason='remote_hangup'))
                packet, neighbor = self.packet(first), self.packet(other)
                before = self.effects()
                first_ack, other_ack = self.acknowledged(packet), self.acknowledged(neighbor)
                self.assertNotEqual(first_ack['event_id'], other_ack['event_id'])
                wrong = dict(packet, event_id=uuid4().hex)
                if also_changed:
                    wrong['end_reason'] = 'local_hangup'
                self.conflict(wrong, 'SECOND_EVENT_ID')
                self.assertEqual(self.effects(), before)
                self.assertEqual(self.accept(packet), first_ack)
                self.assertEqual(self.accept(neighbor), other_ack)
                self.assertEqual(self.effects(), before)
                self.assertEqual(completion.take(self.db, ACTOR, SCOPE), packet)
                self.assertEqual(self.packet(other), neighbor)

    def test_lost_receipt(self):
        self.new_run()
        key = self.start()
        turn = self.speech(key)
        self.apply(line(key, 'line_ended', end_reason='remote_hangup'))
        self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))
        final = event(turn, 'final', text='Две машины', revision=2)
        completion.apply(self.db, ACTOR, final)  # Ответ не используем. Читаем через новое соединение.
        self.db.close()
        self.db = self.enterContext(closing(connect(self.path)))
        packet = self.packet(key)
        self.assertEqual(packet['final']['event_id'], final['event_id'])
        self.assertEqual(packet['final']['text'], final['text'])
        saved = self.journal(packet)
        gate = Barrier(2, timeout=10)

        def take():
            with closing(connect(self.path)) as db:
                gate.wait()
                return completion.take(db, ACTOR, SCOPE)

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = [pool.submit(take) for _ in range(2)]
            self.assertCountEqual([c.result() for c in claims], [packet, None])
        self.assertEqual(completion.state(self.db, ACTOR, key)['background'], 'running')
        running = self.effects()
        ack = self.check_replay(packet, saved)
        self.apply(event(turn, 'voice_drained'))  # У запуска уже другая версия.
        for scope_field in ('owner_id', 'campaign_id'):
            with self.subTest(scope_field=scope_field):
                denial = self.accept(packet, dict(ACTOR, **{scope_field: 'outside'}))
                self.assertEqual(denial['outcome'], 'forbidden')
                self.assertIsNone(denial.get('event_id'))
        for bad in ('', [packet['event_id']]):
            with self.subTest(event_id=bad):
                self.assertIn(self.accept(dict(packet, event_id=bad))['outcome'], ('forbidden', 'invalid'))
        for change in ('order', 'delivery', 'both'):
            with self.subTest(change=change):
                delivered = dict(packet) if change == 'delivery' else dict(reversed(packet.items()))
                if change != 'order':
                    delivered['transport'] = dict(retry=2, delivered_at=stamp())
                self.assertEqual(self.accept(delivered), ack)
                self.assertEqual(self.effects(), running)
        self.assertEqual(self.accept(packet), ack)
        completion.poll(self.db, ACTOR, SCOPE)
        self.assertEqual(self.journal(packet), saved)
        self.assertEqual(self.effects(), running)
        self.assertEqual(completion.state(self.db, ACTOR, key)['background'], 'running')
        self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))

    def test_commit_failure(self):
        self.new_run()
        key = self.start()
        turn = self.speech(key)
        text = ', '.join('А-' + str(i) for i in range(1200))
        self.apply(event(turn, 'final', text=text, revision=1))
        end = line(key, 'line_ended', end_reason='remote_hangup')
        before = self.effects()
        # Текущий финал помещается в строку SQLite, он же вместе с пакетом — нет.
        size, = self.db.execute('SELECT length(CAST(final AS BLOB)) FROM reservation_progress').fetchone()
        with closing(connect(self.path)) as limited:
            limited.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, size + 4096)
            try:
                result = completion.apply(limited, ACTOR, end)
            except sqlite3.DataError as exc:
                self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_TOOBIG)
            else:
                self.assertNotIn(result['outcome'], ('applied', 'accepted'))
            self.assertFalse(limited.in_transaction)
            self.assertEqual(self.effects(), before)
            state = completion.state(self.db, ACTOR, key)
            self.assertIsNone(state['packet'])
            self.assertIsNone(state['claim_returned_at'])
            self.assertEqual(state['final']['text'], text)
            self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))
            self.assertIsNone(self.db.execute('''SELECT 1 FROM attempt_events WHERE kind='attempt_finished'
                OR json_extract(request,'$.event_id')=?''', (end['event_id'],)).fetchone())
        confirmed = self.apply(end)
        packet = self.packet(key)
        self.assertEqual(packet['final']['text'], text)
        self.assertEqual(packet['ended_at'], end['occurred_at'])
        saved = self.journal(packet)
        self.assertEqual(self.apply(end), confirmed)
        self.assertEqual(self.check_replay(packet, saved), self.accept(packet))
        self.assertEqual(completion.take(self.db, ACTOR, SCOPE), packet)
        self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))

    def test_line_repeats(self):
        for status in ('busy', 'no_answer'):
            for end_first in (True, False):
                with self.subTest(status=status, end_first=end_first):
                    self.new_run()
                    key = self.start()
                    outcome = line(key, status)
                    end = line(key, 'line_ended', end_reason=status)
                    first, last = (end, outcome) if end_first else (outcome, end)
                    self.apply(first)
                    self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))
                    last_ack = self.apply(last)
                    packet = self.packet(key, status)
                    self.assertEqual(packet['ended_at'], end['occurred_at'])
                    self.assertIsNone(packet['call_id'])
                    self.assertEqual(packet['asr'], 'not_connected')
                    before = self.effects()
                    self.assertEqual(self.apply(last), last_ack)
                    for old in (outcome, end):
                        self.apply(dict(old, event_id=uuid4().hex), 'duplicate')
                    late = self.apply(line(key, 'ringing'), 'late')
                    self.assertEqual(self.db.execute('SELECT outcome FROM attempt_events WHERE event_id=?',
                                                    (late['event_id'],)).fetchone()[0], 'late')
                    self.assertEqual(self.effects(), before)
                    ack = self.acknowledged(packet)
                    self.apply(dict(outcome, event_id=uuid4().hex, status='answered'), 'reconcile')
                    self.assertEqual(self.accept(packet), ack)
                    self.assertEqual(self.effects(), before)
                    self.assertEqual(completion.take(self.db, ACTOR, SCOPE), packet)
                    self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))

    def test_poll_recovery(self):
        self.new_run()
        key = self.start()
        turn = self.speech(key)
        end = line(key, 'line_ended', end_reason='remote_hangup')
        self.apply(end)
        state = completion.state(self.db, ACTOR, key)
        self.assertEqual(state['asr'], 'waiting')
        self.assertIsNone(state['packet'])
        self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))
        deadline = datetime.fromisoformat(state['asr_due_at'])
        self.assertEqual(deadline, datetime.fromisoformat(end['occurred_at']) + timedelta(seconds=3))
        time.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()) + 0.02)
        with closing(connect(self.path)) as db:
            completion.poll(db, ACTOR, SCOPE)
        packet = self.packet(key)
        self.assertEqual((packet['asr'], packet['final']), ('review', None))
        self.assertEqual(packet['input_closed']['turn_id'], turn['turn_id'])
        self.assertEqual(completion.state(self.db, ACTOR, key)['hold_reason'], 'asr_review')
        before = self.effects()
        saved = self.journal(packet)
        ack = self.check_replay(packet, saved)
        self.apply(event(turn, 'final', revision=1, text='Обсудим позже'))
        completion.poll(self.db, ACTOR, SCOPE)
        self.assertEqual(self.accept(packet), ack)
        self.assertEqual(self.journal(packet), saved)
        self.assertEqual(self.effects(), before)
        self.assertEqual(self.packet(key), packet)
        self.assertEqual(completion.take(self.db, ACTOR, SCOPE), packet)
        self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))
