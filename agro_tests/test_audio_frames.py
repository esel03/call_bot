"""21c–d: independent signed PCM vectors, no gateway or model."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier


PROFILE = dict(codec='pcm_s16', sample_rate=16000, sample_width_bits=16,
               channels=1, frame_ms=20, byte_order='little')
A = ((-32768, -1, 0, 1, 32767) * 64,
     bytes.fromhex('00 80 ff ff 00 00 01 00 ff 7f') * 64)
RAMP = tuple(-30000 + 187 * i for i in range(320))
B = (RAMP, b''.join(n.to_bytes(2, 'little', signed=True) for n in RAMP))
SILENCE = ((0,) * 320, bytes(640))


class AudioFrameTests(unittest.TestCase):
    def setUp(self):
        import agrobot.audio_frames as audio
        self.audio = audio
        self.fmt = audio.AudioFormat(**PROFILE)
        self.assertTrue(issubclass(audio.AudioFrameError, ValueError))

    def reject(self, function, *args):
        with self.assertRaisesRegex(self.audio.AudioFrameError, r'\S'):
            function(*args)

    def test_signed_little_endian(self):
        self.audio.validate_format(self.fmt)
        for samples, payload in (A, B, SILENCE):
            with self.subTest(first=samples[0]):
                decoded = self.audio.decode_frame(payload, self.fmt)
                encoded = self.audio.encode_frame(samples, self.fmt)
                self.assertIs(type(decoded), tuple)
                self.assertTrue(all(type(n) is int for n in decoded))
                self.assertIs(type(encoded), bytes)
                self.assertEqual(decoded, samples)
                self.assertEqual(encoded, payload)
                self.assertEqual(self.audio.decode_frame(encoded, self.fmt), samples)
                self.assertEqual(self.audio.encode_frame(decoded, self.fmt), payload)

    def test_single_profile_mismatch(self):
        cases = dict(codec=('alaw', 'L16', b'pcm_s16'), sample_rate=(8000, 16000.0, '16000'),
                     sample_width_bits=(8, 16.0, '16'), channels=(2, True, 1.0, '1'),
                     frame_ms=(10, 20.0, '20'), byte_order=('big', b'little'))
        for field, variants in cases.items():
            for value in variants:
                for name, args in (('validate_format', ()), ('decode_frame', (A[1],)),
                                   ('encode_frame', (A[0],))):
                    with self.subTest(field=field, value=value, function=name):
                        fmt = self.audio.AudioFormat(**{**PROFILE, field: value})
                        self.reject(getattr(self.audio, name), *args, fmt)

    def test_frame_boundaries(self):
        for name, data, sizes, expected in (
                ('decode_frame', A[1], (0, 1, 638, 639, 641, 642, 1280), A[0]),
                ('encode_frame', B[0], (0, 1, 319, 321, 640), B[1])):
            for size in sizes:
                with self.subTest(function=name, size=size):
                    fn = getattr(self.audio, name)
                    self.reject(fn, (data * 2)[:size], self.fmt)
                    self.assertEqual(fn(data, self.fmt), expected)
        for data in (None, 'x' * 640, tuple(A[1])):
            with self.subTest(payload=type(data)):
                self.reject(self.audio.decode_frame, data, self.fmt)

    def test_sample_range_and_type(self):
        for value in (-32769, 32768, 0.0, 1.25, True, False, '1', None):
            for index in (0, 160, 319):
                with self.subTest(value=value, index=index):
                    samples = RAMP[:index] + (value,) + RAMP[index + 1:]
                    self.reject(self.audio.encode_frame, samples, self.fmt)

    def test_parallel_streams(self):
        def run(gate, direction, frame):
            fn = getattr(self.audio, direction + '_frame')
            data = frame[1] if direction == 'decode' else frame[0]
            results = []
            for _ in range(8):
                gate.wait()
                results.append(fn(data, self.fmt))
            return results

        with ThreadPoolExecutor(max_workers=2) as pool:
            for frames in ((A, B), (B, A)):
                for pair in (('decode', 'encode'), ('encode', 'decode'),
                             ('decode', 'decode'), ('encode', 'encode')):
                    with self.subTest(first=frames[0][0][0], directions=pair):
                        gate = Barrier(2, timeout=5)
                        jobs = [(pool.submit(run, gate, direction, frame),
                                 frame[0] if direction == 'decode' else frame[1])
                                for direction, frame in zip(pair, frames)]
                        for job, expected in jobs:
                            self.assertEqual(job.result(), [expected] * 8)
