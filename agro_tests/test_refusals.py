"""Этап 12: R-050/051/098–101, N-13/16/17. Только локальный шлюз.
Словарь примеров: карточка phone_e164, enterprise, complete (bool), ссылки
как в событии; журнал refusal_events(kind), ban_applied один на эпизод.
Дополнение — новый event_id той же попытки, а не исправление дубля.
"""
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from itertools import count

from test_commands import Fixture
from test_imports import HEADER, MAP, open_store, schema


PHONE = '+44' + '2079460123'


class RefusalTests(Fixture):
    def setUp(self):
        super().setUp()
        from agrobot.attempts import AttemptStore
        self.db = AttemptStore(self.path, self.clock)
        self.addCleanup(self.db.close)
        self.ids = count()
        self.actors = {self.x: self.a, self.y: self.b, self.z: self.other}
        with closing(self.registry(self.path, self.clock)) as reg:
            self.q = reg.attach(**self.a, raw_phone='+44 20 7946 0124')[1]
        for cid in self.actors:
            self.do(cid, 'create_run', selection=[cid, self.q] if cid == self.x else [cid],
                    profile_id='pbx', source='adapter', starts_at=self.now.isoformat(),
                    attempt_limit=2, busy_minutes=5, no_answer_minutes=9, pause_minutes=0)
        self.job(self.x)
        self.admit(self.x)
        self.dispatch(self.x)
        self.line(self.x, 'dial_started')
        self.line(self.x, 'answered')
        self.event = dict(scope=self.scope(self.x), contact_id=self.x, event_id='ref-1',
                          attempt_id=self.snap(self.x)['attempts'][0]['attempt_id'],
                          reason='do_not_call', quote='Больше не звоните',
                          occurred_at=self.now.isoformat(), audio_ref='private.wav',
                          transcript_ref='private.txt')

    def sql(self, stmt, *args):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(stmt, args).fetchall()

    def scope(self, cid):
        return dict(self.actors[cid], run_id=f'run-{cid}')

    def snap(self, cid):
        return self.db.snapshot(self.actors[cid], self.scope(cid))

    def command(self, cid, kind, **data):
        version = 0 if kind == 'create_run' else self.snap(cid)['version']
        return dict(scope=self.scope(cid), command_id=f'cmd-{next(self.ids)}', kind=kind,
                    expected_version=version, occurred_at=self.now.isoformat(), payload=data)

    def do(self, cid, kind, **data):
        r = self.db.execute(self.actors[cid], self.command(cid, kind, **data))
        self.assertEqual(r['outcome'], 'applied', (kind, r))

    def job(self, cid, slot=False):
        due = self.now + timedelta(minutes=30 if slot else 0)
        card = dict(stage='Б2', activity='active')
        proof = {}
        if slot:
            card.update(action='callback_evening', callback_at=due.isoformat())
            last = dict(local_date=due.date().isoformat(), local_time=due.strftime('%H:%M'), timezone='UTC',
                        repeated=True, confirmed=True, readback_ref='R1', confirmation_ref='U1')
            proof['agreement'] = dict(agreed_at=self.now.isoformat(), revisions=[last])
        self.do(cid, 'create_job', job_id=f'j{cid}', contact_id=cid, card=card, **proof,
                due_at=due.isoformat(), basis=card.get('action', 'initial'), plan_version=1)

    def admit(self, cid):
        self.do(cid, 'reserve', job_id=f'j{cid}', reservation_id=f'r{cid}')
        self.do(cid, 'admit', job_id=f'j{cid}')

    def dispatch(self, cid, result='accepted'):
        self.do(cid, 'dispatch', job_id=f'j{cid}', line_id=f'l{cid}', result=result)

    def line(self, cid, status, late=False):
        event = dict(scope=self.scope(cid), event_id=f'line-{next(self.ids)}', status=status,
                     attempt_id=self.snap(cid)['attempts'][0]['attempt_id'], line_id=f'l{cid}',
                     occurred_at=self.now.isoformat(), profile_id='pbx', source='adapter')
        r = self.db.on_call_event(self.actors[cid], event)
        if not late:
            self.assertEqual(r['outcome'], 'applied')

    def company(self, cid, name='Поле'):
        actor = self.actors[cid]
        with open_store(self.path, self.clock) as imp:
            key = imp.preview_import(actor, 'csv', HEADER + f'UTC,{PHONE},{name}', MAP.copy(), schema())['import_id']
            self.assertEqual(imp.commit_import(actor, key)['contact_ids'], [cid])

    def refusals(self):
        from agrobot.refusals import RefusalStore
        return closing(RefusalStore(self.path, self.clock))

    def submit(self, actor=None, **changes):
        with self.refusals() as store:
            return store.apply_refusal(actor or self.a, dict(deepcopy(self.event), **changes))

    def apply(self, **changes):
        r = self.submit(**changes)
        self.assertEqual(r['outcome'], 'applied')
        self.assertTrue(r['refusal_id'])
        self.assertEqual(r['scope'], self.scope(self.x))
        self.assertEqual(self.utc(r['applied_at']), self.now)
        return r

    def cards(self, cid):
        with self.refusals() as store:
            return store.list_refusals(self.actors[cid], self.scope(cid))

    def card(self):
        row, = self.cards(self.x)
        return row

    def gate(self, cid):
        with closing(self.registry(self.path, self.clock)) as reg:
            return reg.admission(self.actors.get(cid, self.a), cid)['allowed']

    def bans(self):
        return self.sql("SELECT count(*) FROM refusal_events WHERE kind='ban_applied'")[0][0]

    def cancelled(self, cid, prior):
        snap = self.snap(cid)
        job, = [j for j in snap['jobs'] if j['job_id'] == prior['job_id']]
        self.assertEqual((job['state'], job['reservation_id']), ('cancelled', None))
        self.assertGreater(job['plan_version'], prior['plan_version'])
        card, = snap['cards']
        self.assertEqual((card['action'], card.get('callback_at'), card['stage']),
                         ('manager_review', None, 'Б2'))
        self.assertEqual(self.sql('SELECT job_id FROM active_plans WHERE contact_id=?', cid), [])

    def test_verified_card_replay_and_privacy(self):
        self.company(self.x)
        self.company(self.y, 'Сосед')
        self.event.update(phone_e164='+44' + '2079460124', enterprise='Подмена')
        r = self.apply()
        card = self.card()
        for field in ('reason', 'quote', 'audio_ref', 'transcript_ref', 'attempt_id', 'contact_id'):
            self.assertEqual(card[field], self.event[field])
        self.assertEqual((card['refusal_id'], card['phone_e164'], card['enterprise']),
                         (r['refusal_id'], PHONE, 'Поле'))
        self.assertIs(card['complete'], True)
        self.assertTrue(self.gate(self.q))
        for cid in (self.y, self.z):
            self.assertEqual(self.cards(cid), [])
            with self.refusals() as store:
                try:
                    result = store.list_refusals(self.actors[cid], self.scope(self.x))
                except PermissionError:
                    continue
                if result != []:
                    self.forbidden(result)
        before = self.snap(self.x)
        self.now += timedelta(days=1)
        self.assertEqual(self.submit(), r)
        self.assertEqual(self.submit(quote='Другая цитата')['outcome'], 'conflict')
        self.assertEqual(self.snap(self.x), before)
        self.assertEqual(self.card(), card)
        self.assertEqual(self.bans(), 1)

    def test_incomplete_then_import_and_late_evidence(self):
        r = self.apply(audio_ref=None, transcript_ref=None)
        self.assertFalse(self.gate(self.y))
        self.assertFalse(self.card()['enterprise'])
        self.assertIs(self.card()['complete'], False)
        axes = self.snap(self.x)['cards']
        self.company(self.x)
        self.assertEqual(self.card()['enterprise'], 'Поле')
        self.assertIs(self.card()['complete'], False)
        self.now += timedelta(minutes=1)
        extra = self.submit(event_id='materials')
        self.assertEqual(extra['refusal_id'], r['refusal_id'])
        card = self.card()
        self.assertEqual((card['refusal_id'], card['audio_ref'], card['transcript_ref']),
                         (r['refusal_id'], 'private.wav', 'private.txt'))
        self.assertIs(card['complete'], True)
        self.assertEqual(self.snap(self.x)['cards'], axes)
        self.assertEqual(self.bans(), 1)

    def test_ban_before_dispatch_invalidates_permit_and_fresh_command(self):
        for cid in (self.y, self.z):
            self.job(cid)
            self.admit(cid)
        other = self.snap(self.z)
        prior, = self.snap(self.y)['jobs']
        pending = self.command(self.y, 'dispatch', job_id=prior['job_id'], line_id='late', result='accepted')
        version = self.sql('SELECT claim_version FROM recipients WHERE owner_id=? AND phone_e164=?', 'A', PHONE)
        r = self.apply()
        self.assertIn(prior['job_id'], r['cancelled_job_ids'])
        self.assertGreater(self.sql('SELECT claim_version FROM recipients WHERE owner_id=? AND phone_e164=?', 'A', PHONE)[0][0], version[0][0])
        self.cancelled(self.y, prior)
        self.assertEqual(self.snap(self.y)['attempts'][0]['status'], 'cancelled')
        for cmd in (pending, self.command(self.y, 'dispatch', **pending['payload'])):
            self.assertIn(self.db.execute(self.b, cmd)['outcome'], ('blocked', 'stale'))
        self.assertEqual([e for e in self.snap(self.y)['journal'] if e['kind'] == 'dispatch'
                          and e['outcome'] == 'applied'], [])
        self.assertNotIn('private', str(self.snap(self.y)))
        self.assertNotIn('do_not_call', str(self.snap(self.y)))
        self.assertEqual(self.snap(self.z), other)
        self.dispatch(self.z)

    def test_slot_timer_reimport_and_unmaterialized_plan(self):
        self.job(self.y, slot=True)
        slot, = self.snap(self.y)['jobs']
        third = dict(self.a, campaign_id='C3')
        with closing(self.registry(self.path, self.clock)) as reg:
            cid = reg.attach(**third, raw_phone=PHONE)[1]
        self.actors[cid] = third
        self.company(cid)
        with open_store(self.path, self.clock) as imp:
            plan, = imp.select_contacts(third, 'pending', [cid])
        r = self.apply()
        for jid in (slot['job_id'], plan['job_id']):
            self.assertIn(jid, r['cancelled_job_ids'])
        self.cancelled(self.y, slot)
        self.now += timedelta(minutes=30)
        self.company(self.y)
        with open_store(self.path, self.clock) as imp:
            for i in (self.x, self.y, cid):
                row, = imp.select_contacts(self.actors[i], 'again', [i])
                self.assertEqual((row['status'], row['reason']), ('held', 'blocked'))
        timer = self.command(self.y, 'reserve', job_id=slot['job_id'], reservation_id='timer')
        self.assertEqual(self.db.execute(self.b, timer)['outcome'], 'blocked')
        self.cancelled(self.y, slot)

    def test_after_dispatch_stop_reconcile_late_busy_no_retry(self):
        self.job(self.y)
        self.admit(self.y)
        self.dispatch(self.y, 'unknown')
        r = self.apply()
        self.assertIs(r['stop_required'], True)
        self.assertIs(r['reconciliation_required'], True)
        for status in ('dial_started', 'busy'):
            self.line(self.y, status, late=True)
        self.now += timedelta(minutes=5)
        self.assertFalse(self.gate(self.y))
        self.assertEqual([j for j in self.snap(self.y)['jobs'] if j['basis'] == 'retry'], [])
        cmd = self.command(self.y, 'dispatch', job_id=f'j{self.y}', result='accepted', line_id='again')
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')

    def test_late_ban_after_end_cancels_waiting_retry(self):
        self.job(self.y)
        self.admit(self.y)
        self.dispatch(self.y)
        self.line(self.y, 'dial_started')
        self.line(self.y, 'busy')
        retry, = [j for j in self.snap(self.y)['jobs'] if j['basis'] == 'retry']
        self.now += timedelta(seconds=3, milliseconds=1)
        r = self.apply()
        self.assertIn(retry['job_id'], r['cancelled_job_ids'])
        self.cancelled(self.y, retry)
        self.now += timedelta(minutes=5)
        cmd = self.command(self.y, 'reserve', job_id=retry['job_id'], reservation_id='retry')
        self.assertEqual(self.db.execute(self.b, cmd)['outcome'], 'blocked')
        self.assertEqual(self.snap(self.y)['run']['spent'], 1)

    def test_non_target_respects_pause_and_preserves_neighbor(self):
        self.job(self.y)
        until = self.now + timedelta(minutes=10)
        self.sql('UPDATE recipients SET hold_until=? WHERE owner_id=? AND phone_e164=?',
                 until.isoformat(), 'A', PHONE)
        prior = self.snap(self.y)
        r = self.apply(reason='non_target', quote='Не наш профиль')
        self.assertEqual(self.card()['reason'], 'non_target')
        self.assertNotIn(f'j{self.y}', r['cancelled_job_ids'])
        self.assertEqual(self.snap(self.y), prior)
        self.assertFalse(self.gate(self.y))
        self.company(self.x)
        self.now = until
        self.assertFalse(self.gate(self.x))
        self.assertTrue(self.gate(self.y))
        self.assertEqual(self.cards(self.y), [])
        self.admit(self.y)
        self.dispatch(self.y)

    def test_local_event_cannot_weaken_global(self):
        self.apply()
        self.submit(reason='non_target', event_id='local')
        self.assertFalse(self.gate(self.x))
        self.assertFalse(self.gate(self.y))
        self.assertEqual(self.card()['reason'], 'do_not_call')
        self.assertTrue(self.gate(self.z))

    def test_reject_unlinked_or_foreign_without_changes(self):
        self.assertEqual(self.cards(self.x), [])
        before = self.snap(self.x)
        for actor, changes in [(self.other, {}), (self.b, {}), (self.a, dict(contact_id=self.q)),
                               (self.a, dict(attempt_id='unknown')), (self.a, dict(reason='busy')),
                               (self.a, dict(scope=dict(self.scope(self.x), run_id='wrong')))]:
            with self.subTest(actor=actor, changes=changes):
                result = self.submit(actor, **changes)
                self.assertIn(result['outcome'], ('forbidden', 'invalid'))
                self.assertFalse(result.get('refusal_id'))
                self.assertEqual(self.cards(self.x), [])
                self.assertEqual(self.snap(self.x), before)
                self.assertTrue(self.gate(self.x))
                self.assertTrue(self.gate(self.q))
        self.assertEqual(self.bans(), 0)
        self.apply()
        self.forbidden(self.submit(self.other))

    def test_concurrent_replay(self):
        def writer(i, gate):
            with self.refusals() as store:
                gate.wait()
                return store.apply_refusal(self.a, deepcopy(self.event))
        first, second = self.race(writer)
        self.assertEqual(first['outcome'], 'applied')
        self.assertEqual(first, second)
        self.assertEqual(self.card()['refusal_id'], first['refusal_id'])
        self.assertEqual(self.bans(), 1)

    def check_hold(self):
        row, = self.sql('''SELECT h.contact_id,h.event_id,h.request,p.owner_id,p.phone_e164
                           FROM refusal_holds h JOIN recipients p USING(recipient_id)''')
        local = self.x if self.event['reason'] == 'non_target' else None
        self.assertEqual((row[0], row[1], json.loads(row[2]), *row[3:]),
                         (local, self.event['event_id'], self.event, 'A', PHONE))

    def check_replay(self, receipt):
        before = [self.snap(cid) for cid in self.actors]
        self.now += timedelta(minutes=1)
        self.assertEqual(self.submit(), receipt)
        self.assertEqual([self.snap(cid) for cid in self.actors], before)
        self.assertEqual(self.sql('SELECT event_id FROM refusal_holds'), [])
        row, = self.sql('SELECT event_id,kind,refusal_id,request,receipt FROM refusal_events')
        self.assertEqual(row[:3], (self.event['event_id'], 'ban_applied', receipt['refusal_id']))
        self.assertEqual(json.loads(row[3]), self.event)
        self.assertEqual(json.loads(row[4]), receipt)
        self.assertEqual(self.card()['refusal_id'], receipt['refusal_id'])

    def check_snapshot(self, replacement):
        from agrobot.refusals import RefusalStore
        self.job(self.y, slot=True)
        self.job(self.z, slot=True)
        before = {cid: self.snap(cid) for cid in self.actors}
        event = deepcopy(self.event)

        def clock():
            self.check_hold()  # Отдельное соединение видит уже зафиксированное удержание.
            event.update(reason=replacement, event_id='changed', quote='Подмена',
                         audio_ref='other.wav', transcript_ref='other.txt')
            event['scope'].update(self.scope(self.z))
            return self.now

        with closing(RefusalStore(self.path, clock)) as store:
            receipt = store.apply_refusal(self.a, event)
        self.assertEqual(event['reason'], replacement)
        self.assertEqual(receipt['outcome'], 'applied')
        local = self.event['reason'] == 'non_target'
        self.assertEqual(self.gate(self.y), local, self.card()['reason'])
        self.assertFalse(self.gate(self.x))
        self.assertTrue(self.gate(self.z))
        self.assertEqual(self.snap(self.z), before[self.z])
        self.assertEqual(self.cards(self.z), [])
        self.assertEqual(self.cards(self.y), [])
        affected = [self.x] if local else [self.x, self.y]
        self.assertCountEqual(receipt['cancelled_job_ids'], [f'j{cid}' for cid in affected])
        for cid in affected:
            self.cancelled(cid, before[cid]['jobs'][0])
        if local:
            self.assertEqual(self.snap(self.y), before[self.y])
        self.assertEqual(receipt['scope'], self.scope(self.x))
        card = self.card()
        for key in ('reason', 'quote', 'audio_ref', 'transcript_ref', 'contact_id', 'attempt_id'):
            self.assertEqual(card[key], self.event[key])
        self.assertEqual(card['phone_e164'], PHONE)
        self.check_replay(receipt)

    def test_clock_cannot_narrow_global_refusal(self):
        self.check_snapshot('non_target')

    def test_clock_cannot_expand_local_refusal(self):
        self.event.update(reason='non_target', quote='Не наш профиль')
        self.check_snapshot('do_not_call')

    def test_full_journal_rollback_keeps_hold_until_exact_retry(self):
        self.job(self.y, slot=True)
        before = {cid: self.snap(cid) for cid in self.actors}
        self.assertEqual(self.cards(self.x), [])
        self.sql("""CREATE TRIGGER rollback_event BEFORE INSERT ON refusal_events
                    BEGIN SELECT RAISE(ROLLBACK,'qa event'); END""")
        self.assertEqual(self.submit(), dict(outcome='reconcile', reconciliation_required=True))
        self.sql('DROP TRIGGER rollback_event')
        self.assertEqual(self.sql('SELECT event_id FROM refusal_events'), [])
        self.assertEqual(self.cards(self.x), [])
        self.assertEqual(self.sql('SELECT banned FROM recipients WHERE owner_id=? AND phone_e164=?',
                                  'A', PHONE), [(0,)])
        self.assertEqual({cid: self.snap(cid) for cid in self.actors}, before)
        self.assertEqual(self.submit(reason='non_target')['outcome'], 'conflict')
        self.check_hold()
        self.assertEqual([self.gate(cid) for cid in (self.x, self.y, self.z, self.q)],
                         [False, False, True, True])
        receipt = self.apply()
        self.cancelled(self.y, before[self.y]['jobs'][0])
        self.check_replay(receipt)
        self.assertFalse(self.gate(self.y))

    def test_journal_failure_rolls_back_and_closes_gate(self):
        self.job(self.y)
        before = self.snap(self.y)
        self.assertEqual(self.cards(self.x), [])
        self.sql("""CREATE TRIGGER fail_ban BEFORE INSERT ON refusal_events
                    WHEN NEW.kind='ban_applied' BEGIN SELECT RAISE(ABORT,'qa journal'); END""")
        try:
            result = self.submit()
        except sqlite3.IntegrityError as exc:
            self.assertIn('qa journal', str(exc))
        else:
            self.assertNotEqual(result['outcome'], 'applied')
            self.assertFalse(result.get('refusal_id'))
        self.sql('DROP TRIGGER fail_ban')
        self.assertEqual(self.bans(), 0)
        self.assertEqual(self.cards(self.x), [])
        self.assertEqual(self.snap(self.y)['jobs'], before['jobs'])
        self.assertEqual(self.sql('SELECT banned FROM recipients WHERE owner_id=? AND phone_e164=?', 'A', PHONE), [(0,)])
        self.assertFalse(self.gate(self.x))
        self.assertFalse(self.gate(self.y))
        self.assertTrue(self.gate(self.z))
        reserve = self.command(self.y, 'reserve', job_id=f'j{self.y}', reservation_id='after-error')
        self.assertEqual(self.db.execute(self.b, reserve)['outcome'], 'blocked')
        self.apply()
        self.assertEqual(self.bans(), 1)

    def failed_release_with_slot(self):
        self.job(self.y, slot=True)
        before = self.snap(self.y)
        slot, = before['jobs']
        self.assertTrue(before['cards'][0]['callback_at'])
        ban = self.cmd('ban', 1, 'release', claim_version=1, banned=True)
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
            self.sql("""CREATE TRIGGER fail_slot BEFORE INSERT ON journal WHEN NEW.command_id='ban'
                        BEGIN SELECT RAISE(ROLLBACK,'qa slot'); END""")
            try:
                result = reg.release(self.a, ban)
            except sqlite3.IntegrityError as exc:
                self.assertIn('qa slot', str(exc))
            else:
                self.assertNotEqual(result['outcome'], 'applied')
        self.sql('DROP TRIGGER fail_slot')
        self.assertEqual(self.snap(self.y), before)
        return ban, slot

    def test_release_retry_after_local_refusal_and_verified_import(self):
        ban, slot = self.failed_release_with_slot()
        prior = self.snap(self.y)
        self.assertFalse(self.gate(self.y))
        local = self.apply(reason='non_target', quote='Не наш профиль')
        self.assertFalse(self.card()['complete'])
        self.company(self.x)
        card = self.card()
        self.assertEqual((card['refusal_id'], card['enterprise'], card['reason'], card['complete']),
                         (local['refusal_id'], 'Поле', 'non_target', True))
        self.assertEqual(self.snap(self.y), prior)
        self.assertEqual(self.sql('SELECT holder,claim_version,banned FROM recipients '
                                  'WHERE owner_id=? AND phone_e164=?', 'A', PHONE), [(self.x, 1, 0)])
        with closing(self.registry(self.path, self.clock)) as reg:
            receipt = reg.release(self.a, deepcopy(ban))
            self.assertEqual(receipt['outcome'], 'applied')
            self.cancelled(self.y, slot)
            after = self.snap(self.y)
            self.assertEqual(reg.release(self.a, ban), receipt)
        self.assertEqual(self.snap(self.y), after)
        self.assertEqual(self.sql('SELECT command_id FROM release_holds'), [])
        self.assertEqual(self.sql("SELECT event_id FROM journal WHERE command_id='ban'"),
                         [(receipt['event_id'],)])
        self.assertEqual(self.card(), card)
        self.assertFalse(self.gate(self.y))
        self.assertTrue(self.gate(self.z))

    def test_release_ban_rollback_then_cancel_slot(self):
        ban, slot = self.failed_release_with_slot()

        def retry(i, barrier):
            with closing(self.registry(self.path, self.clock)) as reg:
                barrier.wait()
                return reg.release(self.a, deepcopy(ban))

        receipt, duplicate = self.race(retry)
        self.assertEqual(receipt['outcome'], 'applied')
        self.assertEqual(duplicate, receipt)
        self.assertEqual(self.sql("SELECT event_id FROM journal WHERE command_id='ban'"),
                         [(receipt['event_id'],)])
        with closing(self.registry(self.path, self.clock)) as reg:
            self.cancelled(self.y, slot)
            after = self.snap(self.y)
            self.now += timedelta(minutes=30)
            self.assertEqual(reg.release(self.a, ban), receipt)
            self.assertEqual(self.snap(self.y), after)
            timer = self.command(self.y, 'reserve', job_id=slot['job_id'], reservation_id='timer')
            self.assertEqual(self.db.execute(self.b, timer)['outcome'], 'blocked')

    def test_release_ban_unknown_requires_stop_and_reconciliation_on_replay(self):
        self.job(self.y)
        self.admit(self.y)
        self.dispatch(self.y, 'unknown')
        ban = self.cmd('ban', 1, 'release', claim_version=1, banned=True)
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
            receipt = reg.release(self.a, ban)
            self.assertEqual(receipt['outcome'], 'applied')
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.release(self.a, ban), receipt)
            _, last = reg.history(self.a, self.x)
            for record in (receipt, last):
                self.assertIs(record['stop_required'], True)
                self.assertIs(record['reconciliation_required'], True)
        retry = self.command(self.y, 'dispatch', job_id=f'j{self.y}', result='accepted', line_id='again')
        self.assertEqual(self.db.execute(self.b, retry)['outcome'], 'blocked')
        self.assertEqual(len(self.snap(self.y)['attempts']), 1)

    def test_late_final_after_release_blocks_next_claim(self):
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
            end = self.cmd('hangup', 1, 'release', claim_version=1, human=True,
                           ended_at=self.now.isoformat(), banned=False)
            end['occurred_at'] = self.now.isoformat()
            receipt = reg.release(self.a, end)
            self.assertEqual(receipt['outcome'], 'applied')
            self.now += timedelta(seconds=4)
            self.apply()
            self.assertEqual(reg.release(self.a, end), receipt)
            self.assertFalse(self.gate(self.y))
            version, = self.sql('SELECT version FROM campaign_contacts WHERE contact_id=?', self.y)
            claim = self.cmd('again', version[0], 'claim', self.b, self.y)
            self.assertEqual(reg.claim(self.b, claim)['outcome'], 'blocked')

    def test_old_release_cannot_clear_new_claim_or_late_ban(self):
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
            end = self.cmd('end', 1, 'release', claim_version=1, ended_at=self.now.isoformat())
            end['occurred_at'] = self.now.isoformat()
            self.assertEqual(reg.release(self.a, end)['outcome'], 'applied')
            self.now += timedelta(seconds=4)
            self.assertEqual(reg.claim(self.b, self.cmd('new', 0, 'claim', self.b, self.y))['outcome'], 'applied')
            self.apply(reason='non_target', quote='Не наш профиль', event_id='local')
            self.assertFalse(self.gate(self.y))
            stale = self.cmd('old', 1, 'release', self.b, self.y, claim_version=1)
            self.assertEqual(reg.release(self.b, stale)['outcome'], 'stale')
            self.assertEqual(self.sql('SELECT holder FROM recipients WHERE owner_id=? AND phone_e164=?', 'A', PHONE), [(self.y,)])
            self.assertFalse(self.gate(self.x))
