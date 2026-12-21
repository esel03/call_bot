"""Экраны 3 и 4. Чтение и экспорт используют одну область прав и один набор фильтров."""

from datetime import date
import io
import re
import zipfile

from . import call_statistics, evidence, result_export
from .api_campaigns import now
from .api_queue import Queue
from .refusals import RefusalStore


_FILTERS = {'stage', 'refusal_status', 'technical_status', 'business_outcome', 'next_action', 'q', 'urgent', 'incomplete'}


def selection(pairs, *, exporting=False):
    params = {}
    allowed = _FILTERS | {'run_id', 'manager_id'}
    if exporting:
        allowed.add('format')
    for key, value in pairs:
        if key not in allowed or key in params or not isinstance(value, str):
            raise ValueError('filters: недопустимый фильтр или повтор параметра')
        params[key] = value
    filters = {k: v for k, v in params.items() if k in _FILTERS and v}
    for k in ('urgent', 'incomplete'):
        if k in filters:
            if filters[k] not in ('true', 'false'):
                raise ValueError(f'{k}: требуется true или false')
            filters[k] = filters[k] == 'true'
    return dict(run_id=params.get('run_id') or None, manager_id=params.get('manager_id') or None, filters=filters)


def statistics_selection(pairs):
    params = {}
    for key, value in pairs:
        if key not in ('days', 'end', 'goal_stage') or key in params or not isinstance(value, str):
            raise ValueError('filters: недопустимый фильтр или повтор параметра')
        params[key] = value
    days = params.get('days', '30')
    if days not in ('7', '30', '90'):
        raise ValueError('days: выберите 7, 30 или 90 дней')
    end = params.get('end')
    if end is not None:
        try:
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', end):
                raise ValueError()
            end = date.fromisoformat(end)
        except ValueError:
            raise ValueError('end: требуется дата ГГГГ-ММ-ДД') from None
    goal = params.get('goal_stage')
    if goal is not None and not goal.strip():
        raise ValueError('goal_stage: выберите этап воронки')
    return dict(days=int(days), end=end, goal_stage=goal)


def archive_csv(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, csv in files.items():
            if not re.fullmatch(r'(?:contacts|table-[0-9a-f]+)\.csv', name):
                raise ValueError('format: некорректное имя таблицы')
            # The same immutable snapshot must produce the same archive bytes.
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, csv.encode('utf-8-sig'))
    return buffer.getvalue()


def audio_range(data, requested):
    headers = {'Accept-Ranges': 'bytes'}
    length = len(data)
    if requested is None:
        return 200, headers, data
    match = re.fullmatch('bytes=([0-9]{0,18})-([0-9]{0,18})', requested)
    if match and (match[1] or match[2]):
        start = int(match[1]) if match[1] else max(0, length - int(match[2]))
        end = min(length - 1, int(match[2])) if match[1] and match[2] else length - 1
        if start <= end:
            headers['Content-Range'] = f'bytes {start}-{end}/{length}'
            return 206, headers, data[start:end + 1]
    return 416, {'Content-Range': f'bytes */{length}'}, b''


class Reports(Queue):
    def __init__(self, path, owner_id='local', **options):
        super().__init__(path, owner_id, **options)
        self.browser_reports = None
        with self.db(True) as db:
            evidence.install(db)

    def statistics(self, cid, pairs, *, instant=None):
        with self.db() as db:
            campaign = self.campaign(cid, db)
            options = statistics_selection(pairs)
            if not campaign['published_version']:
                return dict(state='unpublished', campaign_id=cid, review=call_statistics.empty_review(), recent=[])
            return call_statistics.overview(db, self.actor(cid), cid, instant or now(),
                                            browser_reports=self.browser_reports, **options)

    def results(self, cid, pairs):
        params = list(pairs)
        frozen = [v for k, v in params if k == 'snapshot']
        if frozen and frozen != ['true']:
            raise ValueError('snapshot: укажите true один раз')
        options = selection((k, v) for k, v in params if k != 'snapshot')
        with self.db(bool(frozen)) as db:
            campaign = self.campaign(cid, db)
            if frozen:
                if not campaign['published_version']:
                    return dict(rows=[], total=0, snapshot_version=None)
                snapshot = result_export.snapshot_results(db, self.actor(cid), cid, browser_reports=self.browser_reports, **options)
                return dict(rows=snapshot['cards'], total=len(snapshot['cards']),
                            snapshot_version=snapshot['snapshot_version'])
            rows = result_export.list_results(db, self.actor(cid), cid, browser_reports=self.browser_reports, **options) if campaign['published_version'] else []
            return dict(rows=rows, total=len(rows))

    def export(self, cid, pairs):
        args = list(pairs)
        kind = dict(args).get('format', 'json')
        if kind not in ('json', 'csv'):
            raise ValueError('format: выберите JSON или CSV')
        actor = self.actor(cid)
        with self.db(True) as db:
            self.campaign(cid, db)
            if 'snapshot_version' not in dict(args):
                text, files = result_export.export_results(db, actor, cid, browser_reports=self.browser_reports, **selection(args, exporting=True))
            else:
                if set(dict(args)) - {'snapshot_version', 'format'} or len(dict(args)) != len(args):
                    raise ValueError('snapshot_version: укажите снимок без новых фильтров')
                text, files = result_export.repeat_export(db, actor, dict(args)['snapshot_version'], self.browser_reports)
        if kind == 'json':
            return text.encode('utf-8'), 'application/json', 'results.json'
        return archive_csv(files), 'application/zip', 'results.zip'

    def refusals(self, cid, run_id=None):
        actor = self.actor(cid)
        with self.db() as db:
            self.campaign(cid, db)
            store = RefusalStore(db, now)
            rows = []
            for run, in db.execute('''SELECT run_id FROM attempt_runs WHERE owner_id=? AND campaign_id=?
                                     AND (? IS NULL OR run_id=?)''', (self.owner, cid, run_id, run_id)):
                for refusal in store.list_refusals(actor, dict(actor, run_id=run)):
                    line = evidence.addressed_refusal(db, refusal)
                    rows.append(dict(refusal, run_id=run,
                        scope='owner' if refusal['reason'] == 'do_not_call' else 'campaign',
                        source_id=line['utterance_id'] if line else None))
            return dict(rows=sorted(rows, key=lambda r: r['occurred_at'], reverse=True))

    def history(self, cid, contact_id=None, run_id=None):
        with self.db() as db:
            self.campaign(cid, db)
            actor = self.actor(cid)
            rows = evidence.list_attempts(db, actor, contact_id, run_id=run_id or None, include_contact=True)
            if self.browser_reports and contact_id is None:
                tests = self.browser_reports.attempts(dict(actor, run_id=run_id) if run_id else actor)
                rows += [attempt.summary() for attempt in tests]
                rows.sort(key=lambda row: row['started_at'] or '')
            return dict(rows=rows)

    def detail(self, cid, aid):
        with self.db() as db:
            self.campaign(cid, db)
            actor = self.actor(cid)
            test = self.browser_reports.attempt(actor, aid) if self.browser_reports else None
            if test:
                return test.detail()
            current = evidence.get_evidence(db, actor, aid)
            from integration.actions import action_receipt_history
            receipts = action_receipt_history(db, actor, aid)
            if receipts:
                # Current operational history augments the report only. The
                # accepted finish and its original result/provenance remain frozen.
                current['action_receipt_history'] = receipts
                current['tools'].extend(receipts)
                current['sources'].extend(dict(source_id=item['source_id'],kind='tool_receipt',
                    tool_call_id=item['tool_call_id']) for item in receipts if item.get('source_id'))
            return current

    def source(self, cid, aid, source_id):
        with self.db() as db:
            self.campaign(cid, db)
            test = self.browser_reports.attempt(self.actor(cid), aid) if self.browser_reports else None
            if test:
                return test.source(source_id)
            if source_id.startswith('action-receipt:'):
                from integration.actions import action_receipt_source
                return action_receipt_source(db,self.actor(cid),aid,source_id)
            return evidence.resolve_source(db, self.actor(cid), aid, source_id)

    def audio(self, cid, aid, track_id, requested=None):
        with self.db() as db:
            self.campaign(cid, db)
            test = self.browser_reports.attempt(self.actor(cid), aid) if self.browser_reports else None
            if test:
                data, mime = test.audio_path(track_id).read_bytes(), 'audio/wav'
            else:
                data, mime = evidence.get_audio(db, self.actor(cid), aid, track_id)
        code, headers, body = audio_range(data, requested)
        return code, headers, body, mime
