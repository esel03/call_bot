"""Г3, Г7, Г8. Выбор из двух вопросов без вмешательства в очередь. Голос — реальный Piper."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic,sleep
from unittest import TestCase
from uuid import uuid4

from agrobot.api_reports import Reports
from agrobot.api_studio import LocalStudio
from agrobot.dual import Dual
from agrobot.dual_plan import training_map
from agrobot.speed import Speed
from agrobot.speed_settings import configure
from agrobot import speed_draft as cache
from test_dual_dialogue import receive, dialogue


class MapAudio(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.studio=LocalStudio(voices={'Дмитрий':Path(os.environ['DUAL_VOICE'])})

    def setUp(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'school.sqlite'
        q=Reports(path)
        q.voices=('Дмитрий',)
        mid=q.create_manager('Илья','agro')['id']
        cid=self.cid=q.create_campaign(mid,'Учебная','agro')['id']
        q.publish(cid,q.preview(cid,1,1)['token'],uuid4().hex)
        mapping=training_map(q,cid,1,'repeat')
        self.dialogue=d=dialogue(mapping,cid)
        self.ctrl=dual=Dual(path,q.owner)
        configure(dual,cid,'studio',mode='active',plan=True)
        self.speed=s=Speed(dual,cid,'studio',dict(owner=q.owner,attempt=d.scope['attempt'],
            line=d.session,session=d.session,contact='training'),self.studio.speed_capabilities())
        self.addCleanup(s.close)
        self.synth=self.studio.preview_voice(q.manager(mid)['profile'])

    def ready(self):
        d,s=self.dialogue,self.speed
        before=d.snapshot()
        deadline=monotonic()+6
        while not cache.prime(s,d,self.synth):
            if monotonic()>deadline:
                self.fail('Фоновый синтез занят')
            sleep(.01)
        while not any(e.audio for e in s.map.values()):
            if monotonic()>deadline:
                self.fail(str(s.counts))
            sleep(.01)
        self.assertEqual(before,d.snapshot())
        self.assertLessEqual(len(s.map),2)

    def answer(self,text):
        s,d=self.speed,self.dialogue
        t=uuid4().hex
        s.begin(t)
        self.assertTrue(s.final(t,1,text,dict(draft=cache.state(d))))
        cache.capture(s,d)
        d.final(text,turn_id=t)
        return cache.take(s,d,text)

    def test_vat_question_only_after_actual_price_readback(self):
        d,s=self.dialogue,self.speed
        self.assertIsNone(self.answer('Сейчас 15000 рублей за тонну'))
        self.assertTrue(d.selected['fields'])
        self.ready()
        receive(d)
        choice=self.answer('Да, верно')
        self.assertIsNotNone(choice)
        self.assertEqual(choice.source,'map')
        self.assertTrue(any(choice.audio))
        self.assertEqual(d.selected['text'],choice.text)
        self.assertEqual(d.selected['path'],'offers.vat')
        token=s.authorize(s._turn,'r',1,choice=choice)
        self.assertTrue(token)
        self.assertTrue(s.frame(token,lambda:None))
        self.assertIsNone(s.authorize(s._turn,'r2',2,choice=choice))
        self.assertFalse(s.map)
        self.assertEqual(s.counts['first_sent'],1)

    def test_no_vat_question_when_provided(self):
        self.ready()
        self.assertIsNone(self.answer('Сейчас 15000 рублей за тонну, включая НДС'))
        self.assertTrue(self.dialogue.selected['fields'])
        self.assertNotIn(('offers.vat','P1'),self.dialogue.queue)

    def test_change_card_or_voice(self):
        d=self.dialogue
        self.ready()
        d.version+=1
        self.assertIsNone(self.answer('Здравствуйте'))
        self.synth.profile['pace']='быстрее'
        self.assertIsNone(self.answer('Здравствуй'))

    def test_immediate_rollback(self):
        self.ready()
        configure(self.ctrl,self.cid,'studio',mode='off')
        self.assertFalse(self.speed.map)
        self.assertFalse(self.speed.enabled)

    def test_unsafe_budget_falls_back(self):
        self.assertIsNone(cache.limits({'ttl_ms':0}))
        self.assertIsNone(cache.limits({'restarts':False}))
        self.assertIsNone(cache.limits({'process_bytes':10**10}))

    def test_limit_with_real_voice_and_retry(self):
        # 32 bytes cannot possibly contain one complete spoken question.
        s=self.speed
        s.budget=cache.limits(dict(clip_bytes=32))
        self.assertTrue(cache.prime(s,self.dialogue,self.synth))
        self.assertTrue(cache._PIPER.acquire(timeout=8))
        try:
            self.assertTrue(s.counts['miss'])
            self.assertTrue(all(not v.audio for v in s.map.values()))
            self.assertEqual(cache._BYTES,0)
        finally:
            cache._PIPER.release()
        self.assertIsNone(self.answer('Здравствуйте'))
        self.assertIsNotNone(self.dialogue.selected)
        self.assertFalse(s.counts['first_sent'])

    def test_reservation_survives_transfer_and_stale_audio_never_starts(self):
        import gc
        s,d=self.speed,self.dialogue
        self.assertIsNone(self.answer('Сейчас 15000 рублей за тонну'))
        self.ready()
        receive(d)
        choice=self.answer('Да, верно')
        self.assertIsNotNone(choice)
        self.assertGreaterEqual(cache._BYTES,len(choice.audio))
        # Change only a real pronunciation setting after selection but before the first frame.
        self.synth.profile['pace']='быстрее'
        self.assertFalse(s.authorize(s._turn,'candidate',1,choice=choice))
        self.assertTrue(s.retry_regular(s._turn))
        self.assertIsNone(s.selected)
        self.assertFalse(s.counts['first_sent'])
        del choice
        gc.collect()
        self.assertEqual(cache._BYTES,0)
        self.assertIsNotNone(s.authorize(s._turn,'ordinary',2))
        self.assertFalse(s.retry_regular(s._turn))

    def test_full_buffer_discarded_after_plan_or_policy_change(self):
        self.ready()
        self.dialogue.plan['revision']+=1
        self.assertIsNone(self.answer('Здравствуйте'))
        self.assertFalse(self.speed.counts['first_sent'])
        configure(self.ctrl,self.cid,'studio',mode='off')
        self.assertFalse(self.speed.enabled)
        self.assertFalse(self.speed.map)
        self.assertEqual(cache._BYTES,0)
