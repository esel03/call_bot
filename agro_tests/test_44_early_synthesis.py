import unittest

from agrobot.early_synthesis import EarlySynthesis
from agrobot.interruption_target import PlaybackKey


class EarlyTests(unittest.TestCase):
    def test_stability_final_only_and_live_priority(self):
        caps = dict(available=True, partial=True, final=True)
        partial = dict(kind='partial', revision=1, session_id='a', attempt_id='attempt', line_id='line',
                       turn_id='turn', playback_epoch=0, text='двадцать тонн')
        meaning = dict(meaning='volume', negated=False, numbers=[20], units=['т'], address='lot/1',
                       question='volume', rights=['read'], voice='A')
        phrase = 'Двадцать тонн, верно?'
        for cache, features in [(EarlySynthesis(), caps), (EarlySynthesis(enabled=True), dict(caps, partial=False))]:
            for revision in (1, 2):
                self.assertIsNone(cache.observe(dict(partial, revision=revision), meaning, phrase, capabilities=features))
            self.assertIsNone(cache.stats()['discard_percent'])
        cache = EarlySynthesis(enabled=True)
        self.assertIsNone(cache.observe(partial, meaning, phrase, capabilities=caps))
        self.assertIsNone(cache.observe(partial, meaning, phrase, capabilities=caps))
        second = dict(partial, revision=2)
        self.assertTrue(cache.observe(second, meaning, phrase, capabilities=caps))
        self.assertIsNone(cache.consume(second, meaning, phrase, PlaybackKey('a', 'turn', 'response', 0)))
        with cache.live():
            self.assertFalse(cache.stats()['pending'])
            self.assertIsNone(cache.observe(dict(second, revision=3), meaning, phrase, capabilities=caps))
        self.assertEqual(cache.stats()['discard_percent'], 100)
        self.assertEqual(cache.stats()['created'], 1)

    def test_revision_invalidates_whole_private_candidate(self):
        caps = dict(available=True, partial=True, final=True)
        event = dict(kind='partial', session_id='a', attempt_id='b', line_id='c', turn_id='d',
                     playback_epoch=0, text='две тонны')
        context = dict(meaning='quantity', negated=False, numbers=[2], units=['т'],
                       question='q', address='lot/1', rights=['read'], voice='A')
        for change in (dict(numbers=[20]), dict(negated=True), dict(units=['кг']), dict(meaning='price'),
                       dict(question='q2'), dict(address='lot/2'), dict(rights=[]), dict(voice='B'), {}):
            cache = EarlySynthesis(enabled=True)
            for revision in (1, 2):
                cache.observe(dict(event, revision=revision), context, 'Уточните', capabilities=caps)
            self.assertTrue(cache.stats()['pending'])
            revised = dict(event, revision=3, playback_epoch=0 if change else 1)
            cache.observe(revised, dict(context, **change), 'Уточните', capabilities=caps)
            self.assertFalse(cache.stats()['pending'])
            self.assertEqual(cache.stats()['discarded'], 1)
            cache.observe(dict(revised, kind='final'), context, 'Уточните', capabilities=caps)
            cache.observe(dict(revised, revision=4), context, 'Уточните', capabilities=caps)
            self.assertEqual(cache.stats()['created'], 1)
