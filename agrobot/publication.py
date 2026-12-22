"""Атомарная публикация конфигурации и закрепление версии перед отправкой."""

import json
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from .commands import MIGRATION_HOLDS
from .delivery import validate_delivery
from .drafts import _encode, _ids, _validate_blocks, _validate_profile
from .schema import validate_schema
from .source_lookup import input_path, validate_published_lookups
from .storage import LocalStore, begin_write


def _fields(schema, prefix=''):
    for field in schema['fields']:
        path = prefix + field['key']
        # В схеме смысл поля задан подписью; регистр и пробелы несущественны.
        label = ' '.join(field.get('label', '').casefold().split())
        yield path, (field['type'], field.get('unit'), field.get('options'), label)
        if 'fields' in field:
            yield from _fields(field, path + '/')


def _check_targets(mapping, fields):
    if (not isinstance(mapping, dict)
            or not all(isinstance(target, str) and target in fields for target in mapping.values())
            or len(set(mapping.values())) != len(mapping)):
        raise ValueError('schema.field_mapping: нужны разные поля текущей схемы')


def _check_mapping(previous, schema, mapping):
    old = dict(_fields(previous))
    new = dict(_fields(schema))
    for path in old.keys() & new.keys():
        if old[path] != new[path]:
            raise ValueError(f'schema.{path}: нужен новый ключ и соответствие')
    _check_targets(mapping, new)
    if mapping.keys() != old.keys() - new.keys():
        raise ValueError('schema.field_mapping: укажите замену каждого исчезнувшего поля')
    if any(t in old or t.split('/')[-1] == source.split('/')[-1] for source, t in mapping.items()):
        raise ValueError('schema.field_mapping: требуются разные новые ключи')


def rebind_collection_routes(blocks, mapping):
    """Apply an explicit schema migration to declarative collection references.

    All other rule/tool references keep their existing validation and edit
    semantics. Published blocks are cloned so historical snapshots and draft
    payloads cannot be modified by a later rename.
    """
    if not mapping or not isinstance(blocks, dict) or type(blocks.get('dialogue')) is not dict:
        return blocks
    if not isinstance(mapping, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                            for key, value in mapping.items()):
        raise ValueError('schema.field_mapping: неверный формат соответствий')
    routes = blocks['dialogue'].get('collection_routes')
    if not isinstance(routes, list):
        return blocks
    result = deepcopy(blocks)
    for route in result['dialogue']['collection_routes']:
        if not isinstance(route, dict):
            continue
        when = route.get('when')
        if isinstance(when, dict) and isinstance(when.get('field'), str):
            path = when['field'].replace('.', '/', 1)
            if path in mapping:
                when['field'] = mapping[path].replace('/', '.', 1)
        if isinstance(route.get('skip_tables'), list):
            route['skip_tables'] = [mapping.get(key, key) if isinstance(key, str) else key
                                    for key in route['skip_tables']]
    return result


def rebind_draft_collection_routes(previous, blocks):
    """For a draft key rename, only infer a unique unchanged field descriptor.

    Publication still requires its normal explicit field_mapping. The draft can
    remain editable without exposing these generated route references in the UI.
    """
    try:
        old = dict(_fields(previous['schema']))
        new = dict(_fields(blocks['schema']))
    except (KeyError, TypeError):
        return blocks
    missing = old.keys() - new.keys()
    added = new.keys() - old.keys()
    mapping = {}
    for key in missing:
        candidates = [target for target in added if new[target] == old[key]]
        if len(candidates) == 1 and sum(old[source] == old[key] for source in missing) == 1:
            mapping[key] = candidates[0]
    return rebind_collection_routes(blocks, mapping)


def draft_collection_validation(blocks, published):
    """An unchanged route may await the user's explicit publication mapping.

    This is only a validation view for a non-executable draft. New or modified
    routes remain subject to the full validator, and publication validates all
    routes after applying the operator's selected field_mapping.
    """
    from .collection import collection_routes
    if not isinstance(blocks, dict) or not isinstance(blocks.get('dialogue'), dict):
        return blocks
    routes = blocks['dialogue'].get('collection_routes')
    if not isinstance(routes, list):
        return blocks
    validate_schema(blocks.get('schema'))
    known = collection_routes(published)
    paths = dict(_fields(blocks['schema']))
    retained = []
    for route in routes:
        if route in known:
            condition = route['when']['field'].replace('.', '/', 1)
            if condition not in paths or any(table not in paths for table in route.get('skip_tables', [])):
                continue
        retained.append(route)
    if len(retained) == len(routes):
        return blocks
    result = deepcopy(blocks)
    result['dialogue']['collection_routes'] = deepcopy(retained)
    return result


def _diff(old, new):
    if isinstance(old, dict) and isinstance(new, dict):
        return {key: _diff(old.get(key), new.get(key)) for key in old.keys() | new.keys()
                if key not in old or key not in new or old[key] != new[key]}
    return {'before': old, 'after': new}


def _effective(cid, campaign, manager):
    profile = manager['profile']
    blocks = campaign['blocks']
    delivery = blocks['delivery']
    if delivery.keys() - {'did', 'weight', 'limit'}:
        delivery = validate_delivery(delivery, profile, profile['dids'])
    else:
        delivery = dict(delivery, timezone=profile['timezone'])
        delivery.setdefault('did', profile.get('default_did'))
        delivery.setdefault('limit', profile['limit'])
    view = dict(campaign_id=cid, manager_id=campaign['manager_id'],
                manager_version=manager['version'], config_version=campaign['version'],
                profile=profile, blocks=blocks, delivery=delivery, did=delivery['did'])
    source = blocks['dialogue'].get('source_id')
    if source is not None:
        if not isinstance(source, str) or not source.strip():
            raise ValueError('dialogue.source_id')
        view['source_id'] = source
    return view


def _validated_view(cid, campaign, manager):
    blocks = campaign.get('blocks')
    _validate_blocks(blocks, manager['profile'])
    fields = dict(_fields(blocks['schema']))
    _check_targets(campaign.get('field_mapping', {}), fields)
    for tool in blocks['actions']['tools']:
        if any(input_path(tool, key) not in fields for key in tool.get('inputs', [])):
            raise ValueError('actions.tools.inputs: неизвестное поле')
        if 'verification' in tool:
            key = tool['verification']['key_input']
            if key not in fields or fields[key][0] != 'string':
                raise ValueError('actions.tools.verification.key_input')
    view = _effective(cid, campaign, manager)
    if view['did'] not in manager['profile']['dids']:
        raise ValueError('delivery.did: выберите доступный номер')
    return view


def _sources(view):
    result = dict.fromkeys(view['profile'], 'manager')
    for name, block in view['blocks'].items():
        result[name] = 'campaign'
        result.update(dict.fromkeys(block, 'campaign'))
    for key in ('did', 'timezone', 'limit'):
        if view['blocks']['delivery'].get(key) is None:
            result[key] = 'manager'
    return result


def _permitted_did(did, profile, live):
    allowed = live.get('dids')
    return (did in profile['dids'] and isinstance(allowed, (list, tuple, set, frozenset))
            and did in allowed)


def _rights(view, live):
    if not _permitted_did(view['did'], view['profile'], live):
        raise ValueError('delivery.did: выберите доступный номер')
    skills = live.get('skills')
    for tool in view['blocks']['actions']['tools']:
        if not isinstance(skills, (list, tuple, set, frozenset)) or tool['skill'] not in skills:
            raise ValueError('actions.tools.skill: право отозвано')


def _error(cid, field):
    return dict(campaign_id=cid, field=field)


def _check_changes(changes):
    if not isinstance(changes, dict) or changes.keys() != {'managers', 'campaigns'}:
        raise ValueError('Ожидаются managers и campaigns')
    for kind, edits in changes.items():
        if not isinstance(edits, dict):
            raise ValueError(kind)
        for key, edit in edits.items():
            _ids(key)
            if not isinstance(edit, dict) or type(edit.get('expected_version')) is not int:
                raise ValueError('expected_version')
            if kind == 'campaigns':
                _ids(edit.get('manager_id'))
    if not any(changes.values()):
        raise ValueError('Нет изменений')


def current_view(db, owner_id, campaign_id):
    row = db.execute('''SELECT c.manager_id, c.version, c.blocks,
                m.version AS manager_version, m.profile FROM published_campaigns c
                JOIN published_managers m USING(owner_id, manager_id)
                WHERE c.owner_id=? AND c.campaign_id=?''', _ids(owner_id, campaign_id)).fetchone()
    if row is None:
        raise KeyError(campaign_id)
    return _effective(campaign_id, dict(row, blocks=json.loads(row['blocks'])),
                      dict(version=row['manager_version'], profile=json.loads(row['profile'])))


def kb_pair(db, owner, mid, cid):
    return dict(db.execute('''SELECT resource_id, version FROM publication_kb_versions
        WHERE owner_id=? AND resource_id IN (?,?)''', (owner, mid, cid)))


def check_publication(db, owner, view, reserved, live, *, did_error=None):
    cid, mid = view['campaign_id'], view['manager_id']
    if not isinstance(live, dict) or live.get('blocked') is not False:
        return 'blocked'
    try:
        current = current_view(db, owner, cid)
        if did_error and not _permitted_did(view['did'], current['profile'], live):
            return did_error
        if current != view:
            return 'publication'
        _rights(view, live)
    except KeyError:
        return 'publication'
    except ValueError:
        return 'rights'
    kb = live.get('kb_versions')
    if (mid == cid or not isinstance(kb, dict) or reserved != kb_pair(db, owner, mid, cid)
            or not all(type(reserved.get(key)) is int and reserved[key] > 0
                       and type(kb.get(key)) is int and kb[key] == reserved[key] for key in (mid, cid))):
        return 'kb_versions'
    return None


class PublicationStore(LocalStore):
    def current(self, owner_id, campaign_id):
        return current_view(self._db, owner_id, campaign_id)

    def _plan(self, owner, changes, live):
        profiles, edits = changes['managers'], changes['campaigns']
        rows = self._db.execute('''SELECT campaign_id, manager_id, version
            FROM published_campaigns WHERE owner_id=? ORDER BY campaign_id''', (owner,))
        links = {cid: [mid, version] for cid, mid, version in rows}
        involved = set(profiles) | {c['manager_id'] for c in edits.values()}
        involved.update(links[cid][0] for cid in edits if cid in links)
        dependencies = {cid: pair for cid, pair in links.items() if pair[0] in involved}
        affected = set(edits) | {cid for cid, (mid, _) in dependencies.items() if mid in profiles}
        moving = {cid for cid, edit in edits.items() if cid in links and
                  links[cid][0] != edit['manager_id']}
        jobs = {cid: live.get('jobs', {}).get(cid, []) for cid in sorted(moving)}
        basis = dict(managers={}, campaigns=dependencies, jobs=jobs)
        result = dict(token=None, bindings={mid: [] for mid in involved}, effective={},
                      sources={}, diff={}, errors=[], affected_jobs=[job['job_id']
                      for group in jobs.values() for job in group])
        managers = {}
        for cid in sorted(moving):
            if self._db.execute(f'''SELECT 1 FROM ({MIGRATION_HOLDS}) WHERE owner_id=?
                                   AND (campaign_id=? OR manager_id=?)''',
                                (owner, cid, links[cid][0])).fetchone():
                result['errors'].append(_error(cid, 'migration_review'))
        # У live.kb_versions одно пространство ключей в пределах владельца.
        existing = {row[0] for row in self._db.execute(
            'SELECT manager_id FROM published_managers WHERE owner_id=?', (owner,))}
        collisions = (existing | profiles.keys()) & (links.keys() | edits.keys())
        for cid in sorted(collisions):
            result['errors'].append(_error(cid, 'manager_id: ID занят кампанией'))
        if collisions:
            return result, basis
        for mid in sorted(involved):
            row = self._db.execute('''SELECT version, profile FROM published_managers
                WHERE owner_id=? AND manager_id=?''', (owner, mid)).fetchone()
            version = row['version'] if row else 0
            basis['managers'][mid] = version
            if mid in profiles:
                edit = profiles[mid]
                if edit['expected_version'] != version:
                    result['errors'].append(_error(None, f'{mid}.expected_version'))
                profile = edit.get('profile')
                try:
                    _validate_profile(profile)
                except ValueError as exc:
                    result['errors'].append(_error(None, f'{mid}.{exc}'))
                    continue
                managers[mid] = dict(version=version + 1, profile=profile)
                before = dict(manager_version=version, profile=json.loads(row['profile']) if row else {})
                view = dict(manager_version=version + 1, profile=profile)
                result['effective'][mid] = dict(view, manager_id=mid)
                result['sources'][mid] = dict.fromkeys(profile, 'manager')
                result['diff'][mid] = _diff(before, view)
            elif row:
                managers[mid] = dict(version=version, profile=json.loads(row['profile']))

        for cid in sorted(dependencies.keys() | edits.keys()):
            edit = edits.get(cid)
            mid = edit['manager_id'] if edit else links[cid][0]
            result['bindings'][mid].append(cid)
            if cid not in affected:
                continue
            old = self.current(owner, cid) if cid in links else {}
            version = old.get('config_version', 0)
            if edit and edit['expected_version'] != version:
                result['errors'].append(_error(cid, 'expected_version'))
            if mid not in managers:
                result['errors'].append(_error(cid, 'manager_id'))
                continue
            blocks = edit.get('blocks') if edit else old['blocks']
            campaign = dict(manager_id=mid, version=version + int(edit is not None), blocks=blocks)
            try:
                if not isinstance(blocks, dict):
                    raise ValueError('blocks')
                try:
                    validate_schema(blocks.get('schema'))
                except ValueError as exc:
                    raise ValueError(f'schema.{exc}') from exc
                if edit:
                    previous = old['blocks']['schema'] if old else {'fields': []}
                    mapping = edit.get('field_mapping', {})
                    _check_mapping(previous, blocks['schema'], mapping)
                    blocks = rebind_collection_routes(blocks, mapping)
                    campaign['blocks'] = blocks
                view = _validated_view(cid, campaign, managers[mid])
                _rights(view, live)
                version_used = validate_published_lookups(self._db, owner, view, live)
                if version_used is not None:
                    basis.setdefault('lookup_versions', {})[cid] = version_used
            except ValueError as exc:
                result['errors'].append(_error(cid, str(exc)))
                continue
            result['effective'][cid] = view
            result['sources'][cid] = _sources(view)
            result['diff'][cid] = _diff(old, view)
        return result, basis

    def preview(self, owner_id, changes, live):
        _ids(owner_id)
        _check_changes(changes)
        data = _encode(changes)
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            result, basis = self._plan(owner_id, json.loads(data), live)
            if not result['errors']:
                result['token'] = uuid4().hex
                self._db.execute('INSERT INTO publication_previews VALUES (?,?,?,?)',
                                 (result['token'], owner_id, data, _encode(basis)))
            return result

    def _apply(self, owner, changes):
        versions = dict(managers={}, campaigns={})
        for mid, edit in changes['managers'].items():
            version = edit['expected_version'] + 1
            self._db.execute('''INSERT INTO published_managers VALUES (?,?,?,?)
                ON CONFLICT(owner_id, manager_id) DO UPDATE SET
                version=excluded.version, profile=excluded.profile''',
                (owner, mid, version, _encode(edit['profile'])))
            versions['managers'][mid] = version
        for cid, edit in changes['campaigns'].items():
            version = edit['expected_version'] + 1
            resolved = rebind_collection_routes(edit['blocks'], edit.get('field_mapping', {}))
            self._db.execute('''INSERT INTO published_campaigns VALUES (?,?,?,?,?,?)
                ON CONFLICT(owner_id, campaign_id) DO UPDATE SET manager_id=excluded.manager_id,
                version=excluded.version, blocks=excluded.blocks, field_mapping=excluded.field_mapping''',
                (owner, cid, edit['manager_id'], version, _encode(resolved),
                 _encode(edit.get('field_mapping', {}))))
            if resolved != edit['blocks']:
                # Normalize the matching draft in the same commit, never a
                # later edit or an unrelated draft of a low-level API caller.
                draft = self._db.execute('SELECT blocks FROM campaign_drafts WHERE owner_id=? AND campaign_id=?',
                                         (owner, cid)).fetchone()
                if draft and json.loads(draft['blocks']) == edit['blocks']:
                    self._db.execute('UPDATE campaign_drafts SET blocks=? WHERE owner_id=? AND campaign_id=?',
                                     (_encode(resolved), owner, cid))
            versions['campaigns'][cid] = version
        return versions

    def publish(self, owner_id, command_id, token, live):
        _ids(owner_id, command_id, token)
        with self._db:
            begin_write(self._db)
            receipt = self._db.execute('''SELECT token, receipt FROM publication_events
                WHERE owner_id=? AND command_id=?''', (owner_id, command_id)).fetchone()
            if receipt:
                if receipt['token'] != token:
                    return dict(status='config_rejected', versions={}, errors=[_error(None, 'command_id')])
                return json.loads(receipt['receipt'])
            proposal = self._db.execute('''SELECT changes, basis FROM publication_previews
                WHERE owner_id=? AND token=?''', (owner_id, token)).fetchone()
            if not proposal:
                return dict(status='preview_required', versions={}, errors=[_error(None, 'token')])
            changes = json.loads(proposal['changes'])
            plan, basis = self._plan(owner_id, changes, live)
            errors = plan['errors']
            review = []
            for cid, jobs in basis['jobs'].items():
                if live.get('attempts', {}).get(cid) not in (None, 'completed', 'reconciled'):
                    errors.append(_error(cid, 'attempts'))
                review.extend(job['job_id'] for job in jobs if job.get('compatible') is not True)
            result = dict(status='config_rejected', command_id=command_id, versions={}, errors=errors)
            if basis != json.loads(proposal['basis']):
                result.update(status='preview_required', errors=[_error(None, 'basis')])
            elif not errors:
                result.update(status='config_published', versions=self._apply(owner_id, changes),
                              review_jobs=review)
                self._record_kb(owner_id, live.get('kb_versions'))
            event = uuid4().hex
            stamp = datetime.now(timezone.utc).isoformat()
            self._db.execute('INSERT INTO publication_events VALUES (?,?,?,?,?,?)',
                             (owner_id, command_id, token, event, stamp, _encode(result)))
        return result

    def _record_kb(self, owner, versions):
        # Устаревший источник на другом соединении не может откатить версию.
        if isinstance(versions, dict):
            self._db.executemany('''INSERT INTO publication_kb_versions VALUES (?,?,?)
                ON CONFLICT(owner_id, resource_id) DO UPDATE SET version=excluded.version
                WHERE excluded.version > publication_kb_versions.version''',
                ((owner, key, v) for key, v in versions.items()
                 if isinstance(key, str) and type(v) is int and 0 < v < 2**63))

    def reserve(self, owner_id, campaign_id, live=None):
        # Тот же барьер записи, что у смены привязки и окончательного допуска.
        with self._db:
            begin_write(self._db)
            view = self.current(owner_id, campaign_id)
            if live is not None:
                self._record_kb(owner_id, live.get('kb_versions'))
            view['kb_versions'] = kb_pair(self._db, owner_id, view['manager_id'], campaign_id)
            rid = uuid4().hex
            self._db.execute('INSERT INTO config_reservations VALUES (?,?,?)',
                             (rid, owner_id, _encode(view)))
            return dict(view, owner_id=owner_id, reservation_id=rid)

    def confirm(self, reservation, live):
        retry = dict(status='recheck_required')
        with self._db:
            begin_write(self._db)
            owner = reservation.get('owner_id')
            rid = reservation.get('reservation_id')
            row = self._db.execute('''SELECT body FROM config_reservations
                WHERE owner_id=? AND reservation_id=?''', (owner, rid)).fetchone()
            if not row:
                return retry
            self._db.execute('DELETE FROM config_reservations WHERE reservation_id=?', (rid,))
            view = json.loads(row['body'])
            reserved = view.pop('kb_versions', None)
            if isinstance(live, dict):
                self._record_kb(owner, live.get('kb_versions'))
            if check_publication(self._db, owner, view, reserved, live):
                return retry
            snapshot = dict(view, snapshot_id=uuid4().hex, kb_versions=reserved)
            self._db.execute('INSERT INTO config_snapshots VALUES (?,?,?)',
                             (snapshot['snapshot_id'], owner, _encode(snapshot)))
            return snapshot

    def snapshot(self, owner_id, snapshot_id):
        row = self._db.execute('''SELECT body FROM config_snapshots
            WHERE owner_id=? AND snapshot_id=?''', _ids(owner_id, snapshot_id)).fetchone()
        if row is None:
            raise KeyError(snapshot_id)
        return json.loads(row['body'])
