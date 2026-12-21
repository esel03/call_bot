"""ПЛ-01–04. Настоящие публикации и резерв на временной SQLite без подключения к телефонии."""
import json
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from agrobot import attempts, autonomous, autonomous_live, commands, dialog_plan, dispatch, dual_plan, storage
from agrobot.api_queue import Queue
from agrobot.api_studio import _publish_state


class Planning(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'queue.sqlite'
        q = self.queue = Queue(self.path)
        self.mid = q.create_manager('Илья', 'agro')['id']
        cid = self.cid = q.create_campaign(self.mid, 'Учебная', 'agro')['id']
        q.publish(cid, q.preview(cid, 1, 1)['token'], uuid4().hex)
        csv = 'phone,company\n+12025550103,Цех\n+12025550104,Поле'
        data = q.preview_import(cid, 'csv', csv, dict(phone='phone', enterprise='company'))
        self.contacts = q.commit_import(cid, data['import_id'])['contact_ids']
        self.view = _publish_state(q, cid, 1)

    def start(self, example='repeat', **schedule):
        self.instant = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
        q = self.queue
        command = dict(kind='start', version=0, command_id=uuid4().hex,
                       contact_ids=self.contacts, starts_at=self.instant.isoformat(), **schedule)
        r = q.command(self.cid, command)
        self.scope = dict(q.actor(self.cid), run_id=r['run_id'])
        self.db = db = storage.connect(self.path)
        self.addCleanup(db.close)
        self.store = store = attempts.AttemptStore(db, self.clock)
        run = store._run(self.scope)
        with db:
            storage.begin_write(db)
            params = json.loads(run['settings'])
            self.snapshot = json.loads(db.execute('SELECT body FROM config_snapshots WHERE snapshot_id=?',
                                                  (params['snapshot_id'],)).fetchone()[0])
            limits = {entry['resource_key']: 2 for entry in autonomous.resources.balances(db, run['id'])
                      if entry['kind'] in autonomous_live._SHARED}
            self.assertTrue(autonomous_live._limits(db, run, limits, self.instant))
            self.contacts = [r[0] for r in db.execute('SELECT contact_id FROM attempt_jobs ORDER BY due_at,job_id')]
            for cid, sample in zip(self.contacts, (example, 'vat')):
                row = db.execute('SELECT card FROM attempt_cards WHERE run=? AND contact_id=?',
                                 (run['id'], cid)).fetchone()
                card = json.loads(row[0])
                card.update(dual_plan.training_example(sample) if isinstance(sample, str) else sample)
                db.execute('UPDATE attempt_cards SET card=? WHERE run=? AND contact_id=?',
                           (json.dumps(card), run['id'], cid))
        self.reserve()

    def clock(self):
        return self.instant

    def reserve(self):
        run = self.store._run(self.scope)
        db = self.db
        with db:
            storage.begin_write(db)
            job = autonomous.scheduler.select_next(db, self.instant)
            self.assertIsNotNone(job)
            self.jid = job['job_id']
            payload = dict(job_id=self.jid, reservation_id=uuid4().hex, snapshot_id=self.snapshot['snapshot_id'])
            command = dict(scope=self.scope, command_id=uuid4().hex, expected_version=run['version'],
                           kind='reserve', occurred_at=commands.utc(self.instant), payload=payload)
            state = attempts._command(db, run, 'reserve', payload, command['occurred_at'])
            self.assertEqual(state, 'applied')
            self.store._record(run, 'reserve', 'applied', 'command:' + command['command_id'],
                               json.dumps(command, sort_keys=True), command['occurred_at'])
        reservation = db.execute('SELECT * FROM reservations WHERE run=? AND released_at IS NULL',
                                 (run['id'],)).fetchone()
        self.generation = {k: reservation[k] for k in ('claim_version', 'admission_version', 'reservation_id')}
        self.contact = json.loads(reservation['snapshot'])['contact_id']

    def prepare(self, dual):
        return dialog_plan.prepare_dialog_plan(
            self.db, self.scope, self.jid, **self.generation, snapshot=self.snapshot, revision=1,
            policy=autonomous._policy(self.scope, self.snapshot), client=None, now=self.clock, dual=dual)

    def test_baseline_local(self):
        self.start()
        self.assertEqual(self.contact, self.contacts[0])
        result = self.prepare(None)
        self.assertEqual((result['status'], result['source']), ('ready', 'local_template'))
        self.assertEqual(result['plan']['questions'][0]['path'], 'stock')
        self.assertIsNone(dual_plan.session_map(result['plan']))

    def test_repeat_and_vat(self):
        for name, asks in [('repeat', ['offers.price', 'offers.vat']), ('vat', ['offers.vat'])]:
            result = dual_plan.training_map(self.queue, self.cid, 1, name)
            self.assertEqual([q['path'] for q in result['questions']], asks)
            self.assertTrue(all(q['item_id'] == 'P1' for q in result['questions']))
            self.assertTrue(all(q['confirmation'] == 'spoken' for q in result['questions']))
            self.assertEqual(result['branches'][0]['action'], 'clarify_contact')
        self.assertEqual(self.queue.queue(self.cid)['jobs'], [])

    def test_schema_driven(self):
        q = self.queue
        mid = q.create_manager('Татьяна', 'rental')['id']
        cid = q.create_campaign(mid, 'Прокат', 'rental')['id']
        q.publish(cid, q.preview(cid, 1, 1)['token'], uuid4().hex)
        card = {'items': [dict(item_id='R1', model='Дрель'), dict(item_id='R2', model='Станок', days=3)],
                'facts': {'items/R2/days': dict(value=3, unit='сутки', confirmation='confirmed', source='прошлый звонок')}}
        mapping = dual_plan.training_map(q, cid, 1, card)
        self.assertNotIn('offers', mapping['card'])
        self.assertEqual([q['item_id'] for q in mapping['questions'] if q['path'] == 'items.days'], ['R1'])

    def test_zero_and_two_items(self):
        sample = dual_plan.training_example('repeat')
        sample['offers'][0]['volume'] = sample['facts']['offers/P1/volume']['value'] = 0
        sample['offers'].append(dict(item_id='P2'))
        before = deepcopy(sample)
        plan = dual_plan.build_map(self.view, sample)
        self.assertEqual(sample, before)
        self.assertEqual([q['item_id'] for q in plan['questions'] if q['path'] == 'offers.volume'], ['P2'])
        wire, expected = dual_plan._payload(plan, ['offers.volume', 'offers.vat'], uuid4().hex)
        self.assertEqual({q['field'] for q in wire['fields']}, {'offers.volume', 'offers.vat'})
        self.assertNotIn('P1', str(wire))
        self.assertNotIn('P2', str(wire))
        self.assertNotIn('14800', str(wire))
        self.assertEqual(len(expected), 3)
        self.assertEqual(len({x['item_alias'] for x in wire['fields']}), 2)
        self.assertEqual(wire['goal'], '')
        self.assertFalse(any(wire['preferences'].values()))
        self.assertFalse(wire['branches'])

    def test_reject_invalid_wire(self):
        plan = dual_plan.build_map(self.view, dual_plan.training_example('vat'))
        payload, proposed = dual_plan._payload(plan, ['offers.vat'], uuid4().hex)
        row = dict(field='offers.vat', item_alias=payload['fields'][0]['item_alias'],
                   text='Какие условия НДС?', reason='missing', priority=80)
        for questions in ([], [row, row], [dict(row, priority=True)], [dict(row, text='Назовите адрес?')],
                          [dict(row, item_alias='another')], [dict(row, field='offers.volume')],
                          [dict(row, text='Какая цена?')], [dict(row, next='self')], [dict(row, reason='expired')]):
            with self.assertRaises(ValueError):
                dual_plan.validate_proposal(dict(questions=questions, branches=[]), payload, proposed)
        with self.assertRaises(ValueError):
            dual_plan.validate_proposal(dict(questions=[row], branches=[dict(action='dial')]), payload, proposed)

    def provider(self, key=None, **options):
        from agrobot.dual import Dual
        from dual_support import synthetic
        return Dual(self.path, self.queue.owner, config=synthetic(
            self.queue.owner, self.cid, key, purposes=['call_plan'], extra=['stock'], **options))

    def assert_released(self):
        self.assertTrue(all(r['used'] == 0 for r in autonomous.resources.balances(self.db, self.store._run(self.scope)['id'])))
        for table in ('attempts', 'attempt_calls'):
            self.assertEqual(self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        self.assertFalse(self.db.execute('SELECT 1 FROM recipients WHERE holder IS NOT NULL').fetchone())
        self.assertFalse(self.db.execute('SELECT 1 FROM reservations WHERE released_at IS NULL').fetchone())

    def denied_dispatch(self, dual):
        live = dispatch.LiveRights()
        with self.queue.db() as db:
            rights = self.queue.live(db, self.queue.campaign(self.cid, db), published=True)
        self.assertTrue(live.replace(self.scope, 1, rights))
        data = dict(self.generation, job_id=self.jid, plan_version=1, revision=1,
                    snapshot_id=self.snapshot['snapshot_id'])
        command = dict(scope=self.scope, command_id=uuid4().hex, expected_version=data['admission_version'],
                       kind='dispatch', occurred_at=commands.utc(self.instant), payload=data)
        # Линия физически отсутствует. Ошибка допуска приведёт к падению теста до набора.
        with closing(dispatch.DispatchStore(self.path, self.clock, None, live, dual=dual)) as gateway:
            result = gateway.dispatch(self.scope, command)
        self.assertEqual(result['outcome'], 'blocked', result)
        self.assert_released()
        return result['reason']

    def test_p1_fallback_and_replay(self):
        self.start()
        dual = self.provider()
        result = self.prepare(dual)
        self.assertEqual(result['source'], 'local_card', result)
        self.assertEqual(result['reason'], 'no_key')
        self.assertEqual(self.prepare(dual), result)
        self.assertEqual(self.db.execute('SELECT count(*) FROM dual_audit').fetchone()[0], 1)
        self.assertEqual(result['plan']['questions'][0]['path'], 'offers.price')
        self.assertEqual(self.db.execute('SELECT sum(sent) FROM dual_audit').fetchone()[0], 0)

    def test_cached_legacy_plan_is_not_reactivated_in_unified_controller(self):
        self.start()
        legacy = self.prepare(self.provider())
        self.assertEqual(legacy['status'], 'ready')
        result = dialog_plan.prepare_dialog_plan(
            self.db, self.scope, self.jid, **self.generation, snapshot=self.snapshot, revision=1,
            policy=autonomous._policy(self.scope, self.snapshot, unified=True), client=None,
            now=self.clock, dual=None)
        self.assertEqual(result['status'], 'stale')
        self.assertEqual(self.db.execute('SELECT count(*) FROM dual_audit').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT purpose FROM dialog_plan_checked').fetchone()[0], 'call_plan')
        # Even another legacy entrypoint without its provider cannot revive it.
        self.assertEqual(self.prepare(None)['status'], 'stale')

    def test_p2_required(self):
        self.start()
        result = self.prepare(self.provider(required=['call_plan']))
        self.assertEqual(result['status'], 'held')
        self.assertEqual(result['reason'], 'no_key:individual_required')
        held = next(j for j in self.queue.queue(self.cid)['jobs'] if j['job_id'] == self.jid)
        self.assertEqual((held['state'], held['reason']), ('held', result['reason']))
        self.assert_released()

    def test_p2_card_change(self):
        self.start()
        dual = self.provider()
        self.assertEqual(self.prepare(dual)['status'], 'ready')
        with self.db:
            self.db.execute("""UPDATE attempt_cards SET card=json_set(card,'$.offers[0].volume',381)
                               WHERE contact_id=?""", (self.contact,))
        self.assertEqual(self.prepare(dual)['status'], 'stale')
        self.assertEqual(self.denied_dispatch(dual), 'plan_card_changed')

    def test_review_without_questions(self):
        done = dual_plan.training_example('vat')
        done['offers'][0]['vat'] = 'включён'
        done['facts']['offers/P1/vat'] = dict(value='включён', confirmation='confirmed', source='учебное подтверждение')
        self.start(done)
        result = self.prepare(self.provider(required=['call_plan']))
        self.assertEqual(result['reason'], 'review_no_questions')
        self.assertFalse(self.db.execute('SELECT 1 FROM dual_jobs').fetchone())
        self.assert_released()
        row = next(j for j in self.queue.queue(self.cid)['jobs'] if j['job_id'] == self.jid)
        self.assertEqual((row['next_action'], row['state']), ('manager_review', 'cancelled'))

    def test_p2_change_publication(self):
        self.start()
        q = self.queue
        c = q.campaign(self.cid)
        c['blocks']['dialogue']['goal'] = 'Проверить ассортимент и условия'
        q.edit_campaign(self.cid, c['version'], c['name'], c['blocks'])
        c = q.campaign(self.cid)
        q.publish(self.cid, q.preview(self.cid, c['version'], c['manager_version'])['token'], uuid4().hex)
        result = self.prepare(self.provider(required=['call_plan']))
        self.assertEqual(result['reason'], 'plan_publication_changed', result)
        self.assertFalse(self.db.execute('SELECT 1 FROM dual_jobs').fetchone())
        self.assert_released()

    def test_ban_before_preparation(self):
        self.start()
        with self.db:
            commands.cancel_plans(self.db, commands._contact(self.db, self.scope, self.contact), now=commands.utc(self.instant))
        self.assertEqual(self.prepare(self.provider())['status'], 'stale')
        self.assertFalse(self.db.execute('SELECT 1 FROM dual_jobs').fetchone())
        self.assert_released()

    def test_effective_flags(self):
        from agrobot.dual import Dual
        from dual_support import synthetic
        self.start()
        config = synthetic(self.queue.owner, self.cid, purposes=['turn_review'])
        dual = Dual(self.path, self.queue.owner, config=config)
        result = self.prepare(dual)
        self.assertEqual(result['source'], 'local_card')
        self.assertFalse(self.db.execute('SELECT 1 FROM dual_jobs').fetchone())

    def test_p2_expired_term(self):
        end = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=9, minute=0, second=2, microsecond=0)
        self.start(ends_at=end.isoformat())
        self.instant += timedelta(seconds=2)
        result = self.prepare(self.provider(required=['call_plan']))
        self.assertEqual(result['reason'], 'plan_expired')
        self.assert_released()

    def test_equal_card_versions_do_not_make_plans_interchangeable(self):
        from agrobot.line_session_policy import LineIdentity
        from agrobot.dual_line import LineQuestions

        def identity():
            session = uuid4().hex
            return LineIdentity(self.queue.owner, self.cid, self.scope['run_id'], str(self.contact), uuid4().hex,
                                'line', 'call', session, 'bridge', 'media-' + session, 'dispatch',
                                self.snapshot['snapshot_id'], self.mid, 1, 1, 1, 1,
                                self.generation['reservation_id'], self.generation['admission_version'],
                                self.generation['claim_version'])

        self.start()
        dual = self.provider()
        first = self.prepare(dual)['plan']
        one = identity()
        mapping = dual_plan.session_map(first, who=one)
        self.assertNotIn('phone', mapping['card'])
        self.assertNotIn('enterprise', mapping['card'])
        self.assertNotIn('dids', mapping['profile'])
        self.assertNotIn('skills', mapping['profile'])
        self.assertEqual(mapping['card_version'], 1)
        self.assertEqual(mapping['questions'][0]['path'], 'offers.price')
        first_line = LineQuestions(one, mapping, dual=None)
        first_line.final(dict(first_line.address, kind='final', turn_id='a', revision=1, text='Добрый день'))
        self.assertEqual(first_line.dialogue.selected['path'], 'offers.price')

        # Первая партия снята с набора, следующий резерв принадлежит второму контакту.
        with self.db:
            commands.cancel_plans(self.db, commands._contact(self.db, self.scope, self.contact), now=commands.utc(self.instant))
        self.assert_released()
        self.reserve()
        second = self.prepare(dual)['plan']
        two = identity()
        self.assertNotEqual(one.contact_id, two.contact_id)
        mapping = dual_plan.session_map(second, who=two)
        self.assertEqual(mapping['card_version'], 1)
        self.assertEqual([q['path'] for q in mapping['questions']], ['offers.vat'])
        second_line = LineQuestions(two, mapping, dual=None)
        second_line.final(dict(second_line.address, kind='final', turn_id='b', revision=1, text='Добрый день'))
        self.assertEqual(second_line.dialogue.selected['path'], 'offers.vat')
        with self.assertRaises(ValueError):
            dual_plan.session_map(first, who=two)
        with self.assertRaises(ValueError):
            dual_plan.session_map(second, who=one)

        # Даже при ошибке склейки на чтении содержимое от соседней строки не пройдёт допуск.
        with self.db:
            self.db.execute('UPDATE dialog_plan_checked SET plan=? WHERE job_id=?',
                            (json.dumps(first), self.jid))
        self.assertEqual(self.prepare(dual)['status'], 'stale')
        self.assertEqual(self.denied_dispatch(dual), 'plan_version')

    def test_previous_confirmation_and_freshness(self):
        card = dual_plan.training_example('vat')
        snapshot = deepcopy(self.view)
        snapshot['blocks']['dialogue'].update(plan_valid_hours={'offers.price': 24},
                                             plan_recheck=['offers.quality'])
        card['facts']['offers/P1/price']['confirmed_at'] = '2026-01-02T18:00:00+03:00'
        at = '2026-01-03T14:59:59+00:00'
        mapping = dual_plan.build_map(snapshot, card, at=at)
        self.assertEqual([q['path'] for q in mapping['questions']], ['offers.quality','offers.vat'])
        self.assertEqual(mapping['questions'][0]['reason'], 'recheck')
        mapping = dual_plan.build_map(snapshot, card, at='2026-01-03T15:00:00+00:00')
        self.assertEqual(mapping['questions'][0]['path'], 'offers.price')
        self.assertEqual(mapping['questions'][0]['reason'], 'expired')

    def test_disabled_operation_invalidates_reserved_fallback(self):
        self.start()
        dual = self.provider()
        self.assertEqual(self.prepare(dual)['source'], 'local_card')
        dual.rollback()
        self.assertEqual(self.denied_dispatch(dual), 'plan_revoked')

    def test_binding_excludes_unrelated_database(self):
        from agrobot.dual import Dual
        from dual_support import synthetic
        self.start()
        dual = Dual(self.path.with_name('other.sqlite'), self.queue.owner,
                    config=synthetic(self.queue.owner, self.cid, purposes=['call_plan']))
        with self.assertRaises(PermissionError):
            self.prepare(dual)
        self.assertFalse(self.db.execute('SELECT 1 FROM dialog_plan_checked').fetchone())
        self.assertFalse(self.db.execute('SELECT 1 FROM attempts').fetchone())
