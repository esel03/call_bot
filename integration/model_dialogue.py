"""Model-led campaign conversation over the existing transactional business state.

Only the selected language model interprets normal customer turns. All mutations
still go through the scoped controller and its evidence/consent/receipt checks.
"""
import asyncio
from datetime import datetime
import re
from typing import get_args
from zoneinfo import ZoneInfo

from agrobot.collection import _advance, _FORBID
from agrobot.field_values import field_spec, needs_spoken, normalize_quote, render_readback
from agrobot.schema import _valid_scalar
from agrobot.source_lookup import iter_lookup_inputs
from integration.contracts import EvidenceRef, FieldAddress, SemanticFieldProposal, SemanticProposal, ToolIntent
from integration.dialogue import DialogueController, StaleTurn, _Pending, _PUBLISHED_KB, _COMMERCIAL, _id


CAMPAIGN_ACTIONS = get_args(SemanticProposal.model_fields['action'].annotation)


class ModelDialogueController(DialogueController):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._queued_readbacks = []
        self._skipped_fields = set()
        self._reply_hints = {}
        self._accepted_corrections = {}
        self._rendered_responses = set()

    def _context(self):
        result = super()._context()
        result['manager_name'] = self.snapshot.profile.get('name') or ''
        history = []
        for speech in self._speech:
            if speech.turn_id == 'opening' and speech.response_id in self._delivered:
                history.append({'speaker': 'manager', 'text': speech.text})
        for transcript in self._transcripts[-12:]:
            history.append({'speaker': 'contact', 'text': transcript.text})
            for speech in self._speech:
                if speech.turn_id == transcript.turn_id:
                    if speech.response_id in self._delivered:
                        history.append({'speaker': 'manager', 'text': speech.text})
                    elif speech.response_id in self._invalidated:
                        history.append({'speaker': 'manager', 'interrupted': True})
        result['history'] = history[-30:]
        recent = {}
        for observation in reversed(self._observations):
            if observation.address.path() not in recent:
                recent[observation.address.path()] = {'address': observation.address.model_dump(mode='json'),
                                                     'status': observation.status}
        result['recent_fields'] = list(recent.values())[:12]
        result['dialogue_status'] = self._status
        if self._question:
            current = result['current_question']
            current['delivered'] = self._question.response_id in self._delivered
            if self._question.address:
                field = self._field(self._question.address)
                current['field'] = {key: field[key] for key in ('key', 'label', 'type', 'unit', 'options') if key in field}
            elif self._question.table_key:
                table = next(f for f in self.schema['fields'] if f['key']==self._question.table_key)
                current['table_label'] = table.get('label', table['key'])
        pending = self._pending
        result['pending_confirmation'] = None if pending is None else {
            'kind': pending.kind,
            'delivered': pending.response_id in self._delivered,
            'readback': self._pending_text(),
            'candidate': pending.candidate.model_dump(mode='json', include={'address','value'}) if pending.candidate else None,
            'callback_at': pending.value,
            'tool_id': pending.tool_id,
            'inputs': pending.inputs,
            'options': pending.options,
        }
        for entry in result['supported_actions']:
            tool = next((t for t in self._declared_tools() if t['id'] == entry['id']), None)
            if tool is None:
                continue
            entry.update(kind=tool['kind'], description=tool.get('description', ''),
                         label=tool.get('label') or tool['id'], lookup=tool.get('lookup', {}).get('speak', {}))
            bindings = ([inputs for _, inputs in iter_lookup_inputs(tool, self.card)] if 'lookup' in tool
                        else [{key: self.card.get(key) for key in tool['inputs']}])
            entry['verified_inputs'] = [b for b in bindings if all(v is not None for v in b.values())]
        return result

    def _consume(self, transcript):
        # Terminal state is a business invariant, not a linguistic classifier.
        # Normal turns, including refusals and assent, go through the LLM.
        return None

    async def _interpret(self, context, transcript):
        model = self.semantic_model
        allowed = set(CAMPAIGN_ACTIONS)
        question, pending = self._question, self._pending
        more = question is not None and question.kind == 'more' and pending is None
        if not more:
            allowed.difference_update(('new_item','more','close_table'))
        if not pending:
            allowed.difference_update(('confirm','decline'))
        if not pending or pending.kind != 'option':
            allowed.discard('select_option')
        if not question or not question.address:
            allowed.discard('skip')
        if not any(t['mode']=='read' for t in context['supported_actions']):
            allowed.discard('read')
        if not any(t['mode']=='write' for t in context['supported_actions']):
            allowed.discard('prepare_write')
        try:
            proposal = await model.interpret_campaign(context, transcript.text,
                tuple(action for action in CAMPAIGN_ACTIONS if action in allowed))
            return proposal if isinstance(proposal, SemanticProposal) else SemanticProposal.model_validate(proposal)
        except asyncio.CancelledError:
            raise
        except Exception:
            # An explicit stop request remains effective during a provider outage.
            # No business facts, callback or write are inferred by a fallback parser.
            if _FORBID.search(transcript.text.casefold()):
                return SemanticProposal(action='refusal_do_not_call', quote=transcript.text)
            raise

    def _evidence_quote(self, transcript, quote, **binding):
        ref = self._quote(transcript, quote)
        if binding:
            data = self._evidence[-1].model_dump(mode='python')
            self._evidence[-1] = EvidenceRef.model_validate(dict(data, **binding))
        return ref

    def _pending_text(self):
        if self._pending is None:
            return ''
        if self._pending.kind == 'field':
            return self._readback(self._pending.candidate)
        if self._pending.kind == 'callback':
            value = datetime.fromisoformat(self._pending.value).astimezone(ZoneInfo(self.timezone)).isoformat()
            return render_readback({'key':'callback','type':'datetime','label':'Перезвонить'}, value)
        if self._pending.kind == 'write':
            return self._write_text(self._pending.tool_id, self._pending.inputs)
        return super()._resume_prompt()

    def _question_text(self):
        if self._question and self._question.kind == 'more':
            return 'Хотите добавить что-нибудь ещё?'
        return super()._question_text()

    def _resume_prompt(self):
        return self._pending_text() if self._pending else self._question_text()

    def _conversational_reply(self, message):
        # A conversational aside never replaces the controller's current task.
        # The planner's free text is a wording hint, not an accepted fact or
        # a new question on which the next response can depend.
        response = (self._incomplete_response('') if self._question is None and self._status=='manager_review'
                    else self._response(self._resume_prompt()))
        if message.strip():
            self._reply_hints[response.response_id] = message.strip()
        return response

    def _advance_position(self, skipped_tables):
        return _advance({'card': self.card, 'closed': self._closed_tables + skipped_tables},
                        self.schema['fields'], self._skipped_fields)

    def _incomplete_response(self, prefix):
        return self._response(prefix + 'Некоторые сведения ещё неизвестны. Можно уточнить их или завершить разговор?')

    @staticmethod
    def _address_key(address):
        return address.table_key, address.item_id, address.field_key

    def _next(self, prefix=''):
        if self._queued_readbacks:
            candidate = self._queued_readbacks.pop(0)
            self._new_question('field', candidate.address)
            self._question.id = candidate.question_id
            self._pending = _Pending('field', candidate.question_id, candidate=candidate)
            return self._response(self._readback(candidate))
        return super()._next(prefix)

    def _failed(self, reason):
        # Repeated uncertainty is a review reason, not an instruction to hang up.
        question = self._question
        key = question.address.path() if question and question.address else question.id if question else 'session'
        self._failures[key] = self._failures.get(key, 0) + 1
        if self._failures[key] >= 2 and question and question.kind == 'field':
            self._issues.append(f'{reason}:{key}')
            self._skipped_fields.add(self._address_key(question.address))
            self._pending = None
            return self._next('Оставим этот вопрос пока открытым. ')
        if self._pending:
            return self._response('Уточните, пожалуйста. ' + self._pending_text())
        return self._response('Не удалось однозначно понять сведения. ' + self._question_text())

    def _field_value(self, transcript, address, quote, value):
        spec = self._field(address)
        if not quote or len(quote) > 2048 or transcript.text.count(quote) != 1:
            raise ValueError('Field requires an exact quoted fragment')
        literal = normalize_quote(spec, quote, at=self.started_at, timezone=self.timezone)
        mapping = {}
        if spec['type'] in ('enum', 'boolean') and value is not None:
            if not _valid_scalar(spec, value):
                raise ValueError('Semantic mapping is outside the configured alternatives')
            if literal is not None and (type(literal) is not type(value) or literal != value):
                raise ValueError('Semantic mapping contradicts the literal value')
            if literal is None:
                mapping = {'semantic_field': address.path(), 'semantic_value': value}
            literal = value
        elif value is not None and literal != value:
            raise ValueError('Model value differs from literal normalization')
        if literal is None or not _valid_scalar(spec, literal):
            raise ValueError('Unverifiable field value')
        return spec, literal, mapping

    def _collect(self, transcript, facts, *, correction_target=''):
        if not facts or len({f.address.path() for f in facts}) != len(facts):
            return self._failed('ambiguous_fields')
        if self._pending and self._pending.kind != 'field':
            return self._response(self._pending_text())
        # Validate all addresses and literal values before applying any batch.
        parsed = [(fact, *self._field_value(transcript, fact.address, fact.quote, fact.value)) for fact in facts]
        if (self._question and self._question.address in [fact.address for fact in facts] and
                self._question.response_id not in self._delivered and not correction_target):
            return self._response(self._pending_text() or self._question_text())
        if not correction_target and any(self._row(fact.address).get(fact.address.field_key) not in (None, value)
                                         for fact, _, value, _ in parsed):
            return self._failed('existing_value_requires_correction')
        if correction_target:
            if transcript.text.count(correction_target) != 1 or len(parsed) != 1:
                return self._failed('ambiguous_correction')
            target_ref = self._quote(transcript, correction_target)
        else:
            target_ref = None
        incoming = {fact.address.path() for fact in facts}
        if self._pending and self._pending.candidate.address.path() not in incoming:
            self._queued_readbacks.insert(0, self._pending.candidate)
        self._queued_readbacks = [p for p in self._queued_readbacks if p.address.path() not in incoming]
        self._pending = None
        for fact, spec, value, mapping in parsed:
            address = fact.address
            if self._question and self._question.address == address:
                question_id = self._question.id
                delivery = self._delivered.get(self._question.response_id)
            else:
                question_id, delivery = _id(), None
            ref = self._evidence_quote(transcript, fact.quote, **mapping)
            refs = list(dict.fromkeys([ref] + ([target_ref] if target_ref else []) + ([delivery] if delivery else [])))
            requires_readback = needs_spoken(spec)
            observation = self._make_observation(address, value, 'candidate' if requires_readback else 'confirmed',
                refs, transcript, question_id, self._last_fact.get(address.path()))
            self._skipped_fields.discard(self._address_key(address))
            if requires_readback:
                self._queued_readbacks.append(observation)
            else:
                self._row(address)[address.field_key] = value
                self._last_fact[address.path()] = observation.observation_id
                self._failures.pop(address.path(), None)
        response = self._next()
        if correction_target and not self._pending:
            fact, spec, value, _ = parsed[0]
            self._accepted_corrections[response.response_id] = {'field': spec.get('label', fact.address.field_key),
                                                               'value': value, 'unit': spec.get('unit')}
        return response

    def _new_or_close_row(self, transcript, proposal, *, add):
        if not self._question or self._question.kind != 'more' or self._question.response_id not in self._delivered:
            return self._failed('no_active_table')
        self._quote(transcript, proposal.quote)
        table_key = self._question.table_key
        if add:
            rows = self.card[table_key]
            if len(rows) >= 50:
                return self._review('item_limit')
            rows.append({'item_id': _id()})
        else:
            self._closed_tables.append(table_key)
        return self._next()

    def _apply_confirmation(self, transcript, proposal):
        pending = self._pending
        if not pending:
            return self._new_or_close_row(transcript, proposal, add=proposal.action == 'confirm')
        if proposal.action == 'select_option':
            if pending.kind != 'option' or not proposal.option_index or proposal.option_index > len(pending.options):
                return self._failed('invalid_option')
            if pending.response_id not in self._delivered:
                return self._response(self._pending_text())
            ref = self._quote(transcript, proposal.quote)
            inputs = pending.options[proposal.option_index - 1]
            self._new_question('write')
            self._pending = _Pending('write', self._question.id, refs=(*pending.refs, ref),
                                     tool_id=pending.tool_id, inputs=inputs)
            return self._write_confirmation(pending.tool_id, inputs)
        if proposal.action == 'decline':
            self._quote(transcript, proposal.quote)
            if pending.kind == 'field':
                self._pending = None
                return self._failed('readback_rejected')
            self._pending, self._question = None, self._previous_question if pending.kind in ('write', 'option') else None
            return self._response('Договорённость отменена. ' + self._question_text())
        if pending.kind == 'option':
            return self._response(self._pending_text())
        delivery = self._delivered.get(pending.response_id)
        if not delivery:
            return self._response(self._pending_text())
        assent = self._evidence_quote(transcript, proposal.quote, assent_for=pending.response_id)
        refs = [delivery, assent]
        if pending.kind == 'field':
            return self._confirm(pending.candidate, transcript, refs, prefix='')
        if pending.kind == 'callback':
            self._callback_at = pending.value
            self._callback_refs = list(pending.refs) + refs
            self._pending, self._terminal, self._status = None, True, 'complete'
            return self._effect('callback', callback_at=self._callback_at, evidence_refs=self._callback_refs, text=transcript.text)
        intent = ToolIntent(tool_call_id=_id(), scope=self.scope, turn_id=self._current_turn,
                            tool_id=pending.tool_id, mode='write', inputs=pending.inputs,
                            consent_ref=assent, idempotency_key=_id())
        self._intents[intent.tool_call_id] = intent
        self._pending, self._question = None, self._previous_question
        return self._effect('write', intent=intent, evidence_refs=list(pending.refs) + refs)

    def _read_or_write(self, transcript, proposal):
        mode = 'read' if proposal.action == 'read' else 'write'
        quote = self._quote(transcript, proposal.quote)
        if proposal.tool_id == _PUBLISHED_KB:
            query = proposal.inputs.get('query')
            if (mode != 'read' or not self._knowledge_enabled() or set(proposal.inputs) != {'query'} or
                    not isinstance(query, str) or not 1 <= len(query.strip()) <= 200):
                return self._failed('invalid_knowledge_query')
            inputs = {'query': query.strip()}
        else:
            _, inputs = self._tool(proposal.tool_id, proposal.inputs, mode)
        if mode == 'write':
            if self._pending:
                return self._response(self._pending_text())
            self._previous_question = self._question
            self._new_question('write')
            self._pending = _Pending('write', self._question.id, refs=(quote,), tool_id=proposal.tool_id, inputs=inputs)
            return self._write_confirmation(proposal.tool_id, inputs)
        intent = ToolIntent(tool_call_id=_id(), scope=self.scope, turn_id=self._current_turn,
                            tool_id=proposal.tool_id, mode='read', inputs=inputs)
        self._intents[intent.tool_call_id] = intent
        return self._effect('read', intent=intent, evidence_refs=[quote])

    def _write_text(self, tool_id, inputs):
        tool = next(t for t in self._declared_tools() if t['id']==tool_id)
        title = tool.get('label') or 'выполнить согласованное действие'
        values = []
        for key, value in inputs.items():
            try:
                label = field_spec(self.schema, None, key).get('label') or key
            except ValueError:
                label = key
            values.append(f'{label}: {value}')
        return f'Подтвердите, пожалуйста, {title}' + (f' ({", ".join(values)})' if values else '') + '. Выполняем?'

    def _write_confirmation(self, tool_id, inputs):
        return self._response(self._write_text(tool_id, inputs))

    def _published_knowledge_reply(self, receipt):
        receipt_ref = self._receipt_ref(receipt)
        sources = [receipt_ref]
        excerpts = []
        query = self._intents[receipt.tool_call_id].inputs['query']
        if receipt.outcome == 'succeeded':
            rows = (receipt.result or {}).get('rows', [])
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                resource = {'manager':self.snapshot.manager_id, 'campaign':self.snapshot.campaign_id}.get(row.get('scope'))
                fragment, match = row.get('fragment'), row.get('matched_query', query)
                if (resource is None or row.get('owner_id') != resource or
                        row.get('version') != self.snapshot.kb_versions.get(resource) or row.get('commercial') is not False or
                        not isinstance(fragment, str) or not isinstance(match, str) or not match.strip() or
                        match.casefold() not in fragment.casefold() or _COMMERCIAL.search(fragment) or
                        not row.get('document_id') or not row.get('locator')):
                    continue
                fragment = fragment.strip()
                if len(fragment) > 400:
                    sentences = re.split(r'(?<=[.!?])\s+', fragment)
                    fragment = next((sentence for sentence in sentences if len(sentence)<=400 and match.casefold() in sentence.casefold()), '')
                if not fragment or sum(map(len, excerpts)) + len(fragment) > 650:
                    continue
                evidence = EvidenceRef(evidence_id=_id(), kind='knowledge_fragment', scope=self.scope,
                    source_id=f'{resource}:{row["document_id"]}', version=row['version'], document_id=row['document_id'],
                    locator=row['locator'], content_ref=receipt.result_ref or receipt.receipt_id,
                    source_ref=receipt_ref, quote=fragment)
                self._evidence.append(evidence)
                sources.append(evidence.evidence_id)
                excerpts.append(fragment)
        if excerpts:
            outcome = 'В опубликованном справочнике указано: ' + ' '.join(excerpts)
        else:
            outcome = 'В справочнике подходящей записи не найдено.' if receipt.outcome == 'succeeded' else 'Не удалось получить сведения из справочника.'
        return self._response(outcome + ' ' + self._resume_prompt(), sources=sources)

    def _apply(self, transcript, proposal):
        action = proposal.action
        if self._terminal and action not in ('refusal_do_not_call', 'refusal_non_target'):
            return self._response('Разговор завершён.', terminal=True)
        if action == 'clarify' and proposal.reply.strip().endswith('?') and proposal.reply.count('?') == 1:
            response = self._response(proposal.reply.strip())
            self._rendered_responses.add(response.response_id)
            return response
        if action == 'clarify' and not proposal.reply.strip():
            return self._failed('unclear_value')
        if action in ('chat', 'clarify'):
            return self._conversational_reply(proposal.reply)
        if action == 'unknown':
            return self._failed('undetermined_intent')
        if action in ('confirm', 'decline', 'select_option'):
            return self._apply_confirmation(transcript, proposal)
        if action in ('answer', 'correct', 'collect'):
            if action == 'collect':
                return self._collect(transcript, proposal.facts)
            address = proposal.address or (self._question.address if self._question and action == 'answer' else None)
            if address is None:
                return self._failed('missing_field_address')
            if action == 'correct' and not proposal.target_quote:
                return self._failed('ambiguous_correction')
            return self._collect(transcript, [SemanticFieldProposal(address=address, quote=proposal.quote, value=proposal.value)],
                                 correction_target=proposal.target_quote if action == 'correct' else '')
        if action == 'revoke':
            address = proposal.address
            if address is None or not proposal.target_quote or transcript.text.count(proposal.target_quote) != 1:
                return self._failed('ambiguous_revocation')
            if self._row(address).get(address.field_key) is None:
                return self._failed('invalid_revocation')
            ref = self._quote(transcript, proposal.quote)
            self._new_question('field', address)
            self._make_observation(address, None, 'revoked', [ref], transcript, self._question.id, self._last_fact.get(address.path()))
            self._row(address)[address.field_key] = None
            self._pending = None
            return self._response(self._question_text())
        if action in ('new_item', 'more', 'close_table'):
            return self._new_or_close_row(transcript, proposal, add=action != 'close_table')
        if action == 'skip' and self._question and self._question.address:
            self._quote(transcript, proposal.quote)
            self._skipped_fields.add(self._address_key(self._question.address))
            self._issues.append('unknown_field:' + self._question.address.path())
            self._pending = None
            return self._next()
        if action in ('read', 'prepare_write'):
            return self._read_or_write(transcript, proposal)
        if action == 'callback':
            if proposal.quote and transcript.text.count(proposal.quote) != 1:
                return self._failed('callback_time_unknown')
            return self._callback(transcript, proposal.quote)
        if action == 'busy':
            self._busy_refs.append(self._quote(transcript, proposal.quote))
            self._pending = None
            self._new_question('callback')
            return self._response(self._question_text())
        if action in ('refusal_do_not_call', 'refusal_non_target'):
            if not proposal.quote or transcript.text.count(proposal.quote) != 1:
                return self._failed('unverified_refusal')
            return self._refusal(transcript, 'do_not_call' if action == 'refusal_do_not_call' else 'non_target')
        if action == 'finish':
            self._quote(transcript, proposal.quote)
            return self._finish_response()
        return self._failed('unverified_intent')

    async def _render(self, response):
        if response.response_id in self._rendered_responses:
            return response
        composer = getattr(self.semantic_model, 'compose_campaign_reply', None)
        if composer is None:
            return response
        async with self._lock:
            version = self._state_version
            if self._finished is not None or self._active_response is not response or response.response_id in self._invalidated:
                raise StaleTurn('Response was superseded before wording')
            context = self._context()
            context['reply_hint'] = self._reply_hints.pop(response.response_id, '')
            context['accepted_correction'] = self._accepted_corrections.pop(response.response_id, None)
            context['allow_spoken_answer'] = bool(response.turn_id == 'opening' or response.sources or
                                                  context['reply_hint'] or context['accepted_correction'])
            # Exact readbacks and receipts must remain part of the actual audio.
            knowledge = any(ref.kind == 'knowledge_fragment' and ref.evidence_id in response.sources for ref in self._evidence)
            cited_receipts = {ref.receipt_id for ref in self._evidence if ref.kind=='tool_receipt' and ref.evidence_id in response.sources}
            receipts = [r for r in self._tool_receipts if r.receipt_id in cited_receipts]
            ordinary_read = bool(receipts) and all(r.mode=='read' and r.outcome=='succeeded' and any(
                t['id']==self._intents[r.tool_call_id].tool_id and 'lookup' not in t for t in self._declared_tools()) for r in receipts)
            can_rephrase = knowledge or ordinary_read
            if context['accepted_correction'] and self._question and self._question.kind == 'more':
                required = response.text
            elif self._pending and can_rephrase:
                required = self._pending_text()
            else:
                required = response.text if self._pending or (response.sources and not can_rephrase) or response.terminal else ''
            needs_question = bool(self._question and not response.terminal and not required)
        try:
            text = await composer(context, response.text, required)
        except asyncio.CancelledError:
            raise
        except Exception:
            text = ''
        async with self._lock:
            if self._state_version != version or self._finished is not None or self._active_response is not response:
                raise StaleTurn('Model wording belongs to an obsolete turn')
            self._rendered_responses.add(response.response_id)
            if (not isinstance(text, str) or not text.strip() or len(text) > 1000 or
                    (required and not text.strip().endswith(required)) or
                    (needs_question and (not text.strip().endswith('?') or text.count('?') != 1)) or
                    set(re.findall(r'\d+', text)) - set(re.findall(r'\d+', response.text +
                                                                   str(context['accepted_correction'] or '')))):
                return response
            rendered = response.model_copy(update={'text': text.strip()})
            self._speech[self._speech.index(response)] = rendered
            self._active_response = rendered
            for key, (transcript, saved) in self._processed.items():
                if saved is response:
                    self._processed[key] = (transcript, rendered)
                    break
            return rendered

    async def start_call(self):
        return await self._render(await super().start_call())

    async def on_final(self, *args, **kwargs):
        return await self._render(await super().on_final(*args, **kwargs))
