"""Показ и заключение требуют самостоятельных, неизменных свидетельств."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.release_contract import LOCK, sha
from agrobot.release_demo import STEPS, demonstration, trace_rows
from agrobot.release_evidence import FAIL, OK, OPEN, artifact, combine, decode, mark, same_json
from agrobot.release_matrix import scenarios


class FinalEvidence(unittest.TestCase):
    def test_demo_order_and_probe_bindings(self):
        setup, agro, rental, parallel = STEPS
        self.assertLess(setup.index('UI.AC-F-20.profile'), setup.index('UI.AC-F-03.csv'))
        self.assertLess(agro.index('UI.AC-F-16.E19'), agro.index('UI.AC-F-06.E20'))
        self.assertLess(agro.index('UI.AC-F-06.E20'), agro.index('UI.AC-F-07.ban'))
        self.assertIn('R.AC-F-12.replace', agro)
        self.assertIn('R.VA-08.rental', rental)
        self.assertTrue({'L.AC-F-19.dual', 'L.AC-MP-19.pause', 'UI.NТ4.cancel'} <= set(parallel))
        cases = scenarios()
        for step in STEPS:
            self.assertTrue(set(step) <= cases.keys())

    def test_empty_trace_and_absent_repeat_do_not_count(self):
        revision = sha(LOCK.encode())
        with self.assertRaises(ValueError):
            trace_rows(b'', revision)
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for _ in range(2):
                self.assertEqual(demonstration(root, revision, {}), dict(status=OPEN, files=[]))
            self.assertEqual(list(root.iterdir()), [])

    def test_primary_artifact_rechecked_on_every_read(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            mark(root, 'start', sha(LOCK.encode()))
            path = root / 'start.json'
            original = path.read_bytes()
            ref = dict(file=path.name, sha256=sha(original))
            self.assertEqual(artifact(root, ref), original)
            with path.open('ab') as stream:
                stream.write(b'\n')
            with self.assertRaisesRegex(ValueError, 'artifact digest'):
                artifact(root, ref)

    def test_missing_evidence_never_becomes_a_pass(self):
        self.assertEqual(combine([]), OPEN)
        self.assertEqual(combine([OK, OK]), OK)
        self.assertEqual(combine([OK, OPEN, OK]), OPEN)
        self.assertEqual(combine([OK, 'unknown']), OPEN)

    def test_violation_is_not_averaged_or_erased_by_missing_evidence(self):
        for states in ([FAIL, OK, OPEN], [OPEN, OK, FAIL], [OK, FAIL, OK]):
            self.assertEqual(combine(states), FAIL)

    def test_json_identity_preserves_boolean_zero_and_null(self):
        self.assertFalse(same_json({'a': [True]}, {'a': [1]}))
        self.assertFalse(same_json({'b': [0]}, {'b': [False]}))
        self.assertFalse(same_json(None, ''))
        self.assertTrue(same_json({'a': 1, 'b': 0}, {'b': 0, 'a': 1}))
        for raw in (b'{"status":1,"status":0}', b'[NaN]', b'[-Infinity]'):
            with self.assertRaises(ValueError):
                decode(raw)

    def test_reference_cannot_escape_evidence_folder(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            mark(root, 'start', sha(LOCK.encode()))
            digest = sha((root / 'start.json').read_bytes())
            with self.assertRaises(ValueError):
                artifact(root / 'reports', dict(file='../start.json', sha256=digest))
            with self.assertRaises(ValueError):
                artifact(root, dict(file='start.json', sha256=digest, url='elsewhere'))
