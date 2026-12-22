"""50–51. Check independent, redacted observations, never a provider's bare success flag.

Times within a trace are integer milliseconds on the same aligned recording clock.
DID, target and ID values in this protocol are stable opaque aliases, not numbers.
"""

from collections import Counter
import re

from .release_matrix import MODES


class Violation(ValueError):
    """Measured failure (as distinct from a missing measurement)."""


def require(condition, label='incomplete'):
    if not condition:
        raise ValueError(label)


def conforms(condition, label):
    if not condition:
        raise Violation(label)


def text(value):
    return type(value) is str and bool(value.strip())


def fields(data, keys):
    require(isinstance(data, dict) and all(text(data.get(k)) for k in keys.split()))


def flags(data, yes='', no=''):
    require(all(data.get(k) is True for k in yes.split()) and
            all(data.get(k) is False for k in no.split()))


def ms(value):
    require(type(value) is int and value >= 0, 'clock')
    return value


def unique(values):
    return type(values) is list and all(map(text, values)) and len(set(values)) == len(values)


def carrier(value):
    require(text(value))
    normalized = re.sub('[^a-zа-я0-9]', '', value.casefold())
    normalized = normalized.translate(str.maketrans('ехо', 'exo'))
    require(normalized and not any(word in normalized for word in ('exolve', 'экзoлв', 'эксoлв')))


def conversation(call, real_line):
    fields(call, 'job_id attempt_id call_id line_id recipient manager campaign run did result_id')
    flags(call, 'duplex ended_by_line one_result')
    if real_line:
        fields(call, 'displayed_did')
        conforms(call['did'] == call['displayed_did'], 'DID')
    start, answer, end = (ms(call[k]) for k in ('started_at', 'answered_at', 'ended_at'))
    conforms(ms(call['sent_at']) <= start <= answer < end and ms(call['spent']) == 1, 'timeline')
    return answer, end


def overlap(calls, mode, real_line):
    require(type(calls) is list and len(calls) == 2)
    (a, b), (c, d) = [conversation(item, real_line) for item in calls]
    left, right = max(a, c), min(b, d)
    conforms(left < right, 'only ringing')
    x, y = calls
    for k in ('job_id', 'call_id', 'line_id', 'attempt_id', 'recipient', 'result_id'):
        conforms(x[k] != y[k], 'shared identity')
    if mode != 'independent':
        for key, same in [('manager', mode != 'dual'), ('campaign', mode == 'contacts'),
                          ('run', mode == 'contacts')]:
            conforms((x[key] == y[key]) == same, 'wrong parallelism')
    if mode == 'dual':
        conforms(x['did'] != y['did'], 'one DID')
        fields(x, 'script voice base')
        fields(y, 'script voice base')
        conforms(all(x[k] != y[k] for k in ('script', 'voice', 'base')), 'same profile')
    for item in calls:
        flags(item, 'meaningful')
        conforms(left <= ms(item['speech_start']) < ms(item['speech_end']) <= right, 'no speech in overlap')
    return left, right


def line(case, data, trace):
    route, probe, variant = case['route'], case['probe'], case['variant']
    real = route == 'L'
    flags(trace, 'independent')
    if not real:
        flags(trace, 'private pjsip linphone', 'public_sip public_rtp public_ari sim external_route')
        if variant == 'echo':
            flags(trace, 'echo', 'models')
            return
        flags(trace, 'ari external_media media_ws')
        if variant == 'media':
            flags(trace, 'duplex interrupted', 'models')
            return
        if variant == 'models':
            flags(trace, 'stt tts llm vad')
    else:
        carrier(trace['provider'])
        flags(trace, 'connected listed')
        require(trace['transport'] in ('sip', 'api'))
        if variant in ('sip', 'api'):
            require(trace['transport'] == variant)
            flags(trace, 'queue_control events duplex clear capacity')
            ms(trace['latency_ms'])
    require(type(trace['calls']) is list)
    calls = trace['calls']
    if variant in ('missing-did', 'codec') or (probe == 'NТ5' and variant == 'line') or (
            probe == 'AC-MP-11' and variant == 'before'):
        flags(data, 'held')
        conforms(not calls and ms(trace['commands']) == 0, 'unexpected dial')
        return
    if real:
        require(unique(trace['dids']) and len(trace['dids']) >= 2)
        require(all(c['did'] in trace['dids'] for c in calls))
    if variant in ('shared', 'single-channel') or probe in ('NТ1', 'AC-MP-10') and variant != 'distinct':
        flags(data, 'waiting')
        conforms(len(calls) == ms(trace['commands']) == 1, 'extra dial')
        conversation(calls[0], real)
        return
    if probe in ('AC-F-19', 'AC-MP-19', 'AC-MP-04', 'AC-MP-05', 'AC-MP-14', 'NТ2') or variant == 'distinct':
        mode = {'two-contacts': 'contacts', 'two-campaigns': 'campaigns', 'dual': 'dual',
                'pause': 'dual'}.get(variant, 'independent')
        conforms(ms(trace['commands']) == 2, 'extra command')
        left, right = overlap(calls, mode, real)
        if variant == 'pause':
            conforms(left <= ms(data['paused_at']) < ms(calls[1]['speech_end']) <= right, 'pause')
            flags(data, 'peer_continues peer_admitted')
        if mode == 'campaigns':
            conforms(ms(data['third_start']) >= right and ms(data['third_count']) == 1, 'capacity')
        return
    if (probe in ('AC-F-04', 'VA-01', 'VA-02', 'VA-03', 'VA-07', 'VТ3', 'VТ4', 'AC-F-09')
            or variant == 'speech'):
        require(len(calls) == 1 and ms(trace['commands']) == 1)
        conversation(calls[0], real)
        if variant in ('caller-hangup', 'peer-hangup'):
            require(trace['hangup'] == variant)
        if probe in ('AC-F-09', 'VA-03'):
            flags(trace, 'drained tasks_finished new_audible', 'old_returned')
            conforms(ms(trace['new_epoch']) > ms(trace['old_epoch']), 'stale playback')
            origin = ms(trace['speech_start'])
            for name in ('llm_end', 'tts_end', 'queues_empty', 'gateway_empty'):
                conforms(0 <= ms(trace[name]) - origin <= 500, 'actual cancellation')
            if not real:
                for k in ('flush_sent', 'supported', 'passthrough'):
                    require(type(trace[k]) is bool)
                conforms(trace['flush_sent'] == (trace['supported'] and not trace['passthrough']), 'flush')
    elif probe == 'AC-F-05' or (probe == 'VA-06' and variant == 'busy'):
        conforms(ms(trace['commands']) == len(calls) == 2, 'retry count')
        first, retry = calls
        fields(first, 'attempt_id job_id line_id')
        fields(retry, 'attempt_id job_id line_id')
        require(first['outcome'] in ('no_answer', 'busy') and first.get('call_id') is None)
        if variant != 'late':
            require(first['outcome'] == variant.replace('-', '_'))
        interval = 300000 if first['outcome'] == 'busy' else 540000
        conforms(ms(retry['started_at']) >= ms(first['ended_at']) + interval and
                 first['attempt_id'] != retry['attempt_id'] and first['job_id'] != retry['job_id'], 'retry')
    else:
        require(ms(trace['commands']) >= len(calls))
        fields(trace, 'event_id outcome')
        if probe in ('NТ7', 'NТ8', 'NТ9', 'VA-06'):
            flags(trace, 'gate_checked')
        else:
            require(calls)
        if probe == 'AC-MP-11':
            flags(trace, 'stop_requested reconciled')
    if variant in ('silence', 'machine'):
        require(trace['reason'] == variant)
        conforms([ms(v) for v in trace['durations_ms']] == [7990, 8000, 8010] and
                 [ms(v) for v in trace['hangups']] == [0, 0, 1], 'threshold')


def rest(case, data, journal):
    flags(journal, 'independent live')
    requests, effects = journal['requests'], journal['effects']
    require(type(requests) is list and type(effects) is list)
    if case['variant'] == 'revoke':
        flags(data, 'revoked')
        conforms(not requests and not effects and data['tool_calls'] == [], 'revoked effect')
        return
    require(requests)
    calls = [r['tool_call_id'] for r in requests]
    require(unique(calls) and calls == data['tool_calls'])
    for request in requests:
        fields(request, 'kind resource')
        require(request['kind'] in ('read', 'write', 'reconcile'))
        if request['kind'] == 'write':
            fields(request, 'idempotency_key consent_id')
            require(request['idempotency_key'] not in calls)
    writes = {r['tool_call_id']: r for r in requests if r['kind'] == 'write'}
    for effect in effects:
        fields(effect, 'tool_call_id idempotency_key external_id')
        require(effect['external_id'] not in calls and effect['external_id'] != effect['idempotency_key'])
        require(writes[effect['tool_call_id']]['idempotency_key'] == effect['idempotency_key'])
    require(unique([e['idempotency_key'] for e in effects]))
    probe, variant = case['probe'], case['variant']
    if probe == 'AC-F-11':
        op, delay, state = variant.split('-')
        require(requests[0]['kind'] == op and journal['delay'] == delay)
        wait = ms(data['wait_end']) - ms(data['sent_at'])
        conforms(0 <= wait <= 3000, 'wait')
        if state == 'active':
            conforms(wait == (3000 if delay == 'lost' else min(3000, int(delay))), 'wait ended early')
        else:
            require(ms(data['hangup_at']) == ms(data['wait_end']))
        heard = [ms(t) - data['sent_at'] for t in data['bridges']]
        conforms((len(heard) == 1 and 1000 < heard[0] <= wait) if wait > 1000 else not heard, 'bridge')
        conforms(len(effects) <= int(op == 'write'), 'duplicate')
        if op == 'write' and delay in ('lost', '3010'):
            flags(data, 'reconcile')
    elif probe in ('AC-F-10', 'AC-F-18', 'VA-08'):
        conforms(not effects and not writes, 'read side effect')
        if variant in ('empty', 'stale', 'conflict'):
            flags(data, no='spoken_as_fact')
        else:
            fields(data, 'source_id')
            flags(data, 'fresh')
    elif variant == 'no-id':
        require(requests[0]['kind'] == 'write' and 200 <= ms(requests[0]['status']) < 300
                and requests[0].get('external_id') in (None, ''))
        flags(data, 'reconcile', 'success_spoken')
        conforms(len(effects) <= 1, 'duplicate')
    else:
        if variant in ('replace', 'decline', 'late-id', 'reversed'):
            from .operations import alternatives
            old = next(r for r in requests if r['kind'] == 'write')
            require(ms(old['status']) == 409)
            pos = requests.index(old)
            verify, fresh = requests[pos + 1:pos + 3]
            require(verify['kind'] == 'reconcile' and verify['idempotency_key'] == old['idempotency_key']
                    and verify['excluded'] is True and fresh['kind'] == 'read')
            require(ms(old['received_at']) <= ms(verify['sent_at']) <= ms(verify['received_at'])
                    <= ms(fresh['sent_at']) <= ms(fresh['received_at']))
            options = alternatives(old, fresh['options'], fresh['tool_call_id'])
            require(options)
            if variant == 'decline':
                conforms(len(writes) == 1 and not effects, 'declined')
                return
            new = requests[pos + 3]
            require(new['kind'] == 'write' and new['idempotency_key'] != old['idempotency_key'] and
                    new['consent_id'] != old['consent_id'] and len(writes) == 2)
            require(dict(new['terms'], resource=new['resource'], tool_call_id=fresh['tool_call_id']) in options)
            require(ms(fresh['received_at']) <= ms(data['difference_at']) < ms(data['consent_at'])
                    <= ms(new['sent_at']))
            conforms(len(effects) == 1 and effects[0]['tool_call_id'] == new['tool_call_id'], 'replacement')
        if variant == 'retry':
            require(len(writes) == 2 and len({w['idempotency_key'] for w in writes.values()}) == 1)
            require(len({w['body_sha256'] for w in writes.values()}) == 1)
        conforms(len(effects) == 1, 'effect count')
        require(effects[0]['external_id'] == data['external_id'])
        if variant in ('late-id', 'late'):
            require(ms(data['id_at']) > ms(data['hangup_at']))
            flags(data, no='success_spoken redial')
        elif variant == 'restart-effect':
            flags(data, 'restarted reconciled')
            require(any(r['kind'] == 'reconcile' and r['idempotency_key'] == effects[0]['idempotency_key']
                        for r in requests))
        elif variant in ('replace', 'retry'):
            conforms(ms(data['success_at']) >= ms(data['id_at']), 'promise before ID')


def cloud(case, data, journal):
    from .data_policy import CHECK_PURPOSES, FILTER_VERSION
    flags(journal, 'independent')
    flags(data, 'synthetic', 'audio pii transcript enterprise_id credentials')
    require(data['filter_version'] == FILTER_VERSION and type(journal['requests']) is list)
    count = ms(journal['egress'])
    require(count == len(journal['requests']))
    if case['variant'] in ('synthetic', 'slow'):
        require(data['mode'] == 'CLOUD_SYNTHETIC' and journal['provider'] == 'DeepSeek')
        require({r['purpose'] for r in journal['requests']} == {'dialog_plan', *CHECK_PURPOSES})
        require(unique([r['request_id'] for r in journal['requests']]))
        for r in journal['requests']:
            flags(r, 'approved real_response')
    elif case['variant'] in ('before', 'during'):
        flags(data, 'disconnected fallback', 'redial')
        conforms(ms(journal['after_disconnect']) == 0, 'egress')
    else:
        conforms(count == 0, 'egress')


def audio(data, mode, real_line):
    """30 + 10 in one cell. Do not combine reruns, routes or load profiles."""
    require(mode in MODES and data['mode'] == mode)
    fields(data, 'series_id corpus warmup hardware models codec load settings sync_start sync_end')
    flags(data, 'real_audio synchronized', 'adr003')
    uncertainty = ms(data['error_ms'])
    require(ms(data['drift_ms']) <= uncertainty)
    if ms(data['system_misses']):
        raise Violation('missed response')
    require(ms(data['lost_marks']) == 0)
    regular, stops = data['ordinary'], data['interruptions']
    require(type(regular) is list and type(stops) is list and len(regular) == 30 and len(stops) == 10)
    require(unique([r['episode_id'] for r in regular + stops]))
    calls = data['calls']
    require(type(calls) is list)
    if mode == 'solo':
        require(len(calls) == 1)
        begin, end = conversation(calls[0], real_line)
    else:
        begin, end = overlap(calls, mode, real_line)
    for samples in (regular, stops):
        require(Counter(r['call_id'] for r in samples) ==
                Counter({c['call_id']: len(samples) // len(calls) for c in calls}))
    times, tasks, drains, tails = [], [], [], []
    for row in regular:
        flags(row, 'meaningful', 'business_api filler greeting')
        at, heard = ms(row['speech_end']), ms(row['audible_at'])
        require(begin <= at <= heard < end)
        times.append(heard - at)
    for row in stops:
        flags(row, 'llm_active tts_active confirmed_empty')
        at = ms(row['speech_start'])
        require(begin <= at < end)
        for key, mandatory, target in [('task_ends', {'llm', 'tts'}, tasks),
                                        ('empty_at', {'local', 'player', 'gateway'}, drains)]:
            require(mandatory <= row[key].keys())
            for stamp in row[key].values():
                require(at <= ms(stamp) <= end)
                target.append(stamp - at)
        tail = row['last_old_sound']
        if tail is None:
            flags(row, 'no_old_sound')
        else:
            require(at <= ms(tail) <= end)
            tails.append(tail - at)
    times.sort()
    result = dict(p90_ms=times[26], rank=27, n=30,
                  within_1500_pct=100 * sum(t <= 1500 for t in times) / len(times),
                  task_max_ms=max(tasks), drain_max_ms=max(drains), tails_ms=tails)
    limits = [(times[26], 2000), (max(tasks), 500), (max(drains), 500)]
    if any(v - uncertainty > limit for v, limit in limits):
        result['status'] = 'НАРУШЕНИЕ'
    elif any(v + uncertainty > limit for v, limit in limits):
        result['status'] = 'НЕ ПОДТВЕРЖДЕНО'
    else:
        result['status'] = 'ПОДТВЕРЖДЕНО'
    return result
