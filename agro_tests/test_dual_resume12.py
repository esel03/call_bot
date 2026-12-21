"""Crash at an actual isolated process boundary, plus independent evidence checks."""
from contextlib import closing
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
import json
import os
import sys
import unittest

from agrobot.dual import Dual, DualError
from agrobot.dual_final import _addressed
from dual_support import synthetic
from test_dual_control12 import inputs


def exit_in_flight(*args, **kwargs):
    # No response and no network. The worker dies after writing the actual job.
    os._exit(79)


class Restart(unittest.TestCase):
    def test_dead_process_may_resume_only_final_and_keeps_deadline(self):
        for purpose in ('call_review','turn_review'):
            with self.subTest(purpose=purpose), TemporaryDirectory() as home:
                path = Path(home)/'isolated.sqlite'
                child = run([sys.executable,'-B',__file__,str(path),purpose],timeout=8)
                self.assertEqual(child.returncode,79)
                d = Dual(path,'local',config=synthetic('local','hidden_campaign'))
                with closing(d.connect()) as db:
                    before = db.execute('SELECT * FROM dual_jobs').fetchone()
                    self.assertEqual(before['state'],'pending')
                    with self.assertRaisesRegex(DualError, 'no_key' if purpose=='call_review' else 'pending'):
                        d.request(purpose,**inputs(purpose))
                    after, = list(db.execute('SELECT * FROM dual_jobs'))
                    self.assertEqual(before['job'],after['job'])
                    self.assertLessEqual(after['deadline'],before['deadline']+.002)
                    self.assertEqual(before['request_alias']==after['request_alias'],purpose=='turn_review')
                    self.assertNotIn('secret',json.loads(after['binding']))

    def test_missing_answer_requires_uninterrupted_address(self):
        a = dict(path='offers.shipment',item_id='A',text='Как отгружаете?',generation=5,
                 question_id='x',response_id='b',turn_number=1,fields=[])
        starts,done = dict(a,kind='playback_started'),dict(a,kind='playback_done')
        def valid(*events):
            return _addressed(dict(deliveries=list(events),evidence_version=2),
                              dict(number=2),a['path'],a['item_id'])
        self.assertTrue(valid(starts, done))
        self.assertFalse(valid(done))
        self.assertFalse(valid(starts,dict(done,generation=4)))
        self.assertFalse(valid(starts,dict(a,kind='playback_aborted'),done))
        self.assertFalse(valid(starts,done,done))


if __name__ == '__main__' and len(sys.argv)==3:
    cfg = synthetic('local','hidden_campaign')
    Dual(Path(sys.argv[1]),'local',config=cfg,transport=exit_in_flight).request(
        sys.argv[2],**inputs(sys.argv[2]))
