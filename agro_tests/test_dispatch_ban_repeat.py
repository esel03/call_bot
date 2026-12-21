"""D4 / N-13: повтор запрета C2 не возвращает разрешение C1 после паузы."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from threading import Event

from test_dispatch import Fixture, PHONE


class BanRepeatTests(Fixture, unittest.TestCase):
    def assert_revoked(self, expected, permit):
        from agrobot.refusals import RefusalStore

        state = self.state()
        self.assertEqual(state['cards'], [expected])
        self.assertEqual(state['run']['spent'], 0)
        self.assertEqual(state['attempts'], [])
        self.assertEqual(state['calls'], [])
        self.assertEqual(self.line.log, [])
        job, = state['jobs']
        self.assertEqual((job['job_id'], job['state'], job['reservation_id']), (self.j, 'cancelled', None))
        self.assertGreater(job['plan_version'], permit['plan_version'])
        self.assertEqual(self.sql('SELECT job_id FROM active_plans WHERE contact_id=?', self.cid), [])
        reservation, = state['reservations']
        self.assertEqual(reservation['reservation_id'], permit['reservation_id'])
        self.assertIsNotNone(reservation['released_at'])
        holder, version = self.f.claim(self.j)
        self.assertIsNone(holder)
        self.assertGreater(version, permit['claim_version'])
        self.f.used(self.j, 0)
        self.assertEqual(self.sql("SELECT count(*) FROM refusal_events WHERE kind='ban_applied'"), [(1,)])
        with closing(RefusalStore(self.f.path, self.f.clock)) as store:
            self.assertEqual(store.list_refusals(self.actor, self.scope), [])
            source, = store.list_refusals(*self.f.jobs['past'][:2])
            for key in ('reason', 'quote', 'audio_ref', 'transcript_ref'):
                self.assertEqual(source[key], self.event[key])

    def test_repeat_ban_then_resume_with_old_permit(self):
        self.fresh(slot=True, source=('A', PHONE))
        self.event.update(audio_ref='C2-audio', transcript_ref='C2-text')
        old = deepcopy(self.cmd)
        permit = old['payload']
        expected, = deepcopy(self.before['cards'])
        self.assertEqual((expected['activity'], expected['stage'], expected['line']), ('active', 'Б4', 'queued'))
        self.assertEqual(expected['action'], 'callback_evening')
        self.assertTrue(expected.pop('callback_at'))
        expected['action'] = 'manager_review'
        self.assertEqual(self.f.claim(self.j), (self.cid, permit['claim_version']))
        self.f.used(self.j, 1)

        ready, proceed = Event(), Event()
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.line.queued, ready, proceed, old)
            try:
                self.assertTrue(ready.wait(5))
                self.f.ok(self.j, 'pause')
                self.assertEqual(self.f.job(self.j)['state'], 'waiting')
                self.assertEqual(self.state()['cards'], self.before['cards'])
                receipt = self.ban()
                self.assertEqual(receipt['outcome'], 'applied')
                self.assertIn(self.j, receipt['cancelled_job_ids'])
                self.assert_revoked(expected, permit)
                self.assertEqual(self.ban(), receipt)
                self.assert_revoked(expected, permit)
                self.f.ok(self.j, 'resume')
                self.assert_revoked(expected, permit)
            finally:
                proceed.set()
            result = pending.result()

        # Актуальная версия запуска исключает отказ только по устаревшему конверту.
        for reason in ('run_version', 'reservation'):
            with self.subTest(reason=reason):
                if reason == 'reservation':
                    result = self.send(self.f.command(self.j, 'dispatch', **permit))
                self.assertEqual((result['outcome'], result['reason']), ('stale', reason))
                event, = [e for e in self.state()['journal'] if e['event_id'] == result['event_id']]
                self.assertEqual((event['kind'], event['outcome'], event['reason']), ('dispatch', 'stale', reason))
                self.assert_revoked(expected, permit)
