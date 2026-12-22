"""23 · V-19/V-24. Проверка транспорта PCM, не точности модели."""
import hashlib
from pathlib import Path
import threading
import unittest
import wave


EXPECTED = 'Нет, уточняю. Цена ячменя тринадцать тысяч рублей за тонну.'
QUIET = bytes(640)


def sample():
    with wave.open(str(Path(__file__).with_name('correction_16000.wav')), 'rb') as wav:
        return wav.getparams(), wav.readframes(wav.getnframes())


def frames():
    _, data = sample()
    return [data[i:i + 640].ljust(640, b'\0') for i in range(0, len(data), 640)]


class Recording:
    version = 'GigaAM-v3-test'

    def __init__(self):
        self.inputs = []

    def transcribe(self, pcm):
        self.inputs.append(pcm)
        return EXPECTED


class Stream:
    version = 'stream-test'
    supports_partial = True
    supports_final = True

    def __init__(self, tail=()):
        self.inputs = []
        self.threads = []
        self.pending = []
        self.tail = tail
        self.finishes = 0
        self.ready = False

    def capabilities(self):
        return dict(version=self.version, available=True, partial=True, final=True)

    def feed(self, pcm):
        self.threads.append(threading.get_ident())
        self.inputs.append(pcm)
        result, self.pending = self.pending, []
        return result

    def finish(self):
        self.threads.append(threading.get_ident())
        self.finishes += 1
        return self.tail


class FixtureTest(unittest.TestCase):
    def test_synthetic_pcm(self):
        fmt, data = sample()
        self.assertEqual(fmt[:5], (1, 2, 16000, 67190, 'NONE'))
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         '983497e7028c68562a45277fb9f3598dc7e0b953623cedb4938ace7e6b6704e7')


class AdapterTests(unittest.TestCase):
    def setUp(self):
        from agrobot.speech import GigaAMAdapter, LocalVAD
        self.adapter, self.vad = GigaAMAdapter, LocalVAD

    def test_vad(self):
        vad = self.vad()
        self.assertIs(vad.detect(QUIET), False)
        decisions = [vad.detect(frame) for frame in frames()]
        self.assertTrue(all(type(flag) is bool for flag in decisions))
        self.assertIn(True, decisions)
        for bad in (b'', bytes(638), bytes(642), 'x' * 640):
            with self.subTest(length=len(bad)), self.assertRaises((ValueError, TypeError)):
                self.vad().detect(bad)

    def test_final_only_pcm(self):
        model = Recording()
        adapter = self.adapter(model)
        caps = adapter.capabilities()
        self.assertEqual((caps['available'], caps['version'], caps['partial'], caps['final']),
                         (True, model.version, False, True))
        audio = frames()
        for frame in audio:
            self.assertEqual(list(adapter.feed(frame)), [])
        self.assertEqual(model.inputs, [])
        out = list(adapter.finish())
        self.assertEqual(model.inputs, [b''.join(audio)])
        self.assertEqual([(e['kind'], e['text']) for e in out], [('final', EXPECTED)])

    def test_stream(self):
        final = dict(kind='final', revision=2, text='нет, две')
        partial = dict(kind='partial', revision=1, text='двадцать')
        model = Stream([final.copy()])
        model.pending = [partial.copy()]
        adapter = self.adapter(model)
        self.assertEqual({k: adapter.capabilities()[k] for k in model.capabilities()}, model.capabilities())
        frame = frames()[55]
        self.assertEqual(list(adapter.feed(frame)), [partial])
        self.assertEqual(list(adapter.finish()), [final])
        self.assertEqual((model.inputs, model.finishes), ([frame], 1))

    def test_unavailable_vs_failure(self):
        class Broken(Recording):
            def transcribe(self, pcm):
                self.inputs.append(pcm)
                raise RuntimeError('recognition failed')

        for model in (None, Broken()):
            with self.subTest(model=model):
                adapter = self.adapter(model)
                caps = adapter.capabilities()
                self.assertIs(caps['available'], model is not None)
                self.assertIs(caps['partial'], False)
                self.assertIs(caps['final'], model is not None)
                frame = frames()[55]
                try:
                    result = list(adapter.feed(frame)) + list(adapter.finish())
                except RuntimeError:
                    pass  # An explicit failure is also a valid non-result.
                else:
                    self.assertFalse(any(e['kind'] in ('final', 'partial') for e in result))
                    if model is not None:
                        self.assertTrue(any(e.get('reason') for e in result))
                if model is not None:
                    self.assertEqual(model.inputs, [frame])
