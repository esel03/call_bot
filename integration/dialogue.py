"""One version-pinned campaign controller for text, browser and phone transports.

The controller accepts final utterances and delivery observations. The model may
suggest a literal quotation and an intent; normalization, identity, consent,
confirmation and progression are handled locally.
"""
import asyncio
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import re
from time import monotonic_ns
from uuid import uuid4

from agrobot.collection import _advance, _ask, _FORBID, _YES, _NO, _MORE, _DONE, collection_routes
from agrobot.funnel import _matches
from agrobot.field_values import canonical, datetime_quote, field_spec, needs_spoken, normalize_quote, render_readback
from agrobot.schema import validate_card, _valid_scalar
from agrobot.source_lookup import iter_lookup_inputs, knowledge_lookup, _select
from agrobot.tools import available_tools

from integration.contracts import (
    CallScope, CampaignSnapshot, DialogueCapture, DialogueEffect, EvidenceRef,
    FieldAddress, FinalTranscript, Observation, PlaybackObservation, SemanticProposal,
    SpeechResponse, ToolIntent, ToolReceipt, validate_binding,
)


_CORRECTION_TARGET = re.compile(r'\bна\s+|:\s+', re.I)
_ROW_WORD = r'(?:позици\w*|строк\w*|элемент\w*)'
_ROW_NUMBER = re.compile(rf'\b{_ROW_WORD}\s*(?:номер\s*)?[1-9]\d?\b')
_CORRECTION = re.compile(r'\b(?:исправ[ьилт]\w*|поправ\w*|уточн\w*|измен\w*|замен\w*|ошиб\w*|неверно)\b')
_BUSY = re.compile(r'\b(?:я занят[а]?|мы заняты|сейчас (?:занят[а]?|заняты|неудобно|нет времени)|нет времени говорить|не могу сейчас говорить|руководитель занят)\b')
_CALLBACK = re.compile(r'\b(?:перезвон\w*|позвон\w*|набер\w*|свяж\w*)\b')
_CALLBACK_REQUEST = re.compile(r'\b(?:перезвони(?:те)?|позвони(?:те)?|наберите|свяжитесь|(?:прошу|можно|давайте)\s+(?:перезвонить|позвонить|набрать|связаться))\b')
_NON_TARGET = re.compile(r'\b(?:не (?:наш|наша|наше) (?:профиль|сфера|деятельность)|не занимаемся этим|нецелев\w*|не производим и не продаем|не оказываем такие услуги)\b')
_EXPLICIT_OUTSIDE_PROFILE = re.compile(r'\b(?:не занимаемся|не специализируемся|не работаем с|не оказываем|не производим и не продаем)\b')
_PUBLISHED_KB = 'published_knowledge_search'
_REFERENCE_REQUEST = re.compile(r'\b(?:что такое|что означает|что значит|расскаж\w* (?:про|о)|подскаж\w*|какие условия|как работает|где находится|какой порядок|что говорится)\b')
_REFERENCE_QUERY = re.compile(r'^\s*(?:что такое|что означает|что значит|расскажите(?:\s+(?:про|о))?|подскажите(?:\s+(?:про|о))?)(?:\s*,?\s*пожалуйста,?)?[\s,]+(.+?)\s*[?!.]*\s*$', re.I)
_WRITE_IMPERATIVE = re.compile(r'^(?:пожалуйста[ ,]+)?(?:забронируйте|зарезервируйте|закажите|оформите|запишите|назначьте|создайте|сохраните)\b')
_WRITE_WORD = re.compile(r'\b(?:брониру\w*|заброниру\w*|резервир\w*|зарезервир\w*|заказыва\w*|закаж\w*|оформ\w*|запиш\w*|назнач\w*|созда\w*|сохран\w*)\b')
_WRITE_UNCERTAIN = re.compile(r'\b(?:не|нет|ни|пока|если|может|возможно|наверное|или|либо|отмена|отмените|не уверен\w*)\b')
_COMMERCIAL = re.compile(r'\b(?:цен[аыуеойн]\w*|стоимост\w*|ндс|руб(?:ль|ля|лей|л\w*)?|прайс\w*|тариф\w*)\b|₽', re.I)
_DIRECT_ACTION = re.compile(r'\b(?:проверь\w*|узнай\w*|подскаж\w*|заброниру\w*|закаж\w*|получ\w* данные|сколько стоит|какая цена)\b')
_UNCERTAIN = re.compile(r'\b(?:или|либо|наверное|возможно|не уверен\w*|не знаю|не помню|неизвестно)\b')
_ACTIONS = ('answer', 'correct', 'revoke', 'new_item', 'more', 'finish', 'callback',
            'refusal_non_target', 'clarify', 'read', 'prepare_write', 'unknown')


def _id():
    return uuid4().hex


def _instant():
    return monotonic_ns() // 1_000_000


@dataclass
class _Question:
    id: str
    address: FieldAddress | None
    kind: str
    table_key: str | None = None
    response_id: str | None = None


@dataclass
class _Pending:
    kind: str
    question_id: str
    response_id: str | None = None
    candidate: Observation | None = None
    value: str | None = None
    refs: tuple[str, ...] = ()
    tool_id: str | None = None
    inputs: dict | None = None
    options: list[dict] | None = None


class StaleTurn(ValueError):
    """The transport superseded this turn before its effect was ready."""


class DialogueController:
    def __init__(self, snapshot, scope, semantic_model=None, effects=None, *,
                 initial_card=None, base_card_version=None, started_at=None):
        self.scope = scope if isinstance(scope, CallScope) else CallScope.model_validate(scope)
        self.snapshot = (snapshot.model_copy(deep=True) if isinstance(snapshot, CampaignSnapshot)
                         else CampaignSnapshot.from_view(snapshot, self.scope))
        validate_binding(self.scope, self.snapshot)
        if self.scope.session_id is None:
            raise ValueError('Dialogue requires a bound media/test session')
        self.semantic_model = semantic_model
        self.effects = effects
        self.base_card_version = self.scope.base_card_version if base_card_version is None else base_card_version
        if self.base_card_version != self.scope.base_card_version:
            raise ValueError('Base card version differs from admitted scope')
        self.started_at = (datetime.fromisoformat(started_at) if isinstance(started_at, str)
                           else started_at or datetime.now(timezone.utc))
        if self.started_at.utcoffset() is None:
            raise ValueError('A pinned aware session clock is required')
        self.schema = self.snapshot.blocks['schema']
        self._routes = collection_routes(self.snapshot.blocks)
        self.timezone = ((self.snapshot.delivery or self.snapshot.blocks['delivery']).get('timezone')
                         or self.snapshot.blocks['delivery'].get('timezone') or self.snapshot.profile.get('timezone') or 'UTC')
        self.card = {field['key']: [] if field['type'] == 'array<object>' else None
                     for field in self.schema['fields']}
        if initial_card:
            self.card.update(validate_card(self.schema, initial_card)['card'])
        for field in self.schema['fields']:
            if field['type'] == 'array<object>' and self.card[field['key']] is None:
                self.card[field['key']] = []
        self._closed_tables = []
        self._lock = asyncio.Lock()
        self._status = 'open'
        self._terminal = False
        self._finished = None
        self._state_version = 0
        self._epoch = 0
        self._capture_epoch = -1
        self._active_response = None
        self._question = None
        self._pending = None
        self._current_turn = None
        self._previous_question = None
        self._observations = []
        self._evidence = []
        self._transcripts = []
        self._speech = []
        self._playback = []
        self._issues = []
        self._tool_receipts = []
        self._intents = {}
        self._effect_tasks = set()
        self._processed = {}
        self._transcript_by_id = {}
        self._turn_revisions = {}
        self._delivered = {}
        self._invalidated = set()
        self._wait_ids = set()
        self._failures = {}
        self._last_fact = {}
        self._refusal_reason = None
        self._refusal_refs = []
        self._callback_at = None
        self._callback_refs = []
        self._busy_refs = []

    @property
    def status(self):
        return self._status

    @property
    def terminal(self):
        return self._terminal

    def _row(self, addr):
        if addr.table_key is None:
            return self.card
        rows = [r for r in self.card.get(addr.table_key, ()) if r['item_id'] == addr.item_id]
        if len(rows) != 1:
            raise ValueError('Unknown or ambiguous item_id')
        return rows[0]

    def _field(self, addr):
        self._row(addr)
        return field_spec(self.schema, addr.table_key, addr.field_key)

    def _quote(self, transcript, quote):
        index = transcript.text.find(quote)
        if not quote or index < 0 or transcript.text.count(quote) != 1:
            raise ValueError('Quotation must be an unambiguous exact substring of final speech')
        evidence = EvidenceRef(evidence_id=_id(), kind='transcript_quote', scope=self.scope,
                               transcript_ref=transcript.transcript_ref, turn_id=transcript.turn_id,
                               start_char=index, end_char=index + len(quote), quote=quote)
        self._evidence.append(evidence)
        return evidence.evidence_id

    def _new_question(self, kind, address=None, table_key=None):
        self._question = _Question(_id(), address, kind, table_key)
        return self._question

    def _response(self, text, *, terminal=False, sources=()):
        wait_chars = sum(len(response.text) + 1 for response in self._speech
                         if response.turn_id == self._current_turn and response.response_id in self._wait_ids)
        if len(text) + wait_chars > 1000:
            self._issues.append('speech_limit_exceeded')
            self._status, self._terminal = 'manager_review', True
            self._pending, self._question = None, None
            text, terminal = 'Сведения требуют уточнения менеджера.', True
        self._epoch += 1
        if (self._active_response is not None and self._active_response.response_id not in self._delivered
                and self._active_response.response_id not in self._wait_ids):
            self._invalidated.add(self._active_response.response_id)
        result = SpeechResponse(scope=self.scope, response_id=_id(), turn_id=self._current_turn or 'opening',
                                playback_epoch=self._epoch, question_id=self._question.id if self._question else None,
                                state_version=self._state_version, text=text, sources=list(sources), terminal=terminal)
        self._active_response = result
        self._speech.append(result)
        if self._question:
            self._question.response_id = result.response_id
        if self._pending:
            self._pending.response_id = result.response_id
        return result

    def _wait_response(self):
        # The filler is a separate planned speech segment, never a question or
        # confirmation. The subsequent business response may be planned before
        # the filler has actually played; transport acknowledgement remains scoped.
        self._epoch += 1
        response = SpeechResponse(scope=self.scope, response_id=_id(), turn_id=self._current_turn,
                                  playback_epoch=self._epoch, state_version=self._state_version,
                                  text='Секунду, уточню информацию.')
        self._speech.append(response)
        self._wait_ids.add(response.response_id)
        self._active_response = response
        return response

    def _question_text(self):
        if self._question is None:
            return 'Сведения собраны. Есть ли изменения или можно завершить разговор?'
        if self._question.kind == 'more':
            return 'Добавить ещё одну позицию? Скажите «да» или «нет».'
        if self._question.kind == 'callback':
            return 'Уточните точную дату и время перезвона, пожалуйста.'
        if self._question.kind == 'write':
            return 'Подтвердите параметры операции, пожалуйста.'
        if self._question.kind == 'option':
            return 'Выберите один из предложенных вариантов, пожалуйста.'
        field = self._field(self._question.address)
        return _ask(field)

    def _next(self, prefix=''):
        self._pending = None
        routes = [route for route in self._routes if _matches(route['when'], self.card)]
        skipped = [key for route in routes for key in route.get('skip_tables', [])]
        position = self._advance_position(skipped)
        if position is None:
            if any(route.get('request_callback') for route in routes) and not self._callback_at:
                self._new_question('callback')
                self._status = 'open'
                return self._response(prefix + self._question_text())
            self._question = None
            self._status = 'complete' if validate_card(self.schema, self.card)['complete'] else 'manager_review'
            if self._status == 'manager_review':
                self._issues.append('missing_required_fields')
                return self._incomplete_response(prefix)
            return self._response(prefix + self._question_text())
        table, iid, field = position
        if field is None:
            self._new_question('more', table_key=table)
        else:
            self._new_question('field', FieldAddress(table_key=table, item_id=iid, field_key=field))
        self._status = 'open'
        return self._response(prefix + self._question_text())

    def _advance_position(self, skipped_tables):
        return _advance({'card': self.card, 'closed': self._closed_tables + skipped_tables}, self.schema['fields'])

    def _incomplete_response(self, prefix):
        self._terminal = True
        return self._response(prefix + 'Сведения собраны не полностью. Передам их менеджеру.', terminal=True)

    def _ensure_open(self):
        if self._finished is not None:
            raise ValueError('Dialogue capture is closed')

    async def start_call(self):
        async with self._lock:
            self._ensure_open()
            if self._speech:
                return self._speech[0]
            self._state_version += 1
            name = self.snapshot.profile.get('name') or self.snapshot.profile.get('identity', {}).get('name')
            dialogue = self.snapshot.blocks['dialogue']
            greeting = 'Здравствуйте! '
            if isinstance(name, str) and name.strip():
                greeting += f'Меня зовут {name}. '
            opening = dialogue.get('opening')
            if isinstance(opening, str) and opening.strip():
                greeting += opening.strip() + ' '
            return self._next(greeting)

    def _record_playback(self, observation):
        if observation.scope != self.scope:
            raise ValueError('Playback belongs to another session')
        response = next((r for r in self._speech if r.response_id == observation.response_id), None)
        if response is None or response.playback_epoch != observation.playback_epoch:
            raise ValueError('Unknown playback response or epoch')
        if response.response_id in self._delivered:
            return observation.status == 'delivered'
        if observation in self._playback:
            return False
        self._playback.append(observation)
        active = self._active_response is response or (response.response_id in self._wait_ids and
                                                         response.turn_id == self._current_turn)
        if (observation.status == 'delivered' and active and response.response_id not in self._invalidated
                and observation.delivered_text == response.text):
            evidence = EvidenceRef(evidence_id=_id(), kind='speech_delivery', scope=self.scope,
                                   response_id=response.response_id, playback_epoch=response.playback_epoch,
                                   segment_index=observation.segment_index,
                                   evidence_ref=observation.evidence_ref or f'transport:{response.response_id}')
            self._evidence.append(evidence)
            self._delivered[response.response_id] = evidence.evidence_id
            return True
        if observation.status in ('interrupted', 'unknown'):
            self._invalidated.add(response.response_id)
        return False

    async def on_delivery(self, response_id, *, delivered=True):
        async with self._lock:
            if self._finished is not None:
                return False
            if isinstance(response_id, PlaybackObservation):
                observation = response_id
            else:
                response = next((r for r in self._speech if r.response_id == response_id), None)
                if response is None:
                    return False
                observation = PlaybackObservation(scope=self.scope, response_id=response_id,
                                                  playback_epoch=response.playback_epoch,
                                                  status='delivered' if delivered else 'unknown',
                                                  delivered_text=response.text if delivered else '',
                                                  delivered_at_ms=_instant(), evidence_ref=f'transport:{response_id}')
            return self._record_playback(observation)

    async def on_interrupt(self, response_id=None):
        async with self._lock:
            if self._finished is not None or not self._active_response:
                return
            response = self._active_response
            if response_id is not None and response_id != response.response_id:
                response = next((r for r in self._speech if r.response_id == response_id), None)
                if response is None or response.turn_id != self._current_turn:
                    return
            self._state_version += 1
            for planned in self._speech:
                if planned.turn_id != response.turn_id or planned.response_id in self._delivered:
                    continue
                if planned.response_id in self._invalidated:
                    continue
                self._record_playback(PlaybackObservation(scope=self.scope, response_id=planned.response_id,
                                      playback_epoch=planned.playback_epoch, status='interrupted',
                                      delivered_at_ms=_instant()))

    def _make_observation(self, addr, value, status, refs, transcript, question_id, supersedes=None):
        item = Observation(observation_id=_id(), address=addr, value=value, status=status,
                           evidence_refs=refs, turn_id=transcript.turn_id, question_id=question_id,
                           base_card_version=self.base_card_version, supersedes=supersedes)
        self._observations.append(item)
        return item

    def _confirm(self, candidate, transcript, refs, *, prefix='Спасибо. '):
        obs = self._make_observation(candidate.address, candidate.value, 'confirmed',
                                    candidate.evidence_refs + refs, transcript, candidate.question_id,
                                    candidate.observation_id)
        self._row(obs.address)[obs.address.field_key] = obs.value
        self._last_fact[obs.address.path()] = obs.observation_id
        self._failures.pop(obs.address.path(), None)
        return self._next(prefix)

    def _readback(self, candidate):
        field = self._field(candidate.address)
        row = self._row(candidate.address)
        phrase = render_readback(field, candidate.value, row)
        if candidate.address.item_id:
            index = next(i for i, current in enumerate(self.card[candidate.address.table_key], 1)
                         if current['item_id'] == candidate.address.item_id)
            phrase = f'Позиция {index}: {phrase}'
        return phrase

    def _candidate(self, transcript, addr, quote, *, correction=False):
        field = self._field(addr)
        value = normalize_quote(field, quote, at=self.started_at, timezone=self.timezone)
        if value is None or not self._literal_safe(transcript.text, quote, field, correction=correction):
            return self._failed('unclear_value')
        if not self._question or self._question.address != addr:
            self._new_question('field', addr)
        evidence = self._quote(transcript, quote)
        delivery_id = self._delivered.get(self._question.response_id)
        # An explicitly addressed correction does not depend on prior question delivery.
        refs = [evidence] + ([delivery_id] if delivery_id else [])
        item = self._make_observation(addr, value, 'candidate' if needs_spoken(field) else 'confirmed',
                                      refs, transcript, self._question.id, self._last_fact.get(addr.path()))
        if needs_spoken(field):
            try:
                phrase = self._readback(item)
            except ValueError:
                return self._review('readback_unavailable')
            self._pending = _Pending('field', self._question.id, candidate=item)
            return self._response(phrase)
        self._row(addr)[addr.field_key] = value
        self._last_fact[addr.path()] = item.observation_id
        self._failures.pop(addr.path(), None)
        return self._next('Спасибо. ')

    def _literal_safe(self, text, quote, field, *, correction):
        if not quote or len(quote) > 2048 or quote not in text or text.count(quote) != 1:
            return False
        if _UNCERTAIN.search(canonical(text)) or '?' in text:
            return False
        if len(text.strip(' .!')) == len(quote.strip(' .!')):
            return not _CALLBACK.search(canonical(text))
        start = text.index(quote)
        before, after = canonical(text[:start]).strip(' ,.!:—-'), canonical(text[start + len(quote):]).strip(' ,.!:—-')
        if after and not re.fullmatch(r'(?:пожалуйста|спасибо)', after):
            return False
        if start and text[start - 1] not in ' \t:,-—':
            return False
        if correction:
            return bool(_CORRECTION.search(canonical(text))) and ('не ' not in before or ' а ' in before or ' на ' in before)
        if field['type'] in ('number', 'datetime', 'boolean'):
            return not before or bool(re.fullmatch(r'(?:у нас |есть |осталось |это |будет |только |ровно |на )+?', before + ' '))
        return not re.search(r'\b(?:не|нет|ни|без)\b', before)

    def _failed(self, reason):
        self._pending = None
        question = self._question
        key = question.address.path() if question and question.address else question.id if question else 'session'
        self._failures[key] = self._failures.get(key, 0) + 1
        if self._failures[key] >= 2:
            return self._review(f'{reason}:{key}')
        return self._response('Не удалось точно установить ответ. ' + self._question_text())

    def _review(self, reason):
        self._issues.append(reason)
        self._status = 'manager_review'
        self._terminal = True
        self._pending = None
        self._question = None
        return self._response('Не удалось надёжно уточнить сведения. Передам их менеджеру.', terminal=True)

    def _finish_response(self):
        checked = validate_card(self.schema, self.card)
        self._status = 'complete' if checked['complete'] else 'manager_review'
        if not checked['complete']:
            self._issues.append('missing_required_fields')
        self._pending = None
        self._question = None
        self._terminal = True
        return self._response('Спасибо за разговор.' if checked['complete'] else 'Спасибо. Оставшиеся вопросы передам менеджеру.', terminal=True)

    def _effect(self, kind, **kwargs):
        return DialogueEffect(kind=kind, scope=self.scope, effect_id=_id(), turn_id=self._current_turn,
                              question_id=self._question.id if self._question else None,
                              state_version=self._state_version, **kwargs)

    def _refusal(self, transcript, reason):
        self._refusal_reason = reason
        self._refusal_refs = [self._quote(transcript, transcript.text)]
        effect = self._effect('refusal', refusal_reason=reason, evidence_refs=self._refusal_refs, text=transcript.text)
        self._status = 'refused'
        self._terminal = True
        self._pending = None
        self._question = None
        return effect

    def _callback(self, transcript, quote):
        # Entering a new callback request invalidates any stale readback,
        # including a previously proposed but unconfirmed callback time.
        self._pending = None
        value = normalize_quote({'type': 'datetime'}, quote, at=self.started_at, timezone=self.timezone)
        if value is None:
            if not self._question or self._question.kind != 'callback':
                self._new_question('callback')
                return self._response(self._question_text())
            return self._failed('callback_time_unknown')
        local = datetime.fromisoformat(value)
        if local <= self.started_at:
            self._new_question('callback')
            return self._response('Уточните будущую дату и время перезвона, пожалуйста.')
        self._new_question('callback')
        ref = self._quote(transcript, quote)
        self._pending = _Pending('callback', self._question.id, value=local.astimezone(timezone.utc).isoformat(), refs=(ref,))
        phrase = render_readback({'key':'callback','type':'datetime','label':'Перезвонить'}, value)
        return self._response(phrase)

    def _declared_tools(self):
        return [tool for tool in available_tools(self.snapshot.profile.get('skills', []),
                                                  self.snapshot.blocks['actions'].get('tools', []))
                if tool['id'] != _PUBLISHED_KB]

    def _knowledge_enabled(self):
        return any(self.snapshot.kb_versions.get(key, 0) > 0
                   for key in (self.snapshot.manager_id, self.snapshot.campaign_id))

    def _knowledge_request(self, transcript, query):
        if isinstance(query, str) and query in transcript.text:
            direct = _REFERENCE_QUERY.fullmatch(query)
            if direct:
                query = direct.group(1).strip(' ?!.')
        if (not self._knowledge_enabled() or not isinstance(query, str) or not 1 <= len(query) <= 200 or
                query != query.strip() or query not in transcript.text or transcript.text.count(query) != 1 or
                _COMMERCIAL.search(transcript.text)):
            return self._response('Для этого вопроса нужна проверяемая запись справочника. ' + self._resume_prompt())
        evidence = self._quote(transcript, query)
        intent = ToolIntent(tool_call_id=_id(), scope=self.scope, turn_id=self._current_turn,
                            tool_id=_PUBLISHED_KB, mode='read', inputs={'query': query})
        self._intents[intent.tool_call_id] = intent
        return self._effect('read', intent=intent, evidence_refs=[evidence])

    def _resume_prompt(self):
        # A reference lookup cannot detach a pending confirmation from the
        # exact wording that must be delivered and acknowledged before assent.
        pending = self._pending
        if pending is None:
            return self._question_text()
        if pending.kind == 'field':
            return 'Повторю сверку: ' + self._readback(pending.candidate)
        if pending.kind == 'callback':
            # Callback proof requires an isolated, exact spoken readback.
            self._pending = None
            return self._question_text()
        if pending.kind == 'write':
            labels = ', '.join(f'{key}: {value}' for key, value in pending.inputs.items())
            return f'Выполнить операцию {pending.tool_id}: {labels}? Подтверждаете?'
        if pending.kind == 'option':
            phrases = [f'Вариант {i}: ' + ', '.join(f'{key}: {value}' for key, value in option.items())
                       for i, option in enumerate(pending.options, 1)]
            return '. '.join(phrases) + '. Какой вариант выбрать?'
        return self._question_text()

    def _tool(self, tool_id, proposed_inputs, mode):
        tool = next((t for t in self._declared_tools() if t['id'] == tool_id and t['mode'] == mode), None)
        if tool is None:
            raise ValueError('Tool forbidden or unknown')
        if 'lookup' in tool:
            options = [inputs for _, inputs in iter_lookup_inputs(tool, self.card)]
        else:
            options = [{key: self.card.get(key) for key in tool['inputs']}]
        matches = [inputs for inputs in options if all(value is not None for value in inputs.values()) and
                   (not proposed_inputs or proposed_inputs == inputs)]
        if len(matches) != 1:
            raise ValueError('Tool inputs require one complete verified card binding')
        inputs = matches[0]
        return tool, inputs

    def _explicit_commercial_read(self, transcript, spoken):
        """Resolve an explicitly named commercial lookup from verified card inputs."""
        requested = {match.group()[:3] for match in _COMMERCIAL.finditer(spoken)}
        if not requested or _CORRECTION.search(spoken) or not (
                '?' in transcript.text or _REFERENCE_REQUEST.search(spoken) or _DIRECT_ACTION.search(spoken)):
            return None
        candidates = []
        for tool in self._declared_tools():
            if tool['mode'] != 'read' or tool['kind'] != 'knowledge' or 'lookup' not in tool:
                continue
            offered = {match.group()[:3] for label in tool['lookup']['speak'].values()
                       for match in _COMMERCIAL.finditer(canonical(label))}
            if not requested.intersection(offered):
                continue
            for _, inputs in iter_lookup_inputs(tool, self.card):
                if all(value is not None and self._mentions_binding(value, spoken) for value in inputs.values()):
                    candidates.append((tool['id'], inputs))
        if len(candidates) != 1:
            return None
        tool_id, inputs = candidates[0]
        return self._read_or_write(transcript, SemanticProposal(action='read', quote=transcript.text,
                                    tool_id=tool_id, inputs=inputs))

    @classmethod
    def _mentions_binding(cls, value, text):
        term = canonical(str(value))
        if cls._contains_word(term, text):
            return True
        # Permit a single inflected Russian ending of an already verified name.
        # Never construct an input from the utterance or choose an unrelated row.
        return bool(isinstance(value, str) and len(term) >= 5 and re.fullmatch(r'[а-я]+', term)
                    and re.search(r'\b' + re.escape(term[:-1]) + r'[а-я]{0,3}\b', text))

    def _write_declined(self):
        if self._pending and self._pending.kind in ('write', 'option'):
            self._pending, self._question = None, self._previous_question
        return self._response('Операция не будет выполнена без явного согласия. ' + self._resume_prompt())

    def _explicit_write(self, transcript, spoken):
        if not _WRITE_IMPERATIVE.search(spoken):
            return None
        if '?' in transcript.text or _WRITE_UNCERTAIN.search(spoken):
            return self._write_declined()
        compatible = []
        for candidate in self._declared_tools():
            if candidate['mode'] != 'write':
                continue
            try:
                tool, inputs = self._tool(candidate['id'], {}, 'write')
            except ValueError:
                continue
            compatible.append((tool, inputs))
        if len(compatible) != 1:
            return self._response('Уточните, какую доступную операцию нужно выполнить. ' + self._resume_prompt())
        tool, inputs = compatible[0]
        # Only the existing unique card binding is proposed; affirmative
        # confirmation of a delivered readback remains the only write trigger.
        return self._read_or_write(transcript, SemanticProposal(action='prepare_write', quote=transcript.text,
                                    tool_id=tool['id'], inputs=inputs))

    def _read_or_write(self, transcript, proposal):
        mode = 'read' if proposal.action == 'read' else 'write'
        if mode == 'write' and ('?' in transcript.text or _WRITE_UNCERTAIN.search(canonical(transcript.text))):
            return self._write_declined()
        if proposal.tool_id == _PUBLISHED_KB:
            if mode != 'read' or proposal.inputs.keys() - {'query'}:
                return self._failed('forbidden_knowledge_mode')
            return self._knowledge_request(transcript, proposal.inputs.get('query', proposal.quote))
        try:
            tool, inputs = self._tool(proposal.tool_id, proposal.inputs, mode)
            if not proposal.quote:
                raise ValueError('Tool intent requires spoken request')
            quote = self._quote(transcript, proposal.quote)
        except (ValueError, TypeError):
            return self._failed('tool_inputs_unverified')
        if (mode == 'read' and tool['kind'] == 'knowledge' and 'lookup' in tool
                and _COMMERCIAL.search(transcript.text)
                and not all(self._mentions_binding(value, canonical(transcript.text)) for value in inputs.values())):
            return self._response('Уточните значения для поиска в справочнике. ' + self._resume_prompt())
        if mode == 'write':
            self._previous_question = self._question
            self._new_question('write')
            self._pending = _Pending('write', self._question.id, refs=(quote,), tool_id=tool['id'], inputs=inputs)
            return self._write_confirmation(tool['id'], inputs)
        intent = ToolIntent(tool_call_id=_id(), scope=self.scope, turn_id=self._current_turn,
                            tool_id=tool['id'], mode='read', inputs=inputs)
        self._intents[intent.tool_call_id] = intent
        return self._effect('read', intent=intent, evidence_refs=[quote])

    def _write_confirmation(self, tool_id, inputs):
        labels = ', '.join(f'{key}: {value}' for key, value in inputs.items())
        return self._response(f'Выполнить операцию {tool_id}: {labels}? Подтверждаете?')

    def _pending_reply(self, transcript, spoken):
        pending = self._pending
        if pending.kind == 'option':
            previous = next(r for r in self._speech if r.response_id == pending.response_id)
            if pending.response_id not in self._delivered:
                return self._response(previous.text)
            match = re.fullmatch(r'(?:вариант )?([1-9]\d?)', spoken)
            if match and int(match.group(1)) <= len(pending.options):
                inputs = pending.options[int(match.group(1)) - 1]
                ref = self._quote(transcript, transcript.text)
                self._new_question('write')
                self._pending = _Pending('write', self._question.id, refs=(*pending.refs, ref),
                                         tool_id=pending.tool_id, inputs=inputs)
                return self._write_confirmation(pending.tool_id, inputs)
            if spoken in _NO:
                self._pending, self._question = None, self._previous_question
                return self._response('Выбор отменён. ' + self._question_text())
            return self._response(previous.text)
        if spoken not in _YES:
            if spoken in _NO:
                if pending.kind == 'field':
                    return self._failed('readback_rejected')
                previous = self._previous_question if pending.kind == 'write' else None
                self._pending = None
                self._question = previous
                return self._response('Договорённость отменена. ' + self._question_text())
            if pending.kind == 'field':
                candidate = pending.candidate
                value = normalize_quote(self._field(candidate.address), transcript.text,
                                        at=self.started_at, timezone=self.timezone)
                if value is not None and self._literal_safe(transcript.text, transcript.text, self._field(candidate.address), correction=False):
                    self._pending = None
                    return self._candidate(transcript, candidate.address, transcript.text)
            return None
        delivery = self._delivered.get(pending.response_id)
        if not delivery:
            if pending.kind == 'field':
                return self._response(self._readback(pending.candidate))
            if pending.kind == 'callback':
                previous = next(r for r in self._speech if r.response_id == pending.response_id)
                return self._response(previous.text)
            previous = next(r for r in self._speech if r.response_id == pending.response_id)
            return self._response(previous.text)
        assent = self._quote(transcript, transcript.text)
        refs = [delivery, assent]
        if pending.kind == 'field':
            return self._confirm(pending.candidate, transcript, refs)
        if pending.kind == 'callback':
            self._callback_at = pending.value
            self._callback_refs = list(pending.refs) + refs
            self._pending = None
            self._terminal = True
            self._status = 'complete'
            return self._effect('callback', callback_at=self._callback_at, evidence_refs=self._callback_refs, text=transcript.text)
        intent = ToolIntent(tool_call_id=_id(), scope=self.scope, turn_id=self._current_turn,
                            tool_id=pending.tool_id, mode='write', inputs=pending.inputs,
                            consent_ref=assent, idempotency_key=_id())
        self._intents[intent.tool_call_id] = intent
        self._pending = None
        self._question = self._previous_question
        return self._effect('write', intent=intent, evidence_refs=list(pending.refs) + refs)

    def _context(self):
        # Expose only business descriptions and field values, never credentials,
        # transport identifiers, contacts outside this call, or raw tool URLs.
        current = None
        if self._question:
            current = {'question_id': self._question.id, 'kind': self._question.kind,
                       'address': self._question.address.model_dump(mode='json') if self._question.address else None,
                       'text': self._question_text() if self._question.kind != 'write' else 'Подтверждение операции'}
        supported = [{'id': t['id'], 'mode': t['mode'], 'inputs': t['inputs']} for t in self._declared_tools()]
        if self._knowledge_enabled():
            supported.append({'id': _PUBLISHED_KB, 'mode': 'read', 'inputs': ['query'],
                              'description': 'Обычные справочные сведения из опубликованной БЗ, без коммерческих цен'})
        return {'dialogue': deepcopy(self.snapshot.blocks['dialogue']), 'schema': deepcopy(self.schema),
                'card': deepcopy(self.card), 'current_question': current,
                'supported_actions': supported,
                'history': [t.text for t in self._transcripts[-4:]],
                'started_at': self.started_at.isoformat(), 'timezone': self.timezone}

    def _consume(self, transcript):
        spoken = canonical(transcript.text).strip(' .!?')
        if self._refusal_reason:
            return self._response('Разговор завершён по вашей просьбе.', terminal=True)
        if _FORBID.search(spoken):
            return self._refusal(transcript, 'do_not_call')
        if _NON_TARGET.search(spoken):
            return self._refusal(transcript, 'non_target')
        if self._terminal:
            return self._response('Разговор уже завершён.', terminal=True)
        if _BUSY.search(spoken) and not re.search(r'\b(?:не занят[а]?|не заняты|не неудобно)\b', spoken):
            self._busy_refs.append(self._quote(transcript, transcript.text))
            if not _CALLBACK.search(spoken):
                self._new_question('callback')
                self._pending = None
                return self._response('Понимаю. ' + self._question_text())
        if spoken in ('не сейчас', 'позвоните позже', 'перезвоните позже'):
            self._new_question('callback')
            self._pending = None
            return self._response(self._question_text())
        if (_CALLBACK_REQUEST.search(spoken) or
                self._question and self._question.kind == 'callback' and not self._pending):
            # A request to call back always stays within the callback protocol.
            # Unrecognised or ambiguous time wording prompts for clarification;
            # it must not be reinterpreted as a knowledge search by the LLM.
            negated = bool(re.search(r'\bне\s+(?:перезвон\w*|позвон\w*|набер\w*|свяж\w*)\b', spoken))
            return self._callback(transcript, '' if negated else datetime_quote(transcript.text) or '')
        if _WRITE_WORD.search(spoken) and ('?' in transcript.text or _WRITE_UNCERTAIN.search(spoken)):
            return self._write_declined()
        if _WRITE_IMPERATIVE.search(spoken):
            result = self._explicit_write(transcript, spoken)
            if result is not None:
                return result
        commercial = self._explicit_commercial_read(transcript, spoken)
        if commercial is not None:
            return commercial
        if _REFERENCE_REQUEST.search(spoken):
            direct = _REFERENCE_QUERY.fullmatch(transcript.text)
            if self._knowledge_enabled() and direct and not _COMMERCIAL.search(transcript.text):
                return self._knowledge_request(transcript, direct.group(1).strip(' ?!.'))
            if self.semantic_model:
                return None
            return self._response('Уточните, какую запись справочника нужно найти. ' + self._resume_prompt())
        if _CORRECTION.search(spoken):
            result = self._explicit_correction(transcript)
            if result is not None:
                return result
            if self.semantic_model:
                return None
            return self._failed('ambiguous_correction')
        if self._pending:
            result = self._pending_reply(transcript, spoken)
            if result is not None:
                return result
        question = self._question
        if question and question.kind == 'more':
            if spoken in _MORE | _YES and question.response_id in self._delivered:
                rows = self.card[question.table_key]
                if len(rows) >= 50:
                    return self._review('item_limit')
                rows.append(dict(item_id=_id()))
                return self._next()
            if spoken in _NO | _DONE and question.response_id in self._delivered:
                self._closed_tables.append(question.table_key)
                return self._next()
        if spoken in _DONE and (question is None or question.kind != 'more'):
            return self._finish_response()
        if question and question.kind == 'field' and not (_CORRECTION.search(spoken) or _DIRECT_ACTION.search(spoken)):
            field = self._field(question.address)
            value = normalize_quote(field, transcript.text, at=self.started_at, timezone=self.timezone)
            simple_string = (field['type'] != 'string' or len(spoken.split()) <= 5 and not
                             (spoken in _YES | _NO or _UNCERTAIN.search(spoken) or '?' in transcript.text))
            if (value is not None and simple_string and question.response_id in self._delivered and
                    self._literal_safe(transcript.text, transcript.text, field, correction=False)):
                return self._candidate(transcript, question.address, transcript.text)
            if question.response_id not in self._delivered and value is not None and simple_string:
                return self._response(self._question_text())
        if not self.semantic_model:
            return self._failed('undetermined_intent')
        return None

    @staticmethod
    def _contains_word(phrase, text):
        return bool(phrase and re.search(r'(?<!\w)' + re.escape(phrase) + r'(?!\w)', text))

    @classmethod
    def _label_score(cls, field, text):
        key = canonical(field['key'])
        label = canonical(field.get('label') or field['key'])
        if cls._contains_word(key, text) or cls._contains_word(label, text):
            return 3
        terms = [term for term in re.findall(r'\w+', label) if len(term) >= 4]
        if any(cls._contains_word(term, text) for term in terms):
            return 2
        # Handle a single inflected ending in common field labels without
        # treating an arbitrary substring as an address.
        if any(re.search(r'\b' + re.escape(term[:-1]) + (r'\w\b' if len(term) == 4 else r'\w{0,3}\b'), text)
               for term in terms):
            return 1
        return 0

    @staticmethod
    def _ordinal(index, text):
        root = {1: 'перв', 2: 'втор', 3: 'трет', 4: 'четверт', 5: 'пят'}.get(index)
        named = root and re.search(rf'\b(?:{root}\w*\s+{_ROW_WORD}|{_ROW_WORD}\s+{root}\w*)\b', text)
        numbered = re.search(rf'\b{_ROW_WORD}\s*(?:номер\s*)?{index}\b', text)
        return bool(named or numbered)

    def _explicit_address(self, address, text):
        field = self._field(address)
        siblings = (self.schema['fields'] if address.table_key is None else
                    next(f['fields'] for f in self.schema['fields'] if f['key'] == address.table_key))
        scores = {f['key']: self._label_score(f, text) for f in siblings if f['type'] != 'array<object>'}
        score = scores.get(field['key'], 0)
        if not score or any(value >= score for key, value in scores.items() if key != field['key']):
            return False
        if address.table_key is None:
            # A row-qualified correction cannot address a homonymous scalar.
            return not _ROW_NUMBER.search(text) and not any(self._ordinal(i, text) for i in range(1, 6))
        row = self._row(address)
        index = self.card[address.table_key].index(row) + 1
        if self._ordinal(index, text):
            return True
        if _ROW_NUMBER.search(text) or any(self._ordinal(i, text) for i in range(1, 6)):
            return False
        if self._question and self._question.address == address and re.search(r'\b(?:эт\w*|текущ\w*)\b', text):
            return True
        names = [canonical(value) for key, value in row.items() if key != 'item_id' and key != address.field_key
                 and isinstance(value, str) and value and not value.isnumeric()]
        others = [r for r in self.card[address.table_key] if r is not row]
        for name in names:
            if any(name == canonical(v) for other in others for v in other.values() if isinstance(v, str)):
                continue
            if self._contains_word(name, text) or len(name) >= 5 and re.search(r'\b' + re.escape(name[:-1]) + r'\w{0,3}\b', text):
                return True
        return False

    def _correction_addresses(self, text):
        text = canonical(text)
        addresses = []
        for field in self.schema['fields']:
            if field['type'] == 'array<object>':
                addresses.extend(FieldAddress(table_key=field['key'], item_id=row['item_id'], field_key=child['key'])
                                 for row in self.card[field['key']] for child in field['fields'])
            else:
                addresses.append(FieldAddress(field_key=field['key']))
        return [address for address in addresses if self._explicit_address(address, text)]

    def _explicit_correction(self, transcript):
        # A simple, fully specified correction can be resolved without a model.
        # The target phrase excludes the replacement; the replacement is still
        # checked by the existing literal/unit and readback policies.
        if not re.match(r'^\s*(?:исправ\w*|поправ\w*|измен\w*|замен\w*)\b', transcript.text, re.I):
            return None
        markers = list(_CORRECTION_TARGET.finditer(transcript.text))
        if len(markers) != 1:
            return None
        for marker in markers:
            quote = transcript.text[marker.end():].strip(' .!')
            if not quote:
                continue
            targets = self._correction_addresses(transcript.text[:marker.start()])
            if len(targets) != 1:
                continue
            address = targets[0]
            field = self._field(address)
            if (normalize_quote(field, quote, at=self.started_at, timezone=self.timezone) is not None
                    and self._literal_safe(transcript.text, quote, field, correction=True)):
                return self._candidate(transcript, address, quote, correction=True)
        return None

    def _apply(self, transcript, proposal):
        action = proposal.action
        quote = proposal.quote
        if action in ('answer', 'correct', 'revoke'):
            addr = proposal.address or (self._question.address if self._question else None)
            if not addr:
                return self._failed('missing_field_address')
            self._field(addr)
            if action == 'answer':
                if not self._question or self._question.address != addr or self._question.response_id not in self._delivered:
                    return self._failed('stale_question')
            else:
                target_text = transcript.text
                if quote and quote in target_text and action == 'correct':
                    target_text = target_text[:target_text.index(quote)]
                if (self._correction_addresses(target_text) != [addr] or
                        not _CORRECTION.search(canonical(transcript.text))):
                    return self._failed('ambiguous_correction')
            if action == 'revoke':
                if not quote or quote not in transcript.text or self._row(addr).get(addr.field_key) is None:
                    return self._failed('invalid_revocation')
                ref = self._quote(transcript, quote)
                self._new_question('field', addr)
                self._make_observation(addr, None, 'revoked', [ref], transcript, self._question.id,
                                       self._last_fact.get(addr.path()))
                self._row(addr)[addr.field_key] = None
                self._pending = None
                return self._response(self._question_text())
            return self._candidate(transcript, addr, quote, correction=action == 'correct')
        if action in ('read', 'prepare_write'):
            return self._read_or_write(transcript, proposal)
        if action == 'callback' and (_CALLBACK.search(canonical(transcript.text)) or
                                     self._question and self._question.kind == 'callback'):
            return self._callback(transcript, quote if quote in transcript.text else '')
        if (action == 'refusal_non_target' and quote and quote in transcript.text and
                (_NON_TARGET.search(canonical(quote)) or _EXPLICIT_OUTSIDE_PROFILE.search(canonical(quote))) and
                not re.search(r'\b(?:сейчас|сегодня|пока|временно|в этом месяце)\b', canonical(transcript.text))):
            return self._refusal(transcript, 'non_target')
        if action == 'finish' and canonical(transcript.text).strip(' .!?') in _DONE:
            return self._finish_response()
        if action in ('new_item', 'more') and self._question and self._question.kind == 'more' and quote in transcript.text:
            # Keep slot creation under the same deterministic table policy.
            if canonical(quote).strip(' .!?') in _MORE | _YES:
                rows = self.card[self._question.table_key]
                if len(rows) < 50 and self._question.response_id in self._delivered:
                    rows.append(dict(item_id=_id()))
                    return self._next()
        return self._failed('unverified_intent')

    async def _interpret(self, context, transcript):
        result = self.semantic_model.interpret(context, transcript.text, _ACTIONS)
        if inspect.isawaitable(result):
            result = await result
        return result if isinstance(result, SemanticProposal) else SemanticProposal.model_validate(result)

    async def _dispatch(self, effect):
        if self.effects is None:
            if effect.kind in ('read', 'write'):
                return ToolReceipt(receipt_id=_id(), tool_call_id=effect.intent.tool_call_id, scope=self.scope,
                                   mode=effect.kind, outcome='forbidden', reason='No action service configured')
            if self.scope.mode == 'live':
                raise RuntimeError('Live refusal or callback requires its operational effect service')
            return None
        callback = getattr(self.effects, 'execute', self.effects)
        result = callback(effect)
        if inspect.isawaitable(result):
            result = await result
        return result

    def _accept_receipt(self, receipt):
        if not isinstance(receipt, ToolReceipt):
            receipt = ToolReceipt.model_validate(receipt)
        intent = self._intents.get(receipt.tool_call_id)
        if receipt.scope != self.scope or intent is None or receipt.mode != intent.mode or (
                receipt.mode == 'write' and receipt.operation_key != intent.idempotency_key and receipt.outcome == 'succeeded'):
            raise ValueError('Foreign or mismatched tool receipt')
        existing = next((r for r in self._tool_receipts if r.receipt_id == receipt.receipt_id), None)
        if existing and existing != receipt:
            raise ValueError('Conflicting receipt')
        if existing is None:
            self._tool_receipts.append(receipt)
        return receipt, intent

    def _receipt_ref(self, receipt):
        previous = next((e for e in self._evidence if e.kind == 'tool_receipt' and e.receipt_id == receipt.receipt_id), None)
        if previous:
            return previous.evidence_id
        ref = EvidenceRef(evidence_id=_id(), scope=self.scope, kind='tool_receipt',
                          tool_call_id=receipt.tool_call_id, receipt_id=receipt.receipt_id,
                          result_ref=receipt.result_ref, external_id=receipt.external_id)
        self._evidence.append(ref)
        return ref.evidence_id

    def _read_phrase(self, tool, intent, receipt):
        result = receipt.result or {}
        if 'lookup' in tool:
            try:
                if tool['kind'] == 'knowledge':
                    _, phrase = knowledge_lookup(result.get('rows', []), tool, intent.inputs)
                else:
                    _, phrase = _select(tool, intent.inputs, [(row, None) for row in result.get('rows', [])])
                return phrase + ' '
            except (ValueError, KeyError, TypeError):
                return 'Сведений с однозначным подтверждением не найдено. '
        paths = tool.get('result_paths', {})
        values = [f'{name}: {str(value)[:100]}' for name, value in result.items()
                  if name in paths and name != 'status' and type(value) in (str, bool, int, float)]
        return ('; '.join(values) + '. ') if values else 'Информация получена. '

    def _conflict_options(self, tool, intent, receipt):
        data = (receipt.result or {}).get('options', [])
        if tool.get('conflict_policy') != 'reconfirm' or not isinstance(data, list) or not 1 <= len(data) <= 5:
            return []
        options = []
        for entry in data:
            if not isinstance(entry, dict) or not entry.keys() <= set(tool['inputs']) or not entry:
                return []
            values = dict(intent.inputs, **entry)
            for name, value in values.items():
                try:
                    spec = field_spec(self.schema, None, name)
                except ValueError:
                    return []
                if not _valid_scalar(spec, value) or isinstance(value, str) and len(value) > 100:
                    return []
            if values == intent.inputs or values in options:
                continue
            options.append(values)
        return options

    def _published_knowledge_reply(self, receipt):
        receipt_ref = self._receipt_ref(receipt)
        prefix = ('В опубликованном справочнике подходящей записи не найдено. ' if receipt.outcome == 'succeeded'
                  else 'Не удалось получить подтверждённые сведения из справочника. ')
        query = self._intents[receipt.tool_call_id].inputs['query'].casefold()
        sources = [receipt_ref]
        if receipt.outcome == 'succeeded':
            rows = (receipt.result or {}).get('rows', [])
            valid = []
            if isinstance(rows, list):
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    resource = (self.snapshot.manager_id if row.get('scope') == 'manager' else
                                self.snapshot.campaign_id if row.get('scope') == 'campaign' else None)
                    fragment = row.get('fragment')
                    if (resource is None or row.get('owner_id') != resource or
                            type(row.get('version')) is not int or row['version'] != self.snapshot.kb_versions.get(resource) or
                            row.get('commercial') is not False or not isinstance(fragment, str) or
                            not fragment.strip() or query not in fragment.casefold() or _COMMERCIAL.search(fragment) or
                            not isinstance(row.get('document_id'), str) or not row['document_id'] or
                            not isinstance(row.get('locator'), str) or not row['locator']):
                        continue
                    fragment = fragment.strip()
                    if len(fragment) > 320:
                        # Preserve a complete literal sentence instead of
                        # clipping a value, unit, qualification or instruction.
                        starts = [0, *(match.end() for match in re.finditer(r'[.!?](?=\s|$)', fragment)), len(fragment)]
                        excerpts = [fragment[left:right].strip() for left, right in zip(starts, starts[1:])
                                    if 25 <= right - left <= 320 and query in fragment[left:right].casefold()]
                        if not excerpts:
                            continue
                        fragment = excerpts[0]
                    valid.append((row, resource, fragment))
            if valid:
                row, resource, fragment = valid[0]
                ref = EvidenceRef(evidence_id=_id(), kind='knowledge_fragment', scope=self.scope,
                                  source_id=f'{resource}:{row["document_id"]}', version=row['version'],
                                  document_id=row['document_id'], locator=row['locator'],
                                  content_ref=receipt.result_ref or receipt.receipt_id,
                                  source_ref=receipt_ref, quote=fragment)
                self._evidence.append(ref)
                sources.append(ref.evidence_id)
                prefix = (('В опубликованном справочнике найдено несколько записей. Одна из них: «' if len(valid) > 1
                           else 'В опубликованном справочнике указано: «') + fragment + '». ')
        return self._response(prefix + self._resume_prompt(), sources=sources)

    def _tool_reply(self, receipt):
        intent = self._intents[receipt.tool_call_id]
        if intent.tool_id == _PUBLISHED_KB and receipt.mode == 'read':
            return self._published_knowledge_reply(receipt)
        tool = next(t for t in self._declared_tools() if t['id'] == intent.tool_id)
        ref = self._receipt_ref(receipt)
        if receipt.outcome == 'succeeded':
            prefix = (f'Операция подтверждена. Номер: {receipt.external_id}. ' if receipt.mode == 'write'
                      else self._read_phrase(tool, intent, receipt))
            return self._response(prefix + self._resume_prompt(), sources=[ref])
        if receipt.outcome == 'conflict':
            options = self._conflict_options(tool, intent, receipt)
            if options:
                self._previous_question = self._question
                self._new_question('option')
                self._pending = _Pending('option', self._question.id, refs=(ref,), tool_id=tool['id'], options=options)
                phrases = [f'Вариант {i}: ' + ', '.join(f'{key}: {value}' for key, value in option.items())
                           for i, option in enumerate(options, 1)]
                return self._response('Данные изменились. ' + '. '.join(phrases) + '. Какой вариант выбрать?', sources=[ref])
            self._issues.append('tool_conflict:' + receipt.tool_call_id)
            return self._response('Данные изменились. Нужно заново согласовать параметры перед новой операцией. ' + self._question_text())
        if receipt.mode == 'write' and receipt.outcome in ('unknown', 'timeout'):
            return self._review('tool_outcome_unknown:' + receipt.tool_call_id)
        self._issues.append('tool_' + receipt.outcome + ':' + receipt.tool_call_id)
        return self._response('Не удалось получить подтверждение инструмента. ' + self._resume_prompt())

    async def on_tool_result(self, receipt):
        async with self._lock:
            receipt, intent = self._accept_receipt(receipt)
            if self._finished is not None or intent.turn_id != self._current_turn or self._refusal_reason:
                raise StaleTurn('Late tool receipt retained; speech is no longer authorized')
            return self._tool_reply(receipt)

    async def _run_effect(self, effect):
        try:
            receipt = await self._dispatch(effect)
            if effect.intent and receipt is not None:
                async with self._lock:
                    receipt, _ = self._accept_receipt(receipt)
            return receipt, None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return None, type(exc).__name__

    def _submit_effect(self, effect):
        task = asyncio.create_task(self._run_effect(effect))
        self._effect_tasks.add(task)
        task.add_done_callback(self._effect_tasks.discard)
        return task

    async def on_final(self, transcript, *, turn_id=None, capture_epoch=0, revision=0, on_wait=None):
        if isinstance(transcript, str):
            transcript = FinalTranscript(scope=self.scope, turn_id=str(turn_id or _id()),
                                         capture_epoch=capture_epoch, revision=revision, text=transcript,
                                         transcript_ref=_id())
        elif not isinstance(transcript, FinalTranscript):
            transcript = FinalTranscript.model_validate(transcript)
        if transcript.scope != self.scope:
            raise ValueError('Foreign transcript')
        key = (transcript.turn_id, transcript.capture_epoch, transcript.revision)
        async with self._lock:
            self._ensure_open()
            if key in self._processed:
                previous, response = self._processed[key]
                if previous.text != transcript.text:
                    raise ValueError('Conflicting transcript revision')
                if response is None or self._current_turn != transcript.turn_id:
                    raise StaleTurn('Transcript already processed')
                return response
            if transcript.capture_epoch < self._capture_epoch or transcript.turn_id in self._turn_revisions:
                raise StaleTurn('Closed capture epoch or final turn')
            if transcript.transcript_ref in self._transcript_by_id:
                raise ValueError('Transcript reference reused')
            self._turn_revisions[transcript.turn_id] = transcript.revision
            self._capture_epoch = transcript.capture_epoch
            self._processed[key] = (transcript, None)
            self._transcript_by_id[transcript.transcript_ref] = transcript
            self._transcripts.append(transcript)
            self._current_turn = transcript.turn_id
            self._state_version += 1
            version = self._state_version
            result = self._consume(transcript)
            context = self._context() if result is None else None
        if result is None:
            try:
                proposal = await self._interpret(context, transcript)
            except asyncio.CancelledError:
                raise
            except Exception:
                proposal = None
            async with self._lock:
                if self._state_version != version or self._finished is not None:
                    raise StaleTurn('Semantic result is from an obsolete turn')
                try:
                    result = self._apply(transcript, proposal) if proposal else self._failed('semantic_provider_error')
                except (ValueError, KeyError, TypeError):
                    result = self._failed('invalid_model_proposal')
        if isinstance(result, DialogueEffect):
            effect = result
            # Once consent/refusal has been recorded, revoking audio must not
            # undo the durable write or operational refusal. Late receipts are
            # retained but cannot cause speech in a newer generation.
            operation = self._submit_effect(effect)
            if on_wait is not None and effect.intent is not None:
                done, _ = await asyncio.wait((operation,), timeout=1.0)
                if not done:
                    async with self._lock:
                        if self._state_version != version or self._finished is not None:
                            raise StaleTurn('Tool wait is from an obsolete turn')
                        # Recheck after acquiring the lock: never announce an
                        # artificial wait if the tool already returned.
                        filler = None if operation.done() else self._wait_response()
                    if filler is not None:
                        await on_wait(filler)
            receipt, error = await asyncio.shield(operation)
            async with self._lock:
                if self._state_version != version or self._finished is not None:
                    raise StaleTurn('Obsolete effect result')
                if error is not None:
                    self._issues.append('effect_failed:' + effect.kind + ':' + error)
                    if effect.kind == 'refusal':
                        result = self._response('Разговор завершён по вашей просьбе. Запрет требует проверки менеджером.', terminal=True)
                    else:
                        result = self._review('effect_unavailable')
                elif effect.kind == 'refusal':
                    result = self._response('Понял, больше звонить не будем.' if effect.refusal_reason == 'do_not_call' else 'Понял, спасибо. Завершаю разговор.', terminal=True)
                elif effect.kind == 'callback':
                    result = self._response('Спасибо, договорённость зафиксирована.', terminal=True)
                else:
                    result = self._tool_reply(receipt) if receipt is not None else self._review('tool_receipt_missing')
        async with self._lock:
            if self._state_version != version or self._finished is not None:
                raise StaleTurn('Dialogue generation no longer current')
            self._processed[key] = (transcript, result)
            return result

    async def finish(self):
        if self._effect_tasks:
            # Media cleanup already ran; a bounded wait retains committed receipts.
            _, pending = await asyncio.wait(tuple(self._effect_tasks), timeout=3.1)
            if pending:
                self._issues.append('action_receipt_pending')
        async with self._lock:
            if self._finished is not None:
                return self._finished
            self._state_version += 1
            card = deepcopy(self.card)
            for field in self.schema['fields']:
                if field['type'] == 'array<object>':
                    for row in card[field['key']]:
                        for child in field['fields']:
                            row.setdefault(child['key'], None)
            card = validate_card(self.schema, card)['card']
            if self._status == 'open':
                self._status = 'manager_review'
                self._issues.append('incomplete_dialogue')
            if self._pending:
                self._issues.append('unconfirmed_' + self._pending.kind)
            recorded = {p.response_id for p in self._playback}
            for response in self._speech:
                if response.response_id not in recorded:
                    self._playback.append(PlaybackObservation(scope=self.scope, response_id=response.response_id,
                                          playback_epoch=response.playback_epoch, status='unknown'))
            self._finished = DialogueCapture(scope=self.scope, snapshot_id=self.snapshot.snapshot_id,
                                            base_card_version=self.base_card_version, card=card,
                                            observations=self._observations.copy(), evidence=self._evidence.copy(),
                                            transcripts=self._transcripts.copy(), playback=self._playback.copy(),
                                            speech=self._speech.copy(), issues=self._issues.copy(),
                                            refusal_reason=self._refusal_reason, callback_at=self._callback_at,
                                            status=self._status, tool_receipts=self._tool_receipts.copy(),
                                            callback_evidence_refs=self._callback_refs.copy(),
                                            refusal_evidence_refs=self._refusal_refs.copy(), busy_reported=bool(self._busy_refs),
                                            busy_evidence_refs=self._busy_refs.copy())
            return self._finished
