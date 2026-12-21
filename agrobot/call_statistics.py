"""Read-only campaign overview. Historical attempts and current review cards have different scopes."""

from collections import Counter
from itertools import chain
from datetime import datetime, time, timedelta, timezone
import json

from . import evidence, publication, result_export
from .delivery import resolve_timezone


_DAY = timedelta(days=1)
_COUNTS = ('calls', 'answered', 'measured', 'eligible', 'callbacks', 'refusals', 'non_target',
           'do_not_call', 'missing_results', 'invalid_durations')
# All three joins are 1:0..1. No joins to individual events, items, or audio.
_QUERY = '''SELECT a.attempt_id,a.run_id,a.manager_id,a.campaign_id,a.contact_id,a.call_id,
             a.started_at,a.answered_at,a.ended_at,e.body,e.digest,p.decision_id,p.next_job_id,f.reason
          FROM (''' + evidence._ATTEMPTS + ''') a
          LEFT JOIN evidence_results e ON e.attempt_id=a.attempt_id
          LEFT JOIN post_call_results p ON p.attempt_id=a.attempt_id AND p.run=a.run
                                        AND p.contact_id=a.contact_id
          LEFT JOIN refusals f ON f.attempt_id=a.attempt_id
          WHERE a.started_at IS NOT NULL AND julianday(a.started_at)>=julianday(?)
            AND julianday(a.started_at)<julianday(?)'''


def periods(instant, zone, days, end, *, include_today=False):
    """Two consecutive half-open local calendar intervals, even on a clock change."""
    today = instant.astimezone(zone).date()
    if end is not None and end >= today:
        raise ValueError('end: выберите завершённый день кампании')
    stop = end + _DAY if end else today + _DAY if include_today else today
    try:
        start = stop - 2 * days * _DAY
        # A second of margin accommodates SQLite rounding sub-millisecond offsets.
        lower = datetime.combine(start, time.min, zone).astimezone(timezone.utc) - timedelta(seconds=1)
        upper = datetime.combine(stop, time.min, zone).astimezone(timezone.utc) + timedelta(seconds=1)
    except OverflowError:
        raise ValueError('end: период выходит за допустимые границы') from None
    return start, stop, lower.isoformat(), upper.isoformat()


def _timestamp(value):
    point = datetime.fromisoformat(value)
    if point.tzinfo is None:
        raise ValueError('Требуется часовой пояс')
    return point


def iter_attempts(db, actor, cid, zone, bounds):
    start, stop, lower, upper = bounds
    for row in db.execute(_QUERY, (*evidence._scope(actor, cid), lower, upper)):
        if not evidence._visible(actor, row):
            continue
        day = _timestamp(row['started_at']).astimezone(zone).date()
        if not start <= day < stop:
            continue
        yield (day - start).days, row, _card(row)


def _card(row):
    if row['body'] is None:
        return None
    card = evidence._verified_result(row['body'], row['digest'])
    if not isinstance(card, dict) or any(type(card[k]) is not type(row[k]) or card[k] != row[k]
                                         for k in evidence._IDS):
        raise ValueError('Нарушена привязка результата')
    return card


def _callback(row, card):
    # The successor may already have been executed or replaced. Use the original receipt.
    plan = card.get('plan_ref') or {}
    action = card.get('axes', {}).get('next_action')
    if card.get('mode') == 'browser_test':
        return bool(action in ('callback_evening', 'schedule_date') and plan.get('basis') == action
                    and plan.get('due_at') and plan.get('agreement_ref'))
    agreement = plan.get('time_agreement') or {}
    return bool(row['decision_id'] and card.get('decision_id') == row['decision_id']
                and action in ('callback_evening', 'schedule_date') and plan.get('basis') == action
                and row['next_job_id'] and plan.get('job_id') == row['next_job_id']
                and plan.get('due_at') and all(agreement.get(k) for k in
                                              ('agreed_at', 'readback_ref', 'confirmation_ref')))


def _stage(card):
    return card.get('stage') or card.get('axes', {}).get('stage')


def _count(counts, row, card, goal):
    counts['calls'] += 1
    if 'mode' in row.keys() and row['mode'] == 'browser_test':
        counts['test_calls'] += 1
    if row['reason']:
        counts['refusals'] += 1
        counts[row['reason']] += 1
    if not row['answered_at']:
        return
    counts['answered'] += 1
    if card and _callback(row, card):
        counts['callbacks'] += 1
    if not row['ended_at']:
        return
    duration = _timestamp(row['ended_at']) - _timestamp(row['answered_at'])
    if duration < timedelta():
        counts['invalid_durations'] += 1
    else:
        counts['measured'] += 1
        counts['talk_us'] += duration // timedelta(microseconds=1)
    if card is None:
        counts['missing_results'] += 1
        return
    counts['eligible'] += 1
    status = card.get('refusal_status', card.get('axes', {}).get('refusal_status', card.get('activity')))
    if goal is not None and _stage(card) == goal and not row['reason'] and status in (None, 'active'):
        counts['goal_hits'] += 1


def _metrics(c, goal, include_tests=False):
    values = {key: c[key] for key in _COUNTS}
    if include_tests:
        values['test_calls'] = c['test_calls']
    talk = c['talk_us'] / 1_000_000
    return dict(values, talk_sec=talk, avg_talk_sec=talk / c['measured'] if c['measured'] else None,
                answer_rate_pct=100 * c['answered'] / c['calls'] if c['calls'] else None,
                goal_hits=c['goal_hits'] if goal is not None else None,
                conversion_pct=100 * c['goal_hits'] / c['eligible'] if goal is not None and c['eligible'] else None)


def aggregate(attempts, start, days, goal, *, include_tests=False):
    buckets = [Counter() for _ in range(2 * days)]
    for index, row, card in attempts:
        _count(buckets[index], row, card, goal)
    windows = {}
    for name, offset in (('previous', 0), ('current', days)):
        period = buckets[offset:offset + days]
        total = Counter()
        for day in period:
            total.update(day)
        totals = _metrics(total, goal, include_tests)
        points = [_metrics(day, goal, include_tests) for day in period]
        windows[name] = dict(start=(start + offset * _DAY).isoformat(),
                             end=(start + (offset + days - 1) * _DAY).isoformat(), totals=totals,
                             series={k: [point[k] for point in points] for k in totals})
    return windows


def empty_review():
    return dict(scope='campaign', total=0, subject_label='Предмет', rows=[])


def _subject(view, card, row):
    """Interpret positions using their own published schema. Never guess a domain-specific key."""
    if row['snapshot_id']:
        if not row['snapshot']:
            return None, '—'
        view = json.loads(row['snapshot'])
        if any(view.get(k) != row[k] for k in ('campaign_id', 'manager_id', 'snapshot_id')):
            return None, '—'
    for key in ('manager_id', 'config_version', 'snapshot_id'):
        if card.get(key) is not None and card[key] != view.get(key):
            return None, '—'
    blocks = view['blocks']
    table = blocks['funnel'].get('positions_field')
    schema = next((f for f in blocks['schema']['fields']
                   if f.get('key') == table and f.get('type') == 'array<object>'), None)
    items = card.get('tables', {}).get(table, [])
    if not schema or not items:
        return None, '—'
    for item in items:
        for field in schema['fields']:
            if field.get('type') not in ('string', 'enum'):
                continue
            value = item['fields'].get(field['key'], {}).get('value')
            if isinstance(value, str) and value.strip():
                suffix = f' +{len(items) - 1}' if len(items) > 1 else ''
                return schema.get('label'), value.strip()[:80] + suffix
    return None, '—'


def _preview_rows(db, actor, cid, review_ids=None):
    # Apply visibility *before* limiting. Fetch material only for the five selected attempts.
    params = list(evidence._scope(actor, cid))
    clauses = []
    for key in ('manager_id', 'run_id'):
        if key in actor:
            clauses.append(f'a.{key} IS ?')
            params.append(actor[key])
    if review_ids is None:
        clauses.append('a.started_at IS NOT NULL')
    else:
        clauses.append('a.attempt_id IN (SELECT value FROM json_each(?))')
        params.append(json.dumps(list(review_ids)))
    return db.execute('''SELECT q.*,s.body AS snapshot,e.body,e.digest FROM (
                           SELECT a.attempt_id,a.started_at,a.status,a.enterprise,a.contact_id,a.snapshot_id,
                                  a.campaign_id,a.manager_id,a.run_id,a.call_id,a.owner_id
                           FROM (''' + evidence._ATTEMPTS + ''') a WHERE ''' + ' AND '.join(clauses) + '''
                           ORDER BY julianday(a.started_at) DESC,a.attempt_id DESC LIMIT 5
                         ) q
                         LEFT JOIN config_snapshots s ON s.owner_id=q.owner_id AND s.snapshot_id=q.snapshot_id
                         LEFT JOIN evidence_results e ON e.attempt_id=q.attempt_id
                         ORDER BY julianday(q.started_at) DESC,q.attempt_id DESC''', params)


def _contact(row):
    return (row['enterprise'] or '').strip() or f"Контакт №{row['contact_id']}"


def recent_preview(db, actor, cid, view):
    rows = []
    for row in _preview_rows(db, actor, cid):
        card = _card(row)
        subject, action = '—', None
        if card is not None:
            _, subject = _subject(view, card, row)
            action = card.get('next_action') or card.get('axes', {}).get('next_action') or card.get('action')
            if action is not None and not isinstance(action, str):
                raise ValueError('Некорректное действие')
        rows.append(dict(attempt_id=row['attempt_id'], contact=_contact(row), subject=subject,
                         status=row['status'], next_action=action, started_at=row['started_at']))
    return rows


def review_preview(db, actor, cid, view):
    # Apply the filter *after* picking the latest result per run/contact, just as in the funnel.
    cards = result_export.list_results(db, actor, cid, filters={'next_action': 'manager_review'})
    result = empty_review()
    if not cards:
        return result
    by_id = {card['attempt_id']: card for card in cards}
    result['total'] = len(by_id)
    labels = set()
    for row in _preview_rows(db, actor, cid, by_id):
        card = by_id[row['attempt_id']]
        label, subject = _subject(view, card, row)
        if label:
            labels.add(label)
        result['rows'].append(dict(attempt_id=row['attempt_id'], contact=_contact(row), subject=subject,
                                   stage=_stage(card), started_at=row['started_at']))
    if len(labels) == 1:
        result['subject_label'] = labels.pop()
    return result


def overview(db, actor, cid, instant, *, days, end, goal_stage, browser_reports=None):
    view = publication.current_view(db, *evidence._scope(actor, cid))
    zone = resolve_timezone(None, view['delivery']['timezone'])
    goals = view['blocks']['funnel']['stages']
    if goal_stage is not None and goal_stage not in goals:
        raise ValueError('goal_stage: этап отсутствует в опубликованной воронке')
    bounds = periods(instant, zone, days, end, include_today=browser_reports is not None)
    try:
        attempts = iter_attempts(db, actor, cid, zone, bounds)
        tests = []
        if browser_reports is not None:
            for attempt in browser_reports.attempts(actor):
                row = attempt.summary()
                row['reason'] = attempt.capture.refusal_reason if attempt.capture else None
                row['snapshot'] = json.dumps(attempt.snapshot)
                tests.append((row, attempt.result()))
        start, stop, _, _ = bounds
        test_period = [((day - start).days, row, card) for row, card in tests
                       if start <= (day := _timestamp(row['started_at']).astimezone(zone).date()) < stop]
        windows = aggregate(chain(attempts, test_period), start, days, goal_stage,
                            include_tests=browser_reports is not None)
        review = review_preview(db, actor, cid, view)
        recent = recent_preview(db, actor, cid, view)
        for row, card in tests:
            label, subject = _subject(view, card, row) if card else (None, '—')
            info = dict(attempt_id=row['attempt_id'], contact=row['enterprise'], subject=subject,
                        started_at=row['started_at'], mode='browser_test')
            recent.append(dict(info, status=row['status'], next_action=card['next_action'] if card else None))
            if card and card['next_action'] == 'manager_review':
                review['total'] += 1
                review['rows'].append(dict(info, stage=_stage(card)))
                if label and review['subject_label'] == 'Предмет':
                    review['subject_label'] = label
        recent = sorted(recent, key=lambda row: (_timestamp(row['started_at']), row['attempt_id']), reverse=True)[:5]
        review['rows'] = sorted(review['rows'], key=lambda row: (_timestamp(row['started_at']), row['attempt_id']), reverse=True)[:5]
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        # Do not expose a damaged result, transcript, or raw database value to the browser.
        raise ValueError('statistics: не удалось проверить сохранённые данные') from None
    return dict(state='ready', campaign_id=cid, timezone=zone.key, days=days, goal_stage=goal_stage,
                goal_options=goals, review=review, recent=recent, **windows)
