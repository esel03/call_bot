"""One 20 ms chan_websocket slin16 frame on the little-endian stand."""

import struct
from dataclasses import dataclass, fields


class AudioFrameError(ValueError):
    """The format or frame is incompatible with the control profile."""


@dataclass(frozen=True, slots=True)
class AudioFormat:
    codec: str
    sample_rate: int
    sample_width_bits: int
    channels: int
    frame_ms: int
    byte_order: str


SLIN16 = AudioFormat('pcm_s16', 16000, 16, 1, 20, 'little')
_SAMPLE_COUNT = SLIN16.sample_rate * SLIN16.frame_ms // 1000
_FRAME = struct.Struct(f'<{_SAMPLE_COUNT}h')
FRAME_BYTES = _FRAME.size


def validate_format(fmt: AudioFormat) -> None:
    if type(fmt) is not AudioFormat:
        raise AudioFrameError('fmt must be an AudioFormat')
    for field in fields(SLIN16):
        expected = getattr(SLIN16, field.name)
        actual = getattr(fmt, field.name)
        if type(actual) is not type(expected) or actual != expected:
            raise AudioFrameError(f'Unsupported {field.name}')


def decode_frame(payload: bytes, fmt: AudioFormat) -> tuple[int, ...]:
    validate_format(fmt)
    if type(payload) is not bytes or len(payload) != FRAME_BYTES:
        raise AudioFrameError(f'payload must be bytes of length {FRAME_BYTES}')
    return _FRAME.unpack(payload)


def encode_frame(samples: tuple[int, ...], fmt: AudioFormat) -> bytes:
    validate_format(fmt)
    if type(samples) is not tuple or len(samples) != _SAMPLE_COUNT:
        raise AudioFrameError(f'samples must be a tuple of length {_SAMPLE_COUNT}')
    for sample in samples:
        if type(sample) is not int or not -32768 <= sample <= 32767:
            raise AudioFrameError('Each sample must be a signed 16-bit integer')
    return _FRAME.pack(*samples)


def pcm_frames(data):
    if type(data) is not bytes or not data or len(data) % FRAME_BYTES:
        raise ValueError('invalid cached PCM')
    for start in range(0, len(data), FRAME_BYTES):
        yield decode_frame(data[start:start+FRAME_BYTES], SLIN16)
