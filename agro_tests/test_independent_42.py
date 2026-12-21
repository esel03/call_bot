import unittest
from contextlib import closing
from tempfile import TemporaryDirectory

from agrobot.parallel_stand import ParallelStand, line_sessions
from agrobot.storage import connect


class StandIsolation(unittest.TestCase):
    def test_foreign_route_rejected_before_claim(self):
        with TemporaryDirectory() as root:
            deployment = ParallelStand(root)
            own = deployment.snapshot('C1')['run']
            peer = deployment.snapshot('C3')['run']
            for field in ('did', 'manager_id'):
                self.assertNotEqual(own[field], peer[field])
                result = deployment.reserve('C1', 'P1', **{field: peer[field]})
                self.assertEqual(result['outcome'], 'blocked')
                self.assertEqual(deployment.snapshot('C1')['reservations'], [])
                self.assertEqual(deployment.snapshot('C1')['run']['spent'], 0)
            self.assertEqual(deployment.reserve('C1', 'P1', did=own['did'])['outcome'], 'applied')

    def test_same_manager_distinct_contacts_not_calls(self):
        with TemporaryDirectory() as root:
            deployment = ParallelStand(root)
            result = deployment.probe('same')
            a, b = result['sessions']
            self.assertEqual((a['job_id'], b['job_id']), ('C1-P1', 'C1-P2'))
            self.assertNotEqual(a['reservation_id'], b['reservation_id'])
            self.assertEqual(a['did'], b['did'])
            self.assertGreater(result['lookup_overlap_ns'], 0)
            self.assertIsNone(result['audible_overlap'])
            with closing(connect(deployment.path)) as db:
                self.assertEqual(line_sessions(db, 'synthetic'), [])

    def test_pause_keeps_other_campaign_even_on_same_did(self):
        with TemporaryDirectory() as root:
            for mode, peer, tool in [('campaigns', 'C2', 'barley_price'), ('dual', 'C3', 'rental_catalog')]:
                result = ParallelStand(root).probe(mode)
                a, b = result['sessions']
                self.assertEqual(a['did'] == b['did'], mode == 'campaigns')
                self.assertEqual((a['tool'], b['tool']), ('wheat_price', tool))
                self.assertNotEqual(a['hits'][0]['fragment'], b['hits'][0]['fragment'])
                after = result['after_pause']
                self.assertEqual(after['C1']['run']['state'], 'paused')
                self.assertEqual(after[peer]['run']['state'], 'running')
                for key in ('version', 'jobs', 'reservations', 'cards'):
                    self.assertEqual(after[peer][key], result['before_pause'][peer][key])

    def test_last_channel_is_not_a_second_did(self):
        with TemporaryDirectory() as root:
            deployment = ParallelStand(root, channels=1)
            result = deployment.probe('dual')
            self.assertEqual(len(result['sessions']), 1)
            self.assertIsNone(result['lookup_overlap_ns'])
            denied = result['before_pause']['C3']
            self.assertEqual(denied['reservations'], [])
            self.assertEqual(denied['run']['spent'], 0)
            self.assertEqual(denied['jobs'][0]['state'], 'waiting')
            fresh = ParallelStand(root, channels=2)
            self.assertNotEqual(fresh.path, deployment.path)
            self.assertEqual(len(fresh.probe('dual')['sessions']), 2)

    def test_one_number_three_contacts_even_with_free_channels(self):
        with TemporaryDirectory() as root:
            deployment = ParallelStand(root, shared=True, channels=4)
            results = deployment.race()
            self.assertCountEqual([r['outcome'] for r in results.values()], ['applied', 'blocked', 'blocked'])
            contacts = {deployment.snapshot(c)['jobs'][0]['contact_id'] for c in results}
            self.assertEqual(len(contacts), 3)
            with closing(connect(deployment.path)) as db:
                rows = db.execute('SELECT holder, spent FROM recipients WHERE holder IS NOT NULL').fetchall()
                winner, = [c for c in results if results[c]['outcome'] == 'applied']
                self.assertEqual([tuple(r) for r in rows], [(deployment.snapshot(winner)['jobs'][0]['contact_id'], 0)])
