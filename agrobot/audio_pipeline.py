"""One event-loop owner per attempt, with a shared pool for blocking inference."""

import asyncio
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from threading import Event

from .audio_buffers import AudioBuffers, BufferStats, Frame, require_int
from .audio_frames import AudioFrameError, SLIN16, decode_frame, encode_frame
from .interruption import InterruptionTrace
from .interruption_target import PlaybackKey, accepts_event, resolve_interruption


class InferencePool:
    def __init__(self, max_workers, max_pending):
        require_int(max_workers, 'max_workers', 1)
        require_int(max_pending, 'max_pending', 0)
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._vad_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='vad')
        self._vad_jobs = set()
        self._stt_executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='stt')
        self._stt_jobs = set()
        self._limit = max_workers + max_pending
        self._jobs = set()
        self._closed = False

    async def run(self, fn, *args, workers=None):
        return await self._submit(self._executor, self._jobs, fn, args, workers)

    async def run_vad(self, fn, *args, workers=None):
        return await self._submit(self._vad_executor, self._vad_jobs, fn, args, workers)

    async def run_stt(self, fn, *args, workers=None):
        return await self._submit(self._stt_executor, self._stt_jobs, fn, args, workers)

    async def _submit(self, executor, jobs, fn, args, workers):
        if self._closed:
            raise RuntimeError('Inference pool closed')
        if len(jobs) >= self._limit:
            raise asyncio.QueueFull
        cancelled = Event()

        def invoke():
            if not cancelled.is_set():
                return fn(*args)

        # Keep even cancelled work charged until the executor dequeues it.
        job = asyncio.get_running_loop().run_in_executor(executor, invoke)
        jobs.add(job)
        job.add_done_callback(jobs.discard)
        if workers is not None:
            workers.add(job)
            job.add_done_callback(workers.discard)
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            cancelled.set()
            # shield() keeps the live worker charged. Its caller is gone,
            # so retrieve the stopped model's eventual exception on exit.
            job.add_done_callback(lambda future: None if future.cancelled() else future.exception())
            raise

    async def close(self):
        self._closed = True
        await asyncio.gather(*(asyncio.to_thread(executor.shutdown, cancel_futures=True)
                               for executor in (self._executor, self._vad_executor, self._stt_executor)))


@dataclass(frozen=True, slots=True)
class Message:
    kind: str
    turn_id: str
    revision: int
    payload: object


@dataclass(frozen=True, slots=True)
class Synthesis:
    session_id: str
    turn_id: str
    response_id: str
    epoch: int
    mode: str
    started_ms: int
    first_ready_ms: int | None = None
    finished_ms: int | None = None
    first_sent_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Trace:
    kind: str
    session_id: str
    at_ms: int
    turn_id: str | None = None
    response_id: str | None = None
    epoch: int | None = None
    sequence: int | None = None
    received_ms: int | None = None
    read_ms: int | None = None
    mode: str | None = None
    new_epoch: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class PipelineStats:
    rx: BufferStats
    tx: BufferStats
    needs_review: bool
    rejected_messages: int
    max_read_delay_ms: int | None
    missing_marks: int
    errors: tuple[str, ...]
    synthesis: Synthesis | None
    trace: tuple[Trace, ...]


_PRIORITY = {'control': 0, 'final': 0, 'partial': 1, 'background': 2}


class AudioPipeline:
    def __init__(self, media, pool, *, clock_ms, sleep_ms, max_frames=3,
                 max_audio_ms=60, max_messages=8, stall_ms=100):
        require_int(max_messages, 'max_messages', 1)
        self._buffers = AudioBuffers(max_frames, max_audio_ms, stall_ms)
        self._media = media
        self.pool = pool
        self.workers = set()
        self.revoked = Event()
        self.completion = None
        self.recording = None
        self._recording_task = None
        self._clock = clock_ms
        self._sleep = sleep_ms
        self._max_messages = max_messages
        self._messages = []
        self._revisions = {}
        self._cancelled_through = {}
        self._finals = set()
        self._rejected = 0
        self._trace = deque(maxlen=256)
        self._errors = deque(maxlen=32)
        self._missing = 0
        self._max_delay = None
        self._review = False
        self._synthesis = None
        self._active = False
        self._reader = self._sender = self._flush = self._cleanup = None
        self._sending_since = None
        self._stall_ms = stall_ms
        self._speech_close = None
        self._dialogue = None
        self._output_key = None
        self._retired = set()
        self.interruptions = deque(maxlen=256)
        self._release = None
        self._space = asyncio.Event()
        self._tx_limit = min(max_frames, max_audio_ms // SLIN16.frame_ms)

    def claim_speech(self, session_id, on_close):
        if (self._media.session_id != session_id or self._speech_close is not None
                or self._cleanup is not None):
            raise ValueError('Speech input unavailable for this session')
        self._speech_close = on_close
        # Only the claimed recognizer can deliver a final after transport stop.
        return self._offer_speech_final

    def claim_dialogue(self, session_id, dialogue):
        # Releasing an output must never reset the conversation's turn history.
        if self.session_id != session_id or self._dialogue is not None or self._cleanup is not None:
            raise ValueError('Dialogue unavailable for this session')
        self._dialogue = dialogue

    async def start(self):
        if self._reader is None and self._cleanup is None:
            self._owner = self._media.claim_pipeline(self._clock, self.close)
            self._reader = asyncio.create_task(self._read())

    def _running(self):
        return self._reader is not None and self._cleanup is None and not self.revoked.is_set()

    def stop(self):
        """Revoke input and output immediately; close() also joins cleanup."""
        if self._cleanup is not None:
            return
        self.revoked.set()
        self._active = False
        self._output_key = None
        self._released('closed')
        if self._speech_close is not None:
            self._speech_close(self._clock())
        if self._dialogue is not None:
            self._dialogue.closed()
        if self._sending_since is not None:
            self._errors.append('in-flight output unknown on close')
            self._review = True
        if self._reader is not None:
            now = self._clock()
            self._record_queue_stall('rx', now)
            self._record_queue_stall('tx', now)
        self._buffers.clear('rx')
        self._buffers.clear('tx')
        if self._speech_close is None:
            self._messages.clear()
            self._revisions.clear()
            self._finals.clear()
        else:
            self._messages[:] = [m for m in self._messages if m.kind == 'final']
        self._cancelled_through.clear()
        tasks = [t for t in (self._reader, self._sender, self._flush) if t is not None]
        for task in tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._cleanup = asyncio.create_task(self._finish(tasks))

    async def _finish(self, tasks):
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._reader is None:
            return  # An unstarted or rejected pipeline does not own the socket.
        try:
            await self._media.close(owner=self._owner)
        except Exception as error:
            self._errors.append(f'close: {type(error).__name__}')

    async def close(self):
        self.stop()
        # A malformed MEDIA_START can initiate close inside the reader itself.
        if asyncio.current_task() in (self._reader, self._sender, self._flush):
            return
        await asyncio.shield(self._cleanup)

    async def wait_drained(self):
        """After draining the RX tail, join only this call's actual executor jobs."""
        await self.close()
        while self.workers:
            await asyncio.wait(tuple(self.workers))
        if self.recording is not None and self.completion is not None:
            if self._recording_task is None:
                self._recording_task = asyncio.create_task(self._save_recording())
            await asyncio.shield(self._recording_task)

    def record_call(self, completion):
        """Only the live recognizer's checked VoiceCompletion may attach a recorder."""
        from .call_recording import CallRecording
        if (self.completion is not completion or self.recording is not None
                or completion.address['session_id'] != self.session_id):
            raise ValueError('Invalid recording attachment')
        try:
            self.recording = CallRecording.from_call(completion.db, completion.actor,
                                                     completion.address, self._clock())
        except (ValueError, KeyError, TypeError, PermissionError, sqlite3.Error) as exc:
            self._errors.append('recording attachment: ' + type(exc).__name__)
            self._review = True

    async def _save_recording(self):
        db, actor = self.completion.db, self.completion.actor
        try:
            for entry in self._dialogue.trace if self._dialogue is not None else ():
                self.recording.delivery(entry)
            path = db.execute('PRAGMA database_list').fetchone()[2]
            if path and not db.in_transaction:
                await asyncio.to_thread(self.recording.save_file, path, actor.copy())
            else:
                self.recording.save(db, actor)
            self.recording.saved = True
        except (ValueError, PermissionError, OSError, sqlite3.Error, TypeError, KeyError) as exc:
            # Missing material must not keep the transport, voice claim or heartbeat alive.
            self._errors.append('recording unavailable: ' + type(exc).__name__)
            self._review = True
            from .evidence import install, store_evidence
            try:
                install(db)
                store_evidence(db, actor, self.completion.address['attempt_id'],
                               events=[dict(event_id='media:unavailable', kind='recording_unavailable', at_ms=0)])
            except (ValueError, PermissionError, sqlite3.Error, OSError):
                self._errors.append('recording failure could not be persisted')

    async def _read(self):
        sequence = 0
        try:
            while self._running():
                pcm = await self._media.receiveAudio(owner=self._owner)
                if not self._running():
                    return
                received = self._media.received_ms
                read = self._clock()
                if type(read) is not int or read < 0:
                    self._missing += 1
                    read = None
                now = read if read is not None else self._clock()
                if type(received) is not int or not 0 <= received <= now:
                    self._missing += 1
                    received = None
                elif read is not None:
                    self._max_delay = max(self._max_delay or 0, read - received)
                # Bind speech to what existed at capture, not after delayed VAD.
                pending = self._dialogue.pending_key if self._dialogue else None
                targets = tuple(k for k in (self._output_key, pending) if k is not None)
                frame = Frame(sequence, encode_frame(pcm, SLIN16), SLIN16.frame_ms, received,
                              targets, self.minimum_epoch)
                accepted = self._buffers.push('rx', frame, now)
                if self.recording is not None:
                    self.recording.incoming(frame.sequence, frame.pcm, frame.received_ms, now, accepted)
                if not accepted:
                    self._review = True
                output = self._synthesis if self._active else None
                self._trace.append(Trace('rx' if accepted else 'rx_loss', self._media.session_id,
                                         now, output.turn_id if output else None,
                                         output.response_id if output else None,
                                         output.epoch if output else None, sequence, received, read))
                sequence += 1
                # A perpetually readable socket must still yield to other sessions.
                await asyncio.sleep(0)
        except Exception as error:
            self._errors.append(f'rx: {type(error).__name__}')
            self._review = True
            self.stop()

    def _record_queue_stall(self, direction, now):
        if self._buffers.stats(direction, now).stalled:
            self._errors.append(f'{direction} queue stalled')
            self._review = True

    def _send_stalled(self, now):
        return self._sending_since is not None and now - self._sending_since >= self._stall_ms

    def pop_rx(self):
        now = self._clock()
        self._record_queue_stall('rx', now)
        return self._buffers.pop_rx(now)

    def stats(self):
        now = self._clock()
        rx = self._buffers.stats('rx', now)
        tx = self._buffers.stats('tx', now)
        if self._send_stalled(now):
            tx = replace(tx, stalled=True)
        return PipelineStats(rx, tx, self._review or rx.stalled or tx.stalled,
                             self._rejected, self._max_delay, self._missing,
                             tuple(self._errors), self._synthesis, tuple(self._trace))

    def _reject(self):
        self._rejected += 1
        return False

    def offer(self, kind, turn_id, revision, payload):
        if not self._running():
            return self._reject()
        return self._enqueue(kind, turn_id, revision, payload)

    def _offer_speech_final(self, turn_id, revision, text):
        if self._reader is None:
            return self._reject()
        return self._enqueue('final', turn_id, revision, text)

    def discard_partial(self, turn_id):
        self._messages[:] = [m for m in self._messages
                             if not (m.turn_id == turn_id and m.kind == 'partial')]

    def _enqueue(self, kind, turn_id, revision, payload):
        if (type(kind) is not str or kind not in _PRIORITY
                or type(turn_id) is not str or not turn_id.strip()
                or type(revision) is not int or revision < 0):
            return self._reject()
        if kind in ('partial', 'final'):
            if turn_id in self._finals:
                return self._reject()
            previous = self._revisions.get(turn_id, -1)
            if revision < previous:
                return self._reject()
            if kind == 'partial' and revision <= max(previous, self._cancelled_through.get(turn_id, -1)):
                return self._reject()
        queue = self._messages
        if kind != 'background':
            queue[:] = [m for m in queue if not (m.kind == 'partial' and m.turn_id == turn_id
                                                and m.revision <= revision)]
        if len(queue) == self._max_messages:
            if _PRIORITY[kind] != 0:
                return self._reject()
            victim = next((i for i, m in enumerate(queue) if m.kind == 'partial'), None)
            if victim is None:
                victim = next((i for i, m in enumerate(queue) if m.kind == 'background'), None)
            if victim is None:
                return self._reject()
            queue.pop(victim)
            self._rejected += 1
        if kind == 'final':
            self._finals.add(turn_id)
            self._revisions.pop(turn_id, None)
            self._cancelled_through.pop(turn_id, None)
        elif kind == 'control' and turn_id not in self._finals:
            self._cancelled_through[turn_id] = max(revision, self._cancelled_through.get(turn_id, -1))
        elif kind == 'partial':
            self._revisions[turn_id] = revision
        queue.append(Message(kind, turn_id, revision, payload))
        queue.sort(key=lambda m: _PRIORITY[m.kind])
        return True

    def pop_message(self):
        return self._messages.pop(0) if self._messages else None

    def _mark(self, kind, now, sequence=None):
        s = self._synthesis
        self._trace.append(Trace(kind, s.session_id, now, s.turn_id, s.response_id,
                                 s.epoch, sequence, mode=s.mode))

    @property
    def session_id(self):
        return self._media.session_id

    def commit(self, turn_id, response_id, epoch, *, mode='whole_phrase', allowed=None, release=None):
        try:
            key = PlaybackKey(self.session_id, turn_id, response_id, epoch)
        except ValueError:
            return False
        current = self._media.playback_epoch
        if current is not None and epoch != current:
            self._trace.append(Trace('ignored', self.session_id, self._clock(), turn_id, response_id,
                                     epoch, reason='future_epoch' if epoch > current else 'stale_epoch'))
            return False
        if (not self._running() or self._active
                or (response_id, epoch) in self._retired
                or mode not in ('whole_phrase', 'streaming')
                or (allowed is not None and not allowed())
                or not self._media.begin(response_id, epoch, owner=self._owner)):
            return False
        self._output_key = key
        self._allowed, self._release = allowed, release
        self._sent = 0
        now = self._clock()
        self._synthesis = Synthesis(self._media.session_id, turn_id, response_id, epoch, mode, now)
        if self.recording is not None:
            work = self._dialogue._active if self._dialogue is not None else None
            self.recording.begin_output(turn_id, response_id, epoch, work.permit if work else None, now)
        self._active = True
        self._next = 0
        self._mark('commit', now)
        return True

    def _matches(self, response_id, epoch):
        if not self._active:
            return False
        try:
            key = PlaybackKey(self.session_id, self._synthesis.turn_id, response_id, epoch)
        except ValueError:
            return False
        return accepts_event(self._output_key, key)

    async def wait_space(self, response_id, epoch):
        while self._matches(response_id, epoch) and self._tx_limit:
            if self._buffers.stats('tx', self._clock()).queued_frames < self._tx_limit:
                return True
            self._space.clear()
            await self._space.wait()
        return False

    def enqueue(self, response_id, epoch, sequence, pcm):
        if (not self._matches(response_id, epoch) or self._synthesis.finished_ms is not None
                or type(sequence) is not int or sequence < self._next):
            return False
        if sequence > self._next:
            self._buffers.tx_gap(self._next, sequence - 1)
            return self._abort('gap', sequence)
        try:
            frame = Frame(sequence, encode_frame(pcm, SLIN16), SLIN16.frame_ms)
        except AudioFrameError:
            self._buffers.tx_gap(sequence, sequence)
            return self._abort('invalid_pcm', sequence)
        now = self._clock()
        if not self._buffers.push('tx', frame, now):
            return self._abort('overflow', sequence)
        if sequence == 0:
            self._synthesis = replace(self._synthesis, first_ready_ms=now)
        self._mark('ready', now, sequence)
        self._next += 1
        if self._sender is None or self._sender.done():
            self._sender = asyncio.create_task(self._send(response_id, epoch))
        return True

    def end(self, response_id, epoch, last_sequence):
        if (not self._matches(response_id, epoch) or self._synthesis.finished_ms is not None
                or type(last_sequence) is not int):
            return False
        if not self._next or last_sequence != self._next - 1:
            if last_sequence >= self._next:
                self._buffers.tx_gap(self._next, last_sequence)
            return self._abort('bad_end', last_sequence)
        now = self._clock()
        self._synthesis = replace(self._synthesis, finished_ms=now)
        self._mark('end', now, last_sequence)
        self._finish_output()
        return True

    def _released(self, reason):
        if self.recording is not None and self._synthesis is not None:
            s = self._synthesis
            self.recording.release(s.response_id, s.epoch, reason, self._clock())
        self._space.set()
        callback, self._release = self._release, None
        self._allowed = None
        if callback is not None:
            callback(reason)

    def _finish_output(self):
        s = self._synthesis
        if self._release is None or s.finished_ms is None or self._sent != self._next:
            return
        if self._media.finish_output(s.response_id, s.epoch, owner=self._owner):
            self._retired.add((s.response_id, s.epoch))
            self._active = False
            self._released('sent')
        else:
            self._abort('output_unavailable')

    async def _send(self, response_id, epoch):
        try:
            while self._matches(response_id, epoch):
                now = self._clock()
                delay = self._buffers.tx_delay_ms(now)
                if delay is None:
                    return
                if delay:
                    await self._sleep(delay)
                    continue
                self._record_queue_stall('tx', now)
                frame = self._buffers.pop_tx(now)
                self._space.set()
                pcm = decode_frame(frame.pcm, SLIN16)
                self._sending_since = now
                try:
                    work = self._dialogue._active if self._dialogue is not None else None
                    guards = {}
                    if work is not None and work.first_write is not None:
                        line = self._dialogue._line_speed
                        guards['write'] = lambda send, data: line.write(work, send, data)
                    sent = await self._media.sendAudio(response_id, epoch, frame.sequence, pcm,
                                                       owner=self._owner, allowed=self._allowed, **guards)
                finally:
                    now = self._clock()
                    if self._send_stalled(now):
                        self._errors.append('tx send stalled')
                        self._review = True
                    self._sending_since = None
                if sent and self.recording is not None:
                    self.recording.sent(response_id, epoch, frame.sequence, frame.pcm, now)
                if not self._matches(response_id, epoch):
                    return
                if not sent:
                    if work and work.reselect:
                        self._abort('cancel')
                        return
                    self._abort('send_rejected', frame.sequence)
                    return
                if frame.sequence == 0:
                    self._synthesis = replace(self._synthesis, first_sent_ms=now)
                self._mark('sent', now, frame.sequence)
                self._buffers.tx_sent(now, frame.duration_ms)
                self._sent += 1
                self._finish_output()
        except Exception as error:
            self._errors.append(f'tx: {type(error).__name__}')
            self._review = True
            self.stop()

    def observe_audible(self, key, at_ms):
        if type(at_ms) is not int or not 0 <= at_ms <= self._clock():
            return False
        for trace in reversed(self.interruptions):
            if accepts_event(trace.key, key):
                if trace.speech_started_ms is not None and at_ms < trace.speech_started_ms:
                    return False
                trace.mark('audible', at_ms)
                return True
        self._trace.append(Trace('ignored', self.session_id, self._clock(), reason='unknown_receiver_key'))
        return False

    @property
    def minimum_epoch(self):
        return self._media.playback_epoch or 0

    def bind_dialogue_epoch(self, dialogue, epoch):
        if (dialogue is None or dialogue is not self._dialogue or not self._running()
                or type(epoch) is not int or epoch < self.minimum_epoch):
            return False
        if self._active and epoch != self._media.playback_epoch:
            return False
        self._media.advance_epoch(epoch, owner=self._owner)
        return True

    def speech_started(self, frame):
        # A later, unrelated cancellation must not promote a delayed RX frame.
        epoch = frame.minimum_epoch
        for key in frame.targets:
            if self.interrupt(key, speech_started_ms=frame.received_ms):
                epoch = max(epoch, key.playback_epoch + 1)
                continue
            # response_cancel won the race after capture but before detection.
            for trace in reversed(self.interruptions):
                if accepts_event(trace.key, key):
                    trace.captured(frame.received_ms)
                    epoch = max(epoch, key.playback_epoch + 1)
                    break
        return epoch

    def interrupt(self, key, *, speech_started_ms, reason='speech_started'):
        decision = resolve_interruption(self._output_key, key)
        pending = self._dialogue.pending_key if self._dialogue else None
        now = self._clock()
        if not self._running() or not (decision.target or accepts_event(pending, key)):
            rejected = resolve_interruption(self._output_key or pending, key)
            self._trace.append(Trace('ignored', self.session_id, now,
                                     reason=rejected.reason if self._running() else 'closed'))
            return False
        if speech_started_ms is not None and (type(speech_started_ms) is not int
                                              or not 0 <= speech_started_ms <= now):
            self._trace.append(Trace('ignored', self.session_id, now, reason='invalid_time'))
            return False
        # Admission of future work is independent of an existing writer's lease.
        self._media.advance_epoch(key.playback_epoch + 1, owner=self._owner)
        self._retired.add((key.response_id, key.playback_epoch))
        trace = InterruptionTrace(key, speech_started_ms)
        self.interruptions.append(trace)
        self._trace.append(Trace('interrupted', self.session_id, now, key.turn_id, key.response_id,
                                 key.playback_epoch, new_epoch=key.playback_epoch + 1, reason=reason))
        if self._dialogue:
            self._dialogue.interrupted(trace, reason)
        if decision.target:
            self._abort('cancel', trace=trace)
        return True

    def _abort(self, reason, sequence=None, *, trace=None):
        self._active = False
        self._output_key = None
        now = self._clock()
        self._record_queue_stall('tx', now)
        self._buffers.clear('tx')
        if trace:
            for name in ('tx', 'gateway'):
                trace.mark('buffer', now, component=name)
            trace.mark('empty', self._clock(), component='tx')
        self._mark(reason, now, sequence)
        if reason != 'cancel':
            self._errors.append(reason)
            self._review = True
        # Never cancel a write already handed to the wire: clearAudio serializes
        # the flush behind it and blocks reuse on an unknown outcome.
        if (self._sender and self._sending_since is None
                and self._sender is not asyncio.current_task()):
            self._sender.cancel()
        s = self._synthesis

        def empty():
            trace.mark('empty', self._clock(), component='gateway')

        self._flush = self._media.start_clear(s.response_id, s.epoch, owner=self._owner,
                                              on_empty=empty if trace else None)
        if self._flush is not None:
            self._flush.add_done_callback(self._flush_finished)
        else:
            self._errors.append('flush unavailable')
            self._review = True
        self._released(reason)
        return False

    def _flush_finished(self, task):
        if task.cancelled() or task.exception() is not None or not task.result():
            self._errors.append('flush unconfirmed')
            self._review = True

    def withdraw_read(self, dialogue, key, *, only_unstarted):
        # Retire one read, not the whole turn. Barge-in still uses interrupt().
        if dialogue is not self._dialogue or not accepts_event(self._output_key, key):
            return
        if only_unstarted and (self._sent or self._sending_since is not None):
            return
        self._retired.add((key.response_id, key.playback_epoch))
        self._abort('cancel')

    async def cancel(self, response_id, epoch):
        key = self._output_key
        if (not key or type(response_id) is not str or type(epoch) is not int
                or (key.response_id, key.playback_epoch) != (response_id, epoch)):
            return False
        if not self.interrupt(key, speech_started_ms=None, reason='response_cancel') or self._flush is None:
            return False
        return await self.wait_clear()

    async def wait_clear(self):
        flush = self._flush
        if flush is None:
            return self._running()
        # Waiting does not propagate cancellation in either direction.
        await asyncio.wait((flush,))
        return (self._running() and flush is self._flush and not flush.cancelled()
                and flush.exception() is None and flush.result())
