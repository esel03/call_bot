"""N5. Revocation is durable across the old call, close, reopen and next call."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from agrobot.api_reports import Reports
from agrobot.dual import Dual, TIMEOUT
from agrobot.dual_dialogue import DualDialogue
from agrobot.dual_final import training_report
from agrobot.dual_plan import training_map
from dual_support import synthetic
from test_dual_dialogue import DIALOGUE


class Rollback(unittest.TestCase):
    def test_midcall_and_restart(self):
        path = Path(self.enterContext(TemporaryDirectory()))/'rollback.db'
        q = Reports(path)
        mid = q.create_manager('Илья', 'agro')['id']
        cid = q.create_campaign(mid, 'Проверка', 'agro')['id']
        q.publish(cid, q.preview(cid, 1, 1)['token'], uuid4().hex)
        cfg = synthetic('local', cid, extra=['stock'])
        ctrl = Dual(path, 'local', config=cfg)
        caller = Dual(path, 'local', config=cfg)
        scope = dict(campaign=cid, contact='training', attempt=uuid4().hex, profile=1, card=1, plan=1)
        plan = training_map(q, cid, 1, 'repeat', dual=caller, session_id=scope['attempt'])
        session = DualDialogue(plan, scope=scope, dual=caller)
        for index, words in enumerate(DIALOGUE):
            if index == len(DIALOGUE) - 2:
                self.assertTrue(session.changes)
                ctrl.rollback()
                ctrl.rollback()
            question = session.final(words, turn_id=f'line-{index}', revision=0)
            if question:
                if session.before_audio():
                    question = session.selected
                qid, rid = question['id'], uuid4().hex
                self.assertTrue(session.sent(qid, rid))
                for kind in ('playback_started', 'playback_done'):
                    self.assertTrue(session.playback(kind, qid, rid))
        snap = session.close()
        result = training_report(caller, scope, snap)
        self.assertEqual(result['verification']['state'], 'local')
        self.assertEqual(result['card']['offers'][0]['price'], 15200)
        self.assertEqual(result['card']['offers'][1]['product'], 'ячмень')
        for instance in (caller, Dual(path, 'local', config=cfg), Dual(path, 'local')):
            for op in TIMEOUT:
                self.assertFalse(instance.options(op, '' if op == 'profile_draft' else cid)['enabled'])
            with closing(instance.connect()) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM dual_jobs WHERE state='pending'").fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM dual_audit WHERE sent>0').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM dual_outcomes').fetchone()[0], 0)
