"""19 D1–D9. Шлюз вызывается из очереди, журнал линии не зависит от БД."""
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from threading import Barrier, Event, current_thread, main_thread

import test_publication as pub
import test_resources as resources
from test_imports import HEADER, MAP, open_store, schema
from test_time_settings import at


DID = '+442079460999'
OTHER = '+442079460998'
PHONE = '+442079460001'


class Line:
    def __init__(self, case):
        self.case = case
        self.log = []
        self.result = 'accepted'
        self.line_id = None
        self.observed = []

    def queued(self, ready, proceed, command):
        ready.set()
        if not proceed.wait(10):
            raise TimeoutError('queue')
        return self.case.send(command)

    def dial(self, to, callerId, attemptId):
        if self.result == 'before_wire':
            self.observed.append(self.case.state())
            raise TimeoutError('no proof of submission')
        self.log.append(('dial', to, callerId, attemptId))
        self.observed.append(self.case.state())  # отдельное подключение в точке передачи
        if self.result == 'lost':
            raise TimeoutError('no acknowledgement')
        return dict(line_id=self.line_id or 'line-' + self.case.j, result=self.result)

    def stop(self, line_id):
        self.log.append(('stop', line_id))

    def reconcile(self, attempt_id):
        self.log.append(('reconcile', attempt_id))
        return dict(result='unknown')


class Fixture:
    def publish(self, mv=None, cv=None):
        m = pub.manager(mv, voice=f'voice-{mv}', dids=[DID, OTHER]) if mv is not None else None
        c = pub.campaign(cv) if cv is not None else None
        if c:
            b = c['blocks']
            b['dialogue']['script'] = f'Цена, версия {cv + 1}'
            b['delivery']['did'] = DID
            b['schema']['fields'][0].update(ask_in_call=True, required_for_completion=True)
            b['schema']['fields'].extend(schema(self.agro)['fields'])
        delta = pub.changes(m, c)
        preview = self.p.preview('A', delta, self.live)
        self.assertEqual(preview['errors'], [])
        result = self.p.publish('A', f'p-{mv}-{cv}', preview['token'], self.live)
        self.assertEqual(result['status'], 'config_published', result)

    def fresh(self, *, slot=False, agro=False, ready=True, capacity=1, source=None, versions=False, **extra):
        from agrobot.dispatch import LiveRights
        from agrobot.publication import PublicationStore
        self.rights = LiveRights()
        self.rights_version = 0
        f = self.f = resources.ResourceTests()
        self.addCleanup(f.doCleanups)
        f.fresh(**dict.fromkeys(resources.KINDS, capacity))
        self.p = PublicationStore(f.path)
        self.addCleanup(self.p.close)
        self.line = Line(self)
        self.live = dict(dids=[DID, OTHER], skills=['price', 'stock'], blocked=False,
                         kb_versions={'M1': 2, 'C1': 5}, attempts={}, jobs={})
        self.agro = agro
        self.publish(0, 0)
        if versions:
            for i in range(1, 7):
                self.publish(i if i <= 2 else None, i)
        self.config = self.p.confirm(self.p.reserve('A', 'C1', self.live), self.live)
        if source:
            self.source(*source)
        self.j, = f.group('R', [1], snapshot_id=self.config['snapshot_id'], lateness_minutes=5,
                          slot=at(18, 30) if slot else None, **extra)
        self.actor, self.scope, self.cid = f.jobs[self.j]
        if agro:
            self.import_company()
        if slot:
            f.now = at(18, 30)
        self.reserve(ready)

    def source(self, owner, phone):
        # Историческая отвеченная линия C2 без ресурсного контура (как в test_refusals).
        from agrobot.registry import PhoneRegistry
        f = self.f
        actor = dict(owner_id=owner, campaign_id='C2')
        scope = dict(actor, run_id='past')
        with closing(PhoneRegistry(f.path, f.clock)) as reg:
            cid = reg.attach(**actor, raw_phone=phone)[1]
        f.jobs['past'] = actor, scope, cid
        f.ok('past', 'create_run', selection=[cid], profile_id='pbx', source='adapter',
             starts_at=f.now.isoformat(), attempt_limit=2, busy_minutes=5, no_answer_minutes=9, pause_minutes=0)
        f.ok('past', 'create_job', contact_id=cid, card=dict(stage='Б2', activity='active'),
             basis='initial', plan_version=1, due_at=f.now.isoformat())
        f.ok('past')
        f.dispatch('past')
        f.line('past', 'dial_started')
        f.line('past', 'answered')
        # Синтетический отбой до запоздалой доставки отказа. Открытая C2 блокировала бы резерв C1.
        self.sql("UPDATE attempts SET ended_at=? WHERE job_id='past'", f.now.isoformat())
        self.sql("UPDATE attempt_jobs SET state='finished' WHERE job_id='past'")
        self.sql("UPDATE reservations SET released_at=? WHERE job_id='past'", f.now.isoformat())
        self.sql("DELETE FROM active_plans WHERE job_id='past'")
        self.event = dict(scope=scope, event_id='ban', contact_id=cid, attempt_id=f.job('past')['attempt_id'],
                          reason='do_not_call', quote='Не звоните', occurred_at=f.now.isoformat())

    def ban(self):
        from agrobot.refusals import RefusalStore
        with closing(RefusalStore(self.f.path, self.f.clock)) as store:
            return store.apply_refusal(self.f.jobs['past'][0], deepcopy(self.event))

    def import_company(self):
        with open_store(self.f.path, self.f.clock) as imp:
            key = imp.preview_import(self.actor, 'csv', HEADER + f'UTC,{PHONE},Поле', MAP.copy(), schema())
            self.assertEqual(imp.commit_import(self.actor, key['import_id'])['contact_ids'], [self.cid])

    def sql(self, stmt, *args):
        with closing(self.f.connect(self.f.path)) as db, db:
            return [tuple(r) for r in db.execute(stmt, args)]

    def state(self):
        return self.f.snap(self.j)

    def reserve(self, ready=True):
        self.f.ok(self.j, reservation_id=f'res-{next(self.f.ids)}')
        row = self.state()['reservations'][-1]
        self.tokens = {k: row[k] for k in ('reservation_id', 'claim_version', 'admission_version')}
        if ready:
            self.plan(7)
        self.cmd = self.f.command(self.j, 'dispatch', **self.tokens, plan_version=self.f.job(self.j)['plan_version'],
                                  snapshot_id=self.config['snapshot_id'], revision=7)
        self.before = self.state()

    def plan(self, revision):
        from agrobot.dialog_plan import prepare_dialog_plan
        template = dict(scope=self.scope, revision=revision, facts=[
            dict(path='price', type='number', required=True, branches=[])])
        with closing(self.f.connect(self.f.path)) as db:
            result = prepare_dialog_plan(db, self.scope, self.j, **self.tokens, snapshot=self.config,
                                         revision=revision, policy=dict(mode='LOCAL_ONLY', template=template),
                                         client=None, now=self.f.clock)
        self.assertEqual(result['status'], 'ready', result)

    def send(self, cmd=None, actor=None, restart=False):
        from agrobot.dispatch import DispatchStore
        from agrobot.storage import handoff
        scope = (cmd or self.cmd)['scope']
        self.assertEqual(scope, self.scope)
        with handoff:
            self.rights_version += 1
            self.assertTrue(self.rights.replace(scope, self.rights_version, self.live))
        gate = DispatchStore(self.f.path, self.f.clock, self.line, self.rights)
        if hasattr(gate, 'close'):
            if restart or current_thread() is not main_thread():
                with closing(gate):
                    return gate.dispatch(actor or self.actor, deepcopy(cmd or self.cmd))
            self.addCleanup(gate.close)
        return gate.dispatch(actor or self.actor, deepcopy(cmd or self.cmd))


class BindingTests(Fixture, unittest.TestCase):

    def test_ready_binding(self):
        for options in ({}, {'slot': True}, {'agro': True}, {'versions': True}):
            with self.subTest(options=options):
                self.fresh(**options)
                if options.get('versions'):
                    self.assertEqual((self.config['manager_version'], self.config['config_version']), (3, 7))
                    self.publish(3, 7)
                self.f.used(self.j, 1)
                self.assertEqual(self.f.claim(self.j), (self.cid, self.tokens['claim_version']))
                self.assertEqual(self.before['attempts'], [])
                self.assertEqual(self.before['reservations'][0]['snapshot']['snapshot_id'], self.config['snapshot_id'])
                self.assertEqual(self.sql('SELECT revision,status,admission_version FROM dialog_plan_checked'),
                                 [(7, 'ready', self.tokens['admission_version'])])

    def test_external_ban_revokes_reserved_job(self):
        self.fresh(source=('A', PHONE))
        receipt = self.ban()
        self.assertIn(self.j, receipt['cancelled_job_ids'])
        self.assertEqual(self.ban(), receipt)
        self.import_company()
        self.assertEqual(self.f.job(self.j)['state'], 'cancelled')
        self.f.used(self.j, 0)


class DispatchTests(Fixture, unittest.TestCase):
    def setUp(self):
        from agrobot.dispatch import DispatchStore
        self.assertTrue(callable(DispatchStore))

    def accepted(self, receipt=None):
        r = receipt if receipt is not None else self.send()
        self.assertEqual(r['outcome'], 'applied', r)
        aid = r['attempt_id']
        self.assertTrue(aid)
        self.assertEqual(self.line.log, [('dial', PHONE, DID, aid)])
        observed, = self.line.observed
        attempt, = observed['attempts']
        card, = self.before['cards']
        self.assertEqual((attempt['attempt_id'], attempt['previous_line'], attempt['previous_action']),
                         (aid, card['line'], card['action']))
        self.assertEqual(datetime.fromisoformat(attempt['dispatched_at']), self.f.now)
        after = self.state()
        self.assertEqual(after['attempts'][0]['line_id'], self.line.line_id or 'line-' + self.j)
        self.assertEqual(after['version'], r['version'])
        self.assertIn(r['event_id'], [e['event_id'] for e in after['journal']])
        self.assertIsNone(after['attempts'][0]['started_at'])
        self.assertEqual(after['run']['spent'], 0)
        self.f.used(self.j, 1)
        return r

    def denied(self, receipt=None, *, review=False):
        r = receipt if receipt is not None else self.send()
        self.assertEqual(self.line.log, [])
        self.assertNotEqual(r['outcome'], 'applied')
        self.assertTrue(r['reason'])
        now = self.state()
        self.assertEqual(now['run']['spent'], self.before['run']['spent'])
        self.assertEqual(now['calls'], [])
        self.assertEqual(now['attempts'], self.before['attempts'])
        if review:
            self.assertEqual(now['cards'][0]['action'], 'manager_review')
        else:
            self.assertEqual(now['cards'], self.before['cards'])
        return r

    def decision(self, reason=None):
        rows = self.state()['admission_decisions']
        self.assertGreater(len(rows), len(self.before['admission_decisions']))
        row = rows[-1]
        self.assertEqual(row['job_id'], self.j)
        self.assertEqual(datetime.fromisoformat(row['occurred_at']), self.f.now)
        self.assertEqual(row['plan_version'], self.cmd['payload']['plan_version'])
        self.assertTrue(row['versions'])
        self.assertTrue(row['limiter'])
        self.assertEqual(row['spent_after'], row['spent_before'])
        if reason:
            self.assertEqual(row['reason'], reason)
        return row

    def test_last_place_and_concurrent_replay(self):
        self.fresh()
        barrier = Barrier(2, timeout=10)
        def run():
            barrier.wait()
            return self.send()
        with ThreadPoolExecutor(2) as pool:
            first, second = [pool.submit(run) for _ in range(2)]
            self.assertEqual(first.result(), second.result())
        self.assertEqual(self.send(), first.result())
        self.accepted(first.result())
        self.assertIsNone(self.decision('eligible')['next_check_at'])

    def test_stale_envelope_and_foreign_actor(self):
        for field in ('actor', 'expected_version', 'job_id', 'reservation_id', 'claim_version',
                      'admission_version', 'plan_version', 'snapshot_id', 'revision'):
            with self.subTest(field=field):
                self.fresh()
                cmd = deepcopy(self.cmd)
                actor = self.actor.copy()
                if field == 'actor':
                    actor['owner_id'] = 'B'
                elif field == 'expected_version':
                    cmd[field] -= 1
                else:
                    old = cmd['payload'][field]
                    cmd['payload'][field] = old + 1 if isinstance(old, int) else 'foreign'
                r = self.send(cmd, actor)
                self.assertNotEqual(r['outcome'], 'applied')
                self.assertEqual(self.line.log, [])
                self.assertEqual(self.f.claim(self.j), (self.cid, self.tokens['claim_version']))
                self.f.used(self.j, 1)
                self.assertEqual(self.state()['cards'], self.before['cards'])

    def test_live_and_plan(self):
        for cause in ('missing_plan', 'new_revision', 'blocked', 'skills', 'dids', 'missing_dids',
                      'missing_blocked', 'kb_versions', 'holder', 'inactive', 'conflict', 'hold_until',
                      'attempt_limit', 'window', 'run_end', 'protection', 'priority'):
            with self.subTest(cause=cause):
                self.fresh(ready=cause != 'missing_plan', **({'ends_at': at(13).isoformat()} if cause == 'run_end' else {}))
                if cause == 'new_revision':
                    self.plan(8)
                elif cause.startswith('missing_') and cause != 'missing_plan':
                    del self.live[cause[8:]]
                elif cause in self.live:
                    self.live[cause] = dict(blocked=True, skills=['stock'], dids=[OTHER],
                                            kb_versions={'M1': 3, 'C1': 5})[cause]
                elif cause == 'holder':
                    self.sql('UPDATE recipients SET holder=NULL,claim_version=claim_version+1')
                elif cause == 'inactive':
                    self.sql("UPDATE attempt_cards SET card=json_set(card,'$.activity','inactive')")
                    self.before = self.state()
                elif cause == 'conflict':
                    self.sql('UPDATE scheduler_state SET conflict_id=?,conflict_at=?,next_check_at=?',
                             'pending', at(12).isoformat(), at(12, 15).isoformat())
                elif cause == 'hold_until':
                    self.sql('UPDATE recipients SET hold_until=?', at(13).isoformat())
                elif cause == 'attempt_limit':
                    self.sql('UPDATE attempt_cards SET spent=2')
                elif cause in ('window', 'run_end'):
                    self.f.now = at(19 if cause == 'window' else 13)
                elif cause in ('protection', 'priority'):
                    self.f.group('P', [2], 'C2', slot=at(18, 30))
                    self.f.now = at(18, 28 if cause == 'protection' else 30)
                self.denied(review=cause in ('attempt_limit', 'run_end'))
                if cause in ('attempt_limit', 'run_end', 'conflict'):
                    row = self.decision('recheck_pending' if cause == 'conflict' else cause)
                    if cause == 'conflict':
                        self.assertEqual(datetime.fromisoformat(row['next_check_at']), at(12, 15))
                if cause in ('dids', 'skills', 'blocked', 'window', 'run_end', 'attempt_limit'):
                    self.f.used(self.j, 0)
                    self.assertIsNone(self.f.claim(self.j)[0])

    def test_each_capacity(self):
        for kind in resources.KINDS:
            with self.subTest(kind=kind):
                self.fresh()
                key = self.f.resources(self.j)[kind]['resource_key']
                self.sql('UPDATE resource_limits SET capacity=NULL WHERE resource_key=?', key)
                self.denied()
                self.assertEqual(self.decision()['limiter'], key)
                self.f.used(self.j, 0)

    def test_enterprise(self):
        for required, value in ((True, None), (True, ''), (True, '  '), (True, 'Поле'), (False, None)):
            with self.subTest(required=required, value=value):
                self.fresh(agro=required)
                self.sql('UPDATE campaign_contacts SET enterprise=?', value)
                if required and not (value or '').strip():
                    self.denied()
                else:
                    self.accepted()

    def test_promise_slot(self):
        for instant in (at(18, 29, 59), at(18, 30), at(18, 34, 59), at(18, 35), at(18, 36)):
            with self.subTest(instant=instant):
                self.fresh(slot=True)
                self.f.now = instant
                if at(18, 30) <= instant < at(18, 35):
                    self.accepted()
                    self.assertEqual(self.state()['attempts'][0]['dispatch_deadline'], at(18, 35).isoformat())
                elif instant < at(18, 30):
                    self.denied()
                else:
                    self.denied(review=True)
                    self.assertEqual(self.decision()['decision'], 'manager_review')
                    self.assertEqual(self.sql('SELECT job_id FROM active_plans'), [])
                    card, = self.state()['cards']
                    self.assertTrue(card['urgent'])
                    self.assertEqual(card['time_agreement'], self.before['cards'][0]['time_agreement'])
                    self.f.used(self.j, 0)

    def test_retry_boundary(self):
        for status, minutes in (('busy', 5), ('no_answer', 9)):
            for early in (True, False):
                with self.subTest(status=status, early=early):
                    self.fresh()
                    f = self.f
                    original = self.accepted()['attempt_id']
                    f.line(self.j, 'dial_started')
                    f.line(self.j, status)
                    retry, = [j for j in self.state()['jobs'] if j['basis'] == 'retry']
                    f.jobs[retry['job_id']] = f.jobs[self.j]
                    self.j = retry['job_id']
                    f.now += timedelta(minutes=minutes)
                    self.reserve()
                    self.assertEqual(self.before['cards'][0]['action'], 'retry')
                    # Иное основание заканчивается раньше собственного интервала.
                    self.sql('UPDATE recipients SET hold_until=?', at(12, 3).isoformat())
                    self.line = Line(self)
                    if early:
                        f.now -= timedelta(seconds=1)
                        self.denied()
                    else:
                        r = self.send()
                        self.assertNotEqual(r['attempt_id'], original)
                        self.assertEqual(self.line.log, [('dial', PHONE, DID, r['attempt_id'])])
                        observed, = self.line.observed
                        self.assertEqual(observed['run']['spent'], 1)
                        self.assertEqual(observed['cards'][0]['line'], 'queued')
                        self.assertIsNone(observed['cards'][0]['action'])
                        self.assertEqual(observed['attempts'][-1]['previous_action'], 'retry')

    def test_ban_in_adapter_queue(self):
        for fault in (False, True):
            with self.subTest(fault=fault):
                self.fresh(source=('A', PHONE))
                ready, proceed = Event(), Event()
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(self.line.queued, ready, proceed, self.cmd)
                    try:
                        self.assertTrue(ready.wait(5))
                        if fault:
                            self.sql("""CREATE TRIGGER broken BEFORE INSERT ON refusal_events
                                WHEN NEW.kind='ban_applied' BEGIN SELECT RAISE(ABORT,'qa journal'); END""")
                            try:
                                self.assertNotEqual(self.ban()['outcome'], 'applied')
                            except sqlite3.IntegrityError as exc:
                                self.assertIn('qa journal', str(exc))
                            self.sql('DROP TRIGGER broken')
                        else:
                            self.assertEqual(self.ban()['outcome'], 'applied')
                    finally:
                        proceed.set()
                    r = future.result()
                self.assertNotEqual(r['outcome'], 'applied')
                self.assertTrue(r['reason'])
                receipt = self.ban()
                self.assertEqual(receipt, self.ban())
                self.import_company()
                self.assertEqual(self.sql("SELECT count(*) FROM refusal_events WHERE kind='ban_applied'"), [(1,)])
                self.assertNotEqual(self.send(self.f.command(self.j, 'dispatch', **self.cmd['payload']))['outcome'], 'applied')
                self.assertEqual(self.line.log, [])
                self.assertEqual(self.state()['run']['spent'], 0)
                self.assertEqual(self.f.job(self.j)['state'], 'cancelled')
                self.f.used(self.j, 0)

    def test_ban_after_send(self):
        self.fresh(source=('A', PHONE))
        r = self.accepted()
        receipt = self.ban()
        self.assertTrue(receipt['stop_required'])
        self.assertTrue(receipt['reconciliation_required'])
        self.assertEqual(self.line.log[1:], [('stop', 'line-' + self.j), ('reconcile', r['attempt_id'])])
        self.assertEqual(self.ban(), receipt)
        self.send()
        self.assertEqual(len([v for v in self.line.log if v[0] == 'dial']), 1)
        self.f.line(self.j, 'dial_started')
        self.assertEqual(self.state()['run']['spent'], 1)

    def test_ban_scope(self):
        for owner, phone in (('A', PHONE), ('B', PHONE), ('A', '+442079460002')):
            with self.subTest(owner=owner, phone=phone):
                self.fresh(source=(owner, phone))
                if owner == 'A' and phone == PHONE:
                    self.event.update(reason='non_target', quote='Не наш профиль')
                self.assertEqual(self.ban()['outcome'], 'applied')
                self.accepted()

    def test_ban_over_pause(self):
        self.fresh(source=('A', PHONE))
        self.f.ok(self.j, 'pause')
        self.assertIn(self.j, self.ban()['cancelled_job_ids'])
        # N-13. Чужой запрет меняет следующее действие, но не переносит отказ.
        expected = deepcopy(self.before['cards'])
        expected[0]['action'] = 'manager_review'
        expected[0].pop('callback_at', None)
        self.assertEqual(self.state()['cards'], expected)
        self.f.ok(self.j, 'resume')
        self.assertEqual(self.f.job(self.j)['state'], 'cancelled')
        self.denied(review=True)
        self.assertEqual(self.state()['cards'], expected)
        self.f.deny(self.j)

    def test_manager_isolation(self):
        self.fresh(capacity=2)
        f = self.f
        peer, = f.group('independent', [2], 'C2', manager='M2')
        same, = f.group('same', [1], 'C3', manager='M2')
        f.deny(same)
        f.ok(peer)
        f.ok(peer, 'pause', level='manager')
        self.assertIsNone(f.claim(peer)[0])
        self.accepted()

    def test_did_restored_requires_new_admission(self):
        self.fresh()
        old = self.cmd
        self.live['dids'] = [OTHER]
        self.denied()
        self.f.used(self.j, 0)
        self.live['dids'].append(DID)
        self.denied(self.send(old))
        self.reserve()
        self.assertGreater(self.tokens['admission_version'], old['payload']['admission_version'])
        self.accepted()

    def test_pause_resume_and_old_permit(self):
        for level in ('run', 'campaign', 'manager'):
            with self.subTest(level=level):
                self.fresh()
                f, j = self.f, self.j
                old = self.cmd
                f.ok(j, 'pause', level=level)
                self.denied()
                f.used(j, 0)
                self.assertEqual(f.job(j)['state'], 'waiting')
                other = 'manager' if level == 'campaign' else 'campaign'
                f.ok(j, 'pause', level=other)
                f.ok(j, 'resume', level=level)
                f.deny(j)
                f.ok(j, 'resume', level=other)
                self.reserve()
                self.assertGreater(self.tokens['claim_version'], old['payload']['claim_version'])
                self.denied(self.send(f.command(j, 'dispatch', **old['payload'])))
                self.accepted()
                f.line(j, 'dial_started')
                f.line(j, 'answered')
                f.ok(j, 'pause', level=level)
                self.assertEqual(f.job(j)['state'], 'connected')
                self.assertEqual(len(self.line.log), 1)
                f.used(j, 1)

    def test_publication(self):
        for mv, cv, sent in ((3, None, False), (None, 7, False), (3, 7, False), (3, 7, True)):
            with self.subTest(manager=mv, campaign=cv, sent=sent):
                self.fresh(versions=True)
                if sent:
                    self.accepted()
                    self.f.line(self.j, 'dial_started')
                    self.f.line(self.j, 'answered')
                self.publish(mv, cv)
                if sent:
                    current = self.p.current('A', 'C1')
                    self.assertEqual((current['manager_version'], current['config_version']), (4, 8))
                    sid = self.state()['reservations'][0]['snapshot']['snapshot_id']
                    self.assertEqual(self.p.snapshot('A', sid), self.config)
                    self.assertEqual(self.f.job(self.j)['state'], 'connected')
                    self.assertEqual(len(self.line.log), 1)
                else:
                    self.denied()
                    self.f.used(self.j, 0)

    def event_result(self, status):
        f = self.f
        event = dict(scope=self.scope, status=status, attempt_id=f.job(self.j)['attempt_id'],
                     event_id=f'late-{next(f.ids)}', line_id='line-' + self.j,
                     source='adapter', profile_id='pbx', occurred_at=f.now.isoformat())
        with closing(f.store(f.path, f.clock)) as db:
            return db.on_call_event(self.actor, event)['outcome']

    def test_unknown_restart(self):
        for mode in ('before_wire', 'lost', 'unknown'):
            with self.subTest(mode=mode):
                self.fresh()
                self.line.result = mode
                r = self.send(restart=True)
                aid = r['attempt_id']
                self.assertTrue(aid)
                self.assertEqual(self.line.observed[0]['attempts'][0]['attempt_id'], aid)
                self.send()
                self.send(self.f.command(self.j, 'dispatch', **self.cmd['payload']))
                self.assertIn(('reconcile', aid), self.line.log)
                expected = [] if mode == 'before_wire' else [('dial', PHONE, DID, aid)]
                self.assertEqual([x for x in self.line.log if x[0] == 'dial'], expected)
                self.assertEqual(len(self.line.observed), 1)
                self.f.used(self.j, 1)
                self.assertEqual(self.f.claim(self.j), (self.cid, self.tokens['claim_version']))
                self.assertEqual(self.state()['run']['spent'], 0)
                if mode == 'unknown':
                    self.f.now += timedelta(seconds=10)
                    self.f.line(self.j, 'dial_started')
                    self.assertEqual(self.event_result('dial_started'), 'duplicate')
                    self.f.line(self.j, 'busy')
                    self.assertEqual(self.event_result('ringing'), 'late')
                    state = self.state()
                    self.assertEqual(state['run']['spent'], 1)
                    self.assertEqual(state['attempts'][0]['status'], 'busy')
                    self.assertEqual([j['basis'] for j in state['jobs']].count('retry'), 1)

    def test_cancel_proof_and_reuse(self):
        self.fresh()
        f, j = self.f, self.j
        self.line.result = 'unknown'
        aid = self.send()['attempt_id']
        old = dict(claim_version=self.tokens['claim_version'], reservation_id=self.tokens['reservation_id'])
        denied = f.execute(j, f.command(j, 'cancel_before_start', proven=False, **old))
        self.assertNotEqual(denied['outcome'], 'applied')
        f.used(j, 1)
        f.ok(j, 'cancel_before_start', proven=True, **old)
        self.assertEqual(self.state()['cards'], self.before['cards'])
        self.assertEqual(self.state()['calls'], [])
        self.assertEqual(self.state()['run']['spent'], 0)
        f.used(j, 0)
        self.reserve()
        self.assertGreater(self.tokens['claim_version'], old['claim_version'])
        self.assertNotEqual(f.execute(j, f.command(j, 'release', **old))['outcome'], 'applied')
        self.assertEqual(f.claim(j), (self.cid, self.tokens['claim_version']))
        self.line = Line(self)
        self.line.line_id = 'new-generation'
        self.assertEqual(self.accepted()['attempt_id'], aid)

    def test_late_start(self):
        self.fresh(slot=True)
        self.accepted()
        self.f.now = at(18, 35)
        self.f.line(self.j, 'dial_started')
        self.assertEqual(self.event_result('dial_started'), 'duplicate')
        state = self.state()
        self.assertEqual(state['run']['spent'], 1)
        card, = state['cards']
        self.assertEqual((card['action'], card['violation'], card['stop_requested']),
                         ('manager_review', 'late_start', True))
        self.assertEqual(self.line.log.count(('stop', 'line-' + self.j)), 1)
