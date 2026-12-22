"""M-23 (предложение), R-008, N-04. Локальный словарь примеров этапа 2."""
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier


class Fixture(unittest.TestCase):
    denied_receipt = dict(outcome='forbidden', reason='forbidden', event_id=None, version=None)

    def setUp(self):
        from agrobot.registry import PhoneRegistry
        self.registry = PhoneRegistry
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'test.db')
        self.now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        self.a, self.b, self.other = actors = [dict(owner_id=o, campaign_id=c)
                                             for o, c in [('A', 'C1'), ('A', 'C2'), ('B', 'C1')]]
        with closing(PhoneRegistry(self.path)) as reg:
            self.x, self.y, self.z = [reg.attach(**actor, raw_phone='+44 20 7946 0123')[1]
                                      for actor in actors]

    def clock(self):
        return self.now

    def store(self):
        from agrobot.commands import CommandStore
        return CommandStore(self.path, self.clock)

    def cmd(self, key='one', version=0, kind='note', actor=None, cid=None, **data):
        scope = dict(actor or self.a, contact_id=self.x if cid is None else cid)
        return dict(command_id=key, scope=scope, kind=kind, expected_version=version,
                    cause_id='source-' + key, occurred_at=(self.now - timedelta(seconds=2)).isoformat(),
                    payload=dict(source='qa', manager_id='m1', manager_version=2, config_version=3,
                                 run_id='run1', job_id='job-' + key, plan_version=4,
                                 reservation_id='res-' + key, reservation_version=5,
                                 attempt_id='attempt-' + key, **data))

    def race(self, fn):
        gate = Barrier(2, timeout=5)
        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(lambda i: fn(i, gate), (0, 1)))

    def forbidden(self, result):
        self.assertEqual(result['outcome'], 'forbidden')
        self.assertLessEqual(set(result), {'command_id', 'outcome', 'reason', 'version', 'event_id'})
        self.assertIsNone(result.get('event_id'))
        self.assertIsNone(result.get('version'))
        self.assertNotIn('private', str(result))

    def utc(self, value):
        dt = datetime.fromisoformat(value)
        self.assertEqual(dt.utcoffset(), timedelta(0))
        return dt


class CommandTests(Fixture):
    def test_journal_and_recovery(self):
        first = self.cmd(call_id='call1', tool_call_id='tool1', idempotency_key='key1', text='private')
        scope = first['scope'].copy()
        with closing(self.store()) as s:
            r = s.execute(self.a, first)
            self.assertEqual((r['command_id'], r['outcome'], r['version']), ('one', 'applied', 1))
            self.assertIn('reason', r)
            self.assertTrue(r['event_id'])
            self.assertNotIn(r['event_id'], ('tool1', 'key1'))
            second = self.cmd('two', 1, missing={'call_id': 'not_connected'})
            second['cause_id'] = r['event_id']
            r2 = s.execute(self.a, second)
            self.assertEqual((r2['outcome'], r2['version']), ('applied', 2))
            self.assertNotEqual(r2['event_id'], r['event_id'])
        original = self.now
        self.now += timedelta(days=1)
        with closing(self.store()) as s:
            self.assertEqual(s.receipt(self.a, 'one'), r)
            self.assertEqual(s.execute(self.a, first), r)
            e, f = s.events(self.a, scope)
            self.assertEqual([e['event_id'], f['event_id']], [r['event_id'], r2['event_id']])
            self.assertEqual([e['version'], f['version']], [1, 2])
            self.assertEqual((e['cause_id'], f['cause_id']), ('source-one', r['event_id']))
            self.assertEqual((e['scope'], e['payload'], e['outcome']), (scope, first['payload'], 'applied'))
            self.assertEqual(f['payload']['missing'], {'call_id': 'not_connected'})
            self.assertEqual(self.utc(e['occurred_at']), original - timedelta(seconds=2))
            for field in ('received_at', 'applied_at'):
                self.assertEqual(self.utc(e[field]), original)

    def test_changed_duplicate_and_stale_do_not_advance(self):
        with closing(self.store()) as s:
            r = s.execute(self.a, self.cmd(text='private'))
            for changed in (self.cmd(text='new'), dict(self.cmd(text='private'), cause_id='other')):
                self.assertEqual(s.execute(self.a, changed)['outcome'], 'conflict')
            stale = s.execute(self.a, self.cmd('late'))
            self.assertEqual((stale['outcome'], stale['version']), ('stale', 1))
            self.assertTrue(stale['diff'])
            self.assertEqual(s.receipt(self.a, 'one'), r)
            self.assertEqual(s.execute(self.a, self.cmd('valid', 1))['version'], 2)
            self.assertEqual([e['command_id'] for e in s.events(self.a, self.cmd()['scope'])
                              if e['outcome'] == 'applied'], ['one', 'valid'])

    def test_parent_substitution_and_replay_are_denied(self):
        with closing(self.store()) as s:
            cmd = self.cmd(text='private')
            r = s.execute(self.a, cmd)
            for stranger in (self.b, self.other):
                foreign = s.receipt(stranger, 'one')
                self.forbidden(foreign)
                self.assertEqual(foreign, self.denied_receipt)
                self.assertEqual(s.receipt(stranger, 'absent'), foreign)
                self.forbidden(s.execute(stranger, cmd))
                self.forbidden(s.events(stranger, cmd['scope']))
                forged = self.cmd('forged', actor=stranger)
                self.forbidden(s.events(stranger, forged['scope']))
                self.forbidden(s.execute(stranger, forged))
            self.assertEqual(s.receipt(self.a, 'one'), r)
            self.assertEqual(len(s.events(self.a, cmd['scope'])), 1)

    def test_same_command_id_in_independent_scopes(self):
        cases = []
        with closing(self.store()) as s:
            for actor, cid in ((self.a, self.x), (self.b, self.y), (self.other, self.z)):
                cmd = self.cmd(actor=actor, cid=cid, text=f'private-{cid}')
                self.assertEqual(s.receipt(actor, 'one'), self.denied_receipt)
                result = s.execute(actor, cmd)
                self.assertEqual((result['outcome'], result['version']), ('applied', 1))
                cases.append((actor, cmd, result))
        self.assertEqual(len({r['event_id'] for _, _, r in cases}), 3)
        with closing(self.store()) as s:
            for actor, cmd, result in cases:
                self.assertEqual(s.receipt(actor, 'one'), result)
                self.assertEqual(s.execute(actor, cmd), result)
                event, = s.events(actor, cmd['scope'])
                self.assertEqual(event['event_id'], result['event_id'])
                self.assertEqual(event['payload'], cmd['payload'])

    def test_versions_require_specific_absence_reasons(self):
        with closing(self.store()) as s:
            for field in ('manager_version', 'config_version', 'plan_version', 'reservation_version'):
                for reason in (None, ' ', 'not_provided'):
                    with self.subTest(field=field, reason=reason):
                        cmd = self.cmd()
                        del cmd['payload'][field]
                        if reason is not None:
                            cmd['payload']['missing'] = {field: reason}
                        with self.assertRaises(ValueError):
                            s.execute(self.a, cmd)
                        self.assertEqual(s.events(self.a, cmd['scope']), [])
                        self.assertEqual(s.receipt(self.a, 'one'), self.denied_receipt)
            missing = dict(reservation_id='before_reservation', reservation_version='before_reservation')
            cmd = self.cmd(missing=missing.copy())
            for field in missing:
                del cmd['payload'][field]
            result = s.execute(self.a, cmd)
            self.assertEqual((result['outcome'], result['version']), ('applied', 1))
            event, = s.events(self.a, cmd['scope'])
            self.assertEqual(event['payload']['missing'], missing)

    def test_parallel_replay(self):
        def run(i, gate):
            with closing(self.store()) as s:
                gate.wait()
                return s.execute(self.a, self.cmd())
        left, right = self.race(run)
        self.assertEqual(left, right)
        self.assertEqual(left['outcome'], 'applied')
        with closing(self.store()) as s:
            self.assertEqual([e['event_id'] for e in s.events(self.a, self.cmd()['scope'])], [left['event_id']])
