"""Привязка операции к допуску, карточке, источнику и двум разным финалам."""

import json
from decimal import Decimal, InvalidOperation

from .commands import _contact, blocked
from .knowledge import fragment
from .read_references import _price_row
from .schema import validate_card
from .tools import available_tools, preview_tool


SCOPE = ('owner_id', 'campaign_id', 'run_id', 'attempt_id')
PAYLOAD = {'topic_id', 'tool_id', 'address', 'resource', 'card_version', 'inputs',
           'terms', 'delta', 'reference', 'consent'}


def encode(value):
    result = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))
    result.encode('utf-8')  # Reject lone surrogates before binding the journal row.
    return result


def text(value):
    return type(value) is str and bool(value.strip())


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def actor_matches(actor, scope):
    return (isinstance(actor, dict) and isinstance(scope, dict)
            and all(text(actor.get(k)) and actor[k] == scope.get(k) for k in ('owner_id', 'campaign_id'))
            and all(k not in actor or actor[k] == scope[k] for k in ('run_id', 'attempt_id')))


def origin(db, actor, scope):
    """Use the dispatch that actually owns the answered line, not today's publication."""
    if (type(scope) is not dict or set(scope) != set(SCOPE) or not all(map(text, scope.values()))
            or not actor_matches(actor, scope)):
        return None
    rows = db.execute('''SELECT a.run,a.job_id,a.contact_id,c.call_id,a.line_id,
            b.reservation_id,b.admission_version AS reservation_version,b.claim_version,
            json_extract(b.snapshot,'$.plan_version') AS plan_version,s.snapshot_id,
            json_extract(s.body,'$.manager_id') AS manager_id,
            json_extract(s.body,'$.manager_version') AS manager_version,
            json_extract(s.body,'$.config_version') AS config_version
        FROM attempt_runs r JOIN attempts a ON a.run=r.id
        JOIN attempt_calls c USING(run,attempt_id,contact_id)
        JOIN attempt_events e ON e.run=a.run AND e.attempt_id=a.attempt_id AND e.line_id=a.line_id
          AND e.kind='dispatch' AND e.outcome='applied' AND json_extract(e.request,'$.payload.job_id')=a.job_id
        JOIN reservations b ON b.run=a.run AND b.job_id=a.job_id
          AND b.reservation_id=json_extract(e.request,'$.payload.reservation_id')
          AND b.admission_version=json_extract(e.request,'$.payload.admission_version')
          AND b.claim_version=json_extract(e.request,'$.payload.claim_version')
          AND json_extract(b.snapshot,'$.contact_id')=a.contact_id
          AND json_extract(b.snapshot,'$.plan_version')=json_extract(e.request,'$.payload.plan_version')
        JOIN config_snapshots s ON s.owner_id=r.owner_id AND s.snapshot_id=json_extract(b.snapshot,'$.snapshot_id')
          AND s.snapshot_id=json_extract(e.request,'$.payload.snapshot_id')
          AND json_extract(s.body,'$.manager_id')=json_extract(b.snapshot,'$.manager_id')
          AND json_extract(s.body,'$.campaign_id')=r.campaign_id
        WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id AND r.run_id=:run_id
          AND a.attempt_id=:attempt_id''', scope).fetchall()
    if len(rows) == 1:
        return dict(scope, **dict(rows[0]))


def active_card(db, scope):
    row = db.execute('''SELECT card FROM attempts a JOIN attempt_jobs j USING(run,job_id,contact_id,attempt_id)
        JOIN attempt_cards USING(run,contact_id) JOIN attempt_calls USING(run,attempt_id,contact_id)
        JOIN reservations b USING(run,job_id,reservation_id)
        WHERE a.attempt_id=:attempt_id AND a.run=:run AND a.line_id=:line_id AND call_id=:call_id
          AND a.ended_at IS NULL AND a.status='answered' AND j.state='connected'
          AND j.plan_version=:plan_version AND j.reservation_id=:reservation_id
          AND b.admission_version=:reservation_version AND b.released_at IS NULL''', scope).fetchone()
    require(row, 'inactive_call')
    person = _contact(db, scope, scope['contact_id'])
    require(person and not blocked(person) and person['holder'] == scope['contact_id']
            and person['claim_version'] == scope['claim_version'], 'inactive_claim')
    card = json.loads(row[0])
    require(card.get('activity') == 'active' and not card.get('stop_requested'), 'inactive_card')
    version = card.get('card_version', 0)
    require(type(version) is int and version >= 0, 'card_version')
    return card


def snapshot(db, scope):
    row = db.execute('SELECT body FROM config_snapshots WHERE snapshot_id=:snapshot_id AND owner_id=:owner_id',
                     scope).fetchone()
    require(row, 'snapshot')
    view = json.loads(row[0])
    require(all(view[k] == scope[k] for k in ('manager_id', 'manager_version', 'campaign_id', 'config_version',
                                              'snapshot_id')), 'snapshot')
    return view


def tool_for(view, name, mode):
    tools = available_tools(view['profile']['skills'], view['blocks']['actions']['tools'])
    match, = (t for t in tools if t['id'] == name and t['mode'] == mode)
    return match


def _citation(quote):
    require(type(quote) is dict and text(quote.get('turn_id')) and text(quote.get('quote')) and
            all(type(quote.get(k)) is int and quote[k] >= 0 for k in ('revision', 'time_ms')), 'citation')


def check_consent(data, cause):
    consent = data['consent']
    require(type(consent) is dict and consent.keys() == {'proposal', 'final'}, 'consent')
    offer, final = consent['proposal'], consent['final']
    fact = data['delta']['confirmation']
    _citation(fact)
    _citation(final)
    if 'source_turn' in offer:
        _citation(offer['source_turn'])
        require(offer['source_turn']['time_ms'] <= fact['time_ms'], 'late_source')
    require(type(offer) is dict and offer['delivery'] == 'playback_done' and text(cause)
            and offer['response_id'] == cause and offer['turn_id'] == fact['turn_id']
            and type(offer['revision']) is int and offer['revision'] == fact['revision']
            and final['turn_id'] != fact['turn_id'] and final['time_ms'] > fact['time_ms'], 'consent')
    for key in ('address', 'resource', 'terms', 'delta', 'card_version'):
        require(encode(offer[key]) == encode(data[key]), 'changed_proposal')
    for key in ('topic_id', 'tool_id', 'inputs', 'reference', 'parent_key'):
        if key in offer:
            require(encode(offer[key]) == encode(data[key]), 'changed_proposal')
    for item in (consent, offer, final, fact):
        require(not any(item.get(k) for k in ('revoked', 'expired', 'conflict', 'stale'))
                and item.get('accepted', True) is True, 'withdrawn')


def _check_delta(schema, card, data):
    address, delta = data['address'], data['delta']
    require(type(address) is dict and address.keys() == {'table_key', 'item_id', 'field'}, 'address')
    table, item, name = (address[k] for k in ('table_key', 'item_id', 'field'))
    fields = schema['fields']
    row = card
    if table is not None or item is not None:
        require(text(table) and text(item), 'address')
        group, = (f for f in fields if f['key'] == table and f['type'] == 'array<object>')
        fields = group['fields']
        row, = (r for r in card[table] if r['item_id'] == item)
    field, = (f for f in fields if f['key'] == name and f['type'] != 'array<object>')
    require(encode(row.get(name)) == encode(delta['before']), 'stale_delta')
    value = delta['value']
    require(value is not None and (not isinstance(value, str) or text(value)), 'empty_value')
    validate_card({'fields': [field]}, {name: value})
    if field.get('unit'):
        require(delta.get('unit') == field['unit'], 'unit')
    if 'unit' in delta:
        require(text(delta['unit']) and data['terms'].get('unit', delta['unit']) == delta['unit'], 'unit')
    if name in data['inputs']:
        require(encode(data['inputs'][name]) == encode(value), 'different_value')


def _knowledge(db, view, ref):
    scope = ref['scope']
    require(scope in ('manager', 'campaign') and ref['owner_id'] == view[scope + '_id']
            and text(ref['document_id']) and text(ref['locator'])
            and type(ref['version']) is int and ref['version'] == view['kb_versions'][ref['owner_id']], 'source')
    commercial = ref['commercial']
    require(type(commercial) is bool and (not commercial or
            scope == 'campaign' and ref['document_id'] == view.get('source_id')), 'source')
    row, = db.execute('''SELECT scope,owner_id,version,document_id,locator,fragment,columns_json
        FROM knowledge_fragments LEFT JOIN knowledge_csv_headers USING(scope,owner_id,version,document_id)
        WHERE scope=:scope AND owner_id=:owner_id AND version=:version AND document_id=:document_id
          AND locator=:locator AND commercial=:commercial''', ref)
    original = fragment(row, commercial)
    if commercial:
        original.update(_price_row(original))
        original.pop('csv_fields', None)
    require(encode(original) == encode(ref), 'changed_source')


def _equal(source, value):
    # CSV numbers are text; never coerce booleans or missing values to zero.
    if type(value) in (float, int) and type(source) is str:
        try:
            return Decimal(source.replace(',', '.')) == Decimal(str(value))
        except InvalidOperation:
            return False
    return encode(source) == encode(value)


def check_payload(db, scope, data, cause, *, options=()):
    check_consent(data, cause)
    return check_proposal(db, scope, data, options=options)


def check_proposal(db, scope, data, *, options=()):
    require(type(data) is dict and PAYLOAD - {'consent'} <= data.keys() <= PAYLOAD | {'parent_key'}
            and all(text(data[k]) for k in ('tool_id', 'topic_id', 'resource'))
            and type(data['terms']) is dict and bool(data['terms'])
            and all(text(k) and (text(v) or type(v) in (bool, int, float)) for k, v in data['terms'].items())
            and ('parent_key' not in data or text(data['parent_key'])), 'payload')
    _citation(data['delta']['confirmation'])
    card = active_card(db, scope)
    version = card.get('card_version', 0)
    require(type(data['card_version']) is int and version == data['card_version'], 'card_version')
    view = snapshot(db, scope)
    tool = tool_for(view, data['tool_id'], 'write')
    inputs, ref = data['inputs'], data['reference']
    params = preview_tool(tool, inputs)['params']
    schema = view['blocks']['schema']
    validate_card(schema, inputs)
    require(all(v is not None and (not isinstance(v, str) or text(v)) and v != [] for v in inputs.values()),
            'empty_input')
    _check_delta(schema, card, data)
    require(type(ref) is dict and not any(ref.get(k) for k in ('expired', 'revoked', 'conflict', 'stale')), 'source')
    if 'parent_key' in data:
        require(any(encode(ref) == encode(choice) for choice in options), 'not_offered')
    elif 'fragment' in ref:
        _knowledge(db, view, ref)
    else:
        require(text(ref.get('tool_call_id')), 'read_id')
        receipt = db.execute('''SELECT reference FROM operation_sources WHERE attempt_id=? AND snapshot_id=?
            AND topic_id=? AND address=? AND card_version=? AND tool_call_id=?''',
            (scope['attempt_id'], scope['snapshot_id'], data['topic_id'], encode(data['address']), version,
             ref['tool_call_id'])).fetchone()
        require(receipt and receipt[0] == encode(ref), 'unverified_read')
    resource = data['resource']
    if 'lookup_key' in ref:
        # The trusted read executor bound the ordered menu and selected index in
        # operation_sources. Neither the application nor a model may add terms
        # that were not in the spoken option or substitute another request.
        index = ref.get('selection')
        require(type(index) is int and 0 <= index < len(ref['rows']), 'missing_selection')
        selected = ref['rows'][index]
        require(str(selected['option_id']) == resource
                and encode(selected['values']) == encode(data['terms']), 'changed_selection')
        binding = dict(ref['lookup_key'])
        for key, value in selected['values'].items():
            require(key not in binding or encode(binding[key]) == encode(value), 'conflicting_selection')
            binding[key] = value
        require(all((k in binding and encode(v) == encode(binding[k]))
                    or (k not in binding and encode(v) == encode(selected['option_id']))
                    for k, v in inputs.items()), 'unbound_selection')
    # Prefer an explicit semantic binding on either side of the parameter map.
    # A renamed selector is safe only when it is unambiguous in the request.
    sent = set(tool['params'].values())
    selector = tool['params'].get('resource')
    if 'resource' in inputs:
        require(selector in (None, 'resource'), 'ambiguous_resource')
        selector = 'resource'
    if selector is None:
        selector, = (k for k in sent if str(inputs[k]) == resource)
    require(selector in sent and type(inputs[selector]) in (str, int, float)
            and str(ref['resource']) == resource == str(inputs[selector]), 'resource')
    for fields in (params, inputs, data['terms']):
        for key in fields.keys() & ref.keys():
            require(_equal(ref[key], fields[key]), 'contradictory_' + key)
        for key in fields.keys() & data['terms'].keys():
            require(encode(fields[key]) == encode(data['terms'][key]), 'contradictory_' + key)
    name = data['address']['field']
    value = data['delta']['value']
    if name in params:
        require(encode(params[name]) == encode(value), 'different_parameter')
    if name not in inputs and name not in params:
        require(any(encode(v) == encode(value) for v in inputs.values()), 'unbound_delta')
    if name in data['terms']:
        require(encode(data['terms'][name]) == encode(value), 'different_term')
    if name in ref:
        require(_equal(ref[name], value), 'source_value')
    if 'unit' in ref and 'unit' in data['delta']:
        require(ref['unit'] == data['delta']['unit'], 'source_unit')
    return tool
