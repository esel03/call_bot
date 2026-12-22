"""Opt-in ADR-003. One run/loop, one private slot across its conversations.

Construct ExperimentSpeech instead of SpeechSession and ExperimentDialogue
instead of DialogueSession, with speech=, experiment= and optionally confirmed=.
The latter is an application-owned synchronous, read-only snapshot function
of a published speech event. It must not infer, select, write, or call tools.
None means unknown. No answer or permission is inferred from this snapshot.

For line measurements pass a fresh Series. Supply actual memory readings via
run.samples.sample during capture. After all pipelines drain, close the run,
add aligned receiver episodes to Series and annotate/finish RunSamples. Never
use the internal frame times as first_content_ns or the audible tail.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict
import json
from time import monotonic_ns

from .early_synthesis import EarlySynthesis, RunSamples
from .local_dialogue import DialogueSession, LocalTTS, _same, _text
from .series import Series
from .speech import SpeechSession


def _json_value(value):
    # Do not let JSON collapse int keys into strings or tuples into lists.
    if type(value) is dict:
        return all(_text(k) and _json_value(v) for k, v in value.items())
    if type(value) is list:
        return all(_json_value(v) for v in value)
    return value is None or type(value) in (str, bool, int, float)


def confirmed_question(features):
    """Narrow experiment: only an exact, addressed application question.

    Return a detached snapshot including any additional qualifiers. The scope
    of the ASR event and the actual TTS identity are bound separately below.
    """
    if type(features) is not dict or not _json_value(features):
        raise ValueError('features')
    q, address, rights = (features.get(k) for k in ('question', 'address', 'rights'))
    numbers, units = features.get('numbers'), features.get('units')
    if (not _text(features.get('meaning')) or type(features.get('negated')) is not bool
            or type(numbers) is not list or type(units) is not list
            or not all(type(n) in (int, float) or _text(n) for n in numbers)
            or not all(map(_text, units))
            or type(address) is not dict or not _text(address.get('owner_id'))
            or type(address.get('card_version')) is not int or address['card_version'] < 0
            or type(rights) is not dict or rights.get('may_synthesize') is not True
            or type(q) is not dict or not all(_text(q.get(k)) for k in ('question_id', 'field', 'text'))
            or len(q['text']) > 1024
            or any(q.get(k) is not None and not _text(q[k]) for k in ('table_key', 'item_id'))
            or (q.get('item_id') is not None and q.get('table_key') is None)):
        raise ValueError('incomplete confirmed question')
    if any(k in address and not _same(address[k], q.get(k))
           for k in ('question_id', 'field', 'table_key', 'item_id')):
        raise ValueError('conflicting question address')
    if len(json.dumps(features, allow_nan=False, ensure_ascii=False)) > 16384:
        raise ValueError('oversize features')
    return deepcopy(features)


class VoiceExperiment:
    def __init__(self, *, enabled=False, spare=None, max_frames=100, series=None):
        self._cache = EarlySynthesis(enabled=enabled, max_frames=max_frames)
        if enabled:
            if type(spare) is not LocalTTS or not spare.capabilities()['available']:
                raise ValueError('independent LocalTTS required')
        elif spare is not None:
            raise ValueError('no spare in baseline')
        if series is not None and (type(series) is not Series
                                   or (series.data['variant'] == 'early') != enabled
                                   or series.data['episodes'] or series.data['marks']):
            raise ValueError('expected fresh matching series')
        self.series = series
        self.samples = None
        self._spare = spare
        self._executor = ThreadPoolExecutor(1, thread_name_prefix='adr003') if enabled else None
        self._job = None
        self._sessions = set()
        self._closed = False
        self._errors = 0
        self._renders = []

    @property
    def enabled(self):
        return self._cache.enabled

    def stats(self):
        stats = self._cache.stats()
        stats.update(used=sum(e['reason'] == 'used' for e in stats['events']),
                     errors=self._errors, render_intervals_ns=list(self._renders))
        return stats

    def _render(self, token):
        start = monotonic_ns()
        try:
            return self._cache.render(token, self._spare)
        finally:
            self._renders.append((start, monotonic_ns()))

    def _observe(self, pipe, event, context, caps):
        if not self.enabled or self._closed:
            return
        phrase = context['question']['text'] if context else None
        token = self._cache.observe(event, context, phrase, capabilities=caps)
        if token is None:
            return
        # No waiting queue behind an inference that has not actually exited.
        if self._job is not None and not self._job.done():
            self._cache.cancel(pipe.session_id, turn_id=event['turn_id'])
            return
        job = asyncio.get_running_loop().run_in_executor(self._executor, self._render, token)
        self._job = job
        pipe.workers.add(job)
        job.add_done_callback(pipe.workers.discard)

    async def close(self):
        if not self._closed:
            self._closed = True
            for session in self._sessions:
                self._cache.cancel(session)
            if self.samples is not None:
                self.samples.close()
        if self._job is not None:
            await asyncio.shield(self._job)
        if self._executor is not None:
            await asyncio.to_thread(self._executor.shutdown)
            self._executor = None
            if self.samples is not None:
                self.series.mark('private_workers', intervals_ns=self._renders, errors=self._errors)


class ExperimentSpeech(SpeechSession):
    """Tap accepted revisions, not raw STT results or the coalescing queue."""
    _observer = None

    async def _frame(self, frame, now, out):
        observer = self._observer
        if observer and observer.run.series is not None and observer.run.samples is None:
            observer.run.samples = RunSamples(observer.run.series, observer.run._cache)
            observer.run.series.mark('rx_capture', session_id=self._pipe.session_id,
                                     received_ms=frame.received_ms, sequence=frame.sequence)
        await super()._frame(frame, now, out)

    def _publish(self, kind, rev, text, now, out):
        before = len(out)
        super()._publish(kind, rev, text, now, out)
        if self._observer and len(out) > before and out[-1]['kind'] == kind:
            self._observer._published(out[-1])

    def _emit(self, out, kind, now, **fields):
        super()._emit(out, kind, now, **fields)
        if self._observer and kind in ('speech_started', 'review', 'ended'):
            self._observer.discard(fields.get('turn_id') if kind == 'review' else None)

    def _freeze(self, now):
        if self._observer:
            self._observer.discard()
        super()._freeze(now)


class ExperimentDialogue(DialogueSession):
    def __init__(self, pipeline, pool, llm, tts, *, speech, experiment, confirmed=None, **options):
        if (type(experiment) is not VoiceExperiment or experiment._closed
                or pipeline.session_id in experiment._sessions
                or not isinstance(speech, ExperimentSpeech) or speech._observer is not None
                or speech._pipe is not pipeline or speech._pool is not pool
                or any(options.get(k) != v for k, v in speech._address.items())
                or (confirmed is not None and not callable(confirmed))):
            raise ValueError('unbound experiment')
        if experiment.enabled and (type(tts) is not LocalTTS or tts.backend is experiment._spare.backend):
            raise ValueError('spare must be independent of live speech')
        super().__init__(pipeline, pool, llm, tts, **options)
        self.run = experiment
        self._speech = speech
        self._confirmed = confirmed
        self._lease = ExitStack()
        self._cached = None
        self._private_frames = []
        self._snapshot = None
        self.intervals = []
        self._final_ns = None
        self._cuts = []
        experiment._sessions.add(pipeline.session_id)
        speech._observer = self

    def discard(self, turn=None):
        self.run._cache.cancel(self._pipe.session_id, turn_id=turn)

    def _features(self, event):
        if (not self.run.enabled or self.run._closed or self._closed or self._confirmed is None
                or self._pipe.revoked.is_set() or event['playback_epoch'] < self._pipe.minimum_epoch
                or not all(self._speech._caps.get(k) is True for k in ('available', 'partial', 'final'))
                or (event['kind'] == 'final' and not self._speech.published(event))):
            return None
        voice = self._tts.capabilities()
        if not voice['available'] or not _same(voice, self.run._spare.capabilities()):
            return None
        try:
            features = self._confirmed(event.copy())
            if features is None:
                return None
            snapshot = confirmed_question(features)
            address = snapshot['address']
            if any(k in address and not _same(address[k], event[k])
                   for k in (*self._scope, 'turn_id', 'playback_epoch')):
                return None
            core = ('meaning', 'negated', 'numbers', 'units', 'address', 'rights', 'question')
            return dict({k: snapshot[k] for k in core}, voice=voice['model'], engine=voice,
                        qualifiers={k: v for k, v in snapshot.items() if k not in core})
        except Exception:
            self.run._errors += 1
            return None

    def _published(self, event):
        if event['kind'] == 'final':
            self._final_ns = event['turn_id'], monotonic_ns()
            if self.run.series is not None:
                self.run.series.mark('asr_final', **self._scope, turn_id=event['turn_id'],
                                     revision=event['revision'], playback_epoch=event['playback_epoch'])
        if not self.run.enabled or self._closed or self._pipe.revoked.is_set():
            return
        try:
            self.run._observe(self._pipe, event, self._features(event), self._speech._caps)
        except Exception:
            self.run._errors += 1
            self.discard(event['turn_id'])

    def _allowed(self, work, answer=None):
        if not super()._allowed(work, answer):
            return False
        if self._cached is work:
            # Media rechecks this same predicate immediately before each send.
            return (work.state['card_version'] == self._snapshot['address']['card_version']
                    and _same(self._snapshot, self._features(work.final)))
        return True

    def _voice_source(self, work):
        if not self.run.enabled:
            return super()._voice_source(work)
        frames = None
        permit = work.permit
        if work.committed and work.read_guard is None and permit['kind'] == 'question':
            context = self._features(work.final)
            if (context and self._allowed(work) and _same(context['question'], work.question)
                    and context['question']['question_id'] == permit['question_id']
                    and context['address']['owner_id'] == work.state.get('owner_id')
                    and context['address']['card_version'] == permit['card_version'] == work.state['card_version']):
                frames = self.run._cache.consume(work.final, context, permit['text'], work.target)
        # No await between one-shot extraction and excluding all speculation.
        # Applies also to read/wait/reference and a different live conversation.
        self._lease.enter_context(self.run._cache.live())
        if frames is None:
            return super()._voice_source(work)
        self._cached, self._snapshot = work, context
        self._record(work, 'private_frames', count=len(frames))
        # Distinct per response. Clearing an interrupted source must not let
        # a delayed iterator read a later response's frames.
        self._private_frames = list(frames)
        return LocalTTS.stream_frames, self._private_frames

    def _release(self, work, reason):
        if self._active is not work:
            return
        # Signal stop/ack before taking diagnostic snapshots. The source and
        # normal queue are both empty before interrupted() marks synthesis.
        super()._release(work, reason)
        self._private_frames.clear()
        self.discard(work.address['turn_id'])
        self._lease.close()
        cached = self._cached is work
        self._cached = self._snapshot = None
        if not work.committed:
            return
        synthesis = self._pipe.stats().synthesis
        if synthesis and synthesis.response_id == work.key[0]:
            final = self._final_ns
            self.intervals.append(dict(final_ns=final[1] if final and final[0] == synthesis.turn_id else None,
                                       release_ns=monotonic_ns(), cached=cached,
                                       reason=reason, **asdict(synthesis)))
            if self.run.series is not None:
                self.run.series.capture_pipeline(self._pipe)

    def interrupted(self, trace, reason):
        self.discard(trace.key.turn_id)
        self._cuts.append(trace)  # Keep the mutable source until actual worker and gateway exit.
        super().interrupted(trace, reason)

    def closed(self):
        self.discard()
        super().closed()

    async def drain(self):
        """After input finalization. Return actual traces for Series.add, not episodes."""
        await self._pipe.wait_drained()
        if self.run.series is not None:
            self.run.series.capture_pipeline(self._pipe)
            for trace in self._cuts:
                report = trace.report()
                self.run.series.mark('interruption', **(report | {'key': asdict(trace.key)}))
        return tuple(self._cuts)
