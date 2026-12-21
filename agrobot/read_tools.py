"""Conversation-local REST reads and versioned knowledge lookups."""

import asyncio
import json
import sqlite3
import ssl
from copy import deepcopy
from dataclasses import dataclass, field
from uuid import uuid4

from . import read_http
from .operation_dialogue import OperationDialogue
from .read_deadlines import ReadDeadline, WAIT_PHRASE
from .read_references import (_request_address, bound_address, commercial_request, compatible,
                              knowledge_reference, rest_reference)
from .source_lookup import (bind_position, literal_binding, lookup_binding, published_lookup, chosen_option,
                            validate_request)
from .tools import authorize_tool
from .understanding import ReadRoute, TurnContext


def _result(reason, call_id=None, reference=None):
    return dict(status='ok' if reference else 'rejected', reason=reason,
                tool_call_id=call_id, reference=deepcopy(reference))


@dataclass
class _Read:
    final: dict
    topic: str
    address: dict
    card_version: int | None = None
    stopped: bool = False
    call_id: str | None = None
    timer: ReadDeadline | None = None
    transport: asyncio.Task | None = None
    reference: dict | None = None
    voices: dict = field(default_factory=dict)
    binding: tuple | None = None
    answer: str | None = None
    answer_response: str | None = None
    delivered_ms: int | None = None
    selected_from: '_Read | None' = None


class ReadSession:
    def __init__(self, snapshot, knowledge, *, live, resolve_secret, allowed_url, journal,
                 current, clock_ms, dialogue, speech, operations=None, actor=None, scope=None):
        self._snapshot = deepcopy(snapshot)
        self._cid = snapshot['campaign_id']
        self._knowledge = knowledge
        self._live, self._secret, self._allowed = live, resolve_secret, allowed_url
        self._journal, self._current, self._clock = journal, current, clock_ms
        self._dialogue, self._speech = dialogue, speech
        self._closed = False
        self._reads = {}
        self._waiting = {}  # In wire order, not creation or timer wake-up order.
        self._secrets = set()
        self._interpreting = {}
        self.actions = OperationDialogue(self, operations, actor, scope) if operations is not None else None
        if self.actions is not None:
            speech.bind_completion(operations._db, actor, scope, reads=self)

    def _state(self, op, *, accept=False):
        if self._closed or op.stopped:
            return None
        try:
            if (not self._speech.read_current(op.final)
                    or self._current(deepcopy(op.final), op.topic, deepcopy(op.address)) is not True):
                return None
            state = self._dialogue.read_state(op.final, accept=accept)
            if not state or (not accept and state['card_version'] != op.card_version):
                return None
            return state
        except Exception:
            return None  # The owner cannot confirm this turn.

    def _begin(self, final, topic, address, source, *, knowledge=False, binding=None):
        if (type(final) is not dict or type(topic) is not str or not topic.strip()
                or type(address) is not dict or address.get('campaign_id') != self._cid
                or type(source) is not str or not source.strip()):
            return None
        op = _Read(deepcopy(final), topic, deepcopy(address), binding=binding)
        state = self._state(op, accept=True)
        if not state:
            return None
        op.card_version = state['card_version']
        target = tuple(op.address.get(k) for k in ('campaign_id', 'contact_id', 'table_key', 'item_id', 'field'))
        if any(part is not None and type(part) is not str and not (i == 1 and type(part) is int and part > 0)
               for i, part in enumerate(target)):
            return None
        key = final['turn_id'], final['revision'], topic, knowledge, source, target, binding
        if key in self._reads:
            return None
        self._reads[key] = op
        return op

    def _unsafe(self, data):
        encoded = json.dumps(data, ensure_ascii=False)
        return any(token in encoded for token in self._secrets)

    def _log(self, kind, op, **fields):
        event = {k: op.final[k] for k in ('attempt_id', 'line_id', 'session_id', 'turn_id',
                                         'revision', 'playback_epoch')}
        event.update({k: self._snapshot[k] for k in ('campaign_id', 'manager_id', 'snapshot_id',
                                                    'manager_version', 'config_version')})
        event.update(kind=kind, at_ms=self._clock(), topic_id=op.topic, address=op.address,
                     tool_call_id=op.call_id, card_version=op.card_version, **fields)
        try:
            accepted = not self._unsafe(event) and self._journal(deepcopy(event)) is True
            recording = getattr(getattr(self._speech, '_pipe', None), 'recording', None)
            if accepted and recording is not None:
                recording.read_event(event)
            return accepted
        except Exception:
            return False

    def _consistent(self, op, reference):
        state = self._state(op)
        if not state:
            return False
        try:
            known = [other.reference for other in self._reads.values()
                     if other is not op and other.reference is not None
                     and other.final['turn_id'] == op.final['turn_id']
                     and other.final['revision'] == op.final['revision'] and self._state(other)]
            return not self._unsafe(reference) and compatible(reference, state['references'] + known)
        except (ValueError, TypeError, ArithmeticError, AttributeError):
            return False

    def _answer(self, op, reference, text):
        if not self._consistent(op, reference):
            return _result('conflict_or_stale', op.call_id)
        if op.binding is None:
            self._voice(op, text, reference)
        else:
            op.answer = text  # Batch: no output before checking the other positions.
        return _result(None, op.call_id, reference)

    def _prompt_turn(self, op):
        now = self._clock()
        for owner, sent, reply, end in self._waiting.values():
            if owner is op:
                return True
            if (sent + 1000 < now < owner.timer.deadline_ms and not reply.done()
                    and owner.timer.state == 'pending' and asyncio.get_running_loop().time() < end
                    and self._state(owner)):
                return False
        return False

    def _voice(self, op, text, reference=None, *, reply=None, end=None):
        response_id = uuid4().hex
        timer = op.timer
        if reference and 'lookup_key' in reference:
            op.answer_response = response_id

        def allowed():
            if reference:
                if 'lookup_key' in reference:
                    try:
                        live = self._live(self._cid)
                        tool, = (t for t in self._snapshot['blocks']['actions']['tools']
                                 if t.get('id') == reference['tool_id'])
                        if (live.get('blocked') is not False or live.get('campaign_id') != self._cid
                                or tool['mode'] != 'read' or tool['skill'] not in self._snapshot['profile']['skills']
                                or (tool['kind'] != 'knowledge' and self._allowed(tool['url']) is not True)):
                            return False
                        authorize_tool(tool, live['skills'], live['tools'], reference['lookup_key'])
                    except (ValueError, KeyError, TypeError, PermissionError, OSError):
                        return False
                return self._consistent(op, reference)
            return bool(self._state(op)) and (self._dialogue.read_started(response_id) or
                    (timer is op.timer and timer.state == 'pending' and not reply.done()
                     and self._clock() < timer.deadline_ms and asyncio.get_running_loop().time() < end))

        async def speak():
            try:
                while allowed() and (not self._dialogue.read_available() or
                                     (not reference and not self._prompt_turn(op))):
                    await asyncio.sleep(.01)
                if allowed():
                    await self._dialogue._play_read(op.final, response_id, text, reference, allowed)
            finally:
                if not reference:
                    self._waiting.pop(timer.tool_call_id, None)
                op.voices[response_id] = None  # Media can still own queued frames.

        op.voices[response_id] = asyncio.create_task(speak())

    def _selection_current(self, op):
        source = op.selected_from
        if source is None:
            return True
        if (source.stopped or not self._speech.intact(source.final['turn_id'])
                or source.card_version != op.card_version or source.address != op.address):
            return False
        ref = source.reference
        tools = self._snapshot['blocks']['actions']['tools']
        tool, = (t for t in tools if t.get('id') == ref['tool_id'])
        live = self._live(self._cid)
        if (live.get('blocked') is not False or live.get('campaign_id') != self._cid
                or tool['mode'] != 'read' or tool['skill'] not in self._snapshot['profile']['skills']
                or self._allowed(tool['url']) is not True):
            return False
        authorize_tool(tool, live['skills'], live['tools'], ref['lookup_key'])
        return True

    def _delivered_answer(self, response_id):
        for read in self._reads.values():
            if read.answer_response == response_id and not read.stopped:
                read.delivered_ms = self._clock()
                break

    def prepare_option(self, final, *, topic_id, tool_call_id, option_id):
        """Create only an OperationDialogue proposal from the immediately preceding delivered list.

        Send playback receipts to actions.playback. Pass the selected proposal to
        actions.offer separately. Only its later delivery and a new explicit
        actions.consent can allow the writer to act.
        """
        denied = _result('unverified_or_stale_option')
        if not self.actions or self._closed or not tool_call_id:
            return denied
        try:
            source, = (r for r in self._reads.values() if r.call_id == tool_call_id
                       and r.topic == topic_id and r.selected_from is None)
            if (source.stopped or source.delivered_ms is None or not source.reference
                    or not self._speech.published(final, after_ms=source.delivered_ms,
                                                  following=source.final['turn_id'])
                    or not self.actions.belongs(final, source.address)):
                return denied
            ref = chosen_option(source.reference, final['text'], option_id)
            op = self._begin(final, topic_id, source.address, tool_call_id,
                             binding=('selection', tool_call_id))
            if not op:
                return denied
            op.selected_from, op.reference, op.call_id = source, ref, tool_call_id
            if not self._selection_current(op) or not self._consistent(op, ref):
                return denied
            return self.actions.remember(op)
        except (KeyError, ValueError, TypeError, AttributeError, sqlite3.Error):
            return denied

    async def respond(self, final, *, topic_id, context):
        """Only a published final and trusted routes can enter the conversational path."""
        if (self._closed or type(context) is not TurnContext or context.snapshot_id != self._snapshot['snapshot_id']
                or type(context.routes) is not dict or not self._speech.published(final)
                or type(topic_id) is not str or not topic_id.strip() or topic_id in self._interpreting
                or any(type(r) is not ReadRoute for r in context.routes.values())):
            return _result('invalid_scope')
        final, context = deepcopy(final), deepcopy(context)
        self._interpreting[topic_id] = asyncio.current_task()
        try:
            result = await self._dialogue.interpret(final, context)
        finally:
            self._interpreting.pop(topic_id, None)
        if result.get('kind') not in ('read', 'propose'):
            return result
        if self._closed or not self._speech.published(final):
            return _result('stale_interpretation')
        proposing = result['kind'] == 'propose'
        clarify = dict(kind='clarify', items=[])
        if proposing and (not self.actions or len(result['items']) != 1):
            return clarify
        batch, seen = [], set()
        try:
            for item in result['items']:
                route = context.routes[item['target']]
                address, fields = route.address, item['fields']
                if (address.get('campaign_id') != self._cid or
                        self._current(deepcopy(final), topic_id, deepcopy(address)) is not True):
                    return clarify
                if self.actions and not self.actions.belongs(final, address):
                    return clarify
                if route.parent_key is not None:
                    if not proposing or route.tool_id or route.inputs:
                        return clarify
                    return self.actions.select(final, topic_id, route, fields, context.card_version)
                inputs = {k: fields[slot] for k, slot in route.inputs.items()}
                tool = None
                if route.tool_id is not None:
                    tools = self._snapshot['blocks']['actions']['tools']
                    tool, = (t for t in tools if t.get('id') == route.tool_id and t.get('mode') == 'read')
                if tool is not None and 'lookup' in tool:
                    # Every interpreted slot must be used exactly once. An inventory
                    # or schedule lookup never constitutes consent or a booking.
                    if (proposing or set(route.inputs.values()) != fields.keys()
                            or len(inputs) != len(fields)):
                        return clarify
                    binding = lookup_binding(tool, inputs)
                elif route.tool_id is None and fields.keys() == {'query'}:
                    if proposing or type(fields['query']) is not str:
                        return clarify
                    binding = ('query', fields['query'])
                else:
                    binding = bound_address(fields)
                target = tuple(address.get(k) for k in ('contact_id', 'table_key', 'item_id', 'field'))
                if (target, binding) in seen:
                    return clarify
                seen.add((target, binding))
                if route.tool_id is None:
                    if inputs:
                        return clarify
                else:
                    if set(inputs) != set(tool['inputs']) or tool.get('consent_required'):
                        return clarify
                    if 'lookup' not in tool:
                        request = bound_address(_request_address(tool['params'], inputs))
                        if any(value is not None and value != wanted for value, wanted in zip(request, binding)):
                            return clarify
                    validate_request(self._snapshot['blocks']['schema'], tool, inputs,
                                     table_key=address.get('table_key'), item_id=address.get('item_id'))
                batch.append((route, fields, inputs, binding))
        except (KeyError, ValueError, TypeError, AttributeError):
            return clarify
        results, owners = [], []
        for route, fields, inputs, binding in batch:
            state = self._dialogue.read_state(final)
            if not self._speech.published(final) or not state or state['card_version'] != context.card_version:
                return _result('stale_interpretation')
            op = self._begin(final, topic_id, route.address, route.tool_id or 'knowledge',
                             knowledge=route.tool_id is None, binding=binding)
            if not op:
                return clarify
            owners.append(op)
            if route.tool_id is None:
                commercial = 'resource' in fields
                query = str(fields['resource']) if commercial else fields['query']
                value = self._lookup(op, query, commercial)
            else:
                value = await self._read(op, route.tool_id, inputs, False, 3000)
            if not value['reference']:
                return clarify
            results.append(value)
        if not all(self._consistent(op, op.reference) for op in owners):
            return clarify
        if proposing:
            return self.actions.remember(owners[0])
        for op in owners:
            self._voice(op, op.answer, op.reference)
        return dict(kind='read', results=results)

    async def lookup(self, final, *, topic_id, address, query, commercial=False):
        op = self._begin(final, topic_id, address, 'knowledge', knowledge=True)
        if not op:
            return _result('duplicate_or_stale')
        return self._lookup(op, query, commercial)

    def _lookup(self, op, query, commercial):
        snapshot = self._snapshot
        try:
            manager = snapshot['manager_id']
            versions = snapshot['kb_versions']
            # CSV and prose delimit periods differently. Match the period on parsed rows.
            term = commercial_request(query)['resource'] if commercial and op.binding is None else query
            hits = self._knowledge.search(term, manager_id=manager, manager_version=versions[manager],
                                          campaign_id=self._cid, campaign_version=versions[self._cid],
                                          commercial=commercial,
                                          source_id=snapshot.get('source_id') if commercial else None)
            reference, text = knowledge_reference(hits, op.final['text'], commercial, query, binding=op.binding)
        except (KeyError, TypeError, ValueError, sqlite3.Error):
            return _result('no_source')
        if not self._log('knowledge_found', op, reference=reference):
            return _result('journal')
        op.reference = reference
        return self._answer(op, reference, text)

    def _authorize(self, op, tool, inputs, consent):
        if (not self._state(op) or tool['mode'] != 'read' or type(consent) is not bool
                or not isinstance(inputs, dict)
                or tool['skill'] not in self._snapshot['profile']['skills']
                or (tool['kind'] != 'knowledge' and self._allowed(tool['url']) is not True)):
            raise ValueError('denied')
        validate_request(self._snapshot['blocks']['schema'], tool, inputs,
                         table_key=op.address.get('table_key'), item_id=op.address.get('item_id'))
        for value in inputs.values():
            if (value is None or (isinstance(value, str) and not value.strip())
                    or (isinstance(value, list) and (not value or tool['method'] != 'POST'))):
                raise ValueError('inputs')
        live = self._live(self._cid)
        if live.get('blocked', False) is not False or live.get('campaign_id', self._cid) != self._cid:
            raise ValueError('scope')
        return authorize_tool(tool, live['skills'], live['tools'], inputs, consent=consent)

    async def read(self, final, *, topic_id, address, tool_id, inputs, consent=False, timeout_ms=3000):
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 3000:
            return _result('timeout_ms')
        op = self._begin(final, topic_id, address, tool_id)
        if not op:
            return _result('duplicate_or_stale')
        return await self._read(op, tool_id, inputs, consent, timeout_ms)

    async def _read(self, op, tool_id, inputs, consent, timeout_ms):
        tools = self._snapshot['blocks']['actions']['tools']
        matches = [t for t in tools if t.get('id') == tool_id]
        if len(matches) != 1:
            return _result('tool')
        tool = matches[0]
        inputs = deepcopy(inputs)
        if 'lookup' in tool and op.binding is None:
            try:
                literal_binding(tool, inputs, op.final['text'])
            except (TypeError, ValueError, KeyError):
                return _result('unbound_request')
        if tool.get('kind') == 'knowledge':
            try:
                self._authorize(op, tool, inputs, consent)
                reference, text = published_lookup(self._knowledge, self._snapshot, tool, inputs)
                bind_position(reference, tool, op.address.get('item_id'))
                self._authorize(op, tool, inputs, consent)
            except (KeyError, TypeError, ValueError, sqlite3.Error, OverflowError):
                return _result('no_source')
            if not self._log('knowledge_found', op, reference=reference):
                return _result('journal')
            op.reference = reference
            return self._answer(op, reference, text)
        for attempt in range(2 if tool['retry_policy'] == 'bounded' else 1):
            previous = op.call_id
            op.call_id = None
            op.timer = None
            try:
                request = self._authorize(op, tool, inputs, consent)
                token = self._secret(self._cid, tool['secret_ref'])
                wire = read_http.prepare(request, token)
                self._secrets.add(token)
                if self._unsafe([inputs, op.address, op.topic]):
                    return _result('unsafe_input', op.call_id)
                self._authorize(op, tool, inputs, consent)
            except Exception:
                self._log('tool_denied', op, tool_id=tool_id, reason='authorization')
                return _result('authorization', op.call_id)
            op.call_id = uuid4().hex
            if not self._log('tool_started', op, tool_id=tool_id, inputs=inputs, retry_of=previous):
                return _result('journal')
            op.transport = asyncio.create_task(self._exchange(op, tool, inputs, consent, wire, timeout_ms))
            try:
                reason, body = await op.transport
            except asyncio.CancelledError:
                if not op.stopped:
                    op.stopped = True
                    self._log('tool_finished', op, reason='cancelled')
                    raise
                reason = 'timeout' if op.timer and op.timer.state == 'timed_out' else 'cancelled'
            finally:
                op.transport = None
            if op.stopped and reason != 'timeout':
                reason = 'cancelled'
            if not reason:
                try:
                    self._authorize(op, tool, inputs, consent)
                    reference, text = rest_reference(body, tool, inputs, op.final['text'], op.call_id,
                                                     self._secrets, binding=op.binding)
                    bind_position(reference, tool, op.address.get('item_id'))
                except Exception:
                    reason = 'invalid_or_stale'
                else:
                    # The guard of an already queued first answer must see a conflicting second one.
                    op.reference = reference
                    if not self._consistent(op, reference):
                        reason = 'conflict_or_stale'
            if not self._log('tool_finished', op, reason=reason, reference=None if reason else reference):
                return _result('journal', op.call_id)
            if not reason:
                return self._answer(op, reference, text)
            if reason != 'transport' or attempt:
                break
        return _result(reason, op.call_id)

    async def _exchange(self, op, tool, inputs, consent, wire, timeout_ms):
        host, port, tls, data = wire
        try:
            self._authorize(op, tool, inputs, consent)
        except Exception:
            return 'authorization', None
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                reader, writer = await asyncio.open_connection(host, port, ssl=tls)
        except TimeoutError:
            return 'timeout', None
        except ssl.SSLError:
            return 'tls', None
        except OSError:
            return 'transport', None
        try:
            try:
                self._authorize(op, tool, inputs, consent)
            except Exception:
                return 'authorization', None
            sent = self._clock()
            end = asyncio.get_running_loop().time() + timeout_ms / 1000
            timer = op.timer = ReadDeadline(op.call_id, sent, timeout_ms=timeout_ms)
            self._speech.api_wait(op.call_id, True)
            try:
                try:
                    writer.write(data)
                except OSError:
                    return 'transport', None
                self._log('tool_sent', op, sent_ms=sent, deadline_ms=timer.deadline_ms)
                return await self._receive(op, reader, tool['method'], sent, end)
            finally:
                if timer.state == 'pending':
                    timer.advance(self._clock(), event='cancel')
                self._speech.api_wait(op.call_id, False)
                for response_id in op.voices:
                    self._dialogue.withdraw_read(response_id, only_unstarted=True)
        finally:
            writer.close()

    async def _receive(self, op, reader, method, sent, end):
        timer = op.timer
        loop = asyncio.get_running_loop()

        def now_ms():
            now = self._clock()
            return max(now, timer.deadline_ms) if loop.time() >= end else now

        async def receive_body():
            body = await read_http.response(reader, method)
            # Commit completion before yielding to the waiter or its deadline tick.
            timer.advance(now_ms(), event='response')
            return body

        reply = asyncio.create_task(receive_body())
        self._waiting[op.call_id] = op, sent, reply, end
        try:
            while True:
                now = now_ms()
                event = 'response' if reply.done() else 'tick'
                if not self._state(op):
                    event = 'cancel'
                effects = timer.advance(now, event=event, speaking=not self._dialogue.read_available())
                if timer.state == 'timed_out':
                    return 'timeout', None
                if timer.state == 'cancelled':
                    return 'cancelled', None
                if timer.state == 'completed':
                    try:
                        return None, reply.result()
                    except (OSError, asyncio.IncompleteReadError):
                        return 'transport', None
                    except (ValueError, asyncio.LimitOverrunError):
                        return 'invalid_http', None
                if 'prompt' in effects:
                    self._voice(op, WAIT_PHRASE, reply=reply, end=end)
                wake = min(timer.deadline_ms, now + 10)
                if now <= sent + 1000:
                    wake = min(wake, sent + 1001)
                await asyncio.wait((reply,), timeout=min(end - loop.time(), (wake - now) / 1000))
        finally:
            self._waiting.pop(timer.tool_call_id, None)
            reply.cancel()
            await asyncio.gather(reply, return_exceptions=True)

    async def cancel(self, topic_id):
        tasks = []
        work = self._interpreting.get(topic_id)
        if work and work is not asyncio.current_task():
            work.cancel()
            tasks.append(work)
        if self.actions:
            self.actions.cancel(topic_id)
        for op in list(self._reads.values()):
            if op.topic != topic_id or op.stopped:
                continue
            op.stopped = True
            if op.transport and not op.transport.done():
                if op.timer:
                    op.timer.advance(self._clock(), event='cancel')
                op.transport.cancel()
                tasks.append(op.transport)
            for response_id, voice in list(op.voices.items()):
                self._dialogue.withdraw_read(response_id)
                if voice and not voice.done():
                    voice.cancel()
                    tasks.append(voice)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        self._closed = True
        for topic in set(self._interpreting) | {op.topic for op in self._reads.values()}:
            await self.cancel(topic)
        self._secrets.clear()
