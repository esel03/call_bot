"""Offline model checks for the optional Agrobot LocalStudio profile."""

import hashlib
from pathlib import Path

_QWEN = "Qwen3-4B-Q4_K_M.gguf"
_VOICES = {"Дмитрий": "voices/ru_RU-dmitri-medium.onnx",
           "Ирина": "voices/ru_RU-irina-medium.onnx"}
_WHISPER = {"model.bin", "config.json", "tokenizer.json",
            "preprocessor_config.json", "vocabulary.json"}


def studio_options(directory):
    """Check all artifacts before importing any native inference library."""
    root = Path(directory)
    if not root.is_dir() or root.is_symlink():
        raise ValueError(f"Expected a local model directory without symlinks: {root}")
    root = root.resolve(strict=True)
    manifest = Path(__file__).with_name("models.sha256")
    expected = {}
    for line in manifest.read_text(encoding="ascii").splitlines():
        digest, name = line.split()
        if name in expected:
            raise ValueError(f"Duplicate model entry: {name}")
        expected[name] = digest

    required = {_QWEN, *_VOICES.values()}
    required.update(path + ".json" for path in _VOICES.values())
    required.update("whisper-large-v3/" + name for name in _WHISPER)
    if set(expected) != required:
        raise ValueError("Invalid model manifest")
    for name in expected:
        path = root / name
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"Missing, linked or invalid model file: {name}")

    # Whisper receives a directory. Reject any unverified auxiliary files.
    whisper = root / "whisper-large-v3"
    for path in whisper.iterdir():
        if path.relative_to(root).as_posix() not in expected:
            raise ValueError(f"Unexpected Whisper file: {path.name}")
    for name, digest in expected.items():
        with (root / name).open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != digest:
            raise ValueError(f"SHA-256 mismatch: {name}")

    return {
        "qwen_path": root / _QWEN,
        "whisper_path": whisper,
        "voices": {name: root / path for name, path in _VOICES.items()},
        "asr_workers": 2,
    }


def load_studio(directory="/models"):
    options = studio_options(directory)
    from agrobot.api_studio import LocalStudio

    studio = LocalStudio(**options)
    caps = studio.capabilities()
    if (not all(caps[k] for k in ("asr", "llm", "tts"))
            or set(caps["voices"]) != set(options["voices"])
            or caps["asr_workers"] != options["asr_workers"]
            or caps["operations"] or caps["dial"]):
        raise RuntimeError("Unexpected LocalStudio capabilities")
    return studio
