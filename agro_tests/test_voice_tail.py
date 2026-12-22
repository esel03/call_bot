"""Signal invariants independently of model output. Full real recordings: voice12_tail.py."""
from math import sin,pi
from random import Random
from struct import pack
from unittest import TestCase
from agrobot.voice_tail import weak_voice


class Tail(TestCase):
    def test_quiet_voice_not_stationary_noise(self):
        for rate in (8000,16000):
            n=rate//50
            def pcm(values):
                return pack('<'+str(n)+'h',*values)
            rng=Random(81)
            self.assertTrue(weak_voice(pcm(round(72*sin(2*pi*148*i/rate)) for i in range(n)),rate))
            self.assertFalse(weak_voice(pcm([48]*n),rate))
            self.assertFalse(weak_voice(pcm(rng.randint(-96,96) for _ in range(n)),rate))
            self.assertFalse(weak_voice(bytes(n*2),rate))

    def test_invalid_signal(self):
        for row in (None,b'x',bytes(319),bytes(643)):
            self.assertFalse(weak_voice(row))
        self.assertFalse(weak_voice(bytes(960),24000))
