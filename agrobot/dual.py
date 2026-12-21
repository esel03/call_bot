"""Opt-in second circuit. The host grants an upper bound, the owner can narrow it.
Only technical metadata goes to dual_audit. Payloads never go to logs.
"""
from contextlib import closing, nullcontext
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import os
from threading import RLock, Timer
from time import time, monotonic, sleep
from math import isfinite
from uuid import uuid4

from .data_policy import dual_field, dual_project
from .storage import handoff

TIMEOUT = {'profile_draft': 20, 'call_plan': 5, 'turn_review': 2, 'call_review': 15}
_RESULTS = {'profile_draft': {'role', 'style', 'instructions', 'rules', 'conflicts', 'examples'},
            'call_plan': {'questions', 'branches'}, 'turn_review': {'actions'}, 'call_review': {'decisions'}}
_FORMAT = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS dual_access(
 owner TEXT, campaign TEXT, purpose TEXT, version INTEGER NOT NULL, enabled INTEGER,
 allowed TEXT NOT NULL, PRIMARY KEY(owner,campaign,purpose));
CREATE TABLE IF NOT EXISTS dual_jobs(
 owner TEXT NOT NULL, job TEXT NOT NULL, purpose TEXT NOT NULL, campaign TEXT NOT NULL,
 policy TEXT NOT NULL, binding TEXT NOT NULL, digest TEXT NOT NULL, request_alias TEXT NOT NULL,
 state TEXT NOT NULL, started REAL NOT NULL, deadline REAL NOT NULL, expires REAL NOT NULL,
 result TEXT, PRIMARY KEY(owner,job));
CREATE TABLE IF NOT EXISTS dual_audit(
 id INTEGER PRIMARY KEY, owner TEXT NOT NULL, campaign TEXT NOT NULL, purpose TEXT NOT NULL,
 policy TEXT NOT NULL, job TEXT NOT NULL, stamp REAL NOT NULL, state TEXT NOT NULL, sent INTEGER,
 duration_ms INTEGER, usage TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS dual_limits ON dual_audit(owner,purpose,stamp);
CREATE TABLE IF NOT EXISTS dual_snapshots(
 owner TEXT, campaign TEXT, attempt TEXT, contact TEXT, scope TEXT NOT NULL,
 snapshot TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(owner,campaign,attempt));
CREATE TABLE IF NOT EXISTS dual_outcomes(
 owner TEXT, campaign TEXT, attempt TEXT, packet TEXT, decision TEXT NOT NULL,
 report TEXT NOT NULL, PRIMARY KEY(owner,campaign,attempt), UNIQUE(owner,decision));
CREATE TABLE IF NOT EXISTS dual_annotations(
 owner TEXT, decision TEXT, version INTEGER, author TEXT NOT NULL, reason TEXT NOT NULL,
 field TEXT NOT NULL, item TEXT, disposition TEXT NOT NULL, stamp REAL NOT NULL,
 PRIMARY KEY(owner,decision,version));
"""


def _worker(pid):
    """Linux instance evidence for a request left pending by an abrupt exit.
    Unknown hosts and restricted procfs never authorize a second worker.
    """
    if type(pid) is not int or pid <= 0 or not Path('/proc/self/stat').is_file():
        return None
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        record = Path('/proc',str(pid),'stat')
        try:
            fields = record.read_text().rsplit(')',1)[1].split()
        except ProcessLookupError:
            return False
        except FileNotFoundError:
            return False if not Path('/proc',str(pid)).exists() else None
        return False if fields[0] == 'Z' else dict(pid=pid, boot=boot, start=fields[19])
    except (OSError,ValueError,IndexError):
        return None


def _abandoned(row):
    saved = json.loads(row['binding']).get('_worker')
    if not isinstance(saved,dict):
        return False
    current = _worker(saved.get('pid'))
    return current is not None and current != saved


class DualError(ValueError):
    """Stable public code. Never propagate a provider response or transport exception."""


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return sha256(encode(value).encode()).hexdigest()


def read_envelope(message, operation, alias, validate):
    if type(message) is not dict or set(message) != {'schema_version', 'operation', 'request_alias', 'result'}:
        raise DualError('wrong_envelope')
    if message['request_alias'] != alias:
        raise DualError('alias_mismatch')
    if (message['operation'] != operation
            or type(message['schema_version']) is not int or message['schema_version'] != _FORMAT):
        raise DualError('wrong_envelope')
    result = message['result']
    if type(result) is not dict or set(result) != _RESULTS[operation] or len(encode(result)) > 32768:
        raise DualError('wrong_result')
    clean = validate(result)
    if type(clean) is not dict or len(encode(clean)) > 65536:
        raise DualError('invalid_proposal')
    return clean


def _access(config, owner, operation, campaign):
    mode = config.get('mode', 'LOCAL_ONLY')
    if mode == 'LOCAL_ONLY' or operation not in TIMEOUT:
        return None
    if mode not in ('CLOUD_SYNTHETIC', 'CLOUD_AUTHORIZED') or config.get('owner') != owner:
        return None
    if mode == 'CLOUD_SYNTHETIC' and config.get('synthetic') is not True:
        return None
    if mode == 'CLOUD_AUTHORIZED' and config.get('approved') is not True:
        return None
    rule = config.get('operations', {}).get(operation)
    if not isinstance(rule, dict) or rule.get('enabled') is not True or rule.get('recipient') != 'deepseek':
        return None
    purpose = operation == 'profile_draft'
    if purpose != (campaign == ''):
        return None
    local = rule if purpose else config.get('campaigns', {}).get(campaign, {}).get(operation)
    if not isinstance(local, dict) or local.get('enabled') is not True:
        return None
    for part in (rule, local):
        if (type(part.get('fields')) is not list or not all(dual_field(k) for k in part['fields'])
                or any(type(part.get(k, False)) is not bool for k in ('required', 'shadow'))):
            return None
    fields = sorted(set(rule['fields']) & set(local['fields']))
    if not fields or purpose and set(fields) - {'description', 'role', 'language', 'style'}:
        return None
    limit, keep, timeout = rule.get('limit'), rule.get('retention_hours'), rule.get('timeout', TIMEOUT[operation])
    if (type(limit) is not int or not 1 <= limit <= 10000 or type(keep) is not int or not 1 <= keep <= 720
            or type(timeout) not in (int, float) or not .001 <= timeout <= 60):
        return None
    return dict(mode=mode, recipient='deepseek', enabled=True, fields=fields,
                shadow=rule.get('shadow', False) or local.get('shadow', False),
                required=rule.get('required', False) or local.get('required', False),
                timeout=min(timeout, TIMEOUT[operation]), limit=limit, retention_hours=keep)


class Dual:
    def __init__(self, path, owner, *, config=None, broker=None, transport=None):
        self.path, self.owner = Path(path).resolve(), owner
        self._config = deepcopy(config or {})
        self._key = self._config.pop('api_key', None)
        self._broker = broker
        self._transport = transport
        if transport is not None and (broker is not None or self._key or not callable(transport)):
            raise ValueError('isolated transport only')
        if broker is not None and self._key:
            raise ValueError('ambiguous provider')
        self._lock, self._active = RLock(), {}
        with closing(self.connect()) as db, db:
            db.executescript(_SCHEMA)
            self._expire(db)

    def _expire(self, db):
        now = time()
        db.execute("UPDATE dual_jobs SET result=NULL,state='expired' WHERE owner=? AND expires<=? AND result IS NOT NULL",
                   (self.owner, now))
        db.execute("UPDATE dual_jobs SET state='deadline' WHERE owner=? AND state IN ('pending','interrupted') AND deadline<=?",
                   (self.owner, now))
        db.execute("DELETE FROM dual_audit WHERE owner=? AND stamp<?", (self.owner, now - 30*86400))
        # Keep a digest tombstone so a replay cannot create a fresh remote job.
        db.execute("UPDATE dual_jobs SET binding='{}' WHERE owner=? AND expires<=? AND binding!='{}'", (self.owner, now))

    def cleanup(self):
        with closing(self.connect()) as db, db:
            self._expire(db)

    def _identity(self, operation, scope, event, version, binding):
        parts = [self.owner, operation, scope, event, version]
        if binding is not None:
            if (type(binding) is not dict or not 1 <= len(binding) <= 24
                    or any(type(k) is not str or not k.isidentifier() or len(k) > 48
                           or type(v) not in (str,int) or not str(v).strip() or len(str(v)) > 512
                           for k,v in binding.items())):
                raise DualError('invalid_binding')
            parts.append(binding)
        return digest(parts)

    def cancel(self, operation, *, scope, event, version, binding=None):
        job = self._identity(operation, scope, event, version, binding)
        with handoff, self._lock, closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT request_alias FROM dual_jobs WHERE owner=? AND job=? AND state IN ('pending','done')",
                             (self.owner, job)).fetchone()
            if not row:
                return False
            db.execute("UPDATE dual_jobs SET state='cancelled',result=NULL WHERE owner=? AND job=?", (self.owner, job))
            active = self._active.get(row[0])
            if active:
                active[2].cancel()
            return True

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        return db

    def options(self, operation, campaign='', *, db=None):
        off = dict(enabled=False, fields=[], shadow=False, required=False, mode='LOCAL_ONLY',
                   revision='off', timeout=TIMEOUT.get(operation, 0), available=False)
        try:
            upper = _access(self._config, self.owner, operation, campaign)
            if not upper:
                return off
            with closing(self.connect()) if db is None else nullcontext(db) as reader:
                row = reader.execute('SELECT version,enabled,allowed FROM dual_access WHERE owner=? AND campaign=? AND purpose=?',
                                     (self.owner, campaign, operation)).fetchone()
            version = 0
            if row:
                version, enabled, allowed = row
                upper['fields'] = sorted(set(upper['fields']) & set(json.loads(allowed)))
                upper['enabled'] = bool(enabled and upper['fields'])
            upper['available'] = True
            upper['revision'] = digest([_FORMAT, self.owner, campaign, operation, version, upper,
                                        self._config.get('version'), self._config.get('vocabulary', [])])
            return upper
        except (ValueError, KeyError, TypeError, AttributeError):
            return off

    def current(self, operation, campaign, revision, *, db=None):
        opts = self.options(operation, campaign, db=db)
        return opts['enabled'] and opts['revision'] == revision

    def restrict(self, operation, campaign, *, revision, enabled, fields=None):
        key = (self.owner, campaign, operation)
        with handoff, self._lock, closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            opts = self.options(operation, campaign, db=db)
            rule = _access(self._config, self.owner, operation, campaign)
            if not rule or opts['revision'] != revision or type(enabled) is not bool:
                raise DualError('policy_changed')
            allowed = opts['fields'] if fields is None else fields
            if (not isinstance(allowed, list) or not all(k in rule['fields'] for k in allowed)
                    or enabled and not allowed):
                raise DualError('permission_denied')
            db.execute('''INSERT INTO dual_access VALUES(?,?,?,1,?,?) ON CONFLICT(owner,campaign,purpose)
                          DO UPDATE SET enabled=excluded.enabled,allowed=excluded.allowed,version=version+1''',
                       (*key, int(enabled), encode(allowed)))
            db.execute("""UPDATE dual_jobs SET state='revoked', result=NULL WHERE owner=? AND campaign=?
                       AND purpose=? AND state IN ('pending','done')""", key)
            for op, cid, control in tuple(self._active.values()):
                if (op, cid) == (operation, campaign):
                    control.cancel()
        from .speed_settings import notify
        notify(self, campaign)
        return self.options(operation, campaign)

    def rollback(self):
        for op in TIMEOUT:
            for cid in ([''] if op == 'profile_draft' else self._config.get('campaigns', {})):
                opts = self.options(op, cid)
                if opts['enabled']:
                    self.restrict(op, cid, revision=opts['revision'], enabled=False)

    def _audit(self, db, campaign, op, rev, job, reason, start, usage=None, sent=0):
        db.execute('''INSERT INTO dual_audit(owner,campaign,purpose,policy,job,stamp,state,sent,duration_ms,usage)
                      VALUES(?,?,?,?,?,?,?,?,?,?)''', (self.owner, campaign, op, rev, job, time(), reason,
                                                    sent, round((monotonic()-start)*1000), encode(usage or {})))

    def _join_review(self, campaign, job, revision, fingerprint, started, deadline, check):
        """A parallel finalizer may consume the same verified result. Never hold a writer while waiting."""
        with closing(self.connect()) as db:
            db.execute('PRAGMA busy_timeout=100')
            while monotonic() < deadline:
                check()
                if not self.current('call_review', campaign, revision, db=db):
                    raise DualError('revoked')
                row = db.execute('SELECT * FROM dual_jobs WHERE owner=? AND job=?', (self.owner,job)).fetchone()
                if not row or row['policy'] != revision or row['digest'] != fingerprint:
                    raise DualError('stale_input')
                if row['state'] == 'done' and row['result'] and row['expires'] > time():
                    with db:
                        self._audit(db,campaign,'call_review',revision,job,'joined',started)
                    return json.loads(row['result'])
                if row['state'] != 'pending':
                    raise DualError(row['state'] if row['state'] in (
                        'cancelled','revoked','deadline','bad_response','provider_failure','no_key') else 'already_closed')
                remaining = min(deadline - monotonic(), row['deadline'] - time())
                if remaining <= 0:
                    break
                sleep(min(.02,remaining))
        raise DualError('deadline')

    def request(self, operation, *, scope, event, version, payload, instruction, validate,
                binding=None, deadline=None, still_valid=None):
        started = monotonic()
        if deadline is not None and (type(deadline) not in (int,float) or not isfinite(deadline)):
            raise DualError('invalid_deadline')
        def check():
            if monotonic() >= deadline:
                raise DualError('deadline')
            valid = still_valid is None or still_valid() is True
            if monotonic() >= deadline:
                raise DualError('deadline')
            if not valid:
                raise DualError('cancelled')
        profile = operation == 'profile_draft'
        keys = {'manager', 'profile'} if profile else {'campaign', 'attempt', 'contact', 'profile', 'plan', 'card'}
        if (operation not in TIMEOUT or type(scope) is not dict or set(scope) != keys
                or any(type(v) not in (str, int) or not str(v).strip() or len(str(v)) > 512
                       for v in [event, version, *scope.values()])):
            raise DualError('invalid_binding')
        campaign = scope.get('campaign', '')
        opts = self.options(operation, campaign)
        rev = opts['revision']
        job = self._identity(operation, scope, event, version, binding)
        deadline = min(deadline if deadline is not None else float('inf'), started + opts['timeout'])
        alias = 'r' + uuid4().hex[:12]
        claimed, control, status = False, None, 'invalid_input'
        try:
            if not opts['enabled']:
                raise DualError('access_closed')
            check()
            status = 'export_denied'
            clean = dual_project(operation, payload, opts, self._config.get('vocabulary', ()))
            # The event, version and binding are local. Only the opaque request alias crosses the network.
            fingerprint = digest([clean, instruction])
            with closing(self.connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                if not self.current(operation, campaign, rev, db=db):
                    raise DualError('revoked')
                self._expire(db)
                check()
                prior = db.execute('SELECT * FROM dual_jobs WHERE owner=? AND job=?', (self.owner, job)).fetchone()
                if prior:
                    if prior['policy'] != rev or prior['digest'] != fingerprint:
                        raise DualError('stale_input')
                    if prior['state'] == 'done' and prior['expires'] >= time() and prior['result']:
                        self._audit(db, campaign, operation, rev, job, 'cached', started)
                        return json.loads(prior['result'])
                    resume = (operation == 'call_review' and prior['state'] == 'pending'
                              and _abandoned(prior))
                    if prior['state'] == 'pending' and not resume:
                        raise DualError('pending')
                    if not resume and (prior['state'] != 'interrupted' or operation != 'call_review'):
                        raise DualError('deadline' if prior['state'] == 'deadline' else 'already_closed')
                    deadline = min(deadline, monotonic() + prior['deadline'] - time())
                    db.execute('DELETE FROM dual_jobs WHERE owner=? AND job=?', (self.owner, job))
                now = time()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise DualError('deadline')
                address = dict(scope) if binding is None else dict(scope, binding=binding)
                if operation == 'call_review':
                    address['_worker'] = _worker(os.getpid())
                db.execute('INSERT INTO dual_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL)',
                           (self.owner, job, operation, campaign, rev, encode(address), fingerprint, alias,
                            'pending', now, now+remaining, now+opts['retention_hours']*3600))
            claimed = True
            if not self._key and self._broker is None and self._transport is None:
                raise DualError('no_key')
            from .deepseek import CheckTransport, DeepSeekClient

            def before_send():
                with self._lock, closing(self.connect()) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    if not self.current(operation, campaign, rev, db=db):
                        raise DualError('revoked')
                    check()
                    if not db.execute("SELECT 1 FROM dual_jobs WHERE owner=? AND job=? AND state='pending' AND request_alias=?",
                                      (self.owner,job,alias)).fetchone():
                        raise DualError('cancelled')
                    if db.execute('''SELECT count(*) FROM dual_audit WHERE owner=? AND purpose=?
                                     AND sent=1 AND stamp>?''', (self.owner, operation, time()-86400)).fetchone()[0] >= opts['limit']:
                        raise DualError('budget')
                    control.remaining()
                    self._audit(db, campaign, operation, rev, job, 'sent', started, sent=1)

            control = CheckTransport(deadline, before_send)
            with self._lock:
                self._active[alias] = (operation, campaign, control)
            timer = Timer(control.remaining(), control.cancel)
            timer.daemon = True
            timer.start()
            try:
                status = 'provider_failure'
                envelope = dict(operation=operation, schema_version=_FORMAT, request_alias=alias, data=clean)
                check()
                if self._transport is not None:
                    control.authorize()
                    message = self._transport(envelope, instruction, control=control)
                elif self._broker is not None:
                    from .dual_broker import exchange
                    message = exchange(self._broker, control, envelope)
                else:
                    client = DeepSeekClient('https://api.deepseek.com/chat/completions', self._key, timeout=opts['timeout'])
                    message = client.request_dual(envelope, instruction, control=control)
                status = 'bad_response'
                result = read_envelope(message, operation, alias, validate)
                control.remaining()
            finally:
                timer.cancel()
            with closing(self.connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                if not self.current(operation, campaign, rev, db=db):
                    raise DualError('revoked')
                control.remaining()
                check()
                changed = db.execute("""UPDATE dual_jobs SET state='done',result=? WHERE owner=? AND job=?
                                     AND state='pending' AND request_alias=?""", (encode(result), self.owner, job, alias))
                if not changed.rowcount:
                    raise DualError('superseded')
                self._audit(db, campaign, operation, rev, job, 'done', started, getattr(control, 'usage', {}))
            return result
        except Exception as exc:
            if isinstance(exc, DualError):
                status = str(exc)
            elif monotonic() >= deadline or isinstance(exc, TimeoutError):
                status = 'deadline'
            if status == 'pending' and operation == 'call_review' and not claimed:
                try:
                    return self._join_review(campaign, job, rev, fingerprint, started, deadline, check)
                except DualError as failure:
                    status = str(failure)
            if control is not None and not self.current(operation, campaign, rev):
                status = 'revoked'
            with closing(self.connect()) as db, db:
                if claimed:
                    row = db.execute("SELECT state FROM dual_jobs WHERE owner=? AND job=? AND request_alias=?",
                                     (self.owner, job, alias)).fetchone()
                    if row and row[0] in ('cancelled', 'deadline', 'revoked'):
                        status = row[0]
                    db.execute("""UPDATE dual_jobs SET state=? WHERE owner=? AND job=? AND request_alias=?
                                AND state='pending'""", (status, self.owner, job, alias))
                self._audit(db, campaign, operation, rev, job, status, started, getattr(control, 'usage', {}))
            raise DualError(status) from None
        finally:
            with self._lock:
                self._active.pop(alias, None)
