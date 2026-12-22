"""33, часть 2/6. Срез до приёма. Имена после test_post_call33_02.Hangup.

К1 R-061 AC-F-15 ARCH1,2 QA16: test_snapshot, test_session_scope (change).
К2 R-061 AC-F-05 ARCH3 PRD37 FAIL10 QA13: test_not_connected (status,end_first),
    test_unconfirmed_end (status). К3 M-37 AC-MP-12 PRD43 QA12: там же, до конца.
К4–5 M-37 AC-MP-12 PRD41,42 QA8,10: test_last_turn; отсутствие — test_operation_cutoff.
К6 M-37 AC-MP-12 ARCH5 QA11: test_unconfirmed_end и test_last_turn, разные порядки.
К9 V-13 VТ2 ARCH17 PRD44 FAIL31 QA4,5: test_late_remark (heard), test_snapshot.
К1, срез E17 M-37 AC-F-15 ARCH18 QA1,2: test_operation_cutoff (captured).

Вход: локальная очередь и намерение до старта, события предметного ядра.
Граница операции — команда prepare, не озвучка предложения и не получение согласия.
Не проверяет сам dispatch, звук, распознавание, облако или внешний эффект операции.
"""

import json
import time
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agrobot import completion, resources
from agrobot.facts import apply_fact
from agrobot.knowledge import KnowledgeStore
from agrobot.lot_fields import agro_schema, bind_lot
from agrobot.operations import OperationStore
from agrobot.publication import PublicationStore
from agrobot.question_session import QuestionSession
from agrobot.question_state import Context, Event, Question
from agrobot.read_references import bound_address, knowledge_reference
from agrobot.registry import PhoneRegistry
from agrobot.storage import begin_write, connect


ACTOR = dict(owner_id='harvest', campaign_id='lots')
SCOPE = dict(ACTOR, run_id='december')
LINE = dict(profile_id='local-33', source='line-journal')


def stamp():
    return datetime.now(UTC).isoformat()


def records(data):
    """История и очередь могут быть вложенными или плоскими."""
    todo, rows = [data], []
    while todo:
        item = todo.pop()
        if isinstance(item, dict):
            rows.append(item)
            todo.extend(item.values())
        elif isinstance(item, list):
            todo.extend(item)
    return rows


def question_event(session, event, *, heard=(), expired=False):
    attempt, session_id, line = session.snapshot().address
    return session.apply(event, Context(True, False, False, set(), heard, expired),
                         attempt_id=attempt, session_id=session_id, line_id=line)


class Hangup(unittest.TestCase):
    def open_run(self):
        root = self.enterContext(TemporaryDirectory(dir=Path(__file__).parent))
        self.path = Path(root) / 'calls.db'
        self.db = self.enterContext(closing(connect(self.path)))
        self.kb = self.enterContext(closing(KnowledgeStore(self.path)))
        owner, campaign = ACTOR['owner_id'], ACTOR['campaign_id']
        with closing(PhoneRegistry(self.path)) as registry:
            self.contacts = [registry.attach(owner, campaign, n)[1]
                             for n in ('+12025550134', '+12025550135')]
        # В выбранном часовом поясе окно открыто и на последней минуте суток UTC.
        zone = 'Europe/Moscow' if datetime.now(UTC).hour >= 22 else 'UTC'
        delivery = dict(days=list(range(1, 8)), window_start='00:00', window_end='23:59',
                        timezone=zone, evening_start='18:00', line_id=LINE['profile_id'], did='out',
                        weight=1, limit=2, attempt_limit=2, busy_minutes=5, no_answer_minutes=9)
        profile = dict(identity=dict(name='Лев', organization='Зерно', position='Закупщик'),
                       role='Закупка', voice='local', language='ru', timezone=zone, knowledge_base='',
                       skills=['order'], dids=['out'], limit=2)
        tool = dict(id='buy', skill='order', mode='write', kind='rest', method='POST',
                    url='https://procurement.invalid/lot', secret_ref='orders',
                    inputs=['article', 'rate'], params=dict(resource='article', price='rate'),
                    result_paths=dict(status='state', external_id='order.number'), success_status='saved',
                    consent_required=True, retry_policy='none', idempotency_header='Order-Key',
                    conflict_policy='stop')
        schema = agro_schema()
        schema['fields'].extend([dict(key=k, type=t) for k, t in (
            ('article', 'string'), ('rate', 'number'), ('pickup', 'boolean'), ('loss', 'number'))])
        blocks = dict(schema=schema, funnel=dict(stages=['Опрос']), delivery=delivery, actions=dict(tools=[tool]),
                      dialogue=dict(role='Закупка', goal='Цена партии', script='Сверить условия',
                                    objections={}, branches={}, knowledge_base='prices', source_id='prices'))
        rates = dict(id='prices', format='csv', commercial=True,
                     content='resource,period,price,unit\nA-7,июль,13000,₽/т\nB-7,июнь,13000,₽/т')
        versions = {'buyer': self.kb.publish('manager', 'buyer', 0, []),
                    campaign: self.kb.publish('campaign', campaign, 0, [rates])}
        rights = dict(blocked=False, dids=profile['dids'], skills=profile['skills'], kb_versions=versions)
        changes = dict(managers={'buyer': dict(expected_version=0, profile=profile)},
                       campaigns={campaign: dict(expected_version=0, manager_id='buyer', blocks=blocks)})
        with closing(PublicationStore(self.path)) as pub:
            plan = pub.preview(owner, changes, rights)
            self.assertEqual(plan['errors'], [])
            self.assertEqual(pub.publish(owner, 'publish', plan['token'], rights)['status'], 'config_published')
            self.cfg = pub.confirm(pub.reserve(owner, campaign, rights), rights)
            self.assertEqual(self.cfg['delivery'], delivery)
        limits = dict.fromkeys(('platform', 'owner', 'manager', 'campaign', 'compute', 'did', 'oats'), 2)
        settings = dict(LINE, selection=self.contacts, starts_at=stamp(), manager_id=self.cfg['manager_id'],
                        snapshot_id=self.cfg['snapshot_id'], delivery=delivery, did=self.cfg['did'],
                        resource_limits=limits, pause_minutes=3, attempt_limit=2, busy_minutes=5, no_answer_minutes=9)
        with self.db as db:
            begin_write(db)
            run = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                VALUES(:owner_id,:campaign_id,:run_id,:settings,'running') RETURNING *''',
                dict(SCOPE, settings=json.dumps(settings))).fetchone()
            resources.bind(db, run)

    def start(self, index=0, *, answer=True, offers=()):
        cid = self.contacts[index]
        job_id, aid, line = 'job-' + str(cid), uuid4().hex, uuid4().hex
        card = dict(line='queued', activity='active', action=None, card_version=5, offers=list(offers))
        with self.db as db:
            begin_write(db)
            run = db.execute('SELECT * FROM attempt_runs').fetchone()
            db.execute('INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,?)',
                       (run['id'], cid, json.dumps(card)))
            db.execute('INSERT INTO active_plans(contact_id,run_id,job_id) VALUES(?,?,?)',
                       (cid, SCOPE['run_id'], job_id))
            job = db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version)
                VALUES(?,?,?,'initial',?,1) RETURNING *''', (run['id'], job_id, cid, stamp())).fetchone()
            self.assertEqual(resources.reserve(db, run, job, uuid4().hex, datetime.now(UTC)), 'applied')
            generation = dict(db.execute('''SELECT job_id,reservation_id,admission_version,claim_version
                FROM reservations WHERE job_id=?''', (job_id,)).fetchone())
            # Граница проверки — сохранённое намерение с выделенной линией, без ответа dial.
            at = stamp()
            data = dict(generation, plan_version=job['plan_version'], snapshot_id=self.cfg['snapshot_id'], revision=1)
            cmd = dict(scope=SCOPE, kind='dispatch', payload=data, occurred_at=at, command_id=uuid4().hex,
                       expected_version=generation['admission_version'], cause_id=generation['reservation_id'])
            db.execute('''INSERT INTO attempts(run,job_id,contact_id,attempt_id,line_id,previous_line,
                status,dispatch_result,dispatched_at) VALUES(?,?,?,?,?,'queued','queued','unknown',?)''',
                (run['id'], job_id, cid, aid, line, at))
            db.execute("UPDATE attempt_jobs SET attempt_id=?,state='dispatched' WHERE job_id=?", (aid, job_id))
            version, = db.execute('UPDATE attempt_runs SET version=version+1 RETURNING version').fetchone()
            db.execute('''INSERT INTO attempt_events(event_id,run,version,kind,outcome,occurred_at,received_at,
                applied_at,request_key,request,attempt_id,line_id) VALUES(?,?,?,'dispatch','applied',?,?,?,?,?,?,?)''',
                (uuid4().hex, run['id'], version, at, at, stamp(), 'command:' + cmd['command_id'],
                 json.dumps(cmd, sort_keys=True), aid, line))
        call = dict(key=dict(generation, scope=SCOPE), attempt_id=aid, line_id=line, contact_id=cid,
                    plan_version=job['plan_version'], origin=time.monotonic_ns())
        call['started_at'] = self.line(call, 'dial_started')['occurred_at']
        if answer:
            self.line(call, 'answered')
            call['call_id'], = db.execute('SELECT call_id FROM attempt_calls WHERE attempt_id=?', (aid,)).fetchone()
        return call

    def send(self, call, kind, expected='applied', **fields):
        event = dict(call['key'], attempt_id=call['attempt_id'], line_id=call['line_id'],
                     kind=kind, event_id=uuid4().hex, occurred_at=stamp(), **fields)
        if kind != 'line':
            event.update(call_id=call['call_id'], session_id=call['call_id'])
        receipt = completion.apply(self.db, ACTOR, event)
        self.assertEqual(receipt['outcome'], expected, (event, receipt))
        return event

    def line(self, call, status, expected='applied', **fields):
        return self.send(call, 'line', expected, status=status, **LINE, **fields)

    def state(self, call):
        return completion.state(self.db, ACTOR, call['key'])

    def pending(self, call):
        state = self.state(call)
        self.assertIsNone(state['packet'])
        self.assertIsNone(state['background'])
        self.assertIsNone(completion.take(self.db, ACTOR, SCOPE))
        self.assertIsNone(state['claim_returned_at'])

    def packet(self, call, end, status='answered'):
        state = self.state(call)
        self.assertEqual(state['background'], 'queued')
        with closing(connect(self.path)) as db:
            packet = completion.take(db, ACTOR, SCOPE)
            self.assertIsInstance(packet, dict)
            self.assertEqual(packet, state['packet'])
            self.assertIsNone(completion.take(db, ACTOR, SCOPE))
        self.assertEqual(self.state(call)['background'], 'running')
        self.assertTrue(packet['event_id'])
        expected = dict(call['key'], kind='attempt_finished', technical_status=status,
                        started_at=call['started_at'], ended_at=end['occurred_at'], call_id=call.get('call_id'),
                        reservation_version=call['key']['admission_version'], snapshot_id=self.cfg['snapshot_id'],
                        manager_id=self.cfg['manager_id'])
        for field in ('line_id', 'contact_id', 'attempt_id', 'plan_version'):
            expected[field] = call[field]
        self.assertEqual({k: packet[k] for k in expected}, expected)
        return packet

    def dialogue(self, call):
        ids = dict(ACTOR, contact_id=str(call['contact_id']), attempt_id=call['attempt_id'],
                   session_id=call['call_id'], line_id=call['line_id'])
        questions = QuestionSession(**ids)
        card = json.loads(self.db.execute('SELECT card FROM attempt_cards WHERE contact_id=?',
                                          (call['contact_id'],)).fetchone()[0])
        schema = self.cfg['blocks']['schema']
        state = dict(ids, version=card['card_version'], schema=schema, card=dict(offers=card['offers']),
                     facts={}, questions=[])
        view = dict(ids, facts_state=state, active=True, card_version=state['version'], schema=schema,
                    funnel=self.cfg['blocks']['funnel'], context={}, plan_version=call['plan_version'],
                    call_id=call['call_id'], run_id=SCOPE['run_id'], snapshot_id=self.cfg['snapshot_id'],
                    timezone=self.cfg['delivery']['timezone'], operations=[], consent=None,
                    recording_ref='rec:' + call['call_id'], transcript_ref='tr:' + call['call_id'],
                    delivery_ref='dl:' + call['call_id'])
        return view, questions

    def capture(self, call, view, questions, *, reject=False, late=False):
        self.assertTrue(hasattr(completion, 'capture'), 'Нет completion.capture(db, actor, key, *, view, questions)')
        try:
            result = completion.capture(self.db, ACTOR, call['key'], view=view, questions=questions)
        except ValueError:
            if not (reject or late):
                raise
        else:
            if reject and isinstance(result, dict):
                self.assertNotEqual(result.get('outcome'), 'applied')

    def close_input(self, call, turn, text, revision=1):
        self.send(call, 'input_closed', state='speech', last_sequence=27, turn_id=turn, playback_epoch=4)
        return self.send(call, 'final', text=text, revision=revision, turn_id=turn, playback_epoch=4)

    def test_snapshot(self):
        self.open_run()
        call = self.start()
        view, questions = self.dialogue(call)
        state = view['facts_state']
        address = dict(ACTOR, contact_id=view['contact_id'], attempt_id=call['attempt_id'],
                       session_id=view['session_id'], line_id=call['line_id'])
        for fragment, product in [('west', 'Овёс'), ('east', 'Ячмень')]:
            source = dict(turn_id='U1', revision=2, quote=product,
                          time_ms=(time.monotonic_ns() - call['origin']) // 1_000_000)
            state, item = bind_lot(state, table_key='offers', source=source, fragment_id=fragment)
            fact = dict(address, kind='confirmed', table_key='offers', item_id=item, field='product',
                        fragment_id=fragment, value=product, unit=None, source=source, event_id=uuid4().hex,
                        base_version=state['version'])
            state = apply_fact(state, fact, questions=questions)
        for turn, field, value, text in [('U2', 'loss', 0, '0'), ('U3', 'pickup', False, 'Нет'),
                                         ('U4', 'vat', None, 'Не знаю')]:
            source = dict(turn_id=turn, revision=2, quote=text,
                          time_ms=(time.monotonic_ns() - call['origin']) // 1_000_000)
            fact = dict(address, kind='confirmed', field=field, value=value, source=source, unit=None,
                        base_version=state['version'], event_id=uuid4().hex)
            if value is None:
                fact.update(kind='unknown', reason='not_known', table_key='offers', item_id=item)
            state = apply_fact(state, fact, questions=questions)
        q = Question('vat-east', 'offers', item, 'vat', view['transcript_ref'], 'U4', 'clarification')
        question_event(questions, Event('enqueue', q))
        question_event(questions, Event('select'))
        for kind in ('commit', 'playback_started', 'playback_aborted'):
            question_event(questions, Event(kind, None, q.question_id, 'R4', 4))
        self.assertEqual(questions.state.history[-1].status, 'aborted')
        view.update(facts_state=state, card_version=state['version'], turn_id='U5', revision=2,
                    final_text='Я сейчас занят', busy_reported=True, busy_source=view['transcript_ref'] + ':U5',
                    evening_request=None, time_proposals=[], time_agreement=None, callback_at=None)
        before = deepcopy(view)
        self.capture(call, view, questions)
        self.assertEqual(view, before)
        self.pending(call)
        view['facts_state']['facts'].clear()
        view['transcript_ref'] = 'edited-after-capture'
        self.close_input(call, before['turn_id'], before['final_text'], before['revision'])
        end = self.line(call, 'line_ended', end_reason='remote_hangup')
        packet = self.packet(call, end)
        for name in ('recording_ref', 'transcript_ref', 'delivery_ref'):
            self.assertEqual(packet[name], before[name])
            self.assertNotIn(name, packet['missing'])
        self.assertEqual(packet['end_reason'], 'remote_hangup')
        saved = packet.get('facts_state', packet)
        self.assertEqual(saved.get('version', packet.get('card_version')), before['facts_state']['version'])
        self.assertEqual(saved['lot_bindings'], before['facts_state']['lot_bindings'])
        self.assertEqual(json.dumps(saved['facts'], sort_keys=True),
                         json.dumps(before['facts_state']['facts'], sort_keys=True))
        self.assertTrue(any(r.get('question_id') == q.question_id and r.get('field') == q.field
                            and r.get('item_id') == item and r.get('source') == q.source for r in records(packet)))
        self.assertTrue(any(r.get('question_id') == q.question_id and r.get('response_id') == 'R4'
                            and r.get('generation') == 4 and r.get('status') == 'aborted' for r in records(packet)))
        self.assertEqual(packet['refusal_status'], 'active')
        self.assertIs(packet['ban_applied'], False)
        self.assertIs(packet['busy_reported'], True)
        for field in ('busy_source', 'timezone', 'evening_request', 'time_proposals', 'time_agreement', 'callback_at'):
            self.assertEqual(packet[field], before[field], field)
        self.assertIsNone(packet.get('consent'))
        self.assertEqual(packet['operations'], [])
        self.assertEqual(packet['tool_refs'], [])

    def test_session_scope(self):
        for change in ('own', 'session_id', 'empty_session', 'list_session', 'call_id', 'facts_state',
                       'questions', 'question_owner', 'plan_version'):
            with self.subTest(change=change):
                self.open_run()
                first, other = self.start(), self.start(1)
                view, questions = self.dialogue(first)
                neighbor, other_questions = self.dialogue(other)
                self.capture(other, neighbor, other_questions)
                if change == 'questions':
                    questions = other_questions
                elif change == 'question_owner':
                    questions = QuestionSession(owner_id='other', campaign_id=view['campaign_id'],
                                                contact_id=view['contact_id'], attempt_id=view['attempt_id'],
                                                session_id=view['session_id'], line_id=view['line_id'])
                elif change == 'empty_session':
                    view['session_id'] = ''
                elif change == 'list_session':
                    view['session_id'] = [view['session_id']]
                elif change == 'plan_version':
                    view[change] = True  # не версия 1
                elif change != 'own':
                    view[change] = neighbor[change]
                self.capture(first, view, questions, reject=change != 'own')
                self.pending(first)
                self.pending(other)
                for call in (first, other):
                    self.send(call, 'input_closed', state='no_speech', last_sequence=0, turn_id='quiet', playback_epoch=0)
                    self.line(call, 'line_ended', end_reason='remote_hangup')
                packet = completion.take(self.db, ACTOR, SCOPE)
                self.assertEqual(packet, self.state(first)['packet'])
                self.assertEqual(packet['recording_ref'], view['recording_ref'] if change == 'own' else None)
                self.assertNotIn(other['call_id'], json.dumps(packet))
                second = self.state(other)
                self.assertEqual(second['background'], 'queued')
                self.assertEqual(second['packet']['transcript_ref'], neighbor['transcript_ref'])
                self.assertNotIn(first['call_id'], json.dumps(second['packet']))

    def test_unconfirmed_end(self):
        self.open_run()
        call = self.start()
        self.line(call, 'answered', 'duplicate')
        self.send(call, 'input_closed', state='no_speech', last_sequence=12, turn_id='quiet', playback_epoch=1)
        self.send(call, 'voice_drained')
        for status in ('requested', 'timeout', 'disconnected'):
            with self.subTest(status=status):
                self.line(call, status, 'ignored')
                completion.poll(self.db, ACTOR, SCOPE)
                self.pending(call)
                self.assertFalse(self.state(call)['line_ended'])
                self.assertEqual([r[0] for r in self.db.execute('SELECT call_id FROM attempt_calls')], [call['call_id']])
        end = self.line(call, 'line_ended', end_reason='remote_hangup')
        original = self.state(call)['packet']
        repeat = dict(end, event_id=uuid4().hex)
        self.assertEqual(completion.apply(self.db, ACTOR, repeat)['outcome'], 'duplicate')
        self.line(call, 'ringing', 'late')
        packet = self.packet(call, end)
        self.assertEqual(packet, original)
        self.assertEqual(self.db.execute('SELECT spent FROM attempt_runs').fetchone()[0], 1)
        self.assertEqual(packet['asr'], 'no_speech')
        self.assertIsNone(packet['final'])
        for name in ('recording_ref', 'transcript_ref', 'delivery_ref'):
            self.assertIn(name, packet)
            self.assertIsNone(packet[name])
            self.assertEqual(packet['missing'][name], 'unavailable')
        self.assertEqual(packet['end_reason'], end['end_reason'])

    def test_not_connected(self):
        for status in ('busy', 'no_answer'):
            for end_first in (True, False):
                with self.subTest(status=status, end_first=end_first):
                    self.open_run()
                    call = self.start(answer=False)
                    outcome = dict(LINE, **call['key'], kind='line', status=status, attempt_id=call['attempt_id'],
                                   line_id=call['line_id'], occurred_at=stamp(), event_id=uuid4().hex)
                    end = dict(outcome, status='line_ended', occurred_at=stamp(), event_id=uuid4().hex, end_reason=status)
                    first, last = (end, outcome) if end_first else (outcome, end)
                    self.assertEqual(completion.apply(self.db, ACTOR, first)['outcome'], 'applied')
                    self.pending(call)
                    self.assertEqual(completion.apply(self.db, ACTOR, last)['outcome'], 'applied')
                    self.assertEqual(completion.apply(self.db, ACTOR, dict(outcome, event_id=uuid4().hex))['outcome'],
                                     'duplicate')
                    packet = self.packet(call, end, status)
                    self.assertEqual(packet['asr'], 'not_connected')
                    self.assertIsNone(packet['input_closed'])
                    self.assertIsNone(packet['final'])
                    self.assertEqual(packet['operations'], [])
                    for evidence in (packet, packet.get('facts_state') or {}):
                        self.assertFalse(evidence.get('facts') or evidence.get('questions'))
                    self.assertFalse(packet.get('busy_reported'))  # Исход линии, не слова человека.
                    self.assertIsNone(self.db.execute('SELECT call_id FROM attempt_calls').fetchone())
                    for field in ('call_id', 'recording_ref', 'transcript_ref'):
                        self.assertIsNone(packet[field])
                        self.assertEqual(packet['missing'][field], 'not_connected')
                    self.assertEqual(packet.get('end_reason'), status)
                    self.assertEqual(packet['tool_refs'], [])

    def test_last_turn(self):
        self.open_run()
        call = self.start()
        address = dict(turn_id='U5', playback_epoch=2)
        self.send(call, 'input_closed', state='speech', last_sequence=39, **address)
        self.send(call, 'partial', revision=2, text='Тридцать', **address)
        self.send(call, 'final', 'stale', turn_id='U4', playback_epoch=2, revision=3, text='Другая партия')
        self.send(call, 'final', 'stale', revision=1, text='Три', **address)
        end = self.line(call, 'line_ended', end_reason='remote_hangup')
        completion.poll(self.db, ACTOR, SCOPE)
        self.pending(call)
        self.assertEqual(self.state(call)['asr'], 'waiting')
        final = self.send(call, 'final', revision=3, text='Тридцать тонн', **address)
        issued = self.state(call)['packet']
        self.send(call, 'voice_drained')
        self.send(call, 'final', 'duplicate', revision=3, text=final['text'], **address)
        completion.poll(self.db, ACTOR, SCOPE)
        packet = self.packet(call, end)
        self.assertEqual(packet, issued)
        self.assertEqual((packet['asr'], packet['last_sequence']), ('received', 39))
        self.assertEqual(datetime.fromisoformat(packet['asr_due_at']),
                         datetime.fromisoformat(end['occurred_at']) + timedelta(seconds=3))
        for name in ('turn_id', 'session_id', 'revision', 'playback_epoch', 'text', 'occurred_at', 'event_id'):
            self.assertEqual(packet['final'][name], final[name])
        self.assertNotIn('Другая партия', json.dumps(packet, ensure_ascii=False))

    def test_late_remark(self):
        for heard in (False, True):
            with self.subTest(heard=heard):
                self.open_run()
                call = self.start()
                view, questions = self.dialogue(call)
                if heard:
                    state = view['facts_state']
                    event = {k: state[k] for k in ('owner_id', 'campaign_id', 'contact_id', 'attempt_id', 'session_id', 'line_id')}
                    event.update(event_id=uuid4().hex, kind='confirmed', base_version=state['version'],
                                 field='pickup', value=False, unit=None, source=dict(turn_id='U1', revision=1,
                                 quote='Нет', time_ms=(time.monotonic_ns() - call['origin']) // 1_000_000))
                    state = apply_fact(state, event, questions=questions)
                    view.update(facts_state=state, card_version=state['version'])
                heard_ids = tuple(view['facts_state']['facts'])
                effect, = question_event(questions, Event('finish'), heard=heard_ids)
                self.assertEqual(effect.kind, 'recap' if heard else 'finish')
                if heard:
                    self.assertEqual(effect.fact_ids, ('pickup',))
                    question_event(questions, Event('commit', None, effect.question_id, 'R1', 1), heard=heard_ids)
                    question_event(questions, Event('playback_aborted', None, effect.question_id, 'R1', 1))
                    self.assertEqual(questions.state.history[-1].status, 'aborted')
                self.assertFalse(any(x.kind == 'recap' for x in question_event(questions, Event('finish'), heard=heard_ids)))
                self.assertTrue(questions.state.finished)
                view.update(turn_id='U1', revision=1, final_text='Нет' if heard else 'Пока не знаю')
                facts = deepcopy(view['facts_state']['facts'])
                self.capture(call, view, questions)
                self.close_input(call, view['turn_id'], view['final_text'])
                end = self.line(call, 'line_ended', end_reason='remote_hangup')
                frozen = self.state(call)['packet']
                self.assertIsInstance(frozen, dict)
                late = Question('late-loss', None, None, 'loss', view['transcript_ref'], 'U1', 'clarification')
                effect, = question_event(questions, Event('enqueue', late))
                self.assertEqual((effect.kind, effect.question_id), ('post_call', late.question_id))
                self.assertIn(late.question_id, questions.state.post_call)
                self.capture(call, view, questions, late=True)
                completion.poll(self.db, ACTOR, SCOPE)
                packet = self.packet(call, end)
                self.assertEqual(packet, frozen)
                saved = packet.get('facts_state', packet)
                self.assertEqual(saved['facts'], facts)
                if heard:
                    self.assertIs(saved['facts']['pickup']['value'], False)
                    self.assertTrue(any(r.get('response_id') == 'R1' and r.get('status') == 'aborted'
                                        for r in records(packet)))
                self.assertNotIn(late.question_id, json.dumps(packet))
                self.assertIsNone(packet.get('consent'))
                self.assertEqual(packet['operations'], [])
                self.assertEqual([r[0] for r in self.db.execute('SELECT job_id FROM attempt_jobs')], [call['key']['job_id']])

    def prepare(self, call, store):
        versions = self.cfg['kb_versions']
        hits = self.kb.search('-7', manager_id='buyer', manager_version=versions['buyer'],
                              campaign_id='lots', campaign_version=versions['lots'], commercial=True, source_id='prices')
        self.assertEqual(len(hits), 2)
        ref, _ = knowledge_reference(hits, 'Цена B-7 в июне?', True, binding=bound_address(dict(resource='B-7')))
        self.assertEqual((ref['period'], ref['price']), ('июнь', '13000'))
        scope = dict(SCOPE, attempt_id=call['attempt_id'])
        origin = store.conversation(ACTOR, scope, self.cfg)
        self.assertEqual(origin['call_id'], call['call_id'])
        quote = dict(turn_id='U8', revision=1, quote='Да, верно', time_ms=(time.monotonic_ns() - call['origin']) // 1_000_000)
        terms = dict(unit=ref['unit'], period=ref['period'])
        delta = dict(before=12500, value=int(ref['price']), unit=ref['unit'], confirmation=quote)
        data = dict(topic_id='order', tool_id='buy', address=dict(table_key='offers', item_id='B', field='price'),
                    resource=ref['resource'], inputs=dict(article=ref['resource'], rate=delta['value']),
                    reference=ref, terms=terms, delta=delta, card_version=5)
        proposal = dict(data, delivery='playback_done', response_id='R8', turn_id='U8', revision=1)
        time.sleep(0.002)
        consent = dict(turn_id='U9', revision=1, quote='Оформляйте', time_ms=(time.monotonic_ns() - call['origin']) // 1_000_000)
        data['consent'] = dict(proposal=proposal, final=consent)
        cmd = dict(scope=scope, kind='prepare', command_id=uuid4().hex, cause_id=proposal['response_id'],
                   expected_version=0, occurred_at=stamp(), payload=data)
        prepared = store.prepare(ACTOR, cmd)
        self.assertEqual(prepared['state'], 'prepared', prepared)
        return cmd, prepared

    def test_operation_cutoff(self):
        for captured in (False, True):
            with self.subTest(captured=captured):
                self.open_run()
                call = self.start(offers=[dict(item_id='B', product='Ячмень', price=12500)])
                store = OperationStore(self.db)
                cmd, prepared = self.prepare(call, store)
                key, scope = prepared['idempotency_key'], cmd['scope']
                view, questions = self.dialogue(call)
                view['operations'] = [store.get(ACTOR, key)]
                with closing(PublicationStore(self.path)) as pub:
                    current = pub.current(**ACTOR)
                rights = dict(ACTOR, blocked=False, skills=current['profile']['skills'], tools=current['blocks']['actions']['tools'])
                ticket = store.claim(ACTOR, key, live=rights, current=cmd['payload'])
                self.assertEqual(ticket['state'], 'sent', ticket)
                if captured:
                    self.capture(call, view, questions)
                self.send(call, 'input_closed', turn_id='U10', playback_epoch=3, last_sequence=51, state='speech')
                end = self.line(call, 'line_ended', end_reason='remote_hangup')
                self.pending(call)
                cut = store.at_hangup(ACTOR, scope)
                frozen, = cut
                self.assertEqual((frozen['version'], frozen['tool_call_id'], frozen['state']),
                                 (ticket['version'], ticket['tool_call_id'], 'unknown'))
                self.assertIs(frozen['review'], True)
                self.assertIsNone(frozen['external_id'])
                self.assertIsNone(frozen['pending_id'])
                # Оба срока действительно проходят. Никакого запроса к поставщику.
                time.sleep(3.01)
                with closing(OperationStore(self.path)) as reopened:
                    later = reopened.recover(ACTOR, key)
                    self.assertGreater(later['version'], frozen['version'])
                    self.assertEqual(reopened.events(ACTOR, scope)[-1]['kind'], 'operation_reconciled')
                    self.assertEqual(reopened.at_hangup(ACTOR, scope), cut)
                completion.poll(self.db, ACTOR, SCOPE)
                packet = self.packet(call, end)
                self.assertEqual((packet['asr'], packet['final']), ('review', None))
                self.assertEqual(self.state(call)['hold_reason'], 'asr_review')
                self.assertEqual(packet['operations'], cut)
                self.assertEqual(store.get(ACTOR, key), later)
                self.assertEqual([r[0] for r in self.db.execute('SELECT tool_call_id FROM operation_calls')],
                                 [ticket['tool_call_id']])
                self.assertEqual(packet.get('tool_refs'), [ticket['tool_call_id']])
