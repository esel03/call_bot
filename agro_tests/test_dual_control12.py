"""Network denial and order-only tests. The recorder never generates a provider result."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import tempfile
from threading import Event
from time import monotonic, time
import unittest

from agrobot.dual import Dual, DualError, TIMEOUT
from dual_support import synthetic


def inputs(name):
    scope = dict(contact='hidden_contact', attempt='hidden_attempt', card=1, profile=1,
                 plan=1, campaign='hidden_campaign')
    if name == 'profile_draft':
        scope = dict(manager='hidden_manager', profile=1)
    payload = {
        'profile_draft': dict(description='Вежливо', role='', style='', language=''),
        'turn_review': dict(plan_revision=1, turn_revision=1, turn_alias='t2', text='Сейчас некогда',
                            open=[], known=[], previous=[]),
        'call_review': dict(turns=[], fields=[], confirmations=[], open=[], partial=True),
        'call_plan': dict(fields=[], goal='', stage='', purpose='', branches=[], preferences={})
    }[name]
    return dict(scope=scope, event='event', version=1, payload=payload,
                instruction='Операция отменена', validate=dict, binding={'revision': 7, 'session': 'hidden_session'})


class BoundJobs(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = synthetic('local','hidden_campaign')

    def test_all_four_in_flight_revocations(self):
        for name in TIMEOUT:
            with self.subTest(operation=name):
                started, release = Event(), Event()
                outbound = []
                def observe(envelope, instruction, *, control):
                    outbound.append(envelope)
                    started.set()
                    release.wait(2)
                    control.remaining()
                    raise AssertionError('cancel failed')
                d = Dual(self.home / name, 'local', config=self.cfg, transport=observe)
                with ThreadPoolExecutor(1) as pool:
                    args = inputs(name)
                    future = pool.submit(d.request,name,**args)
                    self.assertTrue(started.wait(1))
                    self.assertNotIn('hidden_', str(outbound))
                    scope = '' if name == 'profile_draft' else 'hidden_campaign'
                    d.restrict(name,scope,revision=d.options(name,scope)['revision'],enabled=False)
                    release.set()
                    with self.assertRaisesRegex(DualError, 'revoked'):
                        future.result(2)
                    with self.assertRaisesRegex(DualError, 'access_closed'):
                        d.request(name,**args)
                    self.assertEqual(len(outbound),1)
                    with closing(d.connect()) as db:
                        self.assertEqual(tuple(db.execute("SELECT state,result FROM dual_jobs").fetchone()),
                                         ('revoked',None))

    def test_cancellation_by_generation_and_expiry(self):
        d = Dual(self.home/'jobs','local',config=self.cfg)
        args = inputs('profile_draft')
        with self.assertRaisesRegex(DualError, 'cancelled'):
            d.request('profile_draft', **args, still_valid=lambda:False)
        with self.assertRaisesRegex(DualError, 'deadline'):
            d.request('profile_draft', **args, deadline=monotonic()-1)
        with self.assertRaisesRegex(DualError, 'no_key'):
            d.request('profile_draft', **args)
        with closing(d.connect()) as db, db:
            db.execute("UPDATE dual_jobs SET state='pending'")
        address = {k:args[k] for k in ('scope','version','event','binding')}
        self.assertFalse(d.cancel('profile_draft',**dict(address,event='other')))
        self.assertTrue(d.cancel('profile_draft',**address))
        self.assertFalse(d.cancel('profile_draft',**address))
        with closing(d.connect()) as db, db:
            db.execute("UPDATE dual_jobs SET state='done',result='{}',expires=?", (time()-1,))
        d.cleanup()
        with closing(d.connect()) as db:
            self.assertEqual(tuple(db.execute("SELECT result,binding,state FROM dual_jobs").fetchone()),
                             (None,'{}','expired'))

    def test_recovery_does_not_renew_elapsed_deadline(self):
        path = self.home/'recovery'
        args = inputs('call_review')
        d = Dual(path,'local',config=self.cfg)
        with self.assertRaisesRegex(DualError, 'no_key'):
            d.request('call_review',**args)
        with closing(d.connect()) as db, db:
            db.execute("UPDATE dual_jobs SET state='pending',deadline=?", (time()-1,))
        reopened = Dual(path,'local',config=self.cfg)
        with self.assertRaisesRegex(DualError, 'deadline'):
            reopened.request('call_review',**args)
        with closing(reopened.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM dual_jobs").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT sum(sent) FROM dual_audit").fetchone()[0],0)

    def test_isolated_transport_excludes_secret(self):
        with self.assertRaisesRegex(ValueError, 'isolated'):
            Dual(self.home/'test','local',config=dict(self.cfg,api_key=True),transport=dict)
