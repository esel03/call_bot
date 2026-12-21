"""T-CORE-07. Только commit нового вызова выдаёт одноразовое право передачи."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from .commands import forbidden, utc
from .operation_evidence import Evidence, Intent, reconcile
from .operation_input import (SCOPE, active_card, actor_matches, check_payload, check_proposal, encode,
                              origin, require, snapshot, text, tool_for)
from .publication import current_view
from .schema import validate_card
from .storage import LocalStore, begin_write
from .tools import authorize_tool, available_tools


_INVALID = (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError, RecursionError)
_COMMAND = {'command_id', 'scope', 'kind', 'expected_version', 'cause_id', 'occurred_at', 'payload'}
_EVENT = {'event_id', 'kind', 'occurred_at', 'tool_call_id', 'idempotency_key'}
_BINDING = {'source', 'call_id', 'input_fingerprint', 'resource'}


def now():
    return datetime.now(UTC).isoformat()


def _denied(reason, outcome='rejected'):
    return dict(outcome=outcome, reason=reason, version=None, event_id=None, state=None,
                idempotency_key=None, tool_call_id=None, external_id=None, review=False, next=None)


def _duplicate():
    return _denied('changed_duplicate', 'conflict')


@dataclass
class _Operation:
    key: str
    scope: dict
    data: dict
    fingerprint: str
    receipt: dict

    @property
    def parent(self):
        return self.data.get('parent_key')

    def binding(self, tool_id):
        return dict(source=tool_id, call_id=self.scope['call_id'], resource=self.data['resource'],
                    input_fingerprint=self.fingerprint)


def _differences(old, choice):
    previous = dict(old['terms'], resource=old['resource'])
    name = old['address']['field']
    previous.setdefault(name, old['delta']['value'])
    return {k: [v, choice[k]] for k, v in previous.items() if k in choice and encode(v) != encode(choice[k])}


def alternatives(data, rows, tid):
    """Only complete, distinct alternatives from this fresh read can be selected."""
    require(type(rows) is list, 'options')
    choices = {}
    for row in rows:
        require(type(row) is dict and not row.keys() & {'tool_call_id', 'fragment', 'link'}
                and text(row.get('resource')) and data['terms'].keys() <= row.keys()
                and all(type(v) in (str, int, float, bool) and (type(v) is not str or text(v))
                        for v in row.values()), 'option')
        if _differences(data, row):
            choices[encode(row)] = dict(row, tool_call_id=tid)
    return list(choices.values())


class OperationStore(LocalStore):
    def _load(self, actor, key):
        if not text(key):
            return None
        row = self._db.execute('''SELECT i.*,e.receipt FROM operation_intents i
            JOIN operation_events e USING(idempotency_key) WHERE idempotency_key=?
            ORDER BY e.version DESC LIMIT 1''', (key,)).fetchone()
        if row:
            scope = json.loads(row['scope'])
            if actor_matches(actor, scope):
                return _Operation(key, scope, json.loads(row['payload']), row['input_fingerprint'],
                                  json.loads(row['receipt']))

    def get(self, actor, key):
        op = self._load(actor, key)
        return op.receipt if op else forbidden()

    def at_hangup(self, actor, scope):
        """Project only facts committed by the original line end, never today's verdict."""
        source = origin(self._db, actor, scope)
        if not source:
            return forbidden()
        end, = self._db.execute('SELECT ended_at FROM attempts WHERE attempt_id=?', (source['attempt_id'],)).fetchone()
        if end is None:
            return _denied('active_call')
        cutoff = datetime.fromisoformat(end)
        states = {}
        for event in self.events(actor, scope):
            if datetime.fromisoformat(event['applied_at']) <= cutoff:
                state = states.setdefault(event['idempotency_key'], dict(tool_refs=[]))
                # The last receipt gives the outcome, not the proof of the original intent.
                if event['kind'] == 'operation_prepared':
                    state.update({k: event['payload'][k] for k in ('address', 'card_version', 'delta', 'consent')})
                elif event['kind'] in ('operation_sent', 'tool_started'):
                    state['tool_refs'].append(event['payload']['tool_call_id'])
                state.update(event['receipt'])
        for state in states.values():
            if state['state'] == 'sent':
                state.update(state='unknown', review=True)
            state.update(next=None, pending_id=None)
        return list(states.values())

    def conversation(self, actor, scope, view):
        source = origin(self._db, actor, scope)
        require(source and encode(snapshot(self._db, source)) == encode(view), 'foreign_conversation')
        active_card(self._db, source)
        return source

    def proposal_tool(self, scope, data):
        options = self._replacement(scope, data)
        return check_proposal(self._db, scope, data, options=options)

    def events(self, actor, scope):
        if (type(scope) is not dict or set(scope) != set(SCOPE) or not all(map(text, scope.values()))
                or not actor_matches(actor, scope)):
            return forbidden()
        if not self._db.execute('''SELECT 1 FROM attempts a JOIN attempt_runs r ON r.id=a.run
            WHERE a.attempt_id=:attempt_id AND r.run_id=:run_id AND r.owner_id=:owner_id
              AND r.campaign_id=:campaign_id''', scope).fetchone():
            return forbidden()
        rows = self._db.execute('''SELECT e.*,i.scope FROM operation_intents i
            JOIN operation_events e USING(idempotency_key) WHERE i.attempt_id=? ORDER BY sequence''',
            (scope['attempt_id'],))
        result = []
        for row in rows:
            event = dict(row)
            for k in ('scope', 'payload', 'receipt'):
                event[k] = json.loads(event[k])
            if any(event['scope'][k] != scope[k] for k in SCOPE):
                return forbidden()
            result.append(event)
        return result

    def _append(self, op, kind, payload, received, *, occurred=None, event_id=None, **changes):
        version = op.receipt.get('version', 0) + 1
        eid = event_id or uuid4().hex
        receipt = dict(op.receipt, outcome='applied', event_id=eid, version=version,
                       idempotency_key=op.key, **changes)
        self._db.execute('''INSERT INTO operation_events(event_id,idempotency_key,version,kind,occurred_at,
            received_at,applied_at,payload,receipt) VALUES(?,?,?,?,?,?,?,?,?)''',
            (eid, op.key, version, kind, occurred or received, received, now(), encode(payload), encode(receipt)))
        op.receipt = receipt
        return receipt

    def record_read(self, actor, scope, snapshot_id, topic_id, address, card_version, reference):
        """Called by the read executor only after successful projection and source checks."""
        with self._db as db:
            begin_write(db)
            source = origin(db, actor, scope)
            require(source and source['snapshot_id'] == snapshot_id, 'foreign_read')
            card = active_card(db, source)
            require(card.get('card_version', 0) == card_version and text(reference['tool_call_id']), 'stale_read')
            db.execute('INSERT INTO operation_sources VALUES(?,?,?,?,?,?,?)',
                       (reference['tool_call_id'], scope['attempt_id'], snapshot_id, topic_id,
                        encode(address), card_version, encode(reference)))

    def _replacement(self, scope, data):
        if 'parent_key' not in data:
            return ()
        parent = self._load(scope, data['parent_key'])
        require(parent and parent.scope == scope and not parent.parent
                and parent.receipt['next'] == 'choose' and not parent.receipt['external_id']
                and all(encode(data[k]) == encode(parent.data[k])
                        for k in ('address', 'tool_id', 'topic_id', 'card_version'))
                and parent.data['terms'].keys() <= data['terms'].keys(),
                'no_verified_alternatives')
        old = parent.data['consent']['final']
        selection = data['delta']['confirmation']
        require(selection['time_ms'] > old['time_ms'] and selection['turn_id'] != old['turn_id']
                and ('consent' not in data or data['consent']['final']['turn_id'] != old['turn_id']), 'renew_consent')
        if data['address']['field'] not in data['reference']:
            require(encode(data['delta']['value']) == encode(parent.data['delta']['value']), 'unoffered_change')
        return parent.receipt['options']

    def _original_receipt(self, key):
        row, = self._db.execute('SELECT receipt FROM operation_events WHERE idempotency_key=? AND version=1', (key,))
        return json.loads(row[0])

    def _new_intent(self, actor, scope, data, cause):
        options = self._replacement(scope, data)
        check_payload(self._db, scope, data, cause, options=options)
        if options:
            require(not self._db.execute('SELECT 1 FROM operation_intents WHERE parent_key=?',
                                         (data['parent_key'],)).fetchone(), 'already_replaced')
            return
        rows = self._db.execute('SELECT payload,idempotency_key FROM operation_intents WHERE attempt_id=?',
                                (scope['attempt_id'],))
        for row in rows:
            old = json.loads(row['payload'])
            if old['address'] == data['address'] and old['tool_id'] == data['tool_id']:
                state = self.get(actor, row['idempotency_key'])
                require(state['state'] in ('confirmed', 'declined'), 'unresolved')

    def prepare(self, actor, command):
        received = now()
        with self._db as db:
            begin_write(db)
            try:
                request = encode(command)
                cmd = json.loads(request)
                require(cmd == command, 'not_json')
                scope = origin(db, actor, cmd['scope'])
                if not scope:
                    return forbidden()
                command_id = cmd['command_id']
                require(text(command_id), 'command_id')
                prior = db.execute('SELECT * FROM operation_commands WHERE run=? AND command_id=?',
                                   (scope['run'], command_id)).fetchone()
                if prior:
                    if prior['request'] != request:
                        return _duplicate()
                    return self._original_receipt(prior['idempotency_key'])
                require(cmd.keys() == _COMMAND and cmd['kind'] == 'prepare'
                        and type(cmd['expected_version']) is int and cmd['expected_version'] == 0, 'command')
                occurred = utc(cmd['occurred_at'])
                data = cmd['payload']
                turn = data['consent']['final']['turn_id']
                cause = cmd['cause_id']
                require(text(turn) and text(cause), 'citation')
                encoded = encode(data)
                # Another command ID can redeliver the same assent even after hangup.
                prior = db.execute('''SELECT * FROM operation_intents WHERE attempt_id=?
                    AND (response_id=? OR final_turn=?)''', (scope['attempt_id'], cause, turn)).fetchone()
                if prior:
                    if prior['payload'] != encoded or prior['response_id'] != cause:
                        return _duplicate()
                    key = prior['idempotency_key']
                else:
                    self._new_intent(actor, scope, data, cause)
                    key = None
            except _INVALID:
                return _denied('invalid_or_stale_proposal')
            if not key:
                key = uuid4().hex
                fingerprint = sha256(encode(data['inputs']).encode()).hexdigest()
                op = _Operation(key, scope, data, fingerprint, {})
                db.execute('INSERT INTO operation_intents VALUES(?,?,?,?,?,?,?,?)',
                           (key, scope['attempt_id'], encode(scope), encoded, fingerprint,
                            data.get('parent_key'), cmd['cause_id'], turn))
                receipt = self._append(op, 'operation_prepared', dict(data, command_id=command_id,
                                       input_fingerprint=fingerprint), received, occurred=occurred,
                                       state='prepared', review=False, next='send', tool_call_id=None,
                                       external_id=None, duplicates=0, pending_id=None)
            else:
                receipt = self._original_receipt(key)
            db.execute('INSERT INTO operation_commands VALUES(?,?,?,?)', (scope['run'], command_id, request, key))
            return receipt

    def _expiry(self, op, tool):
        seconds = tool.get('verification', {}).get('deduplication_seconds')
        if tool['retry_policy'] != 'same_key' or not seconds:
            return None
        start, = self._db.execute("""SELECT min(sent_at) FROM operation_calls
            WHERE idempotency_key=? AND purpose='write'""", (op.key,)).fetchone()
        try:
            return (datetime.fromisoformat(start) + timedelta(seconds=seconds)).isoformat()
        except OverflowError:
            return None

    def _route(self, op, purpose, live, current):
        scope, data, state = op.scope, op.data, op.receipt
        view = snapshot(self._db, scope)
        write = tool_for(view, data['tool_id'], 'write')
        require(live['campaign_id'] == scope['campaign_id'] and live.get('owner_id', scope['owner_id']) == scope['owner_id']
                and live.get('blocked') is False, 'live_scope')
        require(not state['pending_id'] and not state['external_id'], 'busy_or_done')
        expiry = None
        if purpose == 'write':
            require(state['next'] in ('send', 'retry') and current == data and encode(current) == encode(data),
                    'stale_intent')
            check_payload(self._db, scope, data, data['consent']['proposal']['response_id'],
                          options=self._replacement(scope, data))
            tool, inputs = write, data['inputs']
            if state['next'] == 'retry':
                expiry = self._expiry(op, write)
                require(expiry and now() < expiry, 'expired')
        else:
            require(purpose in ('status', 'options') and state['next'] ==
                    ('reconcile' if purpose == 'status' else 'options'), 'no_read')
            if purpose == 'options':
                card = active_card(self._db, scope)
                require(card.get('card_version', 0) == data['card_version'] and encode(current) == encode(data),
                        'stale_options')
            policy = write['verification']
            tool = tool_for(view, policy[purpose + '_tool_id'], 'read')
            inputs = {k: op.key if k == policy['key_input'] else data['inputs'][k] for k in tool['inputs']}
            validate_card(view['blocks']['schema'], inputs)
        # A cached live view cannot resurrect a removed campaign declaration.
        published = current_view(self._db, scope['owner_id'], scope['campaign_id'])
        require(tool in available_tools(published['profile']['skills'], published['blocks']['actions']['tools']),
                'revoked')
        request = authorize_tool(tool, live['skills'], live['tools'], inputs,
                                 consent=purpose == 'write', idempotency_key=op.key)
        return tool, inputs, request, expiry

    def route(self, actor, key, purpose, *, live, current):
        """Preflight for TLS and secret lookup. No request or send permission."""
        op = self._load(actor, key)
        if op:
            try:
                tool, _, _, _ = self._route(op, purpose, live, current)
                return tool, op.scope, op.data, op.binding(tool['id'])
            except _INVALID:
                return None

    def claim(self, actor, key, *, live, current, purpose='write'):
        received = now()
        with self._db as db:
            begin_write(db)
            op = self._load(actor, key)
            if not op:
                return forbidden()
            try:
                tool, inputs, request, expiry = self._route(op, purpose, live, current)
            except _INVALID:
                return _denied('not_authorized')
            tid, sent = uuid4().hex, now()
            if expiry and sent >= expiry:
                return _denied('expired')
            db.execute('INSERT INTO operation_calls VALUES(?,?,?,?,?,?)',
                       (tid, key, purpose, tool['id'], encode(inputs), sent))
            fields = dict(tool_call_id=tid, purpose=purpose, inputs=inputs, **op.binding(tool['id']))
            changes = dict(pending_id=tid, next='wait')
            if purpose == 'write':
                changes.update(state='sent', tool_call_id=tid)
            kind = 'operation_sent' if purpose == 'write' else 'tool_started'
            receipt = self._append(op, kind, fields, received, occurred=sent, **changes)
            # Never include request in the stored receipt, even on first delivery.
            return dict(receipt, request=request, expires_at=expiry)

    def _decision(self, op, new, ended):
        ids = tuple(r[0] for r in self._db.execute('''SELECT tool_call_id FROM operation_calls
            WHERE idempotency_key=? AND purpose IN ('write','status')''', (op.key,)))
        intent = Intent(**op.binding(op.data['tool_id']), idempotency_key=op.key, tool_call_ids=ids)
        prior = self._db.execute('''SELECT body FROM operation_evidence JOIN operation_calls USING(tool_call_id)
            WHERE idempotency_key=?''', (op.key,))
        rows = [Evidence(**json.loads(r[0])) for r in prior]
        rows.append(new)
        return reconcile(intent, rows, call_ended=ended)

    def _transition(self, op, call, event, ended):
        state, purpose = op.receipt, call['purpose']
        tid = call['tool_call_id']
        pending = state['pending_id'] == tid
        view = snapshot(self._db, op.scope)
        write = tool_for(view, op.data['tool_id'], 'write')
        tool = write if purpose == 'write' else tool_for(view, call['tool_id'], 'read')
        code, proof = event.get('http_status'), None
        if event['kind'] == 'response':
            require(type(code) is int and 100 <= code < 600 and event.keys() <= _EVENT | _BINDING |
                    {'http_status', 'status', 'external_id', 'options'}, 'response')
            require(all(event[k] == v for k, v in op.binding(call['tool_id']).items()), 'foreign_response')
        else:
            require(event.keys() == _EVENT and event['kind'] in ('timeout', 'transport') and pending, 'stale')
            if event['kind'] == 'timeout':
                require(datetime.now(UTC) >= datetime.fromisoformat(call['sent_at']) + timedelta(seconds=3), 'early')
        ok = code is not None and 200 <= code < 300 and code not in (204, 205, 206)
        successful = ok and event.get('status') == tool['success_status']
        if purpose == 'options':
            require(pending, 'stale_options')
            choices = alternatives(op.data, event.get('options', []), tid) if successful and not ended else []
            return 'operation_options', dict(options=choices, pending_id=None, review=not choices,
                                            next='choose' if choices else 'review'), None
        if code is not None:
            result = event.get('external_id')
            if (not text(result) or not result.isprintable() or result in (op.key, op.scope['call_id'], event['event_id'])
                    or self._db.execute('SELECT 1 FROM operation_calls WHERE tool_call_id=?', (result,)).fetchone()
                    or self._db.execute('SELECT 1 FROM operation_events WHERE event_id=?', (result,)).fetchone()):
                result = None
            proof = Evidence(**op.binding(write['id']), idempotency_key=op.key, tool_call_id=tid,
                             status='completed' if successful else 'unknown', external_id=result, http_status=code)
            if successful and result:
                decision = self._decision(op, proof, ended)
                require(not decision.rejected and decision.state != 'unknown', 'foreign_evidence')
                conflict = decision.state == 'conflict'
                kind = 'operation_result_conflict' if conflict else 'operation_confirmed'
                if state['external_id'] and not conflict:
                    kind = 'operation_duplicate'
                # A provider contradicting its exclusion after a replacement was sent
                # requires review. Do not edit the other operation's history.
                linked = self._db.execute('''SELECT 1 FROM operation_intents JOIN operation_calls USING(idempotency_key)
                    WHERE parent_key=? AND purpose='write' ''', (op.key,)).fetchone()
                if op.parent:
                    linked = self._load(op.scope, op.parent).receipt['next'] != 'choose'
                review = conflict or bool(linked) or ended and state['review']
                return kind, dict(state=decision.state, external_id=decision.external_id,
                                  duplicates=decision.duplicates, next='review' if review else None,
                                  pending_id=None, options=None, review=review), proof
        if (not pending and purpose == 'write' and code == 409 and state['state'] == 'unknown'
                and state['tool_call_id'] == tid):
            # A late 409 invalidates retry permission. Keep an already running status read.
            return 'operation_conflict', dict(state='conflict', review=True,
                                              next='wait' if state['pending_id'] else 'reconcile'), proof
        require(pending, 'stale_response')
        if purpose == 'write':
            conflict = code == 409
            kind = 'operation_conflict' if conflict else 'operation_unknown'
            return kind, dict(state='conflict' if conflict else 'unknown', next='reconcile',
                              pending_id=None, review=True), proof
        policy = write['verification']
        excluded = ok and event.get('status') == policy['excluded_status'] and event.get('external_id') is None
        action = 'review'
        if excluded and not ended:
            if state['state'] == 'conflict':
                if not op.parent and write['conflict_policy'] == 'reconfirm' and 'options_tool_id' in policy:
                    action = 'options'
            else:
                expiry = self._expiry(op, write)
                if expiry and now() < expiry:
                    action = 'retry'
        return 'operation_reconciled', dict(next=action, pending_id=None, review=action != 'options'), proof

    def apply(self, actor, key, event):
        """Ingest a transport observation. No event, including a replay, sends a request."""
        received = now()
        with self._db as db:
            begin_write(db)
            op = self._load(actor, key)
            if not op:
                return forbidden()
            try:
                encoded = encode(event)
                parsed = json.loads(encoded)
                require(parsed == event, 'not_json')
                event = parsed
                eid = event['event_id']
                require(text(eid), 'event_id')
                prior = db.execute('SELECT * FROM operation_events WHERE event_id=?', (eid,)).fetchone()
                if prior:
                    if prior['idempotency_key'] == key and prior['payload'] == encoded:
                        return json.loads(prior['receipt'])
                    return _duplicate()
                require(event['idempotency_key'] == key and text(event['tool_call_id'])
                        and eid not in (key, event['tool_call_id']), 'binding')
                occurred = utc(event['occurred_at'])
                call = db.execute('SELECT * FROM operation_calls WHERE idempotency_key=? AND tool_call_id=?',
                                  (key, event['tool_call_id'])).fetchone()
                require(call, 'foreign_call')
                end, = db.execute('SELECT ended_at FROM attempts WHERE attempt_id=?', (op.scope['attempt_id'],)).fetchone()
                kind, changes, proof = self._transition(op, call, event, end is not None)
            except _INVALID:
                return _denied('unbound_or_stale_event')
            if end is not None:
                kind = 'operation_reconciled'
                changes['review'] = op.receipt['review'] or op.receipt['state'] != 'confirmed' or changes['review']
            receipt = self._append(op, kind, event, received, occurred=occurred, event_id=eid, **changes)
            if proof:
                db.execute('INSERT INTO operation_evidence VALUES(?,?,?)', (eid, proof.tool_call_id, encode(asdict(proof))))
            return receipt

    def recover(self, actor, key):
        """Close an expired in-flight ticket, including after process restart."""
        op = self._load(actor, key)
        if not op:
            return forbidden()
        tid = op.receipt['pending_id']
        if tid:
            self.apply(actor, key, dict(kind='timeout', tool_call_id=tid, idempotency_key=key,
                                       event_id=uuid4().hex, occurred_at=now()))
        return self.get(actor, key)

    def unavailable(self, actor, key, purpose):
        """No permitted status/options route: keep the evidence and require review."""
        with self._db as db:
            begin_write(db)
            op = self._load(actor, key)
            if not op:
                return forbidden()
            if purpose not in ('status', 'options') or op.receipt['next'] != (
                    'reconcile' if purpose == 'status' else 'options'):
                return _denied('stale_read')
            return self._append(op, 'operation_reconciled', dict(reason='unavailable', purpose=purpose),
                                now(), review=True, next='review')

    def decline(self, actor, key):
        with self._db as db:
            begin_write(db)
            op = self._load(actor, key)
            if not op:
                return forbidden()
            if (op.receipt['next'] != 'choose' or db.execute(
                    'SELECT 1 FROM operation_intents WHERE parent_key=?', (key,)).fetchone()):
                return _denied('no_choice')
            return self._append(op, 'operation_declined', {}, now(), state='declined', next=None, options=[])

    def audible(self, actor, key, expected):
        op = self._load(actor, key)
        if not op:
            return False
        try:
            card = active_card(self._db, op.scope)
            if card.get('card_version', 0) != op.data['card_version']:
                return False
            if op.parent:
                self._replacement(op.scope, op.data)
            return all(op.receipt[k] == expected[k] for k in ('state', 'external_id', 'next', 'pending_id', 'review'))
        except _INVALID:
            return False

    def context(self, actor, key):
        op = self._load(actor, key)
        if op:
            return op.scope, op.data
