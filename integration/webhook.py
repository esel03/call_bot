"""Optional, live-only post-call delivery with a durable idempotency key/outbox."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from time import time
from urllib.parse import urlsplit

import httpx

from agrobot.storage import connect, begin_write, handoff
from agrobot.tools import _validate_url
from integration.actions import encode

MAX_PAYLOAD = 64 * 1024
_SECRET_KEYS = re.compile(r'(?:password|passwd|secret|api[-_]?key|authorization|access[-_]?token|private[-_]?key)',re.I)
_SECRET_VALUE = re.compile(r'(?i)\bBearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:api[_-]?key|password)\s*[:=]\s*\S+')


def _csv(value):
    return tuple(sorted({item.strip() for item in value.split(',') if item.strip()}))


@dataclass(frozen=True, slots=True)
class WebhookConfig:
    url: str
    secret_ref: str
    allowed_hosts: tuple[str, ...]
    campaigns: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    idempotent: bool = False

    def __post_init__(self):
        _validate_url(self.url)
        if urlsplit(self.url).hostname not in self.allowed_hosts:
            raise ValueError('Webhook destination is not permitted')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', self.secret_ref):
            raise ValueError('Invalid webhook secret reference')
        if (len(self.fields)>32 or len(self.campaigns)>128 or any(not v or '/' in v or len(v)>96 for v in self.fields)
                or any(_SECRET_KEYS.search(v) for v in self.fields)):
            raise ValueError('Invalid webhook field selection')

    @classmethod
    def from_env(cls, allowed_hosts):
        if os.getenv('CALL_BOT_POSTCALL_WEBHOOK_ENABLED','false').casefold()!='true':
            return None
        return cls(url=os.environ['CALL_BOT_POSTCALL_WEBHOOK_URL'],secret_ref=os.environ['CALL_BOT_POSTCALL_WEBHOOK_SECRET_REF'],
            allowed_hosts=tuple(sorted(set(allowed_hosts))),campaigns=_csv(os.getenv('CALL_BOT_POSTCALL_WEBHOOK_CAMPAIGNS','')),
            fields=_csv(os.getenv('CALL_BOT_POSTCALL_WEBHOOK_FIELDS','')),
            idempotent=os.getenv('CALL_BOT_POSTCALL_WEBHOOK_IDEMPOTENT','false').casefold()=='true')

    @property
    def binding(self):
        return sha256(encode({'url':self.url,'secret_ref':self.secret_ref,'campaigns':sorted(set(self.campaigns)),
                              'fields':sorted(set(self.fields)),'idempotent':self.idempotent}).encode()).hexdigest()

    def secret(self):
        return os.getenv('CALL_BOT_SECRET_' + self.secret_ref.upper().replace('-','_'))


_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS integrated_webhook_bindings (
        owner_id TEXT NOT NULL, binding TEXT NOT NULL, cursor INTEGER NOT NULL,
        PRIMARY KEY(owner_id,binding))''',
    '''CREATE TABLE IF NOT EXISTS integrated_webhook_outbox (
        owner_id TEXT NOT NULL, binding TEXT NOT NULL, decision_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL, operation_key TEXT NOT NULL UNIQUE,
        payload TEXT NOT NULL, state TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, available_at REAL NOT NULL, lease_until REAL,
        last_status INTEGER, last_error TEXT,
        PRIMARY KEY(owner_id,binding,decision_id),
        FOREIGN KEY(owner_id,binding) REFERENCES integrated_webhook_bindings(owner_id,binding))''',
)


def _sensitive(value, secret):
    if isinstance(value,str):
        return bool(secret and secret in value or _SECRET_VALUE.search(value))
    if isinstance(value,list):
        return any(_sensitive(item,secret) for item in value)
    if isinstance(value,dict):
        return any(_SECRET_KEYS.search(k) or _sensitive(k,secret) or _sensitive(v,secret) for k,v in value.items())
    return False


class PostCallWebhook:
    """Poll immutable applied live results and deliver each outbox identity at most
    once without an idempotency guarantee; with the guarantee, resend only the
    exact payload and key. Never send browser-test results or invoke voice tools.
    """
    def __init__(self, path, owner_id, config, *, max_attempts=3, lease_seconds=12, clock=time):
        self.path=Path(path);self.owner=owner_id;self.config=config
        self.max_attempts=max_attempts;self.lease_seconds=lease_seconds;self.clock=clock
        if max_attempts<1 or lease_seconds<=3:
            raise ValueError('Invalid webhook recovery settings')
        if self.path.is_file():
            with closing(sqlite3.connect(self.path)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='callbot_finish'").fetchone():
                    raise ValueError('Webhook requires live registry')
        with closing(connect(self.path)) as db, handoff, db:
            begin_write(db)
            for statement in _SCHEMA:db.execute(statement)
            # Enablement applies to subsequent decisions. Existing binding
            # rows and immutable source results survive process restart.
            cursor=db.execute('SELECT coalesce(max(rowid),0) FROM post_call_results').fetchone()[0]
            db.execute('INSERT OR IGNORE INTO integrated_webhook_bindings VALUES(?,?,?)', (self.owner,config.binding,cursor))

    @classmethod
    def from_env(cls,path,owner_id,allowed_hosts=()):
        config=WebhookConfig.from_env(allowed_hosts)
        return None if config is None else cls(path,owner_id,config)

    def _payload(self,row):
        event=json.loads(row['request']);projection=json.loads(row['projection'])
        axes=event['axes']
        if (event['kind']!='result_applied' or event['decision_id']!=row['decision_id']
                or event['attempt_id']!=row['attempt_id'] or set(axes)!={'technical_status','stage','next_action','refusal_status'}):
            raise ValueError('Invalid applied result')
        payload={'schema_version':1,'kind':'business.decision','decision_id':row['decision_id'],
            'owner_id':self.owner,'campaign_id':row['campaign_id'],'attempt_id':row['attempt_id'],
            'snapshot_id':event['snapshot_id'],'card_version':row['card_version'],'axes':axes,
            'applied_at':row['occurred_at'], 'rule_id':event.get('rule_id'),'reason':event.get('reason')}
        payload['fields']={key:projection['card'][key] for key in self.config.fields if key in projection['card']}
        return payload

    def discover(self,limit=64):
        binding=self.config.binding; now=self.clock()
        with closing(connect(self.path)) as db,handoff,db:
            begin_write(db)
            cursor=db.execute('SELECT cursor FROM integrated_webhook_bindings WHERE owner_id=? AND binding=?',(self.owner,binding)).fetchone()[0]
            rows=db.execute('''SELECT p.rowid AS seq,p.decision_id,p.attempt_id,p.card_version,p.projection,
                r.campaign_id,e.request,e.occurred_at FROM post_call_results p JOIN attempt_runs r ON r.id=p.run
                JOIN attempt_events e ON e.event_id=p.event_id AND e.run=p.run AND e.attempt_id=p.attempt_id
                WHERE r.owner_id=? AND e.kind='result_applied' AND e.outcome='applied' AND p.rowid>?
                ORDER BY p.rowid LIMIT ?''',(self.owner,cursor,limit)).fetchall()
            inserted=0
            for row in rows:
                cursor=row['seq']
                if self.config.campaigns and row['campaign_id'] not in self.config.campaigns:continue
                stable=sha256(encode([self.owner,binding,row['decision_id']]).encode()).hexdigest()
                try:
                    payload=self._payload(row)
                    encoded=encode(payload)
                    if len(encoded.encode())>MAX_PAYLOAD or _sensitive(payload,self.config.secret()):
                        raise ValueError('Payload not permitted')
                    state,error='pending',None
                except (ValueError,TypeError,KeyError):
                    # No unapproved or credential-containing data reaches outbox.
                    state,error,encoded='failed','payload_not_permitted','{}'
                count=db.execute('''INSERT OR IGNORE INTO integrated_webhook_outbox(owner_id,binding,decision_id,campaign_id,
                    operation_key,payload,state,available_at,last_error) VALUES(?,?,?,?,?,?,?,?,?)''',
                    (self.owner,binding,row['decision_id'],row['campaign_id'],stable,encoded,state,now,error)).rowcount
                inserted+=count
            db.execute('UPDATE integrated_webhook_bindings SET cursor=? WHERE owner_id=? AND binding=?',(cursor,self.owner,binding))
        return inserted

    def claim(self):
        binding=self.config.binding;now=self.clock()
        with closing(connect(self.path)) as db,handoff,db:
            begin_write(db)
            # A crash while sending is ambiguous. Explicit provider idempotency
            # is required before reclaiming and retrying an expired send.
            db.execute('''UPDATE integrated_webhook_outbox SET state='unknown',lease_until=NULL,last_error='send_not_confirmed'
                WHERE owner_id=? AND binding=? AND state='processing' AND lease_until<=?
                  AND (?=0 OR attempts>=?)''',(self.owner,binding,now,int(self.config.idempotent),self.max_attempts))
            row=db.execute('''UPDATE integrated_webhook_outbox SET state='processing',generation=generation+1,
                attempts=attempts+1,lease_until=? WHERE rowid=(SELECT rowid FROM integrated_webhook_outbox
                WHERE owner_id=? AND binding=? AND attempts<? AND ((state='pending' AND available_at<=?)
                    OR (state='processing' AND lease_until<=? AND ?=1)) ORDER BY available_at,rowid LIMIT 1)
                RETURNING *''',(now+self.lease_seconds,self.owner,binding,self.max_attempts,now,now,int(self.config.idempotent))).fetchone()
        return dict(row) if row else None

    def finish(self,job,state,error=None,status=None):
        now=self.clock()
        with closing(connect(self.path)) as db,handoff,db:
            begin_write(db)
            return bool(db.execute('''UPDATE integrated_webhook_outbox SET state=?,last_error=?,last_status=?,
                lease_until=NULL,available_at=? WHERE owner_id=? AND binding=? AND decision_id=? AND generation=?
                AND state='processing' AND lease_until>?''',(state,error,status,now+min(60,5*2**job['attempts']),
                self.owner,self.config.binding,job['decision_id'],job['generation'],now)).rowcount)

    async def process_one(self):
        self.discover()
        job=self.claim()
        if job is None:return None
        status=None
        secret=self.config.secret()
        if not secret or _sensitive(json.loads(job['payload']),secret):
            return 'failed' if self.finish(job,'failed','credential_or_payload_unavailable') else 'stale'
        try:
            async with asyncio.timeout(3):
                async with httpx.AsyncClient(timeout=3,trust_env=False,follow_redirects=False) as client:
                    async with client.stream('POST',self.config.url,content=job['payload'].encode(),headers={
                            'Authorization':'Bearer '+secret,'Content-Type':'application/json','Idempotency-Key':job['operation_key']}) as response:
                        # Status is the receipt. No arbitrary response text or
                        # external credentials enter the application journal.
                        status=response.status_code
            if 200<=status<300:
                return 'sent' if self.finish(job,'sent',status=status) else 'stale'
            if status<500 and status not in (408,429):
                return 'failed' if self.finish(job,'failed','recipient_rejected',status) else 'stale'
            error='recipient_not_confirmed'
        except asyncio.CancelledError:
            # Leave the lease for explicit recovery and never reset the key.
            raise
        except (TimeoutError,httpx.HTTPError):
            error='send_not_confirmed'
        state='pending' if self.config.idempotent and job['attempts']<self.max_attempts else 'unknown'
        return state if self.finish(job,state,error,status) else 'stale'

    async def run(self,stop,poll_seconds=5):
        if poll_seconds<.25:raise ValueError('Webhook polling interval too short')
        while not stop.is_set():
            try:
                await self.process_one()
            except sqlite3.Error:
                pass
            try:
                await asyncio.wait_for(stop.wait(),timeout=poll_seconds)
            except TimeoutError:
                pass
