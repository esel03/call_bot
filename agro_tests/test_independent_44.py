import unittest

from agrobot.early_synthesis import EarlySynthesis, RunSamples, _signature, compare
from agrobot.interruption_target import PlaybackKey
from agrobot.series import Series


class PrivateSpeech(unittest.TestCase):
    def test_base_never_opens_slot(self):
        cache = EarlySynthesis()
        self.assertIs(cache.stats()['enabled'], False)
        self.assertIsNone(cache.observe({}, {}, '', capabilities={}))
        self.assertEqual(cache.stats()['events'], [])
        self.assertIsNone(cache.stats()['discard_percent'])
        with self.assertRaises(ValueError):
            EarlySynthesis(enabled=1)

    def test_partial_without_backend_cannot_reach_playback(self):
        cache = EarlySynthesis(enabled=True)
        caps = {}  # No capability declaration, so the speculative path must remain closed.
        target = PlaybackKey('s', 'turn', 'response', 0)
        address = dict(session_id='s', attempt_id='a', line_id='line', turn_id='turn')
        for revision in (1, 2):
            partial = dict(address, kind='partial', revision=revision, playback_epoch=0)
            self.assertIsNone(cache.observe(partial, {}, '', capabilities=caps))
            self.assertIsNone(cache.consume(partial, {}, '', target))
        self.assertEqual(cache.stats()['created'], 0)
        self.assertFalse(cache.stats()['pending'])

    def test_signature_includes_context_not_only_words(self):
        source = dict(text='пять тонн', revision=1, playback_epoch=0)
        fields = dict(meaning='объём', negated=False, numbers=[5], units=['т'],
                      address='C1', rights=['read'], question='масса', voice='A')
        phrase = 'Уточните объём.'
        key = _signature(source, fields, phrase)
        self.assertEqual(key, _signature(dict(source, revision=2), fields, phrase))
        self.assertNotEqual(key, _signature(dict(source, playback_epoch=1), fields, phrase))
        for name, value in [('meaning', 'цена'), ('negated', True), ('numbers', [50]),
                            ('numbers', ['5']), ('units', ['кг']), ('address', 'C2'),
                            ('rights', ['write']), ('question', 'цена'), ('voice', 'B')]:
            self.assertNotEqual(key, _signature(source, dict(fields, **{name: value}), phrase), name)
        with self.assertRaises(ValueError):
            _signature(source, dict(fields, negated=0), phrase)

    def test_nested_live_priority_survives_inner_exit(self):
        cache = EarlySynthesis(enabled=True)
        with cache.live():
            with cache.live():
                cache.cancel('other')
            self.assertTrue(cache.stats()['live_active'])
            self.assertFalse(cache.stats()['pending'])
        self.assertFalse(cache.stats()['pending'])
        self.assertEqual(cache.stats()['events'], [])
        self.assertIsNone(cache.stats()['discard_percent'])

    def test_no_resource_comparison_without_samples(self):
        base = Series('Т', 'single', {})
        early = Series('Т', 'single', {}, variant='early')
        cache = EarlySynthesis(enabled=True)
        with self.assertRaises(ValueError):
            RunSamples(base, cache)
        self.assertEqual(base.data['marks'], [])
        with self.assertRaises(ValueError):
            RunSamples(early, cache).finish()
        self.assertNotIn('resources', early.data)
        with self.assertRaises(ValueError):
            compare(base.data, early.data)
