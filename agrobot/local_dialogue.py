"""Local inference protocols. Only the application owns drafts and audio permits."""

import asyncio
import json
import re
from copy import deepcopy
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Event
from uuid import uuid4

from .audio_buffers import require_int
from .agro_template import legacy_readback
from .dialog_plan import field_descriptor
from .field_values import field_spec, needs_spoken
from .legacy_fields import legacy_measurement
from .interruption import InterruptionTrace
from .interruption_target import PlaybackKey, accepts_event
from .knowledge import _invalid_number, _unique_object
from .question_state import Attempt, Context, Event as QuestionEvent, resolution_key
from .reference_facts import answers_request
from .readback import correction_body
from .understanding import TurnContext, request_for, response_schema, validate


def _text(value):
    return type(value) is str and bool(value.strip())


def _same(a, b):
    # Python otherwise accepts e.g. True for a version of 1.
    if type(a) is not type(b):
        return False
    if type(a) is dict:
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if type(a) is list:
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return a == b


class _LocalModel:
    def __init__(self, backend):
        self.backend = backend

    def capabilities(self):
        # capabilities is a local metadata read, never a model load or probe.
        try:
            info = self.backend.capabilities() if self.backend is not None else {}
            model, version = info.get('model'), info.get('version')
            available = info.get('available') is True and _text(model) and _text(version)
            cap = dict(available=available, model=model, version=version,
                       reason=None if available else info.get('reason') or 'model_unavailable')
            return self._describe(cap, info)
        except Exception:
            return self._describe(dict(available=False, model=None, version=None, reason='metadata_error'), {})

    def _describe(self, cap, info):
        return cap


class LocalLLM(_LocalModel):

    def generate(self, request, stop):
        if stop.is_set():
            return None
        if request.get('task') == 'interpret':
            raw = self.backend.generate_structured(request, response_schema(request), stop)
            if type(raw) is not str or len(raw) > 32768 or stop.is_set():
                return None
            return json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_number)
        return deepcopy(self.backend.generate(request, stop))


class LocalTTS(_LocalModel):
    def _describe(self, cap, info):
        cap.update(mode=info.get('mode'), free_synthesis=info.get('free_synthesis') is True)
        if not cap['free_synthesis'] or cap['mode'] not in ('streaming', 'whole_phrase'):
            cap.update(available=False, reason=cap['reason'] or 'unsupported_voice')
        return cap

    def stream(self, text, stop, deliver, acknowledged):
        # One pool job owns the iterator, including cleanup after a late next().
        if stop.is_set():
            return
        self.stream_frames(self.backend.synthesize(text, stop), stop, deliver, acknowledged)

    @staticmethod
    def stream_frames(source, stop, deliver, acknowledged):
        frames = iter(source)
        try:
            for pcm in frames:
                acknowledged.clear()
                if stop.is_set():
                    return
                deliver(pcm)
                acknowledged.wait()
                if stop.is_set():
                    return
        finally:
            close = getattr(frames, 'close', None)
            if close is not None:
                close()


@dataclass
class _Response:
    address: dict
    state: dict
    final: dict
    read_guard: Callable | None = None
    checked_question: dict | None = None
    stop: Event = field(default_factory=Event)
    acknowledged: Event = field(default_factory=Event)
    draft: dict | None = None
    question: dict | None = None
    selection: Attempt | None = None
    permit: dict | None = None
    committed: bool = False
    reason: str | None = None
    frames: asyncio.Queue | None = None
    workers: dict = field(default_factory=dict)
    interruption: InterruptionTrace | None = None
    first_write: asyncio.Event | None = None
    reselect: bool = False
    token: str | None = None
    choice: object = None

    @property
    def target(self):
        return PlaybackKey(self.address['session_id'], self.address['turn_id'], *self.key)

    @property
    def key(self):
        return self.address['response_id'], self.address['playback_epoch']


def _current_quote(hit, text):
    return (type(hit) is dict and hit.get('scope') in ('manager', 'campaign')
            and all(_text(hit.get(k)) for k in ('owner_id', 'document_id', 'locator'))
            and type(hit.get('version')) is int and hit['version'] > 0
            and not any(hit.get(k) for k in ('expired', 'conflict', 'revoked', 'stale'))
            and hit.get('fragment') == text)


def _reference_only(hit, final, state):
    if hit.get('commercial') is not False:
        return False
    # Optional application evidence is never sent to or accepted from the LLM.
    # It can narrow permission, not override the neutral declaration grammar.
    bound = 'reference_basis' in state
    if bound:
        expected = dict(purpose='neutral_fact', final=final, reference=hit)
        if not _same(state['reference_basis'], expected):
            return False
    return answers_request(hit['fragment'], final['text'], bound=bound)


def _supported(answer, request, state):
    if type(answer) is not dict or set(answer) != {'kind', 'question_id', 'text', 'references'}:
        return False
    text = answer['text']
    if not _text(text) or not re.search('[а-яёА-ЯЁ]', text):
        return False
    pending = request['clarifications']
    if answer['kind'] == 'question':
        q = pending[0] if pending else request['question']
        return (q is not None and answer['references'] == [] and text == q['text']
                and answer['question_id'] == q['question_id'])
    refs = request['references']
    if (answer['kind'] != 'reference' or answer['question_id'] is not None or pending
            or len(refs) != 1 or not _same(refs, answer['references'])):
        return False
    # Only an unambiguous original KnowledgeStore fragment, never a paraphrase.
    hit = refs[0]
    return _current_quote(hit, text) and _reference_only(hit, request['final'], state)


def _needs_correction(row, schema=None):
    # Unknown wording is not evidence that a readback contains no value.
    text = ' '.join(row['text'].casefold().split()).removesuffix('?').rstrip()
    if row.get('item_id'):
        text = text.removeprefix(row['item_id'].casefold() + ': ')
    elif row.get('table_key'):
        return False  # Asking for the address, not verifying a value.
    if schema is not None:
        try:
            spec = field_spec(schema, row.get('table_key'), row['field'])
            if not legacy_measurement(schema, row.get('table_key'), row['field'], spec):
                question = field_descriptor(spec)['question']
                return needs_spoken(spec) and text != ' '.join(question.casefold().split()).removesuffix('?').rstrip()
        except (TypeError, KeyError, ValueError):
            return True
    return legacy_readback(row['field'], text)


def _matches_correction(old, selected, final, card, state=None):
    source = {k: final[k] for k in ('turn_id', 'revision', 'text')}
    if (not selected or selected['question_id'] == old['question_id']
            or not _location(old) or _location(selected) != _location(old)
            or not _same(selected.get('source'), source)):
        return False

    state = state or {}
    schema = state.get('schema')
    if schema is not None:
        try:
            spec = field_spec(schema, old['table_key'], old['field'])
            if legacy_measurement(schema, old['table_key'], old['field'], spec):
                schema = None
        except (TypeError, KeyError, ValueError):
            return False
    return correction_body(old['field'], old['item_id'], old['text'], selected['text'], final['text'],
                           card=card, table=old['table_key'], schema=schema,
                           at=state.get('at'), timezone=state.get('timezone')) is not None


def _location(row):
    keys = ('table_key', 'item_id', 'field')
    if (type(row) is dict and all(k in row for k in keys) and _text(row['field'])
            and (row['item_id'] is None or _text(row['item_id']))
            and (_text(row['table_key']) or row['table_key'] is row['item_id'] is None)):
        return tuple(row[k] for k in keys)


def _resolution(row):
    address = _location(row)
    if not address:
        return None
    key = row.get('question_id')
    if address[0] is not None and address[1] is None and not _text(key):
        return None
    return resolution_key(address, key)


def _open(row, resolved):
    key = _resolution(row)
    return row['field'] not in resolved and not any(key and key == _resolution(r) for r in resolved)


def _queue_rows(queue, question, clarifications):
    rows = {}
    for row in clarifications + ([] if question is None else [question]):
        key = row['question_id']
        q = queue.questions.get(key)
        kind = 'base' if row is question else 'clarification'
        if (key in rows or not q or q.kind != kind or q.address != _location(row)
                or not _same(q.source, row.get('source'))):
            return None
        rows[key] = row
    # A restored ID and source do not authorize a different readback.
    for key, text in queue.correction_texts.items():
        if key in rows and rows[key]['text'] != text:
            del rows[key]
    return rows


def _interrupted_readbacks(queue, rows, resolved, schema=None):
    # A cancelled selection does not undo a previous playback interruption.
    # Direct player events may predate a dialogue and have no recorded text.
    readbacks = {}
    for index in reversed(range(len(queue.history))):
        attempt = queue.history[index]
        if attempt.is_recap or attempt.status not in ('aborted', 'delivery_unknown'):
            continue
        key = attempt.question_id
        q = queue.questions[key]
        if (queue.statuses[key] not in ('planned', 'selected', 'aborted', 'delivery_unknown')
                or q.is_resolved(resolved) or q.address in readbacks):
            continue
        text = attempt.text or rows.get(key, {}).get('text', '')
        old = dict(question_id=key, table_key=q.table_id, item_id=q.item_id, field=q.field, text=text)
        if _needs_correction(old, schema) or (key in rows and _needs_correction(rows[key], schema)):
            old['local_playback'] = attempt.text is not None and index >= queue.attempt_history_start
            readbacks[q.address] = old
    return readbacks


def _preferred_clarification(queue, rows, readbacks, final, resolved, card, state=None):
    if not readbacks and not any(k in queue.correction_texts and k not in rows for k in queue.queue):
        return None
    independent = None
    for key in queue.queue:
        q = queue.questions[key]
        if q.kind != 'clarification' or q.is_resolved(resolved) or key not in rows:
            continue
        old = readbacks.get(q.address)
        if old and _matches_correction(old, rows[key], final, card, state):
            return key
        if not old and independent is None:
            independent = key
    return independent


def _reject(reason):
    return dict(status='rejected', reason=reason)


_END = object()


class DialogueSession:
    def __init__(self, pipeline, pool, llm, tts, *, attempt_id, session_id, line_id,
                 current, clock_ms, timeout_ms, questions=None, check_session=None, individual=None):
        require_int(timeout_ms, 'timeout_ms', 1)
        self._scope = dict(attempt_id=attempt_id, session_id=session_id, line_id=line_id)
        if not all(map(_text, self._scope.values())):
            raise ValueError('Invalid dialogue address')
        if questions is not None and not questions.matches(**self._scope):
            raise ValueError('Foreign question session')
        if check_session is not None and check_session.questions is not questions:
            raise ValueError('Foreign check session')
        if individual is not None and individual.questions is not questions:
            raise ValueError('Foreign individual session')
        self._individual = individual
        self._line_speed = None
        self._checks = check_session
        self._questions = questions
        pipeline.claim_dialogue(session_id, self)
        self._pipe, self._pool = pipeline, pool
        self._llm, self._tts = llm, tts
        self._current, self._clock = current, clock_ms
        self._timeout = timeout_ms / 1000
        self._seen = {}
        self._closed = False
        self._retry_turn = None
        self._unselected_turn = None
        self._active = None
        self._sent = None
        self._interrupted_question = None
        self.trace = []

    @property
    def pending_key(self):
        if self._active and not self._active.committed:
            return self._active.target

    async def _run(self, work, name, fn, *args):
        if self._closed or self._pipe.revoked.is_set() or work.stop.is_set():
            raise asyncio.CancelledError
        loop = asyncio.get_running_loop()
        work.workers[name] = None

        def exited(at_ms):
            work.workers[name] = at_ms
            if work.interruption:
                work.interruption.mark('stopped', at_ms, component=name)

        def invoke():
            try:
                return fn(*args)
            finally:
                loop.call_soon_threadsafe(exited, self._clock())

        return await self._pool.run(invoke, workers=self._pipe.workers)

    def _delivery(self, work, kind):
        event = QuestionEvent(kind, None, work.selection.question_id, *work.key)
        speaking = work.interruption is not None and work.interruption.speech_started_ms is not None
        effects = self._questions.apply(event, Context(False, speaking, False, set(), (), False), **self._scope)
        for effect in effects:
            self._record(work, effect.kind, question_id=effect.question_id, fact_ids=effect.fact_ids)

    def closed(self):
        if self._closed:
            return
        self._closed = True
        if self._line_speed is not None:
            self._line_speed.speed.close()
        if self._active:
            self._release(self._active, 'closed')
        if self._sent and self._sent.selection:
            self._delivery(self._sent, 'delivery_unknown')
            self._sent = None
        completion = self._pipe.completion
        if self._individual is not None:
            try:
                self._individual.capture(completion.speech.final_sources() if completion else ())
            except Exception:
                # A failed extra proof must never suppress local capture or socket teardown.
                self.trace.append(dict(kind='individual_capture_failed', at_ms=self._clock()))
        checked = None
        if self._checks is not None:
            checked = self._checks.close(publish_result=completion is None)
        if completion is not None:
            # После отзыва звука _state() уже не разрешает речь. Для среза нужны
            # исходные факты и последняя известная доставка, а не разрешение говорить.
            view = self._current()
            if view is None:
                view = checked
            if type(view) is not dict or any(view.get(k) != v for k, v in self._scope.items()):
                return
            if checked is not None and view is not checked:
                # У проверяющего может быть полная карточка, у голоса — только её версия.
                for k in ('owner_id', 'campaign_id', 'contact_id', 'run_id', 'call_id', 'plan_version',
                          'snapshot_id', 'card_version', 'facts_state'):
                    if k in view and k in checked and not _same(view[k], checked[k]):
                        return
                view = dict(checked | view, dialogue_checks=checked['dialogue_checks'])
            completion.capture(view=view, questions=self._questions)

    def interrupted(self, trace, reason):
        work = next((w for w in (self._active, self._sent)
                     if w and accepts_event(w.target, trace.key)), None)
        if not work:
            return
        work.interruption = trace
        if work.token:
            self._line_speed.speed.receipt(work.token, 'playback_aborted')
        now = self._clock()
        for name, end in work.workers.items():
            trace.worker(name, end)
        question_id = work.draft and work.draft['question_id']
        if question_id and work.committed:
            if work.selection:
                self._delivery(work, 'playback_aborted')
            else:
                self._interrupted_question = work.question
        self._record(work, 'interrupted', question_id=question_id,
                     new_epoch=trace.key.playback_epoch + 1, reason=reason)
        if work is self._sent:
            self._sent = None
        else:
            self._release(work, work.reason or 'cancelled')
        if work.frames is not None:
            trace.mark('buffer', now, component='synthesis')
            while not work.frames.empty():
                work.frames.get_nowait()
            trace.mark('empty', self._clock(), component='synthesis')
            if work.reason != 'sent':
                work.frames.put_nowait(_END)

    def _record(self, work, kind, **details):
        self.trace.append(dict(work.address, kind=kind, at_ms=self._clock(), **deepcopy(details)))

    def _state(self, continuing=None, *, for_release=False):
        try:
            state = self._current()
            if (state['active'] is not True or type(state['can_speak']) is not bool
                    or (not for_release and not state['can_speak'])
                    or any(state[k] != v for k, v in self._scope.items())
                    or not _text(state['turn_id'])):
                return None
            status = None
            if self._questions is not None and (
                    state.get('owner_id', self._questions.owner_id) != self._questions.owner_id
                    or any(type(state.get(k, False)) is not bool
                           for k in ('human_speaking', 'robot_speaking', 'expired'))):
                return None
            if self._questions is not None and not for_release:
                if state.get('human_speaking', False) is not False or state.get('expired', False) is not False:
                    return None
                robot = state.get('robot_speaking', False)
                if continuing is not None and continuing.selection:
                    status = self._questions.playback_status(continuing.selection.question_id, continuing.key)
                    if status not in ('committed', 'playing'):
                        return None
                if robot is not False and not (robot is True and status == 'playing'):
                    return None
            for key in ('revision', 'playback_epoch', 'card_version'):
                require_int(state[key], key, 0)
            snapshot = {k: state[k] for k in ('turn_id', 'revision', 'playback_epoch',
                        'card_version', 'question', 'clarifications', 'resolved', 'references')}
            if status == 'playing':
                # Only future clarifications may drift after the player starts.
                rows = snapshot['clarifications']
                if type(rows) is not list:
                    return None
                key = continuing.selection.question_id
                current = [row for row in rows if row['question_id'] == key]
                original = continuing.state['clarifications']
                if not _same(current, [row for row in original if row['question_id'] == key]):
                    return None
                snapshot['clarifications'] = original
            for key in ('owner_id', 'final_text', 'reference_basis', 'card', 'schema', 'at', 'timezone'):
                if key in state:
                    snapshot[key] = state[key]
            return deepcopy(snapshot)
        except Exception:
            return None  # The application cannot confirm permission.

    def _check_correction(self, work, answer_kind='question'):
        old = work.checked_question if self._questions is not None else self._interrupted_question
        if old and 'item_id' in old:
            if (answer_kind != 'question'
                    or ((self._questions is None or old['local_playback'])
                        and work.key[1] != self._pipe.minimum_epoch)
                    or not _matches_correction(old, work.question, work.final, work.state.get('card'), work.state)):
                return False
        work.checked_question = old
        return True

    def _allowed(self, work, answer=None):
        if self._active is not work or work.stop.is_set():
            return False
        if work.read_guard and not work.read_guard():
            return False
        current = self._state(work if work.committed else None)
        if not current:
            return False
        version = work.state['card_version']
        if self._checks is not None and self._checks.candidate_only(version, current['card_version']):
            # Only the unconfirmed draft changed. Still compare all spoken inputs.
            work.state['card_version'] = current['card_version']
            if not work.committed:
                work.address['card_version'] = current['card_version']
        future = False
        if work.selection and self._checks is not None:
            original = work.state['clarifications']
            rows = current['clarifications']
            future = (type(rows) is list and len(rows) == len(original) + 1
                      and _same(rows[:-1], original)
                      and self._checks.queued(work.address['turn_id'], rows[-1:])
                      and rows[-1]['question_id'] != work.selection.question_id
                      and _same(work.state, current | {'clarifications': original}))
            if future:
                # Once committed, this addition belongs to the next turn, even before frame zero.
                current['clarifications'] = original
        if work.committed:
            return _same(work.state, current)
        if work.selection and not self._questions.current(work.selection, {_resolution(r) for r in work.state['resolved']}):
            # Re-select locally, never resubmit the accepted final.
            if future:
                self._retry_turn = work.address['turn_id']
            return False
        if work.key[1] != self._pipe.minimum_epoch:
            return False
        if work.draft is not None:
            answer = work.draft
        kind = answer.get('kind') if type(answer) is dict else None
        if not self._check_correction(work, kind):
            # Only a newly interrupted output can reopen an admitted final.
            if self._questions is None and work.checked_question is not self._interrupted_question:
                self._retry_turn = work.address['turn_id']
            return False
        return _same(work.state, current)

    def _resolved_on_release(self, work):
        current = self._state(for_release=True)
        if (not current or current.get('owner_id') != work.state.get('owner_id')
                or current['card_version'] < work.state['card_version']
                or current['playback_epoch'] < work.state['playback_epoch']
                or type(current['resolved']) is not list):
            return set()
        if current['turn_id'] == work.final['turn_id']:
            if current['revision'] < work.final['revision']:
                return set()
            if (current['revision'] == work.final['revision']
                    and current.get('final_text', work.final['text']) != work.final['text']):
                return set()
        addresses = {_resolution(row) for row in current['resolved']}
        return set() if None in addresses else addresses

    def _release(self, work, reason):
        if self._active is work:
            self._active = None
            if work.first_write is not None:
                work.first_write.set()
            work.reason = reason
            if reason == 'sent':
                self._sent = work
            else:
                if work.selection and not work.committed:
                    addresses = self._resolved_on_release(work)
                    self._questions.commit_audio(work.selection, work.key, addresses, None)
                elif work.selection and not work.interruption:
                    self._delivery(work, 'delivery_unknown')
                work.stop.set()
                work.acknowledged.set()
            self._record(work, reason)

    async def _abort(self, work, reason):
        if self._active is work:
            if work.committed:
                work.reason = reason
                cleared = await self._pipe.cancel(*work.key)
                self._record(work, 'flush', sent=cleared)
                if not cleared:
                    return _reject('flush_unconfirmed')
            else:
                self._release(work, reason)
        return _reject(work.reason or reason)

    async def cancel(self, response_id, playback_epoch):
        if type(playback_epoch) is not int or not _text(response_id):
            return False
        for work in (self._active, self._sent):
            if work and work.key == (response_id, playback_epoch):
                return self._pipe.interrupt(work.target, speech_started_ms=None,
                                            reason='response_cancel')
        return False

    def _accept_final(self, final, identity):
        turn = final['turn_id']
        first = turn not in self._seen
        self._seen[turn] = identity
        self._retry_turn = None
        self._unselected_turn = None
        if first and self._checks is not None:
            self._checks.submit(final, purpose='dialog_check', address=None, fragment=None)

    def _valid_final(self, final):
        return (type(final) is dict and final.get('kind') == 'final' and _text(final.get('text'))
                and _text(final.get('turn_id')) and all(final.get(k) == v for k, v in self._scope.items())
                and all(type(final.get(k)) is int and final[k] >= 0 for k in ('revision', 'playback_epoch')))

    def read_state(self, final, *, accept=False):
        if self._closed or not self._valid_final(final):
            return None
        state = self._state(for_release=True)
        turn = final['turn_id']
        identity = final['revision'], final['text'], final['playback_epoch']
        if (not state or any(state[k] != final[k] for k in ('turn_id', 'revision', 'playback_epoch'))
                or state.get('final_text', final['text']) != final['text']
                or final['playback_epoch'] < self._pipe.minimum_epoch
                or self._seen.get(turn, identity) != identity):
            return None
        if turn not in self._seen:
            if not accept:
                return None
            self._accept_final(final, identity)
        return state

    def withdraw_read(self, response_id, *, only_unstarted=False):
        work = self._active
        if not work or not work.read_guard or work.key[0] != response_id:
            return
        if work.committed:
            self._pipe.withdraw_read(self, work.target, only_unstarted=only_unstarted)
        else:
            self._release(work, 'cancelled')

    def read_started(self, response_id):
        synthesis = self._pipe.stats().synthesis
        return bool(synthesis and synthesis.response_id == response_id and synthesis.first_sent_ms is not None)

    def read_available(self):
        return self._active is None and self._state() is not None

    def playback_done(self, event):
        """Player acknowledgement only. Synthesized and sent are not delivery."""
        work = self._sent
        if (self._closed or not work or not work.read_guard or work.interruption
                or type(event) is not dict or type(event.get('playback_epoch')) is not int
                or any(k in event and not _same(event[k], work.address[k]) for k in ('revision', 'card_version'))
                or any(event.get(k) != work.address[k] for k in (*self._scope, 'turn_id',
                                                                 'response_id', 'playback_epoch'))):
            return False
        if event.get('kind') not in ('playback_done', 'playback_aborted', 'delivery_unknown'):
            return False
        self._sent = None
        self._record(work, event['kind'])
        return event['kind'] == 'playback_done' and work.read_guard()

    async def _play_read(self, final, response_id, text, reference, guard):
        # Only the read executor supplies evidence here. No model draft is accepted.
        state = self.read_state(final)
        if not state or not self.read_available() or not guard():
            return _reject('stale_read')
        if not self._pipe.bind_dialogue_epoch(self, final['playback_epoch']):
            return _reject('stale_final')
        address = dict(self._scope, turn_id=final['turn_id'], revision=final['revision'],
                       response_id=response_id, playback_epoch=final['playback_epoch'],
                       card_version=state['card_version'])
        work = _Response(address, state, final, read_guard=guard)
        work.draft = dict(address, kind='reference' if reference else 'wait', question_id=None,
                          text=text, references=[reference] if reference else [])
        self._active = work
        self._record(work, 'draft_checked', references=work.draft['references'], question_id=None)
        auth = await self.authorize(work.draft)
        if 'permit' not in auth:
            return auth
        return await self.play(auth['permit'])

    async def interpret(self, final, context):
        """A model selects cited slots, never an address, a write or a permission."""
        if (self._closed or self._active or not self._valid_final(final) or final['turn_id'] in self._seen
                or type(context) is not TurnContext or type(context.card_version) is not int):
            return _reject('invalid_or_duplicate_final')
        final, context = deepcopy(final), deepcopy(context)
        try:
            targets = {key: route.target for key, route in context.routes.items()}
            request = request_for(final['text'], context.brief, targets)
        except (ValueError, AttributeError, TypeError):
            return _reject('invalid_scope')
        state = self.read_state(final, accept=True)
        if (not state or state['card_version'] != context.card_version
                or not self._pipe.bind_dialogue_epoch(self, final['playback_epoch'])):
            return _reject('stale_final')
        address = dict(self._scope, turn_id=final['turn_id'], revision=final['revision'],
                       playback_epoch=final['playback_epoch'], response_id=uuid4().hex,
                       card_version=state['card_version'], snapshot_id=context.snapshot_id)
        work = _Response(address, state, final)
        self._active = work
        cap = self._llm.capabilities()
        self._record(work, 'interpret', llm=cap)
        result = dict(kind='clarify', items=[])
        try:
            if cap['available'] and _same(context.approved_model, (cap['model'], cap['version'])):
                async with asyncio.timeout(self._timeout):
                    answer = await self._run(work, 'llm', self._llm.generate, request, work.stop)
                if _same(cap, self._llm.capabilities()):
                    result = validate(answer, final['text'], targets)
        except asyncio.CancelledError:
            self._release(work, 'cancelled')
            raise
        except Exception as error:
            self._record(work, 'interpretation_unavailable', error=type(error).__name__)
        if self._active is not work or work.stop.is_set() or not _same(state, self.read_state(final)):
            self._release(work, 'stale_interpretation')
            return _reject('stale_interpretation')
        self._release(work, 'interpreted')
        if result['kind'] == 'clarify':
            self._retry_turn = final['turn_id']
        return dict(status='interpreted', scope=address, **result)

    async def propose(self, final, *, context, question, clarifications, resolved, references):
        if self._closed or self._pipe.revoked.is_set() or not self._valid_final(final):
            return _reject('invalid_final')
        turn = final['turn_id']
        identity = final['revision'], final['text'], final['playback_epoch']
        if turn in self._seen:
            if identity != self._seen[turn]:
                return dict(status='review', reason='conflicting_final')
            newly_available = (self._unselected_turn == turn and self._checks is not None
                               and self._checks.queued(turn, clarifications))
            if (self._retry_turn != turn and not newly_available) or self._active is not None:
                return _reject('duplicate_final')
        state = self._state()
        inputs = dict(question=question, clarifications=clarifications, resolved=resolved, references=references)
        if (not state or final['playback_epoch'] < self._pipe.minimum_epoch
                or any(state[k] != final[k] for k in ('turn_id', 'revision', 'playback_epoch'))
                or state.get('final_text', final['text']) != final['text']
                or not all(_same(state[k], v) for k, v in inputs.items()) or type(context) is not str
                or not all(type(v) is list for v in (clarifications, references, resolved))):
            return _reject('stale_final')
        if self._individual is not None and (self._individual.dialogue.stopped or self._individual.closing(turn)):
            # Availability and completed questionnaires only allow a technical closing
            # through the normal delivery and barge-in gates.
            from .dual_free import GOODBYE
            if (not self._individual.closing(turn) or self._active or self._sent or turn in self._seen
                    or not self._pipe.bind_dialogue_epoch(self, state['playback_epoch'])):
                return _reject('closed')
            self._seen[turn] = identity
            address = dict(self._scope, turn_id=turn, revision=final['revision'], response_id=uuid4().hex,
                           playback_epoch=final['playback_epoch'], card_version=state['card_version'])
            work = self._active = _Response(address, state, deepcopy(final))
            work.draft = dict(address, kind='goodbye', question_id=None, references=[], text=GOODBYE)
            self._record(work, 'draft_checked', references=[], question_id=None)
            return dict(status='proposed', reason=None, draft=deepcopy(work.draft))
        questions = clarifications + ([] if question is None else [question])
        if any(type(q) is not dict or not all(_text(q.get(k)) for k in ('field', 'text', 'question_id'))
               for q in questions):
            return _reject('invalid_question')
        if self._questions is not None:
            if any(not _resolution(r) for r in questions + resolved):
                return _reject('invalid_question_address')
            pending = self._questions.state
            rows = _queue_rows(pending, state['question'], state['clarifications'])
            if rows is None:
                return _reject('question_mismatch')
            addresses = {_resolution(r) for r in state['resolved']}
        request = deepcopy(dict(final=final, context=context, references=references,
                                question=question if question and _open(question, resolved) else None,
                                clarifications=[q for q in clarifications if _open(q, resolved)]))
        selected = next(iter(request['clarifications']), request['question'])
        address = dict(self._scope, turn_id=turn, revision=final['revision'], response_id=uuid4().hex,
                       playback_epoch=final['playback_epoch'], card_version=state['card_version'])
        work = _Response(address, state, request['final'], question=selected)
        if self._active is not None:
            # A known bad correction must not displace a pending good one.
            if self._questions is not None:
                readbacks = _interrupted_readbacks(pending, rows, addresses, state.get('schema'))
                preferred = _preferred_clarification(pending, rows, readbacks, work.final, addresses,
                                                      state.get('card'), state)
                if preferred:
                    work.question = rows[preferred]
                work.checked_question = readbacks.get(_location(work.question))
            if not self._check_correction(work):
                return _reject('stale_correction')
            previous = await self._abort(self._active, 'superseded')
            if previous['reason'] == 'flush_unconfirmed':
                return previous
            if self._active is not None or turn in self._seen or not _same(state, self._state()):
                return _reject('superseded')
            if self._questions is not None:
                pending = self._questions.state
        free_turn = (self._individual is not None and self._individual.dialogue.free
                     and not questions and not references and self._questions is not None
                     and not pending.open_ids() and not pending.active and not pending.answer_owner)
        if self._questions is not None and not free_turn:
            readbacks = _interrupted_readbacks(pending, rows, addresses, state.get('schema'))
            preferred = _preferred_clarification(pending, rows, readbacks, work.final, addresses,
                                                  state.get('card'), state)
            queue = self._questions.select(addresses, correction_id=preferred)
            if not queue:
                first = turn not in self._seen
                self._accept_final(final, identity)
                if first:
                    self._unselected_turn = turn
                return _reject('no_selection')
            work.selection = queue.active
            if work.selection.question_id not in rows:
                self._questions.commit_audio(work.selection, work.key, set(), None)
                return _reject('question_mismatch')
            work.question = rows[work.selection.question_id]
            readbacks = _interrupted_readbacks(queue, rows, addresses, state.get('schema'))
            work.checked_question = readbacks.get(_location(work.question))
        if not self._check_correction(work):
            if work.selection:
                self._questions.commit_audio(work.selection, work.key, set(), None)
            return _reject('stale_correction')
        if work.selection:
            chosen = work.selection.question_id
            ordered = [chosen] + [k for k in queue.queue if k != chosen
                                  and queue.questions[k].address not in readbacks]
            request['clarifications'] = [rows[k] for k in ordered if k in rows
                                         and queue.questions[k].kind == 'clarification']
            if request['question'] and request['question']['question_id'] not in ordered:
                request['question'] = None
        if work.checked_question and 'item_id' in work.checked_question:
            request['references'] = []
        if work.question and state.get('schema') is not None:
            try:
                # Only this field reaches local generation. Never send the whole card or
                # let the model choose a position or a new address.
                spec = field_spec(state['schema'], work.question.get('table_key'), work.question['field'])
                request['field_spec'] = field_descriptor(spec)
            except (TypeError, ValueError, KeyError):
                if work.selection:
                    self._questions.commit_audio(work.selection, work.key, set(), None)
                return _reject('invalid_question_address')
        # A rejected selection must not advance the playback generation.
        if not self._pipe.bind_dialogue_epoch(self, state['playback_epoch']):
            if work.selection:
                self._questions.commit_audio(work.selection, work.key, set(), None)
            return _reject('stale_final')
        self._accept_final(final, identity)
        self._active = work
        cap = self._llm.capabilities()
        if not cap['available']:
            return await self._abort(work, cap['reason'])
        # An authorized semantic draft is another input to the live validators.
        # It never wins against an application-owned reference or clarification.
        individual = self._individual
        mapped = individual is not None and (free_turn or not individual.dialogue.free)
        choice = self._line_speed.take(work) if mapped and self._line_speed is not None else None
        answer = None
        if choice and choice.source in ('early_text','semantic_audio') and choice.valid():
            if free_turn:
                answer = dict(kind='free', question_id=None, text=choice.text, references=[])
            elif (work.question and work.selection and work.question['text'] == choice.text
                  and individual.dialogue.selected and
                  individual.dialogue.selected['id'] == work.selection.question_id):
                answer = dict(kind='question', question_id=work.selection.question_id,
                              text=choice.text, references=[])
            if answer is not None:
                work.choice = choice
        try:
            async with asyncio.timeout(self._timeout):
                if answer is None:
                    self._record(work, 'generate', llm=cap)
                    if mapped:
                        answer = await self._run(work, 'llm', individual.generate,
                                                 self._llm.backend, deepcopy(request), work.stop)
                    else:
                        answer = await self._run(work, 'llm', self._llm.generate, deepcopy(request), work.stop)
        except asyncio.CancelledError:
            await self._abort(work, 'cancelled')
            raise
        except TimeoutError:
            return await self._abort(work, 'llm_timeout')
        except Exception:
            return await self._abort(work, 'llm_error')
        if not self._allowed(work, answer):
            return await self._abort(work, 'stale_generation')
        if free_turn:
            from .dual_free import prepare, validate as validate_free
            try:
                prompt = prepare(self._individual.dialogue, final['text'], self._individual.script)
                checked = dict(kind='free',question_id=None,references=[],text=validate_free(answer['text'],prompt))
                if not _same(answer,checked):
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                return await self._abort(work,'unsupported_answer')
        elif not _supported(answer, request, state) or (work.selection and answer['kind'] != 'question'):
            return await self._abort(work, 'unsupported_answer')
        # A map entry replaces PCM only after the normal Qwen question check.
        if (choice and choice.source == 'map' and choice.audio and choice.valid()
                and choice.text == answer['text'] and answer['kind'] == 'question'):
            work.choice = choice
        work.draft = address | answer
        self._record(work, 'draft_checked', references=answer['references'], question_id=answer['question_id'])
        return dict(status='proposed', reason=None, draft=deepcopy(work.draft))

    async def authorize(self, draft):
        work = self._active
        if not work or not work.draft or work.permit or not _same(work.draft, draft):
            return _reject('invalid_draft')
        if not self._allowed(work):
            return await self._abort(work, 'stale_draft')
        work.permit = dict(work.draft, card_version=work.state['card_version'], permit_id=uuid4().hex)
        self._record(work, 'authorized')
        return dict(status='authorized', reason=None, permit=deepcopy(work.permit))

    def _voice_source(self, work):
        """Check the selected text and PCM together before committing the renderer."""
        choice = work.choice
        if choice:
            from .audio_frames import FRAME_BYTES, pcm_frames
            from time import monotonic_ns
            if (choice.text != work.permit['text'] or choice.expires <= monotonic_ns()
                    or not choice.valid()):
                return None
            if choice.audio:
                if (len(choice.audio) % FRAME_BYTES or not self._line_speed.synth
                        or self._line_speed.synth.voice_key != choice.voice):
                    return None
                return self._tts.stream_frames, pcm_frames(choice.audio)
        return self._tts.stream, work.permit['text']

    async def play(self, permit):
        work = self._active
        if not work or not work.permit or work.committed or not _same(work.permit, permit):
            return _reject('invalid_permit')
        try:
            cleared = await self._pipe.wait_clear()
        except asyncio.CancelledError:
            if not work.committed:
                await self._abort(work, 'cancelled')
            raise
        if work.committed or self._active is not work or not _same(work.permit, permit):
            return _reject('invalid_permit')
        if not cleared:
            return await self._abort(work, 'flush_unconfirmed')
        if not self._allowed(work):
            return await self._abort(work, 'stale_permit')
        cap = self._tts.capabilities()
        self._record(work, 'voice', tts=cap)
        if not cap['available']:
            return await self._abort(work, cap['reason'])
        source_pair = self._voice_source(work)
        if source_pair is None:
            # Do not silently relabel stale prepared text as a regular reply.
            self._retry_turn = work.address['turn_id']
            return await self._abort(work, 'individual_reselect')
        def begin():
            return self._pipe.commit(work.address['turn_id'], *work.key, mode=cap['mode'],
                                     allowed=lambda: self._allowed(work),
                                     release=lambda reason: self._release(work, reason))

        if work.selection:
            resolved = {_resolution(r) for r in work.state['resolved']}
            replaces = work.checked_question and work.checked_question['question_id']
            accepted = self._questions.commit_audio(
                work.selection, work.key, resolved, begin, replaces=replaces, text=work.question['text'],
                card_version=work.state['card_version'],
                resolved_on_rejection=lambda: self._resolved_on_release(work))
        else:
            accepted = begin()
        if not accepted:
            return await self._abort(work, 'commit_rejected')
        work.committed = True
        if self._line_speed is not None and self._line_speed.turn == work.final['turn_id']:
            work.first_write = asyncio.Event()
        self._sent = None
        if self._interrupted_question is work.checked_question:
            self._interrupted_question = None
        loop = asyncio.get_running_loop()
        frames = work.frames = asyncio.Queue(maxsize=2)

        def offer(pcm):
            if not work.stop.is_set():
                frames.put_nowait(pcm)

        def deliver(pcm):
            loop.call_soon_threadsafe(offer, pcm)

        def finished(task):
            if not task.cancelled() and task.exception() is not None:
                self._record(work, 'voice_error', error=type(task.exception()).__name__)
            if not work.interruption:
                frames.put_nowait(_END)

        stream, source = source_pair
        producer = asyncio.create_task(self._run(
            work, 'tts', stream, source, work.stop, deliver, work.acknowledged))
        producer.add_done_callback(finished)
        count = 0
        try:
            async with asyncio.timeout(self._timeout):
                while self._allowed(work):
                    pcm = await frames.get()
                    if not self._allowed(work):
                        break
                    if pcm is _END:
                        await producer
                        if count and self._pipe.end(*work.key, count - 1) and not work.stop.is_set():
                            return dict(work.address, status='synthesized', reason=None)
                        return await self._abort(work, 'invalid_end')
                    if not await self._pipe.wait_space(*work.key) or not self._allowed(work):
                        break
                    if (count == 0 and work.first_write is None and self._individual is not None
                            and not self._individual.frame(permit)):
                        # No frame has reached the sender. Discard only this synthesis, without
                        # advancing the VAD epoch. Reuse the same authoritative ASR final.
                        self._pipe.withdraw_read(self, work.target, only_unstarted=True)
                        if self._active is work or not await self._pipe.wait_clear():
                            return _reject('flush_unconfirmed')
                        self._retry_turn = final_turn = work.address['turn_id']
                        self._record(work, 'individual_reselect', source_turn=final_turn)
                        return _reject('individual_reselect')
                    if not self._pipe.enqueue(*work.key, count, pcm):
                        return await self._abort(work, 'frame_rejected')
                    if count == 0 and work.first_write is not None:
                        await work.first_write.wait()
                        if work.reselect:
                            if self._active is work or not await self._pipe.wait_clear():
                                return _reject('flush_unconfirmed')
                            self._retry_turn = work.address['turn_id']
                            self._record(work, 'individual_reselect', source_turn=self._retry_turn)
                            return _reject('individual_reselect')
                        if not work.token or work.stop.is_set():
                            return await self._abort(work, 'revoked')
                    count += 1
                    work.acknowledged.set()
        except asyncio.CancelledError:
            await self._abort(work, 'cancelled')
            raise
        except TimeoutError:
            return await self._abort(work, 'tts_timeout')
        except Exception:
            return await self._abort(work, 'tts_error')
        return await self._abort(work, 'stale_output')
