from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from agrobot.commands import cancel_plans
from agrobot.parallel_stand import ParallelStand
from agrobot.recovery import CrashWindow, InterruptedBeforeReceipt, restore_local
from agrobot.storage import begin_write, connect


class RecoveryTests(unittest.TestCase):
    def test_committed_reservation_before_receipt_and_old_boot_replay(self):
        actor = dict(owner_id='synthetic', campaign_id='C1')
        scope = dict(actor, run_id='RUN-1')
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            deployment = ParallelStand(directory)
            deployment.apply('C2', 'pause', level='campaign')
            deployment.apply('C3', 'pause', level='campaign')
            cut = CrashWindow('reserve', 'C1-P1')
            with self.assertRaises(InterruptedBeforeReceipt):
                self.assertEqual(deployment.reserve('C1', 'P1')['outcome'], 'applied')
                cut.after_effect('reserve', 'C1-P1')
            before = deployment.snapshot('C1')
            old = before['reservations'][0]
            with closing(connect(deployment.path)) as db:
                report = restore_local(db, actor, scope, 'boot')
            self.assertEqual(report['returned'][0]['claim_version'], old['claim_version'])
            self.assertTrue(all(j['has_plan'] and j['state'] == 'waiting' for j in report['jobs']))
            self.assertTrue(all(r['used'] == 0 for r in report['resources']))
            self.assertEqual(deployment.reserve('C1', 'P1')['outcome'], 'applied')
            self.assertEqual(deployment.release('C1', old)['outcome'], 'blocked')
            with closing(connect(deployment.path)) as db:
                self.assertEqual(restore_local(db, actor, scope, 'boot'), report)
            after = deployment.snapshot('C1')
            self.assertEqual(after['cards'], before['cards'])
            self.assertEqual(after['attempts'], [])
            self.assertEqual(after['calls'], [])
            self.assertEqual(after['run']['spent'], 0)
            self.assertIsNone(after['reservations'][-1]['released_at'])
            self.assertGreater(after['reservations'][-1]['claim_version'], old['claim_version'])
            self.assertEqual([e['event_id'] for e in after['journal'] if e['kind'] == 'recovery_checked'],
                             [report['event_id']])

    def test_ban_across_restart_no_neighbor_damage(self):
        actor = dict(owner_id='synthetic', campaign_id='C1')
        scope = dict(actor, run_id='RUN-1')
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            deployment = ParallelStand(directory)
            cid = deployment.imports['C1']['contact_ids'][0]
            with closing(connect(deployment.path)) as db, db:
                begin_write(db)
                source = db.execute('''SELECT c.*,r.owner_id FROM campaign_contacts c JOIN recipients r
                                      USING(recipient_id) WHERE c.contact_id=?''', (cid,)).fetchone()
                cancel_plans(db, source)
            with closing(connect(deployment.path)) as db:
                report = restore_local(db, actor, scope, 'after-ban')
                with self.assertRaises(PermissionError):
                    restore_local(db, dict(actor, campaign_id='C2'), scope, 'after-ban')
            first, second = report['jobs']
            self.assertTrue(first['banned'] and first['held'])
            self.assertFalse(first['has_plan'])
            self.assertTrue(second['has_plan'])
            self.assertFalse(second['held'])
            self.assertEqual(deployment.reserve('C1', 'P1')['outcome'], 'blocked')
            self.assertEqual(deployment.reserve('C1', 'P2')['outcome'], 'applied')
