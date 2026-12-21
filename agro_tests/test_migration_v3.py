"""Этап 17. M-07/21/22/24, N-02/03. Только локальные данные v3.
JSON-поля входных строк представлены словарями. Старый снимок — строка
config_snapshots в history; событие — строка journal. У calls статус попытки.
"""
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from threading import Event

from agrobot.publication import PublicationStore
from agrobot.registry import PhoneRegistry
from agrobot.scheduler import tick
from agrobot.storage import connect
from test_drafts import PROFILE
from test_promises import policy, settings
from test_publication import campaign, changes
from test_queue_fairness import fixture, select
from test_time_settings import at


A = dict(owner_id='A', campaign_id='C1')
P = '+44' + '2079460001'
Q = '+44 20 7946 0002'


def source():
    m = dict(owner_id='A', manager_id='M1', version=3, profile=deepcopy(PROFILE))
    c = dict(A, manager_id='M1', version=7, blocks=campaign(0)['blocks'], field_mapping={})
    return dict(managers=[m], campaigns=[c], contacts=[], history=[], plans=[], calls=[])


def card(cid=41, phone=P, **fields):
    return dict(dict(A, contact_id=cid, phone=phone, version=6, enterprise='Агро',
                     timezone='UTC', non_target=False, banned=False, spent=0, claim_version=0), **fields)


def command(cid, version, kind='claim', **extra):
    payload = dict(source='qa', manager_id='M1', manager_version=3, config_version=7,
                   run_id='run', job_id='old-job', plan_version=2, reservation_id='old-res',
                   reservation_version=3, attempt_id='old-attempt', **extra)
    return dict(command_id=kind + str(cid), kind=kind, cause_id='qa', expected_version=version,
                occurred_at=at(13).isoformat(), scope=dict(A, contact_id=cid), payload=payload)


def event():
    t = at(11).isoformat()
    snap = dict(scope=dict(A, contact_id=41), claim_version=9, claimed_at=t,
                manager_id='M1', job_id='old-job', reservation_id='old-res',
                attempt_id='old-attempt', last_activity_at=at(11, 1).isoformat(),
                command_state='unknown', reconciliation='pending', banned=False,
                ended_at=at(9).isoformat(), human_ends={'C1': at(9).isoformat()})
    req = dict(command(41, 5), command_id='legacy', occurred_at=t)
    return dict(A, sequence=17, event_id='old-event', contact_id=41, command_id='legacy',
                request=req, receipt=dict(command_id='legacy', outcome='applied', version=6,
                                          event_id='old-event', reason=None),
                received_at=t, applied_at=t, claim_snapshot=snap)


def call(cid, status):
    return dict(A, contact_id=cid, call_id='old-call', attempt_id='old-attempt',
                job_id='old-job', manager_id='M1', status=status)


class MigrationTests(unittest.TestCase):
    def fresh(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'v3.db')
        with closing(connect(self.path)):
            pass

    def sql(self, stmt, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(stmt, args).fetchall()

    def state(self, *tables):
        if not tables:
            tables = [t for t, in self.sql("SELECT name FROM sqlite_master WHERE type='table'")]
        return {t: sorted(self.sql(f'SELECT * FROM "{t}"'), key=repr) for t in tables}

    def transfer(self, data, status='applied', closed=True):
        tables = ('attempt_jobs', 'attempts', 'attempt_calls', 'attempt_events',
                  'reservations', 'resource_places', 'publication_events')
        before = self.state(*tables)
        from agrobot.migration import migrate_v3
        result = migrate_v3(self.path, deepcopy(data), issuance_closed=closed)
        self.assertEqual(self.state(*tables), before)
        self.assertIn(result['status'], (status,) if isinstance(status, str) else status, result)
        for key in ('before', 'after', 'issues'):
            self.assertIsInstance(result[key], list)
        if result['status'] == 'review':
            self.assertTrue(result['issues'])
            for issue in result['issues']:
                for key in ('entity', 'id', 'field', 'reason'):
                    self.assertTrue(str(issue[key] or '').strip(), issue)
        if result['status'] == 'applied':
            self.assertEqual(result['issues'], [])
        return result

    def test_versions_snapshot_and_replay(self):
        self.fresh()
        data = source()
        old = dict(A, snapshot_id='snap-2', manager_id='M1', manager_version=2, config_version=5,
                   profile=dict(PROFILE, voice='old'), blocks=campaign(0)['blocks'],
                   kb_versions={'M1': 1, 'C1': 4})
        data['history'] = [dict(snapshot_id='snap-2', owner_id='A', body=old)]
        data['contacts'] = [card(spent=2, history='touch-17')]
        for n in range(2):
            r = self.transfer(data)
            for side in ('before', 'after'):
                for value in ('M1', 'C1', 'snap-2', 'touch-17', PROFILE['voice']):
                    self.assertIn(value, str(r[side]))
            with closing(PublicationStore(self.path)) as store:
                view = store.current('A', 'C1')
                self.assertEqual((view['manager_id'], view['manager_version'], view['config_version']),
                                 ('M1', 3, 7))
                self.assertEqual(view['profile'], PROFILE)
                self.assertEqual(view['blocks'], data['campaigns'][0]['blocks'])
                self.assertEqual(store.snapshot('A', 'snap-2'), old)
                with self.assertRaises(KeyError):
                    store.snapshot('B', 'snap-2')
            self.assertEqual(self.sql('SELECT spent, history FROM recipients'), [(2, 'touch-17')])
            self.assertEqual(self.sql('SELECT * FROM journal'), [])
            rows = self.state('published_managers', 'published_campaigns', 'config_snapshots',
                              'recipients', 'campaign_contacts', 'active_plans')
            if n:
                self.assertEqual(rows, saved)
                self.assertEqual(r['after'], first['after'])
            saved, first = rows, r

    def test_profile_consensus(self):
        for conflict in (False, True):
            for reverse in (False, True):
                with self.subTest(conflict=conflict, reverse=reverse):
                    self.fresh()
                    d = source()
                    m = d['managers'].pop()
                    d['managers'].append(dict(m, manager_id='M2'))
                    c = d['campaigns'][0]
                    d['campaigns'].append(dict(c, manager_id='M2', campaign_id='safe'))
                    c.update(legacy_profile=deepcopy(PROFILE), manager_version=3)
                    other = deepcopy(c)
                    other['campaign_id'] = 'C2'
                    if conflict:
                        other['legacy_profile']['voice'] = 'different'
                    d['campaigns'].append(other)
                    if reverse:
                        d['campaigns'].reverse()
                    for _ in range(2):
                        r = self.transfer(d, 'review' if conflict else 'applied')
                        self.assertEqual(self.sql("SELECT manager_id FROM published_campaigns WHERE campaign_id='safe'"), [('M2',)])
                        rows = self.sql("SELECT version,profile FROM published_managers WHERE manager_id='M1'")
                        if conflict:
                            self.assertEqual(rows, [])
                            for cid in ('C1', 'C2'):
                                self.assertIn(cid, str(r['issues']))
                        else:
                            self.assertEqual([(v, json.loads(p)) for v, p in rows], [(3, PROFILE)])
                            self.assertEqual(self.sql("SELECT campaign_id,version FROM published_campaigns WHERE manager_id='M1' ORDER BY 1"), [('C1', 7), ('C2', 7)])
                        d['campaigns'].reverse()

    def test_closed_only(self):
        for flag in (False, None, 1, 'true'):
            with self.subTest(flag=flag):
                self.fresh()
                before = self.state()
                self.transfer(source(), 'blocked', flag)
                self.assertEqual(self.state(), before)
                self.transfer(source())

    def test_writer_wins(self):
        self.fresh()
        started = Event()
        def migrate():
            started.set()
            return self.transfer(source(), 'review')
        with ThreadPoolExecutor(1) as pool, closing(connect(self.path)) as peer:
            peer.execute('BEGIN IMMEDIATE')
            peer.execute('INSERT INTO published_managers(owner_id,manager_id,version,profile) VALUES(?,?,?,?)',
                         ('A', 'M1', 4, json.dumps(dict(PROFILE, voice='winner'))))
            future = pool.submit(migrate)
            self.assertTrue(started.wait(5))
            peer.commit()
            future.result(timeout=10)
        self.assertEqual(self.sql("SELECT version,json_extract(profile,'$.voice') FROM published_managers"), [(4, 'winner')])

    def test_atomic_retry(self):
        self.fresh()
        self.sql("CREATE TRIGGER refused BEFORE INSERT ON published_campaigns BEGIN SELECT RAISE(ABORT,'write failure'); END")
        before = self.state()
        try:
            self.transfer(source(), 'blocked')
        except sqlite3.IntegrityError as exc:
            self.assertIn('write failure', str(exc))
        self.assertEqual(self.state(), before)
        self.sql('DROP TRIGGER refused')
        self.transfer(source())
        self.assertEqual(self.sql('SELECT version FROM published_campaigns'), [(7,)])

    def test_normalized_scope_and_deadline(self):
        for mode in ('local', 'global', 'both', 'time'):
            with self.subTest(mode=mode):
                self.fresh()
                d = source()
                for key in ('managers', 'campaigns'):
                    d[key].append(dict(d[key][0], owner_id='B'))
                d['campaigns'].append(dict(d['campaigns'][0], campaign_id='C2'))
                d['contacts'] = [card(non_target=mode in ('local', 'both'), banned=mode in ('global', 'both')),
                                 card(42, '+44 (20) 7946-0001', campaign_id='C2', enterprise='Вторая'),
                                 card(43, owner_id='B')]
                if mode == 'time':
                    for i, hour in enumerate((14, 13)):
                        d['contacts'][i]['hold_until'] = at(hour).isoformat()
                for _ in range(2):
                    self.transfer(d)
                    self.assertEqual(self.sql('SELECT owner_id,phone_e164 FROM recipients ORDER BY 1'), [('A', P), ('B', P)])
                    self.assertEqual(self.sql('SELECT contact_id,version,enterprise FROM campaign_contacts ORDER BY 1'),
                                     [(41, 6, 'Агро'), (42, 6, 'Вторая'), (43, 6, 'Агро')])
                    for now in (at(13, 59, 59), at(14), at(14, 0, 1)):
                        with closing(PhoneRegistry(self.path, lambda: now)) as reg:
                            for cid, actor in ((41, A), (42, dict(A, campaign_id='C2')), (43, dict(A, owner_id='B'))):
                                wait = mode == 'time' and now < at(14) and cid != 43
                                allowed = cid == 43 or (mode == 'time' and not wait) or (mode == 'local' and cid == 42)
                                self.assertEqual(reg.admission(actor, cid), dict(allowed=allowed,
                                    reason=None if allowed else 'blocked', check_at=at(14).isoformat() if wait else None))
                    d['contacts'].reverse()

    def test_unknown_holder_history_and_fence(self):
        self.fresh()
        d = source()
        d['contacts'] = [card(holder=41, claim_version=9, spent=2, last_ended_at=at(9).isoformat()), card(42, Q)]
        d['history'] = [event()]
        d['calls'] = [call(41, 'unknown')]
        for _ in range(2):
            self.transfer(d, 'review')
            with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
                self.assertEqual(reg.history(A, 41), [event()['claim_snapshot']])
                self.assertEqual(reg.history(A, 42), [])
                self.assertFalse(reg.admission(A, 41)['allowed'])
                self.assertTrue(reg.admission(A, 42)['allowed'])
        with closing(PhoneRegistry(self.path, lambda: at(13))) as reg:
            stale = reg.release(A, command(41, 6, 'release', claim_version=8))
            self.assertNotEqual(stale['outcome'], 'applied')
            self.assertNotEqual(reg.claim(A, command(41, 6))['outcome'], 'applied')
            self.assertEqual(reg.claim(A, command(42, 6))['outcome'], 'applied')
            self.assertEqual(reg.history(A, 41), [event()['claim_snapshot']])
        self.assertEqual(self.sql('SELECT holder,claim_version,spent,last_ended_at FROM recipients WHERE holder=41'), [(41, 9, 2, at(9).isoformat())])

    def test_review_is_durable_and_scoped(self):
        for problem in ('missing', 'plans', 'active', 'unknown', 'collision', 'holders'):
            with self.subTest(problem=problem):
                self.fresh()
                d = source()
                d['contacts'] = [card(), card(42, Q)]
                if problem == 'missing':
                    d['campaigns'].append(dict(d['campaigns'][0], campaign_id='C2', manager_id='absent'))
                    d['contacts'][0]['campaign_id'] = 'C2'
                elif problem == 'plans':
                    d['plans'] = [dict(contact_id=41, run_id='run', job_id=j, plan_version=2, spent=1) for j in ('p1', 'p2')]
                elif problem == 'collision':
                    d['contacts'].append(card(phone='+44 20 7946 0003'))
                elif problem == 'holders':
                    d['campaigns'].append(dict(d['campaigns'][0], campaign_id='C2'))
                    d['contacts'][0].update(holder=41, claim_version=3)
                    d['contacts'].append(card(43, campaign_id='C2', holder=43, claim_version=3))
                else:
                    d['calls'] = [call(41, problem)]
                for _ in range(2):
                    r = self.transfer(d, 'review')
                    self.assertEqual(self.sql('SELECT * FROM active_plans'), [])
                    self.assertEqual(self.sql('SELECT * FROM journal'), [])
                    self.assertEqual(self.sql('SELECT contact_id FROM campaign_contacts WHERE contact_id=42'), [(42,)])
                    if problem == 'missing':
                        self.assertIn('C2', str(r['issues']))
                        self.assertEqual(self.sql("SELECT * FROM published_campaigns WHERE campaign_id='C2'"), [])
                    d['contacts'].reverse()
                    d['plans'].reverse()
                with closing(PhoneRegistry(self.path, lambda: at(13) + timedelta(days=30))) as reg:
                    if problem not in ('missing', 'collision'):
                        self.assertNotEqual(reg.claim(A, command(41, 6))['outcome'], 'applied')
                    self.assertEqual(reg.claim(A, command(42, 6))['outcome'], 'applied')

    def test_reassignment(self):
        for status in (None, 'unknown', 'active'):
            with self.subTest(status=status):
                self.fresh()
                d = source()
                d['managers'].append(dict(d['managers'][0], manager_id='M2'))
                d['contacts'] = [card()]
                if status:
                    d['calls'] = [call(41, status)]
                self.transfer(d, 'review' if status else 'applied')
                live = dict(dids=PROFILE['dids'], skills=PROFILE['skills'], attempts={}, jobs={}, blocked=False)
                with closing(PublicationStore(self.path)) as store:
                    p = store.preview('A', changes(c=campaign(7, 'M2')), live)
                    if p['token']:
                        result = store.publish('A', 'move', p['token'], live)
                        self.assertEqual(result['status'], 'config_rejected' if status else 'config_published')
                    else:
                        self.assertTrue(status and p['errors'])
                    view = store.current('A', 'C1')
                    self.assertEqual((view['manager_id'], view['config_version']), ('M1', 7) if status else ('M2', 8))

    def test_running_then_paused_queue(self):
        for status in (None, 'unknown', 'active'):
            with self.subTest(status=status):
                f = fixture(self)
                self.path = f.path
                j, other = f.group('run', [1, 2])
                cid = f.jobs[j][2]
                self.assertEqual(select(f)['job_id'], j)
                d = source()
                if status:
                    d['calls'] = [call(cid, status)]
                before = self.state()
                self.transfer(d, 'blocked')
                self.assertEqual(self.state(), before)
                f.ok(j, 'pause')
                for _ in range(2):
                    self.transfer(d, 'review' if status else 'applied')
                    self.assertEqual(f.snap(j)['run']['state'], 'paused')
                f.now = at(15)
                f.ok(j, 'resume')
                self.assertEqual(select(f)['job_id'], other if status else j)
                with closing(connect(self.path)) as db:
                    decision = tick(db, f.jobs[j][1], j, policy(), settings(), {}, f.now)
                if status:
                    self.assertNotEqual(decision['decision'], 'ready')
                    self.assertTrue(decision['reason'])
                    f.deny(j)
                    f.ok(other)
                else:
                    self.assertEqual(decision['decision'], 'ready')
                    f.ok(j)

    def test_last_gate_after_recovery(self):
        for kind in ('admit', 'dispatch'):
            for hold in (False, True):
                with self.subTest(kind=kind, hold=hold):
                    f = fixture(self)
                    self.path = f.path
                    j, = f.group('run', [1])
                    f.ok(j)
                    args = {}
                    if kind == 'dispatch':
                        f.ok(j, 'admit')
                        args = dict(line_id='line', result='accepted')
                    # Снимок остановленной БД с незавершённым резервом, не команда pause
                    # (штатная pause возвращает задание и маскирует проверяемый запрет).
                    self.sql("UPDATE attempt_runs SET state='paused'")
                    d = source()
                    if hold:
                        d['calls'] = [call(f.jobs[j][2], 'unknown')]
                    self.transfer(d, 'review' if hold else 'applied')
                    f.ok(j, 'resume')
                    if hold:
                        before = self.state('attempts', 'attempt_calls', 'attempt_jobs', 'recipients')
                        result = f.execute(j, f.command(j, kind, **args))
                        self.assertNotEqual(result['outcome'], 'applied')
                        self.assertEqual(self.state(*before), before)
                    else:
                        f.ok(j, kind, **args)

    def test_stricter_target(self):
        self.fresh()
        d = source()
        d['contacts'] = [card(spent=1, claim_version=2, history='first', hold_until=at(13).isoformat())]
        self.transfer(d)
        self.sql("UPDATE recipients SET banned=1,hold_until=?,spent=4,claim_version=10,history='first;new'", (at(15).isoformat(),))
        self.sql('UPDATE campaign_contacts SET version=11,non_target=1')
        before = self.state('recipients', 'campaign_contacts', 'journal')
        for _ in range(2):
            self.transfer(d, ('review', 'applied'))
            self.assertEqual(self.state(*before), before)
            with closing(PhoneRegistry(self.path, lambda: at(16))) as reg:
                self.assertFalse(reg.admission(A, 41)['allowed'])
