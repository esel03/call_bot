"""Подтверждённое местное время и расчёт свободной мощности без резервирования."""

from copy import deepcopy
from datetime import UTC, date, datetime

from .delivery import (_clock, _convert, _integer, _interval, _utc, calculate_timing,
                       distinct_evidence, evidence_refs, resolve_timezone)
from .funnel import _CALLBACKS, promise_stage, spoken_busy


def confirmed_revision(revisions):
    last = revisions[-1]
    if last.get('repeated') is not True or last.get('confirmed') is not True or not distinct_evidence(last):
        return False
    # При возврате к прежнему часу согласие до промежуточной смены тоже устарело.
    new_refs = set(evidence_refs(last))
    changed = False
    for prior in reversed(revisions[:-1]):
        if not isinstance(prior, dict):
            return False
        if any(prior.get(k) != last.get(k) for k in ('local_date', 'local_time', 'timezone')):
            changed = True
        if changed and not new_refs.isdisjoint(evidence_refs(prior)):
            return False
    return True


def build_promise(agreement, delivery, settings, facts, now):
    now = _utc(now, 'now')
    funnel = facts.get('funnel')
    card = facts.get('card') or {}
    busy = spoken_busy(funnel, card, reported=facts.get('busy'), line=facts.get('technical_status'))
    stage = promise_stage(funnel, facts.get('stage'), busy=busy, card=card, positions=facts.get('positions'))
    base = dict(stage=stage, positions=deepcopy(facts.get('positions', [])))

    def review(reason):
        return dict(base, decision='review', action='manager_review', urgent=True, reason=reason)

    if facts.get('forbidden'):
        return dict(base, decision='blocked', action=None, reason='forbidden')
    revisions = agreement.get('revisions')
    if not isinstance(revisions, list) or not revisions or not isinstance(revisions[-1], dict):
        return review('missing_agreement')
    last = revisions[-1]
    if not confirmed_revision(revisions):
        return review('unconfirmed')
    try:
        agreed = _utc(agreement.get('agreed_at'), 'agreed_at')
        zone = resolve_timezone(facts.get('contact_timezone'), delivery.get('timezone'))
        day = date.fromisoformat(last.get('local_date'))
        local = datetime.combine(day, _clock(last, 'local_time'), zone)
        target = _convert(local, UTC, 'local_time')
        if (local.utcoffset() != local.replace(fold=1).utcoffset()
                or _convert(target, zone, 'local_time') != local):
            return review('ambiguous_or_missing_time')
    except (ValueError, TypeError):
        return review('invalid_local_agreement')
    if agreed > now or target <= agreed:
        return review('agreement_time')
    timing = calculate_timing(delivery, settings, dict(facts, promised_at=target), now)
    if timing['reason'] == 'promised_at outside window':
        return dict(base, decision='offer', action=None, reason=timing['reason'])
    if timing['reason']:
        return review(timing['reason'])
    if not facts.get('compatible', True) or not facts.get('capacity_available', True):
        return review('capacity')
    action = 'callback_evening' if day == agreed.astimezone(zone).date() else 'schedule_date'
    return dict(base, decision='schedule', action=action, reason='confirmed', T=target, D=timing['D'],
                agreed_at=agreed, local_date=day.isoformat(), timezone=zone.key,
                offset=local.isoformat()[-6:])


def prioritize(jobs, capacities, now, protection_minutes=2):
    """Порядок кандидатов, не распределение: выдача требует повторного допуска."""
    now = _utc(now, 'now')
    _interval(protection_minutes, 'protection_minutes')
    remaining = {key: _integer(n, 'capacity', 0) for key, n in capacities.items()}
    ordinary, due, upcoming = [], [], []
    seen = set()
    for job in jobs:
        jid = job['job_id']
        if (jid in seen or job['state'] != 'waiting' or job.get('reservation_id')
                or job.get('forbidden') or not job.get('compatible', True)
                or job.get('run_state', 'running') != 'running' or not job.get('active', True)):
            continue
        seen.add(jid)
        resources = set(job['resources'])
        if not resources:
            continue
        if job.get('action') not in _CALLBACKS:
            if job.get('due_at') is None or _utc(job['due_at'], 'due_at') <= now:
                ordinary.append((jid, resources))
            continue
        start, end = _utc(job['T'], 'T'), _utc(job['D'], 'D')
        if end <= max(start, now):
            continue
        if start <= now:
            if all(capacities.get(key, 0) for key in resources):
                due.append((end, start, jid))
        elif start - now <= _interval(job.get('protection_minutes', protection_minutes), 'protection_minutes'):
            upcoming.append((start, end, jid, resources))

    risk = 0
    for _, _, _, resources in sorted(upcoming):
        if not all(remaining.get(key, 0) for key in resources):
            risk += 1
        for key in resources:
            if remaining.get(key, 0):
                remaining[key] -= 1
    order = [jid for _, _, jid in sorted(due)]
    order.extend(jid for jid, resources in ordinary if all(remaining.get(k, 0) for k in resources))
    protected = {key: n - remaining[key] for key, n in capacities.items()}
    return dict(order=order, protected=protected, remaining=remaining, at_risk=risk)
