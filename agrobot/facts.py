"""Fold scoped observations into a card. Delivery evidence belongs to QuestionSession."""
from copy import deepcopy
from decimal import Decimal
import json
import re

from .clarification_count import ClarificationEvent, count_clarifications
from .funnel import preview
from .question_state import Attempt, Event, Question, State
from .field_values import field_spec, needs_spoken, render_readback, verify_quote
from .legacy_fields import OFFER_FIELDS, legacy_measurement, verify_legacy_readback
from .schema import SCALAR_TYPES, _valid_scalar, validate_card, validate_schema


_SCOPE = ('campaign_id', 'contact_id', 'attempt_id', 'session_id', 'line_id')
_LINK = ('question_id', 'response_id', 'generation')
_BREAKS = {'playback_aborted': 'aborted', 'delivery_unknown': 'delivery_unknown'}
_ASSENT = ('да', 'верно', 'подтверждаю', 'да, верно')


def _text(value):
    return type(value) is str and bool(value.strip())


def _natural(value):
    return type(value) is int and value >= 0


def _speech(source):
    if (type(source) is not dict or not _text(source.get('quote'))
            or not _text(source.get('turn_id')) or not _natural(source.get('revision'))
            or not _natural(source.get('time_ms'))):
        raise ValueError('Missing speech evidence')


def _normalize(text):
    return ' '.join(text.casefold().replace('ё', 'е').split())


def is_assent(quote):
    return _text(quote) and _normalize(quote).rstrip('.!') in _ASSENT


def _same_fragment(left, right):
    return (all(left[k] == right[k] for k in ('turn_id', 'revision', 'time_ms'))
            and _normalize(left['quote']) == _normalize(right['quote']))


def turn_bindings(state, table, source, *, attempt_id=None):
    if attempt_id is None:
        attempt_id = state['attempt_id']
    return [b for b in state.get('lot_bindings', ())
            if b['table_key'] == table and b['turn_id'] == source['turn_id']
            and b['attempt_id'] == attempt_id
            and all(b[k] == state[k] for k in ('campaign_id', 'contact_id'))]


def _contains_statement(binding, source):
    if any(binding[k] != source[k] for k in ('turn_id', 'revision', 'time_ms')):
        return False
    mention, quote = _normalize(binding['quote']), _normalize(source['quote'])
    if mention == quote:
        return True
    # Only complete tokens of an affirmative mention. Do not cut the sign,
    # thousands group, decimal part or price basis off a measurement.
    if re.search(r'\b(?:не|нет|ни)\b', mention):
        return False
    match = re.search(r'(?<![\w/])' + re.escape(quote) + r'(?![\w/])', mention)
    if not match:
        return False
    before, after = mention[:match.start()], mention[match.end():]
    if quote[0].isdigit() and re.search(r'(?:\d[., ]|[-−+] *)$', before):
        return False
    return not re.match(r' */', after)


def _matching_bindings(bindings, event):
    matches = [b for b in bindings if _contains_statement(b, event['source'])]
    # A label can contradict a unique match, never disambiguate shared evidence.
    label = event.get('fragment_id')
    if len(matches) == 1 and label is not None and label != matches[0]['fragment_id']:
        return []
    return matches


def _reservation(state, event):
    bindings = turn_bindings(state, event.get('table_key'), event['source'],
                             attempt_id=event['attempt_id'])
    matches = _matching_bindings(bindings, event)
    return matches[0] if len(matches) == 1 else None


def _check_reservation(state, event):
    source, item = event['source'], event.get('item_id')
    bindings = turn_bindings(state, event.get('table_key'), source)
    label = event.get('fragment_id')
    if not bindings:
        if label is not None:
            raise ValueError('Unreserved fragment')
        return
    matches = _matching_bindings(bindings, event)
    if item is None and label is None and len(matches) != 1:
        return  # Ambiguous evidence can only request an address.
    if len(matches) != 1 or item is not None and matches[0]['item_id'] != item:
        raise ValueError('Statement does not identify this reservation')
    if any(b['item_id'] == matches[0]['item_id'] and b['revision'] > source['revision']
           for b in bindings):
        raise ValueError('Superseded reservation')


def _distinct_mentions(left, right):
    # Labels count only after both events passed reservation validation.
    return (left.get('fragment_id') is not None and right.get('fragment_id') is not None
            and left['fragment_id'] != right['fragment_id'])


def _unit_key(unit):
    return None if unit is None else _normalize(unit)


def _policy(state, event):
    schema = state.get('schema')
    table, key = event.get('table_key'), event['field']
    spec = field_spec(schema, table, key) if schema is not None else None
    return spec, legacy_measurement(schema, table, key, spec)


def _spoken(state, event):
    spec, legacy = _policy(state, event)
    return legacy or (spec is not None and needs_spoken(spec))


def _literal(state, event, *, readback=False):
    spec, legacy = _policy(state, event)
    if legacy:
        # Legacy measurement/assent pairs have their own bounded grammar.
        return
    value, quote = event['value'], event['source']['quote']
    if spec is None or not ({'question', 'readback', 'unit', 'unit_aliases', 'confirmation',
                             'branch_values'} & spec.keys() or needs_spoken(spec)):
        return _verify_scalar(value, quote)
    if (spec.get('unit') or None) != event['unit']:
        raise ValueError('Unit does not match the published field')
    if readback:
        quote = re.sub(r'^нет,\s+', '', quote.strip(), flags=re.IGNORECASE)
    verify_quote(spec, value, quote, at=state.get('started_at'), timezone=state.get('timezone'))


def _readback_row(state, event):
    """Rebuild the row as of this delivery if a sibling was later corrected."""
    table, item = event.get('table_key'), event.get('item_id')
    row = _row(state, table, item, event['field'], event['kind'], None)[0].copy()
    for key in row.keys() - {'item_id', event['field']}:
        path = f'{table}/{item}/{key}' if table is not None else key
        current = state['facts'].get(path)
        if current is None:
            continue
        for record in reversed([*current.get('history', ()), current]):
            other = state.get('events', {}).get(record.get('event_id'))
            if (not other or other['attempt_id'] != event['attempt_id']
                    or other['base_version'] < event['base_version']):
                row[key] = record['value']
                break
        else:
            row[key] = None
    return row


def _verify_readback(event, question, index, queue, state):
    text = queue.history[index].text
    statement = event['source']
    answer = event.get('answer')
    _speech(answer)
    if (statement['turn_id'] != question.turn_id or statement['turn_id'] == answer['turn_id']
            or statement['time_ms'] >= answer['time_ms']
            or not is_assent(answer['quote'])):
        raise ValueError('No distinct assent')
    if isinstance(question.source, dict):
        evidence = question.source['text'].strip()
        if question.source['revision'] != statement['revision']:
            raise ValueError('Different source revision')
        if statement['quote'].strip() != evidence:
            binding = _reservation(state, event)
            if not binding or binding['quote'].strip() != evidence:
                raise ValueError('Different source statement')
    spec, legacy = _policy(state, event)
    if legacy:
        return verify_legacy_readback(event, question, index, queue, state)
    _literal(state, event, readback=True)
    expected = render_readback(spec, event['value'], _readback_row(state, event))
    if _normalize(text) != _normalize(expected):
        raise ValueError('Readback does not match the field, its value or its row')


def _row(state, table, item, field, kind, question):
    card = state['card']
    if not _text(field) or '/' in field:
        raise ValueError('Invalid field')
    if table is None:
        if item is not None or isinstance(card.get(field), list):
            raise ValueError('Invalid scalar address')
        if 'schema' in state and not any(
                f['key'] == field and f['type'] in SCALAR_TYPES for f in state['schema']['fields']):
            raise ValueError('Unknown scalar field')
        return card, field
    if not _text(table) or '/' in table or not isinstance(card.get(table), list) or field == 'item_id':
        raise ValueError('Invalid table address')
    if 'schema' in state:
        allowed = {f['key'] for t in state['schema']['fields'] if t['key'] == table
                   for f in t.get('fields', ())}
    elif table == 'offers':
        allowed = set(OFFER_FIELDS)
        # A legacy quantity readback has an explicit address even on sparse rows.
        if (question and question.address == (table, item, 'amount')
                and any(row['item_id'] == item and not OFFER_FIELDS.keys() <= row.keys()
                        for row in card[table])):
            allowed.add('amount')
    elif table == 'delivery_rates':
        allowed = {'price'}
    else:
        allowed = {key for row in card[table] for key in row}
    if field not in allowed:
        raise ValueError('Unknown table field')
    if item is None and kind in ('candidate', 'unknown'):
        return None, None
    if not _text(item):
        raise ValueError('Missing item')
    rows = [r for r in card[table] if r['item_id'] == item]
    if len(rows) != 1:
        raise ValueError('Unknown or ambiguous position')
    return rows[0], f'{table}/{item}/{field}'


def _delivery(queue, event, address, barrier):
    if (not _text(event.get('question_id')) or not _text(event.get('response_id'))
            or not _natural(event.get('generation'))):
        raise ValueError('Invalid playback link')
    link = Event('processed', **{k: event.get(k) for k in _LINK})
    question = queue.questions.get(link.question_id)
    if not question or question.address != address:
        raise ValueError('Different question address')
    # Outcomes describe a particular playback, not necessarily the latest one.
    confirming = event['kind'] == 'confirmed'
    start = max(queue.attempt_history_start, barrier)
    for index in reversed(range(start, len(queue.history))):
        latest = queue.history[index]
        if (not latest.is_recap and latest.status != 'cancelled'
                and queue.questions[latest.question_id].address == address
                and (confirming or latest.matches(link))):
            break
    else:
        raise ValueError('No fresh delivery')
    active = queue.active
    if (confirming and active and not active.is_recap and active.status != 'selected'
            and queue.questions[active.question_id].address == address):
        raise ValueError('New delivery in progress')
    expected = _BREAKS.get(event.get('reason'), 'processed')
    if (not latest.matches(link) or latest.status != expected
            or not _text(latest.text)):
        raise ValueError('No matching delivery')
    if confirming and latest.card_version is not None and latest.card_version != event['base_version']:
        raise ValueError('Card changed after commit')
    return question, latest, index


def _distinct_assent_sources(state, previous, event):
    left, right = previous['source'], event['source']
    if left['turn_id'] != right['turn_id'] or left['revision'] != right['revision']:
        return False
    # Timestamps locate individual mentions, not the turn as a whole.
    first = _reservation(state, previous)
    second = _reservation(state, event)
    if first or second:
        return (first is not None and second is not None
                and first['item_id'] == previous['item_id']
                and second['item_id'] == event['item_id']
                and first['fragment_id'] != second['fragment_id'])
    return (left['time_ms'] == right['time_ms']
            and _normalize(left['quote']) != _normalize(right['quote']))


def _check_answer(state, event, question, answer, index):
    _speech(answer)
    if answer['turn_id'] == question.turn_id:
        raise ValueError('Question is not its own answer')
    for q in state['questions']:
        prior = q.get('answer')
        if q.get('attempt_id') != state['attempt_id'] or not prior:
            continue
        if prior['turn_id'] != answer['turn_id']:
            # Observations may be submitted in reverse delivery order.
            if 'delivery_index' in q:
                earlier, later = (prior, answer) if q['delivery_index'] < index else (answer, prior)
                if earlier['time_ms'] >= later['time_ms']:
                    raise ValueError('Obsolete answer')
            continue
        # Distinct addressed fragments of one statement can share its assent,
        # never across fields, tables, independent turns or failed retries.
        previous = state['events'][q['event_id']]
        if not (event['kind'] == previous['kind'] == 'confirmed' and _spoken(state, event)
                and q['table_key'] == question.table_id and q['field'] == question.field
                and q['item_id'] != question.item_id and _same_fragment(prior, answer)
                and _distinct_assent_sources(state, previous, event)):
            raise ValueError('Answer already used')


def _pending_from_previous_attempt(state, questions):
    for q in questions:
        if (q['status'] != 'planned' or q['attempt_id'] == state['attempt_id']
                or q['table_key'] is None or q['item_id'] is not None):
            continue
        origin = state['events'][q['event_id']]
        if all(origin[k] == state[k] for k in ('campaign_id', 'contact_id')):
            yield q


def _restore_address_questions(state, queue):
    start = queue.attempt_history_start
    processed = {a.question_id for a in queue.history[:start]
                 if not a.is_recap and a.status == 'processed'}
    for q in _pending_from_previous_attempt(state, state['questions']):
        key = q['question_id']
        question = queue.questions.get(key)
        # A callback may itself end before the pending retry is enqueued.
        if question is None:
            q.update(attempt_id=state['attempt_id'], delivery_start=start)
            continue
        if question.address != (q['table_key'], None, q['field']):
            continue
        if isinstance(question.source, dict) and question.source != q['source']:
            continue
        if key in processed and queue.statuses[key] == 'processed':
            # Only the playback ended. Keep the candidate, issue a fresh enqueue ID.
            attempt = state['attempt_id']
            serial = 0
            while True:
                retry = f"address-callback:{serial}:{len(attempt)}:{attempt}:{q['event_id']}"
                if retry not in queue.questions:
                    break
                serial += 1
            q['question_id'] = retry
        # A question first enqueued on callback is absent from restored_ids.
        elif key not in queue.restored_ids and key not in queue.open_ids() and not any(
                a.question_id == key and not a.is_recap and a.status != 'cancelled'
                for a in queue.history[start:]):
            continue
        q.update(attempt_id=state['attempt_id'], delivery_start=start)


def _record_question(state, queue, event, address, path):
    candidate = state.get('candidates', {}).get(state['attempt_id'], {}).get(path)
    barrier = candidate['start'] if candidate and event['kind'] == 'confirmed' else 0
    # A first observation can arrive after its own readback. A correction cannot.
    if barrier and _spoken(state, event) and path not in state['facts']:
        origin = state['events'][candidate['event_id']]
        if candidate.get('initial') and _same_observation(origin, event):
            barrier = 0
    if path is None:
        origin = next((q for q in state['questions'] if q['status'] == 'planned'
                       and q['attempt_id'] == state['attempt_id'] and q['question_id'] == event.get('question_id')
                       and (q['table_key'], q['item_id'], q['field']) == address), None)
        if not origin:
            raise ValueError('Unknown address question')
        barrier = origin['delivery_start']
    question, attempt, index = _delivery(queue, event, address, barrier)
    link = {k: event[k] for k in _LINK}
    if any(q.get('attempt_id') == state['attempt_id'] and all(q.get(k) == v for k, v in link.items())
           for q in state['questions']):
        raise ValueError('Delivery already used')
    answer = None
    if attempt.status != 'processed':
        if (event['kind'] != 'unknown' or event['source'] != link
                or not _natural(event['source']['generation'])):
            raise ValueError('Interrupted question has no answer')
        outcome = 'interrupted'
    else:
        outcome = 'failed' if event['kind'] == 'unknown' else 'answered'
        if outcome == 'answered' and _spoken(state, event):
            _verify_readback(event, question, index, queue, state)
            answer = event['answer']
        else:
            answer = event['source']
        _check_answer(state, event, question, answer, index)
    table, item, field = address
    state['questions'].append(dict(**link, table_key=table, item_id=item, field=field,
        attempt_id=state['attempt_id'], kind=question.kind, status=attempt.status,
        text=attempt.text, outcome=outcome, event_id=event['event_id'],
        answer=answer, delivery_index=index))
    if path is None:
        state['questions'][-1]['origin_event_id'] = origin['event_id']
        if outcome == 'failed':
            # A processed ID is terminal; interrupted IDs are reevaluated by the queue.
            origin.update(question_id='address-retry:' + event['event_id'], delivery_start=index + 1)
    return index


def _counts(state):
    events = []
    for q in state['questions']:
        if q.get('attempt_id') != state['attempt_id'] or q.get('status') != 'processed':
            continue
        if q['table_key'] is not None and q['item_id'] is None:
            continue
        position = f"{q['table_key']}/{q['item_id']}" if q['table_key'] is not None else ''
        events.append(ClarificationEvent(q['question_id'], position,
            q['field'], 'retry' if q['kind'] == 'clarification' else 'initial', q['outcome']))
    return {(f'{position}/{field}' if position else field): count_clarifications(events, position=position, field=field)
            for position, field in {(e.position, e.field) for e in events}}


def _same_value(left, right):
    if _unit_key(left['unit']) != _unit_key(right['unit']):
        return False
    a, b = left['value'], right['value']
    if isinstance(a, str) and isinstance(b, str):
        return _normalize(a) == _normalize(b)
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def preserves_known(kind, reason):
    """Неудача уточнения — не отзыв. Сам отзыв меняет поле и имеет порядок."""
    return kind == 'unknown' and reason != 'withdrawn'


def _check_revision(state, address, event):
    table, item, field = address
    source = event['source']
    if table is not None and item is None and _reservation(state, event):
        # Reservation freshness was checked per mention, not per turn.
        return
    for prior in state.get('events', {}).values():
        if (prior['attempt_id'] != state['attempt_id'] or prior['kind'] == 'reference'
                or prior.get('reason') in _BREAKS
                or prior.get('table_key') != table or prior.get('item_id') != item or prior['field'] != field):
            continue
        old = prior['source']
        if old['turn_id'] == source['turn_id']:
            if old['revision'] > source['revision']:
                raise ValueError('Obsolete source revision')
            if old['revision'] == source['revision'] and (table is None or item is not None):
                # Discarding an unverified extraction does not assert a different value.
                discarded = prior['kind'] == 'candidate' and event['kind'] == 'unknown'
                if not _same_fragment(old, source) or not (discarded or _same_value(prior, event)):
                    raise ValueError('Conflicting source revision')
        # A failed answer on another turn is not a correction. Its delivery
        # can be reported out of order and still counts towards review.
        elif any(preserves_known(e['kind'], e.get('reason')) for e in (prior, event)):
            continue
        # Unassigned fragments can describe different lots in either order.
        if (table is None or item is not None) and old['time_ms'] > source['time_ms']:
            raise ValueError('Source predates correction')


def _verify_scalar(value, quote):
    text = _normalize(quote).rstrip('.!')
    if type(value) is bool:
        valid = text == ('да' if value else 'нет')
    elif type(value) in (int, float):
        valid = (re.fullmatch(r'-?[0-9]+(?:[.,][0-9]+)?', text)
                 and Decimal(text.replace(',', '.')) == Decimal(str(value)))
    else:
        unknown = re.fullmatch(r'(?:(?:я|мы) )?(?:пока )?(?:не знаю|не знаем|неизвестно|не помню|'
                               r'затрудняюсь ответить|не могу сказать|нет данных)', text.rstrip(' ?…'))
        valid = not unknown and _normalize(value) == text
    if not valid:
        raise ValueError('Unsupported statement')


def _same_field_fragment(origin, event):
    return (origin['attempt_id'] == event['attempt_id']
            and origin.get('table_key') == event.get('table_key')
            and not _distinct_mentions(origin, event)
            and origin['field'] == event['field'] and _same_fragment(origin['source'], event['source']))


def _same_observation(origin, event):
    return _same_field_fragment(origin, event) and _same_value(origin, event)


def _fragment_owners(state, event):
    """Replacing the delivery barrier does not release an earlier fragment."""
    events = state.get('events', {})
    owners, provisional = set(), set()
    if event.get('item_id') is None and event.get('table_key') is not None:
        bindings = turn_bindings(state, event['table_key'], event['source'], attempt_id=event['attempt_id'])
        provisional.update(b['item_id'] for b in _matching_bindings(bindings, event))
    for prior in events.values():
        if prior['kind'] not in ('candidate', 'confirmed') or not _same_field_fragment(prior, event):
            continue
        if prior['kind'] == 'confirmed':
            owners.add(prior.get('item_id'))
        elif prior.get('item_id') is not None:
            provisional.add(prior['item_id'])
    # A later readback can bind an earlier fragment as well as its own.
    owners.update(q['resolved_item_id'] for q in state['questions']
                  if q['status'] == 'resolved' and _same_field_fragment(events[q['event_id']], event))
    return owners, provisional


def check_fragment_owner(state, *, table_key, item_id, field, source):
    """Check evidence even when a suggestion has no value to apply."""
    event = dict(attempt_id=state['attempt_id'], table_key=table_key, item_id=item_id,
                 field=field, source=source)
    _check_reservation(state, event)
    owners, provisional = _fragment_owners(state, event)
    if (owners | provisional) - {item_id}:
        raise ValueError('Statement belongs to another item')
    if any(q['status'] == 'planned' and q['item_id'] is None
           and _same_field_fragment(state['events'][q['event_id']], event) for q in state['questions']):
        raise ValueError('Unresolved statement owner')


def _address_questions(state, event):
    exact, compatible = [], []
    for q in state['questions']:
        if (q['status'] not in ('planned', 'resolved') or q['item_id'] is not None
                or q['attempt_id'] != state['attempt_id']
                or q['table_key'] != event.get('table_key') or q['field'] != event['field']):
            continue
        origin = state['events'][q['event_id']]
        if _same_field_fragment(origin, event):
            exact.append(q)
        elif _same_value(origin, event):
            compatible.append(q)
    # A corrected extraction still identifies its own question, never a neighbour's.
    return exact or compatible


def _resolves_address(question, origin, event, delivery_index):
    old, source = origin['source'], event['source']
    if origin['attempt_id'] == event['attempt_id']:
        if old['turn_id'] == source['turn_id']:
            if old['revision'] == source['revision']:
                # The exact fragment establishes the link even for a direct scalar fact.
                return _same_fragment(old, source)
            if source['revision'] < old['revision'] or source['time_ms'] < old['time_ms']:
                return False
        elif source['time_ms'] <= old['time_ms']:
            return False
    # Restored questions use the new attempt's delivery barrier, not the old clock.
    return (not question.get('requires_origin') and delivery_index is not None
            and delivery_index >= question['delivery_start'])


def _confirm_address(state, event, delivery_index):
    binding = _reservation(state, event)
    if binding:
        # A revision can change both label and value. Resolve the whole chain
        # of questions for this field, not a neighbour with the same price.
        resolved = False
        for q in state['questions']:
            if (q['status'] != 'planned' or q['item_id'] is not None
                    or q['table_key'] != event['table_key'] or q['field'] != event['field']):
                continue
            origin = state['events'][q['event_id']]
            prior = _reservation(state, origin)
            if (prior and prior['revision'] <= binding['revision']
                    and all(prior[k] == binding[k] for k in ('attempt_id', 'turn_id', 'item_id'))):
                q.update(status='resolved', resolved_item_id=binding['item_id'], resolved_by=event['event_id'])
                resolved = True
        if resolved:
            return
    pending = []
    for question in _address_questions(state, event):
        origin = state['events'][question['event_id']]
        if question['status'] != 'planned' or not _resolves_address(question, origin, event, delivery_index):
            continue
        owners, provisional = _fragment_owners(state, origin)
        if (owners | provisional) <= {event['item_id']}:
            pending.append(question)
    if len(pending) != 1:
        return
    question = pending[0]
    question.update(status='resolved', resolved_item_id=event['item_id'], resolved_by=event['event_id'])


def _observation(state, event):
    source = event['source']
    if event['kind'] == 'confirmed' and _spoken(state, event):
        source = dict(statement=source, answer=event['answer'], attempt_id=event['attempt_id'],
                      **{k: event[k] for k in _LINK})
    return dict(event_id=event['event_id'], value=event['value'], unit=event['unit'],
                confirmation=event['kind'], source=source, reason=event.get('reason'))


def _observe(state, event, queue):
    kind, source = event['kind'], event['source']
    table, item, field = address = event.get('table_key'), event.get('item_id'), event['field']
    key = event.get('question_id')
    question = queue.questions.get(key) if _text(key) else None
    row, path = _row(state, table, item, field, kind, question)
    value, unit = event['value'], event['unit']
    if unit is not None and (type(value) not in (int, float) or not _text(unit)):
        raise ValueError('Invalid unit')
    if kind != 'unknown':
        if type(value) not in (str, int, float, bool) or isinstance(value, str) and not value.strip():
            raise ValueError('Invalid value')
        if 'schema' in state:
            spec, legacy = _policy(state, event)
            if (legacy or needs_spoken(spec) or spec.keys() & {'confirmation', 'question', 'branch_values'}
                    ) and not _valid_scalar(spec, value):
                raise ValueError('Value does not match the published field')
            if kind == 'confirmed' and spec.get('unit') and spec['unit'] != unit:
                raise ValueError('Unit does not match the published field')
        else:
            if field in ('volume', 'amount', 'price') and type(value) not in (int, float):
                raise ValueError('Expected number')
            if field in ('shipment', 'product', 'quality', 'company', 'vat') and not _text(value):
                raise ValueError('Expected text')
    if kind == 'reference':
        if type(source) is not dict or not _text(source.get('tool_call_id')):
            raise ValueError('Missing tool source')
        return
    reason = event.get('reason')
    if kind == 'unknown':
        if value is not None or unit is not None or not _text(reason):
            raise ValueError('Expected null and reason')
    elif kind not in ('confirmed', 'candidate') or reason is not None:
        raise ValueError('Invalid observation')
    linked = any(k in event for k in _LINK)
    if reason not in _BREAKS:
        _speech(source)
        _check_reservation(state, event)
        if kind == 'unknown' and linked and is_assent(source['quote']):
            raise ValueError('Assent is not a failed clarification')
        _check_revision(state, address, event)
    if kind in ('candidate', 'confirmed'):
        owners, provisional = _fragment_owners(state, event)
        if item is not None and (owners | provisional) - {item}:
            raise ValueError('Statement belongs to another item')
        bound = bool(owners)
    if kind == 'candidate':
        current = state.get('candidates', {}).get(state['attempt_id'], {}).get(path)
        if bound or (current and _same_observation(state['events'][current['event_id']], event)):
            return
        # A commit already in flight will occupy the next history entry.
        start = len(queue.history) + int(queue.active is not None and queue.active.status != 'selected')
        if path is None:
            # A new event ID for the same fragment must not restart a retry or reopen a resolution.
            if any(q['status'] == 'planned' and q['item_id'] is None
                   and _same_field_fragment(state['events'][q['event_id']], event)
                   for q in state['questions']):
                return
            matches = _address_questions(state, event)
            peers = [q for q in matches if q['status'] == 'planned']
            for peer in peers:
                peer['requires_origin'] = True
            state['questions'].append(dict(question_id='address:' + event['event_id'], table_key=table,
                item_id=None, field=field, status='planned', kind='clarification',
                requires_origin=bool(matches),
                attempt_id=state['attempt_id'], event_id=event['event_id'], delivery_start=start,
                source=dict(turn_id=source['turn_id'], revision=source['revision'], text=source['quote'])))
        else:
            candidates = state.setdefault('candidates', {}).setdefault(state['attempt_id'], {})
            candidates[path] = dict(start=start, event_id=event['event_id'], initial=current is None)
        return
    if kind == 'confirmed' and not linked and not _spoken(state, event) and bound:
        raise ValueError('Statement already confirmed')
    delivery_index = None
    if linked:
        delivery_index = _record_question(state, queue, event, address, path)
    elif (path is None or reason in _BREAKS or reason == 'unknown_answer'
          or kind == 'confirmed' and _spoken(state, event)):
        raise ValueError('Delivery required')
    if path is None:
        return  # The outcome belongs to the address question, not a row.
    previous = state['facts'].get(path)
    if kind == 'confirmed':
        if item is not None:
            _confirm_address(state, event, delivery_index)
        if _spoken(state, event):
            if (previous and previous['confirmation'] == 'confirmed'
                    and previous['source'].get('attempt_id') == state['attempt_id']):
                old = previous['source']['statement']
                revised = (source['turn_id'] == old['turn_id'] and source['revision'] > old['revision'])
                if not revised and source['time_ms'] <= previous['source']['answer']['time_ms']:
                    raise ValueError('Obsolete correction')
        else:
            _literal(state, event)
    count = _counts(state).get(path)
    failures = count.count if count else 0
    late = kind == 'unknown' and delivery_index is not None and any(
        q['attempt_id'] == state['attempt_id'] and q.get('delivery_index', -1) > delivery_index
        and (q['table_key'], q['item_id'], q['field']) == address for q in state['questions'])
    if late or row.get(field) is not None and preserves_known(kind, reason):
        # An unanswered correction is not a withdrawal of the original offer.
        if previous:
            previous['clarifications'] = failures
        return
    history = []
    if previous:
        history = previous.pop('history', [])
        history.append(previous)
    row[field] = value
    state['facts'][path] = dict(_observation(state, event), clarifications=failures, history=history)


def _session_snapshot(state, questions):
    snapshot = questions.snapshot()
    scope = snapshot.contact[1:] + snapshot.address
    if (state.get('owner_id', snapshot.contact[0]) != snapshot.contact[0]
            or any(state.get(k) != v for k, v in zip(_SCOPE, scope))):
        raise ValueError('Invalid question owner')
    return snapshot


def restore_facts(state, *, questions):
    """Use the returned state before the first fact_result/enqueue on callback."""
    snapshot = _session_snapshot(state, questions)
    result = deepcopy(state)
    _restore_address_questions(result, snapshot.state)
    return result


def apply_fact(state, event, *, questions):
    """Return a new state or reject the entire observation before publishing it."""
    snapshot = _session_snapshot(state, questions)
    if (type(event) is not dict or not _text(event.get('event_id'))
            or not {'kind', 'field', 'value', 'unit', 'source'} <= event.keys()
            or not _natural(event.get('base_version')) or not _natural(state.get('version'))
            or event.get('owner_id', snapshot.contact[0]) != snapshot.contact[0]
            or any(event.get(k) != state[k] for k in _SCOPE)):
        raise ValueError('Invalid event or owner')
    key = event['event_id']
    try:
        payload = json.dumps(event, sort_keys=True, allow_nan=False)
    except TypeError as error:
        raise ValueError('Invalid event data') from error
    if key in state.get('events', {}):
        if json.dumps(state['events'][key], sort_keys=True) != payload:
            raise ValueError('Conflicting event')
        return deepcopy(state)
    if event['base_version'] != state['version']:
        raise ValueError('Stale observation')
    result = deepcopy(state)
    event = deepcopy(event)
    _restore_address_questions(result, snapshot.state)
    if 'schema' in result:
        validate_schema(result['schema'])
    _observe(result, event, snapshot.state)
    result.setdefault('events', {})[key] = event
    # Journal a replay under its own ID without invalidating a versioned readback.
    if (event['kind'] != 'candidate' or result['questions'] != state['questions']
            or result.get('candidates') != state.get('candidates')):
        result['version'] += 1
    return result


def _check_questions(state, queue):
    """Сопоставить результаты с их выдачами, а не с последней репликой на адрес."""
    if queue:
        # Читаем журнал проигрывателя из capture в тех же типах, что и apply_fact.
        queue = State(questions={k: Question(**v) for k, v in queue['questions'].items()},
                      history=tuple(Attempt(**v) for v in queue['history']),
                      attempt_history_start=queue['attempt_history_start'],
                      correction_texts=queue['correction_texts'])
    linked = set()
    deliveries = set()
    for q in state['questions']:
        if q['attempt_id'] != state['attempt_id'] or not q.get('outcome'):
            continue
        index = q['delivery_index']
        if (not queue or not _natural(index)
                or not queue.attempt_history_start <= index < len(queue.history)):
            raise ValueError('Missing question delivery')
        delivery = queue.history[index]
        question = queue.questions[q['question_id']]
        event = state['events'][q['event_id']]
        address = q['table_key'], q['item_id'], q['field']
        status = _BREAKS.get(event.get('reason'), 'processed')
        outcome = ('interrupted' if status != 'processed' else
                   'failed' if event['kind'] == 'unknown' else 'answered')
        answer = None if outcome == 'interrupted' else event['source']
        if outcome == 'answered' and _spoken(state, event):
            answer = event['answer']
        if (delivery.is_recap or not _natural(q['generation']) or index in linked
                or q['answer'] != answer or event['event_id'] != q['event_id']
                or not all(q[k] == getattr(delivery, k) == event[k] for k in _LINK)
                or q['text'] != delivery.text or delivery.status != status
                or q['status'] != status or q['outcome'] != outcome or q['kind'] != question.kind
                or address != question.address
                or address != (event.get('table_key'), event.get('item_id'), event['field'])
                or any(event[k] != state[k] for k in _SCOPE)):
            raise ValueError('Inconsistent question evidence')
        if outcome == 'answered':
            if delivery.card_version is not None and delivery.card_version != event['base_version']:
                raise ValueError('Card changed after commit')
            if _spoken(state, event):
                _verify_readback(event, question, index, queue, state)
        linked.add(index)
        deliveries.add(q['event_id'])
    return deliveries


def observed_changes(state, queue, schema, base_version):
    """Только принятые apply_fact версии полей этой попытки, без значений черновика."""
    validate_schema(schema)
    if 'schema' in state and state['schema'] != schema:
        raise ValueError('Different publication pinned to captured facts')
    state = dict(state, schema=schema)
    deliveries = _check_questions(state, queue)
    fields = {(None, f['key']): f for f in schema['fields'] if f['type'] != 'array<object>'}
    fields.update({(t['key'], f['key']): f for t in schema['fields'] for f in t.get('fields', ())})
    for path, current in state['facts'].items():
        changes = []
        version = base_version
        for record in (*current.get('history', ()), current):
            event = state.get('events', {}).get(record.get('event_id'))
            if not event or event['attempt_id'] != state['attempt_id']:
                continue  # Унаследованная история не является новой правкой.
            table, item, field = event.get('table_key'), event.get('item_id'), event['field']
            kind = event['kind']
            _, address = _row(state, table, item, field, kind, None)
            if (address != path or kind not in ('confirmed', 'unknown')
                    or any(event[k] != state[k] for k in _SCOPE)
                    or not _natural(event['base_version']) or not version <= event['base_version'] < state['version']
                    or any(k in event for k in _LINK) and event['event_id'] not in deliveries):
                raise ValueError('Invalid fact origin')
            version = event['base_version'] + 1
            if event.get('reason') not in _BREAKS:
                _speech(event['source'])
            if kind == 'confirmed':
                spec = fields[table, field]
                if not _valid_scalar(spec, event['value']):
                    raise ValueError('Value does not match the published field')
                if spec.get('unit') and spec['unit'] != event['unit']:
                    raise ValueError('Unit does not match the published field')
                if _spoken(state, event) and event['event_id'] not in deliveries:
                    raise ValueError('Missing readback')
                if not _spoken(state, event):
                    _literal(state, event)
            elif event['value'] is not None or not _text(event.get('reason')):
                raise ValueError('Expected null and reason')
            fact = _observation(state, event)
            if json.dumps(fact, sort_keys=True) != json.dumps({k: record[k] for k in fact}, sort_keys=True):
                raise ValueError('Fact and observation disagree')
            changes.append(dict(fact, clarifications=record['clarifications']))
        if changes:
            yield (table, item, field), path, changes


def _interrupted(queue, attempt_id, questions):
    # При закрытии голоса запись о прерывании может быть только у проигрывателя:
    # нового хода для apply_fact уже не будет. Не дублируем обработанные выдачи.
    seen = {q.get('delivery_index') for q in questions if q['attempt_id'] == attempt_id}
    for index in range(queue['attempt_history_start'], len(queue['history'])):
        delivery = queue['history'][index]
        if index in seen or delivery['is_recap'] or delivery['status'] not in _BREAKS.values():
            continue
        q = queue['questions'][delivery['question_id']]
        yield dict(delivery, table_key=q['table_id'], item_id=q['item_id'], field=q['field'],
                   kind=q['kind'], attempt_id=attempt_id, outcome='interrupted', answer=None,
                   delivery_index=index)


def project_facts(state, schema, *, queue=None):
    """Типы, полнота и вопросы без выбора этапа или следующего действия."""
    checked = validate_card(schema, state['card'])
    counts = _counts(state)
    facts = deepcopy(state['facts'])
    for path, fact in facts.items():
        fact['clarifications'] = counts[path].count if path in counts else 0
    questions = deepcopy(state['questions'])
    if queue:
        gaps = set(checked['missing'] + checked['ask'])
        for q in _interrupted(queue, state['attempt_id'], questions):
            questions.append(q)
            table, item, field = q['table_key'], q['item_id'], q['field']
            if table is not None and item is None:
                continue
            path = f'{table}/{item}/{field}' if table is not None else field
            if path in gaps and path not in facts:
                reason = 'playback_aborted' if q['status'] == 'aborted' else 'delivery_unknown'
                facts[path] = dict(value=None, unit=None, confirmation='unknown', reason=reason,
                                   source={k: q[k] for k in _LINK}, clarifications=0, history=[])
    # The contact still needs clarification, but the old playback cannot authorize it.
    for q in _pending_from_previous_attempt(state, questions):
        q['attempt_id'] = state['attempt_id']
        q.pop('delivery_start', None)
    tables = {f['key'] for f in schema['fields'] if f['type'] == 'array<object>'}
    for path in checked['ask']:
        if path in tables or path in counts and counts[path].threshold_reached:
            continue
        table, _, tail = path.partition('/')
        item, _, field = tail.rpartition('/')
        address = dict(table_key=table if tail else None, item_id=item if tail else None,
                       field=field or path, attempt_id=state['attempt_id'])
        deliveries = sum(all(q.get(k) == v for k, v in address.items()) for q in questions)
        questions.append(dict(question_id=f"ask:{state['attempt_id']}:{path}:{deliveries}",
            **address, kind='clarification' if deliveries else 'base', status='planned'))
    return dict(card=checked['card'], facts=facts, questions=questions,
                complete=checked['complete'], missing=checked['missing']), counts


def fact_result(state, *, schema, funnel, context):
    result, counts = project_facts(state, schema)
    ctx = dict(context)
    if any(c.threshold_reached for c in counts.values()):
        ctx['mandatory_review'] = True
    if (any(q['status'] == 'planned' and q['attempt_id'] == state['attempt_id'] for q in result['questions'])
            or any(f['confirmation'] == 'unknown' for f in state['facts'].values())):
        ctx['open_question'] = True
    decision = preview(schema, funnel, result['card'], ctx)
    return dict(decision, **result)
