"""Отказ привязан к попытке; область запрета определяется проверенным контактом."""

import json
import sqlite3
from uuid import uuid4

from .attempts import _authorized, _id
from .commands import cancel_plans, forbidden, utc
from .storage import LocalStore, begin_write


def _cancel(db, source, reason, now):
    cid = source['contact_id']
    local = cid if reason == 'non_target' else None
    if local is None:
        db.execute('UPDATE campaign_contacts SET version=version+1 WHERE recipient_id=?',
                   (source['recipient_id'],))
    cancelled, stop = cancel_plans(db, source, local_contact=local, source_run=source['run'], now=now)
    if local is not None:
        # Учитываем только шаг версии своего контакта, но остановку по всему номеру.
        db.execute('''UPDATE release_holds SET local_version_steps=local_version_steps+(contact_id=?),
                      stop_required=stop_required OR ? WHERE recipient_id=?''',
                   (local, stop, source['recipient_id']))
    db.execute("""UPDATE attempt_cards SET card=json_set(json_remove(card,'$.callback_at'),
                  '$.action','manager_review','$.activity',?) WHERE run=? AND contact_id=?""",
               ('refused_' + reason, source['run'], cid))
    return cancelled, stop


def _record(db, source, event, request, now, occurred):
    aid, reason = event['attempt_id'], event['reason']
    prior = db.execute('SELECT * FROM refusals WHERE attempt_id=?', (aid,)).fetchone()
    refusal_id = prior['refusal_id'] if prior else uuid4().hex
    audio = (event.get('audio_ref') or '').strip() or None
    text = (event.get('transcript_ref') or '').strip() or None
    if not audio or not text:
        # Отказ может прийти уже после применения итога. Повтор finalize не
        # должен понадобиться для привязки материалов именно этой попытки.
        saved = db.execute('''SELECT json_extract(e.request,'$.recording_ref'),
                              json_extract(e.request,'$.transcript_ref')
            FROM post_call_results p JOIN attempt_events e USING(run,attempt_id)
            WHERE p.run=? AND p.contact_id=? AND p.attempt_id=? AND e.request_key=?
              AND e.kind='attempt_finished' AND e.outcome='accepted' ''',
                           (source['run'], source['contact_id'], aid, 'finish:' + aid)).fetchone()
        if saved:
            audio, text = audio or saved[0], text or saved[1]
    if prior:
        db.execute('''UPDATE refusals SET audio_ref=coalesce(audio_ref,?),
                      transcript_ref=coalesce(transcript_ref,?) WHERE attempt_id=?''', (audio, text, aid))
    if not prior or (prior['reason'] == 'non_target' and reason == 'do_not_call'):
        if prior:
            db.execute('UPDATE refusals SET reason=?,quote=?,occurred_at=? WHERE attempt_id=?',
                       (reason, event['quote'], occurred, aid))
        else:
            db.execute('INSERT INTO refusals VALUES (?,?,?,?,?,?,?)',
                       (refusal_id, aid, reason, event['quote'], occurred, audio, text))
        cancelled, stop = _cancel(db, source, reason, now)
        kind = 'ban_applied'
    else:
        cancelled, stop = [], False
        kind = 'evidence_received'
    receipt = dict(outcome='applied', refusal_id=refusal_id, scope=event['scope'],
                   cancelled_job_ids=cancelled, stop_required=stop,
                   reconciliation_required=stop, applied_at=now)
    db.execute('INSERT INTO refusal_events VALUES (?,?,?,?,?,?,?)',
               (source['run'], event['event_id'], refusal_id, kind, request, json.dumps(receipt), now))
    return receipt


class RefusalStore(LocalStore):
    def __init__(self, path, clock):
        super().__init__(path)
        self._clock = clock

    def list_refusals(self, actor, scope):
        if not _authorized(actor, scope):
            raise PermissionError('Нет доступа')
        rows = self._db.execute('''SELECT f.*,a.contact_id,c.enterprise,p.phone_e164
            FROM refusals f JOIN attempts a USING(attempt_id) JOIN attempt_runs r ON r.id=a.run
            JOIN campaign_contacts c USING(contact_id) JOIN recipients p USING(recipient_id)
            WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id AND r.run_id=:run_id
            ORDER BY f.rowid''', scope)
        return [dict(row, complete=all(_id(row[k]) for k in ('enterprise','audio_ref','transcript_ref')))
                for row in rows]

    def _live_fallback(self, actor, event, request, occurred):
        """A failure of the first hold must not erase a verified live refusal.

        Accept only an already answered person, never a generic ban, a late
        packet of another attempt or a replacement for an existing hold.
        Re-read identity and authorization after the original transaction failed.
        """
        if (event['reason'] != 'do_not_call' or not _id(event.get('line_id'))
                or not _authorized(actor, event['scope'])):
            return dict(outcome='reconcile', reconciliation_required=True)
        with self._db as db:
            begin_write(db)
            source = db.execute("""SELECT a.run,a.contact_id,c.recipient_id,r.owner_id,a.line_id
                FROM attempts a JOIN attempt_runs r ON r.id=a.run
                JOIN campaign_contacts c USING(contact_id) JOIN recipients p USING(recipient_id)
                JOIN attempt_calls t ON t.attempt_id=a.attempt_id AND t.run=a.run AND t.contact_id=a.contact_id
                WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id AND r.run_id=:run_id
                  AND c.campaign_id=r.campaign_id AND p.owner_id=r.owner_id
                  AND a.attempt_id=:attempt_id AND a.contact_id=:contact_id
                  AND a.line_id=:line_id AND a.status='answered' AND a.ended_at IS NULL
                  AND a.started_at IS NOT NULL AND a.dispatched_at IS NOT NULL""",
                dict(event['scope'], attempt_id=event['attempt_id'], contact_id=event['contact_id'],
                     line_id=event['line_id'])).fetchone()
            if not source or 'line_id' in event and source['line_id'] != event['line_id']:
                return forbidden()
            key = source['run'], event['event_id']
            prior = db.execute('SELECT request,receipt FROM refusal_events WHERE run=? AND event_id=?', key).fetchone()
            if prior:
                return json.loads(prior['receipt']) if prior['request'] == request else dict(outcome='conflict')
            if db.execute('SELECT 1 FROM refusal_holds WHERE run=? AND event_id=?', key).fetchone():
                return dict(outcome='reconcile', reconciliation_required=True)
            receipt = _record(db, source, event, request, utc(self._clock()), occurred)
        if receipt['stop_required']:
            from .dispatch import service_ban
            service_ban(db, event['contact_id'])
        return receipt

    def apply_refusal(self, actor, event):
        try:
            request = json.dumps(event, sort_keys=True, allow_nan=False)
            event = json.loads(request)
        except (ValueError, TypeError, OverflowError, RecursionError):
            return dict(outcome='invalid')
        if not isinstance(event, dict):
            return dict(outcome='invalid')
        if not _authorized(actor, event.get('scope')):
            return forbidden()
        cid = event.get('contact_id')
        if (type(cid) is not int or not 0 < cid < 2**63
                or event.get('reason') not in ('do_not_call', 'non_target')
                or not all(_id(event.get(k)) for k in ('event_id', 'attempt_id', 'quote'))
                or any(event.get(k) is not None and not isinstance(event[k], str)
                       for k in ('audio_ref', 'transcript_ref'))):
            return dict(outcome='invalid')
        try:
            # JSON экранирует одиночные суррогаты, а SQLite требует UTF-8 до записи.
            for value in (*event.values(), *event['scope'].values()):
                if isinstance(value, str):
                    value.encode('utf-8')
            occurred = utc(event.get('occurred_at'))
        except (ValueError, TypeError, OverflowError):
            return dict(outcome='invalid')
        with self._db as db:
            begin_write(db)
            source = db.execute('''SELECT a.run,a.contact_id,c.recipient_id,r.owner_id,a.line_id
                FROM attempts a JOIN attempt_runs r ON r.id=a.run
                JOIN campaign_contacts c USING(contact_id) JOIN recipients p USING(recipient_id)
                WHERE r.owner_id=:owner_id AND r.campaign_id=:campaign_id AND r.run_id=:run_id
                AND c.campaign_id=r.campaign_id AND p.owner_id=r.owner_id
                AND a.attempt_id=:attempt_id AND a.contact_id=:contact_id''',
                dict(event['scope'], attempt_id=event['attempt_id'], contact_id=cid)).fetchone()
            if not source or 'line_id' in event and source['line_id'] != event['line_id']:
                return forbidden()
            key = source['run'], event['event_id']
            prior = db.execute('SELECT request,receipt FROM refusal_events WHERE run=? AND event_id=?', key).fetchone()
            if prior:
                return json.loads(prior['receipt']) if prior['request'] == request else dict(outcome='conflict')
            hold = db.execute('SELECT request FROM refusal_holds WHERE run=? AND event_id=?', key).fetchone()
            if hold and hold['request'] != request:
                return dict(outcome='conflict')
            # Удержание должно пережить даже полный ROLLBACK журнала.
            if not hold:
                local = cid if event['reason'] == 'non_target' else None
                try:
                    db.execute('INSERT INTO refusal_holds VALUES (?,?,?,?,?)',
                               (source['recipient_id'], local, *key, request))
                except sqlite3.Error:
                    if event['reason'] != 'do_not_call' or not _id(event.get('line_id')):
                        raise
                    db.rollback()
                    return self._live_fallback(actor, event, request, occurred)
        try:
            with self._db as db:
                begin_write(db)
                # Конкурентный повтор мог завершить запись после фиксации удержания.
                prior = db.execute('SELECT receipt FROM refusal_events WHERE run=? AND event_id=?', key).fetchone()
                if prior:
                    return json.loads(prior['receipt'])
                receipt = _record(db, source, event, request, utc(self._clock()), occurred)
                db.execute('DELETE FROM refusal_holds WHERE run=? AND event_id=?', key)
        except sqlite3.Error:
            return dict(outcome='reconcile', reconciliation_required=True)
        if receipt['stop_required']:
            from .dispatch import service_ban
            service_ban(db, cid, local=event['reason'] == 'non_target')
        return receipt
