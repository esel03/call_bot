"""Engine transport checks. The audio case uses a real local Piper voice."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from agrobot.audio_frames import SLIN16
from agrobot.dual import Dual
from agrobot.line_speed import capabilities
from agrobot.live_prefix import recognition_terms
from agrobot.media import MediaSession
from agrobot.speed import Speed
from agrobot.speed_settings import configure
from agrobot.voice_experiment_models import PCMAnalyzer, piper_tts


class Vocabulary(unittest.TestCase):
    def test_only_field_names(self):
        schema = {'fields':[{'label':'Условия поставки', 'fields':[
            {'label':'НДС', 'options':['включён','без НДС'], 'default': 'включён'},
            {'label':'Количество', 'unit': 'ящиков', 'example': 230},
            {'label':'Тара', 'value': 'картон'}]}],
            'facts':{'Имя':'Пётр'},'question':'Когда?'}
        self.assertEqual('НДС, условия, поставки, количество, тара', recognition_terms(schema))
        self.assertIsNone(recognition_terms(None))
        self.assertLessEqual(len(recognition_terms({'fields':[
            {'label':'продукция'+chr(n)} for n in range(ord('а'),ord('я'))]})), 300)

    def test_no_model_no_optimizations(self):
        self.assertEqual(dict(partial=False, qwen=False, piper=False), capabilities())


@unittest.skipUnless(os.environ.get('DUAL_VOICE'), 'Модель Piper не указана')
class Playback(unittest.IsolatedAsyncioTestCase):
    async def test_real_pcm_no_delivery_proof_from_sender(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        dual = Dual(directory/'state.sqlite','owner')
        configure(dual,'campaign','engine',mode='active',plan=True)
        voice = piper_tts(os.environ['DUAL_VOICE'])
        pcm = next(voice.backend.synthesize('Проверьте, пожалуйста.', Event()))
        sink = PCMAnalyzer()
        media = MediaSession('session',sink,SLIN16,supports_flush=False,passthrough=False)
        self.addAsyncCleanup(media.close)
        speed = Speed(dual,'campaign','engine',dict(owner='owner',contact='private',
            attempt='attempt',line='line',session='session'), capabilities(tts=voice))
        self.addCleanup(speed.close)
        self.assertTrue(speed.begin('one'))
        self.assertTrue(speed.final('one',1,'Реплика.',{}))
        self.assertTrue(media.begin('reply',0))
        token = speed.authorize('one','reply',0)
        self.assertTrue(token)

        async def submit(send, data):
            jobs=[]
            if not speed.frame(token,lambda:jobs.append(send(data)),deferred=True):
                return False
            self.assertFalse(speed.receipt(token,'playback_started'))
            await jobs[0]
            self.assertTrue(speed.sent(token))
            return True

        self.assertTrue(await media.sendAudio('reply',0,0,pcm,write=submit))
        self.assertFalse(speed.receipt(token,'playback_done'))
        self.assertTrue(speed.begin('two'))
        self.assertFalse(await media.sendAudio('reply',0,1,pcm,write=submit))
        self.assertFalse(speed.receipt(token,'playback_started'))
        self.assertFalse(speed.receipt(token,'playback_done'))
        self.assertEqual(1, sink.count)
        self.assertEqual(1, speed.counts['first_sent'])
