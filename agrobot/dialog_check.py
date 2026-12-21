"""Per-call background checks. Only the owning event loop reads or publishes the draft."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, dataclass
from threading import BoundedSemaphore
from time import monotonic
from uuid import uuid4

from . import data_policy
from .agro_template import synthetic_contract
from .deepseek import CheckTransport, DeepSeekClient, validate_check
from .draft_proposal import Address, Proposal, Request, Snapshot, classify_proposal
from .facts import apply_fact, check_fragment_owner, fact_result, turn_bindings
from .question_state import Context, Event as QuestionEvent, Question


_WORKERS = 4
_POOL = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix='dialog-check')
_SLOTS = BoundedSemaphore(_WORKERS)
_SCOPE = ('owner_id', 'campaign_id', 'contact_id', 'attempt_id', 'session_id', 'line_id')
_TARGET = ('table_key', 'item_id', 'field')


class _Denied(Exception):
    pass


def _classify(req, options, result, snapshot):
    a = req.address
    for row in result['proposals']:
        if row['field'] != a.field:
            return 'foreign'
        if options is not None and row['value'] not in options:
            return 'invalid'
        p = Proposal(a, row['value'], row['source_start'], row['source_end'], row['quote'])
        reason = classify_proposal(req, p, snapshot)
        if reason != 'eligible':
            return reason
    return 'eligible'


@dataclass
class _Job:
    request: Request
    purpose: str
    final: dict
    address: dict
    deadline_ms: int
    options: tuple | None
    control: CheckTransport | None = None
    mode: str = 'LOCAL_ONLY'
    sent: bool = False
    timer: asyncio.TimerHandle | None = None

    @property
    def key(self):
        return self.request.address.request_id

    def source(self):
        a = self.request.address
        return dict(turn_id=a.turn_id, revision=a.revision, time_ms=self.final['at_ms'],
                    quote=self.request.fragment)

    def valid_source(self, state):
        a = self.request.address
        try:
            check_fragment_owner(state, table_key=a.table_key, item_id=a.item_id,
                                 field=a.field, source=self.source())
        except (KeyError, TypeError, ValueError):
            return False
        return True


def _field(view, address):
    table, item, field = (address[k] for k in _TARGET)
    rows = view['facts_state']['card'][table]
    row, = [r for r in rows if r['item_id'] == item]
    spec, = [f for t in view['schema']['fields'] if t['key'] == table
             for f in t['fields'] if f['key'] == field]
    return row, spec


class DialogCheckSession:
    def __init__(self, *, questions, client, policy, current, publish, clock_ms, timeout_ms):
        if type(timeout_ms) is not int or timeout_ms <= 0:
            raise ValueError('timeout_ms')
        self.questions = questions
        snapshot = questions.snapshot()
        self._scope = dict(zip(_SCOPE, snapshot.contact + snapshot.address))
        self._line = dict(zip(_SCOPE[3:], snapshot.address))
        self._client, self._policy = client, policy
        self._current, self._publish = current, publish
        self._clock, self._timeout_ms = clock_ms, timeout_ms
        self._pending = {}
        self._late = {}
        self._turns = {}
        self._candidate_versions = set()
        self._clarifications = {}
        self._outcomes = []
        self._closed = False

    def queued(self, turn, rows):
        entry = self._clarifications.get(turn)
        return (entry is not None and type(rows) is list and entry in rows
                and entry['question_id'] in self.questions.state.queue)

    def candidate_only(self, before, after):
        return (before < after and after - before <= len(self._candidate_versions)
                and all(v in self._candidate_versions for v in range(before + 1, after + 1)))

    def _owned(self, view):
        state = view.get('facts_state') if isinstance(view, dict) else None
        return (isinstance(state, dict) and all(view.get(k) == v for k, v in self._scope.items())
                and all(state.get(k, v if k == 'owner_id' else None) == v for k, v in self._scope.items()))

    def _status(self, job, view):
        if not self._owned(view) or view['address'] != job.address:
            return 'foreign'
        if not job.valid_source(view['facts_state']):
            return 'invalid'
        queue = self.questions.state
        if self._closed or view['active'] is not True or queue.finished or queue.expired or view.get('expired'):
            return 'ended'
        a = job.request.address
        if (view['turn_id'] != a.turn_id or view['final_text'] != job.final['text']
                or view.get('playback_epoch', job.final['playback_epoch']) != job.final['playback_epoch']
                or any(type(n) is not int or n != expected for n, expected in (
                    (view['revision'], a.revision), (view['card_version'], a.draft_version),
                    (view['facts_state']['version'], a.draft_version)))):
            return 'stale'
        if self._clock() >= job.deadline_ms:
            return 'timeout'
        return 'eligible'

    def _filter(self, job):
        try:
            rights = self._policy()
            mode = rights.get('mode')
            job.mode = mode if mode in ('LOCAL_ONLY', 'CLOUD_SYNTHETIC', 'CLOUD_FILTERED') else 'LOCAL_ONLY'
            payload = dict(fragment=job.request.fragment, lot=job.address['lot'],
                           revision=job.request.address.draft_version)
            decision = data_policy.filter_outbound(mode, job.purpose, payload.copy(),
                permissions=rights.get('permissions'), provenance=rights.get('provenance'))
            if (type(decision['allowed']) is not bool or decision['filter_version'] != data_policy.FILTER_VERSION
                    or decision['reason'] not in ('local_only', 'export_closed', 'permission_denied',
                                                  'unverified_input', 'not_whitelisted', 'synthetic')
                    or decision['allowed'] and (mode != 'CLOUD_SYNTHETIC' or decision['reason'] != 'synthetic'
                                                or decision['payload'] != payload)):
                raise ValueError('Invalid filter decision')
            if decision['allowed'] and synthetic_contract(payload['fragment'])['key'] != job.request.address.field:
                return dict(allowed=False, reason='not_whitelisted')
            return decision
        except Exception:
            return dict(allowed=False, reason='filter_error')

    def _outbound(self, job, reason, outcome):
        self._outcomes.append(dict(asdict(job.request.address), purpose=job.purpose,
                                   reason=reason, outcome=outcome))
        self._publish(dict(self._scope, kind='outbound', request_id=job.key, mode=job.mode,
            filter_version=data_policy.FILTER_VERSION, purpose=job.purpose, allowed=job.sent,
            reason=reason, outcome=outcome))

    def submit(self, final, *, purpose, address, fragment):
        rejected = dict(request_id=None, reason='invalid')
        if (self._closed or purpose not in data_policy.CHECK_PURPOSES or type(final) is not dict
                or final.get('kind') != 'final' or type(final.get('text')) is not str
                or any(final.get(k) != v for k, v in self._line.items())
                or any(final.get(k, v) != v for k, v in self._scope.items())
                or any(type(final.get(k)) is not int or final[k] < 0 for k in ('revision', 'playback_epoch', 'at_ms'))):
            return rejected
        try:
            view = self._current()
            if address is None:
                address = view['address']
            a = Address(**self._scope, request_id=uuid4().hex, turn_id=final['turn_id'],
                        revision=final['revision'], draft_version=view['card_version'],
                        **{k: address[k] for k in _TARGET})
            previous = self._turns.get(a.turn_id)
            if previous:
                key, identity = previous
                return dict(request_id=key, reason='duplicate' if identity == final else 'conflicting_final')
            bindings = turn_bindings(view['facts_state'], a.table_key, final)
            expected = final['text']
            if bindings:
                current = [b for b in bindings if b['revision'] == a.revision and b['time_ms'] == final['at_ms']]
                expected, = [b['quote'] for b in current if b['item_id'] == a.item_id]
                if (sum(b['quote'] == expected for b in current) != 1
                        or any(b['item_id'] == a.item_id and b['revision'] > a.revision for b in bindings)):
                    return rejected
            if fragment is None:
                fragment = expected
            if (type(fragment) is not str or not fragment.strip() or fragment != expected
                    or final['text'].count(fragment) != 1):
                return rejected
            _, spec = _field(view, address)
            value_type = {'number': float if any(c in fragment.rstrip('.') for c in '.,') else int,
                          'enum': str, 'string': str}[spec['type']]
            req = Request(a, fragment, value_type)
            options = tuple(spec['options']) if spec['type'] == 'enum' else None
            job = _Job(req, purpose, deepcopy(final), deepcopy(address), self._clock() + self._timeout_ms, options)
            status = self._status(job, view)
            if status != 'eligible':
                return dict(request_id=None, reason=status)
        except (KeyError, TypeError, ValueError):
            return rejected
        self._turns[a.turn_id] = job.key, job.final
        decision = self._filter(job)
        if not decision['allowed']:
            self._outbound(job, decision['reason'], 'denied')
            return dict(request_id=job.key, reason=decision['reason'])
        if len(self._pending) >= _WORKERS:
            self._outbound(job, 'busy', 'denied')
            return dict(request_id=job.key, reason='busy')
        loop = asyncio.get_running_loop()
        self._pending[job.key] = job
        budget = self._timeout_ms / 1000
        if isinstance(self._client, DeepSeekClient):
            budget = min(budget, self._client.timeout_seconds)
        job.control = CheckTransport(monotonic() + budget, lambda: self._authorize(job))
        job.timer = loop.call_later(budget, self._finish, job, 'timeout')
        loop.call_soon(self._start, job, loop)
        return dict(request_id=job.key, reason='pending')

    def _start(self, job, loop):
        if job.key not in self._pending:
            return
        try:
            status = self._status(job, self._current())
        except (KeyError, TypeError, ValueError):
            status = 'invalid'
        if status != 'eligible':
            return self._finish(job, status)
        decision = self._filter(job)
        if not decision['allowed']:
            return self._finish(job, decision['reason'])
        if not _SLOTS.acquire(blocking=False):
            return self._finish(job, 'busy')
        try:
            future = _POOL.submit(self._exchange, job, decision['payload'])
        except RuntimeError:
            _SLOTS.release()
            return self._finish(job, 'error')
        future.add_done_callback(lambda f: _SLOTS.release())
        asyncio.wrap_future(future, loop=loop).add_done_callback(lambda f: self.receive(job.key, f.result()))

    def _authorize(self, job):
        decision = self._filter(job)
        if (job.control.cancelled or self._closed or self._clock() >= job.deadline_ms
                or monotonic() >= job.control.deadline):
            raise TimeoutError()
        if not decision['allowed']:
            raise _Denied(decision['reason'])
        if not self.questions.disclosures.reserve(job.final, decision['payload']):
            raise _Denied('not_whitelisted')
        job.sent = True

    def _exchange(self, job, payload):
        try:
            if job.control.cancelled or self._clock() >= job.deadline_ms:
                return TimeoutError()
            send = self._client.request_check if job.purpose == 'dialog_check' else self._client.request_clarify
            if isinstance(self._client, DeepSeekClient):
                return send(payload, control=job.control)
            self._authorize(job)
            return send(payload)
        except Exception as error:
            return error

    def _finish(self, job, reason, **updates):
        if self._pending.pop(job.key, None) is None:
            return 'duplicate'
        job.control.cancel()
        job.timer.cancel()
        if job.sent and reason not in ('cancelled', 'ended'):
            if 'facts_state' in updates:
                self._candidate_versions.add(updates['facts_state']['version'])
            self._publish(dict(self._scope, kind='draft_checked', request_id=job.key, reason=reason,
                               review=reason == 'conflict', **updates))
        self._outbound(job, 'synthetic' if job.sent else reason, reason if job.sent else 'denied')
        return reason

    def receive(self, request_id, result):
        if type(request_id) is str and request_id in self._late:
            req, options = self._late.pop(request_id)
            return self._remark(req, options, result)
        job = self._pending.get(request_id) if type(request_id) is str else None
        if not job:
            return 'foreign'
        if not job.sent:
            if isinstance(result, _Denied):
                return self._finish(job, str(result))
            if not isinstance(result, Exception):
                return 'foreign'
        if self._clock() >= job.deadline_ms or isinstance(result, TimeoutError):
            return self._finish(job, 'timeout')
        if isinstance(result, Exception):
            return self._finish(job, 'error')
        try:
            validate_check(result, job.request.fragment)
            view = self._current()
            reason, updates = self._prepare(job, result, view)
            # Classification may have raced a local correction, including on conflict.
            latest = self._current()
            status = self._status(job, latest)
            if status != 'eligible':
                reason, updates = status, {}
            elif latest != view:
                reason, updates = self._prepare(job, result, latest)
            if reason == 'eligible' and 'question' in result:
                self._enqueue(job, result['question'], latest, updates)
            if reason == 'ended':
                reason = self._remark(job.request, job.options, result)
        except (KeyError, ValueError, TypeError, IndexError):
            reason, updates = 'invalid', {}
        return self._finish(job, reason, **updates)

    def _remark(self, req, options, result):
        a = req.address
        try:
            validate_check(result, req.fragment)
            snapshot = Snapshot(a, None, False, False, frozenset())
            reason = _classify(req, options, result, snapshot)
        except (KeyError, ValueError, TypeError):
            reason = 'error' if isinstance(result, Exception) else 'invalid'
        if reason != 'eligible':
            self._publish(dict(self._scope, kind='late_result', request_id=a.request_id, reason=reason))
            return reason
        if result['proposals'] or 'question' in result:
            self._publish(dict(self._scope, kind='remark', request_id=a.request_id, reason='ended',
                table_key=a.table_key, item_id=a.item_id, field=a.field, turn_id=a.turn_id,
                revision=a.revision, draft_version=a.draft_version, **deepcopy(result)))
        return 'ended'

    def _prepare(self, job, result, view):
        status = self._status(job, view)
        if status != 'eligible':
            return status, {}
        req = job.request
        a = req.address
        state = view['facts_state']
        _, spec = _field(view, job.address)
        path = '/'.join((a.table_key, a.item_id, a.field))
        fact = state['facts'].get(path, {})
        snapshot = Snapshot(a, fact.get('value'), fact.get('confirmation') == 'confirmed',
                            False, frozenset(), fact.get('unit'))
        options = tuple(spec['options']) if spec['type'] == 'enum' else None
        reason = _classify(req, options, result, snapshot)
        if reason not in ('eligible', 'conflict'):
            return reason, {}
        updates = {}
        for row in result['proposals']:
            offset = job.final['text'].index(req.fragment)
            source = job.source()
            source['extraction'] = dict(quote=row['quote'], source_start=offset + row['source_start'],
                                        source_end=offset + row['source_end'])
            event = dict(self._scope, kind='candidate', event_id=job.key, base_version=a.draft_version,
                         table_key=a.table_key, item_id=a.item_id, field=a.field, value=row['value'],
                         unit=req.unit, source=source)
            candidate = apply_fact(state, event, questions=self.questions)
            if reason == 'conflict':
                return reason, {}
            if not snapshot.confirmed and candidate['version'] != state['version']:
                updates['facts_state'] = candidate
        return 'eligible', updates

    def _enqueue(self, job, suggestion, view, updates):
        a = job.request.address
        target = a.table_key, a.item_id, suggestion['field']
        row, _ = _field(view, job.address)
        fact = view['facts_state']['facts'].get('/'.join((a.table_key, a.item_id, a.field)), {})
        if (view['can_speak'] is not True or row.get('unit') is not None or fact.get('unit') is not None
                or job.request.unit is not None):
            return
        for resolved in view['resolved']:
            if type(resolved) is dict:
                resolved = tuple(resolved.get(k) for k in _TARGET)
            if resolved == target:
                return
        queue = self.questions.state
        if any(q.address == target and q.kind == 'clarification' and queue.statuses[key] in
               ('planned', 'selected', 'committed', 'playing', 'waiting') for key, q in queue.questions.items()):
            return
        source = dict(turn_id=a.turn_id, revision=a.revision, text=job.request.fragment)
        q = Question('check:' + job.key, *target, source, a.turn_id, 'clarification')
        entry = dict(question_id=q.question_id, table_key=a.table_key, item_id=a.item_id,
                     field=q.field, text=suggestion['text'], source=source)
        rows = [*view['clarifications'], entry]
        ctx = Context(False, view['human_speaking'], view['robot_speaking'], set(), (), False)
        self.questions.apply(QuestionEvent('enqueue', q), ctx, **self._line)
        if q.question_id in self.questions.state.queue:
            self._clarifications[a.turn_id] = deepcopy(entry)
            updates['clarifications'] = rows

    def close(self, *, publish_result=True):
        if self._closed:
            return
        self._closed = True
        sent = []
        for job in list(self._pending.values()):
            self._finish(job, 'cancelled')
            if job.sent:
                sent.append(job)
        self._turns.clear()
        self._clarifications.clear()
        view = self._current()
        if not self._owned(view):
            return
        # Freeze eligibility against this attempt, not a later session's current view.
        for job in sent:
            if job.valid_source(view['facts_state']):
                self._late[job.key] = job.request, job.options
        # Bound calls have one durable attempt_finished, with operations at hangup.
        if not publish_result:
            return dict(view, dialogue_checks=self._outcomes.copy())
        result = fact_result(view['facts_state'], schema=view['schema'], funnel=view['funnel'], context=view['context'])
        self._publish(dict(self._scope, kind='post_call', result=result, consent=deepcopy(view.get('consent')),
                           operations=deepcopy(view['operations']), plan_version=view['plan_version']))
