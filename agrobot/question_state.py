"""Pure question transitions. Only the player can attest to delivery."""
from copy import deepcopy
from dataclasses import dataclass, field, replace


_RECHECK = ('aborted', 'delivery_unknown', 'done')


def resolution_key(address, question_id):
    # A missing lot is not a shared field: each source has its own question.
    if address[0] is not None and address[1] is None:
        return (*address, question_id)
    return address


@dataclass(frozen=True)
class Question:
    question_id: str
    table_id: str | None
    item_id: str | None
    field: str
    source: str | dict
    turn_id: str
    kind: str

    def __post_init__(self):
        parts = [self.question_id, self.field, self.turn_id]
        if self.table_id is not None or self.item_id is not None:
            parts.append(self.table_id)
            if self.item_id is not None or self.kind != 'clarification':
                parts.append(self.item_id)
        if self.kind not in ('base', 'clarification', 'recap') or not all(
                type(v) is str and v.strip() for v in parts):
            raise ValueError('Invalid question')
        source = self.source
        if type(source) is str and source.strip():
            return
        if (type(source) is not dict or set(source) != {'turn_id', 'revision', 'text'}
                or source['turn_id'] != self.turn_id or type(source['revision']) is not int
                or source['revision'] < 0 or type(source['text']) is not str or not source['text'].strip()):
            raise ValueError('Invalid question source')

    @property
    def address(self):
        return self.table_id, self.item_id, self.field

    def is_resolved(self, resolved):
        return (self.question_id in resolved
                or resolution_key(self.address, self.question_id) in resolved)


@dataclass(frozen=True)
class Event:
    kind: str
    question: Question | None = None
    question_id: str | None = None
    response_id: str | None = None
    generation: int | None = None


@dataclass(frozen=True)
class Context:
    allowed: bool
    human_speaking: bool
    robot_speaking: bool
    resolved_ids: set[str]
    heard_facts: tuple[str, ...]
    expired: bool
    correction_id: str | None = None

    @property
    def can_speak(self):
        return self.allowed is True and self.human_speaking is False and self.robot_speaking is False


@dataclass(frozen=True)
class Effect:
    kind: str
    question_id: str | None = None
    fact_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Attempt:
    question_id: str
    status: str = 'selected'
    response_id: str | None = None
    generation: int | None = None
    is_recap: bool = False
    correction: bool = False
    text: str | None = None
    card_version: int | None = None

    def matches(self, event):
        return (event.question_id == self.question_id and event.response_id == self.response_id
                and type(event.generation) is int and event.generation == self.generation)


@dataclass
class State:
    questions: dict[str, Question] = field(default_factory=dict)
    statuses: dict[str, str] = field(default_factory=dict)
    queue: tuple[str, ...] = ()
    active: Attempt | None = None
    history: tuple[Attempt, ...] = ()
    post_call: tuple[str, ...] = ()
    recap_used: bool = False
    expired: bool = False
    finished: bool = False
    incomplete: bool = False
    interrupted: Attempt | None = None
    answer_owner: tuple[str | None, str | None, int | None] | None = None
    attempt_history_start: int = 0
    correction_texts: dict[str, str] = field(default_factory=dict)
    resolved_active_id: str | None = None
    restored_ids: tuple[str, ...] = ()

    def open_ids(self):
        return tuple(key for key in self.questions if self.statuses[key] in ('planned', *_RECHECK))

    def release(self, status):
        attempt = replace(self.active, status=status)
        self.history += (attempt,)
        key = attempt.question_id
        if not attempt.is_recap or key not in self.questions:
            # Delivery stays in history; only open questions need reevaluation.
            self.statuses[key] = ('resolved' if key == self.resolved_active_id
                                  and status in _RECHECK else status)
        self.active = None
        self.resolved_active_id = None

    def superseded(self, q):
        if q.kind != 'clarification' or type(q.source) is not dict:
            return False
        return any(key != q.question_id and self.questions[key].address == q.address
                   and self.questions[key].source == q.source for key in self.correction_texts)

    def exclude_superseded(self):
        for key in self.open_ids():
            if self.superseded(self.questions[key]):
                self.statuses[key] = 'superseded'
        self.queue = tuple(k for k in self.queue if self.statuses[k] != 'superseded')

    def copy(self):
        return replace(self, questions=deepcopy(self.questions), statuses=self.statuses.copy(),
                       correction_texts=self.correction_texts.copy())

    def next_id(self, correction_id=None):
        if self.active and self.active.correction:
            correction_id = self.active.question_id
        if correction_id in self.queue and self.questions[correction_id].kind == 'clarification':
            return correction_id
        return min(self.queue, key=lambda k: self.questions[k].kind != 'clarification', default=None)


def _resolve(s, ctx):
    active = s.active
    if (active and not active.is_recap and active.status != 'selected'
            and active.question_id in ctx.resolved_ids):
        s.resolved_active_id = active.question_id
    # Questions awaiting reevaluation are off the queue but still open.
    for key in ctx.resolved_ids:
        if key in s.queue or (key in s.questions and s.statuses[key] in _RECHECK):
            s.statuses[key] = 'resolved'
    s.queue = tuple(k for k in s.queue if k not in ctx.resolved_ids)


def _status(s, status):
    a = s.active = replace(s.active, status=status)
    # External questions may arrive with the same ID as an internal recap.
    if not a.is_recap or a.question_id not in s.questions:
        s.statuses[a.question_id] = status


def _post_call(s, key):
    s.statuses[key] = 'post_call'
    s.post_call += (key,)
    return Effect('post_call', key)


def _close(s, ctx):
    _resolve(s, ctx)
    effects = []
    for key in s.queue:
        if s.questions[key].kind == 'clarification':
            effects.append(_post_call(s, key))
        else:
            s.statuses[key] = 'cancelled'
    s.queue = ()
    s.finished = True
    s.incomplete = s.expired
    effects.append(Effect('finish_incomplete' if s.incomplete else 'finish'))
    return tuple(effects)


def _enqueue(s, q, ctx):
    if not q or q.kind == 'recap' or q.question_id in s.questions:
        return ()
    if s.finished and q.kind != 'clarification':
        return ()
    key = q.question_id
    s.questions[key] = deepcopy(q)
    if key in ctx.resolved_ids:
        s.statuses[key] = 'resolved'
    elif s.finished:
        return (_post_call(s, key),)
    elif s.superseded(q):
        s.statuses[key] = 'superseded'
    else:
        s.statuses[key] = 'planned'
        s.queue += (key,)
    return ()


def _resolve_answer(s, ctx):
    active = s.active
    if (active and active.status == 'selected' and not active.is_recap
            and active.question_id in ctx.resolved_ids):
        s.release('cancelled')
    _resolve(s, ctx)


def _choose(s, ctx, finishing):
    # A final can resolve other questions without granting a new turn.
    occupied = s.active is not None
    _resolve_answer(s, ctx)
    if occupied or s.expired:
        return ()
    if finishing:
        if s.queue or s.answer_owner is not None or ctx.human_speaking or ctx.robot_speaking:
            return ()
        if any(s.statuses[k] in _RECHECK for k in s.questions):
            return ()
        if s.recap_used or not ctx.heard_facts:
            return _close(s, ctx)
        if not ctx.can_speak:
            return ()
        key = 'recap'
        while key in s.statuses or key in ctx.resolved_ids:
            key += '_'
        effect = Effect('recap', key, tuple(ctx.heard_facts))
    else:
        key = s.next_id(ctx.correction_id)
        if key is None or not ctx.can_speak:
            return ()
        effect = Effect('selected', key)
    s.active = Attempt(key, is_recap=finishing, correction=not finishing and key == ctx.correction_id)
    s.statuses[key] = 'selected'
    return (effect,)


def _commit(s, e, ctx):
    a = s.active
    if (not a or a.status != 'selected' or a.question_id != e.question_id
            or type(e.response_id) is not str or not e.response_id.strip()
            or type(e.generation) is not int or e.generation < 0
            or any((h.response_id, h.generation) == (e.response_id, e.generation)
                   for h in s.history[s.attempt_history_start:])):
        return ()
    key = a.question_id
    s.active = replace(a, response_id=e.response_id, generation=e.generation)
    _resolve(s, ctx)
    if a.is_recap:
        eligible = (s.answer_owner is None and not s.queue and not s.recap_used
                    and bool(ctx.heard_facts))
    else:
        eligible = s.next_id() == key
    if s.expired or not ctx.can_speak or not eligible:
        s.release('cancelled')
        if not a.is_recap:
            s.statuses[key] = 'planned' if key in s.queue else 'resolved'
        return ()
    if a.is_recap:
        s.recap_used = True
    else:
        s.queue = tuple(k for k in s.queue if k != key)
    s.interrupted = None
    s.answer_owner = None
    _status(s, 'committed')
    return (Effect('play', key, tuple(ctx.heard_facts) if a.is_recap else ()),)


def _delivery(s, e, ctx):
    a = s.active
    if not a or not a.matches(e):
        return ()
    if e.kind == 'playback_started' and a.status == 'committed':
        _status(s, 'playing')
    elif e.kind == 'playback_done' and a.status == 'playing':
        if s.expired and s.answer_owner is None:
            s.release('done')
        else:
            _status(s, 'waiting')
            if not s.expired:
                return (Effect('wait_answer', a.question_id),)
    elif e.kind == 'processed' and a.status == 'waiting':
        s.release('processed')
        _resolve(s, ctx)
    elif a.status in ('committed', 'playing') and e.kind in ('playback_aborted', 'delivery_unknown'):
        s.release('aborted' if e.kind == 'playback_aborted' else 'delivery_unknown')
        s.interrupted = s.history[-1]
    return ()


def _reevaluate(s, e, ctx):
    key = e.question_id
    if key not in s.questions or s.statuses[key] not in _RECHECK:
        return
    last = next(a for a in reversed(s.history) if not a.is_recap and a.question_id == key)
    if not last.matches(e):
        return
    if key in ctx.resolved_ids:
        s.statuses[key] = 'resolved'
    else:
        s.statuses[key] = 'planned'
        pending = set(s.queue) | {key}
        s.queue = tuple(k for k in s.questions if k in pending)


def step(state: State, event: Event, context: Context) -> tuple[State, tuple[Effect, ...]]:
    s = state.copy()
    kind = event.kind
    effects = ()
    if kind == 'enqueue':
        effects = _enqueue(s, event.question, context)
    if s.finished:
        return s, effects

    s.expired |= context.expired
    # Speech can overlap an interruption. Keep its address through pauses,
    # without promoting an aborted playback to a delivered question.
    if context.human_speaking and s.answer_owner is None:
        owner = s.active if s.active and s.active.status != 'selected' else s.interrupted
        s.answer_owner = ((owner.question_id, owner.response_id, owner.generation)
                          if owner else (None, None, None))
    if (kind == 'processed' and (not s.active or s.active.status in ('selected', 'waiting'))
            and (event.generation is None or type(event.generation) is int)
            and s.answer_owner == (event.question_id, event.response_id, event.generation)):
        s.answer_owner = None
        if s.interrupted and s.interrupted.matches(event):
            # Only history, not the next answer, retains this playback address.
            s.interrupted = None
        _resolve_answer(s, context)
    if kind in ('select', 'finish'):
        effects = _choose(s, context, kind == 'finish')
    elif kind == 'commit':
        effects = _commit(s, event, context)
    elif kind == 'reevaluate':
        _reevaluate(s, event, context)
    elif kind in ('playback_started', 'playback_done', 'playback_aborted', 'delivery_unknown', 'processed'):
        effects = _delivery(s, event, context)
    elif kind not in ('enqueue', 'ack'):
        raise ValueError(kind)

    if s.expired:
        if s.active and s.active.status == 'selected':
            s.release('cancelled')
        elif s.active and s.active.status == 'waiting' and s.answer_owner is None:
            s.release('done')
        if s.active or s.answer_owner is not None:
            _resolve(s, context)
        else:
            effects = _close(s, context)
    return s, effects
