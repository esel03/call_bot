"""Переназначение без изменения истории. Предпросмотр и применение под барьером SQLite."""

import json
from datetime import datetime, timezone

from . import publication, scheduler
from .funnel import _CALLBACKS


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS web_assignments (
        owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL, config_version INTEGER NOT NULL,
        old_manager TEXT NOT NULL, new_manager TEXT NOT NULL, manager_version INTEGER NOT NULL,
        job_review TEXT NOT NULL, applied_at TEXT NOT NULL,
        PRIMARY KEY(owner_id,campaign_id,config_version))''')


def pending(db, owner, cid):
    """Фиксируем границы старых заданий, включая поколение плана и версию запуска."""
    rows = db.execute('''SELECT j.*, r.run_id, r.version AS run_version,
             EXISTS(SELECT 1 FROM reservations s LEFT JOIN reservation_progress p
                    USING(run,reservation_id,admission_version)
                    WHERE s.run=j.run AND s.job_id=j.job_id AND
                    (s.released_at IS NULL OR p.background IN ('queued','running')
                    OR p.resolved=0)) AS held,
             EXISTS(SELECT 1 FROM attempts a WHERE a.run=j.run AND a.job_id=j.job_id
                    AND a.status<>'cancelled' AND (a.ended_at IS NULL
                    OR a.dispatch_result='unknown' AND a.started_at IS NULL)) AS active,
             EXISTS(SELECT 1 FROM attempt_events e JOIN attempts a USING(attempt_id)
                    WHERE a.run=j.run AND a.job_id=j.job_id AND e.outcome='reconcile') AS disputed,
             EXISTS(SELECT 1 FROM active_plans p WHERE p.run_id=r.run_id AND p.job_id=j.job_id
                    AND p.contact_id=j.contact_id AND p.plan_version=j.plan_version) AS planned
             FROM attempt_runs r JOIN attempt_jobs j ON j.run=r.id
             WHERE r.owner_id=? AND r.campaign_id=? ORDER BY r.id,j.rowid''', (owner, cid))
    jobs = []
    for row in rows:
        if row['disputed']:
            reason = 'reconciliation'
        elif row['active'] or row['held'] or row['state'] in ('started', 'connected', 'dispatched', 'admitted', 'reserved'):
            reason = 'active_attempt'
        elif row['planned'] and row['state'] in ('waiting', 'held'):
            # Текущий план закреплён за конкретным снимком, профилем и комплектом ресурсов.
            reason = 'manager_changed'
        elif row['state'] in ('waiting', 'held') or row['planned']:
            reason = 'reconciliation'
        else:
            continue
        jobs.append(dict(job_id=row['job_id'], run_id=row['run_id'], version=row['run_version'],
                         state=row['state'], plan_version=row['plan_version'], reason=reason,
                         compatible=False))
    return jobs


def blocked(jobs):
    return any(j['reason'] != 'manager_changed' for j in jobs)


class AssignmentStore(publication.PublicationStore):
    """Используем тот же журнал команд и транзакцию, что и для обычной публикации."""

    def _plan(self, owner, changes, live):
        jobs, attempts = {}, {}
        for cid, edit in changes['campaigns'].items():
            old = self._db.execute('''SELECT manager_id FROM published_campaigns
                WHERE owner_id=? AND campaign_id=?''', (owner, cid)).fetchone()
            if old and old[0] != edit['manager_id']:
                jobs[cid] = pending(self._db, owner, cid)
                if blocked(jobs[cid]):
                    attempts[cid] = 'unresolved'
        plan, basis = super()._plan(owner, changes, dict(live, jobs=jobs, attempts=attempts))
        plan['job_review'] = [j for group in jobs.values() for j in group]
        plan['blocked'] = bool(attempts)
        for cid in attempts:
            plan['errors'].append(dict(campaign_id=cid, field='attempts'))
        return plan, basis

    def _apply(self, owner, changes):
        db = self._db
        moved = {}
        for cid, edit in changes['campaigns'].items():
            old = db.execute('SELECT manager_id FROM campaign_drafts WHERE owner_id=? AND campaign_id=?',
                             (owner, cid)).fetchone()
            if not old or old[0] == edit['manager_id']:
                continue
            jobs = pending(db, owner, cid)
            if blocked(jobs):
                raise ValueError('attempts: дождитесь окончания и сверки всех попыток')
            affected = set()
            for item in jobs:
                job = db.execute('''SELECT j.* FROM attempt_jobs j JOIN attempt_runs r ON r.id=j.run
                    WHERE r.owner_id=? AND r.campaign_id=? AND r.run_id=? AND j.job_id=?''',
                    (owner, cid, item['run_id'], item['job_id'])).fetchone()
                scheduler._review(db, job, job['basis'] in _CALLBACKS)
                db.execute('DELETE FROM scheduler_state WHERE run=? AND job_id=?', (job['run'], job['job_id']))
                db.execute('DELETE FROM displaced_initial WHERE run=? AND job_id=?', (job['run'], job['job_id']))
                affected.add(job['run'])
            db.executemany('UPDATE attempt_runs SET version=version+1 WHERE id=?', ((rid,) for rid in affected))
            db.execute('''UPDATE campaign_drafts SET manager_id=?,version=version+1
                          WHERE owner_id=? AND campaign_id=?''', (edit['manager_id'], owner, cid))
            moved[cid] = old[0], edit['manager_id'], jobs
        versions = super()._apply(owner, changes)
        for cid, (previous, current, jobs) in moved.items():
            published = publication.current_view(db, owner, cid)
            db.execute('INSERT INTO web_assignments VALUES (?,?,?,?,?,?,?,?)',
                       (owner, cid, published['config_version'], previous, current, published['manager_version'],
                        json.dumps(jobs), datetime.now(timezone.utc).isoformat()))
        return versions
