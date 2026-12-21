"""Private synthesis on the engine. A real, second local Piper session is mandatory."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic,sleep
from unittest import TestCase,skipUnless
from uuid import uuid4

from agrobot import speed_draft as cache
from agrobot.api_reports import Reports
from agrobot.dual import Dual
from agrobot.dual_dialogue import DualDialogue
from agrobot.dual_plan import training_map
from agrobot.line_piper import PrivateVoice,pcm_frames
from agrobot.line_speed import capabilities
from agrobot.speed import Speed
from agrobot.speed_settings import configure
from agrobot.voice_experiment_models import piper_tts


@skipUnless(os.environ.get('DUAL_VOICE'), 'Модель Piper не указана')
class EngineVoice(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.voice = piper_tts(os.environ['DUAL_VOICE'])
        cls.synth = PrivateVoice(cls.voice)

    def test_isolated_model_and_voice_lease(self):
        import numpy as np
        sample = 'Когда сможете проверить остатки?'
        actual = self.voice.backend
        before = actual.calls
        prepared = self.synth(sample,Event())
        self.assertTrue(prepared)
        self.assertIsNot(actual.voice.session,actual.reserve.voice.session)
        self.assertEqual(before,actual.calls)
        source = np.asarray(list(pcm_frames(prepared)),np.int32)
        live = np.asarray(list(actual.synthesize(sample,Event())),np.int32)
        self.assertEqual(source.shape,live.shape)
        # One-thread and production ONNX sessions may round individual samples differently.
        delta = np.sqrt(np.mean(np.square((source-live).astype(float))))
        rms = np.sqrt(np.mean(np.square(live.astype(float))))
        print('Piper frames',len(live),'RMS',round(rms,3),'delta',round(delta,3))
        self.assertLess(delta,rms*.02)
        key = self.synth.voice_key
        old = actual.voice.config.length_scale
        try:
            actual.voice.config.length_scale = old*1.1
            self.assertNotEqual(key,self.synth.voice_key)
            self.assertFalse(self.synth(sample,Event()))
        finally:
            actual.voice.config.length_scale = old
        with actual.lock:
            self.assertFalse(self.synth(sample,Event()))
        stop=Event()
        stop.set()
        self.assertFalse(self.synth(sample,stop))

    def test_map_private_until_real_selection(self):
        path=Path(self.enterContext(TemporaryDirectory()))/'isolation.sqlite'
        q=Reports(path)
        q.voices=('Дмитрий',)
        mid=q.create_manager('Илья','agro')['id']
        cid=q.create_campaign(mid,'Учебная','agro')['id']
        q.publish(cid,q.preview(cid,1,1)['token'],uuid4().hex)
        mapping=training_map(q,cid,1,'vat')
        dual=Dual(path,q.owner)
        d=DualDialogue(mapping,scope=dict(campaign=cid,contact='training',attempt=uuid4().hex,
                       profile=mapping['manager_version'],plan=mapping['revision'],card=mapping['card_version']),
                       dual=dual,session_id=uuid4().hex,channel='engine')
        self.addCleanup(d.close)
        configure(dual,cid,'engine',mode='active',plan=True)
        s=Speed(dual,cid,'engine',dict(owner=q.owner,attempt=d.scope['attempt'],
                   line='test',session=d.session,contact='training'), capabilities(tts=self.voice))
        self.addCleanup(s.close)
        initial=d.snapshot()
        self.assertTrue(cache.prime(s,d,self.synth,script={},sources=[]))
        deadline=monotonic()+10
        while not any(e.audio for e in s.map.values()) and monotonic()<deadline:
            sleep(.01)
        self.assertTrue(any(e.audio for e in s.map.values()),s.counts)
        self.assertEqual(initial,d.snapshot())
        self.assertFalse(s.counts['first_sent'])
        text,turn='Слушаю вас.',uuid4().hex
        s.begin(turn)
        cache.capture(s,d,script={},sources=[])
        s.final(turn,1,text,dict(draft=cache.state(d,{},[])))
        d.final(text,turn_id=turn)
        choice=cache.take(s,d,text,script={},sources=[])
        self.assertIsNotNone(choice)
        self.assertEqual((choice.source,choice.text),('map',d.selected['text']))
        self.assertTrue(choice.valid())
        self.assertTrue(any(choice.audio))
        self.assertFalse(d.deliveries)
        d.version += 1
        self.assertFalse(s.authorize(turn,'disallowed',1,choice=choice))
        self.assertFalse(s.counts['first_sent'])

    def test_explicit_tempo_isolated_in_private_renderer(self):
        for invalid in (False,0,2.1,float('nan')):
            with self.assertRaises(ValueError):
                piper_tts(os.environ['DUAL_VOICE'],length_scale=invalid)
        source = 'Я записал, спасибо.'
        slow = piper_tts(os.environ['DUAL_VOICE'],length_scale=1.27)
        private = PrivateVoice(slow)
        self.assertNotEqual(self.voice.capabilities()['version'],slow.capabilities()['version'])
        self.assertNotEqual(self.synth.voice_key,private.voice_key)
        data = private(source,Event())
        self.assertTrue(data)
        self.assertEqual(len(list(pcm_frames(data))), len(list(slow.backend.synthesize(source,Event()))))
        self.assertGreater(len(data),len(self.synth(source,Event())))

    def test_stale_pcm_never_unbound_to_regular_text(self):
        from agrobot.local_dialogue import DialogueSession, _Response
        from time import monotonic_ns
        # The entry is real private PCM. An expired or foreign lease must
        # never be converted into a text-only request to the ordinary voice.
        import dataclasses
        text = 'Когда сможете проверить остатки?'
        audio = self.synth(text,Event())
        entry = cache.Choice(uuid4().hex,'semantic_audio',text,audio,
                             monotonic_ns()-1,self.synth.voice_key,lambda:True)
        response = _Response({}, {}, {}, permit={'text':text},choice=entry)
        self.assertIsNone(DialogueSession._voice_source(None,response))
        self.assertIs(response.choice,entry)
        response.choice=dataclasses.replace(entry,expires=monotonic_ns()+10**9,valid=lambda:False)
        self.assertIsNone(DialogueSession._voice_source(None,response))
        self.assertIsNotNone(response.choice)
