"""Local SLIN16 recognition. No model loading, dialogue or playback here."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .audio_buffers import require_int
from .audio_frames import SLIN16, decode_frame
from .silence_timers import SilenceTimers


class LocalVAD:
    """Simple frame energy gate for the stand; not a human/machine classifier."""

    def __init__(self, backend=None):
        self._backend = backend

    def detect(self, pcm: bytes) -> bool:
        samples = decode_frame(pcm, SLIN16)
        if self._backend is not None:
            decision = self._backend.detect(pcm)
            if type(decision) is not bool:
                raise ValueError('invalid VAD decision')
            return decision
        return sum(x * x for x in samples) >= len(samples) * 300 ** 2


class GigaAMAdapter:
    """Per-session backend: transcribe(raw PCM) or a stateful feed/finish pair."""

    def __init__(self, backend):
        self._backend = backend
        self._audio = bytearray()
        self._stream_state = 'idle'
        self._stream = all(callable(getattr(backend, k, None)) for k in ('feed', 'finish'))
        batch = callable(getattr(backend, 'transcribe', None))
        describe = getattr(backend, 'capabilities', None)
        caps = describe() if callable(describe) else {}
        available = (batch or self._stream) and caps.get('available', True) is True
        self._caps = dict(
            available=available, version=caps.get('version', getattr(backend, 'version', None)),
            partial=available and self._stream and caps.get(
                'partial', getattr(backend, 'supports_partial', False)) is True,
            final=available and caps.get('final', getattr(backend, 'supports_final', True)) is True,
        )

    def capabilities(self):
        return self._caps.copy()

    def reset_audio(self):
        # A direct final or failure may bypass finish. Drain in the worker,
        # before admitting any audio from the next turn, never on the loop.
        self._audio.clear()
        if self._stream_state == 'open':
            self._stream_state = 'discard'

    @property
    def ready(self):
        # Batch support alone is not evidence that the speaker yielded the turn.
        return getattr(self._backend, 'ready', False) is True

    def feed(self, pcm):
        decode_frame(pcm, SLIN16)
        if not self._caps['available']:
            raise RuntimeError('STT unavailable')
        if self._stream:
            if self._stream_state == 'failed':
                raise RuntimeError('STT stream did not close')
            if self._stream_state == 'discard':
                self.finish()  # Discard the previous turn's revisions.
            self._stream_state = 'open'
            return list(self._backend.feed(pcm))
        self._audio.extend(pcm)
        return []

    def finish(self):
        if not self._caps['available']:
            raise RuntimeError('STT unavailable')
        if self._stream:
            self._stream_state = 'failed'
            results = list(self._backend.finish())
            self._stream_state = 'idle'
            return results
        if not self._audio:
            return []
        pcm = bytes(self._audio)
        self._audio.clear()
        text = self._backend.transcribe(pcm)
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError('STT produced no transcript')
        return [dict(kind='final', revision=0, text=text)]


@dataclass
class _Turn:
    turn_id: str
    playback_epoch: int
    capture_epoch: int
    frames: int = 0
    speech: bool = False
    quiet_ms: int = 0
    revision: int = -1
    received_final_through: int = -1
    invalidated_through: int = -1
    incoming: dict[object, dict] = field(default_factory=dict)
    pending: tuple[int, str] | None = None
    pending_received_at: str | None = None
    flushed: bool = False
    tail_started: bool = False
    failed: bool = False

    def note_final(self, revision):
        self.received_final_through = max(self.received_final_through, revision)


class SpeechSession:
    def __init__(self, pipeline, pool, vad, stt, *, attempt_id, session_id, line_id,
                 hangup, clock_ms, threshold_ms=8000, pause_ms=400):
        require_int(pause_ms, 'pause_ms', 1)
        self._address = dict(attempt_id=attempt_id, session_id=session_id, line_id=line_id)
        if any(type(v) is not str or not v.strip() for v in self._address.values()):
            raise ValueError('invalid speech address')
        self._pipe, self._pool = pipeline, pool
        self._vad, self._stt = vad, stt
        self._caps = stt.capabilities()
        self._hangup, self._clock = hangup, clock_ms
        self._pause_ms = pause_ms
        self.live_prefix = self.speed = None
        self._timers = SilenceTimers(threshold_ms)
        self._lock = asyncio.Lock()
        self._vad_idle = asyncio.Event()
        self._vad_idle.set()
        self._turn = None
        self._finals = {}
        self._latest_final = None
        self._final_received_at = None
        self._started = {}
        self._failed_turns = set()
        self._tail = deque()
        self._ended = self._finished = False
        self._timer_ms = 0
        self._loss = None
        self._reported_loss = None
        self._next_sequence = 0
        self.trace = deque(maxlen=512)
        self._offer_final = pipeline.claim_speech(session_id, self._freeze)

    def bind_completion(self, db, actor, scope, *, reads=None):
        """Attach this live recognizer to its answered call in the owning loop."""
        from .voice_completion import VoiceCompletion
        completion = VoiceCompletion(db, actor, scope, self, reads)
        self._pipe.record_call(completion)
        return completion

    def _emit(self, out, kind, now, **fields):
        event = dict(self._address, kind=kind, at_ms=now, **fields)
        if getattr(self._pipe, 'recording', None) is not None:
            self._pipe.recording.speech_event(event)
        # Partial words stay in the local inference path, never telemetry.
        self.trace.append({k: v for k, v in event.items() if k != 'text'}
                          if self.live_prefix and kind == 'partial' else event.copy())
        out.append(event)

    def _speech_event(self, out, kind, now, **fields):
        turn = self._turn
        if turn:
            fields.update(turn_id=turn.turn_id, playback_epoch=turn.playback_epoch)
        self._emit(out, kind, now, **fields)

    def _local(self, data):
        return all(data.get(k, v) == v for k, v in self._address.items())

    def read_current(self, final):
        if self._ended or self._pipe.revoked.is_set() or not self._local(final):
            return False
        turn = final['turn_id']
        if turn in self._failed_turns:
            return False
        if turn in self._finals:
            _, epoch, _, text, revision = self._finals[turn]
            if (epoch, text, revision) != (final['playback_epoch'], final['text'], final['revision']):
                return False
        if self._turn and self._turn.speech:
            return self._turn.turn_id == turn and turn in self._finals
        return True

    def api_wait(self, tool_call_id, waiting):
        self._timers.api_wait(tool_call_id, waiting)
        self._emit([], 'api_wait' if waiting else 'api_finished', self._clock(), tool_call_id=tool_call_id)

    def final_sources(self):
        """Ordered finals accepted from this recognizer before input drains."""
        return tuple((turn_id, revision, epoch, text, self.intact(turn_id))
                     for turn_id, (_, epoch, _, text, revision) in self._finals.items())

    def intact(self, turn_id):
        return turn_id in self._finals and turn_id not in self._failed_turns

    def published(self, final, *, after_ms=None, following=None):
        """The conversational interface accepts only a final actually published here."""
        if (self._latest_final is None or type(final) is not dict or final != self._latest_final
                or not self.read_current(final) or type(final['at_ms']) is not int
                or type(final['revision']) is not int or type(final['playback_epoch']) is not int):
            return False
        turn = final['turn_id']
        if following is not None:
            # An intervening utterance (even a failed STT turn) invalidates an offer.
            started = reversed(self._started)
            if not self.intact(following) or next(started, None) != turn or next(started, None) != following:
                return False
        start = self._started.get(turn)
        return after_ms is None or type(start) is int and start > after_ms

    async def respond(self, reads, *, topic_id, context):
        if self._latest_final is None or not self.published(self._latest_final):
            return dict(status='rejected', reason='no_current_final')
        return await reads.respond(self._latest_final.copy(), topic_id=topic_id, context=context)

    def _check_input(self):
        stats = self._pipe.stats()
        if stats.rx.dropped_frames:
            self._loss = stats.rx.last_loss_range
        elif any(error.startswith('rx:') for error in stats.errors):
            self._loss = (self._next_sequence, self._next_sequence)
        return stats.rx.queued_frames

    def _freeze(self, now):
        """Snapshot accepted RX synchronously, including on transport shutdown."""
        if self._ended:
            return
        self._ended = True
        self._check_input()
        while (frame := self._pipe.pop_rx()) is not None:
            self._tail.append(frame)
        last = self._tail[-1].sequence if self._tail else self._next_sequence - 1
        self.trace.append(dict(self._address, kind='input_closed', at_ms=now, last_sequence=last))
        if self._pipe.completion is not None:
            self._pipe.completion.freeze(now, last)

    async def event(self, kind, now_ms, **data):
        out = []
        if not self._local(data):
            return out
        require_int(now_ms, 'now_ms', 0)
        if kind in ('partial', 'final'):
            data['kind'] = kind
            data['_received_at'] = datetime.now(UTC).isoformat()
            t = self._turn
            turn_id = data.get('turn_id')
            if type(turn_id) is not str:
                return out
            published = turn_id in self._finals
            if not published and (not self._matches_turn(data) or not t.speech or t.failed):
                return out
            rev, text = data.get('revision'), data.get('text')
            if (kind == 'final' and not published
                    and type(rev) is int and rev >= 0
                    and type(text) is str and text.strip()):
                # The lock owner may reach the boundary before this sender runs.
                ticket = object()
                t.incoming[ticket] = data
                try:
                    async with self._lock:
                        if ticket in t.incoming and self._turn is t:
                            if self._ended:
                                await self._drain(now_ms, out)
                            self._accept_finals(now_ms, out)
                finally:
                    t.incoming.pop(ticket, None)
                return out
            async with self._lock:
                self._revision(data, now_ms, out)
            return out

        # No await between the timer decision and reserving the sole request.
        # Give cancellations already runnable at this instant precedence.
        if kind == 'tick':
            await asyncio.sleep(0)
            if self._timers.reason == 'hangup_silence' and not self._ended:
                while not self._vad_idle.is_set():
                    await self._vad_idle.wait()
                queued = self._check_input()
                if self._loss:
                    self._timers.voice_activity(now_ms)
                    self._report_loss(now_ms, out)
                elif queued:
                    return out
            if now_ms < self._timer_ms:
                return out
        if self._ended:
            if kind == 'ended':
                self._pipe.stop()
            return out
        reason = self._timers.handle(kind, now_ms, segment_start_ms=data.get('segment_start_ms'))
        self._timer_ms = now_ms
        self._emit(out, kind, now_ms, timer=self._timers.reason, start_ms=self._timers.start_ms)
        if kind == 'ended':
            await self._end_line(now_ms, out)
        elif reason == 'review':
            self._emit(out, 'review', now_ms, reason=kind)
        elif reason:
            self._emit(out, 'hangup_request', now_ms, reason=reason)
            line = self._address['line_id']
            try:
                receipt = await asyncio.to_thread(self._hangup, line)
            except asyncio.CancelledError:
                self._emit(out, 'review', self._clock(), reason='hangup_unknown')
                raise
            except Exception:
                receipt = None
            result = receipt.get('result') if isinstance(receipt, dict) and receipt.get('line_id') == line else None
            if result == 'ended':
                now = self._clock()
                if not self._ended:
                    self._emit(out, 'ended', now, reason=reason)
                await self._end_line(now, out)
            elif result == 'requested':
                self._emit(out, 'hangup_requested', self._clock(), reason=reason)
            else:
                self._emit(out, 'review', self._clock(), reason='hangup_unknown')
        return out

    async def _end_line(self, now, out):
        self._freeze(now)
        self._pipe.stop()
        async with self._lock:
            await self._close_input(now, out)

    def _matches_turn(self, data):
        t = self._turn
        return (t is not None and data.get('turn_id') == t.turn_id
                and type(data.get('playback_epoch', t.playback_epoch)) is int
                and data.get('playback_epoch', t.playback_epoch) in (t.capture_epoch, t.playback_epoch))

    def _report_loss(self, now, out):
        if self._reported_loss != self._loss:
            self._reported_loss = self._loss
            self._speech_event(out, 'review', now, reason='input_loss', loss_range=self._loss)

    def _fail(self, reason, now, out, **fields):
        if self._turn:
            self._turn.failed = True
            self._turn.incoming.clear()
            self._turn.pending = None
            self._failed_turns.add(self._turn.turn_id)
            self._pipe.discard_partial(self._turn.turn_id)
            if reason != 'stt_cancelled':
                self._stt.reset_audio()
        self._report_loss(now, out)
        if reason != 'input_loss':
            self._speech_event(out, 'review', now, reason=reason, **fields)

    def _boundary_ready(self):
        if self._ended:
            return not self._tail
        if self.live_prefix is not None:
            pending = not self._vad_idle.is_set() or bool(self._pipe.stats().rx.queued_frames)
            return self.live_prefix.ready(self, pending)
        return (self._turn.quiet_ms >= self._pause_ms
                and not self._pipe.stats().rx.queued_frames
                and self._stt.ready)

    def _revision(self, data, now, out):
        if not self._local(data):
            return
        kind, turn_id = data.get('kind'), data.get('turn_id')
        rev, text = data.get('revision'), data.get('text')
        if type(turn_id) is not str:
            return
        if turn_id in self._finals:
            capture_epoch, epoch, invalidated_through, original, _ = self._finals[turn_id]
            if type(rev) is int and 0 <= rev <= invalidated_through:
                return
            incoming_epoch = data.get('playback_epoch', epoch)
            if (kind == 'final' and type(incoming_epoch) is int
                    and incoming_epoch in (capture_epoch, epoch) and original != text
                    and type(rev) is int and rev >= 0 and type(text) is str and text.strip()):
                self._failed_turns.add(turn_id)
                if self._pipe.completion is not None:
                    self._pipe.completion.final(turn_id, epoch, rev, text, data['_received_at'])
                self._emit(out, 'review', now, turn_id=turn_id, playback_epoch=epoch,
                           reason='final_conflict', revision=rev)
            return
        t = self._turn
        if not self._matches_turn(data) or not t.speech or t.failed:
            return
        if kind == 'partial' and (self._ended or not self._caps['partial']):
            return
        if (kind not in ('partial', 'final') or not self._caps[kind] or type(rev) is not int
                or rev < 0 or type(text) is not str or not text.strip()):
            self._fail('invalid_revision', now, out)
            return
        if rev <= t.invalidated_through:
            return
        if kind == 'final':
            t.note_final(rev)
        if t.pending:
            if kind == 'partial':
                return
            if t.pending[1] != text:
                self._fail('final_conflict', now, out, revision=rev)
                return
            rev, text = t.pending
        if rev < t.revision or (kind == 'partial' and rev == t.revision):
            return
        if kind == 'final':
            if not t.pending:
                t.pending_received_at = data['_received_at']
            t.pending = (rev, text)
            t.revision = rev
            return
        self._publish(kind, rev, text, now, out)

    def _stage_incoming_finals(self, now, out):
        t = self._turn
        if t.incoming:
            incoming, t.incoming = t.incoming, {}
            for data in incoming.values():
                self._revision(data, now, out)

    def _accept_finals(self, now, out):
        self._stage_incoming_finals(now, out)
        t = self._turn
        if t.pending:
            self._publish('final', *t.pending, now, out)

    def _publish(self, kind, rev, text, now, out):
        t = self._turn
        turn_id = t.turn_id
        if not self._ended:
            self._check_input()
        if self._loss:
            self._fail('input_loss', now, out)
            return
        if kind == 'final' and not self._boundary_ready():
            return
        if self._ended:
            accepted = self._offer_final(turn_id, rev, text)
        else:
            accepted = self._pipe.offer(kind, turn_id, rev, text)
        if not accepted:
            self._fail('queue_rejected', now, out)
            return
        t.revision, t.pending = rev, None
        if kind == 'final':
            self._finals[turn_id] = (t.capture_epoch, t.playback_epoch, t.invalidated_through, text, rev)
            self._stt.reset_audio()
        fields = {}
        if self.live_prefix is not None:
            fields['chunk'] = getattr(self.live_prefix, 'chunk', self._next_sequence)
        self._speech_event(out, kind, now, revision=rev, text=text, **fields)
        if kind == 'final':
            if self.live_prefix is not None:
                self.live_prefix.reset()
            self._latest_final = out[-1].copy()
            self._final_received_at = t.pending_received_at
            if self._pipe.completion is not None:
                self._pipe.completion.final(turn_id, t.playback_epoch, rev, text, self._final_received_at)

    async def _infer(self, method, now, out, *args):
        t = self._turn
        try:
            results = await self._pool.run_stt(method, *args, workers=self._pipe.workers)
            received = datetime.now(UTC).isoformat()
        except asyncio.CancelledError:
            # A cancelled executor job may still be mutating the recognizer.
            self._pipe.stop()
            self._fail('stt_cancelled', now, out)
            raise
        except Exception:
            self._fail('stt_failure' if self._caps['available'] else 'stt_unavailable', now, out)
            return
        # A direct final received during VAD or STT precedes this batch.
        # Keep it pending until competing backend finals have been checked.
        self._stage_incoming_finals(now, out)
        for result in results:
            if not isinstance(result, dict):
                self._fail('invalid_revision', now, out)
                return
            self._revision({'turn_id': t.turn_id, **result, '_received_at': received}, now, out)

    async def _boundary(self, now, out):
        t = self._turn
        self._accept_finals(now, out)
        if t.failed or t.pending or t.turn_id in self._finals or not t.speech:
            return
        if self.live_prefix is not None:
            await self.live_prefix.pump(self, now, out)
            return
        if not self._boundary_ready():
            return
        if not t.flushed:
            t.flushed = True
            await self._infer(self._stt.finish, now, out)
            self._accept_finals(now, out)
            if not self._ended and not t.failed and t.turn_id not in self._finals and not t.pending:
                self._fail('missing_final', now, out)

    async def _frame(self, frame, now, out):
        t = self._turn
        t.frames += 1
        if frame.sequence > self._next_sequence and not self._loss:
            self._loss = (self._next_sequence, frame.sequence - 1)
        self._next_sequence = frame.sequence + 1
        self._vad_idle.clear()
        try:
            voiced = await self._pool.run_vad(self._vad.detect, frame.pcm, workers=self._pipe.workers)
        except asyncio.CancelledError:
            self._timers.voice_activity(now)
            self._fail('vad_cancelled', now, out)
            raise
        except Exception:
            self._timers.voice_activity(now)
            self._fail('vad_failure', now, out)
            return
        finally:
            self._vad_idle.set()
        if type(voiced) is not bool:
            self._timers.voice_activity(now)
            self._fail('invalid_vad', now, out)
            return
        if not voiced and t.speech and self.live_prefix is not None and self.speed is not None:
            # Protect a continuing low-energy voiced tail without letting an
            # isolated weak frame start a turn or confirm delivery.
            from .voice_tail import weak_voice
            if self.speed.speed.mode == 'active' and weak_voice(frame.pcm):
                voiced = True
        self._speech_event(out, 'vad', now, sequence=frame.sequence, voiced=voiced)
        tail = t.flushed or t.turn_id in self._finals
        if voiced and (not t.speech or (tail and not t.tail_started)):
            t.tail_started = tail
            next_epoch = self._pipe.speech_started(frame)
            if not tail:
                # Keep the original RX address valid for the rest of this stream.
                t.playback_epoch = max(t.playback_epoch, next_epoch)
        if t.turn_id in self._finals:
            # Trailing silence needs no new turn. Never feed a closed stream.
            if voiced:
                self._fail('unaddressed_tail', now, out)
            return
        if voiced:
            self._timers.voice_activity(now)
            if t.flushed and not t.failed:
                # Speech arrived during finish: the backend already consumed
                # the prefix, so neither half is a trustworthy full answer.
                self._fail('speech_during_flush', now, out)
                return
            if not t.speech:
                self._started[t.turn_id] = frame.received_ms
                self._speech_event(out, 'speech_started', now, sequence=frame.sequence)
                t.speech = True
            t.quiet_ms = 0
            # Invalidate both pending and waiting finals before feed can replay them.
            for data in t.incoming.values():
                t.note_final(data['revision'])
            t.incoming.clear()
            t.invalidated_through = t.received_final_through
            t.pending = None
        elif t.speech:
            t.quiet_ms += frame.duration_ms
        if not t.speech or t.failed:
            if self.live_prefix is not None and not t.failed:
                self.live_prefix.preroll.append(frame.pcm)
            return
        if self.live_prefix is not None:
            try:
                self.live_prefix.push(frame, voiced, t.turn_id)
            except ValueError:
                self._fail('stt_failure', now, out)
                return
        else:
            await self._infer(self._stt.feed, now, out, frame.pcm)
        if self._ended:
            self._accept_finals(now, out)
        else:
            await self._boundary(now, out)

    def retired_output(self):
        """Follow a local media revocation before the next voiced input.

        consume() may already have reserved an empty turn for the RX loop.
        Never retag existing speech or accept an epoch supplied by a caller.
        """
        t = self._turn
        if (t is not None and not t.speech and not t.failed and not self._ended
                and t.revision < 0 and not t.incoming and t.pending is None
                and t.turn_id not in self._finals and self._pipe.minimum_epoch > t.playback_epoch):
            t.playback_epoch = t.capture_epoch = self._pipe.minimum_epoch

    async def consume(self, turn_id, playback_epoch):
        require_int(playback_epoch, 'playback_epoch', 0)
        if type(turn_id) is not str or not turn_id.strip():
            raise ValueError('invalid turn_id')
        out = []
        async with self._lock:
            if self._ended or self._pipe.revoked.is_set() or turn_id in self._finals or turn_id in self._failed_turns:
                return out
            t = self._turn
            if (t and not t.failed and t.turn_id not in self._finals
                    and (t.turn_id != turn_id or playback_epoch not in (t.capture_epoch, t.playback_epoch))):
                return out
            if not t or t.turn_id != turn_id:
                self._turn = _Turn(turn_id, playback_epoch, playback_epoch)
            now = self._clock()
            self._check_input()
            frame = self._pipe.pop_rx()
            if frame:
                await self._frame(frame, now, out)
            else:
                await self._boundary(now, out)
        return out

    async def _drain(self, now, out):
        if self._tail and not self._turn:
            self._tail.clear()
            self._fail('unaddressed_tail', now, out)
            return
        while self._tail:
            await self._frame(self._tail.popleft(), now, out)
            if self._turn.failed:
                self._tail.clear()

    async def _close_input(self, now, out):
        await self._drain(now, out)
        if self._pipe.completion is not None:
            if self._turn and not self._turn.failed:
                self._accept_finals(now, out)
            self._pipe.completion.close_input()
        if self._loss:
            self._report_loss(now, out)
        elif self._turn:
            await self._boundary(now, out)

    async def finish(self, now_ms):
        require_int(now_ms, 'now_ms', 0)
        self._freeze(now_ms)
        self._pipe.stop()
        out = []
        async with self._lock:
            if self._finished:
                return out
            await self._close_input(now_ms, out)
            t = self._turn
            self._finished = True
            if t and t.failed:
                return out
            if self._loss:
                self._fail('input_loss', now_ms, out)
            elif not t or not t.frames:
                self._fail('no_input', now_ms, out)
            elif not t.speech:
                self._speech_event(out, 'no_speech', now_ms)
            elif t.turn_id not in self._finals:
                self._speech_event(out, 'awaiting_final', now_ms)
        return out
