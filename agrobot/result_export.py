"""Authorized, reproducible CSV and typed JSON from one Post-Call snapshot."""

import csv
from datetime import datetime, timezone
import io
import json

from .evidence import (_ATTEMPTS, _IDS, _attempt, _check, _dumps, _hash, _integer,
                       _permitted_json, _read_result, _scope, _text, _transaction, _visible)


def _selection(run_id, contact_ids, manager_id, filters):
    for value in (manager_id, run_id):
        if value is not None:
            _text(value)
    if contact_ids is not None:
        _check(type(contact_ids) in (tuple, set, list), 'Нужен список контактов')
        contact_ids = sorted({_integer(i, 1) for i in contact_ids})
    if filters is None:
        filters = {}
    _check(type(filters) is dict)
    _permitted_json(filters)
    for k, v in filters.items():
        _text(k)
        _check(v is None or type(v) in (str, int, float, bool), 'Нужен скалярный фильтр')
        if k == 'q':
            _check(type(v) is str and len(v) <= 512, 'Неверная поисковая строка')
    return dict(run_id=run_id, manager_id=manager_id, contact_ids=contact_ids, filters=filters)


def _contains(value, needle):
    if isinstance(value, dict):
        return any(_contains(v, needle) for v in value.values())
    if isinstance(value, list):
        return any(_contains(v, needle) for v in value)
    return value is not None and needle in str(value).casefold()


def _matches(card, filters):
    aliases = {'technical_status': ('line',), 'business_outcome': ('outcome', 'business', 'stage'),
               'next_action': ('action',), 'stage': ('funnel_stage',),
               'refusal_status': ('activity',)}
    for key, value in filters.items():
        if key == 'q':
            if value.strip() and not _contains(card, value.strip().casefold()):
                return False
            continue
        candidates = (key, *aliases.get(key, ()))
        hits = [source[k] for k in candidates for source in (card, card.get('axes', {}))
                if isinstance(source, dict) and k in source]
        if not hits:
            return False
        if key == 'refusal_status' and type(value) is str and type(hits[0]) is str:
            reasons = {'refused_non_target': 'non_target', 'refused_do_not_call': 'do_not_call'}
            if reasons.get(value, value) != reasons.get(hits[0], hits[0]):
                return False
            continue
        if type(value) is not type(hits[0]) or value != hits[0]:
            return False
    return True


def _campaign(db, actor, campaign_id):
    _text(campaign_id)
    scope = _scope(actor, campaign_id)
    visible = db.execute('''SELECT run_id,json_extract(settings,'$.manager_id') AS manager_id
                            FROM attempt_runs WHERE owner_id=? AND campaign_id=?''', scope)
    if not any(_visible(actor, r) for r in visible):
        published = db.execute('SELECT manager_id FROM published_campaigns WHERE owner_id=? AND campaign_id=?',
                               scope).fetchone()
        if (not published or 'run_id' in actor or
                'manager_id' in actor and actor['manager_id'] != published['manager_id']):
            raise PermissionError('Недоступная кампания')
    return scope


def _select(db, actor, campaign_id, args, browser_reports=None):
    scope = _campaign(db, actor, campaign_id)
    # Choose the latest completed card first. A filter must not revive an obsolete decision.
    latest = {}
    for row in db.execute(_ATTEMPTS + ''' AND EXISTS (SELECT 1 FROM evidence_results e
                                            WHERE e.attempt_id=a.attempt_id)
                         ORDER BY r.run_id,a.contact_id,julianday(a.ended_at),a.rowid''', scope):
        if not _visible(actor, row):
            continue
        if any(args[k] is not None and row[k] != args[k] for k in ('manager_id', 'run_id')):
            continue
        latest[(row['run_id'], row['contact_id'])] = row
    cards = []
    for row in latest.values():
        if args['contact_ids'] is not None and row['contact_id'] not in args['contact_ids']:
            continue
        from .post_call_materials import current_result
        card = current_result(db, actor, row['attempt_id'])
        _check(all(card[k] == row[k] for k in _IDS), 'Смена адреса результата')
        if _matches(card, args['filters']):
            cards.append(card)
    tests = browser_reports.results(actor, args) if browser_reports else []
    cards.extend(card for card in tests if _matches(card, args['filters']))
    return cards, len(latest) + len(tests)


def list_results(db, actor, campaign_id, *, run_id=None, contact_ids=None, manager_id=None, filters=None, browser_reports=None):
    """The same authorized rows and filters used by the download."""
    args = _selection(run_id, contact_ids, manager_id, filters)
    with _transaction(db):
        return _select(db, actor, campaign_id, args, browser_reports)[0]


def _cell(value):
    # Spreadsheet readers must not turn a delivery-provided ID or header into a formula.
    if value is None:
        return ''
    text = str(value)
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def _csv(rows, origin):
    columns = sorted({(name, part) for _, obj in rows if obj is not None
                      for name, field in obj['fields'].items() for part in field})
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow([*origin, 'record', *(_cell(_dumps([key, part])) for key, part in columns)])
    for identity, obj in rows:
        meta = None if obj is None else {k: v for k, v in obj.items() if k not in (*origin, 'fields', 'tables')}
        fields = obj['fields'] if obj is not None else {}
        cells = [_dumps(fields[name][part]) if name in fields and part in fields[name] else ''
                 for name, part in columns]
        writer.writerow([*map(_cell, identity), '' if meta is None else _dumps(meta), *cells])
    return stream.getvalue()


def _render(snapshot):
    text = _dumps(snapshot)
    cards = snapshot['cards']
    contacts = []
    keys = sorted({k for card in cards for k in card['tables']})
    tables = {k: [] for k in keys}
    for card in cards:
        identity = tuple(card[k] for k in _IDS)
        contacts.append((identity, card))
        for key in keys:
            items = card['tables'].get(key, [])
            if not items:
                # A blank position identifies a parent with zero rows. No item is created.
                tables[key].append((identity + (key, None), None))
            else:
                tables[key].extend((identity + (key, item['item_id']), item) for item in items)
    files = {'contacts.csv': _csv(contacts, _IDS)}
    for key in keys:
        filename = 'table-' + key.encode().hex() + '.csv'
        files[filename] = _csv(tables[key], _IDS + ('table_key', 'item_id'))
    return text, files


def _log(db, version, kind):
    db.execute('INSERT INTO evidence_export_events(snapshot_version,kind,occurred_at) VALUES(?,?,?)',
               (version, kind, datetime.now(timezone.utc).isoformat()))


def _version(owner, body):
    return _hash(_dumps([owner, body]).encode())


def _limits(actor):
    return {k: actor[k] for k in ('manager_id', 'run_id') if k in actor}


def _freeze(db, actor, campaign_id, args, browser_reports=None):
    cards, total = _select(db, actor, campaign_id, args, browser_reports)
    snapshot = dict(campaign_id=campaign_id, filters=args, cards=cards, total=total, limits=_limits(actor))
    body = _dumps(snapshot)
    owner = actor['owner_id']
    version = _version(owner, body)
    db.execute('''INSERT INTO evidence_exports(snapshot_version,owner_id,campaign_id,selection,body,created_at)
                  VALUES(?,?,?,?,?,?) ON CONFLICT(snapshot_version) DO NOTHING''',
               (version, owner, campaign_id, _dumps(args), body, datetime.now(timezone.utc).isoformat()))
    return dict(snapshot, snapshot_version=version)


def snapshot_results(db, actor, campaign_id, *, run_id=None, contact_ids=None, manager_id=None, filters=None, browser_reports=None):
    """Freeze exactly what the screen reads, without pretending a download occurred."""
    args = _selection(run_id, contact_ids, manager_id, filters)
    with _transaction(db, write=True):
        snapshot = _freeze(db, actor, campaign_id, args, browser_reports)
        _log(db, snapshot['snapshot_version'], 'screen_viewed')
        return snapshot


def export_results(db, actor, campaign_id, *, run_id=None, contact_ids=None, manager_id=None, filters=None, browser_reports=None):
    """Build both forms before committing the request. No partial files are written."""
    args = _selection(run_id, contact_ids, manager_id, filters)
    with _transaction(db, write=True):
        snapshot = _freeze(db, actor, campaign_id, args, browser_reports)
        result = _render(snapshot)
        _log(db, snapshot['snapshot_version'], 'export_requested')
    return result


def repeat_export(db, actor, snapshot_version, browser_reports=None):
    """Check current rights on every originating attempt, then render the frozen selection."""
    with _transaction(db, write=True):
        owner, campaign = _scope(actor)
        _campaign(db, actor, campaign)
        row = db.execute('''SELECT body FROM evidence_exports WHERE snapshot_version=?
                            AND owner_id=? AND campaign_id=?''', (snapshot_version, owner, campaign)).fetchone()
        if not row:
            raise PermissionError('Недоступная выгрузка')
        _check(_version(owner, row[0]) == snapshot_version, 'Нарушена целостность среза')
        snapshot = json.loads(row[0])
        if any(snapshot['limits'].get(k) != v for k, v in _limits(actor).items()):
            raise PermissionError('Область доступа к выгрузке стала уже')
        for card in snapshot['cards']:
            if card.get('mode') == 'browser_test' and browser_reports:
                attempt = browser_reports.attempt(actor, card['attempt_id'])
                if attempt is None:
                    raise PermissionError('Недоступный тестовый разговор')
                current = attempt.identity
            else:
                current = _attempt(db, actor, card['attempt_id'])
            if any(card[k] != current[k] for k in _IDS):
                raise PermissionError('Изменились права на срез')
        result = _render(dict(snapshot, snapshot_version=snapshot_version))
        _log(db, snapshot_version, 'export_repeated')
    return result
