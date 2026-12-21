"""Полные настройки доставки и прогноз допуска без выдачи задания."""

import re
import warnings
from copy import deepcopy
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_DEFAULTS = dict(pause_minutes=3, recheck_minutes=15, cross_campaign_minutes=60,
                 lateness_minutes=5, protection_minutes=2, stale_seconds=60,
                 asr_final_seconds=3)


def _integer(value, field, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValueError(f'{field}: ожидается целое ≥ {minimum}')
    return value


def _interval(value, field):
    minimum = 0 if field in ('pause_minutes', 'cross_campaign_minutes') else 1
    _integer(value, field, minimum)
    seconds = value if field.endswith('_seconds') else value * 60
    if seconds > (datetime.max - datetime.min) // timedelta(seconds=1):
        raise ValueError(f'{field}: интервал превышает диапазон дат')
    return timedelta(seconds=seconds)


def _deadline(origin, value, field):
    try:
        return origin + _interval(value, field)
    except OverflowError as exc:
        raise ValueError(f'{field}: срок выходит за диапазон дат') from exc


def resolve_timezone(contact_timezone, campaign_timezone):
    key = campaign_timezone if contact_timezone is None else contact_timezone
    if not isinstance(key, str) or not key.strip():
        raise ValueError('timezone: требуется часовой пояс')
    try:
        return ZoneInfo(key)
    except (ValueError, ZoneInfoNotFoundError, OSError) as exc:
        raise ValueError('timezone: неизвестный часовой пояс') from exc


def _clock(delivery, field):
    value = delivery.get(field)
    if not isinstance(value, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value):
        raise ValueError(f'{field}: требуется HH:MM')
    return time.fromisoformat(value)


def _window(delivery):
    days = delivery.get('days')
    if not isinstance(days, list) or not days or any(type(d) is not int or not 1 <= d <= 7 for d in days):
        raise ValueError('days: требуются дни недели 1–7')
    start = _clock(delivery, 'window_start')
    end = _clock(delivery, 'window_end')
    if start >= end:
        raise ValueError('window_start должен быть раньше window_end')
    if not start <= _clock(delivery, 'evening_start') < end:
        raise ValueError('evening_start вне рабочего окна')
    return days, start, end


def validate_delivery(delivery, profile, available_dids):
    if not isinstance(delivery, dict) or not isinstance(profile, dict):
        raise ValueError('delivery и profile: требуются словари')
    result = deepcopy(delivery)
    line = result.get('line_id')
    if not isinstance(line, str) or not line.strip():
        raise ValueError('line_id: выберите линию')
    for field, source in [('did', 'default_did'), ('timezone', 'timezone')]:
        inherit = result.pop('inherit_' + field, False)
        if type(inherit) is not bool:
            raise ValueError(f'inherit_{field}: требуется логическое значение')
        if inherit:
            if result.get(field) is not None:
                raise ValueError(f'{field}: выберите значение или наследование')
            result[field] = profile.get(source)
    did = result.get('did')
    for allowed in (profile.get('dids'), available_dids):
        if (not isinstance(did, str) or not did.strip() or
                not isinstance(allowed, (list, tuple, set, frozenset)) or did not in allowed):
            raise ValueError('did: выберите доступный номер')
    resolve_timezone(None, result.get('timezone'))
    _window(result)
    for field in ('busy_minutes', 'no_answer_minutes'):
        _interval(result.get(field), field)
    for field in ('attempt_limit', 'weight', 'limit'):
        _integer(result.get(field), field)
    if result['limit'] > _integer(profile.get('limit'), 'profile.limit'):
        raise ValueError('limit: превышен предел профиля')
    return result


def validate_time(settings):
    if not isinstance(settings, dict):
        raise ValueError('settings: требуется словарь')
    for field, value in settings.items():
        if field not in _DEFAULTS:
            raise ValueError(f'{field}: неизвестная настройка TIME')
        _interval(value, field)
    values = _DEFAULTS | settings
    if values['stale_seconds'] <= 10:
        warnings.warn('stale_seconds не больше периода heartbeat: возможны лишние сверки', stacklevel=2)
    return values


def _version(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('values'), dict):
        raise ValueError('values: требуется словарь TIME')
    return _integer(snapshot.get('version'), 'version', 0)


def update_time(current, changes, expected_version):
    version = _version(current)
    if version != _integer(expected_version, 'expected_version', 0):
        raise ValueError('version: устаревшая версия TIME')
    if not isinstance(changes, dict):
        raise ValueError('changes: требуется словарь TIME')
    values = validate_time(current['values'] | changes)
    return {'version': version + 1, 'values': values}


def _convert(value, zone, field):
    try:
        return value.astimezone(zone)
    except OverflowError as exc:
        raise ValueError(f'{field}: дата вне диапазона при смене часового пояса') from exc


def _utc(value, field):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f'{field}: требуется дата и время с часовым поясом')
    return _convert(value, UTC, field)


def _next_open(earliest, zone, days, start, end):
    local = _convert(earliest, zone, 'dial_not_before')
    if local.isoweekday() in days and start <= local.time() < end:
        return earliest
    # При переводе часов начало может повториться или не существовать.
    # Проверяем оба смещения обратным переводом, включая неделю после пропуска.
    for offset in range(15):
        if offset > (datetime.max.date() - local.date()).days:
            raise ValueError('window_start: следующее окно вне диапазона дат')
        day = local.date() + timedelta(days=offset)
        if day.isoweekday() not in days:
            continue
        wall = datetime.combine(day, start, zone)
        # После закрытия окно может открыться снова посередине, при откате часов.
        repeated = (offset == 0 and local.time() >= end and
                    local.utcoffset() > local.replace(fold=1).utcoffset())
        while wall.time() < end and wall.date() == day:
            for fold in (0, 1):
                candidate = _convert(wall.replace(fold=fold), UTC, 'window_start')
                if candidate >= earliest and _convert(candidate, zone, 'window_start') == wall:
                    return candidate
            if not repeated and wall.utcoffset() == wall.replace(fold=1).utcoffset():
                break
            wall += timedelta(minutes=1)
    return None


def _promise_window_end(local, start, end):
    """Первый выход из местного окна, даже если часы перескочили границу."""
    zone = local.tzinfo
    wall = datetime.combine(local.date(), end, zone).replace(fold=local.fold)
    close = _convert(wall, UTC, 'window_end')
    offset = local.utcoffset()
    if _convert(close, zone, 'window_end').utcoffset() == offset:
        return close

    # Переходы IANA заданы с точностью до секунды. Ищем их на шкале UTC.
    left = _convert(local, UTC, 'promised_at').replace(microsecond=0)
    right = close
    while (seconds := (right - left) // timedelta(seconds=1)) > 1:
        middle = left + timedelta(seconds=seconds // 2)
        if _convert(middle, zone, 'window_end').utcoffset() == offset:
            left = middle
        else:
            right = middle
    after = _convert(right, zone, 'window_end')
    if after.date() != local.date() or not start <= after.time() < end:
        return right
    return close


def evidence_refs(record):
    return [record[k].strip() for k in ('change_ref', 'readback_ref', 'confirmation_ref')
            if isinstance(record.get(k), str)]


def distinct_evidence(record):
    refs = evidence_refs(record)
    return len(refs) == len(set(refs))


def _agreement_deadline(proof, promised, local, now):
    if not isinstance(proof, dict) or not distinct_evidence(proof):
        return None
    for key in ('readback_ref', 'confirmation_ref', 'change_ref'):
        if key == 'change_ref' and key not in proof:
            continue
        ref = proof.get(key)
        if not isinstance(ref, str) or not ref.strip():
            return None
    try:
        agreed = _utc(datetime.fromisoformat(proof.get('agreed_at')), 'agreed_at')
        target = _utc(datetime.fromisoformat(proof.get('T')), 'T')
        deadline = _utc(datetime.fromisoformat(proof.get('D')), 'D')
        clock = _clock(proof, 'local_time')
    except (TypeError, ValueError, OverflowError):
        return None
    if (agreed > now or agreed >= target or target != promised or deadline <= target
            or proof.get('timezone') != local.tzinfo.key
            or proof.get('local_date') != local.date().isoformat() or clock != local.time()
            or proof.get('offset') != local.isoformat()[-6:]):
        return None
    return deadline


def calculate_timing(delivery, settings, facts, now):
    """Вычислить границы UTC по исходным фактам, не разрешая сам набор."""
    version = _version(settings)
    values = validate_time(settings['values'])
    earliest = _utc(now, 'now')
    check = None
    deadline = None
    limiter = 'now'

    def constrain(bound, field):
        nonlocal earliest, limiter
        if bound > earliest:
            earliest, limiter = bound, field

    def result(dial=None, reason=None):
        timing = dict(version=version, next_check_at=check, dial_not_before=dial, reason=reason,
                      limiter=reason or ('window' if dial > earliest else limiter))
        if deadline is not None:
            timing['D'] = deadline
        return timing

    if facts.get('forbidden'):
        return result(reason='forbidden')
    attempts = _integer(facts.get('attempts', 0), 'attempts', 0)
    if attempts >= _integer(delivery.get('attempt_limit'), 'attempt_limit'):
        return result(reason='attempt_limit')
    if 'promised_at' not in facts and 'conflict_at' in facts:
        if facts['conflict_at'] is None:
            return result(reason='conflict_at')
        check = _deadline(_utc(facts['conflict_at'], 'conflict_at'), values['recheck_minutes'], 'recheck_minutes')
        constrain(check, 'recheck_minutes')
    recheck = 'promised_at' in facts and 'time_agreement' in facts
    try:
        zone = resolve_timezone(facts.get('contact_timezone'), delivery.get('timezone'))
    except ValueError:
        return result(reason='agreement_mismatch' if recheck else 'timezone')
    days, start, end = _window(delivery)
    if 'promised_at' in facts:
        if facts['promised_at'] is None:
            return result(reason='agreement_mismatch' if recheck else 'promised_at')
        promised = _utc(facts['promised_at'], 'promised_at')
        local = _convert(promised, zone, 'promised_at')
        if recheck:
            agreed_end = _agreement_deadline(facts['time_agreement'], promised, local, now)
            if agreed_end is None or facts.get('due_at') != promised:
                return result(reason='agreement_mismatch')
        if local.isoweekday() not in days or not start <= local.time() < end:
            return result(reason='promised_at outside window')
        limits = dict(lateness_minutes=_deadline(promised, values['lateness_minutes'], 'lateness_minutes'),
                      window_end=_promise_window_end(local, start, end))
        if facts.get('run_end') is not None:
            limits['run_end'] = _utc(facts['run_end'], 'run_end')
        if recheck:
            limits['agreement_deadline'] = agreed_end
        boundary = min(limits, key=limits.get)
        deadline = limits[boundary]
        constrain(promised, 'promised_at')
    # Неизвестная граница запрещает набор, но не скрывает уже доказанный пропуск слота.
    missing = None
    for field in ('run_start', 'due_at', 'released_at', 'hold_until'):
        if field in facts:
            if facts[field] is None:
                missing = missing or field
                continue
            constrain(_utc(facts[field], field), 'released_at' if field == 'hold_until' else field)

    outcome = facts.get('outcome')
    if outcome in ('busy', 'no_answer'):
        if facts.get('ended_at') is None:
            missing = missing or 'ended_at'
        else:
            retry = outcome + '_minutes'
            ended = _utc(facts['ended_at'], 'ended_at')
            constrain(_deadline(ended, delivery.get(retry), retry), retry)
    elif outcome in ('failed', 'rejected'):
        return result(reason=outcome)
    for field in ('ended_at', 'cross_campaign_ended_at'):
        if field in facts:
            if facts[field] is None:
                missing = missing or field
                continue
            ended = _utc(facts[field], field)
            constrain(_deadline(ended, values['pause_minutes'], 'pause_minutes'), 'pause_minutes')
            if field == 'cross_campaign_ended_at':
                constrain(_deadline(ended, values['cross_campaign_minutes'], 'cross_campaign_minutes'),
                          'cross_campaign_minutes')

    if deadline is not None and earliest >= deadline:
        return result(reason=boundary)
    if missing:
        return result(reason=missing)
    if deadline is not None:
        actual = _convert(earliest, zone, 'dial_not_before')
        if actual.date() != local.date() or not start <= actual.time() < end:
            return result(reason='window_end')
        return result(earliest)
    else:
        dial = _next_open(earliest, zone, days, start, end)
        if dial is None:
            return result(reason='window')
    if facts.get('run_end') is not None and dial >= _utc(facts['run_end'], 'run_end'):
        return result(reason='run_end')
    return result(dial)
