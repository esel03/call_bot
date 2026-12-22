"""M-05/19/20/41, N-09. Паузы при конкуренции запусков и живой правке времени."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from threading import Barrier

import test_scheduler
from agrobot.delivery import update_time
from agrobot.scheduler import tick
from test_promises import policy, settings
from test_queue_fairness import fixture, finish, ban
from test_time_settings import at


def another(f, j, name):
    actor, scope, cid = f.jobs[j]
    f.jobs[name] = actor, dict(scope, run_id=name), cid
    params = f.snap(j)['run'].copy()
    for key in ('spent', 'state', 'run_id', 'pauses', 'already_in_work'):
        params.pop(key, None)
    f.ok(name, 'create_run', **dict(params, selection=[cid]))
    return f.command(name, 'create_job', contact_id=cid, basis='initial', plan_version=1,
                     due_at=f.now.isoformat(), card=dict(activity='active', stage='Б2'))


class PauseTests(unittest.TestCase):
    def flags(self, f, j, levels):
        run = f.snap(j)['run']
        self.assertEqual(run['state'], 'paused' if levels else 'running', j)
        self.assertIn('pauses', run)
        self.assertCountEqual(run['pauses'], levels)

    def test_scopes_and_replay(self):
        levels = ('run', 'campaign', 'manager')
        for order in (levels, levels[::-1]):
            with self.subTest(order=order):
                f = fixture(self)
                a, = f.group('one', [1])
                c, = f.group('three', [3], 'C2')
                d, = f.group('four', [4], 'C3', manager='M2')
                e, = f.group('five', [5], owner='B')
                stale = f.command(a, 'resume', level='run')
                for level in levels:
                    cmd = f.command(a, 'pause', level=level)
                    receipt = f.execute(a, cmd)
                    self.assertEqual(receipt['outcome'], 'applied', level)
                    self.assertEqual(f.execute(a, cmd), receipt)
                self.assertEqual(f.execute(a, stale)['outcome'], 'stale')
                b, = f.group('two', [2])
                g, = f.group('six', [6], 'C4')
                f.ok(d)
                f.ok(e)
                active = set(levels)
                for level in (*order, None):
                    for j, applies in ((a, levels), (b, levels[1:]), (c, levels[2:]), (g, levels[2:]),
                                       (d, ()), (e, ())):
                        expected = active.intersection(applies)
                        self.flags(f, j, expected)
                        if expected:
                            self.assertNotEqual(f.tick(j)['decision'], 'ready')
                            f.deny(j)
                        elif j not in (d, e):
                            self.assertEqual(f.tick(j)['decision'], 'ready')
                    if level:
                        f.ok(a, 'resume', level=level)
                        active.remove(level)
                self.assertEqual(f.execute(a, cmd), receipt)
                self.flags(f, a, [])
                self.assertFalse(f.snap(a)['reservations'])
                f.ok(a)

    def test_manager_binding(self):
        f = fixture(self)
        a, = f.group('a', [1])
        b, = f.group('b', [2], 'C2')
        c, = f.group('c', [3], 'C3', manager='M2')
        r = f.execute(a, f.command(a, 'pause', level='manager', manager_id='M2'))
        self.assertEqual(f.snap(c)['run']['state'], 'running')
        self.assertEqual(f.snap(b)['run']['state'], 'paused' if r['outcome'] == 'applied' else 'running')
        if r['outcome'] != 'applied':
            f.ok(a, 'pause', level='manager')
        f.deny(b)
        f.ok(c)

    def test_revoke_peer_and_recover(self):
        for level in ('campaign', 'manager'):
            for admitted in (False, True):
                with self.subTest(level=level, admitted=admitted):
                    f = fixture(self, platform=2)
                    j, = f.group('a', [1])
                    card = f.snap(j)['cards']
                    f.ok(j)
                    if admitted:
                        f.ok(j, 'admit')
                    late = (f.command(j, 'dispatch', result='accepted', line_id='late') if admitted
                            else f.command(j, 'admit'))
                    other, = f.group('b', [2], 'C3', manager='M2')
                    f.ok(other)
                    peer, = f.group('z', [3], 'C1' if level == 'campaign' else 'C2')
                    f.ok(peer, 'pause', level=level)
                    s = f.snap(j)
                    self.assertEqual((f.job(j)['state'], f.job(j)['reservation_id'], f.claim(j)[0]),
                                     ('waiting', None, None))
                    self.assertEqual((s['cards'], s['run']['spent'], s['calls']), (card, 0, []))
                    self.assertIsNotNone(s['reservations'][0]['released_at'])
                    self.assertEqual(f.resources(j)['platform']['used'], 1)
                    self.assertEqual(f.claim(other)[0], f.jobs[other][2])
                    self.assertNotEqual(f.execute(j, late)['outcome'], 'applied')
                    f.deny(j)
                    f.ok(peer, 'resume', level=level)
                    f.ok(peer, 'pause')
                    f.ok(j, reservation_id='new')
                    f.dispatch(j)
                    self.assertEqual(len(f.snap(j)['attempts']), 1)

    def test_dispatch_first(self):
        for result in ('accepted', 'unknown', 'answered', 'ban'):
            with self.subTest(result=result):
                f = fixture(self, platform=1)
                j, = f.group('a', [1])
                f.ok(j)
                f.dispatch(j, 'unknown' if result == 'unknown' else 'accepted')
                if result == 'answered':
                    f.line(j, 'dial_started')
                    f.line(j, 'answered')
                before = f.snap(j)
                f.ok(j, 'pause', level='manager')
                if result == 'ban':
                    ban(f, j)
                    self.assertEqual(f.job(j)['state'], 'cancelled')
                else:
                    for key in ('attempts', 'calls', 'cards', 'reservations'):
                        self.assertEqual(f.snap(j)[key], before[key])
                f.used(j, 1)
                self.assertEqual(f.claim(j)[0], f.jobs[j][2])
                if result == 'answered':
                    current = settings()
                    updated = update_time(current, {'pause_minutes': 5}, current['version'])
                    with closing(f.connect(f.path)) as db:
                        tick(db, f.jobs[j][1], j, policy(), updated, {}, f.now)
                    self.assertEqual(f.snap(j)['calls'], before['calls'])
                    self.assertEqual(f.job(j)['state'], 'connected')
                    f.used(j, 1)
                    continue
                if result == 'accepted':
                    f.line(j, 'dial_started')
                    f.line(j, 'busy')
                else:
                    f.ok(j, 'cancel_before_start', proven=True)
                self.assertEqual(f.snap(j)['run']['spent'], int(result == 'accepted'))
                f.used(j, 0)

    def link(self, f, second, j):
        s = f.snap(second)
        self.assertEqual((s['cards'], s['jobs'], s['attempts']), ([], [], []))
        self.assertEqual(s.get('already_in_work', s['run'].get('already_in_work')),
                         [dict(contact_id=f.jobs[j][2], run_id=f.jobs[j][1]['run_id'], job_id=j)])

    def test_preserve_spent_and_overlap(self):
        f = fixture(self, run=1)
        j, = f.group('one', [1], ends_at=at(17).isoformat())
        f.ok(j)
        retry = finish(f, j, 'busy')
        before = f.snap(j)
        self.assertEqual(before['run']['spent'], 1)
        f.ok(j, 'pause')
        cmd = another(f, j, 'two')
        f.execute('two', cmd)
        other, = f.group('three', [1], 'C2')
        self.assertNotEqual(f.jobs[other][2], f.jobs[j][2])
        f.ok(j, 'resume')
        after = f.snap(j)
        for key in ('run', 'jobs', 'cards', 'calls', 'attempts', 'reservations'):
            self.assertEqual(after[key], before[key])
        self.link(f, 'two', retry)

    def test_competing_plans(self):
        f = fixture(self)
        j, = f.group('one', [1])
        f.ok(j)
        finish(f, j, 'failed')
        cmds = [another(f, j, n) for n in ('two', 'three')]
        gate = Barrier(2, timeout=10)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda c: f.execute(c['scope']['run_id'], c, gate), cmds))
        winner, = [n for n in ('two', 'three') if f.snap(n)['jobs']]
        self.link(f, 'three' if winner == 'two' else 'two', winner)

    def test_retry_revoke_and_budget(self):
        f = fixture(self, platform=1)
        j, = f.group('a', [1])
        f.ok(j)
        retry = finish(f, j, 'busy')
        f.now = at(12, 5)
        original = f.snap(j)['cards']
        f.ok(retry)
        f.ok(retry, 'admit')
        aid = f.job(retry)['attempt_id']
        f.ok(j, 'pause', level='manager')
        self.assertEqual(f.snap(j)['cards'], original)
        self.assertEqual(f.snap(j)['run']['spent'], 1)
        f.used(j, 0)
        f.ok(j, 'resume', level='manager')
        f.ok(retry, reservation_id='again')
        f.dispatch(retry)
        self.assertEqual(f.job(retry)['attempt_id'], aid)
        f.line(retry, 'dial_started')
        f.line(retry, 'busy')
        f.ok(j, 'pause')
        f.ok(j, 'resume')
        self.assertEqual(f.snap(j)['run']['spent'], 2)
        self.assertEqual([x['state'] for x in f.snap(j)['jobs']], ['finished', 'finished'])
        self.assertEqual(f.snap(j)['cards'][0]['action'], 'manager_review')
        f.deny(retry)

    def test_promise_pause_bounds(self):
        for now, end, expected in ((at(18, 39, 59), None, 'early'), (at(18, 40), None, 'ready'),
                                   (at(18, 40, 59), None, 'ready'), (at(18, 41), None, 'expired'),
                                   (at(18, 40, 30), at(18, 40, 30), 'expired')):
            with self.subTest(now=now):
                f = fixture(self)
                j, = f.group('p', [1], slot=at(18, 40), delivery=policy('18:41'), lateness_minutes=2,
                             ends_at=end.isoformat() if end else None)
                f.ok(j, 'pause', level='campaign')
                f.now = now
                with closing(f.connect(f.path)) as db:
                    r = tick(db, f.jobs[j][1], j, policy('18:41'), settings(2), {}, now)
                self.assertNotEqual(r['decision'], 'ready')
                if expected == 'expired':
                    self.assertEqual(r['decision'], 'manager_review')
                    card, = f.snap(j)['cards']
                    self.assertEqual((card['action'], card['urgent']), ('manager_review', True))
                    self.assertEqual(f.job(j)['state'], 'cancelled')
                f.ok(j, 'resume', level='campaign')
                self.assertFalse(f.snap(j)['attempts'])
                if expected == 'ready':
                    f.ok(j)
                    f.dispatch(j)
                    f.line(j, 'dial_started')
                    self.assertEqual(f.snap(j)['run']['spent'], 1)
                else:
                    f.deny(j)
                    f.used(j, 0)

    def test_forecast_during_manager_pause(self):
        f = fixture(self, platform=1)
        p, = f.group('p', [1], slot=at(12, 5))
        anchor, = f.group('a', [2], 'C2')
        j, = f.group('j', [3], 'C3', manager='M2')
        f.now = at(12, 4)
        f.deny(j)
        f.ok(anchor, 'pause', level='manager')
        f.ok(j)
        f.release(j)
        f.ok(anchor, 'resume', level='manager')
        f.deny(j)
        f.now = at(12, 5)
        f.ok(p)

    def test_resume_rechecks(self):
        for obstacle in ('ban', 'window', 'capacity', 'policy', 'ban_and_window'):
            with self.subTest(obstacle=obstacle):
                f = fixture(self, platform=1)
                j, = f.group('a', [1], delivery=policy())
                f.ok(j, 'pause', level='campaign')
                if 'ban' in obstacle:
                    ban(f, j)
                if 'window' in obstacle:
                    f.now = at(19)
                if obstacle == 'capacity':
                    other, = f.group('b', [2], 'C2')
                    f.ok(other)
                if obstacle == 'policy':
                    with closing(f.connect(f.path)) as db:
                        tick(db, f.jobs[j][1], j, dict(policy(), window_start='13:00'), settings(), {}, f.now)
                f.ok(j, 'resume', level='campaign')
                self.assertFalse(f.snap(j)['reservations'])
                f.deny(j)
                if 'ban' in obstacle:
                    self.assertEqual(f.job(j)['state'], 'cancelled')
                    continue
                if obstacle == 'capacity':
                    f.release(other)
                else:
                    f.now = at(13) if obstacle == 'policy' else at(9, day=19)
                f.ok(j, reservation_id='fresh')

    def test_live_recheck_and_dispatch(self):
        for changed, due, dial in ((False, at(12, 15), at(13, 5)), (True, at(12, 7), at(12, 35))):
            with self.subTest(changed=changed):
                f = test_scheduler.SchedulerTests()
                self.addCleanup(f.doCleanups)
                f.setUp()
                f.start()
                f.conflict()
                f.end()
                f.do('pause', level='campaign')
                before = f.business()
                if changed:
                    f.settings = update_time(f.settings, dict(pause_minutes=5, recheck_minutes=7,
                                                              cross_campaign_minutes=30), 4)
                self.assertEqual(f.tick(at(12, 6))['next_check_at'], due)
                self.assertEqual(f.tick(due)['checked_at'], due)
                f.checked(at(12, 15), due, dial)
                self.assertEqual(f.business(), before)
                f.now = due
                f.do('resume', level='campaign')
                f.expect(dial - timedelta(seconds=1), 'wait', dial)
                f.now = dial
                f.prepare()
                version = f.settings['version']
                f.settings = update_time(f.settings, {'cross_campaign_minutes': 90}, version)
                f.tick(dial)
                cmd = dict(scope=f.scope, command_id='late', kind='dispatch', expected_version=f.snap()['version'],
                           occurred_at=dial.isoformat(), payload=dict(job_id=f.jid, line_id='late', result='accepted'))
                self.assertNotEqual(f.store_b.execute(f.b, cmd)['outcome'], 'applied')
                self.assertFalse(f.snap()['calls'])
                self.assertIsNone(f.snap()['attempts'][0]['dispatched_at'])
                self.assertEqual(f.snap()['run']['spent'], 0)
                row = f.history()[-1]
                self.assertEqual((row['settings_version'], datetime.fromisoformat(row['dial_not_before'])),
                                 (version + 1, at(13, 35)))
                f.now = at(13, 35)
                f.expect(f.now, 'ready', f.now)
                f.do('reserve', job_id=f.jid, reservation_id='restored')
                f.do('admit', job_id=f.jid)
                f.do('dispatch', job_id=f.jid, line_id='new', result='accepted')
