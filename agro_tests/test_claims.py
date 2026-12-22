"""N-03/N-04: общий захват, собственная история, защита от старого освобождения."""
import sqlite3
from contextlib import closing
from datetime import timedelta

from test_commands import Fixture


class ClaimTests(Fixture):
    def test_ban_release_journal_abort(self):
        self.check_failed_ban('ABORT')

    def test_ban_release_journal_rollback(self):
        self.check_failed_ban('ROLLBACK')

    def check_failed_ban(self, mode):
        # Нет запуска: запрет нельзя защитить ссылкой на существующий run.
        ban = self.cmd('ban', 1, 'release', claim_version=1, banned=True)
        with closing(self.registry(self.path, self.clock)) as reg:
            q = reg.attach(**self.a, raw_phone='+44 20 7946 0124')[1]
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(f'''CREATE TRIGGER fail_release BEFORE INSERT ON journal
                           WHEN NEW.command_id='ban' BEGIN SELECT RAISE({mode}, 'qa ban'); END''')
            with closing(self.registry(self.path, self.clock)) as reg:
                try:
                    result = reg.release(self.a, ban)
                except sqlite3.IntegrityError as exc:
                    self.assertIn('qa ban', str(exc))
                else:
                    self.assertNotEqual(result['outcome'], 'applied')
            db.execute('DROP TRIGGER fail_release')
            self.assertEqual(db.execute('SELECT command_id FROM journal').fetchall(), [('one',)])
            self.assertEqual(db.execute('SELECT holder,banned FROM recipients WHERE holder IS NOT NULL').fetchall(),
                             [(self.x, 0)])

        def gates(reg):
            return [reg.admission(actor, cid)['allowed'] for actor, cid in
                    ((self.a, self.x), (self.b, self.y), (self.other, self.z), (self.a, q))]

        with closing(self.registry(self.path, self.clock)) as reg:
            ordinary = self.cmd('ordinary', 1, 'release', claim_version=1, banned=False)
            result = reg.release(self.a, ordinary)
            self.assertEqual(gates(reg), [False, False, True, True], result)
            self.assertNotEqual(result['outcome'], 'applied')
            for changed in (dict(ban, cause_id='changed'), dict(ban, command_id='replacement')):
                self.assertNotEqual(reg.release(self.a, changed)['outcome'], 'applied')
            self.assertEqual(len(reg.history(self.a, self.x)), 1)
            self.assertEqual(reg.history(self.b, self.y), [])

        with closing(self.registry(self.path, self.clock)) as reg:
            first = reg.release(self.a, ban)
            self.assertEqual((first['outcome'], first['version']), ('applied', 2))
            self.assertEqual(reg.release(self.a, ban), first)
            self.assertEqual(gates(reg), [False, False, True, True])
            _, last = reg.history(self.a, self.x)
            self.assertIs(last['banned'], True)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT event_id FROM journal WHERE command_id='ban'").fetchall(),
                             [(first['event_id'],)])
            self.assertEqual(db.execute('SELECT recipient_id FROM release_holds').fetchall(), [])

    def test_rejected_bans_leave_no_hold(self):
        with closing(self.registry(self.path, self.clock)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
            ban = self.cmd('ban', 1, 'release', claim_version=1, banned=True)
            self.forbidden(reg.release(self.other, ban))
            wrong_holder = self.cmd('wrong', 0, 'release', self.b, self.y, claim_version=1, banned=True)
            self.assertEqual(reg.release(self.b, wrong_holder)['outcome'], 'stale')
            stale = self.cmd('old', 1, 'release', claim_version=2, banned=True)
            self.assertEqual(reg.release(self.a, stale)['outcome'], 'stale')
            self.assertEqual(reg.release(self.a, dict(ban, expected_version=0))['outcome'], 'stale')
            for bad in (dict(human='yes'), dict(ended_at=self.now.isoformat())):
                with self.assertRaises(ValueError):
                    reg.release(self.a, self.cmd('bad', 1, 'release', claim_version=1, banned=True, **bad))
            end = self.cmd('end', 1, 'release', claim_version=1)
            self.assertEqual(reg.release(self.a, end)['outcome'], 'applied')
            self.assertIs(reg.admission(self.a, self.x)['allowed'], True)
            self.assertIs(reg.admission(self.b, self.y)['allowed'], True)

    def test_competing_campaigns_and_independent_owner(self):
        def run(i, gate):
            actor, cid = [(self.a, self.x), (self.b, self.y)][i]
            with closing(self.registry(self.path)) as reg:
                gate.wait()
                return reg.claim(actor, self.cmd(str(i), 0, 'claim', actor, cid))
        results = self.race(run)
        wins = [i for i, r in enumerate(results) if r['outcome'] == 'applied']
        self.assertEqual(len(wins), 1, results)
        winner = wins[0]
        self.assertEqual(results[winner]['version'], 1)
        self.assertIn(results[1-winner]['outcome'], ('busy', 'stale', 'blocked'))
        self.assertNotIn('job-' + str(winner), str(results[1-winner]))
        with closing(self.registry(self.path)) as reg:
            for i, (actor, cid) in enumerate([(self.a, self.x), (self.b, self.y)]):
                self.assertEqual(len(reg.history(actor, cid)), int(i == winner))
            self.assertIs(reg.admission(self.other, self.z)['allowed'], True)
            r = reg.claim(self.other, self.cmd('third', 0, 'claim', self.other, self.z))
            self.assertEqual((r['outcome'], r['version']), ('applied', 1))

    def test_admission_not_materials(self):
        with closing(self.registry(self.path)) as reg:
            cmd = self.cmd(kind='claim', audio='private.wav', text='private', price=71829)
            self.assertEqual(reg.claim(self.a, cmd)['outcome'], 'applied')
            decision = reg.admission(self.b, self.y)
            self.assertEqual(set(decision), {'allowed', 'reason', 'check_at'})
            self.assertIs(decision['allowed'], False)
            self.assertIn(decision['reason'], ('busy', 'claimed', 'occupied'))
            if decision['check_at'] is not None:
                self.utc(decision['check_at'])
            for actor in (self.b, self.other):
                self.forbidden(reg.history(actor, self.x))
                self.forbidden(reg.admission(actor, self.x))
                self.forbidden(reg.claim(actor, self.cmd('fake', 0, 'claim', actor, self.x)))
                self.forbidden(reg.release(actor, self.cmd('fake-end', 1, 'release', actor, self.x, claim_version=1)))
            self.assertEqual(reg.history(self.b, self.y), [])
            self.assertEqual(reg.admission(self.b, self.y), decision)

    def test_release_retry_and_old_fence_after_restart(self):
        first = self.cmd(kind='claim', command_state='sent', reconciliation='pending')
        with closing(self.registry(self.path)) as reg:
            r = reg.claim(self.a, first)
            self.assertEqual((r['outcome'], r['version']), ('applied', 1))
            self.assertEqual(reg.claim(self.a, first), r)
            self.assertEqual(reg.claim(self.a, dict(first, cause_id='changed'))['outcome'], 'conflict')
            self.now += timedelta(minutes=5)
            end = self.cmd('end', 1, 'release', claim_version=1, ended_at=self.now.isoformat(),
                           human=True, banned=False, reconciliation='confirmed', command_state='done')
            end['occurred_at'] = self.now.isoformat()
            released = reg.release(self.a, end)
            self.assertEqual(released['outcome'], 'applied')
        self.now += timedelta(days=10)
        with closing(self.registry(self.path)) as reg:
            claim, finish = reg.history(self.a, self.x)
            self.assertEqual((claim['scope'], claim['claim_version']), (first['scope'], 1))
            self.assertEqual(self.utc(claim['claimed_at']), self.utc(first['occurred_at']))
            for field in ('manager_id', 'job_id', 'reservation_id', 'attempt_id', 'command_state', 'reconciliation'):
                self.assertEqual(claim[field], first['payload'][field])
            self.assertEqual((finish['command_state'], finish['reconciliation'], finish['banned']),
                             ('done', 'confirmed', False))
            for field in ('ended_at', 'last_activity_at'):
                self.assertEqual(self.utc(finish[field]), self.utc(end['occurred_at']))
            self.assertEqual(self.utc(finish['human_ends']['C1']), self.utc(end['occurred_at']))
            self.assertEqual(reg.history(self.b, self.y), [])
            new = reg.claim(self.a, self.cmd('new', released['version'], 'claim'))
            self.assertEqual(new['outcome'], 'applied')
            history = reg.history(self.a, self.x)
            self.assertGreater(history[-1]['claim_version'], 1)
            self.assertEqual(history[-1]['job_id'], 'job-new')
            self.assertEqual(reg.release(self.a, end), released)
            old = self.cmd('obsolete', new['version'], 'release', claim_version=1)
            self.assertEqual(reg.release(self.a, old)['outcome'], 'stale')
            self.assertEqual(reg.history(self.a, self.x), history)
            self.assertIs(reg.admission(self.b, self.y)['allowed'], False)
        with closing(self.store()) as s:
            self.assertEqual(s.receipt(self.a, 'one'), r)
            self.assertEqual(s.receipt(self.a, 'end'), released)
            self.assertEqual([e['event_id'] for e in s.events(self.a, first['scope'])
                              if e['outcome'] == 'applied'], [r['event_id'], released['event_id'], new['event_id']])

    def test_cancel_does_not_clear_ban_or_invent_conversation(self):
        with closing(self.registry(self.path)) as reg:
            self.assertEqual(reg.claim(self.a, self.cmd(kind='claim'))['outcome'], 'applied')
            cancel = self.cmd('cancel', 1, 'release', claim_version=1, banned=True,
                              human=False, command_state='cancelled')
            r = reg.release(self.a, cancel)
            self.assertEqual(r['outcome'], 'applied')
            self.assertEqual(reg.release(self.a, cancel), r)
        with closing(self.registry(self.path)) as reg:
            _, last = reg.history(self.a, self.x)
            self.assertEqual(last['command_state'], 'cancelled')
            self.assertIs(last['banned'], True)
            self.assertEqual(last['human_ends'], {})
            self.assertIs(reg.admission(self.b, self.y)['allowed'], False)
            self.assertIs(reg.admission(self.other, self.z)['allowed'], True)
            retry = self.cmd('retry', 0, 'claim', self.b, self.y)
            self.assertEqual(reg.claim(self.b, retry)['outcome'], 'blocked')
            self.assertEqual(reg.history(self.b, self.y), [])

    def test_release_before_claim_keeps_holder(self):
        claim = self.cmd(kind='claim')
        with closing(self.registry(self.path)) as reg:
            self.assertEqual(reg.claim(self.a, claim)['outcome'], 'applied')
            history = reg.history(self.a, self.x)
            end = self.cmd('end', 1, 'release', claim_version=1)
            early = self.utc(claim['occurred_at']) - timedelta(microseconds=1)
            with self.assertRaises(ValueError):
                reg.release(self.a, dict(end, occurred_at=early.isoformat()))
        with closing(self.registry(self.path)) as reg:
            self.assertEqual(reg.history(self.a, self.x), history)
            self.assertIs(reg.admission(self.b, self.y)['allowed'], False)
            self.assertEqual(reg.release(self.a, end)['outcome'], 'applied')
            self.assertIs(reg.admission(self.b, self.y)['allowed'], True)

    def test_abort_rolls_back_claim_receipt_and_event_then_retry(self):
        cmd = self.cmd(kind='claim')
        with closing(sqlite3.connect(self.path)) as db:
            state = 'SELECT * FROM recipients ORDER BY recipient_id'
            before = db.execute(state).fetchall()
            db.execute('''CREATE TRIGGER stop_claim AFTER UPDATE OF claim_version ON recipients
                          WHEN NEW.claim_version > OLD.claim_version
                          BEGIN SELECT RAISE(ABORT, 'qa abort'); END''')
            with closing(self.registry(self.path)) as reg:
                with self.assertRaisesRegex(sqlite3.IntegrityError, 'qa abort'):
                    reg.claim(self.a, cmd)
                self.assertEqual(reg.history(self.a, self.x), [])
                self.assertIs(reg.admission(self.b, self.y)['allowed'], True)
            self.assertEqual(db.execute('SELECT DISTINCT claim_version FROM recipients').fetchall(), [(0,)])
            self.assertEqual(db.execute(state).fetchall(), before)
            self.assertEqual(db.execute('SELECT event_id, receipt FROM journal').fetchall(), [])
            self.assertEqual(db.execute('SELECT DISTINCT version FROM campaign_contacts').fetchall(), [(0,)])
            db.execute('DROP TRIGGER stop_claim')
        with closing(self.store()) as s:
            self.assertEqual(s.receipt(self.a, 'one'), self.denied_receipt)
            self.assertEqual(s.events(self.a, cmd['scope']), [])
        with closing(self.registry(self.path)) as reg:
            result = reg.claim(self.a, cmd)
            self.assertEqual((result['outcome'], result['version']), ('applied', 1))
            self.assertEqual(len(reg.history(self.a, self.x)), 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT command_id, event_id FROM journal').fetchall(),
                             [('one', result['event_id'])])
        with closing(self.store()) as s:
            self.assertEqual(s.receipt(self.a, 'one'), result)
            self.assertEqual(s.receipt(self.b, 'one'), self.denied_receipt)
            self.assertEqual([e['event_id'] for e in s.events(self.a, cmd['scope'])], [result['event_id']])
