"""Run with python -B -m unittest containers.voice.test_models. No GPU or network."""

import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from containers.voice import load_studio, studio_options


class ModelChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = Path(__file__).with_name("models.sha256").read_text()
        self.names = [line.split()[1] for line in self.manifest.splitlines()]

    def fixtures(self):
        rows = []
        for name in self.names:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            data = name.encode()
            path.write_bytes(data)
            rows.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
        return "\n".join(rows)

    def test_missing_before_native_imports(self):
        with self.assertRaisesRegex(ValueError, "Missing"):
            load_studio(self.root)

    def test_wrong_gguf_before_native_imports(self):
        self.fixtures()
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch: Qwen3-4B"):
            load_studio(self.root)

    def test_link_not_followed(self):
        self.fixtures()
        link = self.root / "voices/ru_RU-irina-medium.onnx.json"
        link.unlink()
        link.symlink_to("ru_RU-dmitri-medium.onnx.json")
        with self.assertRaisesRegex(ValueError, "linked"):
            studio_options(self.root)

    def test_unverified_whisper_file(self):
        self.fixtures()
        (self.root / "whisper-large-v3/extra.json").touch()
        with self.assertRaisesRegex(ValueError, "Unexpected Whisper file"):
            studio_options(self.root)

    def test_fixture_parameters_and_corruption(self):
        with patch.object(Path, "read_text", return_value=self.fixtures()):
            opts = studio_options(self.root)
            self.assertEqual(opts["asr_workers"], 2)
            self.assertEqual(opts["qwen_path"].name, "Qwen3-4B-Q4_K_M.gguf")
            self.assertEqual(opts["whisper_path"].name, "whisper-large-v3")
            self.assertEqual(set(opts["voices"]), {"Ирина", "Дмитрий"})
            for name in self.names:
                with self.subTest(path=name):
                    path = self.root / name
                    path.write_bytes(b"corrupt")
                    with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                        studio_options(self.root)
                    path.write_bytes(name.encode())
