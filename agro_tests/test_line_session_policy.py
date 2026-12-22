"""Pure local configuration checks. No transport, model or call events."""
from dataclasses import replace
from time import monotonic_ns
import unittest
from uuid import uuid4

from agrobot.line_session_policy import LineApproval, LineIdentity, LinePolicy, channel_id


def policy():
    return LinePolicy(voice='Ирина', stt_version='faster-whisper-prefix',
                      llm_model='Qwen3-4B-Q4_K_M', llm_version='Q4_K_M',
                      tts_model='Piper', tts_version='ru_RU-irina-medium',
                      threshold_ms=8000)


def identity():
    session = uuid4().hex
    return LineIdentity(owner_id=uuid4().hex, campaign_id=uuid4().hex, run_id=uuid4().hex,
                        contact_id='1', attempt_id=uuid4().hex, line_id=uuid4().hex,
                        call_id=uuid4().hex, session_id=session, bridge_id=uuid4().hex,
                        media_id='media-' + session, dispatch_id=uuid4().hex,
                        snapshot_id=uuid4().hex, manager_id=uuid4().hex, manager_version=2,
                        config_version=3, plan_version=4, revision=5,
                        reservation_id=uuid4().hex, reservation_version=6, claim_version=7)


class LinePolicyTests(unittest.TestCase):
    def test_silence_bounds(self):
        for threshold in (7000, 10000):
            self.assertEqual(replace(policy(), threshold_ms=threshold).threshold_ms, threshold)
        for threshold in (6999, 10001, 8000.0, False):
            with self.assertRaises(ValueError):
                replace(policy(), threshold_ms=threshold)

    def test_no_unbounded_wait(self):
        for field in ('pause_ms', 'model_timeout_ms', 'playback_timeout_ms'):
            for value in (0, -1, True, 1.0):
                with self.assertRaises(ValueError):
                    replace(policy(), **{field: value})
        with self.assertRaises(ValueError):
            replace(policy(), pause_ms=8000)

    def test_models_must_be_named_and_versioned(self):
        for name in ('voice', 'stt_version', 'llm_version', 'llm_model', 'tts_version', 'tts_model'):
            for invalid in (None, '', '  ', 'a\nb', 1):
                with self.assertRaises(ValueError):
                    replace(policy(), **{name: invalid})

    def test_ari_segment_cannot_change_resource(self):
        for name in ('.', '..', 'a/b', '/channels', 'a%2fb', 'a?b', 'a#b', 'a\nb', 'x' * 129):
            with self.assertRaises(ValueError):
                channel_id(name)
        self.assertEqual(channel_id('agrobot.17-2'), 'agrobot.17-2')

    def test_session_and_media_must_be_paired(self):
        who = identity()
        for change in (dict(session_id=uuid4().hex), dict(media_id=who.line_id),
                       dict(line_id=who.media_id), dict(bridge_id='..')):
            with self.assertRaises(ValueError):
                replace(who, **change)

    def test_boolean_versions_are_rejected(self):
        for field in ('manager_version', 'config_version', 'revision', 'plan_version',
                      'reservation_version', 'claim_version'):
            with self.assertRaises(ValueError):
                replace(identity(), **{field: True})

    def test_validity_ends_at_deadline(self):
        who, settings = identity(), policy()
        boundary = monotonic_ns() // 1_000_000
        rules = LineApproval(who, settings, boundary, True, True, True, True, True)
        self.assertTrue(rules.permits(who, settings, boundary - 1))
        self.assertFalse(rules.permits(who, settings, boundary))
        self.assertFalse(rules.permits(who, settings, boundary + 1))

    def test_every_permission_is_required(self):
        who, settings = identity(), policy()
        now = monotonic_ns() // 1_000_000
        rules = LineApproval(who, settings, now + 100, True, True, True, True, True)
        for flag in ('recording_allowed', 'speech_allowed', 'hangup_allowed', 'supports_flush',
                     'local_processing'):
            for value in (False, None, 1):
                self.assertFalse(replace(rules, **{flag: value}).permits(who, settings, now))

    def test_not_portable_across_profiles_calls_or_versions(self):
        who, settings = identity(), policy()
        now = monotonic_ns() // 1_000_000
        rules = LineApproval(who, settings, now + 100, True, True, True, True, True)
        for field in ('owner_id', 'campaign_id', 'manager_id', 'attempt_id', 'call_id', 'line_id',
                      'bridge_id', 'snapshot_id', 'dispatch_id', 'reservation_id'):
            self.assertFalse(rules.permits(replace(who, **{field: uuid4().hex}), settings, now))
        self.assertFalse(rules.permits(replace(who, claim_version=8), settings, now))
        self.assertFalse(rules.permits(who, replace(settings, voice='Дмитрий'), now))
        self.assertFalse(rules.permits(who, replace(settings, threshold_ms=7000), now))
