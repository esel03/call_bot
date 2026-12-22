"""One serialized question queue per call; no audio or permissions in a retry."""
from dataclasses import dataclass, replace
from threading import RLock

from .data_policy import DialogDisclosures
from .question_state import Context, Event, State, step


@dataclass(frozen=True)
class Snapshot:
    contact: tuple[str, str, str]
    address: tuple[str, str, str]
    state: State


def _restore(old):
    s = old.copy()
    a = s.active
    if a:
        status = {'selected': 'cancelled', 'waiting': 'done'}.get(a.status, 'delivery_unknown')
        s.release(status)
    for key in s.questions:
        if s.statuses[key] == 'cancelled':
            s.statuses[key] = 'planned'
    pending = tuple(k for k in s.questions if s.statuses[k] == 'planned')
    restored = State(s.questions, s.statuses, pending, history=s.history, post_call=s.post_call,
                     attempt_history_start=len(s.history), correction_texts=s.correction_texts)
    restored.exclude_superseded()
    restored.restored_ids = restored.open_ids()
    return restored


class QuestionSession:
    def __init__(self, *, owner_id, campaign_id, contact_id, attempt_id, session_id, line_id,
                 previous=None):
        self._contact = owner_id, campaign_id, contact_id
        self._address = attempt_id, session_id, line_id
        if not all(type(v) is str and v.strip() for v in self._contact + self._address):
            raise ValueError('Invalid question scope')
        self._lock = RLock()
        self.disclosures = DialogDisclosures()
        if previous is None:
            self._state = State()
        elif (not isinstance(previous, Snapshot) or previous.contact != self._contact
              or previous.address[0] == attempt_id):
            raise ValueError('Snapshot does not belong to a prior attempt of this contact')
        else:
            self._state = _restore(previous.state)

    def matches(self, *, attempt_id, session_id, line_id):
        return self._address == (attempt_id, session_id, line_id)

    @property
    def owner_id(self):
        return self._contact[0]

    @property
    def state(self):
        with self._lock:
            return self._state.copy()

    def snapshot(self):
        return Snapshot(self._contact, self._address, self.state)

    def apply(self, event, context, *, attempt_id, session_id, line_id):
        if not self.matches(attempt_id=attempt_id, session_id=session_id, line_id=line_id):
            return ()
        with self._lock:
            self._state, effects = step(self._state, event, context)
            return effects

    def _context(self, resolved, allowed):
        ids = {k for k, q in self._state.questions.items() if q.is_resolved(resolved)}
        return Context(allowed, False, False, ids, (), False)

    def select(self, resolved, *, correction_id=None):
        with self._lock:
            ctx = replace(self._context(resolved, True), correction_id=correction_id)
            self._state, effects = step(self._state, Event('select'), ctx)
            if effects and effects[0].kind == 'selected':
                return self._state.copy()

    def playback_status(self, question_id, pair):
        with self._lock:
            for attempt in (self._state.active, self._state.interrupted):
                if (attempt and attempt.question_id == question_id
                        and (attempt.response_id, attempt.generation) == pair):
                    return attempt.status

    def current(self, selection, resolved):
        with self._lock:
            if self._state.active is not selection:
                return False
            remaining = tuple(k for k in self._state.queue if not self._state.questions[k].is_resolved(resolved))
            return replace(self._state, queue=remaining).next_id() == selection.question_id

    def commit_audio(self, selection, pair, resolved, begin, *, replaces=None, text=None,
                     resolved_on_rejection=None, card_version=None):
        # Never publish a committed question before synchronous pipeline admission.
        with self._lock:
            if self._state.active is not selection:
                return False
            event = Event('commit', None, selection.question_id, *pair)
            question = self._state.questions[selection.question_id]
            if self._state.correction_texts.get(selection.question_id, text) != text:
                begin = None
            if replaces and (self._state.statuses.get(replaces) not in ('planned', 'aborted', 'delivery_unknown', 'done')
                             or type(text) is not str or not text.strip()
                             or self._state.questions[replaces].address != question.address
                             or question.kind != 'clarification' or type(question.source) is not dict):
                begin = None
            ctx = self._context(resolved, begin is not None)
            candidate, effects = step(self._state, event, ctx)
            if effects and not begin():
                # The final audio guard may have observed a newer card.
                if resolved_on_rejection is not None:
                    resolved = resolved_on_rejection()
                candidate, effects = step(self._state, event, self._context(resolved, False))
            elif effects:
                candidate.active = replace(candidate.active, text=text, card_version=card_version)
                if replaces:
                    candidate.statuses[replaces] = 'superseded'
                    candidate.correction_texts[selection.question_id] = text
                    candidate.exclude_superseded()
            self._state = candidate
            return bool(effects)
