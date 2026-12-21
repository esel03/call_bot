"""Audio-only endpointing; the conversation coordinator owns interruption policy."""
from collections import deque
from math import ceil

from app.config import Settings
from app.contracts import (
    Component, ErrorCode, MAX_INPUT_SECONDS, ModuleError, PCMInputChunk, UtteranceAudio, UtteranceEnded, UtteranceLimit,
    UtteranceSignal, UtteranceStarted, VoiceActivityDetector,
)

FRAME_BYTES = 1024
FRAME_MS = 32


class AcousticTurnDetector:
    def __init__(self, vad: VoiceActivityDetector, settings: Settings):
        if settings.vad_end_threshold >= min(settings.vad_speech_threshold, settings.vad_barge_in_threshold):
            raise ValueError("VAD end threshold must be lower than start thresholds")
        self.vad = vad
        self.start_threshold = settings.vad_speech_threshold
        self.barge_threshold = settings.vad_barge_in_threshold
        self.end_threshold = settings.vad_end_threshold
        self.min_speech = ceil(settings.vad_min_speech_ms / FRAME_MS)
        self.end_silence = ceil(settings.vad_end_silence_ms / FRAME_MS)
        self.pre_roll_frames = ceil(settings.vad_pre_roll_ms / FRAME_MS) + self.min_speech
        # Ordinary speech can contain unvoiced phoneme transitions. Keep a
        # bounded extra 160 ms of possible onset, including the same extra
        # audio when the ordinary detector eventually accepts the turn.
        capture_gap = min(5, self.min_speech - 1) if self.min_speech >= 4 else 0
        self.capture_window = deque(maxlen=self.min_speech + capture_gap)
        # One alignment frame preserves the beginning of a syllable straddling
        # the 32 ms inference boundary, while strict barge keeps its old span.
        capture_padding = capture_gap + 1 if capture_gap else 0
        self.pre_roll = deque(maxlen=self.pre_roll_frames + capture_padding)
        self.remainder = bytearray()
        self.candidate = 0
        self.candidate_gap = False
        self.active_frames = 0
        self.silence: list[PCMInputChunk] = []
        self.suppressed = False
        self.quiet = 0

    def _capture_ready(self, probability):
        self.capture_window.append(probability)
        return (probability >= self.end_threshold
                and sum(value >= self.end_threshold for value in self.capture_window) >= self.min_speech
                and sum(value >= self.start_threshold for value in self.capture_window) >= ceil(self.min_speech / 2))

    def _strict_ready(self, probability, threshold):
        if probability >= threshold:
            self.candidate += 1
        elif (probability >= self.end_threshold and self.candidate >= ceil(self.min_speech / 2)
              and not self.candidate_gap):
            # Retain one ambiguous transition, but require every high frame
            # when interrupting playback or using a very short onset window.
            self.candidate_gap = True
        else:
            self.candidate = 0
            self.candidate_gap = False
        return self.candidate >= self.min_speech

    def feed(self, chunk: PCMInputChunk, *, assistant_active: bool = False) -> tuple[UtteranceSignal, ...]:
        self.remainder.extend(chunk.data)
        events: list[UtteranceSignal] = []
        while len(self.remainder) >= FRAME_BYTES:
            frame = PCMInputChunk(bytes(self.remainder[:FRAME_BYTES]))
            del self.remainder[:FRAME_BYTES]
            self._frame(frame, assistant_active, events)
        return tuple(events)

    def _frame(self, frame: PCMInputChunk, assistant_active: bool, events: list[UtteranceSignal]):
        probability = self.vad.probability(frame)
        if not isinstance(probability, (int, float)) or not 0 <= probability <= 1:
            raise ModuleError(Component.VAD, ErrorCode.INVALID_RESPONSE)
        if self.suppressed:
            self.quiet = self.quiet + 1 if probability < self.end_threshold else 0
            if self.quiet >= self.end_silence:
                self.suppressed = False
                self.quiet = 0
            return
        if not self.active_frames:
            self.pre_roll.append(frame.data)
            if not assistant_active and self.capture_window.maxlen > self.min_speech:
                self.candidate = 0
                self.candidate_gap = False
                ready = self._capture_ready(probability)
            else:
                self.capture_window.clear()
                threshold = self.barge_threshold if assistant_active else self.start_threshold
                ready = self._strict_ready(probability, threshold)
            if ready:
                onset = list(self.pre_roll)
                if assistant_active:
                    onset = onset[-self.pre_roll_frames:]
                self.active_frames = len(onset)
                events.append(UtteranceStarted(PCMInputChunk(b"".join(onset))))
                self.pre_roll.clear()
                self.capture_window.clear()
                self.candidate = 0
                self.candidate_gap = False
            return
        self.active_frames += 1
        if self.active_frames * FRAME_MS > MAX_INPUT_SECONDS * 1000:
            self.active_frames = 0
            self.silence.clear()
            self.suppressed = True
            events.append(UtteranceLimit())
            return
        if probability < self.end_threshold:
            self.silence.append(frame)
            if len(self.silence) >= self.end_silence:
                # Preserve a short natural tail; do not make ASR decode 1.8 s of silence.
                events.extend(UtteranceAudio(item) for item in self.silence[:5])
                events.append(UtteranceEnded())
                self.silence.clear()
                self.active_frames = 0
            return
        events.extend(UtteranceAudio(item) for item in self.silence)
        self.silence.clear()
        events.append(UtteranceAudio(frame))
