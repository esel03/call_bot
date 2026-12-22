"""Проверка таблиц, подтверждение импорта и выборка без захвата номера."""

import csv
import json
import re
from decimal import Decimal
from hashlib import sha256
from collections import Counter
from io import StringIO
from uuid import uuid4

from .commands import blocked, contact, utc
from .delivery import resolve_timezone
from .phones import normalize_phone
from .registry import attach_in_transaction
from .schema import _valid_scalar, validate_schema, validate_card
from .storage import begin_write, connect


_DETAILS = ('enterprise', 'timezone')
_CORE = {'phone', 'phone_e164', *_DETAILS}


def _scalars(schema):
    return {f['key']: f for f in schema['fields'] if f['key'] not in _CORE and f['type'] != 'array<object>'}


def _contract(schema):
    # Labels and dialogue wording may change without reinterpreting a CSV column.
    fields = {f['key']: [f['type'], f.get('unit'), f.get('options'), bool(f.get('required_before_call'))]
              for f in schema['fields'] if f['type'] != 'array<object>'}
    return sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _convert(field, text):
    value = text
    if field['type'] == 'number':
        if not re.fullmatch(r'-?[0-9]+(?:[.,][0-9]+)?', text):
            raise ValueError('Ожидается число')
        number = Decimal(text.replace(',', '.'))
        value = int(number) if number == number.to_integral_value() else float(number)
        if Decimal(str(value)) != number:
            raise ValueError('Число не сохраняется без потери точности')
    elif field['type'] == 'boolean':
        values = {'да': True, 'нет': False, 'true': True, 'false': False, '1': True, '0': False}
        if text.casefold() not in values:
            raise ValueError('Укажите да, нет, true, false, 1 или 0')
        value = values[text.casefold()]
    if not _valid_scalar(field, value):
        raise ValueError('Укажите дату и время ISO с часовым поясом' if field['type'] == 'datetime'
                         else 'Значение вне опубликованного списка')
    return value


def imported_index(db, owner, campaign, schema=None, contact_id=None):
    """Confirmed import receipts are the durable store. Read them once per operation."""
    specs = _scalars(schema) if schema is not None else None
    index = {}
    if specs == {}:
        return index
    for raw, in db.execute('''SELECT r.value FROM import_previews p JOIN import_events e USING(import_id)
            JOIN json_each(e.receipt,'$.rows') r
            WHERE p.owner_id=? AND p.campaign_id=? AND e.kind='import_applied'
            AND json_extract(e.receipt,'$.import_id')=p.import_id
            AND json_extract(r.value,'$.status')='accepted'
            AND json_type(r.value,'$.fields')='object'
            AND (? IS NULL OR json_extract(r.value,'$.contact_id')=?)
            ORDER BY e.rowid,r.key''', (owner, campaign, contact_id, contact_id)):
        entry = json.loads(raw)
        values = index.setdefault(entry['contact_id'], {})
        for key, value in entry['fields'].items():
            if specs is not None and (key not in specs or specs[key]['type'] != entry.get('field_types', {}).get(key)
                    or not _valid_scalar(specs[key], value)
                    or specs[key].get('unit') != entry.get('field_units', {}).get(key)):
                continue
            values.setdefault(key, value)
    return index


def imported_fields(db, owner, campaign, contact_id, schema=None):
    return imported_index(db, owner, campaign, schema, contact_id).get(contact_id, {})


def initial_fields(schema, row, values):
    base = dict(phone=row['phone_e164'], phone_e164=row['phone_e164'],
                enterprise=row['enterprise'], timezone=row['timezone'])
    return {field['key']: base.get(field['key'], values.get(field['key']))
            for field in schema['fields'] if field['type'] != 'array<object>'
            and (field['key'] in base or field['key'] in values)}


def _scope(actor):
    if not isinstance(actor, dict):
        raise PermissionError('Нет доступа')
    scope = actor.get('owner_id'), actor.get('campaign_id')
    if not all(isinstance(value, str) and value.strip() for value in scope):
        raise PermissionError('Нет доступа')
    return scope


def _counts(rows):
    counts = Counter(row['status'] for row in rows)
    return dict(accepted=counts['accepted'], duplicates=counts['duplicate'], errors=counts['error'])


def _effective_details(row, card):
    fixed = {key: row[key] or (card[key] if card else None) for key in _DETAILS}
    fixed['fields'] = {**(card or {}).get('fields', {}), **row.get('fields', {})}
    return fixed


def _check_details(row, previous):
    for key in _DETAILS:
        old = (previous[key] or '').strip()
        if old and row[key] and old != row[key]:
            row['errors'][key] = 'Конфликт реквизитов: требуется сверка'
            row['status'] = 'error'
    for key, value in row.get('fields', {}).items():
        old = previous.get('fields', {}).get(key)
        if old is not None and (type(old) is not type(value) or old != value):
            row['errors'][key] = 'Конфликт реквизитов: требуется сверка'
            row['status'] = 'error'


def _check_duplicate(row, seen):
    phone = row['phone']
    _check_details(row, seen[phone])
    if not row['errors']:
        row['status'] = 'duplicate'
        seen[phone] = _effective_details(row, seen[phone])


def _parse(source, text, mapping, required, specs, require_zone):
    if source not in ('csv', 'paste') or not isinstance(text, str):
        raise ValueError('Ожидается CSV или вставка таблицы')
    reader = csv.reader(StringIO(text.removeprefix('\ufeff'), newline=''), strict=True,
                        delimiter=',' if source == 'csv' else '\t')
    headers = next(reader, [])
    if (not isinstance(mapping, dict) or 'phone' not in mapping
            or set(mapping) - {'phone', *_DETAILS, *specs}
            or not all(isinstance(h, str) and h.strip() and headers.count(h) == 1
                       for h in mapping.values())
            or len(set(mapping.values())) != len(mapping)):
        raise ValueError('Неверное сопоставление столбцов')
    columns = {key: headers.index(h) for key, h in mapping.items()}
    for number, cells in enumerate(reader, 2):
        errors = {}
        row = dict(row_number=number, enterprise=None, timezone=None, errors=errors)
        values = {}
        for key, index in columns.items():
            text = (cells[index].strip() or None) if index < len(cells) else None
            if key not in specs:
                row[key] = text
            elif text is not None:
                try:
                    values[key] = _convert(specs[key], text)
                except (ValueError, OverflowError) as exc:
                    errors[key] = str(exc)
        if specs:
            row['fields'] = values
            row['field_types'] = {k: specs[k]['type'] for k in values}
            row['field_units'] = {k: specs[k]['unit'] for k in values if specs[k].get('unit')}
        for key, field in specs.items():
            if field.get('required_before_call') and key not in values:
                errors.setdefault(key, 'Обязательное поле до звонка')
        if len(cells) > len(headers):
            errors['row'] = 'Лишние столбцы'
        try:
            row['phone'] = normalize_phone(row['phone'])
        except ValueError as exc:
            errors['phone'] = str(exc)
        if required and not row['enterprise']:
            errors['enterprise'] = 'Укажите предприятие'
        if require_zone and not row['timezone']:
            errors['timezone'] = 'Укажите часовой пояс'
        if row['timezone']:
            try:
                resolve_timezone(row['timezone'], None)
            except ValueError as exc:
                errors['timezone'] = str(exc)
        row['status'] = 'error' if errors else 'accepted'
        yield row


class ImportStore:
    def __init__(self, path, clock):
        self._db = connect(path)
        self._clock = clock

    def close(self):
        self._db.close()

    def preview_import(self, actor, source, text, mapping, schema):
        owner, campaign = _scope(actor)
        validate_schema(schema)
        required = any(f['key'] == 'enterprise' and f.get('required_before_call')
                       for f in schema['fields'])
        try:
            require_zone = any(f['key'] == 'timezone' and f.get('required_before_call') for f in schema['fields'])
            rows = list(_parse(source, text, mapping, required, _scalars(schema), require_zone))
        except csv.Error as exc:
            raise ValueError('Некорректный формат таблицы') from exc
        seen = {}
        imported = imported_index(self._db, owner, campaign, schema)
        for row in rows:
            if row['errors']:
                continue
            phone = row['phone']
            if phone in seen:
                _check_duplicate(row, seen)
                continue
            card = self._db.execute('''SELECT contact_id, enterprise, timezone FROM campaign_contacts
                JOIN recipients USING(recipient_id)
                WHERE owner_id=? AND campaign_id=? AND phone_e164=?''',
                (owner, campaign, phone)).fetchone()
            if card:
                card = dict(card, fields=imported.get(card['contact_id'], {}))
                _check_details(row, card)
            if not row['errors']:
                seen[phone] = _effective_details(row, card)

        key = uuid4().hex
        stored = [dict(rows[0], import_contract=_contract(schema)), *rows[1:]] if rows else []
        with self._db as db:
            db.execute('''INSERT INTO import_previews
                (import_id, owner_id, campaign_id, source, enterprise_required, rows_json)
                VALUES (?, ?, ?, ?, ?, ?)''', (key, owner, campaign, source, required, json.dumps(stored)))
        return dict(import_id=key, rows=rows, **_counts(rows))

    def commit_import(self, actor, import_id):
        owner, campaign = _scope(actor)
        if not isinstance(import_id, str) or not import_id.strip():
            raise ValueError('import_id')
        with self._db as db:
            begin_write(db)
            preview = db.execute('''SELECT p.*, e.receipt FROM import_previews p
                LEFT JOIN import_events e USING(import_id)
                WHERE owner_id=? AND campaign_id=? AND import_id=?''',
                (owner, campaign, import_id)).fetchone()
            if preview is None:
                raise PermissionError('Нет доступа')
            if preview['receipt'] is not None:
                return json.loads(preview['receipt'])

            rows = json.loads(preview['rows_json'])
            contract = rows[0].pop('import_contract', None) if rows else None
            published = db.execute('SELECT blocks FROM published_campaigns WHERE owner_id=? AND campaign_id=?',
                                   (owner, campaign)).fetchone()
            schema = json.loads(published[0])['schema'] if published else None
            if schema and contract and contract != _contract(schema):
                raise ValueError('Изменилась схема кампании. Повторите предпросмотр импорта')
            ids = []
            seen = {}
            imported = imported_index(db, owner, campaign, schema)
            for row in rows:
                if row['status'] == 'error':
                    continue
                phone = row['phone']
                if row['status'] == 'duplicate':
                    _check_duplicate(row, seen)
                    continue
                recipient_id, cid, created = attach_in_transaction(db, owner, campaign, phone)
                card = db.execute('SELECT enterprise, timezone FROM campaign_contacts WHERE contact_id=?',
                                  (cid,)).fetchone()
                card = dict(card, fields=imported.get(cid, {}))
                _check_details(row, card)
                if row['errors']:
                    seen[phone] = card
                    continue
                seen[phone] = _effective_details(row, card)
                values = tuple(seen[phone][k] for k in _DETAILS)
                if values != tuple(card[k] for k in _DETAILS) or seen[phone]['fields'] != card['fields']:
                    db.execute('''UPDATE campaign_contacts SET enterprise=?, timezone=?,
                                  version=version+? WHERE contact_id=?''', (*values, int(not created), cid))
                    if not created:
                        # Смена реквизитов не меняет захват ожидающего запрета.
                        db.execute('''UPDATE release_holds SET local_version_steps=local_version_steps+1
                                      WHERE recipient_id=? AND contact_id=?''', (recipient_id, cid))
                row['contact_id'] = cid
                ids.append(cid)

            receipt = dict(import_id=import_id, source=preview['source'], contact_ids=ids,
                           rows=rows, **_counts(rows))
            db.execute('''INSERT INTO import_events (import_id, kind, applied_at, receipt)
                          VALUES (?, 'import_applied', ?, ?)''',
                       (import_id, utc(self._clock()), json.dumps(receipt)))
            return receipt

    def select_contacts(self, actor, run_id, contact_ids):
        owner, campaign = _scope(actor)
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError('run_id')
        if not isinstance(contact_ids, (list, tuple)):
            raise ValueError('contact_ids')
        results = []
        with self._db as db:
            begin_write(db)
            # Только подтверждённая схема; запоздалая квитанция не меняет более новую.
            policy = db.execute('''SELECT enterprise_required FROM import_previews
                JOIN import_events USING(import_id) WHERE owner_id=? AND campaign_id=?
                ORDER BY sequence DESC LIMIT 1''', (owner, campaign)).fetchone()
            published = db.execute('SELECT blocks FROM published_campaigns WHERE owner_id=? AND campaign_id=?',
                                   (owner, campaign)).fetchone()
            schema = json.loads(published[0])['schema'] if published else None
            extras = imported_index(db, owner, campaign, schema) if schema else {}
            for cid in contact_ids:
                scope = dict(owner_id=owner, campaign_id=campaign, contact_id=cid)
                card = contact(db, actor, scope)
                if card is None:
                    raise PermissionError('Нет доступа')
                plan = db.execute('SELECT run_id, job_id FROM active_plans WHERE contact_id=?',
                                  (cid,)).fetchone()
                if blocked(card):
                    results.append(dict(contact_id=cid, status='held', reason='blocked'))
                elif plan:
                    results.append(dict(contact_id=cid, status='already_active',
                                        message='Уже в работе', **plan))
                elif schema and not validate_card(schema, initial_fields(schema, card, extras.get(cid, {})))['can_call']:
                    results.append(dict(contact_id=cid, status='held', message='Не заполнены обязательные поля до звонка'))
                elif not schema and (policy is None or policy[0]) and not (card['enterprise'] or '').strip():
                    results.append(dict(contact_id=cid, status='held', message='Укажите предприятие'))
                else:
                    job = uuid4().hex
                    db.execute('INSERT INTO active_plans (contact_id, run_id, job_id) VALUES (?, ?, ?)',
                               (cid, run_id, job))
                    results.append(dict(contact_id=cid, status='selected', run_id=run_id, job_id=job))
        return results
