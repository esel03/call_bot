"""Migrate an online SQLite backup and compare historic material without exposing it."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agrobot.api_reports import Reports
from agrobot.storage import connect
from integration.actions import ActionJournal
from integration.postcall import LivePostCallWorker


TABLES = ('recipients', 'campaign_contacts', 'journal', 'published_managers', 'published_campaigns',
          'config_snapshots', 'attempt_runs', 'attempt_cards', 'attempt_jobs', 'attempts', 'attempt_calls',
          'attempt_events', 'refusals', 'refusal_events', 'post_call_results', 'evidence_audio',
          'evidence_entries', 'evidence_cues', 'evidence_results', 'evidence_exports',
          'integrated_tool_receipts', 'integrated_tool_receipt_history')


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def signature(db, table, columns):
    digest = sha256()
    count = 0
    rows = db.execute('SELECT ' + ','.join(map(quoted, columns)) + ' FROM ' + quoted(table) + ' ORDER BY rowid')
    for row in rows:
        count += 1
        parts = [dict(blob=sha256(value).hexdigest(), bytes=len(value)) if isinstance(value, bytes) else value for value in row]
        digest.update((json.dumps(parts, sort_keys=True, ensure_ascii=False) + '\n').encode())
    return dict(rows=count, sha256=digest.hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('copy', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.source.resolve() == args.copy.resolve() or args.copy.exists():
        raise ValueError('A separate, new copy is required')
    args.copy.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.source.resolve().as_uri() + '?mode=ro', uri=True)) as source, closing(sqlite3.connect(args.copy)) as copy:
        source.backup(copy)
    args.copy.chmod(0o600)
    with closing(sqlite3.connect(args.copy)) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        available = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cols = {table: [r[1] for r in db.execute('PRAGMA table_info(' + quoted(table) + ')')]
                for table in TABLES if table in available}
        before = {table: signature(db, table, names) for table, names in cols.items()}
        old_version = db.execute('PRAGMA user_version').fetchone()[0]
    with closing(connect(args.copy)) as db:
        LivePostCallWorker._install(db)
    ActionJournal(args.copy)
    Reports(args.copy)
    with closing(sqlite3.connect(args.copy)) as db:
        integrity = db.execute('PRAGMA integrity_check').fetchone()[0]
        after = {table: signature(db, table, names) for table, names in cols.items()}
        new_version = db.execute('PRAGMA user_version').fetchone()[0]
        fk_errors = len(db.execute('PRAGMA foreign_key_check').fetchall())
    report = dict(method='Online SQLite backup of existing integrated live DB, run current migrate/action/report initialization on copy only',
                  old_version=old_version, new_version=new_version, integrity=integrity, foreign_key_violations=fk_errors,
                  tables={table: dict(before=before[table], after=after[table], unchanged=before[table] == after[table]) for table in cols})
    report['passed'] = integrity == 'ok' and fk_errors == 0 and before == after
    args.output.write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({key: value for key, value in report.items() if key != 'tables'}))
    if not report['passed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
