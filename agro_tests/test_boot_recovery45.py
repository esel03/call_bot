"""Restart with an actual database, before dispatch. No carrier activity."""
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
import unittest

from agrobot.storage import connect
from agrobot.parallel_stand import ParallelStand
from agrobot.recovery import restore_local


class StartupRecovery(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.group = ParallelStand(directory)
        self.actor = dict(owner_id='synthetic', campaign_id='C1')
        self.scope = dict(self.actor, run_id='RUN-1')

    def recover(self, key):
        with closing(connect(self.group.path)) as db:
            return restore_local(db, self.actor, self.scope, key)

    def test_idle_unchanged_plans(self):
        before = self.group.snapshot('C1')
        review = self.recover('boot1')
        self.assertFalse(review['returned'])
        self.assertTrue(all(j['has_plan'] and not j['held'] for j in review['jobs']))
        after = self.group.snapshot('C1')
        for field in ('cards', 'attempts', 'calls', 'jobs'):
            self.assertEqual(after[field], before[field])

    def test_repeated_boot_keeps_newer_reservation(self):
        first = self.recover('old')
        self.assertEqual(self.group.reserve('C1','P1')['outcome'], 'applied')
        before = self.group.snapshot('C1')
        self.assertEqual(self.recover('old'), first)
        self.assertEqual(self.group.snapshot('C1'), before)

    def test_independent_restarts(self):
        self.group.apply('C2', 'pause', level='campaign')
        self.assertEqual(self.group.reserve('C1','P1')['outcome'], 'applied')
        self.assertEqual(self.group.reserve('C3','P4')['outcome'], 'applied')
        peer = self.group.snapshot('C3')
        self.assertEqual(len(self.recover('one')['returned']),1)
        self.assertEqual(self.recover('two')['returned'],[])
        current = self.group.snapshot('C3')
        previous_limits = peer.pop('resources')
        current_limits = current.pop('resources')
        self.assertEqual(current, peer)
        self.assertEqual(len(previous_limits), len(current_limits))
        for prior, after in zip(previous_limits, current_limits, strict=True):
            shared = prior['kind'] in {'owner', 'platform', 'compute', 'oats'}
            self.assertEqual(prior['used'], 2 if shared else 1)
            self.assertEqual(after, dict(prior, used=1))

    def test_no_cross_owner_recovery(self):
        before=self.group.snapshot('C1')
        with closing(connect(self.group.path)) as db:
            with self.assertRaises(PermissionError):
                restore_local(db,dict(self.actor,owner_id='different'),self.scope,'foreign')
        self.assertEqual(self.group.snapshot('C1'),before)

    def test_invalid_key_leaves_no_receipt(self):
        before=self.group.snapshot('C1')
        with self.assertRaises(ValueError):
            self.recover('  ')
        self.assertEqual(self.group.snapshot('C1'),before)
