"""Этап 37 · M-07, M-15, AC-MP-02. Смена менеджера на дисковом реестре."""

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from agrobot.api_campaigns import Conflict
from agrobot.api_queue import Queue
from agrobot.resources import bind


class Stage37AssignmentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'assignment.db'
        self.service = Queue(self.path)
        self.old = self.service.create_manager('Первый', 'rental')['id']
        self.new = self.service.create_manager('Второй', 'rental')['id']
        self.cid = self.service.create_campaign(self.old, 'Техника', 'rental')['id']
        self.service.publish(self.cid, self.service.preview(self.cid, 1, 1)['token'], 'initial')
        batch = self.service.preview_import(self.cid, 'csv', 'Номер\n+12025550148', {'phone': 'Номер'})
        self.ids = self.service.commit_import(self.cid, batch['import_id'])['contact_ids']
        self.start = dict(kind='start', version=0, command_id='start', contact_ids=self.ids)
        self.run = self.service.command(self.cid, self.start)
        self.job = self.service.queue(self.cid)['jobs'][0]['job_id']

    def move(self):
        return self.service.preview(self.cid, 1, 1, manager_id=self.new)

    def test_preview_identifies_pinned_job_without_altering_the_binding(self):
        plan = self.move()
        self.assertEqual(plan['affected_jobs'], [self.job])
        self.assertEqual(plan['job_review'][0]['reason'], 'manager_changed')
        self.assertFalse(plan['blocked'])
        self.assertEqual(self.service.campaign(self.cid)['published_manager_id'], self.old)
        self.assertEqual(self.service.queue(self.cid)['jobs'][0]['state'], 'waiting')
        self.assertEqual(self.service.tree()['managers'][0]['usage']['used'], 0)

    def test_old_snapshot_survives_review_and_next_run_uses_confirmed_profile(self):
        with self.service.db() as db:
            prior = db.execute('SELECT settings FROM attempt_runs').fetchone()[0]
        token = self.move()['token']
        published = self.service.publish(self.cid, token, 'rebind')
        self.assertEqual(published['receipt']['review_jobs'], [self.job])
        self.assertEqual(published['manager_id'], self.new)
        self.assertEqual(published['published_manager_id'], self.new)
        preserved = self.service.queue(self.cid, self.run['run_id'])['jobs'][0]
        self.assertEqual((preserved['state'], preserved['next_action']), ('cancelled', 'manager_review'))
        self.assertEqual(self.service.publish(self.cid, token, 'rebind')['published_version'], 2)
        again = self.service.command(self.cid, dict(self.start, command_id='next'))
        with self.service.db() as db:
            old_settings, new_settings = [r[0] for r in db.execute('SELECT settings FROM attempt_runs ORDER BY id')]
            self.assertEqual(old_settings, prior)
            self.assertEqual(json.loads(old_settings)['manager_id'], self.old)
            self.assertEqual(json.loads(new_settings)['manager_id'], self.new)
        self.assertEqual(self.service.queue(self.cid, again['run_id'])['jobs'][0]['state'], 'waiting')

    def test_job_version_change_requires_another_preview(self):
        plan = self.move()
        self.service.command(self.cid, dict(kind='pause', level='run', command_id='pause',
                                            version=self.run['version'], run_id=self.run['run_id']))
        with self.assertRaises(Conflict):
            self.service.publish(self.cid, plan['token'], 'outdated')
        self.assertEqual(self.service.campaign(self.cid)['manager_id'], self.old)
        self.assertEqual(self.service.queue(self.cid)['jobs'][0]['state'], 'waiting')

    def test_unresolved_delivery_stops_an_already_previewed_transfer(self):
        prior = self.move()
        stamp = datetime.now(timezone.utc).isoformat()
        with self.service.db(True) as db:
            db.execute("""INSERT INTO attempts(attempt_id,run,job_id,contact_id,previous_line,status,
                          dispatched_at,dispatch_result)
                          SELECT 'pending',run,job_id,contact_id,'queued','queued',?,'unknown'
                          FROM attempt_jobs WHERE job_id=?""", (stamp, self.job))
            db.execute("UPDATE attempt_jobs SET state='dispatched',attempt_id='pending' WHERE job_id=?", (self.job,))
        self.assertFalse(self.service.campaign(self.cid)['can_reassign'])
        blocked = self.move()
        self.assertIsNone(blocked['token'])
        self.assertTrue(blocked['blocked'])
        self.assertEqual(blocked['job_review'][0]['reason'], 'active_attempt')
        with self.assertRaises(Conflict):
            self.service.publish(self.cid, prior['token'], 'pending')
        self.assertEqual(self.service.campaign(self.cid)['published_manager_id'], self.old)

    def test_manager_change_cannot_be_requested_through_a_run_or_foreign_snapshot(self):
        before = self.move()
        self.service.publish(self.cid, before['token'], 'rebind')
        with self.assertRaises(ValueError):
            self.service.command(self.cid, dict(self.start, command_id='manual', manager_id=self.old))
        for manager in (self.old, self.new, 'unknown'):
            with self.assertRaisesRegex(ValueError, 'manager_id'):
                with self.service.db(True) as db:
                    original = json.loads(db.execute('SELECT settings FROM attempt_runs').fetchone()[0])
                    original['manager_id'] = manager
                    db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                                  VALUES (?,?,?,?,?)''',
                               (self.service.owner, self.cid, manager, json.dumps(original), 'running'))
                    bind(db, db.execute('SELECT * FROM attempt_runs WHERE run_id=?', (manager,)).fetchone())
        self.assertEqual(len(self.service.queue(self.cid)['runs']), 1)

    def test_another_owner_or_changed_target_profile_does_not_inherit_the_campaign(self):
        outsider = Queue(self.path, 'other').create_manager('Чужой', 'rental')
        with self.assertRaises(PermissionError):
            self.service.preview(self.cid, 1, 1, manager_id=outsider['id'])
        plan = self.move()
        profile = self.service.manager(self.new)['profile']
        profile['voice'] = 'Другой голос'
        self.service.edit_manager(self.new, 1, profile)
        with self.assertRaises(Conflict):
            self.service.publish(self.cid, plan['token'], 'different-voice')
        self.assertEqual(self.service.campaign(self.cid)['manager_id'], self.old)
