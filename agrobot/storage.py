"""Версионное открытие локального реестра."""

import sqlite3
from threading import Lock, RLock

from .phones import normalize_phone


# Первый переход в WAL может вернуть SQLITE_BUSY без ожидания.
_wal_lock = Lock()

# Один процесс, один писатель WAL. Продлеваем порядок начала записей
# через commit намерения до непосредственной передачи, но не до ответа.
handoff = RLock()


def begin_write(db):
    with handoff:
        db.execute('BEGIN IMMEDIATE')

_MIGRATIONS = (
    (
        '''CREATE TABLE IF NOT EXISTS recipients (
            recipient_id INTEGER PRIMARY KEY,
            owner_id TEXT NOT NULL,
            phone_e164 TEXT NOT NULL,
            banned INTEGER NOT NULL DEFAULT 0,
            hold_until TEXT,
            claim_version INTEGER NOT NULL DEFAULT 0,
            spent INTEGER NOT NULL DEFAULT 0,
            history TEXT NOT NULL DEFAULT '',
            UNIQUE (owner_id, phone_e164)
        )''',
        '''CREATE TABLE IF NOT EXISTS campaign_contacts (
            contact_id INTEGER PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            recipient_id INTEGER NOT NULL REFERENCES recipients(recipient_id),
            non_target INTEGER NOT NULL DEFAULT 0,
            UNIQUE (campaign_id, recipient_id)
        )''',
    ),
    (
        'ALTER TABLE recipients ADD COLUMN holder INTEGER REFERENCES campaign_contacts(contact_id)',
        'ALTER TABLE recipients ADD COLUMN last_ended_at TEXT',
        'ALTER TABLE campaign_contacts ADD COLUMN version INTEGER NOT NULL DEFAULT 0',
        '''CREATE TABLE journal (
            sequence INTEGER PRIMARY KEY,
            command_id TEXT NOT NULL UNIQUE,
            event_id TEXT NOT NULL UNIQUE,
            contact_id INTEGER NOT NULL REFERENCES campaign_contacts(contact_id),
            request TEXT NOT NULL,
            receipt TEXT NOT NULL,
            received_at TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            claim_snapshot TEXT
        )''',
        'CREATE INDEX journal_contact ON journal(contact_id, sequence)',
    ),
    (
        'ALTER TABLE journal RENAME TO journal_v2',
        '''CREATE TABLE journal (
            sequence INTEGER PRIMARY KEY,
            owner_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL,
            command_id TEXT NOT NULL,
            event_id TEXT NOT NULL UNIQUE,
            contact_id INTEGER NOT NULL REFERENCES campaign_contacts(contact_id),
            request TEXT NOT NULL,
            receipt TEXT NOT NULL,
            received_at TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            claim_snapshot TEXT,
            UNIQUE(owner_id, campaign_id, command_id)
        )''',
        '''INSERT INTO journal
           SELECT j.sequence, r.owner_id, c.campaign_id, j.command_id, j.event_id,
                  j.contact_id, j.request, j.receipt, j.received_at, j.applied_at, j.claim_snapshot
           FROM journal_v2 j LEFT JOIN campaign_contacts c USING(contact_id)
           LEFT JOIN recipients r USING(recipient_id)''',
        'DROP TABLE journal_v2',
        'CREATE INDEX journal_contact ON journal(contact_id, sequence)',
    ),
    (
        '''CREATE TABLE manager_drafts (
            owner_id TEXT NOT NULL,
            manager_id TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            profile TEXT NOT NULL,
            PRIMARY KEY (owner_id, manager_id)
        )''',
        '''CREATE TABLE campaign_drafts (
            owner_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL,
            manager_id TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            blocks TEXT NOT NULL,
            PRIMARY KEY (owner_id, campaign_id),
            FOREIGN KEY (owner_id, manager_id) REFERENCES manager_drafts(owner_id, manager_id)
        )''',
    ),
    (
        '''CREATE TABLE knowledge_versions (
            scope TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            PRIMARY KEY (scope, owner_id, version)
        )''',
        '''CREATE TABLE knowledge_fragments (
            scope TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            commercial INTEGER NOT NULL,
            document_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            locator TEXT NOT NULL,
            fragment TEXT NOT NULL,
            search_text TEXT NOT NULL,
            PRIMARY KEY (scope, owner_id, version, commercial, document_id, ordinal),
            FOREIGN KEY (scope, owner_id, version) REFERENCES knowledge_versions
        ) WITHOUT ROWID''',
    ),
    (
        '''CREATE TABLE published_managers (
            owner_id TEXT NOT NULL, manager_id TEXT NOT NULL,
            version INTEGER NOT NULL, profile TEXT NOT NULL,
            PRIMARY KEY (owner_id, manager_id)
        )''',
        '''CREATE TABLE published_campaigns (
            owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL, manager_id TEXT NOT NULL,
            version INTEGER NOT NULL, blocks TEXT NOT NULL, field_mapping TEXT NOT NULL,
            PRIMARY KEY (owner_id, campaign_id),
            FOREIGN KEY (owner_id, manager_id) REFERENCES published_managers
        )''',
        '''CREATE TABLE publication_previews (
            token TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            changes TEXT NOT NULL, basis TEXT NOT NULL
        )''',
        '''CREATE TABLE publication_events (
            owner_id TEXT NOT NULL, command_id TEXT NOT NULL, token TEXT NOT NULL,
            event_id TEXT NOT NULL UNIQUE, applied_at TEXT NOT NULL, receipt TEXT NOT NULL,
            PRIMARY KEY (owner_id, command_id)
        )''',
        '''CREATE TABLE config_reservations (
            reservation_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, body TEXT NOT NULL
        )''',
        '''CREATE TABLE config_snapshots (
            snapshot_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, body TEXT NOT NULL
        )''',
    ),
    (
        '''CREATE TABLE publication_kb_versions (
            owner_id TEXT NOT NULL, resource_id TEXT NOT NULL, version INTEGER NOT NULL,
            PRIMARY KEY (owner_id, resource_id)
        )''',
    ),
    (
        'ALTER TABLE campaign_contacts ADD COLUMN enterprise TEXT',
        'ALTER TABLE campaign_contacts ADD COLUMN timezone TEXT',
        '''CREATE TABLE import_previews (
            sequence INTEGER PRIMARY KEY, import_id TEXT NOT NULL UNIQUE,
            owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL, source TEXT NOT NULL,
            enterprise_required INTEGER NOT NULL, rows_json TEXT NOT NULL
        )''',
        'CREATE INDEX import_scope ON import_previews(owner_id, campaign_id, sequence)',
        '''CREATE TABLE import_events (
            import_id TEXT PRIMARY KEY REFERENCES import_previews(import_id),
            kind TEXT NOT NULL, applied_at TEXT NOT NULL, receipt TEXT NOT NULL
        )''',
        '''CREATE TABLE active_plans (
            contact_id INTEGER PRIMARY KEY REFERENCES campaign_contacts(contact_id),
            run_id TEXT NOT NULL, job_id TEXT NOT NULL UNIQUE,
            plan_version INTEGER NOT NULL DEFAULT 1, spent INTEGER NOT NULL DEFAULT 0
        )''',
    ),
    (
        '''CREATE TABLE attempt_runs (
            id INTEGER PRIMARY KEY, owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
            run_id TEXT NOT NULL, settings TEXT NOT NULL, state TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 0, spent INTEGER NOT NULL DEFAULT 0,
            UNIQUE(owner_id,campaign_id,run_id)
        )''',
        '''CREATE TABLE attempt_cards (
            run INTEGER REFERENCES attempt_runs, contact_id INTEGER REFERENCES campaign_contacts,
            card TEXT NOT NULL, spent INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(run,contact_id)
        )''',
        '''CREATE TABLE attempt_jobs (
            run INTEGER NOT NULL, job_id TEXT NOT NULL, contact_id INTEGER NOT NULL,
            basis TEXT NOT NULL, due_at TEXT NOT NULL, plan_version INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'waiting', reservation_id TEXT, attempt_id TEXT UNIQUE,
            PRIMARY KEY(run,job_id), UNIQUE(run,reservation_id),
            FOREIGN KEY(run,contact_id) REFERENCES attempt_cards(run,contact_id)
        )''',
        '''CREATE TABLE attempts (
            attempt_id TEXT PRIMARY KEY, run INTEGER NOT NULL, job_id TEXT NOT NULL,
            contact_id INTEGER NOT NULL, previous_line TEXT NOT NULL, previous_action TEXT,
            line_id TEXT, dispatch_result TEXT, dispatched_at TEXT, status TEXT NOT NULL,
            started_at TEXT, ringing_at TEXT, ended_at TEXT, sequence INTEGER,
            UNIQUE(run,job_id), FOREIGN KEY(run,job_id) REFERENCES attempt_jobs(run,job_id)
        )''',
        '''CREATE TABLE attempt_calls (
            call_id TEXT PRIMARY KEY, run INTEGER REFERENCES attempt_runs,
            attempt_id TEXT UNIQUE REFERENCES attempts, contact_id INTEGER NOT NULL,
            answered_at TEXT NOT NULL
        )''',
        '''CREATE TABLE attempt_events (
            event_id TEXT PRIMARY KEY, run INTEGER NOT NULL REFERENCES attempt_runs,
            version INTEGER NOT NULL, kind TEXT NOT NULL, outcome TEXT NOT NULL,
            occurred_at TEXT NOT NULL, received_at TEXT NOT NULL, applied_at TEXT NOT NULL,
            request_key TEXT, request TEXT NOT NULL, attempt_id TEXT, line_id TEXT,
            UNIQUE(run,request_key)
        )''',
        '''CREATE UNIQUE INDEX attempt_dispatch_line ON attempt_events(run,line_id)
           WHERE kind='dispatch' AND outcome='applied' ''',
    ),
    (
        '''CREATE TABLE refusals (
            refusal_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts,
            reason TEXT NOT NULL CHECK(reason IN ('do_not_call','non_target')),
            quote TEXT NOT NULL, occurred_at TEXT NOT NULL, audio_ref TEXT, transcript_ref TEXT
        )''',
        '''CREATE TABLE refusal_events (
            run INTEGER NOT NULL REFERENCES attempt_runs, event_id TEXT NOT NULL,
            refusal_id TEXT NOT NULL REFERENCES refusals, kind TEXT NOT NULL,
            request TEXT NOT NULL, receipt TEXT NOT NULL, applied_at TEXT NOT NULL,
            PRIMARY KEY(run,event_id)
        )''',
        '''CREATE TABLE refusal_holds (
            recipient_id INTEGER NOT NULL REFERENCES recipients,
            contact_id INTEGER REFERENCES campaign_contacts,
            run INTEGER NOT NULL REFERENCES attempt_runs, event_id TEXT NOT NULL,
            request TEXT NOT NULL, PRIMARY KEY(run,event_id)
        )''',
        'CREATE INDEX refusal_hold_scope ON refusal_holds(recipient_id,contact_id)',
    ),
    (
        '''CREATE TABLE release_holds (
            recipient_id INTEGER PRIMARY KEY REFERENCES recipients,
            contact_id INTEGER NOT NULL REFERENCES campaign_contacts,
            owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
            command_id TEXT NOT NULL, request TEXT NOT NULL,
            UNIQUE(owner_id,campaign_id,command_id)
        )''',
    ),
    (
        'ALTER TABLE release_holds ADD COLUMN local_version_steps INTEGER NOT NULL DEFAULT 0',
        'ALTER TABLE release_holds ADD COLUMN stop_required INTEGER NOT NULL DEFAULT 0',
    ),
    (
        '''CREATE TABLE scheduler_state (
            run INTEGER NOT NULL, job_id TEXT NOT NULL, plan_version INTEGER NOT NULL,
            settings_version INTEGER NOT NULL, conflict_id TEXT, conflict_at TEXT,
            next_check_at TEXT, checked_at TEXT, dial_not_before TEXT, decision TEXT NOT NULL,
            PRIMARY KEY(run,job_id), FOREIGN KEY(run,job_id) REFERENCES attempt_jobs(run,job_id)
        )''',
        '''CREATE TABLE admission_decided (
            event_id TEXT PRIMARY KEY, run INTEGER NOT NULL, job_id TEXT NOT NULL,
            plan_version INTEGER NOT NULL, settings_version INTEGER NOT NULL, occurred_at TEXT NOT NULL,
            conflict_id TEXT, conflict_at TEXT, scheduled_at TEXT, checked_at TEXT,
            next_check_at TEXT, dial_not_before TEXT, limiter TEXT NOT NULL,
            decision TEXT NOT NULL, reason TEXT NOT NULL, spent_before INTEGER NOT NULL,
            spent_after INTEGER NOT NULL, axes_before TEXT NOT NULL, axes_after TEXT NOT NULL,
            FOREIGN KEY(run,job_id) REFERENCES attempt_jobs(run,job_id)
        )''',
        'CREATE INDEX scheduler_due ON scheduler_state(next_check_at) WHERE next_check_at IS NOT NULL',
    ),
    (
        'ALTER TABLE scheduler_state ADD COLUMN timing_policy TEXT',
    ),
    (
        '''CREATE INDEX attempt_accepted_job ON attempt_events(run,json_extract(request,'$.payload.job_id'))
           WHERE kind='create_job' AND outcome='applied' ''',
    ),
    (
        'ALTER TABLE attempts ADD COLUMN dispatch_deadline TEXT',
        '''UPDATE attempts SET dispatch_deadline=(
               SELECT coalesce(json_extract(s.timing_policy,'$.dispatch_deadline'),
                               json_extract(s.timing_policy,'$.deadline'))
               FROM scheduler_state s WHERE s.run=attempts.run AND s.job_id=attempts.job_id)
           WHERE dispatched_at IS NOT NULL AND status='queued' ''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS resource_limits (
            resource_key TEXT PRIMARY KEY, kind TEXT NOT NULL, capacity INTEGER CHECK(capacity>=1),
            version INTEGER NOT NULL DEFAULT 1)''',
        '''CREATE TABLE IF NOT EXISTS run_resources (
            run INTEGER REFERENCES attempt_runs, resource_key TEXT REFERENCES resource_limits,
            PRIMARY KEY(run,resource_key))''',
        '''CREATE TABLE IF NOT EXISTS reservations (
            run INTEGER NOT NULL, job_id TEXT NOT NULL, reservation_id TEXT NOT NULL,
            claim_version INTEGER, admission_version INTEGER NOT NULL, snapshot TEXT NOT NULL,
            reserved_at TEXT NOT NULL, released_at TEXT, PRIMARY KEY(run,reservation_id,admission_version),
            FOREIGN KEY(run,job_id) REFERENCES attempt_jobs(run,job_id))''',
        '''CREATE UNIQUE INDEX IF NOT EXISTS current_reservation ON reservations(run,job_id)
           WHERE released_at IS NULL''',
        '''CREATE UNIQUE INDEX IF NOT EXISTS active_reservation_id ON reservations(run,reservation_id)
           WHERE released_at IS NULL''',
        '''CREATE TABLE IF NOT EXISTS resource_places (
            resource_key TEXT REFERENCES resource_limits, run INTEGER NOT NULL, reservation_id TEXT NOT NULL,
            admission_version INTEGER NOT NULL, PRIMARY KEY(resource_key,run,reservation_id,admission_version),
            FOREIGN KEY(run,reservation_id,admission_version) REFERENCES reservations(run,reservation_id,admission_version))''',
        '''CREATE TABLE IF NOT EXISTS admission_versions (
            event_id TEXT PRIMARY KEY REFERENCES admission_decided, versions TEXT NOT NULL)''',
        '''INSERT OR IGNORE INTO resource_limits(resource_key,kind,capacity)
           SELECT 'run:'||id,'run',json_extract(settings,'$.limit') FROM attempt_runs
           WHERE json_extract(settings,'$.limit') IS NOT NULL''',
        '''INSERT OR IGNORE INTO run_resources SELECT id,'run:'||id FROM attempt_runs
           WHERE json_extract(settings,'$.limit') IS NOT NULL''',
        '''INSERT OR IGNORE INTO reservations(run,job_id,reservation_id,admission_version,snapshot,reserved_at)
           SELECT j.run,j.job_id,coalesce(j.reservation_id,'legacy:'||a.attempt_id),r.version,r.settings,
                  coalesce(a.dispatched_at,json_extract(r.settings,'$.starts_at'))
           FROM attempt_jobs j JOIN attempt_runs r ON r.id=j.run LEFT JOIN attempts a USING(attempt_id)
           WHERE j.reservation_id IS NOT NULL OR (a.dispatched_at IS NOT NULL AND a.ended_at IS NULL
                 AND a.status<>'cancelled')''',
        '''INSERT OR IGNORE INTO resource_places SELECT b.resource_key,b.run,r.reservation_id,r.admission_version
           FROM run_resources b JOIN reservations r USING(run) WHERE r.released_at IS NULL''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS scope_pauses (
            owner_id TEXT, level TEXT, target TEXT, PRIMARY KEY(owner_id,level,target)
        )''',
        '''CREATE TABLE IF NOT EXISTS queue_cursor (
            id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL,
            owner_id TEXT, campaign_id TEXT, remaining INTEGER NOT NULL
        )''',
        'INSERT OR IGNORE INTO queue_cursor VALUES (1,0,NULL,NULL,0)',
        '''CREATE TABLE IF NOT EXISTS displaced_initial (
            owner_id TEXT, campaign_id TEXT, run INTEGER, job_id TEXT,
            PRIMARY KEY(owner_id,campaign_id), FOREIGN KEY(run,job_id) REFERENCES attempt_jobs
        )''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS owner_time (
            owner_id TEXT PRIMARY KEY, version INTEGER NOT NULL, time_values TEXT NOT NULL
        )''',
        '''INSERT OR IGNORE INTO owner_time
           SELECT r.owner_id,s.settings_version,json_extract(s.timing_policy,'$.values')
           FROM scheduler_state s JOIN attempt_runs r ON r.id=s.run
           WHERE s.settings_version>0 AND s.timing_policy IS NOT NULL
           ORDER BY s.settings_version DESC,s.rowid DESC''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS migration_records (
            entity TEXT NOT NULL, source TEXT NOT NULL, owner_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL, contact_id INTEGER NOT NULL, phone TEXT NOT NULL,
            manager_id TEXT NOT NULL, issue TEXT NOT NULL,
            PRIMARY KEY(entity,source,owner_id,campaign_id,contact_id,phone,manager_id,issue)
        ) WITHOUT ROWID''',
        '''CREATE INDEX IF NOT EXISTS migration_pending ON migration_records(owner_id,campaign_id)
           WHERE issue<>'' ''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS dialog_plan_checked (
            run INTEGER NOT NULL, job_id TEXT NOT NULL, reservation_id TEXT NOT NULL,
            admission_version INTEGER NOT NULL, claim_version INTEGER NOT NULL,
            plan_version INTEGER NOT NULL, snapshot_id TEXT NOT NULL, revision INTEGER NOT NULL,
            mode TEXT NOT NULL, filter_version TEXT NOT NULL, purpose TEXT NOT NULL,
            allowed INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
            source TEXT NOT NULL, plan TEXT, checked_at TEXT NOT NULL,
            PRIMARY KEY(run,job_id,admission_version,revision),
            FOREIGN KEY(run,reservation_id,admission_version) REFERENCES reservations)''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS dispatch_receipts (
            event_id TEXT PRIMARY KEY REFERENCES attempt_events, reason TEXT NOT NULL,
            stop_requested INTEGER NOT NULL DEFAULT 0, stopped INTEGER NOT NULL DEFAULT 0,
            reconciled INTEGER NOT NULL DEFAULT 0)''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS ari_bindings (
            event_id TEXT PRIMARY KEY REFERENCES dispatch_receipts, channel_id TEXT NOT NULL UNIQUE,
            phone_e164 TEXT NOT NULL, did TEXT NOT NULL, app TEXT NOT NULL, trunk TEXT NOT NULL)''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS knowledge_csv_headers (
            scope TEXT NOT NULL, owner_id TEXT NOT NULL, version INTEGER NOT NULL,
            document_id TEXT NOT NULL, columns_json TEXT NOT NULL,
            PRIMARY KEY(scope, owner_id, version, document_id),
            FOREIGN KEY(scope, owner_id, version) REFERENCES knowledge_versions
        ) WITHOUT ROWID''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS operation_sources (
            tool_call_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts,
            snapshot_id TEXT NOT NULL REFERENCES config_snapshots, topic_id TEXT NOT NULL,
            address TEXT NOT NULL, card_version INTEGER NOT NULL, reference TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS operation_intents (
            idempotency_key TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts,
            scope TEXT NOT NULL, payload TEXT NOT NULL, input_fingerprint TEXT NOT NULL,
            parent_key TEXT UNIQUE REFERENCES operation_intents, response_id TEXT NOT NULL,
            final_turn TEXT NOT NULL, UNIQUE(attempt_id,response_id), UNIQUE(attempt_id,final_turn))''',
        '''CREATE TABLE IF NOT EXISTS operation_commands (
            run INTEGER NOT NULL REFERENCES attempt_runs, command_id TEXT NOT NULL,
            request TEXT NOT NULL, idempotency_key TEXT NOT NULL REFERENCES operation_intents,
            PRIMARY KEY(run,command_id))''',
        '''CREATE TABLE IF NOT EXISTS operation_calls (
            tool_call_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL REFERENCES operation_intents,
            purpose TEXT NOT NULL, tool_id TEXT NOT NULL, inputs TEXT NOT NULL, sent_at TEXT NOT NULL)''',
        '''CREATE INDEX IF NOT EXISTS operation_attempts ON operation_calls(idempotency_key,purpose)''',
        '''CREATE TABLE IF NOT EXISTS operation_events (
            sequence INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
            idempotency_key TEXT NOT NULL REFERENCES operation_intents, version INTEGER NOT NULL,
            kind TEXT NOT NULL, occurred_at TEXT NOT NULL, received_at TEXT NOT NULL,
            applied_at TEXT NOT NULL, payload TEXT NOT NULL, receipt TEXT NOT NULL,
            UNIQUE(idempotency_key,version))''',
        '''CREATE TABLE IF NOT EXISTS operation_evidence (
            event_id TEXT PRIMARY KEY REFERENCES operation_events(event_id),
            tool_call_id TEXT NOT NULL REFERENCES operation_calls, body TEXT NOT NULL)''',
    ),
    (
        '''CREATE TABLE IF NOT EXISTS reservation_progress (
            run INTEGER NOT NULL, reservation_id TEXT NOT NULL, admission_version INTEGER NOT NULL,
            last_activity_at TEXT, check_id TEXT UNIQUE, check_reason TEXT,
            media_session_id TEXT, stop_status TEXT, voice_drained_at TEXT, claim_returned_at TEXT,
            input_closed TEXT, partial_revision INTEGER, final TEXT, asr TEXT, asr_due_at TEXT,
            packet TEXT, queued_at TEXT, background TEXT, decision_id TEXT, resolved INTEGER,
            PRIMARY KEY(run,reservation_id,admission_version),
            FOREIGN KEY(run,reservation_id,admission_version) REFERENCES reservations)''',
        '''INSERT OR IGNORE INTO reservation_progress(run,reservation_id,admission_version)
           SELECT run,reservation_id,admission_version FROM reservations WHERE released_at IS NULL''',
        '''CREATE UNIQUE INDEX IF NOT EXISTS completion_worker ON reservation_progress(background)
           WHERE background='running' ''',
        '''CREATE INDEX IF NOT EXISTS completion_queue ON reservation_progress(run,queued_at)
           WHERE background='queued' ''',
    ),
    (
        # Неизменные версии одной карточки контакта. Изменяемая проекция запуска
        # и действующий план могут уйти вперёд независимо от квитанции.
        '''CREATE TABLE IF NOT EXISTS post_call_results (
            decision_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts,
            event_id TEXT NOT NULL UNIQUE REFERENCES attempt_events,
            json_ref TEXT NOT NULL UNIQUE, projection TEXT NOT NULL,
            run INTEGER NOT NULL, contact_id INTEGER NOT NULL, card_version INTEGER NOT NULL,
            next_job_id TEXT, UNIQUE(contact_id,card_version), UNIQUE(run,next_job_id),
            FOREIGN KEY(run,contact_id) REFERENCES attempt_cards,
            FOREIGN KEY(run,next_job_id) REFERENCES attempt_jobs)''',
    ),
)


def _migration_phone(raw):
    try:
        return normalize_phone(raw)
    except ValueError:
        return None


def connect(path):
    db = sqlite3.connect(path)
    try:
        db.row_factory = sqlite3.Row
        db.create_function('migration_phone', 1, _migration_phone, deterministic=True)
        db.execute('PRAGMA foreign_keys=ON')
        with _wal_lock:
            db.execute('PRAGMA journal_mode=WAL').fetchone()
        with db:
            db.execute('BEGIN IMMEDIATE')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if not 0 <= version <= len(_MIGRATIONS):
                raise ValueError('Неизвестная версия реестра')
            for i in range(version, len(_MIGRATIONS)):
                for statement in _MIGRATIONS[i]:
                    db.execute(statement)
                db.execute(f'PRAGMA user_version={i + 1}')
        return db
    except (sqlite3.Error, ValueError):
        db.close()
        raise


def migrate(path):
    connect(path).close()


class LocalStore:
    """Владеет открытым по пути соединением или работает на соединении координатора."""

    def __init__(self, path):
        self._owned = not isinstance(path, sqlite3.Connection)
        self._db = connect(path) if self._owned else path

    def close(self):
        if self._owned:
            self._db.close()
