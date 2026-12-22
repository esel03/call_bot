"""One direct exchange per committed ticket. Speech never owns an issued write."""

import asyncio
import json
from copy import deepcopy
from time import monotonic_ns
from uuid import uuid4

from . import read_http
from .knowledge import _invalid_number, _unique_object
from .operation_input import encode, require, text
from .operations import _differences, alternatives, now
from .read_deadlines import ReadDeadline, WAIT_PHRASE
from .read_references import result_fields
from .storage import handoff


def _response(tool, purpose, binding, ticket, code, body, secret, data):
    """The connection binds a reply to T. A status lookup must also prove the old input."""
    tid, key = ticket['pending_id'], ticket['idempotency_key']
    event = dict(kind='response', http_status=code, **binding)
    if not body or not 200 <= code < 300:
        return event
    payload = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_object, parse_constant=_invalid_number)
    values = {}
    paths = tool['result_paths']
    for name, leaf, value in result_fields(payload, paths, optional={'external_id', 'request_id'}):
        if name == 'external_id':
            path = paths[name].casefold().replace('_', '').replace('-', '')
            if leaf in {'status', 'resource', 'input_fingerprint'} or any(
                    path == suffix or path.endswith('.' + suffix) for suffix in (
                        'requestid', 'request.id', 'toolcallid', 'eventid', 'idempotencykey', 'callid')):
                raise ValueError('not a result id')
        values[name] = value
    require(secret not in encode(values), 'unsafe_result')
    for field, expected in dict(binding, idempotency_key=key, tool_call_id=tid).items():
        for source in (values, payload):
            if isinstance(source, dict) and field in source:
                require(source[field] == expected, 'wrong_binding')
    if purpose == 'status':
        require({'input_fingerprint', 'resource'} <= values.keys(), 'no_input_proof')
    if purpose != 'options':
        for expected in (data['inputs'], data['terms']):
            for name in values.keys() & expected.keys() - {'status', 'external_id', 'request_id'}:
                require(encode(values[name]) == encode(expected[name]), 'contradictory_result')
    require(text(values['status']), 'invalid_status')
    event['status'] = values['status']
    if purpose == 'options':
        rows = values.get('options', [])
        alternatives(data, rows, tid)
        event['options'] = rows
    else:
        result = values.get('external_id')
        if result is not None:
            require(text(result) and result.isprintable() and result not in
                    (values.get('request_id'), tid, ticket['tool_call_id'], key, binding['call_id']), 'invalid_id')
            if isinstance(payload, dict):
                require(result != payload.get('request_id'), 'request_id')
        event['external_id'] = result
    return event


def _message(receipt, data):
    if receipt['state'] == 'confirmed' and receipt['external_id'] and not receipt['review']:
        return 'Операция выполнена.'
    if receipt['next'] == 'choose':
        differences = []
        for choice in receipt['options']:
            changes = _differences(data, choice)
            differences.append(', '.join(f'{name}: вместо {old} — {new}' for name, (old, new) in changes.items()))
        return 'Условия изменились. ' + '; '.join(differences) + '. Какой вариант выбираете?'
    if receipt['next'] == 'review':
        if receipt.get('options') == []:
            return 'Не могу подтвердить новый вариант. Передам вопрос менеджеру.'
        return 'Выполнение не подтверждено. Передам вопрос менеджеру.'
    if receipt['state'] == 'unknown':
        return 'Выполнение не подтверждено'


class WriteSession:
    """live(campaign_id) and current(key) are synchronous application-owned views.

    conversation is the owning OperationDialogue. Status reconciliation also works after
    that session is gone, without a new consent or a new write permission.
    """

    def __init__(self, store, *, live, resolve_secret, allowed_url, current=None, conversation=None):
        self._store, self._live = store, live
        self._secret, self._allowed = resolve_secret, allowed_url
        self._conversation = conversation
        self._current = current or (conversation.current_operation if conversation else None)
        self._inflight = set()

    def _authority(self, actor, key, purpose):
        current = None if purpose == 'status' or not self._current else self._current(key)
        return dict(live=self._live(actor['campaign_id']), current=current, purpose=purpose)

    def _preflight(self, actor, key, purpose):
        if not self._store.context(actor, key):
            return None
        route = self._store.route(actor, key, **self._authority(actor, key, purpose))
        if not route:
            return None
        tool, scope, data, binding = route
        if self._allowed(tool['url']) is not True:
            return None
        token = self._secret(scope['campaign_id'], tool['secret_ref'])
        if not text(token) or token in encode(data):
            return None
        return tool, data, binding, token

    async def send(self, actor, key):
        return await self._exchange(actor, key, 'write')

    async def reconcile(self, actor, key):
        state = self._store.recover(actor, key)
        purpose = {'reconcile': 'status', 'options': 'options'}.get(state.get('next'))
        if not purpose:
            return state
        return await self._exchange(actor, key, purpose)

    async def _exchange(self, actor, key, purpose):
        actor = deepcopy(actor)
        try:
            prepared = self._preflight(actor, key, purpose)
            if not prepared:
                return self._unavailable(actor, key, purpose)
            tool, data, binding, token = prepared
            host, port, tls, _ = read_http.prepare(dict(method=tool['method'], url=tool['url'], params={}), token)
            # DNS/TLS must not monopolize handoff. No HTTP bytes until claim commits.
            async with asyncio.timeout(3):
                reader, writer = await asyncio.open_connection(host, port, ssl=tls)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            return self._unavailable(actor, key, purpose)
        issued = False
        try:
            with handoff:
                try:
                    require(self._allowed(tool['url']) is True
                            and self._secret(actor['campaign_id'], tool['secret_ref']) == token, 'revoked')
                    authority = self._authority(actor, key, purpose)
                except (ValueError, KeyError, TypeError, OSError, RuntimeError):
                    return self._unavailable(actor, key, purpose)
                ticket = self._store.claim(actor, key, **authority)
                if not ticket.get('request'):
                    return ticket if purpose == 'write' else self._unavailable(actor, key, purpose)
                request = ticket.pop('request')
                try:
                    wire = read_http.prepare(request, token)
                    require(wire[:3] == (host, port, tls) and request['url'] == tool['url'], 'changed_route')
                    if ticket['expires_at'] and now() >= ticket['expires_at']:
                        raise ValueError('expired')
                    start = monotonic_ns()
                    writer.write(wire[3])
                except (ValueError, TypeError, OSError, RuntimeError):
                    start = None
            # The bounded receiver, not the dialogue awaiting it, owns the socket.
            task = asyncio.create_task(self._finish(actor, key, purpose, reader, writer, start, ticket, prepared))
            issued = True
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
            return await asyncio.shield(task)
        finally:
            if not issued:
                writer.close()

    def _unavailable(self, actor, key, purpose):
        if purpose == 'write':
            return dict(outcome='rejected', reason='unavailable')
        receipt = self._store.unavailable(actor, key, purpose)
        if receipt.get('outcome') == 'applied':
            self._announce(actor, key, receipt, self._store.context(actor, key)[1])
        return receipt

    def _announce(self, actor, key, receipt, data):
        message = _message(receipt, data)
        if self._conversation and message:
            self._conversation.announce(actor, key, receipt, message)

    def _apply(self, actor, key, ticket, observation):
        event = dict(observation, event_id=uuid4().hex, occurred_at=now(),
                     idempotency_key=key, tool_call_id=ticket['pending_id'])
        return self._store.apply(actor, key, event)

    async def _receive(self, actor, key, reader, start, ticket, method):
        tid = ticket['pending_id']
        timer = ReadDeadline(tid, 0)
        voice = self._conversation

        async def receive():
            result = await read_http.exchange_result(reader, method)
            timer.advance((monotonic_ns() - start) // 1_000_000, event='response')
            return result

        reply = asyncio.create_task(receive())
        try:
            if voice:
                voice.api_wait(actor, key, tid, True)
            while True:
                elapsed = (monotonic_ns() - start) // 1_000_000
                actions = timer.advance(elapsed, event='response' if reply.done() else 'tick',
                                        active=voice is not None, speaking=bool(voice and not voice.available()))
                if timer.state == 'timed_out':
                    if reply.done() and not reply.cancelled() and reply.exception() is None:
                        # The result crossed the deadline. Preserve both observations.
                        self._apply(actor, key, ticket, dict(kind='timeout'))
                        return reply.result()
                    return None
                if timer.state == 'completed':
                    return reply.result()
                if 'prompt' in actions:
                    voice.announce(actor, key, ticket, WAIT_PHRASE,
                                   pending=lambda: not reply.done() and timer.state == 'pending'
                                   and monotonic_ns() - start < 3_000_000_000)
                wake = 1001 if elapsed <= 1000 else min(timer.deadline_ms, elapsed + 10)
                await asyncio.wait((reply,), timeout=(wake - elapsed) / 1000)
        finally:
            if voice:
                voice.api_wait(actor, key, tid, False)
            reply.cancel()
            await asyncio.gather(reply, return_exceptions=True)

    async def _finish(self, actor, key, purpose, reader, writer, start, ticket, prepared):
        tool, data, binding, token = prepared
        try:
            if start is None:
                observation = dict(kind='transport')
            else:
                result = await self._receive(actor, key, reader, start, ticket, tool['method'])
                observation = (dict(kind='timeout') if result is None else
                               _response(tool, purpose, binding, ticket, *result, token, data))
        except asyncio.CancelledError:
            self._apply(actor, key, ticket, dict(kind='transport'))
            raise
        except (OSError, EOFError, asyncio.LimitOverrunError, ValueError, TypeError, KeyError,
                IndexError, RecursionError, OverflowError):
            observation = dict(kind='transport')
        finally:
            writer.close()
        receipt = self._apply(actor, key, ticket, observation)
        if receipt['outcome'] != 'applied':
            # A concurrent recovery may already have expired this ticket.
            return await self.reconcile(actor, key)
        self._announce(actor, key, receipt, data)
        if receipt['next'] in ('reconcile', 'options'):
            return await self.reconcile(actor, key)
        return receipt
