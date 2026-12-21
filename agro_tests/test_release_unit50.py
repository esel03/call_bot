"""До проверки полномочий нет запроса даже в журнале выделенной пробы."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.release_contract import LOCK, sha
from agrobot.release_evidence import issue, rights
from agrobot.release_matrix import scenarios
from agrobot.release_probes import carrier, overlap


class LineAuthority(unittest.TestCase):
    def test_excluded_provider_with_separators(self):
        carrier('Private SIP')
        for name in ('MTS Exolve', 'mts E-X.O_L V E', 'МТС Экзолв', 'МТС ЭКСОЛВ', '---'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                carrier(name)

    def test_echo_does_not_inherit_public_or_model_rights(self):
        base = {'synthetic', 'materials', 'private_sip'}
        self.assertEqual(set(rights('T', 'models')), base | {'local_models', 'recording'})
        for variant in ('echo', 'media'):
            self.assertEqual(set(rights('T', variant)), base)

    def test_dual_needs_two_independent_calls(self):
        for calls in ([], [{}]):
            with self.assertRaises(ValueError):
                overlap(calls, 'dual', True)
        self.assertEqual(set(rights('L', 'dual')),
                         {'line', 'did', 'recipient', 'synthetic', 'materials', 'recording', 'local_models'})

    def test_missing_or_incompatible_route_does_not_issue(self):
        cases = scenarios()
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for key, other in [('T.AC-F-04.echo', 'L'), ('L.AC-F-19.dual', 'T')]:
                for selected in (None, other):
                    with self.assertRaisesRegex(ValueError, 'route disabled'):
                        issue(root, key, cases[key], sha(LOCK.encode()), None, selected, {})
            self.assertEqual(list(root.iterdir()), [])

    def test_explicit_route_without_approval_is_insufficient(self):
        key = 'L.AC-F-04.sip'
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                issue(root, key, scenarios()[key], sha(LOCK.encode()), None, 'L', {})
            self.assertEqual(list(root.iterdir()), [])

    def test_mismatched_case_cannot_borrow_a_grant(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                issue(root, 'L.AC-F-04.sip', scenarios()['L.AC-F-04.api'], sha(LOCK.encode()), None, 'L', {})
            self.assertEqual(list(root.iterdir()), [])

    def test_missing_audio_is_never_an_overlap(self):
        with self.assertRaises(ValueError):
            overlap([], 'contacts', False)
        cases = scenarios()
        self.assertTrue({'T.AC-MP-04.two-contacts', 'T.AC-MP-05.two-campaigns',
                         'L.AC-F-19.dual', 'L.AC-MP-19.pause'} <= cases.keys())
