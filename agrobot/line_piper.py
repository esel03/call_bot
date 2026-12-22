"""Private, one-thread Piper for speculative PCM. No access to audio transport."""
from dataclasses import asdict
from threading import BoundedSemaphore, Thread

from .audio_frames import FRAME_BYTES, SLIN16, encode_frame, pcm_frames
from .dual import digest
from .voice_experiment_models import _Piper

_WARM = BoundedSemaphore(1)


def backend(tts):
    voice = getattr(tts, 'backend', None)
    if not isinstance(voice, _Piper):
        # A local observer can wrap the live implementation to timestamp it.
        voice = getattr(voice, 'backend', None)
    return voice if isinstance(voice, _Piper) else None


def load_private(path):
    """Same model and phonemizer, a dedicated ONNX CPU session with no spinning."""
    import json
    from pathlib import Path
    from piper_tts import PiperVoice
    from piper_tts.config import PiperConfig
    from piper_tts.phonemize_espeak import ESPEAK_DATA_DIR
    import onnxruntime as ort

    config = PiperConfig.from_dict(json.loads(Path(str(path)+'.json').read_text()))
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    options.add_session_config_entry('session.intra_op.allow_spinning', '0')
    options.add_session_config_entry('session.inter_op.allow_spinning', '0')
    session = ort.InferenceSession(str(path), sess_options=options, providers=['CPUExecutionProvider'])
    return PiperVoice(config=config, session=session, espeak_data_dir=Path(ESPEAK_DATA_DIR),
                      download_dir=Path.cwd())


def voice_key(voice):
    if voice is None:
        return None
    return digest(dict(engine='Piper', version=voice.version, profile=voice.voice.config.to_dict(),
                       render=voice.parameters(), format=asdict(SLIN16), frame_bytes=FRAME_BYTES,
                       pronunciation='piper-default', resampling='linear-pcm16-v1'))


class PrivateVoice:
    """Live and speculative workers never share an inference session or wait for each other."""
    sample_rate = SLIN16.sample_rate

    def __init__(self, tts):
        self.tts = tts
        self.current = backend(tts)
        if self.current is None:
            raise ValueError('no private Piper available')

    @property
    def voice_key(self):
        return voice_key(backend(self.tts))

    def warm(self, speed):
        """One opportunistic load for the process. No phrase, PCM or wait queue."""
        live = self.current
        if (not speed.enabled or not speed.flags.get('audio') or not speed.budget
                or live.reserve is not None or live.lock.locked() or not _WARM.acquire(False)):
            return
        revision = speed.flags.get('revision')
        def prepare():
            try:
                if not live.reserve_lock.acquire(False):
                    return
                try:
                    if live.reserve is None and not live.lock.locked() and speed.enabled:
                        voice = _Piper(live.path, private=True, length_scale=live.length_scale)
                        if (speed.enabled and speed.flags.get('revision') == revision
                                and voice_key(voice) == self.voice_key):
                            live.reserve = voice
                finally:
                    live.reserve_lock.release()
            except Exception:
                speed.note('miss',reason='voice_unavailable')
            finally:
                _WARM.release()
        try:
            Thread(target=prepare,daemon=True,name='private-voice-load').start()
        except RuntimeError:
            _WARM.release()

    def __call__(self, text, stop):
        live = self.current
        if stop.is_set() or live.lock.locked() or backend(self.tts) is not live:
            return b''
        if not live.reserve_lock.acquire(blocking=False):
            return b''
        try:
            if live.reserve is None:
                live.reserve = _Piper(live.path, private=True, length_scale=live.length_scale)
            reserve = live.reserve
            if (stop.is_set() or live.lock.locked() or reserve.voice is live.voice
                    or voice_key(reserve) != self.voice_key):
                return b''
            chunks = []
            for frame in reserve.synthesize(text, stop):
                if stop.is_set() or len(chunks) >= 8000 // SLIN16.frame_ms:
                    return b''
                chunks.append(encode_frame(frame, SLIN16))
            return b''.join(chunks) if not stop.is_set() else b''
        finally:
            live.reserve_lock.release()
