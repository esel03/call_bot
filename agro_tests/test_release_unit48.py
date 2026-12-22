"""Локальная идентичность сборки и фактические метки времени."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.release_contract import LOCK, QA_LOCK, MODEL_LOCK, SAFE, manifest, sha, PYTHON
from agrobot.release_evidence import calendar, mark


class BuildContract(unittest.TestCase):
    def test_stable_inventory_is_sensitive_to_each_asset(self):
        parts = {'index.html': b'<main></main>', 'style.css': b'main {}', 'app.js': b'const a = 0'}
        first = manifest(parts)
        self.assertEqual(first, manifest(dict(reversed(parts.items()))))
        for key in parts:
            changed = manifest({**parts, key: parts[key] + b'\n'})
            self.assertNotEqual(first['build_id'], changed['build_id'])
            self.assertEqual([k for k in parts if first['files'][k] != changed['files'][k]], [key])

    def test_path_is_part_of_build_identity(self):
        self.assertNotEqual(manifest({'a.py': b'pass'}), manifest({'b.py': b'pass'}))
        self.assertEqual(manifest({'a.py': b'pass'})['files']['a.py'], sha(b'pass'))

    def test_locked_runtime_has_no_browser_or_inference_requirement(self):
        self.assertEqual(PYTHON, (3, 11, 17))
        groups = []
        for lock in (LOCK, QA_LOCK, MODEL_LOCK):
            names = set()
            for item in lock.splitlines():
                self.assertRegex(item, r'^[a-z0-9-]+==\d+(?:\.\d+)+$')
                self.assertNotIn(item.partition('==')[0], names)
                names.add(item.partition('==')[0])
            self.assertTrue(names)
            groups.append(names)
        core, qa, models = groups
        self.assertTrue({'fastapi', 'uvicorn', 'phonenumberslite'} <= core)
        self.assertIn('playwright', qa)
        self.assertTrue({'onnxruntime', 'piper-tts', 'faster-whisper', 'llama-cpp-python'} <= models)
        self.assertFalse(core & (qa | models) or qa & models)

    def test_no_external_authority_in_example(self):
        self.assertEqual((SAFE['host'], SAFE['cloud'], SAFE['workers']), ('127.0.0.1', 'LOCAL_ONLY', 1))
        self.assertEqual(SAFE['permissions'], [])
        self.assertIs(SAFE['external_route'], False)
        self.assertIs(SAFE['stand']['external_route'], False)
        self.assertIs(SAFE['adr003'], False)

    def test_submission_cannot_precede_start(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                mark(root, 'submitted', sha(LOCK.encode()))
            self.assertEqual(list(root.iterdir()), [])

    def test_start_is_exclusive_and_is_not_a_submission(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            revision = sha(LOCK.encode())
            mark(root, 'start', revision)
            with self.assertRaises(FileExistsError):
                mark(root, 'start', revision)
            with self.assertRaises(ValueError):
                calendar(root, revision)
            self.assertFalse((root / 'submitted.json').exists())

    def test_local_ledger_detects_replaced_start(self):
        with TemporaryDirectory() as tmp:
            folder, revision = Path(tmp), sha(MODEL_LOCK.encode())
            mark(folder, 'start', revision)
            recorded = mark(folder, 'submitted', revision)
            self.assertEqual(calendar(folder, revision)['start_sha256'], recorded['start_sha256'])
            with self.assertRaises(ValueError):
                calendar(folder, sha(LOCK.encode()))
            with (folder / 'start.json').open('ab') as stream:
                stream.write(b'\n')
            with self.assertRaises(ValueError):
                calendar(folder, revision)
