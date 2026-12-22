"""Conversation-local bridge: verified read -> delivered offer -> separate assent."""

import asyncio
import sqlite3
from copy import deepcopy
from uuid import uuid4

from .operation_input import actor_matches, encode, require
from .operations import now
from .read_references import compatible
from .tools import available_tools
from .write_tools import WriteSession


def _address(address):
    return {k: address[k] for k in ('table_key', 'item_id', 'field')}


def _citation(final):
    return dict(turn_id=final['turn_id'], revision=final['revision'], quote=final['text'], time_ms=final['at_ms'])


def _reject():
    return dict(outcome='rejected', reason='unverified_or_stale')


class OperationDialogue:
    def __init__(self, reads, store, actor, scope):
        self._reads, self._store = reads, store
        self._speech, self._dialogue = reads._speech, reads._dialogue
        self._actor, self._scope = deepcopy(actor), deepcopy(scope)
        self._origin = store.conversation(actor, scope, reads._snapshot)
        self._proposals = {}
        self._offers = {}
        self._approved = {}
        self._delivered = {}
        self._questions = {}
        self._waiting = set()
        self._prompts = {}
        self.writer = WriteSession(store, live=reads._live, resolve_secret=reads._secret,
                                   allowed_url=reads._allowed, conversation=self)

    def belongs(self, final, address):
        return (all(self._origin[k] == final[k] for k in ('attempt_id', 'line_id'))
                and all(self._origin[k] == address[k] for k in ('campaign_id', 'contact_id'))
                and type(address['contact_id']) is int)

    def remember(self, op, parent=None):
        if op.call_id and parent is None:
            self._store.record_read(self._actor, self._scope, self._origin['snapshot_id'], op.topic,
                                    _address(op.address), op.card_version, op.reference)
        key = uuid4().hex
        self._proposals[key] = op, parent
        return dict(kind='propose', proposal_id=key, reference=deepcopy(op.reference),
                    address=deepcopy(op.address), card_version=op.card_version)

    def select(self, final, topic, route, fields, version):
        key = route.parent_key
        state = self._store.get(self._actor, key)
        require(state.get('next') == 'choose' and key in self._questions and key in self._approved, 'choice')
        scope, data = self._store.context(self._actor, key)
        require(self._speech.published(final, after_ms=self._delivered[self._questions[key]],
                                       following=data['consent']['final']['turn_id']), 'choice')
        require(scope == self._origin and data['topic_id'] == topic and data['card_version'] == version
                and data['address'] == _address(route.address), 'foreign_choice')
        choice, = (row for row in state['options'] if all(k in row and encode(row[k]) == encode(v)
                                                          for k, v in fields.items()))
        op = self._reads._begin(final, topic, route.address, choice['tool_call_id'])
        require(op and op.card_version == version, 'stale_choice')
        op.reference = choice
        return self.remember(op, key)

    def _active(self, op, final, *, accept=False):
        if (op.stopped or self._reads._closed or not self._speech.published(final)
                or not self._speech.intact(op.final['turn_id']) or not self.belongs(final, op.address)):
            return False
        state = self._dialogue.read_state(final, accept=accept)
        try:
            return bool(state and state['card_version'] == op.card_version and self._reads._selection_current(op) and
                        self._reads._current(deepcopy(final), op.topic, deepcopy(op.address)) is True)
        except (ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error):
            return False

    def _consistent(self, op, final, data):
        if not self._active(op, final) or not self._speech.intact(data['delta']['confirmation']['turn_id']):
            return False
        try:
            known = self._dialogue.read_state(final)['references']
            if 'parent_key' in data:
                # The fresh options supersede only the original reference.
                _, original = self._store.context(self._actor, data['parent_key'])
                known = [r for r in known if encode(r) != encode(original['reference'])]
            return compatible(op.reference, known)
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError, sqlite3.Error):
            return False

    def _offer_current(self, op, final, data):
        try:
            if not self._consistent(op, final, data) or self._reads._unsafe(data):
                return False
            tool = self._store.proposal_tool(self._origin, data)
            live = self._reads._live(self._origin['campaign_id'])
            return (live['campaign_id'] == self._origin['campaign_id'] and live['blocked'] is False
                    and tool in available_tools(live['skills'], live['tools'])
                    and self._reads._allowed(tool['url']) is True)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, sqlite3.Error):
            return False

    async def offer(self, proposal_id, final, *, tool_id, inputs, delta, terms):
        """The application supplies the confirmed delta, never the model's fields."""
        if proposal_id not in self._proposals:
            return _reject()
        op, parent = self._proposals[proposal_id]
        final = deepcopy(final)
        if (not self._active(op, final, accept=True) or type(delta) is not dict
                or encode(delta.get('confirmation')) != encode(_citation(final))
                or ((parent or op.selected_from is not None) and final != op.final)):
            return _reject()
        data = deepcopy(dict(topic_id=op.topic, tool_id=tool_id, address=_address(op.address),
                             inputs=inputs, delta=delta, terms=terms, resource=str(op.reference['resource']),
                             reference=op.reference, card_version=op.card_version))
        if parent:
            data['parent_key'] = parent
        if not self.available() or not self._offer_current(op, final, data):
            return _reject()
        response_id = uuid4().hex
        address = data['address']
        position = f"{address['table_key']} {address['item_id']}, " if address['table_key'] else ''
        details = ', '.join(f'{k}: {v}' for k, v in data['terms'].items())
        question = (f"{position}{data['resource']}, {address['field']}: {data['delta']['value']}. "
                    f"{details}. Подтверждаете действие {tool_id} на этих условиях?")
        if op.selected_from is not None:
            row = op.reference['rows'][op.reference['selection']]
            question = (f"Вариант {op.reference['selection'] + 1}. {row['spoken']}. "
                        f"Подтверждаете действие {tool_id} на этих условиях?")
        offer = dict(data, response_id=response_id, turn_id=final['turn_id'], revision=final['revision'],
                     source_turn=_citation(op.final))
        self._offers.clear()  # There can be only one outstanding spoken action question.
        self._offers[response_id] = op, data, offer
        op.voices[response_id] = None
        result = await self._dialogue._play_read(final, response_id, question, op.reference,
                                                lambda: self._offer_current(op, final, data))
        if result['status'] != 'synthesized':
            self._offers.pop(response_id, None)
        return result

    def playback(self, event):
        if not self._dialogue.playback_done(event):
            return False
        response = event['response_id']
        if response in self._offers or response in self._questions.values():
            self._delivered[response] = self._reads._clock()
        self._reads._delivered_answer(response)
        return True

    def consent(self, response_id, final, *, accepted):
        """Explicit decision by the application, not a string or LLM classification."""
        if response_id not in self._offers or response_id not in self._delivered:
            return _reject()
        op, data, offer = self._offers[response_id]
        if (not self._speech.published(final, after_ms=self._delivered[response_id], following=offer['turn_id'])
                or not self._active(op, final, accept=True)):
            return _reject()
        del self._offers[response_id]
        if accepted is not True:
            if accepted is False and 'parent_key' in data:
                return self._store.decline(self._actor, data['parent_key'])
            return _reject()
        if not self._offer_current(op, final, data):
            return _reject()
        payload = dict(data, consent=dict(proposal=dict(offer, delivery='playback_done'), final=_citation(final)))
        command = dict(command_id=uuid4().hex, scope=self._scope, kind='prepare', cause_id=response_id,
                       expected_version=0, occurred_at=now(), payload=payload)
        receipt = self._store.prepare(self._actor, command)
        if receipt['outcome'] == 'applied':
            self._approved[receipt['idempotency_key']] = op, deepcopy(final), payload
        return receipt

    def current_operation(self, key):
        if key in self._approved:
            op, final, data = self._approved[key]
            if self._consistent(op, final, data):
                return deepcopy(data)

    def revoke(self, key):
        self._approved.pop(key, None)

    def cancel(self, topic):
        for key, (op, _, _) in tuple(self._approved.items()):
            if op.topic == topic:
                self.revoke(key)

    def available(self):
        return not self._reads._closed and self._dialogue.read_available()

    def api_wait(self, actor, key, tid, waiting):
        if waiting and actor_matches(actor, self._origin) and self.current_operation(key):
            self._waiting.add(tid)
            self._speech.api_wait(tid, True)
        elif not waiting and tid in self._waiting:
            self._waiting.remove(tid)
            self._speech.api_wait(tid, False)
            prompt = self._prompts.pop(tid, None)
            if prompt:
                self._dialogue.withdraw_read(prompt, only_unstarted=True)

    def announce(self, actor, key, receipt, message, *, pending=None):
        if (self._reads._closed or not actor_matches(actor, self._origin) or key not in self._approved
                or not self.current_operation(key)):
            return
        op, final, data = self._approved[key]
        response = uuid4().hex
        if pending:
            if receipt['pending_id'] not in self._waiting:
                return
            self._prompts[receipt['pending_id']] = response
        if receipt['next'] == 'choose':
            self._questions[key] = response

        def allowed():
            try:
                if key not in self._approved or not self._consistent(op, final, data):
                    return False
                if pending and self._dialogue.read_started(response):
                    return True
                return (not pending or pending()) and self._store.audible(actor, key, receipt)
            except (KeyError, ValueError, TypeError, sqlite3.Error):
                return False

        async def speak():
            try:
                while allowed() and not self.available():
                    await asyncio.sleep(.01)
                if allowed():
                    proof = dict(idempotency_key=key, event_id=receipt['event_id'],
                                 external_id=receipt['external_id'])
                    await self._dialogue._play_read(final, response, message, proof, allowed)
            finally:
                op.voices[response] = None

        op.voices[response] = asyncio.create_task(speak())
