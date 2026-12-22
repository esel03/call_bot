"""Импорт и управление очередью без передачи заданий телефонному адаптеру."""

import json
from contextlib import closing
from datetime import datetime, timedelta

from . import attempts, commands, delivery, funnel, imports, publication, resources, scheduler, schema
from .api_campaigns import Conflict, Editor, key, now, title, version


def _time(db, owner):
    return scheduler._owner_time(db, owner, dict(version=0, values=delivery.validate_time({})))


def _refresh(db, owner, instant, *, due_only=False, run=None):
    """Пересчитать допуск. Не резервировать место и не инициировать набор."""
    stamp = commands.utc(instant)
    jobs = db.execute('''SELECT r.settings,r.campaign_id,r.run_id,j.job_id,j.plan_version,
                         s.next_check_at,s.conflict_id FROM attempt_runs r
                         JOIN attempt_jobs j ON j.run=r.id LEFT JOIN scheduler_state s
                         ON s.run=j.run AND s.job_id=j.job_id AND s.plan_version=j.plan_version
                         JOIN active_plans p ON p.job_id=j.job_id AND p.contact_id=j.contact_id
                         AND p.plan_version=j.plan_version AND p.run_id=r.run_id
                         WHERE r.owner_id=? AND (? IS NULL OR r.id=?) AND j.state='waiting'
                         AND (?=0 OR s.next_check_at<=? OR (s.decision='wait' AND s.dial_not_before<=?)
                         OR (json_extract(r.settings,'$.ends_at')<=? AND s.decision<>'manager_review'))
                         ORDER BY r.id,j.rowid''', (owner, run, run, int(due_only), stamp, stamp, stamp)).fetchall()
    settings = _time(db, owner)
    for job in jobs:
        policy, _ = scheduler.run_policy(json.loads(job['settings']))
        facts = {}
        if job['conflict_id'] and job['next_check_at'] and job['next_check_at'] <= stamp:
            facts.update(conflict_id=job['conflict_id'], plan_version=job['plan_version'])
        scope = dict(owner_id=owner, campaign_id=job['campaign_id'], run_id=job['run_id'])
        scheduler.tick(db, scope, job['job_id'], policy, settings, facts, instant)


def _monitor(db, run, result):
    """Показываем только свои задания, даже при конкуренции за общий ресурс."""
    jobs = {job['job_id']: job for job in result['jobs']}
    for job in jobs.values():
        job['admissions'] = []
    for entry in db.execute("""SELECT job_id,event_id,plan_version,settings_version,occurred_at,
                 conflict_at,scheduled_at,checked_at,next_check_at,dial_not_before,limiter,
                 decision,reason,spent_before,spent_after FROM admission_decided
                 WHERE run=? ORDER BY rowid""", (run,)):
        if entry['job_id'] in jobs:
            jobs[entry['job_id']]['admissions'].append(dict(entry))
    # Отображаем только причину и источник, не содержимое карточки или запроса.
    for plan in db.execute("""SELECT job_id,status,reason,source,revision FROM dialog_plan_checked p
            WHERE run=? AND purpose='call_plan' AND rowid=(SELECT max(rowid) FROM dialog_plan_checked x
                WHERE x.run=p.run AND x.job_id=p.job_id)""", (run,)):
        if plan['job_id'] in jobs:
            job = jobs[plan['job_id']]
            job['dialog_plan'] = dict(plan)
            if plan['status'] == 'held' and job['state'] in ('held', 'cancelled'):
                job['reason'] = plan['reason']
    for resource in result['resources']:
        resource['protected'] = 0
    promised = {jid: job for jid, job in jobs.items() if job['basis'] in attempts._CALLBACKS
                and job['state'] in ('waiting', 'held', 'reserved', 'admitted')}
    if not promised:
        return
    instant = datetime.fromisoformat(result['now'])
    capacity = resources._remaining(result['resources'])
    forecast = resources._promises(db, instant, capacity, next(iter(promised.values())), None, True)
    ranking = forecast.rank(instant)
    for resource in result['resources']:
        resource['protected'] = ranking['protected'].get(resource['resource_key'], 0)
    # Правило ранней защиты ядра упорядочивает слоты по T, D, job_id.
    visible = {}
    left = dict(forecast.capacities)
    for slot in sorted(forecast.slots, key=lambda x: (x['T'], x['D'], x['job_id'])):
        start, deadline = slot['T'], slot['D']
        early = instant < start <= instant + timedelta(minutes=slot['protection_minutes'])
        due = start <= instant < deadline
        free = all(left.get(k, 0) > 0 for k in slot['resources'])
        if early:
            for k in slot['resources']:
                if left.get(k, 0):
                    left[k] -= 1
        jid = slot['job_id']
        if jid in promised:
            visible[jid] = dict(job_id=jid, due_at=commands.utc(start), deadline=commands.utc(deadline),
                                protected=early and free, at_risk=(early or due) and
                                (not free or slot['ready_at'] is None or slot['ready_at'] >= deadline))
    for jid, job in promised.items():
        result['promises'].append(visible.get(jid, dict(job_id=jid, due_at=job['due_at'],
                                  deadline=job['deadline'], protected=False,
                                  at_risk=job['state'] in ('waiting', 'held'))))
    result['at_risk'] = sum(item['at_risk'] for item in result['promises'])


def _cancel_waiting(db, row, payload, stamp):
    job = db.execute("""SELECT j.* FROM attempt_jobs j JOIN active_plans p
          ON j.job_id=p.job_id AND j.contact_id=p.contact_id AND j.plan_version=p.plan_version
          WHERE j.run=? AND j.job_id=? AND p.run_id=? AND j.state='waiting'
          AND j.basis IN ('initial','retry') AND j.reservation_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.run=j.run AND a.job_id=j.job_id
                          AND (a.started_at IS NOT NULL OR a.dispatched_at IS NOT NULL))""",
          (row['id'], payload.get('job_id'), row['run_id'])).fetchone()
    if not job:
        return 'blocked'
    attempts.return_job(db, job, json.loads(row['settings']), stamp, cancel_slot=True)
    return 'applied'


class Queue(Editor):
    def preview_import(self, cid, source, text, mapping):
        with self.db() as db:
            c = self.campaign(cid, db)
            if c['published_version']:
                c = publication.current_view(db, self.owner, cid)
        with closing(imports.ImportStore(self.path, now)) as store:
            return store.preview_import(self.actor(cid), source, text, mapping, c['blocks']['schema'])

    def commit_import(self, cid, import_id):
        self.campaign(cid)
        with closing(imports.ImportStore(self.path, now)) as store:
            return store.commit_import(self.actor(cid), import_id)

    def update_time(self, cid, expected_version, values):
        with self.db(True) as db:
            self.campaign(cid, db)
            current = _time(db, self.owner)
            version(current['version'], expected_version)
            new = delivery.update_time(current, values, expected_version)
            db.execute('''INSERT INTO owner_time VALUES(?,?,?) ON CONFLICT(owner_id) DO UPDATE SET
                          version=excluded.version,time_values=excluded.time_values''',
                       (self.owner, new['version'], json.dumps(new['values'])))
            _refresh(db, self.owner, now())
            return new

    def timers(self):
        with self.db(True) as db:
            _refresh(db, self.owner, now(), due_only=True)

    def queue(self, cid, run_id=None):
        actor = self.actor(cid)
        with self.db() as db:
            campaign = self.campaign(cid, db)
            current_manager = campaign['published_manager_id']
            contacts = []
            published = publication.current_view(db, self.owner, cid) if campaign['published_version'] else campaign
            extras = imports.imported_index(db, self.owner, cid, published['blocks']['schema'])
            for number, active in db.execute('''SELECT c.contact_id,p.run_id FROM campaign_contacts c
                     JOIN recipients r USING(recipient_id) LEFT JOIN active_plans p USING(contact_id)
                     WHERE r.owner_id=? AND c.campaign_id=? ORDER BY c.contact_id''', (self.owner, cid)):
                row = commands._contact(db, actor, number)
                contacts.append(dict(contact_id=number, phone=row['phone_e164'], enterprise=row['enterprise'],
                                     timezone=row['timezone'], blocked=commands.blocked(row) or active is not None,
                                     active_run_id=active, fields=extras.get(number, {})))
            runs = []
            selected = None
            for row in db.execute('''SELECT * FROM attempt_runs WHERE owner_id=? AND campaign_id=?
                                     ORDER BY id DESC''', (self.owner, cid)):
                levels = scheduler.pauses(db, row)
                assigned = json.loads(row['settings']).get('manager_id')
                runs.append(dict(run_id=row['run_id'], version=row['version'], manager_id=assigned,
                                 manager_pause_allowed=bool(assigned and assigned == current_manager),
                                 state='paused' if levels else row['state'], pauses=levels))
                if (not run_id and selected is None) or row['run_id'] == run_id:
                    selected = row
            if run_id and not selected:
                raise PermissionError
            result = dict(runs=runs, contacts=contacts, time=_time(db, self.owner), now=commands.utc(now()),
                          current_manager_id=current_manager, manager_id=None, manager_pause_allowed=False,
                          jobs=[], resources=[], promises=[], at_risk=0, run_id=None, version=0, state='idle', pauses=[])
            if not selected:
                return result
            run = selected['id']
            result.update(next(group for group in runs if group['run_id'] == selected['run_id']))
            result['resources'] = resources.balances(db, run)
            result['jobs'] = [dict(job) for job in db.execute('''
                SELECT j.job_id,j.contact_id,j.state,j.basis,j.due_at,j.plan_version,j.attempt_id,
                       s.dial_not_before,s.checked_at,s.next_check_at,s.decision,a.reason,a.limiter,
                       a.scheduled_at,a.spent_after,a.settings_version,
                       json_extract(s.timing_policy,'$.deadline') AS deadline,
                       (SELECT json_extract(k.card,'$.action') FROM attempt_cards k
                           WHERE k.run=j.run AND k.contact_id=j.contact_id) AS next_action,
                       (SELECT t.status FROM attempts t WHERE t.attempt_id=j.attempt_id) AS line_status
                FROM attempt_jobs j LEFT JOIN scheduler_state s ON s.run=j.run AND s.job_id=j.job_id
                    AND s.plan_version=j.plan_version
                LEFT JOIN admission_decided a ON a.rowid=(SELECT max(x.rowid) FROM admission_decided x
                    WHERE x.run=j.run AND x.job_id=j.job_id AND x.plan_version=j.plan_version)
                WHERE j.run=? ORDER BY j.due_at,j.rowid''', (run,))]
            _monitor(db, run, result)
            return result

    def _start(self, db, campaign, data, stamp, store):
        cid = campaign['id']
        if not campaign['published_version']:
            raise Conflict('version: сначала опубликуйте кампанию')
        live = self.live(db, campaign, published=True)
        view = publication.current_view(db, self.owner, cid)
        if publication.check_publication(db, self.owner, view, live['kb_versions'], live):
            raise Conflict('version: проверьте публикацию, права и версию базы знаний')
        d = view['delivery']
        if d['line_id'] not in self.lines:
            raise Conflict('delivery.line_id: линия недоступна')
        ids = data.get('contact_ids')
        if (not isinstance(ids, list) or not ids or any(type(num) is not int for num in ids)
                or len(ids) != len(set(ids))):
            raise ValueError('contact_ids: выберите контакты без повторов')
        scope = dict(self.actor(cid), run_id=key())
        fields = view['blocks']['schema']
        stage = funnel.initial_stage(view['blocks']['funnel'])
        cards = {}
        extras = imports.imported_index(db, self.owner, cid, fields)
        for number in ids:
            row = commands._contact(db, scope, number)
            if row is None:
                raise PermissionError
            if commands.blocked(row) or db.execute('SELECT 1 FROM active_plans WHERE contact_id=?',
                                                   (number,)).fetchone():
                raise Conflict('contact_ids: контакт заблокирован или уже в работе')
            initial = imports.initial_fields(fields, row, extras.get(number, {}))
            checked = schema.validate_card(fields, initial)
            if not checked['can_call']:
                raise Conflict('contact_ids: не заполнены обязательные поля до звонка')
            cards[number] = checked['card']

        # Объединяем закрепление фактической конфигурации, запуск, все задания и квитанцию.
        sid = key()
        snapshot = dict(view, snapshot_id=sid, kb_versions=live['kb_versions'])
        db.execute('INSERT INTO config_snapshots VALUES (?,?,?)', (sid, self.owner, json.dumps(snapshot)))
        limit = view['profile']['limit']
        params = attempts._settings(dict(
            source='ui', selection=ids, manager_id=view['manager_id'], manager_version=view['manager_version'],
            config_version=view['config_version'], snapshot_id=sid, profile_id=d['line_id'], did=d['did'],
            delivery=d, attempt_limit=d['attempt_limit'], busy_minutes=d['busy_minutes'],
            no_answer_minutes=d['no_answer_minutes'], pause_minutes=_time(db, self.owner)['values']['pause_minutes'],
            starts_at=data.get('starts_at') or stamp, ends_at=data.get('ends_at') or None, limit=d['limit'],
            resource_limits=dict(manager=limit, campaign=d['limit'])))
        db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                      VALUES (:owner_id,:campaign_id,:run_id,:settings,'running')''',
                   dict(scope, settings=json.dumps(params)))
        row = store._run(scope)
        resources.bind(db, row)
        from .post_call import _put_fields
        for number, values in cards.items():
            card = dict(activity='active', stage=stage, line='queued', action=None, fields=values)
            _put_fields(card, values)
            data = dict(job_id=key(), contact_id=number, plan_version=1, card=card,
                        basis='initial', due_at=params['starts_at'])
            if attempts._create_job(db, row, params, data, stamp) != 'applied':
                raise Conflict('contact_ids: не удалось создать все задания')
        return row

    def command(self, cid, body):
        kind = body.get('kind')
        fields = {'start': {'contact_ids', 'starts_at', 'ends_at'}, 'pause': {'level'},
                  'resume': {'level'}, 'cancel_slot': {'job_id'}, 'cancel_waiting': {'job_id'},
                  'set_limit': {'resource_key', 'resource_version', 'limit'}}
        if not isinstance(kind, str) or kind not in fields:
            raise ValueError('kind: недоступная команда')
        manager_scope = kind in ('pause', 'resume') and body.get('level') == 'manager'
        if manager_scope:
            fields[kind].add('manager_id')
        required = {'kind', 'command_id', 'version'}
        if kind != 'start':
            required.add('run_id')
        if not required <= body.keys() or body.keys() - required - fields[kind]:
            raise ValueError('kind: проверьте состав команды')
        command_id = title(body['command_id'])
        payload = {k: body[k] for k in fields[kind] if k in body}
        request = json.dumps(dict(campaign_id=cid, body=body), sort_keys=True, allow_nan=False)
        with self.db(True) as db:
            campaign = self.campaign(cid, db)
            prior = db.execute('''SELECT request,receipt FROM web_starts WHERE owner_id=? AND command_id=?''',
                               (self.owner, command_id)).fetchone()
            if prior:
                if prior['request'] != request:
                    raise Conflict('command_id: команда уже использована')
                return json.loads(prior['receipt'])
            store = attempts.AttemptStore(db, now)
            instant = now()
            stamp = commands.utc(instant)
            if kind == 'start':
                version(0, body['version'])
                row = self._start(db, campaign, payload, stamp, store)
                outcome = 'applied'
            else:
                row = store._run(dict(self.actor(cid), run_id=title(body['run_id'])))
                if not row:
                    raise PermissionError
                version(row['version'], body['version'])
                if manager_scope:
                    # The prior manager still owns this historical run. It is
                    # never a valid handle to pause either manager after a move.
                    assigned = json.loads(row['settings']).get('manager_id')
                    if (not assigned or assigned != campaign['published_manager_id']
                            or payload.get('manager_id', assigned) != assigned):
                        raise Conflict('manager_id: выберите запуск, принадлежащий текущему менеджеру')
                    payload['manager_id'] = assigned
                if kind == 'cancel_waiting':
                    outcome = _cancel_waiting(db, row, payload, stamp)
                else:
                    outcome = attempts._command(db, row, kind, payload, stamp)
                if outcome != 'applied':
                    raise Conflict('kind: команда неприменима или параметры уже изменились')
            envelope = dict(scope=dict(self.actor(cid), run_id=row['run_id']), kind=kind,
                            command_id=command_id, expected_version=body['version'], occurred_at=stamp, payload=payload)
            receipt = store._record(row, kind, outcome, 'command:' + command_id, json.dumps(envelope), stamp)
            _refresh(db, self.owner, instant, run=row['id'] if kind == 'start' else None)
            receipt.update(run_id=row['run_id'], version=db.execute('SELECT version FROM attempt_runs WHERE id=?',
                                                                   (row['id'],)).fetchone()[0])
            db.execute('INSERT INTO web_starts VALUES (?,?,?,?)', (self.owner, command_id, request, json.dumps(receipt)))
            return receipt
