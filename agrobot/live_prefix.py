"""Whisper on a live line: one bounded PCM window, one decode job, no RX waits.

Only the owning event loop reads the session or publishes results. A worker sees
an immutable prefix and the local recognizer. An endpoint is provisional while
a decode is running: voiced RX invalidates that decode's finality.
"""
import asyncio
from collections import deque
import re
from datetime import datetime, UTC

from .audio_frames import FRAME_BYTES, SLIN16, decode_frame


def recognition_terms(schema):
    """Only field labels, never options, prompts, prior facts or sample answers."""
    labels = []
    def visit(fields):
        if not isinstance(fields, list):
            return
        for item in fields:
            if not isinstance(item, dict):
                continue
            label = item.get('label')
            if type(label) is str and len(label) <= 120:
                labels.extend(re.findall(r'(?<![\w-])[А-ЯЁа-яё]{3,24}(?![\w-])',label))
            visit(item.get('fields'))
    visit(schema.get('fields') if type(schema) is dict else None)
    # A list of isolated terms deliberately carries no polarity or amounts.
    terms = [v if v.isupper() else v.lower() for v in labels]
    words = sorted(dict.fromkeys(terms), key=lambda word: not word.isupper())
    while words and len(', '.join(words)) > 300:
        words.pop()
    return ', '.join(words) or None


class LivePrefix:
    def __init__(self, recognizer, *, mark=None, timeout_ms=10000, schema=None):
        self.backend = recognizer
        self.vocabulary = recognition_terms(schema)
        self.preroll = deque(maxlen=8)
        self.mark = mark
        self.timeout = timeout_ms / 1000
        self.job = self.enabled = None
        self.reset()

    def reset(self):
        self.pcm = bytearray()
        self.preroll.clear()
        self.latest = self.voiced = self.decoded = 0
        self.revision = 0
        self.boundary = None
        self.first = self.probed = self.cost_ms = None
        self.endpoint = self.endpoint_revision = None
        self.observed = False

    def trace(self, event, **info):
        if self.mark is not None:
            try:
                self.mark(event, **info)
            except Exception:
                pass  # Telemetry is never evidence or a condition of safe RX.

    def _adaptive(self, speech):
        speed = speech.speed.speed if speech.speed is not None else None
        if not (speed and speed.enabled and speed.flags.get('adaptive')):
            self.endpoint = self.endpoint_revision = None
            return None
        if self.endpoint is None or self.endpoint_revision != speed.flags.get('revision'):
            from .speed_endpoint import Endpoint
            self.endpoint = Endpoint()
            self.endpoint_revision = speed.flags.get('revision')
        return self.endpoint

    def _ms(self, chunk):
        # Both endpoints refer to the end of one real captured frame. The
        # recognizer's private preroll must not shift either side of the check.
        return (chunk - self.first) * SLIN16.frame_ms if self.first is not None else 0

    def ready(self, speech, pending):
        quiet = speech._turn.quiet_ms
        standard = quiet >= speech._pause_ms and not pending
        endpoint = self._adaptive(speech)
        if endpoint is None:
            return standard
        early = endpoint.ready(self._ms(self.voiced), quiet, pending)
        if early and not standard and not self.observed:
            self.observed = True
            speech.speed.speed.note('adaptive_boundary',quiet_ms=quiet,
                                    saved_ms=speech._pause_ms-quiet)
        return standard or (early and speech.speed.speed.mode == 'active')

    def push(self, frame, voiced, turn):
        decode_frame(frame.pcm, SLIN16)
        if self.first is None:
            self.first = frame.sequence
        if not self.pcm and self.preroll:
            # 160 ms of immediately preceding quiet audio protects weak initial
            # consonants. It changes neither VAD nor the endpoint calculation.
            preceding = list(self.preroll)[-max(0,self.backend._limit - 1):] if self.backend._limit>1 else []
            self.pcm.extend(b''.join(preceding))
            self.decoded = len(preceding)
            self.preroll.clear()
        if len(self.pcm) >= self.backend._limit * FRAME_BYTES:
            raise ValueError('utterance too long')
        self.pcm.extend(frame.pcm)
        self.latest = frame.sequence + 1
        if voiced:
            self.voiced = self.latest
            self.observed = False
            if self.boundary is not None:
                self.trace('resumed', turn=turn)
                self.boundary = None

    def _start(self, speech, final):
        pcm = bytes(self.pcm)
        chunk, voice, turn = self.latest, self.voiced, speech._turn.turn_id
        self.decoded = len(pcm) // FRAME_BYTES

        async def run():
            try:
                def decode():
                    if final:
                        self.trace('asr_start', turn=turn)
                    return self.backend.decode_window(pcm, vocabulary=self.vocabulary)
                start = asyncio.get_running_loop().time()
                text, confidence = await speech._pool.run_stt(decode, workers=speech._pipe.workers)
                elapsed = 1000*(asyncio.get_running_loop().time()-start)
                return text, confidence, elapsed, None
            except Exception as error:
                return '', 0., 0., type(error).__name__

        self.job = (turn, chunk, voice, final, asyncio.create_task(run()),
                    asyncio.get_running_loop().time() + self.timeout)

    async def pump(self, speech, now, out):
        t = speech._turn
        if not t or t.failed or not t.speech or t.turn_id in speech._finals:
            return
        ready = speech._boundary_ready()
        if ready and self.boundary is None:
            self.boundary = self.voiced
            self.trace('detector', turn=t.turn_id)
        while True:
            if self.job is not None:
                turn, chunk, voice, final, job, deadline = self.job
                if not job.done():
                    if asyncio.get_running_loop().time() >= deadline:
                        speech._fail('stt_timeout', now, out)
                        return
                    if not speech._ended:
                        return
                    # There is no longer any RX to delay. Bound the last drain.
                    try:
                        async with asyncio.timeout_at(deadline):
                            await asyncio.shield(job)
                    except TimeoutError:
                        speech._fail('stt_timeout', now, out)
                        return
                text, confidence, elapsed, error = job.result()
                if turn == t.turn_id and final and self.voiced == voice and not ready:
                    # RX that arrived during the final decode needs its VAD first.
                    return
                self.job = None
                if turn == t.turn_id and (not final or voice == self.voiced):
                    if final and (not text or error):
                        speech._fail('stt_failure' if error else 'missing_final', now, out)
                        return
                    if not final and not speech._ended:
                        self.cost_ms = elapsed if elapsed > 0 else None
                        endpoint = self._adaptive(speech)
                        if endpoint is not None:
                            endpoint.update(text,confidence,self._ms(chunk))
                    if text and (final or not speech._ended):
                        self.revision = max(self.revision, t.revision, t.invalidated_through) + 1
                        data = dict(kind='final' if final else 'partial', revision=self.revision,
                                    text=text, turn_id=turn, _received_at=datetime.now(UTC).isoformat())
                        self.chunk = chunk
                        speech._revision(data, now, out)
                        if final:
                            speech._accept_finals(now, out)
                            return
                if t.failed:
                    return
            if ready:
                self._start(speech, True)
                if speech._ended:
                    continue
            elif (not speech._ended and not speech._pipe.stats().rx.queued_frames
                  and (self.enabled is None or self.enabled())
                  and len(speech._pool._stt_jobs) < speech._pool._stt_executor._max_workers):
                step = self.backend._step
                overdue = len(self.pcm) // FRAME_BYTES - self.decoded
                adaptive = self._adaptive(speech)
                if adaptive is not None and self._ms(self.latest)<=1800:
                    step = min(14,step)
                if not t.quiet_ms and overdue >= step:
                    self._start(speech, False)
                elif (adaptive is not None and 40<=t.quiet_ms<=120
                      and self.probed != self.voiced and overdue*SLIN16.frame_ms >= 60
                      and self.cost_ms and t.quiet_ms+1.3*self.cost_ms<speech._pause_ms):
                    # An extra hypothesis must really cover the voice tail.
                    # Never wait or queue it ahead of an imminent normal final.
                    self.probed = self.voiced
                    self._start(speech,False)
            return
