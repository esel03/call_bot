"""Д2. Резкое завершение изолированного получателя final до итоговой обработки.

Реальные обработчики БД, запретов, резервов и допуска. У собственных тестовых
контактов нет адаптера вызовов. Здесь нет сети, модели либо её подмены.
"""
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from uuid import uuid4

from agrobot import attempts, storage
from agrobot.dual_line import LineQuestions
from agrobot.registry import PhoneRegistry
from agrobot.refusals import RefusalStore
import test_dual_dialogue as base


def now():
    return datetime.now(timezone.utc)


def stop_process():
    request = json.load(sys.stdin)
    actor, run = request['actor'], request['run']
    db = storage.connect(request['path'])
    if request.get('readonly'):
        db.execute('PRAGMA query_only=ON')
    who = replace(base.identity(actor['campaign_id']), owner_id=actor['owner_id'], run_id=run,
                  contact_id=str(request['contact']), attempt_id=request['attempt'])
    if request.get('identity'):
        who = type(who)(**request['identity'])
    owner = LineQuestions(who, request['map'], None, db=db, actor=actor)
    try:
        owner.final(dict(owner.address, kind='final', turn_id='refusal', revision=3, playback_epoch=4,
                         text='Пожалуйста, нам больше не звоните!'))
    except (ValueError, sqlite3.Error):
        if (request['failure'] or request.get('readonly')) and owner.dialogue.stopped == 'do_not_call':
            os._exit(24)
        raise
    if owner.dialogue.stopped != 'do_not_call' or owner.row or owner.dialogue.jobs:
        raise AssertionError('refusal did not stop the line')
    # No finally, .close(), post_call.finalize or call_review.
    os._exit(23)


class DurableRefusal(unittest.TestCase):
    def setUp(self):
        fixture = base.DialogueTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.path = Path(fixture.q.path).with_name('only-test.sqlite')
        self.mapping = fixture.map
        self.actors = [dict(owner_id='local',campaign_id=fixture.cid),
                       dict(owner_id='local',campaign_id='other'),
                       dict(owner_id='another',campaign_id='other')]
        with closing(PhoneRegistry(self.path)) as reg:
            self.contacts = [reg.attach(**actor, raw_phone='+12025550103')[1] for actor in self.actors]
        self.scopes = [dict(actor,run_id='run-'+str(i)) for i,actor in enumerate(self.actors)]
        self.key = 'job0'
        zone = 'UTC' if 1 <= now().hour <= 22 else 'Asia/Tokyo'
        delivery = dict(days=list(range(1,8)), timezone=zone, window_start='00:00',
                        window_end='23:59', evening_start='18:00')
        for n in (0, 1):
            self.command(n,'create_run',selection=[self.contacts[n]], profile_id='pbx',source='adapter',
                         starts_at=now().isoformat(), delivery=delivery, attempt_limit=2,busy_minutes=5,
                         no_answer_minutes=9,pause_minutes=0)
            self.command(n,'create_job',job_id='job'+str(n),contact_id=self.contacts[n],
                         card={'stage':'Б5','activity':'active'},due_at=now().isoformat(),
                         basis='initial',plan_version=1)
        self.command(0,'reserve',job_id=self.key,reservation_id='first')
        self.command(0,'admit',job_id=self.key)
        self.command(0,'dispatch',job_id=self.key,line_id='line',result='accepted')
        with closing(attempts.AttemptStore(self.path,now)) as store:
            self.aid = store.snapshot(self.actors[0],self.scopes[0])['attempts'][0]['attempt_id']
            for status in ('dial_started','answered'):
                result = store.on_call_event(self.actors[0],dict(scope=self.scopes[0], event_id=uuid4().hex,
                    status=status, attempt_id=self.aid, line_id='line',occurred_at=now().isoformat(),
                    profile_id='pbx',source='adapter'))
                self.assertEqual(result['outcome'],'applied')

    def command(self,n,kind,*,allowed=True,**payload):
        with closing(attempts.AttemptStore(self.path,now)) as store:
            actor,scope = self.actors[n],self.scopes[n]
            v = 0 if kind == 'create_run' else store.snapshot(actor,scope)['version']
            result = store.execute(actor,dict(scope=scope,command_id=uuid4().hex,kind=kind,expected_version=v,
                                              occurred_at=now().isoformat(),payload=payload))
        if allowed:
            self.assertEqual(result['outcome'],'applied',(kind,result))
        else:
            self.assertIn(result['outcome'],('stale','blocked'),(kind,result))

    def crash(self, failure=None):
        if failure:
            with closing(storage.connect(self.path)) as db,db:
                db.execute(f"""CREATE TRIGGER refusal_fault BEFORE INSERT ON {failure}
                               BEGIN SELECT RAISE(ROLLBACK,'isolated write failure'); END""")
        data = dict(path=str(self.path),actor=self.actors[0],run=self.scopes[0]['run_id'],map=self.mapping,
                    contact=self.contacts[0],attempt=self.aid,failure=failure)
        child = subprocess.run([sys.executable,'-B',__file__,'--refuse'],input=json.dumps(data),
                               text=True,capture_output=True,timeout=10)
        self.assertIn(child.returncode,(23,24) if failure else (23,),child.stderr)
        with closing(storage.connect(self.path)) as db,db:
            if failure:
                db.execute('DROP TRIGGER refusal_fault')
            self.assertEqual(db.execute('SELECT count(*) FROM post_call_results').fetchone()[0],0)
        # Another campaign of this owner and the same recipient must be
        # blocked, not accidentally protected just by a still-busy holder.
        with closing(PhoneRegistry(self.path)) as reg:
            gates = [reg.admission(a,c) for a,c in zip(self.actors,self.contacts)]
        self.assertEqual([g['reason'] for g in gates],['blocked','blocked',None])
        self.command(1,'reserve',allowed=False,job_id='job1',reservation_id='after_restart')

    def test_refusal_precedes_crash_and_cancels_other_campaign(self):
        self.crash()
        with closing(storage.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM refusal_events WHERE kind='ban_applied'").fetchone()[0],1)
            self.assertEqual(db.execute('SELECT state FROM attempt_jobs WHERE contact_id=?',
                                        (self.contacts[1],)).fetchone()[0],'cancelled')

    def test_journal_rollback_keeps_hold_and_exact_recovery(self):
        self.crash('refusal_events')
        with closing(storage.connect(self.path)) as db:
            request = json.loads(db.execute('SELECT request FROM refusal_holds').fetchone()[0])
            receipt = RefusalStore(db,now).apply_refusal(self.actors[0],request)
            self.assertEqual(receipt['outcome'],'applied')
            self.assertEqual(db.execute('SELECT count(*) FROM refusal_holds').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT state FROM attempt_jobs WHERE contact_id=?',
                                        (self.contacts[1],)).fetchone()[0],'cancelled')

    def test_initial_hold_write_error_does_not_authorize_redial(self):
        self.crash('refusal_holds')


if __name__ == '__main__' and sys.argv[1:] == ['--refuse']:
    stop_process()



class ManagedRefusal(unittest.TestCase):
    def test_database_outage_cannot_release_an_unfinished_managed_call(self):
        from test_dual_line_flow import LineFlowTests
        run = LineFlowTests()
        self.addCleanup(run.doCleanups)
        run.setUp()
        run.admit()
        fixture,who = run.fixture,run.who
        other = dict(run.actor,campaign_id='another_campaign')
        with closing(PhoneRegistry(fixture.path)) as reg:
            phone = run.db.execute('SELECT phone_e164 FROM recipients JOIN campaign_contacts USING(recipient_id) '
                                   'WHERE contact_id=?',(int(who.contact_id),)).fetchone()[0]
            neighbor = reg.attach(**other,raw_phone=phone)[1]
        data = dict(path=str(fixture.path),actor=run.actor,run=who.run_id,map=run.line.dialogue.plan,
                    contact=int(who.contact_id),attempt=who.attempt_id,readonly=True,failure=False,
                    identity=asdict(who))
        child = subprocess.run([sys.executable,'-B',__file__,'--refuse'],input=json.dumps(data),
                               text=True,capture_output=True,timeout=10)
        self.assertEqual(child.returncode,24,child.stderr)
        run.db.close()
        with closing(PhoneRegistry(fixture.path)) as reg:
            self.assertFalse(reg.admission(other,neighbor)['allowed'])
            self.assertFalse(reg.admission(run.actor,int(who.contact_id))['allowed'])
        with closing(storage.connect(fixture.path)) as db:
            claim = db.execute('SELECT holder FROM recipients JOIN campaign_contacts USING(recipient_id) '
                               'WHERE contact_id=?',(int(who.contact_id),)).fetchone()
            self.assertEqual(claim[0],int(who.contact_id))
            self.assertIsNone(db.execute('SELECT claim_returned_at FROM reservation_progress '
                                         'WHERE reservation_id=?',(who.reservation_id,)).fetchone()[0])
