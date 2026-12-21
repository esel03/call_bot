"""ADR-003. One private, preemptible cache per comparison run. No media or tools.

Use a dedicated spare LocalTTS on a bounded worker for render(). The live
worker stays independent. Only after the usual Dialogue.play commit may its
producer ask consume() for a complete phrase. No hit means normal live TTS.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
from threading import Event, RLock
from time import monotonic_ns
from uuid import uuid4

from .audio_frames import SLIN16, encode_frame
from .interruption_target import PlaybackKey
from .local_dialogue import LocalTTS
from .series import paired


def _text(value):
    return type(value) is str and bool(value.strip())


def _identity(event):
    keys = ('session_id', 'attempt_id', 'line_id', 'turn_id')
    if not all(_text(event.get(k)) for k in keys):
        raise ValueError('incomplete speech address')
    return tuple(event[k] for k in keys)


def _signature(event, context, phrase):
    # Compare ALL fields, including extra qualifiers. No truthiness, number
    # coercion, punctuation stripping or reliance on an intent label alone.
    if (not _text(event.get('text')) or not _text(phrase) or len(phrase) > 1024
            or type(event.get('playback_epoch')) is not int or event['playback_epoch'] < 0
            or type(event.get('revision')) is not int or event['revision'] < 0
            or type(context) is not dict or not all(k in context for k in (
                'meaning', 'negated', 'numbers', 'units', 'address', 'rights', 'question', 'voice'))
            or type(context['negated']) is not bool or not _text(context['meaning'])
            or not _text(context['voice']) or not context['address'] or not context['rights']
            or type(context['numbers']) is not list or type(context['units']) is not list):
        raise ValueError('incomplete candidate')
    return (event['playback_epoch'], event['text'], phrase,
            json.dumps(context, sort_keys=True, allow_nan=False, ensure_ascii=False))


@dataclass
class _Private:
    token: str
    owner: tuple
    signature: tuple
    stop: Event
    frames: list
    started: bool = False
    ready: bool = False
    final_revision: int | None = None


class EarlySynthesis:
    def __init__(self, *, enabled=False, max_frames=100):
        if type(enabled) is not bool or type(max_frames) is not int or not 1 <= max_frames <= 250:
            raise ValueError('ADR-003 configuration')
        self.enabled = enabled
        self._limit = max_frames
        self._lock = RLock()
        self._slot = None
        self._rendering = False
        self._live = 0
        self._previous = {}
        self._closed = set()
        self._events = []

    def _note(self, token, reason):
        self._events.append(dict(candidate_id=token, reason=reason, at_ns=monotonic_ns()))

    def _discard(self, reason):
        item = self._slot
        if item:
            self._slot = None
            item.stop.set()
            item.frames.clear()
            self._note(item.token, reason)

    def observe(self, event, context, phrase, *, capabilities):
        """Consume only SpeechSession's published partial/final events.

        Two distinct consecutive matching revisions establish stability. A
        final validates the cache but never plays it or returns audio.
        """
        if not self.enabled:
            return None
        owner = _identity(event)
        with self._lock:
            item = self._slot
            own = item is not None and item.owner == owner
            final = event.get('kind') == 'final'
            if owner in self._closed and not (own and final):
                return None
            if (not all(capabilities.get(k) is True for k in ('available', 'partial', 'final'))
                    or event.get('kind') not in ('partial', 'final')):
                self._previous.pop(owner, None)
                if final:
                    self._closed.add(owner)
                if own:
                    self._discard('unavailable')
                return None
            try:
                signature = _signature(event, context, phrase)
            except (TypeError, ValueError):
                self._previous.pop(owner, None)
                if own:
                    self._discard('invalid')
                if final:
                    self._closed.add(owner)
                return None
            revision = event['revision']
            prior, old = self._previous.get(owner, (-1, None))
            if final:
                self._closed.add(owner)
                self._previous.pop(owner, None)
                if own:
                    if (item.signature != signature or revision < prior or not item.ready
                            or item.final_revision not in (None, revision)):
                        self._discard('final_mismatch_or_late')
                    else:
                        item.final_revision = revision
                return None
            if revision < prior:
                return None
            if own and item.signature != signature:
                self._discard('revised')
            if revision == prior:
                if signature != old:
                    self._previous[owner] = (revision, None)
                return None
            self._previous[owner] = (revision, signature)
            if signature != old or self._slot or self._live or self._rendering:
                return None
            token = uuid4().hex
            self._slot = _Private(token, owner, signature, Event(), [])
            self._note(token, 'created')
            return token

    def render(self, token, spare: LocalTTS):
        """Synchronous spare worker. Late completion cannot publish into another slot."""
        with self._lock:
            item = self._slot
            if not item or token != item.token or item.started or self._live or self._rendering:
                return False
            item.started = True
            self._rendering = True
        ack = Event()

        def store(pcm):
            try:
                encode_frame(pcm, SLIN16)
                with self._lock:
                    if item is self._slot and len(item.frames) < self._limit:
                        item.frames.append(pcm)
                    elif item is self._slot:
                        self._discard('overflow')
            finally:
                ack.set()

        try:
            if spare.capabilities()['available'] is not True:
                raise ValueError('unavailable')
            spare.stream(item.signature[2], item.stop, store, ack)
        except Exception:
            with self._lock:
                if self._slot is item:
                    self._discard('synthesis_error')
            return False
        finally:
            with self._lock:
                self._rendering = False
        with self._lock:
            if self._slot is not item:
                return False
            if not item.frames or item.stop.is_set():
                self._discard('empty')
                return False
            item.ready = True
            return True

    def consume(self, final, context, phrase, target):
        """One-shot, after normal commit only. target is the committed PlaybackKey."""
        with self._lock:
            item = self._slot
            if not item or _identity(final) != item.owner or item.final_revision is None:
                return None
            try:
                matches = (type(target) is PlaybackKey and final.get('kind') == 'final'
                           and item.final_revision == final.get('revision')
                           and item.signature == _signature(final, context, phrase)
                           and (target.session_id, target.turn_id, target.playback_epoch) == (
                               final['session_id'], final['turn_id'], final['playback_epoch']))
            except (TypeError, ValueError, AttributeError):
                matches = False
            if not matches or self._live:
                self._discard('stale')
                return None
            self._slot = None
            self._note(item.token, 'used')
            return tuple(item.frames)

    def stream_committed(self, tts: LocalTTS, final, context, target, phrase, stop, deliver, acknowledged):
        """DialogueSession.play worker entry, in place of LocalTTS.stream after commit.

        Never commit a second time. Reuse the same bounded queue, cancellation
        signal and per-frame backpressure as the live producer.
        """
        if (type(target) is not PlaybackKey or final.get('kind') != 'final' or not _text(phrase)
                or not _text(final.get('text')) or type(final.get('revision')) is not int
                or final['revision'] < 0 or type(final.get('playback_epoch')) is not int
                or (target.session_id, target.turn_id, target.playback_epoch) != (
                    final.get('session_id'), final.get('turn_id'), final.get('playback_epoch'))):
            raise ValueError('not a committed final')
        frames = self.consume(final, context, phrase, target) if self.enabled and not stop.is_set() else None
        with self.live():
            if stop.is_set():
                return
            if frames is None:
                return tts.stream(phrase, stop, deliver, acknowledged)
            for pcm in frames:
                acknowledged.clear()
                if stop.is_set():
                    return
                deliver(pcm)
                acknowledged.wait()

    @contextmanager
    def live(self):
        """Acquire without waiting for speculative inference or its cancellation."""
        with self._lock:
            self._live += 1
            self._discard('preempted')
        try:
            yield
        finally:
            with self._lock:
                self._live -= 1

    def cancel(self, session_id, *, turn_id=None):
        with self._lock:
            for owner in list(self._previous) + ([self._slot.owner] if self._slot else []):
                if owner[0] == session_id and turn_id in (None, owner[-1]):
                    self._previous.pop(owner, None)
                    self._closed.add(owner)
                    if self._slot and self._slot.owner == owner:
                        self._discard('cancelled')

    def stats(self):
        with self._lock:
            events = [e.copy() for e in self._events]
            created = {e['candidate_id'] for e in events if e['reason'] == 'created'}
            drops = {e['candidate_id'] for e in events if e['reason'] not in ('created', 'used')}
            return dict(enabled=self.enabled, events=events, pending=bool(self._slot or self._rendering),
                        live_active=bool(self._live),
                        created=len(created), discarded=len(drops),
                        discard_percent=100 * len(drops) / len(created) if created else None)


class RunSamples:
    """Start at first frame, finish on last close; samples are bytes, not RSS deltas."""
    def __init__(self, series, cache):
        if cache.enabled != (series.data['variant'] == 'early'):
            raise ValueError('wrong variant')
        self.series, self.cache = series, cache
        self.start = series.mark('first_frame')
        self.stop = None
        self.samples = []
        self.labels = {}

    def sample(self, process_bytes, accelerator_bytes):
        if self.stop is not None or any(type(n) is not int or n < 0 for n in (process_bytes, accelerator_bytes)):
            raise ValueError('memory measurement')
        self.samples.append((monotonic_ns(), process_bytes, accelerator_bytes))

    def close(self):
        if self.stop is None:
            self.stop = self.series.mark('last_session_closed')

    def annotate(self, episode_id, *, number_errors, noise_stops, audio_ref):
        if (episode_id in self.labels or not _text(audio_ref)
                or any(type(n) is not int or n < 0 for n in (number_errors, noise_stops))):
            raise ValueError('annotation')
        self.labels[episode_id] = (number_errors, noise_stops, audio_ref)

    def finish(self):
        run = self.series.data
        if 'resources' in run:
            raise ValueError('already closed')
        self.close()
        stop = self.stop
        stats = self.cache.stats()
        if (not self.samples or not self.labels or stats['pending'] or stats['live_active']
                or any(not self.start <= e['at_ns'] <= stop for e in stats['events'])
                or set(self.labels) != {r['episode_id'] for r in run['episodes']}):
            raise ValueError('incomplete samples')
        run['resources'] = dict(start_ns=self.start, end_ns=stop, samples=self.samples.copy(),
                                labels=self.labels.copy(), candidates=stats,
                                process_mib=max(s[1] for s in self.samples) / 2**20,
                                accelerator_mib=max(s[2] for s in self.samples) / 2**20,
                                number_errors=sum(a[0] for a in self.labels.values()),
                                noise_stops=sum(a[1] for a in self.labels.values()))
        return run['resources']


def compare(base, experiment):
    if experiment['variant'] != 'early' or any('resources' not in run for run in (base, experiment)):
        raise ValueError('missing ADR-003 evidence')
    result = paired(base, experiment)
    result.update(base_resources=base['resources'], early_resources=experiment['resources'])
    return result
