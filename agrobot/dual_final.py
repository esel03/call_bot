"""Independent verification of frozen call evidence. No dial or publication rights."""
from contextlib import nullcontext
from copy import deepcopy
import json
from datetime import datetime, timezone
from pathlib import Path

from .dual import DualError, digest, encode
from .dual_quotes import (normalized, quoted_values, split_quantity, source, terms, words,
                          _COMMAND, _CORRECTION, _YES, _UNCERTAIN)
from .field_values import needs_spoken
from .schema import validate_card, _valid_scalar
from .storage import begin_write


def _specs(schema):
    for top in schema['fields']:
        table = top['type'] == 'array<object>'
        for f in top['fields'] if table else (top,):
            if f.get('ask_in_call'):
                yield (top['key']+'.' if table else '') + f['key'], f


def _rows(card, path):
    return card.get(path.partition('.')[0], []) if '.' in path else [card]


def _row(card, path, item):
    return next((r for r in _rows(card, path) if r.get('item_id') == item), None)


def _get(card, path, item):
    return (_row(card, path, item) or {}).get(path.rsplit('.', 1)[-1])


def _same(a, b):
    return type(a) is type(b) and a == b


def _index(snapshot):
    turns = {}
    for turn in snapshot['turns']:
        if (turn['role'] != 'subscriber' or type(turn['number']) is not int or turn['number'] <= 0
                or type(turn['revision']) is not int or turn['revision'] < 0
                or turn['turn_id'] in turns or not isinstance(turn['text'], str)):
            raise ValueError('invalid transcript')
        turns[turn['turn_id']] = turn
    if [t['number'] for t in turns.values()] != list(range(1, len(turns)+1)):
        raise ValueError('incomplete transcript')
    return turns


def _quote(turns, proof):
    t = turns[proof['turn_id']]
    expected = source(t, proof['start'], proof['end'])
    if any(not _same(v, proof.get(k)) for k, v in expected.items()) or _COMMAND.search(t['text']):
        raise ValueError('unproven quote')
    return t


def _exact_group(change, snapshot, turns, yes, events):
    """The actual receipt binds ONE question generation and the entire allowed set."""
    fields = events[0]['fields']
    if (type(fields) is not list or not fields or not yes.get('question_id') or not yes.get('response_id')
            or any(not _same(d.get('turn_number'), events[0]['turn_number']) for d in events)):
        return False
    v2 = snapshot.get('evidence_version', 1) == 2
    if v2 or 'generation' in yes or any('generation' in d for d in events):
        generation = yes.get('generation')
        if (type(generation) is not int or generation < 0
                or any(not _same(d.get('generation'), generation) for d in events)
                or encode(yes.get('fields')) != encode(fields)):
            return False
    positions = set()
    for f in fields:
        if (type(f) is not dict or set(f) != {'field','item_id','unit','version','value'}
                or type(f['version']) is not int or f['version'] < 0
                or f['field'] in positions or not _same(f['item_id'],change['item_id'])):
            return False
        positions.add(f['field'])
        matches = [c for c in snapshot['changes'] if all(_same(c.get(k),v) for k,v in f.items())]
        if len(matches) != 1:
            return False
        other = matches[0]
        if _quote(turns,other['source'])['number'] > events[0]['turn_number']:
            return False
        if v2 and other['status'] != 'superseded' and encode(other.get('confirmation')) != encode(yes):
            return False
    if v2 and len(positions) > 1 and not any(
            positions <= set(group) for group in snapshot.get('confirmation_groups', [])):
        return False
    return True


def _confirmed(change, snapshot, turns):
    yes = change.get('confirmation')
    if not yes or change['status'] != 'confirmed':
        return False
    answer = _quote(turns, yes)
    if words(answer['text']) not in _YES or answer['number'] <= change['source']['number']:
        return False
    events = [d for d in snapshot['deliveries'] if (d['question_id'], d['response_id']) ==
              (yes['question_id'], yes['response_id'])]
    if [d['kind'] for d in events] != ['playback_started', 'playback_done']:
        return False
    last = events[-1]
    if (last['turn_number'] != answer['number'] - 1 or last['turn_number'] < change['source']['number']
            or not last['text'] or events[0]['text'] != last['text'] or events[0]['fields'] != last['fields']):
        return False
    if not _exact_group(change, snapshot, turns, yes, events):
        return False
    return any(all(_same(f.get(k), change[k]) for k in ('field', 'item_id', 'value', 'unit', 'version'))
               for f in last['fields'])


def verify(snapshot):
    """Keep proposals and their errors separate. Never trust a model-supplied status."""
    turns, specs = _index(snapshot), dict(_specs(snapshot['schema']))
    validate_card(snapshot['schema'], snapshot['initial_card'])
    validate_card(snapshot['schema'], snapshot['card'])
    rows, prior, history = [], {}, {}
    if type(snapshot.get('evidence_version', 1)) is not int or snapshot.get('evidence_version',1) not in (1,2):
        raise ValueError('unknown evidence version')
    for original in snapshot['changes']:
        c = deepcopy(original)
        path, item = c['field'], c['item_id']
        addr = (path, item)
        c['decision'] = 'unproven'
        rows.append(c)
        try:
            spec = specs[path]
            if ((path.rpartition('.')[0] or None) != c['table_id']
                    or _row(snapshot['card'], path, item) is None or spec.get('unit') != c.get('unit')
                    or not _valid_scalar(spec, c['value'])):
                continue
            t = _quote(turns, c['source'])
            if _UNCERTAIN.search(t['text']) or split_quantity(spec,t['text']):
                continue
            previous = prior.get(addr, c.get('previous'))
            correction = bool(_CORRECTION.search(t['text']))
            if snapshot.get('evidence_version') == 2:
                target = c.get('replaces_version')
                evidence = c.get('unit_source')
                if target is not None:
                    old = history.get(addr)
                    if (not old or not _same(old['version'],target) or target >= c['version']
                            or old['status'] != 'superseded' or old['source']['number'] > t['number']
                            or old['source']['number'] == t['number'] and old['source']['end'] > c['source']['start']):
                        continue
                    correction = True
                # A bare number inherits a unit only from the same verified row, never from a template.
                if evidence or (spec.get('unit') and normalized(spec,c['source']['quote']) is None):
                    if target is None or not evidence:
                        continue
                    reference = old.get('unit_source') or old['source']
                    if encode(reference) != encode(evidence):
                        continue
                    _quote(turns, evidence)
                    if normalized(spec,evidence['quote']) is None:
                        continue
            value = normalized(spec, c['source']['quote'], prior=previous, correction=correction)
            if not _same(value, c['value']):
                continue
            prior[addr] = value
            history[addr] = c
            if c['status'] == 'superseded':
                c['decision'] = 'superseded'
            elif needs_spoken(spec) and not _confirmed(c, snapshot, turns):
                c['decision'] = 'unconfirmed'
            elif c['status'] in ('accepted', 'confirmed'):
                c['decision'] = 'verified'
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    for i, c in enumerate(rows):
        if c['decision'] == 'verified' and any(
                (n['field'], n['item_id']) == (c['field'], c['item_id']) for n in rows[i+1:]):
            c['decision'] = 'superseded'
    return rows


_INSTRUCTION = (
    'Сверь поля с репликами абонента. result содержит только decisions — массив объектов '
    '{"field":путь из fields,"item_alias":псевдоним или null,"verdict":"agree"|"missing"|"conflict"|"found",'
    '"turn_alias":псевдоним или null,"quote":дословная цитата либо пустая строка,"value":значение либо null,'
    '"unit":единица из fields или null}. Для каждой пары field и item_alias дай ровно одно решение. '
    'Не изменяй подтверждения. Без явного ответа о пропуске ставь missing. Для найденного пропуска '
    'используй found с одной точной цитатой, включая единицу измерения. Не путай позиции.')


def _project(snapshot, opts, salt):
    def alias(prefix, value):
        return prefix + digest([salt, prefix, value])[:10] if value is not None else None
    permitted = set(opts['fields'])
    turns, fields, open_, confirmations = [], [], [], []
    ids, fragments = {}, {}
    # A single sentence can mix fields and verbalize a hidden value in words.
    # No safe span map exists for that case. Never forward the unfiltered quote.
    complete_access = all(path in permitted for path, _ in _specs(snapshot['schema']))
    samples = snapshot['turns'][-40:] if 'text' in permitted and complete_access else []
    for t in samples:
        if t['role'] != 'subscriber' or _COMMAND.search(t['text']):
            continue
        label = alias('t', t['turn_id'])
        fragments[label] = t
        turns.append(dict(turn_alias=label, text=t['text'], role=t['role'], revision=t['revision']))
    partial = len(turns) != len(snapshot['turns']) or bool(snapshot.get('partial'))
    gaps = {(r['field'], r['item_id']):r['reason'] for r in snapshot['open']}
    for path, spec in _specs(snapshot['schema']):
        if path not in permitted:
            partial = True
            continue
        for row in _rows(snapshot['card'], path):
            item = row.get('item_id')
            label = alias('i', item)
            ids[path, label] = item
            address = dict(field=path, item_alias=label)
            fields.append(dict(address, value=_get(snapshot['card'], path, item), unit=spec.get('unit'),
                               confirmation=needs_spoken(spec)))
            if (path, item) in gaps:
                open_.append(dict(address, reason=gaps[path, item]))
    for c in verify(snapshot):
        if c['decision'] != 'verified' or c['field'] not in permitted or not c.get('confirmation'):
            continue
        label = alias('t', c['confirmation']['turn_id'])
        if label in fragments:
            confirmations.append(dict(field=c['field'], item_alias=alias('i', c['item_id']),
                                      turn_alias=label, value=c['value'], unit=c['unit']))
    payload = dict(fields=fields, turns=turns, open=open_, confirmations=confirmations, partial=partial)
    return payload, ids, fragments


def _addressed(snapshot, turn, path, item):
    previous = turn['number']-1
    events = [d for d in snapshot['deliveries'] if d.get('turn_number') == previous]
    if len(events) < 2:
        return False
    start, done = events[-2:]
    if (start.get('kind') != 'playback_started' or done.get('kind') != 'playback_done'
            or done.get('path') != path or done.get('item_id') != item
            or not all(done.get(k) for k in ('text','question_id','response_id'))
            or snapshot.get('evidence_version') == 2 and type(done.get('generation')) is not int):
        return False
    if not all(_same(start.get(k), done.get(k)) for k in
               ('question_id','response_id','generation','text','path','item_id','fields')):
        return False
    return sum(d.get('response_id') == done['response_id'] for d in snapshot['deliveries']) == 2


def _supported_quote(spec, turn, proof, value):
    """Keep the original context, including a negation just outside the quote."""
    text, quote = turn['text'], proof['quote']
    start = proof['start'] + len(quote) - len(quote.lstrip())
    literal = quote.strip().rstrip('.!')
    if not literal or not any(a == start for a, _, _ in terms(text, [literal])):
        return False
    if spec['type'] == 'enum':
        matches = list(quoted_values(spec, text))
        return (any((a, b) == (start, start + len(literal)) for a, b, _ in matches)
                and all(_same(v, value) for _, _, v in matches))
    return True


def _decisions(result, ids, fragments, snapshot):
    proposed = result['decisions']
    if type(proposed) is not list or len(proposed) > len(ids):
        raise ValueError('unexpected decisions')
    seen, notes = set(), []
    for candidate in proposed:
        if type(candidate) is not dict or set(candidate) != {
                'field','item_alias','verdict','turn_alias','quote','value','unit'}:
            raise ValueError('bad decision')
        path, label = candidate['field'], candidate['item_alias']
        key = path, label
        if key not in ids or key in seen or candidate['verdict'] not in ('agree','conflict','found','missing'):
            raise ValueError('bad address')
        seen.add(key)
        item = ids[key]
        note = dict(field=path, item_id=item, verdict=candidate['verdict'])
        notes.append(note)
        if candidate['verdict'] != 'found':
            continue
        note['verdict'] = 'unproven'
        turn = fragments.get(candidate['turn_alias'])
        quote = candidate['quote']
        if (not turn or type(quote) is not str or not quote or turn['text'].count(quote) != 1
                or _UNCERTAIN.search(turn['text']) or _COMMAND.search(turn['text'])
                or any(c['field'] == path and c['item_id'] == item for c in snapshot['changes'])
                or _get(snapshot['card'], path, item) is not None):
            continue
        spec = dict(_specs(snapshot['schema']))[path]
        if split_quantity(spec,turn['text']):
            note['verdict']='ambiguous'
            continue
        value = normalized(spec, quote)
        if (not _same(candidate['value'], value) or not _valid_scalar(spec, value)
                or candidate.get('unit') != spec.get('unit')):
            continue
        # A bare free-text fragment is not an address. Require an actually delivered
        # question for free text, and an unambiguous item for all automatic recovery.
        addressed = _addressed(snapshot, turn, path, item)
        # A partial transcript cannot exclude a later withdrawal or missing context.
        if snapshot.get('partial') or snapshot.get('source_gap'):
            continue
        if (spec['type'] == 'string' or len(_rows(snapshot['card'], path)) != 1) and not addressed:
            note['verdict'] = 'ambiguous'
            continue
        start = turn['text'].index(quote)
        proof = source(turn, start, start+len(quote))
        if not _supported_quote(spec, turn, proof, value):
            continue
        note.update(value=value, unit=spec.get('unit'), source=proof,
                    verdict='unconfirmed' if needs_spoken(spec) else 'found')
    if seen != set(ids):
        raise ValueError('incomplete coverage')
    return dict(decisions=notes)


def _required(opts):
    # Revoking permission to send does not waive a mandatory review.
    return bool(opts.get('required') and not opts.get('shadow'))


def _review(dual, scope, snapshot, event, salt):
    opts = dual.options('call_review', scope['campaign']) if dual else {}
    outcome = dict(state='local', partial=True, revision=opts.get('revision'), required=_required(opts), decisions=[])
    if not opts.get('enabled'):
        return outcome
    outcome['shadow'] = opts['shadow']
    try:
        payload, ids, turns = _project(snapshot, opts, salt)
        if not ids or not turns:
            raise DualError('nothing_permitted')
        outcome['partial'] = payload['partial']
        outcome['coverage'] = dict(included=len(turns), total=len(snapshot['turns']),
                                   first=min(t['number'] for t in turns.values()),
                                   last=max(t['number'] for t in turns.values()))
        # A complete ASR record can still have a truncated or filtered projection.
        evidence = dict(snapshot, partial=payload['partial'])
        data = dual.request('call_review', scope=scope, event=event, version=digest(snapshot),
                            payload=payload, instruction=_INSTRUCTION,
                            binding=dict(packet=event, snapshot=salt),
                            validate=lambda result: _decisions(result, ids, turns, evidence))
        if not dual.current('call_review', scope['campaign'], opts['revision']):
            raise DualError('revoked')
        outcome.update(state='shadow' if opts['shadow'] else 'checked', decisions=data['decisions'])
    except (ValueError, KeyError, TypeError) as exc:
        outcome['state'] = str(exc) if isinstance(exc, DualError) else 'invalid_evidence'
    return outcome


def _summarize(snapshot, review, *, current=None, projection=None, owner=None, attempt=None):
    rows = verify(snapshot)
    card = deepcopy(snapshot['initial_card']) if projection is None else projection['card']
    base = snapshot['initial_card']
    notes = list(snapshot['review'])
    specs = dict(_specs(snapshot['schema']))
    if review['state'] == 'checked':
        turns = _index(snapshot)
        for note in review['decisions']:
            path, item = note['field'], note['item_id']
            if note['verdict'] == 'found':
                # Cached decisions from earlier versions can bypass the validator.
                try:
                    proof = note['source']
                    valid = _supported_quote(specs[path], _quote(turns, proof), proof, note['value'])
                except (KeyError, TypeError, ValueError):
                    valid = False
                if not valid or review['partial'] or snapshot.get('partial') or snapshot.get('source_gap'):
                    notes.append(dict(field=path, item_id=item, reason='unproven'))
                    continue
                rows.append(dict(note, decision='verified', previous=None, table_id=path.rpartition('.')[0] or None,
                                 confirmation=None, status='recovered', version=0))
            elif note['verdict'] in ('unconfirmed', 'conflict', 'ambiguous', 'unproven'):
                notes.append(dict(field=path, item_id=item, reason=note['verdict']))
    labels = {}
    for path, spec in specs.items():
        if '.' in path and spec['type'] == 'string':
            labels.setdefault(path.split('.')[0], path)
    for c in rows:
        path, item = c['field'], c['item_id']
        table, _, key = path.rpartition('.')
        addr = '/'.join((table, item, key)) if table and item else key
        if c['decision'] != 'verified':
            if c['decision'] != 'superseded':
                notes.append(dict(field=path, item_id=item, reason=c['decision']))
            continue
        old = _get(base, path, item)
        value = c['value']
        row = _row(card, path, item)
        if current is not None:
            live = _get(current, path, item)
            before_row = _row(base, path, item)
            now_row = _row(current, path, item)
            changed = not _same(old, live) or (before_row is not None) != (now_row is not None)
            label = labels.get(table)
            if label and not _same(_get(base, label, item), _get(current, label, item)):
                changed = True
            if row is not None and not (_same(row.get(key), old) or _same(row.get(key), value)):
                changed = True
            if changed:
                c.update(decision='conflict', current=live)
                projection['conflicts'].append(dict(path=addr, base=old, current=live, proposed=[c]))
                notes.append(dict(field=path, item_id=item, reason='manual_edit'))
                continue
        if row is None:
            # First verify the local source of the row itself, never reuse another row's values.
            if not table or not item or labels.get(table) != path:
                c['decision'] = 'unbound_item'
                notes.append(dict(field=path, item_id=item, reason='unbound_item'))
                continue
            row = dict(item_id=item)
            card.setdefault(table, []).append(row)
        if projection is not None:
            facts = projection['facts']
            prior = facts.get(addr)
            history = list(prior.get('history', [])) if prior else []
            if prior:
                history.append({k: v for k, v in prior.items() if k != 'history'})
            elif old is not None:
                history.append(dict(value=old, unit=c.get('unit'), source={'card_version':snapshot['card_version']}))
            history.extend(dict(value=r['value'], source=r['source'], unit=r['unit'], reason='superseded')
                           for r in rows if r['field'] == path and r['item_id'] == item
                           and r['decision'] == 'superseded' and r['version'] < c['version'])
            facts[addr] = dict(value=value, unit=c.get('unit'), confirmation='confirmed', attempt_id=attempt,
                               confirmed_at=datetime.now(timezone.utc).isoformat(),
                               source=dict(c['source'], attempt_id=attempt, dual=True), reason=None,
                               clarifications=0, history=history, verification=c.get('confirmation'))
            if c.get('unit_source'):
                facts[addr]['unit_source'] = deepcopy(c['unit_source'])
            if c.get('replaces_version') is not None:
                facts[addr]['replaces_version'] = c['replaces_version']
        row[key] = value
    checked = validate_card(snapshot['schema'], card)
    if projection is not None:
        projection.update(card=checked['card'], missing=checked['missing'], complete=checked['complete'])
        gaps = set(checked['ask'])
        projection['questions'] = [q for q in projection['questions'] if q.get('status') != 'planned'
            or '/'.join(str(q[k]) for k in ('table_key','item_id','field') if q.get(k)) in gaps]
    missing = []
    for path, spec in specs.items():
        for r in _rows(card, path):
            item = r.get('item_id')
            if _get(card, path, item) is None:
                missing.append(dict(field=path, item_id=item, reason='not_answered'))
    hard = review['required'] and (review['state'] != 'checked' or review['partial'])
    manual = hard or bool(notes or checked['missing']) or any(r['decision'] in ('unconfirmed', 'conflict') for r in rows)
    return dict(status='manual_review' if manual else 'complete', card=checked['card'],
                stage=snapshot.get('stage'), stopped=snapshot['stopped'], changes=rows, missing=missing,
                review=notes, verification=review, profile_version=snapshot['profile_version'],
                plan_revision=snapshot['plan_revision'], card_version=snapshot['card_version'],
                late=len(snapshot.get('late', [])), mandatory=hard, automatic_callback=False)


def training_report(dual, scope, snapshot):
    """No AttemptStore or campaign writes. The report belongs to this handset session."""
    if scope['contact'] != 'training':
        raise ValueError('not_training')
    _check_versions(scope, snapshot)
    review = _review(dual, scope, snapshot, scope['attempt'], scope['attempt'])
    return _summarize(snapshot, review)


def _check_versions(scope, snapshot):
    for name, key in [('profile','profile_version'), ('card','card_version'), ('plan','plan_revision')]:
        if not _same(scope[name], snapshot[key]):
            raise ValueError('version_mismatch')


def _same_store(db, dual):
    main = next((r[2] for r in db.execute('PRAGMA database_list') if r[1]=='main'), None)
    if not main or Path(main).resolve()!=dual.path:
        raise PermissionError('foreign_database')


def capture(db, dual, scope, snapshot):
    """A second independent seal. A later turn cannot overwrite the first snapshot."""
    _check_versions(scope, snapshot)
    _index(snapshot)
    if dual:
        _same_store(db, dual)
    if not dual or not dual.owner or scope['contact'] == 'training':
        raise ValueError('not_a_line')
    with nullcontext() if db.in_transaction else db:
        if not db.in_transaction:
            begin_write(db)
        row = db.execute('''SELECT r.owner_id,r.campaign_id,a.contact_id FROM attempts a
                         JOIN attempt_runs r ON r.id=a.run WHERE a.attempt_id=?''', (scope['attempt'],)).fetchone()
        if not row or tuple(row[:2]) != (dual.owner, scope['campaign']) or str(row[2]) != str(scope['contact']):
            raise PermissionError('foreign_call')
        binding = (dual.owner, scope['campaign'], scope['attempt'])
        checksum = digest([scope, snapshot])
        prior = db.execute('SELECT digest FROM dual_snapshots WHERE owner=? AND campaign=? AND attempt=?', binding).fetchone()
        if prior:
            if prior[0] != checksum:
                raise ValueError('snapshot_sealed')
            return
        db.execute('INSERT INTO dual_snapshots VALUES(?,?,?,?,?,?,?)',
                   (*binding, str(scope['contact']), encode(scope), encode(snapshot), checksum))


def _source_gap(snapshot, packet):
    """Compare the consumer, the recognizer at freeze and its independently drained tail."""
    binding = snapshot.get('asr_binding')
    if binding is None:
        # Legacy captures predate the second source index.
        return None
    turns = snapshot['turns']
    if binding.get('session') != packet['session_id']:
        return 'asr_session_mismatch'
    epochs = binding['epochs']
    if len(epochs) != len(turns) or len(turns) != len(binding['finals']):
        return 'asr_sequence_gap'
    for number, (turn, epoch, observed) in enumerate(zip(turns, epochs, binding['finals']), 1):
        if (turn['number'] != number or type(epoch) is not int or epoch < 0
                or type(observed['epoch']) is not int or type(observed['revision']) is not int
                or observed['intact'] is not True or observed['turn_id'] != turn['turn_id']
                or observed['revision'] != turn['revision'] or observed['epoch'] != epoch
                or observed['text_digest'] != digest(turn['text'])):
            return 'asr_source_mismatch'
    if packet['asr'] == 'no_speech' and not turns:
        return None
    final = packet.get('final')
    closed = packet.get('input_closed') or {}
    if packet['asr'] != 'received' or not final or not turns:
        return 'asr_final_missing'
    last = turns[-1]
    if (closed.get('state') != 'speech' or final.get('session_id') != binding['session']
            or any(not _same(closed.get(k), final.get(k)) for k in ('session_id','turn_id','playback_epoch'))
            or not _same(final.get('playback_epoch'), epochs[-1])
            or any(not _same(final.get(k), last[k]) for k in ('turn_id', 'revision', 'text'))):
        return 'asr_tail_mismatch'
    return None


def _snapshot(db, row):
    binding = row['owner_id'], row['campaign_id'], row['attempt_id'], str(row['contact_id'])
    stored = db.execute('''SELECT scope,snapshot,digest FROM dual_snapshots
                           WHERE owner=? AND campaign=? AND attempt=? AND contact=?''', binding).fetchone()
    if not stored:
        return None
    scope, snap, expected = json.loads(stored[0]), json.loads(stored[1]), stored[2]
    _check_versions(scope, snap)
    if (digest([scope, snap]) != expected or (scope['campaign'], scope['attempt'], str(scope['contact'])) != binding[1:]
            or scope['card'] != row['snapshot']['card'].get('card_version', 0)):
        raise ValueError('snapshot_changed')
    gap = _source_gap(snap, row['packet'])
    if gap:
        # No guessing which field a revision changed. Keep the two original
        # records immutable and expose the exact evidence address to the owner.
        final = row['packet'].get('final') or {}
        snap['source_gap'] = dict(reason=gap, turn_id=final.get('turn_id'), revision=final.get('revision'),
                                  packet_id=row['packet']['event_id'])
    return scope, snap, expected


def prepare(db, actor, packet, dual):
    """Called outside the result transaction, after the immutable attempt packet is taken."""
    from .post_call import _accepted, _projection_inputs
    if not dual:
        return None
    _same_store(db, dual)
    if db.in_transaction:
        raise ValueError('network_inside_transaction')
    run, row = _accepted(db, actor, packet)
    if run['owner_id'] != dual.owner:
        raise PermissionError('foreign_review')
    if row['decision_id'] or row['background'] != 'running' or packet['technical_status'] != 'answered':
        return None
    result = _snapshot(db, row)
    opts = dual.options('call_review', row['campaign_id'])
    if not result:
        if _required(opts):
            return dict(missing=True, operation=dual, packet=packet['event_id'])
        return None
    scope, snapshot, checksum = result
    view = _projection_inputs(db, row)['view']
    if scope['profile'] != view['manager_version'] or snapshot['schema'] != view['blocks']['schema']:
        return dict(missing=True, operation=dual, packet=packet['event_id'])
    if snapshot.get('source_gap'):
        # Never pass a known stale source to the reviewer as an approved transcript.
        review = dict(state='source_gap', partial=True, required=True, decisions=[])
    else:
        snapshot['partial'] = packet['asr'] != 'received' or bool(snapshot.get('partial'))
        review = _review(dual, scope, snapshot, packet['event_id'], checksum)
    return dict(packet=packet['event_id'], checksum=checksum, review=review, operation=dual)


def apply(db, row, inputs, projection, prepared):
    """Called under the existing result writer. No network. A fresh card wins per field."""
    from .post_call import _fields
    if prepared['packet'] != row['packet']['event_id'] or prepared['operation'].owner != row['owner_id']:
        raise PermissionError('foreign_packet')
    if prepared.get('missing'):
        return dict(mandatory=True, status='manual_review', review=[dict(reason='missing_snapshot')],
                    changes=[], missing=[], verification=dict(state='no_transcript', partial=True))
    scope, snap, checksum = _snapshot(db, row)
    view = inputs['view']
    if (checksum != prepared['checksum'] or view['manager_version'] != scope['profile']
            or snap['schema'] != view['blocks']['schema']):
        raise ValueError('stale_packet')
    review = deepcopy(prepared['review'])
    if review['state'] in ('checked','shadow') and not prepared['operation'].current(
            'call_review', scope['campaign'], review['revision'], db=db):
        review.update(state='revoked', decisions=[], partial=True)
    if snap.get('source_gap'):
        # Also discard this attempt's preliminary legacy projection. It can
        # refer to the same superseded speech. Preserve the current live card,
        # independent operator edits, the raw packet, and the proposed changes.
        from .post_call import _merge
        unchanged = _merge(**dict(inputs, packet=dict(inputs['packet'], facts_state=None, question_state=None)))
        projection.clear()
        projection.update(unchanged)
        snap['review'].append(snap['source_gap'])
        for change in snap['changes']:
            if change['status'] != 'superseded':
                change['status'] = 'unresolved_source'
    live = _fields(snap['schema'], inputs['stored'])
    return _summarize(snap, review, current=live, projection=projection, attempt=row['attempt_id'])


def save(db, row, result, report):
    report.update(stage=result['axes']['stage'], action=result['axes']['next_action'],
                  reason=result['reason'], automatic_callback=bool(result['plan_ref']))
    db.execute('INSERT INTO dual_outcomes VALUES(?,?,?,?,?,?)',
               (row['owner_id'], row['campaign_id'], row['attempt_id'], result['packet_id'],
                result['decision_id'], encode(report)))
