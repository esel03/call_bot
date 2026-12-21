"""Перенос локального экспорта v3. Не исполняет команды и не запускает планы."""

import json
from collections import defaultdict
from contextlib import closing

from .commands import MIGRATION_CARDS, _CONTEXT, _id, _validate_context, bind_pending_owner, utc
from .drafts import _validate_profile
from .phones import normalize_phone
from .publication import _validated_view
from .scheduler import pauses
from .storage import begin_write, connect


_IDS = dict(managers='manager_id', campaigns='campaign_id', contacts='contact_id',
            plans='job_id', calls='call_id', history='event_id')
_JSON = {'profile', 'blocks', 'field_mapping', 'body', 'request', 'receipt', 'claim_snapshot'}
_JOURNAL_KEYS = ('sequence', 'event_id', 'owner_id campaign_id command_id')
_EVENT_FIELDS = ('owner_id', 'campaign_id', 'contact_id', 'sequence', 'event_id', 'command_id',
                 'request', 'receipt', 'received_at', 'applied_at', 'claim_snapshot')
_CLAIM_IDS = ('manager_id', 'job_id', 'reservation_id', 'attempt_id')
_RELEASE_FIELDS = {*_CONTEXT, 'source', 'missing', 'owner_id', 'campaign_id', 'contact_id',
                   'claim_version', 'human', 'banned', 'ended_at', 'command_state', 'reconciliation'}


def _dump(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False)


def _number(value, minimum=0):
    return type(value) is int and minimum <= value < 2**63


def _end(value):
    try:
        return utc(value)
    except (ValueError, OverflowError):
        return None


def _phones(row):
    numbers = set()
    for field in ('phone', 'phone_e164'):
        if row.get(field) is not None:
            try:
                numbers.add(normalize_phone(row[field]))
            except ValueError:
                numbers.add(None)
    return numbers or {None}


def _complete_snapshot(body):
    cid, mid = body['campaign_id'], body['manager_id']
    kb = body.get('kb_versions')
    if cid == mid or not isinstance(kb, dict) or not all(_number(kb.get(k), 1) for k in (cid, mid)):
        return False
    try:
        _validate_profile(body.get('profile'))
        view = _validated_view(cid, dict(body, version=body['config_version']),
                               dict(profile=body['profile'], version=body['manager_version']))
    except ValueError:
        return False
    return all(body.get(k, view[k]) == view[k] for k in ('did', 'delivery'))


def _snapshot_versions(owner, body):
    mid = body['manager_id']
    yield ('profile', owner, mid, body['manager_version']), _dump(body['profile'])
    yield ('blocks', owner, body['campaign_id'], body['config_version']), _dump([mid, body['blocks']])


def _collisions(rows, *keys):
    """Проверить все уникальные ключи до вставки первой строки."""
    bad = set()
    for key in keys:
        seen = {}
        for row in rows:
            value = tuple(row.get(k) for k in key.split())
            if value in seen:
                bad.update((id(row), id(seen[value])))
            seen[value] = row
    return bad


def _card(db, cid):
    if not _number(cid, 1):
        return None
    row = db.execute('''SELECT c.*, r.owner_id,r.phone_e164 FROM campaign_contacts c
                        JOIN recipients r USING(recipient_id) WHERE contact_id=?''', (cid,)).fetchone()
    return dict(row) if row else None


def _where(keys):
    return ' OR '.join('(' + ' AND '.join(f'{k}=:{k}' for k in key.split()) + ')' for key in keys)


def _decoded(row):
    return {k: json.loads(v) if k in _JSON and v is not None else v for k, v in dict(row).items()}


def _valid_scope(scope):
    return (isinstance(scope, dict) and _number(scope.get('contact_id'), 1)
            and all(_id(scope.get(k)) for k in ('owner_id', 'campaign_id')))


def _address(scope):
    if not isinstance(scope, dict):
        return {}
    address = {k: scope[k] for k in ('owner_id', 'campaign_id') if _id(scope.get(k))}
    if _number(scope.get('contact_id'), 1):
        address['contact_id'] = scope['contact_id']
    return address


def _event_addresses(event, owner):
    # Уточняем только области удержания, не исходную команду.
    outer = _address(event)
    parts = [event.get(k) for k in ('request', 'receipt', 'claim_snapshot')]
    nested = [_address(p.get('scope')) for p in parts if isinstance(p, dict)]
    # Те же поля valid_claim сверяет и в плоском контексте команды и квитанции.
    request, receipt, _ = parts
    nested.append(_address(receipt))
    if isinstance(request, dict):
        nested.append(_address(request.get('payload')))
    nested = [a for a in nested if a]
    owner = outer.get('owner_id') or owner
    if not owner:
        # При конфликте карточек нельзя приписать внешнюю чужому владельцу.
        candidates = {a['owner_id'] for a in nested if 'owner_id' in a and
                      ('contact_id' not in outer or all(outer[k] == a[k] for k in outer.keys() & a.keys()))}
        if len(candidates) == 1:
            owner, = candidates
    if not owner and 'contact_id' in outer:
        return [dict(outer, owner_id=None)]
    addresses = [outer] + [a for a in nested if a.get('owner_id', owner) == owner]
    result = []
    for address in addresses:
        target = dict(address, owner_id=owner)
        compatible = [a for a in addresses if all(a[k] == address[k] for k in a.keys() & address.keys())]
        for field in ('campaign_id', 'contact_id'):
            values = {a[field] for a in compatible if field in a}
            if len(values) == 1:
                target[field], = values
        if target not in result:
            result.append(target)
    return [a for a in result if not any(a.items() < b.items() for b in result)]


def _journal_ids(field, *parts):
    return {p[field] for p in parts if isinstance(p, dict) and _id(p.get(field))}


def _journal_keys(row, addresses):
    if _number(row.get('sequence'), 1):
        yield ('sequence', row['sequence'])
    for event_id in _journal_ids('event_id', row, row.get('receipt')):
        yield ('event_id', event_id)
    targets = {(a['owner_id'], a['campaign_id']) for a in addresses
               if _id(a.get('owner_id')) and _id(a.get('campaign_id'))}
    for command in _journal_ids('command_id', row, row.get('request'), row.get('receipt')):
        for owner, campaign in targets:
            yield ('command', owner, campaign, command)


def _published_event(db, key):
    kind, *values = key
    columns = 'owner_id campaign_id command_id' if kind == 'command' else kind
    params = dict(zip(columns.split(), values, strict=True))
    return db.execute('SELECT * FROM journal WHERE ' + _where([columns]), params).fetchone()


def _journal_conflicts(db, events, scopes, conflicts, prior, history, journal_scope):
    if not events and not any(linked for _, linked in history):
        return
    incoming = defaultdict(list)
    for event in events:
        for key in _journal_keys(event, scopes[id(event)]):
            incoming[key].append(event)
    for rows in incoming.values():
        if len(rows) > 1:
            conflicts.update(map(id, rows))
    disputed = set()
    commands = defaultdict(list)
    touched = set()
    for record, linked in history:
        source = record['source']
        original = json.loads(source)
        if 'snapshot_id' in original:
            continue
        disputed.add(source)
        addresses = journal_scope(original, record['owner_id'])
        late = linked and (not _id(original.get('owner_id')) or not record['campaign_id'])
        if linked and len(addresses) > 1:
            for target in addresses:
                prior.append(dict(target, entity='history', source=source, phone='', field='contact_id'))
        keys = list(_journal_keys(original, addresses))
        for key in keys:
            if key[0] == 'command':
                commands[key].append(record)
                if late:
                    touched.add(key)
        matches = {id(row) for key in keys for row in incoming.get(key, ())
                   if _dump(row) != source}
        if matches:
            conflicts.update(matches)
            prior.append(record)
    previous = {}
    # Только составной ключ команды зависит от поздней привязки карточки.
    for key in sorted(touched):
        saved = _published_event(db, key)
        records = commands[key]
        if saved or len({r['source'] for r in records}) > 1:
            prior.extend(records)
        if saved:
            previous[saved['sequence']] = _decoded(saved)
    for event in events:
        published = False
        for key in _journal_keys(event, scopes[id(event)]):
            saved = _published_event(db, key)
            if not saved:
                continue
            original = _decoded(saved)
            if _dump(original) != _dump({k: event.get(k) for k in _EVENT_FIELDS}):
                conflicts.add(id(event))
                previous[saved['sequence']] = original
            else:
                published = True
        if not published and _dump(event) in disputed:
            conflicts.add(id(event))
    for original in previous.values():
        prior.append(dict(original, entity='history', source=_dump(original), phone=''))


def _related_conflicts(db, data):
    # Новая карточка может связать два прежних фрагмента даже без новых вызовов.
    campaigns = set()
    scopes = {}
    events = [r for r in data['history'] if 'snapshot_id' not in r]
    if not (data['contacts'] or data['calls'] or data['plans'] or events):
        return set(), [], campaigns, scopes
    owners = defaultdict(set)
    by_card = defaultdict(set)
    links = set()

    def add_card(owner, cid, campaign):
        if _number(cid, 1) and _id(owner):
            owners[cid].add(owner)
            if _id(campaign):
                by_card[owner, cid].add(campaign)
            return True
        return False

    for row in data['contacts']:
        owner, cid = row.get('owner_id'), row.get('contact_id')
        if add_card(owner, cid, row.get('campaign_id')):
            links.add((owner, cid))
    for card in db.execute(f'SELECT owner_id,contact_id,campaign_id FROM ({MIGRATION_CARDS})'):
        add_card(*card)

    def card_scope(row, owner):
        scope = dict(row, owner_id=owner)
        cid = row.get('contact_id')
        if _id(owner) and _number(cid, 1) and not _id(row.get('campaign_id')):
            choices = by_card[owner, cid]
            if len(choices) == 1:
                scope['campaign_id'], = choices
        return scope

    def journal_scope(row, owner):
        addresses = _event_addresses(row, owner)
        if not addresses[0]['owner_id']:
            candidates = {resolve(a) for a in addresses} - {None, ''}
            if len(candidates) == 1:
                addresses = _event_addresses(row, candidates.pop())
        return [card_scope(a, a['owner_id']) for a in addresses]

    def resolve(row):
        owner, cid = row.get('owner_id'), row.get('contact_id')
        if not _id(owner) and _number(cid, 1) and len(owners[cid]) == 1:
            owner, = owners[cid]
        return owner

    def key(entity, row, owner):
        identifier = row.get(_IDS[entity])
        if _id(owner) and _id(identifier):
            return entity, owner, identifier

    incoming, saved = defaultdict(list), defaultdict(list)
    touched = set()
    for entity, rows in (('history', events), ('calls', data['calls']), ('plans', data['plans'])):
        for row in rows:
            owner = row.get('owner_id')
            if not _id(owner):
                previous = db.execute('''SELECT DISTINCT owner_id FROM migration_records
                    WHERE entity=? AND source=? AND owner_id<>'' ''', (entity, _dump(row))).fetchall()
                owner = previous[0][0] if len(previous) == 1 else None
            if entity == 'history':
                scopes[id(row)] = journal_scope(row, owner)
                continue
            owner = owner or resolve(row)
            scopes[id(row)] = [dict(row, owner_id=owner)]
            group = key(entity, row, owner)
            if group:
                incoming[group].append(row)
                touched.add(group)
    history = []
    for record in db.execute("""SELECT * FROM migration_records WHERE entity IN ('calls','plans')
                              OR (entity='history' AND issue<>'')"""):
        entity = record['entity']
        owner = resolve(dict(record))
        linked = (owner, record['contact_id']) in links
        if linked and record['issue']:
            campaigns.add((owner, record['campaign_id']))
        if entity == 'history':
            history.append((dict(record, owner_id=owner), linked))
            continue
        group = key(entity, json.loads(record['source']), owner)
        if group:
            scope = dict(record, owner_id=group[1])
            saved[group].append(scope)
            if linked:
                touched.add(group)

    conflicts, prior = set(), []
    _journal_conflicts(db, events, scopes, conflicts, prior, history, journal_scope)
    for group in sorted(touched):
        rows = incoming[group]
        cards = {r['contact_id'] if _number(r.get('contact_id'), 1) else None for r in rows}
        cards.update(r['contact_id'] or None for r in saved[group])
        if group[0] == 'calls':
            calls = rows + [json.loads(r['source']) for r in saved[group]]
            # Статус может уточняться; известные связи вызова неизменны.
            mismatch = any(len({_dump(c[k]) for c in calls if c.get(k) is not None}) > 1
                           for k in ('campaign_id', 'manager_id', 'run_id', 'job_id',
                                     'reservation_id', 'attempt_id'))
        else:
            mismatch = len(rows) > 1
        if len(cards) > 1 or mismatch:
            conflicts.update(map(id, rows))
            prior.extend(saved[group])
    return conflicts, prior, campaigns, scopes


def _running(db, data, prior, campaigns, scopes):
    managers, phones = set(), set()
    for group, rows in dict(data, prior=prior).items():
        for row in (address for source in rows for address in scopes.get(id(source), [source])):
            scope = row['body'] if 'snapshot_id' in row and isinstance(row.get('body'), dict) else row
            owner = row.get('owner_id') if _id(row.get('owner_id')) else None
            if _id(scope.get('campaign_id')):
                campaigns.add((owner, scope['campaign_id']))
            if (group == 'managers' or 'legacy_profile' in row) and _id(row.get('manager_id')):
                managers.add((owner, row.get('manager_id')))
            if group == 'contacts':
                phones.update((owner, phone) for phone in _phones(row) if phone)
            if group == 'prior' and row['phone']:
                phones.add((owner, row['phone']))
            cid = row.get('contact_id')
            if _number(cid, 1):
                for card in db.execute(f'SELECT * FROM ({MIGRATION_CARDS}) WHERE contact_id=?', (cid,)):
                    if not _id(owner) or owner == card['owner_id']:
                        campaigns.add((card['owner_id'], card['campaign_id']))
                        phones.add((card['owner_id'], card['phone_e164']))
    for owner, campaign, manager in db.execute('SELECT owner_id,campaign_id,manager_id FROM published_campaigns'):
        if (owner, manager) in managers:
            campaigns.add((owner, campaign))
    for owner, campaign, phone in db.execute('''SELECT owner_id,campaign_id,phone_e164 FROM recipients
                                                JOIN campaign_contacts USING(recipient_id)'''):
        if (owner, phone) in phones:
            campaigns.add((owner, campaign))
    for run in db.execute("SELECT * FROM attempt_runs WHERE state='running'"):
        owner = run['owner_id']
        manager = json.loads(run['settings']).get('manager_id')
        if ((owner, run['campaign_id']) in campaigns or (owner, manager) in managers) and not pauses(db, run):
            return True
    return False


class _Transfer:
    def __init__(self, db, data):
        self.db = db
        self.data = data
        self.issues = []
        self.after = []
        self.invalid_cards = set()
        self.stale_cards = set()
        self.invalid_campaigns = set()
        self.recipients = set()
        self.records = set()
        self.versions = defaultdict(set)
        owners = {r.get('owner_id') for group in ('managers', 'campaigns', 'history') for r in data[group]
                  if group != 'history' or 'snapshot_id' in r}
        for owner in owners:
            if not _id(owner):
                continue
            for raw, in db.execute('SELECT body FROM config_snapshots WHERE owner_id=?', (owner,)):
                for key, value in _snapshot_versions(owner, json.loads(raw)):
                    self.versions[key].add(value)

    def record(self, entity, row, field=None, reason='missing_or_conflicting', *, phone='', scope=None):
        scope = scope or row
        owner = scope.get('owner_id') if _id(scope.get('owner_id')) else ''
        campaign = scope.get('campaign_id') if _id(scope.get('campaign_id')) else ''
        cid = scope.get('contact_id') if _number(scope.get('contact_id'), 1) else 0
        manager = scope.get('manager_id') if entity == 'managers' else ''
        source = _dump(row)
        self.records.add((entity, source))
        # У вторичной области события может не быть своей карточки для bind_pending_owner.
        if entity == 'history' and owner and 'snapshot_id' not in row:
            self.db.execute('''UPDATE migration_records SET owner_id=?
                WHERE entity='history' AND source=? AND owner_id='' AND issue<>''
                AND contact_id=? AND campaign_id=?''', (owner, source, cid, campaign))
        # Уточнение связи или причины не создаёт второй разбор того же источника.
        if entity in ('history', 'calls', 'plans') and 'snapshot_id' not in row and self.db.execute('''
                SELECT 1 FROM migration_records WHERE entity=? AND source=? AND issue<>''
                AND owner_id=? AND contact_id=? AND (campaign_id IN ('',?) OR ?='')
                AND (phone IN ('',?) OR ?='') LIMIT 1''',
                (entity, source, owner, cid, campaign, campaign, phone, phone)).fetchone():
            return
        issue = ''
        if field:
            key = row.get(_IDS[entity]) or row.get('snapshot_id') or cid or '?'
            detail = dict(entity=entity, id=key, field=field, reason=reason)
            if detail not in self.issues:
                self.issues.append(detail)
            issue = _dump(detail)
        self.db.execute('''INSERT INTO migration_records VALUES (?,?,?,?,?,?,?,?)
                           ON CONFLICT DO NOTHING''',
                        (entity, source, owner, campaign, cid, phone, manager if _id(manager) else '', issue))

    def keep(self, entity, table, values, *keys):
        # Имена таблиц и столбцов заданы вызывающим кодом, не экспортом.
        sql = f'SELECT * FROM {table} WHERE {_where(keys)}'
        args = {k: _dump(v) if k in _JSON and v is not None else v for k, v in values.items()}
        if table == 'journal':
            # CommandStore сравнивает байты канонического запроса при повторе.
            args['request'] = json.dumps(values['request'], sort_keys=True, allow_nan=False)
        rows = self.db.execute(sql, args).fetchall()
        if not rows:
            fields = ','.join(args)
            params = ','.join(':' + k for k in args)
            self.db.execute(f'INSERT INTO {table} ({fields}) VALUES ({params})', args)
            rows = self.db.execute(sql, args).fetchall()
        actual = None
        for row in rows:
            if table == 'active_plans' and row['contact_id'] != values['contact_id']:
                continue
            actual = _decoded(row)
            if actual.get('owner_id') == values.get('owner_id'):
                self.after.append(dict(entity=entity, **actual))
        return len(rows) == 1 and _dump(actual) == _dump(values)

    def configurations(self):
        campaigns = self.data['campaigns']
        groups = defaultdict(list)
        for m in self.data['managers']:
            groups[m.get('owner_id'), m.get('manager_id')].append(m)
        for c in campaigns:
            key = c.get('owner_id'), c.get('manager_id')
            if 'legacy_profile' in c:
                groups[key].append(dict(owner_id=key[0], manager_id=key[1],
                                        version=c.get('manager_version'), profile=c['legacy_profile']))
        ids = {(c.get('owner_id'), c.get('campaign_id')) for c in campaigns}
        ids.update(map(tuple, self.db.execute('SELECT owner_id,campaign_id FROM published_campaigns')))
        managers = {}
        failed = set()
        for key, candidates in groups.items():
            m = candidates[0]
            valid = (all(map(_id, key)) and key not in ids and _number(m.get('version'), 1)
                     and all(_dump(other) == _dump(m) for other in candidates)
                     and not self.versions['profile', *key, m['version']] - {_dump(m.get('profile'))})
            if valid:
                try:
                    _validate_profile(m.get('profile'))
                except ValueError:
                    valid = False
            if valid and self.keep('managers', 'published_managers',
                                   {k: m[k] for k in ('owner_id', 'manager_id', 'version', 'profile')},
                                   'owner_id manager_id'):
                managers[key] = m
            else:
                failed.add(key)
                for candidate in candidates:
                    self.record('managers', candidate, 'profile')
        conflicts = _collisions(campaigns, 'owner_id campaign_id')
        for c in campaigns:
            owner, cid, mid = c.get('owner_id'), c.get('campaign_id'), c.get('manager_id')
            key = owner, mid
            m = managers.get(key)
            if not m and key not in failed and all(map(_id, key)):
                old = self.db.execute('SELECT * FROM published_managers WHERE owner_id=? AND manager_id=?', key).fetchone()
                if old:
                    m = dict(old, profile=json.loads(old['profile']))
            error = None
            if not m:
                error = 'manager_id'
            elif 'manager_version' in c and (not _number(c['manager_version'], 1)
                                             or c['manager_version'] != m['version']):
                error = 'manager_version'
            elif (id(c) in conflicts or not _id(cid) or (owner, cid) in groups or
                  self.db.execute('SELECT 1 FROM published_managers WHERE owner_id=? AND manager_id=?',
                                  (owner, cid)).fetchone()):
                error = 'campaign_id'
            elif not _number(c.get('version'), 1):
                error = 'version'
            elif self.versions['blocks', owner, cid, c['version']] - {_dump([mid, c.get('blocks')])}:
                error = 'version/values'
            else:
                try:
                    _validated_view(cid, c, m)
                except ValueError as exc:
                    error = str(exc)
            if not error:
                values = dict(owner_id=owner, campaign_id=cid, manager_id=mid, version=c['version'],
                              blocks=c['blocks'], field_mapping=c.get('field_mapping', {}))
                if not self.keep('campaigns', 'published_campaigns', values, 'owner_id campaign_id'):
                    error = 'version/values'
            if error:
                self.invalid_campaigns.add((owner, cid))
                self.record('campaigns', c, error)

    def contacts(self):
        rows = self.data['contacts']
        groups = defaultdict(list)
        for row in rows:
            phones = _phones(row)
            if None in phones or len(phones) > 1:
                for phone in sorted(phones - {None}) or ['']:
                    self.record('contacts', row, 'phone', phone=phone)
                self.invalid_cards.add(row.get('contact_id'))
                continue
            phone, = phones
            groups[row.get('owner_id'), phone].append(row)
        conflicts = _collisions(rows, 'contact_id')
        for (owner, phone), group in groups.items():
            conflicts.update(_collisions(group, 'campaign_id'))
            accepted = []
            for row in group:
                cid, campaign = row.get('contact_id'), row.get('campaign_id')
                key = owner, campaign
                error = None
                if not _id(owner):
                    error = 'owner_id'
                elif id(row) in conflicts or not _number(cid, 1):
                    error = 'contact_id'
                elif (existing := _card(self.db, cid)) and (existing['owner_id'], existing['campaign_id'],
                                                           existing['phone_e164']) != (owner, campaign, phone):
                    # При повторе исходный ID уже мог достаться другой местной карточке.
                    alias = self.db.execute('''SELECT contact_id FROM migration_records
                        WHERE entity='contacts' AND source=? AND phone='' AND contact_id<>?
                        AND issue<>'' ''', (_dump(row), cid)).fetchone()
                    if alias:
                        self.stale_cards.add(cid)
                        self.records.add(('contacts', _dump(row)))
                        accepted.append(row)
                        continue
                    error = 'contact_id'
                elif row.get('holder') is not None and not _number(row['holder'], 1):
                    error = 'holder'
                elif not all(_number(row.get(k, 0)) for k in ('claim_version', 'spent')):
                    error = 'claim_version/spent'
                elif row.get('banned', False) not in (True, False) or not isinstance(row.get('history', ''), str):
                    error = 'banned/history'
                else:
                    for field in ('hold_until', 'last_ended_at'):
                        if row.get(field) is not None and _end(row[field]) is None:
                            error = field
                if error:
                    self.invalid_cards.add(cid)
                    self.record('contacts', row, error, phone=phone)
                    continue
                # Ограничения номера действуют и без публикации самой карточки.
                accepted.append(row)
                if (not _id(campaign) or key in self.invalid_campaigns or not self.db.execute(
                        'SELECT 1 FROM published_campaigns WHERE owner_id=? AND campaign_id=?', key).fetchone()):
                    error = 'campaign_id'
                elif not _number(row.get('version')):
                    error = 'version'
                elif row.get('non_target', False) not in (True, False):
                    error = 'non_target'
                else:
                    error = next((k for k in ('enterprise', 'timezone')
                                  if row.get(k) is not None and not isinstance(row[k], str)), None)
                if error:
                    self.invalid_cards.add(cid)
                    self.record('contacts', row, error)
            if accepted:
                self.recipient(owner, phone, accepted)

    def recipient(self, owner, phone, rows):
        db = self.db
        db.execute('''INSERT INTO recipients(owner_id,phone_e164) VALUES (?,?)
                      ON CONFLICT(owner_id,phone_e164) DO NOTHING''', (owner, phone))
        current = db.execute('SELECT * FROM recipients WHERE owner_id=? AND phone_e164=?', (owner, phone)).fetchone()
        rid = current['recipient_id']
        self.recipients.add(rid)
        for row in rows:
            cid = row['contact_id']
            if cid in self.invalid_cards or cid in self.stale_cards:
                continue
            campaign = row['campaign_id']
            existing = db.execute('''SELECT * FROM campaign_contacts WHERE contact_id=? OR
                                     (campaign_id=? AND recipient_id=?)''', (cid, campaign, rid)).fetchall()
            fields = dict(contact_id=cid, campaign_id=campaign, recipient_id=rid, version=row['version'],
                          enterprise=row.get('enterprise'), timezone=row.get('timezone'))
            if not existing:
                db.execute('''INSERT INTO campaign_contacts(contact_id,campaign_id,recipient_id,version,enterprise,timezone)
                              VALUES(:contact_id,:campaign_id,:recipient_id,:version,:enterprise,:timezone)''', fields)
            elif len(existing) != 1 or any(existing[0][k] != v for k, v in fields.items()):
                self.record('contacts', row, 'contact_id/version',
                            scope=dict(row, contact_id=existing[0]['contact_id']))
                self.stale_cards.add(cid)
            if row.get('non_target'):
                db.execute('UPDATE campaign_contacts SET non_target=1 WHERE campaign_id=? AND recipient_id=? AND non_target=0',
                           (campaign, rid))
        all_rows = [dict(current), *rows]
        changes = dict(banned=any(r.get('banned') for r in all_rows),
                       spent=max(r.get('spent', 0) for r in all_rows),
                       claim_version=max(r.get('claim_version', 0) for r in all_rows))
        for field in ('hold_until', 'last_ended_at'):
            changes[field] = max((utc(r[field]) for r in all_rows if r.get(field)), default=None)
        histories = {r['history'] for r in all_rows if r.get('history')}
        changes['history'] = current['history'] or (next(iter(histories)) if len(histories) == 1 else '')
        holders = {(r['holder'], r.get('claim_version', 0)) for r in all_rows if r.get('holder') is not None}
        changes['holder'] = current['holder']
        if holders:
            holder, version = next(iter(holders))
            card = _card(db, holder)
            if (len(holders) == 1 and card and card['recipient_id'] == rid and version > 0
                    and version == changes['claim_version'] and holder not in self.invalid_cards
                    and (current['holder'] == holder or version > current['claim_version'])):
                changes['holder'] = holder
            else:
                if current['holder'] is not None:
                    changes['claim_version'] = current['claim_version']
                for row in rows:
                    self.record('contacts', row, 'holder', phone=phone)
        if len(histories) > 1:
            for row in rows:
                self.record('contacts', row, 'history', phone=phone)
        if any(current[k] != v for k, v in changes.items()):
            db.execute('''UPDATE recipients SET banned=:banned, spent=:spent, claim_version=:claim_version,
                          history=:history, holder=:holder, hold_until=:hold_until,last_ended_at=:last_ended_at
                          WHERE recipient_id=:rid''', dict(changes, rid=rid))

    def check_claims(self):
        for rid in sorted(self.recipients):
            current = self.db.execute('SELECT * FROM recipients WHERE recipient_id=?', (rid,)).fetchone()
            holder = current['holder']
            events = self.db.execute('''SELECT j.contact_id,c.version,j.request,j.receipt,j.claim_snapshot FROM journal j
                JOIN campaign_contacts c USING(contact_id) WHERE c.recipient_id=?
                AND j.claim_snapshot IS NOT NULL ORDER BY j.sequence DESC''', (rid,))
            newer = None
            ceilings = {}
            following = {}
            conflicts = set()
            for event in events:
                snap = json.loads(event['claim_snapshot'])
                request = json.loads(event['request'])
                version = snap['claim_version']
                receipt = json.loads(event['receipt'])
                cid = event['contact_id']
                # Версия карточки независима от поколения захвата всего номера.
                if (not self.valid_claim(request, receipt, snap)
                        or receipt['version'] > ceilings.get(cid, event['version'])):
                    conflicts.add(cid)
                else:
                    ceilings[cid] = request['expected_version']
                ends = {k: utc(v) for k, v in snap['human_ends'].items()}
                ends[None] = _end(snap.get('ended_at')) or ''
                if cid in following and any(v > following[cid].get(k, '') for k, v in ends.items()):
                    conflicts.add(cid)
                following[cid] = ends
                if newer is None:
                    if request['kind'] == 'claim':
                        matches = holder == event['contact_id'] and version == current['claim_version']
                    else:
                        matches = holder is None and version < current['claim_version']
                    if not matches:
                        conflicts.add(event['contact_id'])
                # Пропуски допустимы, но одна версия принадлежит одному захвату.
                elif version < newer['claim_version']:
                    # Даже без события claim время захвата известно из release.
                    if utc(snap['last_activity_at']) > utc(newer['claimed_at']):
                        conflicts.update((event['contact_id'], newer['scope']['contact_id']))
                else:
                    if (version != newer['claim_version'] or request['kind'] != 'claim'
                            or newer.get('command_state') != 'release' or newer['scope'] != snap['scope']
                            or utc(newer['claimed_at']) != utc(snap['claimed_at'])
                            or not self.preserves_history(snap, newer, newer_payload)
                            or any(newer.get(k) != snap.get(k) for k in _CLAIM_IDS)):
                        conflicts.update((event['contact_id'], newer['scope']['contact_id']))
                newer = snap
                newer_payload = request['payload']
            if holder is not None and (newer is None or conflicts):
                conflicts.add(holder)
            for cid in sorted(conflicts):
                card = _card(self.db, cid)
                self.record('contacts', dict(card, holder=holder, claim_version=current['claim_version']),
                            'claim_snapshot', phone=current['phone_e164'])
            for card in self.db.execute('''SELECT c.*,r.* FROM campaign_contacts c JOIN recipients r USING(recipient_id)
                                           WHERE recipient_id=? ORDER BY contact_id''', (rid,)):
                self.after.append(dict(card, entity='contacts'))

    def snapshots(self, snapshots):
        if not snapshots:
            return
        for owner in {r.get('owner_id') for r in snapshots if _id(r.get('owner_id'))}:
            for mid, version, raw in self.db.execute(
                    'SELECT manager_id,version,profile FROM published_managers WHERE owner_id=?', (owner,)):
                self.versions['profile', owner, mid, version].add(_dump(json.loads(raw)))
            for cid, mid, version, raw in self.db.execute(
                    'SELECT campaign_id,manager_id,version,blocks FROM published_campaigns WHERE owner_id=?', (owner,)):
                self.versions['blocks', owner, cid, version].add(_dump([mid, json.loads(raw)]))
        pending = defaultdict(set)
        conflicts = _collisions(snapshots, 'snapshot_id')
        for row in snapshots:
            body = row.get('body')
            owner, sid = row.get('owner_id'), row.get('snapshot_id')
            if (id(row) in conflicts or not isinstance(body, dict) or not _id(owner) or not _id(sid)
                    or body.get('owner_id', owner) != owner or body.get('snapshot_id') != sid
                    or not _id(body.get('campaign_id')) or not _id(body.get('manager_id'))
                    or not all(_number(body.get(k), 1) for k in ('manager_version', 'config_version'))
                    or not _complete_snapshot(body)):
                conflicts.add(id(row))
                continue
            values = list(_snapshot_versions(owner, body))
            if any(self.versions[key] - {value} for key, value in values):
                conflicts.add(id(row))
                continue
            for key, value in values:
                pending[key].add(value)
        for row in snapshots:
            body = row.get('body')
            owner, sid = row.get('owner_id'), row.get('snapshot_id')
            if (id(row) in conflicts
                    or any(len(pending[key]) > 1 for key, _ in _snapshot_versions(owner, body))
                    or not self.keep('history', 'config_snapshots', dict(owner_id=owner, snapshot_id=sid, body=body),
                                     'snapshot_id')):
                self.record('history', row, 'snapshot_id', scope=dict(owner_id=owner,
                            campaign_id=body.get('campaign_id') if isinstance(body, dict) else None))

    def hold_prior(self, prior):
        for record in prior:
            entity = record['entity']
            if record.get('issue'):
                self.records.add((entity, record['source']))
                continue
            self.record(entity, json.loads(record['source']), record.get('field', _IDS[entity]),
                        scope=record, phone=record['phone'])

    def related(self, conflicts, prior, scopes):
        self.snapshots([r for r in self.data['history'] if 'snapshot_id' in r])
        events = [r for r in self.data['history'] if 'snapshot_id' not in r]
        conflicts.update(_collisions(self.data['plans'], 'contact_id', 'job_id'))
        # Локальный ID мог быть занят после переноса исходной карточки под другим ID.
        ambiguous = {(owner, cid) for owner, cid in self.db.execute(f'''
            SELECT owner_id,contact_id FROM ({MIGRATION_CARDS})
            GROUP BY owner_id,contact_id HAVING COUNT(DISTINCT phone_e164)>1
            OR COUNT(DISTINCT campaign_id)>1''')}
        self.hold_prior(prior)
        for entity, rows in [('history', events), ('calls', self.data['calls']), ('plans', self.data['plans'])]:
            for row in rows:
                addresses = scopes[id(row)]
                scope = addresses[0]
                if len(addresses) > 1:
                    for target in addresses:
                        self.record(entity, row, 'contact_id', scope=target)
                    # При согласованных scope сохраняем историю снимка даже при
                    # спорном payload. Проверка event не подменяет адреса.
                    if row.get('claim_snapshot') is None:
                        continue
                cid = row.get('contact_id')
                card = _card(self.db, cid)
                if (not card or scope.get('owner_id') != card['owner_id'] or cid in self.invalid_cards
                        or (entity == 'plans' and cid in self.stale_cards)
                        or any(row.get(k, card[k]) != card[k] for k in ('owner_id', 'campaign_id'))):
                    self.record(entity, row, 'contact_id', scope=scope)
                    continue
                phone = card['phone_e164'] if entity != 'plans' else ''
                if (card['owner_id'], cid) in ambiguous:
                    self.record(entity, row, 'contact_id', phone=phone, scope=card)
                elif id(row) in conflicts or not _id(row.get(_IDS[entity])):
                    self.record(entity, row, _IDS[entity], phone=phone, scope=card)
                elif entity == 'history':
                    if not self.event(row, card):
                        self.record(entity, row, 'journal', scope=card, phone=phone)
                elif entity == 'calls':
                    field = None if row.get('status') in ('completed', 'reconciled', 'ended', 'cancelled') else 'status'
                    self.record(entity, row, field, 'unresolved_call', scope=card, phone=phone)
                else:
                    self.plan(row, card)

    def plan(self, row, card):
        values = {k: row.get(k) for k in ('contact_id', 'run_id', 'job_id', 'plan_version', 'spent')}
        valid = _id(values['run_id']) and _number(values['plan_version'], 1) and _number(values['spent'])
        disputed = self.db.execute('''SELECT 1 FROM migration_records WHERE entity='plans'
            AND issue<>'' AND owner_id IN ('',?) AND (contact_id=? OR json_extract(source,'$.job_id')=?)
            LIMIT 1''', (card['owner_id'], card['contact_id'], values['job_id'])).fetchone()
        if disputed:
            self.record('plans', row, 'plan', scope=card)
            return
        previous = self.db.execute('''SELECT source FROM migration_records WHERE entity='plans'
            AND issue='' AND json_extract(source,'$.job_id')=?''', (values['job_id'],)).fetchone()
        if previous:
            # После отмены или смены версии состояние цели уже не принадлежит экспорту.
            original = json.loads(previous[0])
            valid = valid and all(original.get(k) == v for k, v in values.items())
            active = self.db.execute('SELECT * FROM active_plans WHERE contact_id=?', (card['contact_id'],)).fetchone()
            if active:
                self.after.append(dict(active, entity='plans'))
        elif valid:
            valid = self.keep('plans', 'active_plans', values, 'contact_id', 'job_id')
        self.record('plans', row, None if valid else 'plan', scope=card)

    @staticmethod
    def preserves_history(take, free, payload):
        end = _end(payload.get('ended_at'))
        if not end and _end(take.get('ended_at')) != _end(free.get('ended_at')):
            return False
        expected = {key: utc(value) for key, value in take['human_ends'].items()}
        if payload.get('human'):
            expected[take['scope']['campaign_id']] = end
        return expected == {key: utc(value) for key, value in free['human_ends'].items()}

    @staticmethod
    def valid_claim(request, receipt, snap):
        payload = request['payload']
        kind = request.get('kind')
        scope = request['scope']
        if any(part.get('stop_required') or part.get('reconciliation_required')
               for part in (receipt, snap) if part is not None):
            return False
        if (receipt.get('scope', scope) != scope
                or any(part.get(k, v) != v for part in (payload, receipt) for k, v in scope.items())):
            return False
        if snap is None:
            return receipt.get('outcome') in ('stale', 'blocked', 'busy')
        claimed = utc(snap['claimed_at'])
        occurred = utc(request['occurred_at'])
        expected, actual = request.get('expected_version'), receipt.get('version')
        # Удержание отказа допускает локальные шаги версии перед освобождением.
        if (not _number(expected) or not _number(actual, 1) or actual <= expected
                or (actual != expected + 1 and not (kind == 'release' and payload.get('banned')))):
            return False
        last = _end(snap.get('ended_at'))
        if (last and last > occurred) or any(
                not last or utc(value) > last for value in snap['human_ends'].values()):
            return False
        if kind == 'release':
            if (payload.keys() - _RELEASE_FIELDS or not _number(payload.get('claim_version'), 1)
                    or payload['claim_version'] != snap['claim_version']
                    or any(type(payload.get(k, False)) is not bool for k in ('human', 'banned'))
                    or type(snap.get('banned')) is not bool or (payload.get('banned') and not snap['banned'])):
                return False
            end = _end(payload.get('ended_at'))
            if payload.get('ended_at') is not None:
                if not end or not claimed <= end <= occurred or end != _end(snap.get('ended_at')):
                    return False
            elif last and last > claimed:
                return False
            # Только подтверждённый разговор обновляет окончание своей кампании.
            inherited = snap['human_ends'].copy()
            if payload.get('human') and (not end or _end(inherited.pop(scope['campaign_id'], None)) != end):
                return False
            if any(utc(value) > claimed for value in inherited.values()):
                return False
        return (receipt.get('outcome') == 'applied' and kind in ('claim', 'release')
                and snap.get('command_state') == payload.get('command_state', kind) == kind
                and snap.get('reconciliation') == payload.get('reconciliation')
                and all(_id(snap.get(k)) for k in ('manager_id', 'job_id', 'reservation_id'))
                and (snap.get('attempt_id') is None or _id(snap['attempt_id']))
                and all(snap.get(k) == payload.get(k) for k in _CLAIM_IDS)
                and utc(snap['last_activity_at']) == occurred and claimed <= occurred
                and (kind != 'claim' or claimed == occurred)
                and snap.get('reconciliation') not in ('pending', 'unknown'))

    def protect_recipient(self, row, card):
        snap = row['claim_snapshot']
        rid = card['recipient_id']
        self.recipients.add(rid)
        current = self.db.execute('SELECT * FROM recipients WHERE recipient_id=?', (rid,)).fetchone()
        payload = row['request']['payload'] if row['request']['kind'] == 'release' else {}
        ended = max(filter(None, (_end(snap.get('ended_at')), _end(payload.get('ended_at')))), default=None)
        if ended and (not current['last_ended_at'] or ended > utc(current['last_ended_at'])):
            self.db.execute('UPDATE recipients SET last_ended_at=? WHERE recipient_id=?', (ended, rid))
        if (snap.get('banned') or payload.get('banned') is True) and not current['banned']:
            self.db.execute('UPDATE recipients SET banned=1 WHERE recipient_id=?', (rid,))
        return current['claim_version']

    def event(self, row, card):
        scope = {k: card[k] for k in ('owner_id', 'campaign_id', 'contact_id')}
        req, receipt, snap = row.get('request'), row.get('receipt'), row.get('claim_snapshot')
        if (any(row.get(k) != v for k, v in scope.items())
                or not _number(row.get('sequence'), 1) or not _id(row.get('command_id'))
                or not isinstance(req, dict) or not _id(req.get('kind')) or not isinstance(receipt, dict)
                or not _valid_scope(req.get('scope')) or req['scope'] != scope
                or not isinstance(req.get('payload'), dict) or not _id(req['payload'].get('source'))
                or ('scope' in receipt and (not _valid_scope(receipt['scope']) or receipt['scope'] != scope))
                or any('contact_id' in part and not _number(part['contact_id'], 1)
                       for part in (req['payload'], receipt))
                or receipt.get('event_id') != row['event_id']
                or any(v.get('command_id') != row['command_id'] for v in (req, receipt))):
            return False
        try:
            for time in (row.get('received_at'), row.get('applied_at'), req.get('occurred_at')):
                utc(time)
            if snap is not None:
                if not isinstance(snap, dict) or not _valid_scope(snap.get('scope')) or snap['scope'] != scope:
                    return False
                version = self.protect_recipient(row, card)
                if not _number(snap.get('claim_version')) or not isinstance(snap.get('human_ends'), dict):
                    return False
                for time in (snap.get('claimed_at'), snap.get('last_activity_at'), *snap['human_ends'].values()):
                    utc(time)
                if snap.get('ended_at') is not None:
                    utc(snap['ended_at'])
            _validate_context(req['payload'], legacy=True)
        except (ValueError, OverflowError):
            return False
        if snap is not None or req['kind'] in ('claim', 'release'):
            valid_version = snap is None or 0 < snap['claim_version'] <= version
            if not valid_version or not self.valid_claim(req, receipt, snap):
                if snap is None:
                    # Не отдавать недоказанную квитанцию при повторе команды.
                    return False
                self.record('history', row, 'claim_snapshot', 'unresolved_claim', scope=card, phone=card['phone_e164'])
        values = {k: row.get(k) for k in _EVENT_FIELDS}
        return self.keep('history', 'journal', values, *_JOURNAL_KEYS)


def _invalid_key(row):
    for field in ('contact_id', 'sequence'):
        if row.get(field) is not None and not _number(row[field], 1):
            return field
    for field in ('owner_id', 'campaign_id', 'manager_id', 'job_id', 'run_id', 'call_id',
                  'reservation_id', 'attempt_id', 'event_id', 'command_id', 'snapshot_id'):
        if row.get(field) is not None and not _id(row[field]):
            return field


def migrate_v3(path, source, *, issuance_closed):
    with closing(connect(path)) as db, db:
        begin_write(db)
        blocked = dict(status='blocked', before=[], after=[], issues=[])
        if issuance_closed is not True:
            return blocked
        if not isinstance(source, dict) or any(not isinstance(source.get(k), list) or
                not all(isinstance(r, dict) for r in source[k]) for k in _IDS):
            raise ValueError('Ожидаются списки записей v3')
        received = {k: [json.loads(s) for s in sorted(set(map(_dump, source[k])))] for k in _IDS}
        data = {k: [] for k in _IDS}
        invalid = []
        for entity, rows in received.items():
            for row in rows:
                if field := _invalid_key(row):
                    invalid.append((entity, row, field))
                else:
                    data[entity].append(row)
        # Даже непубликуемая строка может доказать связь с другим номером.
        conflicts, prior, campaigns, scopes = _related_conflicts(db, received)
        if _running(db, received, prior, campaigns, scopes):
            return blocked
        before = [dict(row, entity=k) for k, rows in received.items() for row in rows]
        transfer = _Transfer(db, data)
        for entity, row, field in invalid:
            addresses = scopes.get(id(row), [row])
            if entity == 'history' and 'snapshot_id' in row and isinstance(row.get('body'), dict):
                addresses = [dict(row, campaign_id=row['body'].get('campaign_id'))]
            phones = _phones(row) - {None} if entity == 'contacts' else set()
            for scope in addresses:
                for phone in sorted(phones) or ['']:
                    transfer.record(entity, row, field, phone=phone, scope=scope)
        transfer.configurations()
        transfer.contacts()
        for row in received['contacts']:
            cid = row.get('contact_id')
            if _number(cid, 1):
                bind_pending_owner(db, cid)
        transfer.related(conflicts, prior, scopes)
        transfer.check_claims()
        for key in sorted(transfer.records):
            for record in db.execute('SELECT * FROM migration_records WHERE entity=? AND source=?', key):
                transfer.after.append(dict(record, source=json.loads(record['source'])))
                if record['issue']:
                    issue = json.loads(record['issue'])
                    if issue not in transfer.issues:
                        transfer.issues.append(issue)
        return dict(status='review' if transfer.issues else 'applied', before=before,
                    after=transfer.after, issues=transfer.issues)


def recheck_attached(db, owner_id, cid):
    """Проверить связанные записи в транзакции создания карточки, без переноса."""
    data = {k: [] for k in _IDS}
    data['contacts'] = [dict(owner_id=owner_id, contact_id=cid)]
    _, prior, _, _ = _related_conflicts(db, data)
    if prior:
        _Transfer(db, data).hold_prior(prior)
