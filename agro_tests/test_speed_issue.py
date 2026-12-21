"""Порядок событий ПГ-01,02,09. Без подмены моделей, проверяется автомат допуска."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.dual import Dual
from agrobot.speed import Speed
from agrobot.speed_settings import configure


class Issuance(unittest.TestCase):
    def setUp(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'private.sqlite'
        self.d=Dual(path,'local')
        self.empty=[]
        self.all=[]
        self.channels=('engine','studio','browser')
        for ch in self.channels:
            configure(self.d,'offers',ch,mode='observe',partial=True)

    def line(self,i=0):
        v=str(i)
        s=Speed(self.d,'offers',self.channels[i],
            dict(owner='local',contact='training',line=v,attempt=v,session=v),
            dict(partial=True,piper=True,qwen=True),reset=lambda:self.empty.append(v))
        self.addCleanup(s.close)
        self.assertTrue(s.begin('t1'))
        self.all.append(s)
        return s

    def test_require_two_sources_then_one_final(self):
        for i in range(3):
            s=self.line(i)
            for rev,packet,text,ok in [(1,1,'пять',False),(2,1,'пять',False),
                    (3,3,'пять',True),(4,4,'нет',False),(2,2,'пять',False),(5,5,'нет',True)]:
                self.assertIs(s.partial('t1',rev,packet,text,{}),ok)
            self.assertFalse(s.partial('t1',6,6,'нет',dict(card=2)))
            self.assertFalse(s.final('t1',5,'нет',{}))
            self.assertTrue(s.final('t1',7,'нет',dict(card=2)))
            self.assertFalse(s.final('t1',9,'пять',{}))
            self.assertFalse(s.partial('t1',10,10,'нет',{}))
            self.assertEqual(s.counts['stable'],2)
            self.assertNotIn('пять',str(s.events))
            self.assertIsNone(s.authorize('wrong','a',0))

    def test_invalidate_between_first_frame_and_confirmation(self):
        for i in range(3):
            s=self.line(i)
            out=[]
            s.final('t1',1,'товар',{})
            tok=s.authorize('t1','real',0)
            self.assertIsNotNone(tok)
            self.assertIsNone(s.authorize('t1','second',0))
            self.assertFalse(s.receipt(tok,'playback_started'))
            self.assertTrue(s.frame(tok,lambda:out.append(1)))
            self.assertTrue(s.receipt(tok,'playback_started'))
            self.assertFalse(s.receipt(tok,'playback_started'))
            s.begin('t2')
            self.assertFalse(s.frame(tok,lambda:out.append(2)))
            self.assertFalse(s.receipt(tok,'playback_done'))
            self.assertFalse(s.begin('t1'))
            self.assertEqual(out,[1])
        self.assertCountEqual(self.empty,['0','1','2'])

    def test_off_during_delivery_and_mixed_tokens(self):
        lines=[self.line(i) for i in range(3)]
        for s in lines:
            self.assertTrue(s.final('t1',0,'текст',{}))
        tokens=[s.authorize('t1','r',1) for s in lines]
        for i,s in enumerate(lines):
            self.assertFalse(s.frame(tokens[i-1],lambda:self.fail('foreign')))
            self.assertTrue(s.frame(tokens[i],lambda:None,deferred=True))
            self.assertTrue(s.sent(tokens[i]))
        configure(self.d,'offers','browser',mode='off')
        self.assertFalse(lines[2].enabled)
        self.assertTrue(lines[0].enabled)
        for t,s in zip(tokens,lines):
            self.assertFalse(s.frame(t,lambda:self.fail('stale')))

    def test_one_retry_only(self):
        for i in range(3):
            s=self.line(i)
            s.final('t1',0,'а',{})
            for n in (1,2):
                t=s.authorize('t1',str(n),n)
                self.assertTrue(t)
                self.assertFalse(s.frame(t,lambda:self.fail('stale'),current=lambda:False))
            self.assertIsNone(s.authorize('t1','3',3))

    def test_complete_once(self):
        s=self.line()
        s.final('t1',0,'а',{})
        t=s.authorize('t1','a',1)
        self.assertTrue(s.frame(t,lambda:None))
        self.assertFalse(s.receipt(t,'playback_done'))
        self.assertTrue(s.receipt(t,'playback_started'))
        self.assertTrue(s.receipt(t,'playback_done'))
        self.assertFalse(s.receipt(t,'playback_done'))
        self.assertIsNone(s.authorize('t1','b',2))
        s.close()
        self.assertFalse(s.begin('new'))
