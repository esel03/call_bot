"""Отдельный склад проката. Один файл = один владелец, кампания и поставка.

В наличии учитываются свободные единицы сейчас. Резерв блокирует одну
единицу на согласованное число суток; это не календарь будущих выдач.
При повторном открытии файла каталог никогда не засевается заново.
"""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4


RETRY_SECONDS = 300
ROLES = {'availability': 'read', 'reserve': 'write', 'status': 'verify', 'options': 'verify'}

_SCHEMA = '''
CREATE TABLE catalog (
    id TEXT PRIMARY KEY NOT NULL, owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
    installed_at TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1))
);
CREATE TABLE items (
    model TEXT PRIMARY KEY NOT NULL, category TEXT NOT NULL,
    initial INTEGER NOT NULL CHECK(initial >= 0), stock INTEGER NOT NULL CHECK(stock BETWEEN 0 AND initial)
);
CREATE TABLE requests (
    sequence INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
    received_at TEXT NOT NULL, decided_at TEXT NOT NULL,
    route TEXT NOT NULL, kind TEXT NOT NULL, status INTEGER NOT NULL,
    idempotency_key TEXT, resource TEXT, input_fingerprint TEXT, body_sha256 TEXT,
    inputs TEXT, result TEXT NOT NULL
);
CREATE TABLE intents (
    idempotency_key TEXT PRIMARY KEY NOT NULL, inputs TEXT NOT NULL, first_seen TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('missing','paused','conflict','confirmed')),
    verified INTEGER NOT NULL DEFAULT 0 CHECK(verified IN (0,1))
);
CREATE TABLE effects (
    external_id TEXT PRIMARY KEY NOT NULL, idempotency_key TEXT UNIQUE NOT NULL REFERENCES intents,
    request_id TEXT UNIQUE NOT NULL REFERENCES requests(request_id) DEFERRABLE INITIALLY DEFERRED,
    resource TEXT NOT NULL REFERENCES items, days INTEGER NOT NULL CHECK(days > 0),
    input_fingerprint TEXT NOT NULL, applied_at TEXT NOT NULL
);
'''


def _now():
    return datetime.now(UTC).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Повтор поля JSON')
    return obj


def _invalid(token):
    raise ValueError('Недопустимое число')


def decode(raw):
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_invalid)


def _text(value):
    return (type(value) is str and 1 <= len(value) <= 128 and value.isprintable()
            and value == value.strip())


def _rows(data):
    if (type(data) is not dict or data.keys() != {'owner_id', 'campaign_id', 'items'}
            or not _text(data['owner_id']) or not _text(data['campaign_id'])
            or type(data['items']) is not list or not 1 <= len(data['items']) <= 10000):
        raise ValueError('Нужны владелец, кампания и непустой каталог')
    seen = set()
    for row in data['items']:
        if (type(row) is not dict or row.keys() != {'model', 'category', 'stock'}
                or not _text(row['model']) or not _text(row['category'])
                or type(row['stock']) is not int or not 0 <= row['stock'] <= 2**31 - 1):
            raise ValueError('Неверные model/category/stock')
        label = ' '.join(row['model'].casefold().split())
        if label in seen:
            raise ValueError('Неоднозначная модель')
        seen.add(label)
        yield row['model'], row['category'], row['stock'], row['stock']


def _connect(path):
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=1.0)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def install(path, data):
    """Только локальная установка из данных владельца, без HTTP-импорта."""
    rows = list(_rows(data))
    path = Path(path).absolute()
    catalog_id = uuid4().hex
    path.touch(mode=0o600, exist_ok=False)
    try:
        with closing(_connect(path)) as db, db:
            db.executescript('BEGIN IMMEDIATE;\n' + _SCHEMA)
            db.execute('INSERT INTO catalog(id,owner_id,campaign_id,installed_at) VALUES(?,?,?,?)',
                       (catalog_id, data['owner_id'], data['campaign_id'], _now()))
            db.executemany('INSERT INTO items VALUES(?,?,?,?)', rows)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return catalog_id


def _validated(route, params, key):
    if type(params) is not dict:
        raise ValueError('object')
    inputs = params.copy()
    if route in ('status', 'options'):
        if key is not None:
            raise ValueError('two keys')
        key = inputs.pop('reservation_key', None)
    if not _text(inputs.get('model')):
        raise ValueError('model')
    if route == 'availability':
        if inputs.keys() != {'model'} or key is not None:
            raise ValueError('availability')
    else:
        if type(key) is not str or not re.fullmatch(r'[A-Za-z0-9._~-]{1,128}', key):
            raise ValueError('idempotency key')
        days = inputs.get('days')
        if (inputs.keys() != {'model', 'days'} or type(days) not in (int, float)
                or not 1 <= days <= 365 or days != int(days)):
            raise ValueError('whole rental days: 1..365')
    return inputs, key


class Stock:
    def __init__(self, path):
        self.path = Path(path).absolute()
        with closing(_connect(self.path)) as db:
            metadata, = db.execute('SELECT * FROM catalog')
            self.catalog_id = metadata['id']
            self.owner_id = metadata['owner_id']
            self.campaign_id = metadata['campaign_id']

    @contextmanager
    def _transaction(self, *, write=True):
        with closing(_connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            row = db.execute('SELECT paused FROM catalog WHERE id=? AND owner_id=? AND campaign_id=?',
                             (self.catalog_id, self.owner_id, self.campaign_id)).fetchone()
            if row is None:
                raise ValueError('Каталог заменён')
            yield db, bool(row['paused'])

    def pause(self, paused):
        """Оператор временно закрывает выдачу, например на инвентаризацию."""
        if type(paused) is not bool:
            raise ValueError('paused')
        with self._transaction() as (db, _):
            db.execute('UPDATE catalog SET paused=? WHERE id=?', (paused, self.catalog_id))

    def journal(self):
        """Локальный согласованный срез. Здесь нет выдуманных ID вызовов Agrobot."""
        with self._transaction(write=False) as (db, paused):
            requests = []
            for row in db.execute('SELECT * FROM requests ORDER BY sequence'):
                entry = dict(row)
                if entry['inputs'] is not None:
                    entry['inputs'] = json.loads(entry['inputs'])
                entry['result'] = json.loads(entry['result'])
                requests.append(entry)
            effects = [dict(row) for row in db.execute('SELECT * FROM effects ORDER BY rowid')]
            return dict(catalog_id=self.catalog_id, owner_id=self.owner_id, campaign_id=self.campaign_id,
                        paused=paused, requests=requests, effects=effects)

    def reject(self, code, route=None):
        # Never persist arbitrary URL, body, exception or Authorization header.
        if route not in ROLES:
            route = 'invalid'
        with self._transaction() as (db, _):
            return self._record(db, route, _now(), uuid4().hex, code, {'status': 'rejected'})

    @staticmethod
    def _record(db, route, received, rid, code, result, key=None, inputs=None, fingerprint=None, body=None):
        kind = {'reserve': 'write', 'status': 'reconcile', 'invalid': 'invalid'}.get(route, 'read')
        result = dict(result, request_id=rid)
        db.execute('''INSERT INTO requests(request_id,received_at,decided_at,route,kind,status,
                      idempotency_key,resource,input_fingerprint,body_sha256,inputs,result)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (rid, received, _now(), route, kind, code, key, inputs and inputs['model'], fingerprint,
                    sha256(body).hexdigest() if body is not None else None, _json(inputs) if inputs else None,
                    _json(result)))
        return code, result

    def request(self, route, params, *, role, key=None, allow_retry=False, body=None):
        """role и allow_retry задаёт доверенный транспорт, не входной JSON."""
        if route not in ROLES:
            return self.reject(404)
        if role != ROLES[route] or type(allow_retry) is not bool:
            return self.reject(403, route)
        received, rid = _now(), uuid4().hex
        try:
            inputs, key = _validated(route, params, key)
        except ValueError:
            return self.reject(400, route)
        # Exactly the OperationStore fingerprint: model/days, not the status lookup key.
        encoded = _json(inputs)
        fingerprint = sha256(encoded.encode('utf-8')).hexdigest()
        model = inputs['model']
        with self._transaction() as (db, paused):
            item = db.execute('SELECT * FROM items WHERE model=?', (model,)).fetchone()
            if route == 'availability':
                if not item:
                    code, result = 404, dict(status='not_found')
                elif paused:
                    code, result = 503, dict(status='paused')
                else:
                    code, result = 200, dict(status='ok', resource=model, stock=item['stock'])
            else:
                code, result = self._operation(db, route, key, inputs, encoded, fingerprint, rid,
                                               item, paused, allow_retry)
            return self._record(db, route, received, rid, code, result, key, inputs, fingerprint, body)

    @staticmethod
    def _operation(db, route, key, inputs, encoded, fingerprint, rid, item, paused, allow_retry):
        intent = db.execute('SELECT * FROM intents WHERE idempotency_key=?', (key,)).fetchone()
        if intent and intent['inputs'] != encoded:
            return 409, dict(status='key_mismatch')
        if not intent and route != 'reserve':
            # Absence alone cannot exclude an in-flight write.
            return 404, dict(status='unknown')
        if not item:
            if not intent:
                db.execute('INSERT INTO intents VALUES(?,?,?,?,0)', (key, encoded, _now(), 'missing'))
            return 404, dict(status='not_found')
        model, days = inputs['model'], inputs['days']
        proof = dict(idempotency_key=key, resource=model, input_fingerprint=fingerprint)
        if route == 'options':
            if intent['state'] != 'conflict' or not intent['verified'] or paused:
                return 409, dict(status='no_verified_conflict')
            rows = db.execute('''SELECT model FROM items WHERE category=? AND model<>? AND stock>0
                                 ORDER BY model LIMIT 10''', (item['category'], model))
            # resource binds the tool, model authorizes a change of items/<id>/model.
            options = [dict(resource=r[0], model=r[0], days=days) for r in rows]
            return 200, dict(proof, status='ok', options=options)
        if intent and intent['state'] == 'confirmed':
            effect = db.execute('SELECT external_id FROM effects WHERE idempotency_key=?', (key,)).fetchone()
            if not effect:
                return 503, dict(status='unknown')
            return 200, dict(proof, status='confirmed', external_id=effect[0])
        if route == 'status':
            if intent['state'] == 'paused' and not (allow_retry and _in_window(intent)):
                return 200, dict(proof, status='review')
            db.execute('UPDATE intents SET verified=1 WHERE idempotency_key=?', (key,))
            return 200, dict(proof, status='excluded')
        if intent:
            if intent['state'] == 'conflict':
                return 409, dict(proof, status='conflict')
            if not (allow_retry and intent['verified'] and _in_window(intent)):
                return 403, dict(status='retry_denied')
        else:
            db.execute('INSERT INTO intents VALUES(?,?,?,?,0)', (key, encoded, _now(), 'paused'))
        if paused:
            db.execute('UPDATE intents SET verified=0 WHERE idempotency_key=?', (key,))
            return 503, dict(status='paused')
        changed = db.execute('UPDATE items SET stock=stock-1 WHERE model=? AND stock>0', (model,))
        if not changed.rowcount:
            db.execute("UPDATE intents SET state='conflict', verified=0 WHERE idempotency_key=?", (key,))
            return 409, dict(proof, status='conflict')
        external_id = 'rental-' + uuid4().hex
        db.execute("UPDATE intents SET state='confirmed' WHERE idempotency_key=?", (key,))
        db.execute('INSERT INTO effects VALUES(?,?,?,?,?,?,?)',
                   (external_id, key, rid, model, int(days), fingerprint, _now()))
        return 201, dict(proof, status='confirmed', external_id=external_id)


def _in_window(intent):
    start = datetime.fromisoformat(intent['first_seen'])
    return start <= datetime.now(UTC) < start + timedelta(seconds=RETRY_SECONDS)
