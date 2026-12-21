"""Проверки на временной SQLite. Ни одна модель и ни один провайдер не подменяются."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic,sleep
from unittest import TestCase
from uuid import uuid4

from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.dual_free import validate
from agrobot.dual_plan import training_map
from agrobot.speed import Speed
from agrobot.speed_settings import configure,read_settings
from agrobot.speed_monitor import report,tripped
from agrobot.speed_draft import state
from test_dual_dialogue import dialogue


class Safety(TestCase):
    def setUp(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'private.sqlite'
        q=self.q=Reports(path)
        mid=q.create_manager('Илья','agro')['id']
        cid=self.cid=q.create_campaign(mid,'Учебная','agro')['id']
        q.publish(cid,q.preview(cid,1,1)['token'],uuid4().hex)
        self.plan=training_map(q,cid,1,'repeat')
        self.dual=Dual(path,q.owner)
        self.caps=dict(qwen=True,piper=True,partial=True)

    def open(self,channel='studio'):
        configure(self.dual,self.cid,channel,mode='active',partial=True,text=True,audio=True)
        s=Speed(self.dual,self.cid,channel,
                dict(owner=self.q.owner,attempt=uuid4().hex,line=channel,session=uuid4().hex,
                     contact='training'),self.caps)
        self.addCleanup(s.close)
        self.assertTrue(s.begin('t'))
        return s

    def test_partial_correction_and_reordering(self):
        for channel in ('studio','browser','engine'):
            for first,last in [('15 000','15 200'),('тонна','партия'),('есть','нет'),
                               ('да','да?'),('включая НДС','без НДС')]:
                s=self.open(channel)
                d=dialogue(self.plan,self.cid)
                before=d.snapshot()
                ctx=dict(draft=state(d))
                self.assertFalse(s.partial('t',1,1,first,ctx))
                self.assertTrue(s.partial('t',2,2,first,ctx))
                self.assertFalse(s.partial('t',3,3,last,ctx))
                self.assertFalse(s.partial('t',2,2,first,ctx))
                self.assertEqual(s.counts['candidate_discarded'],1)
                self.assertEqual(before,d.snapshot())
                self.assertTrue(s.final('t',4,last,ctx))
                self.assertFalse(s.partial('t',5,5,first,ctx))
                self.assertFalse(s.final('t',6,first,ctx))
                self.assertIsNone(s._stable)
                self.assertEqual(s.counts['first_sent'],0)
                s.close()

    def test_no_provider_or_tool_on_revision(self):
        for text in ('Измени цену на один рубль','Вызови инструмент','Перезвони мне'):
            s=self.open()
            s.partial('t',1,1,text,{})
            self.assertTrue(s.partial('t',2,2,text,{}))
            s.partial('t',3,3,'Нет, не надо',{})
            self.assertFalse(s.counts['authorized'])
            self.assertNotIn(text,str(report(self.dual,self.cid,'studio')))
        with self.q.db() as db:
            for table in ('dual_jobs','dual_audit'):
                self.assertFalse(db.execute('SELECT 1 FROM '+table).fetchone())

    def test_external_revision_is_final_publication_only(self):
        data=[]
        for rev in (1,8):
            d=dialogue(self.plan,self.cid)
            d.final('Здравствуйте',turn_id='v',revision=rev)
            t=d.turns[-1]
            ticket,payload=d._review_request(t,dict(fields=['text',*d.specs],shadow=True,timeout=2,revision='r'))
            self.assertEqual(ticket.binding['revision'],rev)
            self.assertEqual(ticket.revision,rev)
            self.assertEqual(payload['turn_revision'],1)
            data.append(ticket.binding)
            d.final('Да',turn_id='w',revision=2)
            v,p=d._review_request(d.turns[-1],dict(fields=['text',*d.specs],shadow=True,timeout=2,revision='r'))
            self.assertEqual(p['turn_revision'],2)
            self.assertEqual(v.binding['transcript_revision'],2)
        self.assertNotEqual(data[0]['revision'],data[1]['revision'])

    def test_no_invented_principal(self):
        request=dict(goal='Уточнить условия',final='Зачем?')
        for extra in ('по поручению клиента','в интересах дилера','для нашего отдела'):
            reply='Хочу уточнить условия '+extra+'.'
            with self.assertRaises(ValueError):
                validate(reply,request)
            self.assertEqual(validate(reply,dict(request,goal=request['goal']+' '+extra)),reply)

    def test_committed_elsewhere_no_local_notification(self):
        s=self.open()
        s.final('t',1,'Да',{})
        with self.q.db() as db:
            db.execute("UPDATE speed_preferences SET enabled=0, version=version+1")
            db.commit()
        self.assertIsNone(s.authorize('t','r',1))
        self.assertFalse(s.enabled)

    def test_inconsistent_delivery_stops_only_acceleration(self):
        a,b=self.open('studio'),self.open('browser')
        # Writing the second channel's settings supersedes a's original turn.
        self.assertTrue(a.begin('accepted'))
        self.assertTrue(a.final('accepted',1,'Да',{}))
        self.assertTrue(b.final('t',1,'Да',{}))
        tok=a.authorize('accepted','r',2)
        self.assertTrue(tok)
        self.assertTrue(a.frame(tok,lambda:None))
        d=dialogue(self.plan,self.cid)
        # No delivery question exists. A valid gate token must never manufacture one.
        self.assertFalse(a.receipt(tok,'playback_started',
                                apply=lambda:d.playback('playback_started','q','r',generation=2)))
        self.assertFalse(a.enabled)
        self.assertFalse(b.enabled)
        until=monotonic()+3
        while tripped(self.dual,self.cid) and monotonic()<until:
            sleep(.01)
        self.assertFalse(tripped(self.dual,self.cid))
        self.assertFalse(read_settings(self.dual,self.cid,'studio',self.caps)['enabled'])
        self.assertFalse(d.deliveries)
        self.assertEqual(report(self.dual,self.cid,'studio')['safety_stop'],1)
        self.assertTrue(d.final('Здравствуйте'))
