"""Проверка договорённостей о фактических доказательствах, без вызова провайдеров."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.data_policy import filter_outbound
from agrobot.release_contract import LOCK, sha
from agrobot.release_evidence import current, decode, issue, rights
from agrobot.release_matrix import scenarios
from agrobot.release_probes import audio, ms, rest


class ExternalAuthority(unittest.TestCase):
    def test_selected_route_without_permission_never_issues(self):
        cases = scenarios()
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for key in ('R.AC-F-12.replace', 'cloud.VТ2.synthetic', 'models.VA-02.stt',
                        'audio-T.AC-MP-18.solo', 'audio-L.AC-MP-18.dual'):
                case = cases[key]
                with self.subTest(key=key), self.assertRaises(ValueError):
                    issue(root, key, case, sha(LOCK.encode()), None, case['route'], {})
            self.assertEqual(list(root.iterdir()), [])

    def test_expired_rest_approval_cannot_be_retried(self):
        revision = sha(LOCK.encode())
        scenario_id = 'R.AC-F-12.retry'
        case = scenarios()[scenario_id]
        now = current().isoformat()
        approval = dict(case=scenario_id, build_id=revision, operator='qa', approval_id='expired',
                        enabled=True, revoked=False, real_data=False, issued_at=now,
                        expires_at=now, rights=rights('R', 'retry'))
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for _ in range(2):
                with self.assertRaises(ValueError):
                    issue(root, scenario_id, case, revision, approval, 'R', {})
                self.assertEqual(list(root.iterdir()), [])

    def test_closed_egress_drops_data(self):
        for mode in ('LOCAL_ONLY', 'CLOUD_SYNTHETIC', 'CLOUD_FILTERED'):
            decision = filter_outbound(mode, 'dialog_plan', {}, permissions={}, provenance={})
            self.assertFalse(decision['allowed'])
            self.assertEqual(decision['payload'], {})

    def test_duration_accepts_zero_and_rejects_booleans(self):
        self.assertEqual(ms(0), 0)
        for value in (False, None, -1, '500'):
            with self.assertRaises(ValueError):
                ms(value)

    def test_rest_matrix_has_both_operations_and_hangup_states(self):
        expected = {f'R.AC-F-11.{op}-{delay}-{state}' for op in ('read', 'write')
                    for delay in ('990', '1000', '1010', '2990', '3000', '3010', 'lost')
                    for state in ('active', 'ended')}
        self.assertEqual({key for key in scenarios() if key.startswith('R.AC-F-11.')}, expected)

    def test_journal_is_required_for_replacement_and_retry(self):
        cases = scenarios()
        for variant in ('replace', 'decline', 'no-id', 'retry'):
            with self.assertRaises(ValueError):
                rest(cases['R.AC-F-12.' + variant], {}, {})
        with self.assertRaises(ValueError):
            decode(b'{"egress":1,"egress":0}')

    def test_each_audio_mode_needs_its_own_measurements(self):
        cases = scenarios()
        required = {f'audio-{route}.AC-MP-18.{mode}' for route in ('T', 'L')
                    for mode in ('solo', 'contacts', 'campaigns', 'dual')}
        self.assertEqual(required, {key for key in cases if '.AC-MP-18.' in key})
        for key in required:
            case = cases[key]
            with self.assertRaises(ValueError):
                audio({'mode': case['variant']}, case['variant'], case['route'] == 'audio-L')
