import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from agrobot.parallel_stand import ParallelStand, line_sessions
from agrobot.storage import connect


class ParallelTests(unittest.TestCase):
    def test_separate_probes_and_one_channel(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            for mode, second in [('same', 'C1-P2'), ('campaigns', 'C2-P3'), ('dual', 'C3-P4')]:
                deployment = ParallelStand(directory)
                report = deployment.probe(mode)
                first, peer = report['sessions']
                self.assertEqual((first['job_id'], peer['job_id']), ('C1-P1', second))
                self.assertEqual(first['did'] == peer['did'], mode != 'dual')
                self.assertEqual(first['voice'] == peer['voice'], mode != 'dual')
                self.assertEqual(first['hits'] == peer['hits'], mode == 'same')
                self.assertGreater(report['lookup_overlap_ns'], 0)
                for session in (first, peer):
                    self.assertLess(session['start_ns'], report['paused_ns'])
                    self.assertLess(report['paused_ns'], session['end_ns'])
                self.assertIsNone(report['audible_overlap'])
                self.assertEqual(report['after_pause']['C1']['run']['state'], 'paused')
                if mode != 'same':
                    self.assertEqual(report['after_pause'][second[:2]]['run']['state'], 'running')
                with closing(connect(deployment.path)) as db:
                    self.assertEqual(line_sessions(db, 'synthetic'), [])
            one = ParallelStand(directory, channels=1).probe('dual')
            self.assertEqual(len(one['sessions']), 1)
            self.assertIsNone(one['lookup_overlap_ns'])
            self.assertFalse(one['before_pause']['C3']['reservations'])

    def test_shared_recipient_race_no_partial_claim_or_spend(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            deployment = ParallelStand(directory, shared=True)
            outcomes = deployment.race()
            self.assertCountEqual([r['outcome'] for r in outcomes.values()], ['applied', 'blocked', 'blocked'])
            for campaign, result in outcomes.items():
                state = deployment.snapshot(campaign)
                self.assertEqual(state['run']['spent'], 0)
                self.assertEqual(state['attempts'], [])
                self.assertEqual(state['jobs'][0]['job_id'], campaign + '-P1')
                self.assertEqual(state['jobs'][0]['state'], 'reserved' if result['outcome'] == 'applied' else 'waiting')

    def test_wrong_did_and_third_request_then_release(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            deployment = ParallelStand(directory)
            deployment.apply('C3', 'pause', level='campaign')
            other = deployment.snapshot('C3')['run']['did']
            self.assertEqual(deployment.reserve('C1', 'P1', did=other)['outcome'], 'blocked')
            self.assertEqual(deployment.reserve('C1', 'P1')['outcome'], 'applied')
            self.assertEqual(deployment.reserve('C2', 'P3')['outcome'], 'applied')
            self.assertEqual(deployment.reserve('C1', 'P2')['outcome'], 'blocked')
            old = deployment.snapshot('C2')['reservations'][0]
            self.assertEqual(deployment.release('C2', old)['outcome'], 'applied')
            self.assertEqual(deployment.reserve('C1', 'P2')['outcome'], 'applied')
            self.assertEqual(deployment.reserve('C1', 'P2')['outcome'], 'blocked')
            self.assertEqual(len(deployment.snapshot('C1')['reservations']), 2)
