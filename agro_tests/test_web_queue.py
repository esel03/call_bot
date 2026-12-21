"""Этап 38 · AC-F-03–06, AC-MP-07, AC-MP-10, AC-MP-17. Импорт и атомарные операции очереди на диске."""

from pathlib import Path
import tempfile
import unittest

from agrobot.api_campaigns import Conflict
from agrobot.api_queue import Queue


class QueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.service = Queue(Path(folder.name) / 'queue.db')
        mid = self.service.create_manager('Прокат', 'rental')['id']
        self.cid = self.service.create_campaign(mid, 'Инструменты', 'rental')['id']
        token = self.service.preview(self.cid, 1, 1)['token']
        self.service.publish(self.cid, token, 'publish')
        data = 'Телефон,Название\n+12025550103,Цех\n+12025550104,Бригада\n+12025550103,Цех\n,Нет номера'
        self.preview = self.service.preview_import(self.cid, 'csv', data, dict(phone='Телефон', enterprise='Название'))
        self.ids = self.service.commit_import(self.cid, self.preview['import_id'])['contact_ids']
        self.start = dict(kind='start', version=0, command_id='start', contact_ids=self.ids)

    def test_import_confirmation_and_repeated_start(self):
        self.assertEqual(self.preview['accepted'], 2)
        self.assertEqual(self.preview['duplicates'], 1)
        self.assertEqual(self.preview['errors'], 1)
        self.assertEqual(self.service.commit_import(self.cid, self.preview['import_id'])['contact_ids'], self.ids)
        receipt = self.service.command(self.cid, self.start)
        self.assertEqual(receipt, self.service.command(self.cid, self.start))
        queue = self.service.queue(self.cid)
        self.assertEqual(len(queue['runs']), 1)
        self.assertEqual(len(queue['jobs']), 2)
        self.assertTrue(all(j['decision'] and not j['attempt_id'] for j in queue['jobs']))
        self.assertTrue(all(c['blocked'] for c in queue['contacts']))
        with self.assertRaises(Conflict):
            self.service.command(self.cid, dict(self.start, command_id='second'))

    def test_pause_resume_and_time_conflict(self):
        receipt = self.service.command(self.cid, self.start)
        pause = dict(kind='pause', level='manager', version=receipt['version'],
                     run_id=receipt['run_id'], command_id='stop')
        result = self.service.command(self.cid, pause)
        self.assertEqual(self.service.queue(self.cid)['pauses'], ['manager'])
        with self.assertRaises(Conflict):
            self.service.command(self.cid, dict(pause, kind='resume', command_id='early'))
        self.service.command(self.cid, dict(pause, kind='resume', command_id='go', version=result['version']))
        self.assertEqual(self.service.queue(self.cid)['pauses'], [])
        self.service.update_time(self.cid, 0, dict(recheck_minutes=12))
        self.assertEqual(self.service.queue(self.cid)['time']['values']['recheck_minutes'], 12)
        with self.assertRaises(Conflict):
            self.service.update_time(self.cid, 0, dict(recheck_minutes=2))

    def test_invalid_selection_does_not_create_partial_run(self):
        with self.assertRaises(PermissionError):
            self.service.command(self.cid, dict(self.start, contact_ids=[self.ids[0], -1]))
        self.assertEqual(self.service.queue(self.cid)['runs'], [])
        with self.assertRaises(ValueError):
            self.service.command(self.cid, dict(self.start, kind='dispatch'))
        self.assertFalse(any(c['blocked'] for c in self.service.queue(self.cid)['contacts']))

    def test_unknown_line_and_unapproved_did_rejected_before_publication(self):
        c = self.service.campaign(self.cid)
        for field in ('line_id', 'did'):
            blocks = self.service.campaign(self.cid)['blocks']
            blocks['delivery'][field] = 'unassigned'
            with self.assertRaisesRegex(ValueError, field):
                self.service.edit_campaign(self.cid, c['version'], c['name'], blocks)
        self.assertEqual(self.service.campaign(self.cid), c)

    def test_explicit_future_start_has_no_attempt_or_debit(self):
        from datetime import datetime, timedelta, timezone
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.service.command(self.cid, dict(self.start, starts_at=future))
        self.service.timers()
        queue = self.service.queue(self.cid)
        for job in queue['jobs']:
            self.assertEqual(job['due_at'], future)
            self.assertGreaterEqual(job['dial_not_before'], future)
            self.assertEqual(job['spent_after'], 0)
            self.assertIsNone(job['attempt_id'])
        self.assertTrue(all(r['used'] == 0 for r in queue['resources']))

    def test_limit_has_its_own_revision_and_rejects_stale_change(self):
        self.service.command(self.cid, self.start)
        q = self.service.queue(self.cid)
        resource = next(r for r in q['resources'] if r['kind'] == 'run')
        change = dict(kind='set_limit', run_id=q['run_id'], version=q['version'],
                      resource_key=resource['resource_key'], resource_version=resource['version'],
                      command_id='increment', limit=3)
        self.service.command(self.cid, change)
        updated = self.service.queue(self.cid)
        self.assertEqual(next(r['limit'] for r in updated['resources'] if r['kind'] == 'run'), 3)
        with self.assertRaises(Conflict):
            self.service.command(self.cid, dict(change, command_id='again', version=updated['version']))

    def test_cancellation_requires_an_actual_promise(self):
        self.service.command(self.cid, self.start)
        q = self.service.queue(self.cid)
        with self.assertRaises(Conflict):
            self.service.command(self.cid, dict(kind='cancel_slot', run_id=q['run_id'], version=q['version'],
                                                command_id='cancel', job_id=q['jobs'][0]['job_id']))
        self.assertEqual(self.service.queue(self.cid)['jobs'], q['jobs'])

    def test_unpublished_run_and_foreign_import_are_rejected(self):
        manager = self.service.campaign(self.cid)['manager_id']
        other = self.service.create_campaign(manager, 'Другая кампания', 'rental')['id']
        with self.assertRaises(PermissionError):
            self.service.commit_import(other, self.preview['import_id'])
        with self.assertRaises(Conflict):
            self.service.command(other, self.start)
        self.assertEqual(self.service.queue(other)['contacts'], [])

    def test_explicit_cancellation_releases_only_one_waiting_contact(self):
        self.service.command(self.cid, self.start)
        before = self.service.queue(self.cid)
        first = before['jobs'][0]
        self.assertTrue(first['admissions'])
        self.assertEqual(before['at_risk'], 0)
        self.assertEqual(before['promises'], [])
        command = dict(kind='cancel_waiting', command_id='revoke', job_id=first['job_id'],
                       run_id=before['run_id'], version=before['version'])
        receipt = self.service.command(self.cid, command)
        self.assertEqual(self.service.command(self.cid, command), receipt)
        after = self.service.queue(self.cid)
        self.assertEqual([j['state'] for j in after['jobs']], ['cancelled', 'waiting'])
        self.assertEqual([c['contact_id'] for c in after['contacts'] if not c['blocked']], [first['contact_id']])
        self.assertEqual(after['jobs'][0]['admissions'], first['admissions'])
        self.assertIsNone(after['jobs'][0]['next_check_at'])
