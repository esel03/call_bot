"""Local-only model bindings for the isolated voice experiment. Load before RX."""
import asyncio
from hashlib import file_digest
from io import BytesIO
from pathlib import Path
from threading import Lock
from time import monotonic_ns
import wave

from .audio_buffers import require_int
from .audio_frames import FRAME_BYTES, SLIN16, decode_frame
from .local_dialogue import LocalTTS
from .speech import LocalVAD


class PCMAnalyzer:
    """In-process raw PCM input and energy meter for MediaSession, no gateway.

    Input is demand-driven so offline recognition can be slower than real time.
    No playback acknowledgements, telephony control messages or audio storage.
    """
    def __init__(self):
        self._input = asyncio.Queue(maxsize=1)
        self._vad = LocalVAD()
        self.count = self.voiced = 0
        self.first_ns = self.last_ns = None

    async def write_frame(self, pcm):
        decode_frame(pcm, SLIN16)
        await self._input.put(pcm)
        await self._input.join()

    async def recv(self):
        packet = await self._input.get()
        self._input.task_done()
        if packet is None:
            raise EOFError
        return packet

    async def send_bytes(self, data):
        voiced = self._vad.detect(data)
        self.last_ns = monotonic_ns()
        if not self.count:
            self.first_ns = self.last_ns
        self.count += 1
        self.voiced += int(voiced)

    async def close(self):
        if self._input.empty():
            self._input.put_nowait(None)


def _digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


class _Piper:
    def __init__(self, path, *, private=False, length_scale=None):
        from piper_tts import PiperVoice
        if length_scale is not None and (type(length_scale) not in (int,float) or not .5 <= length_scale <= 2):
            raise ValueError('invalid voice length scale')
        self.length_scale = None if length_scale is None else float(length_scale)
        path = Path(path).resolve(strict=True)
        config = Path(str(path) + '.json')
        self.version = _digest(path) + ':' + _digest(config)
        if self.length_scale is not None:
            self.version += ':length=' + str(self.length_scale)
        self.path = path
        self.reserve_lock, self.reserve = Lock(), None
        if private:
            from .line_piper import load_private
            self.voice = load_private(path)
        else:
            self.voice = PiperVoice.load(str(path))
        self.lock = Lock()
        self.calls = 0

    def capabilities(self):
        return dict(available=True, model='Piper', version=self.version,
                    mode='whole_phrase', free_synthesis=True)

    def parameters(self):
        opts = dict(noise_scale=0.0, noise_w_scale=0.0, sentence_silence=0.25)
        if self.length_scale is not None:
            opts['length_scale'] = self.length_scale
        return opts

    def synthesize(self, text, stop):
        import numpy as np
        # Piper's whole-phrase call is not a streaming or interruptible kernel.
        # Never charge its cancellation request as a worker exit.
        while not stop.is_set():
            if self.lock.acquire(timeout=.02):
                break
        else:
            return
        try:
            if stop.is_set():
                return
            wav = BytesIO()
            with wave.open(wav, 'wb') as target:
                self.calls += 1
                from piper_tts.config import SynthesisConfig
                self.voice.synthesize_wav(text, target, syn_config=SynthesisConfig(**self.parameters()))
        finally:
            self.lock.release()
        if stop.is_set():
            return
        wav.seek(0)
        with wave.open(wav, 'rb') as source:
            if source.getnchannels() != 1 or source.getsampwidth() != 2:
                raise ValueError('expected mono signed PCM16')
            samples = np.frombuffer(source.readframes(source.getnframes()), dtype='<i2')
            rate = source.getframerate()
        if not samples.size or rate <= 0:
            raise ValueError('empty Piper audio')
        if rate != SLIN16.sample_rate:
            positions = np.arange(0, samples.size, rate / SLIN16.sample_rate)
            samples = np.interp(positions, np.arange(samples.size), samples).round().astype('<i2')
        raw = samples.tobytes()
        for start in range(0, len(raw), FRAME_BYTES):
            if stop.is_set():
                return
            yield decode_frame(raw[start:start + FRAME_BYTES].ljust(FRAME_BYTES, b'\0'), SLIN16)


def piper_tts(path, *, length_scale=None):
    """Each call loads its own model. Call twice only in an enabled run."""
    return LocalTTS(_Piper(path, length_scale=length_scale))


class WhisperPrefixes:
    """Decode growing, distinct PCM prefixes. Never replay a transcript as a revision.

    Per session, behind GigaAMAdapter. The normal pause gate still applies;
    ready requires decoded speech in this turn. finish re-decodes all audio.
    Set prefix_frames=None for batch-only recognition with an explicit input
    boundary (the offline reader calls end_input on its last real packet).
    """
    def __init__(self, path, *, device='cpu', prefix_frames=20, max_frames=1500, finite=False):
        if device not in ('cpu', 'cuda') or type(finite) is not bool:
            raise ValueError('recognizer configuration')
        if prefix_frames is not None:
            require_int(prefix_frames, 'prefix_frames', 1)
        require_int(max_frames, 'max_frames', 1)
        path = Path(path).resolve(strict=True)
        if not all((path / name).is_file() for name in ('model.bin', 'config.json', 'tokenizer.json')):
            raise ValueError('local Whisper bundle required')
        from faster_whisper import WhisperModel
        self._model = WhisperModel(str(path), device=device, local_files_only=True,
                                   compute_type='float16' if device == 'cuda' else 'int8')
        self._step = prefix_frames
        self._limit = max_frames
        self._finite = finite
        self._reset()

    def _reset(self):
        self._pcm = bytearray()
        self._revision = 0
        self._ended = self.ready = False

    def capabilities(self):
        return dict(available=True, partial=self._step is not None, final=True,
                    version='faster-whisper-prefix')

    def end_input(self):
        """A known finite recording boundary, not a timer or ASR final."""
        self._ended = True

    def _decode(self):
        return self.decode_pcm(self._pcm)

    def decode_pcm(self, pcm, *, vocabulary=None):
        """Decode one immutable window without touching per-turn state."""
        return self.decode_window(pcm,vocabulary=vocabulary)[0]

    def decode_window(self, pcm, *, vocabulary=None):
        """Return text and a conservative acoustic score for endpointing only."""
        from math import exp
        import numpy as np
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768
        segments, _ = self._model.transcribe(samples, language='ru', temperature=0.0,
                                              initial_prompt=vocabulary,
                                              beam_size=3, without_timestamps=True,
                                              condition_on_previous_text=False)
        parts = list(segments)
        kept = [s for s in parts if s.no_speech_prob < .5 and s.avg_logprob > -1]
        confidence = min((min(1.,exp(min(0.,s.avg_logprob))) * (1.-s.no_speech_prob)
                          for s in kept),default=0.) if len(kept)==len(parts) else 0.
        return ' '.join(s.text.strip() for s in kept).strip(), float(confidence)

    def feed(self, pcm):
        decode_frame(pcm, SLIN16)
        if len(self._pcm) >= self._limit * FRAME_BYTES:
            raise ValueError('utterance too long')
        self._pcm.extend(pcm)
        # A queued silence frame after a successful decode must not revoke
        # readiness. The VAD and RX drain still gate finish, which re-decodes
        # the whole utterance and never promotes a partial to a final.
        self.ready = self._ended or (not self._finite and self._revision > 0)
        if self._step is None or self._ended or len(self._pcm) // FRAME_BYTES % self._step:
            return []
        text = self._decode()
        if not text:
            return []
        self.ready = not self._finite
        self._revision += 1
        return [dict(kind='partial', revision=self._revision, text=text)]

    def finish(self):
        # The consumer revalidates the speech boundary after the worker has
        # returned. Retain the successful endpoint until the first new frame.
        ready = self.ready
        try:
            text = self._decode() if self._pcm else None
            if not text:
                return []
            result = [dict(kind='final', revision=self._revision + 1, text=text)]
        finally:
            self._reset()
        self.ready = ready
        return result
