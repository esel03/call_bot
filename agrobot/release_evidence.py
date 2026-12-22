"""One evidence directory per immutable build. Never execute instructions in an artifact."""

from datetime import UTC, datetime, timedelta
import json
import io
import re
from uuid import uuid4
import wave

from .release_contract import EXCLUSIONS, SAFE, sha
from .release_probes import (Violation, audio, carrier, cloud, conforms, fields, flags,
                             line, ms, require, rest, text, unique)

OPEN = 'НЕ ПОДТВЕРЖДЕНО'
FAIL = 'НАРУШЕНИЕ'
OK = 'ПОДТВЕРЖДЕНО'
ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, StopIteration,
          OverflowError, RecursionError)
SCOPES = {'T': {'private_sip'}, 'L': {'line', 'did', 'recipient'}, 'R': {'controlled_rest'},
          'cloud': {'deepseek', 'export_fields'}, 'models': {'local_models'},
          'audio-T': {'private_sip', 'local_models', 'recording'},
          'audio-L': {'line', 'did', 'recipient', 'local_models', 'recording'}}


def current():
    return datetime.now(UTC)


def stamp(value):
    require(text(value) and 'T' in value)
    t = datetime.fromisoformat(value)
    require(t.utcoffset() == timedelta(0) and t <= current())
    return t


def _pairs(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), 'duplicate JSON key')
    return result


def _bad_float(value):
    raise ValueError('non-finite')


def decode(blob):
    return json.loads(blob.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_bad_float)


def same_json(a, b):
    # Python equality conflates False/0 and True/1, including inside nested payloads.
    return json.dumps(a, allow_nan=False, sort_keys=True) == json.dumps(b, allow_nan=False, sort_keys=True)


def read(folder, name, digest=None):
    require(text(name) and re.fullmatch(r'[A-Za-z0-9А-Яа-я][\w.-]{0,180}', name))
    path = folder / name
    require(not folder.is_symlink() and not path.is_symlink() and path.is_file() and path.stat().st_size)
    blob = path.read_bytes()
    if digest is not None:
        require(text(digest) and sha(blob) == digest, 'artifact digest')
    return blob


def save(folder, name, value):
    require(not folder.is_symlink())
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / name).open('x', encoding='utf8') as out:
        json.dump(value, out, sort_keys=True, ensure_ascii=False, allow_nan=False)


def mark(folder, kind, build_id):
    require(kind in ('start', 'submitted'))
    row = dict(kind=kind, build_id=build_id, event_id=uuid4().hex)
    if kind == 'submitted':
        start = read(folder, 'start.json')
        stamp(decode(start)['at'])
        row['start_sha256'] = sha(start)
    row['at'] = current().isoformat()
    save(folder, kind + '.json', row)
    return row


def calendar(folder, build_id):
    first = read(folder, 'start.json')
    last = read(folder, 'submitted.json')
    start, end = decode(first), decode(last)
    require(start['kind'] == 'start' and end['kind'] == 'submitted' and
            end['build_id'] == build_id and end['start_sha256'] == sha(first))
    require(unique([start['event_id'], end['event_id']]))
    delta = stamp(end['at']) - stamp(start['at'])
    require(delta > timedelta(0))
    return dict(start_sha256=sha(first), submitted_sha256=sha(last), seconds=delta.total_seconds(),
                within=delta <= timedelta(hours=72))


def rights(route, variant):
    need = SCOPES[route] | {'synthetic', 'materials'}
    if route in ('T', 'L') and variant not in ('echo', 'media', 'missing-did', 'codec'):
        need |= {'local_models', 'recording'}
    if route == 'R' and variant in ('late-id', 'rental'):
        need |= {'private_sip', 'local_models', 'recording'}
    if route == 'cloud':
        need |= {'private_sip', 'local_models'}
    return sorted(need)


def grant(key, case, build_id, approval, authorize):
    """Explicit independent route selection; no path, URL or shell command from a grant."""
    route = case['route']
    require(route in SCOPES and authorize == route, 'route disabled')
    require(isinstance(approval, dict) and approval['case'] == key and approval['build_id'] == build_id)
    fields(approval, 'approval_id operator')
    require(re.fullmatch(r'[A-Za-z0-9_-]{1,80}', approval['approval_id']))
    allowed = {'approval_id', 'operator', 'case', 'build_id', 'enabled', 'revoked', 'real_data',
               'rights', 'issued_at', 'expires_at'}
    if route in ('L', 'audio-L'):
        allowed.update(('provider', 'dids', 'recipients'))
    if route == 'cloud':
        allowed.update(('provider', 'mode'))
    require(approval.keys() == allowed)
    flags(approval, 'enabled', 'revoked real_data')
    require(approval['rights'] == rights(route, case['variant']))
    require(stamp(approval['issued_at']) <= current())
    expiry = datetime.fromisoformat(approval['expires_at'])
    require(expiry.utcoffset() == timedelta(0) and expiry > current())
    if route in ('L', 'audio-L'):
        carrier(approval['provider'])
        require(re.fullmatch(r'[a-zA-Zа-яА-Я0-9 _.-]{1,64}', approval['provider']))
        require(unique(approval['dids']) and len(approval['dids']) >= 2)
        require(unique(approval['recipients']) and len(approval['recipients']) >= 2)
        for alias in approval['dids'] + approval['recipients']:
            require(re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,47}', alias))
    if route == 'cloud':
        require(approval['provider'] == 'DeepSeek' and approval['mode'] == 'CLOUD_SYNTHETIC')
    return dict(case=key, build_id=build_id, route=route, approval_id=approval['approval_id'],
                rights=approval['rights'], expires_at=approval['expires_at'], request_id=uuid4().hex,
                issued_at=current().isoformat(), synthetic_only=True, adr003=False,
                **{k: approval[k] for k in ('provider', 'dids', 'recipients', 'mode') if k in approval})


def issue(folder, key, case, build_id, approval, authorize, completed):
    require(key == '.'.join(case[k] for k in ('route', 'probe', 'variant')) and
            re.fullmatch(r'[\w.-]+', key))
    request = grant(key, case, build_id, approval, authorize)
    route, variant = case['route'], case['variant']
    if route in ('T', 'L', 'audio-L', 'audio-T', 'cloud'):
        for step in ('echo', 'media', 'models'):
            if route == 'T' and variant == step:
                break
            require(completed.get('T.AC-F-04.' + step) == OK, 'missing private prerequisite')
    if route in ('T', 'L') and variant == 'media':
        from .sip_stand import external_media_params
        request['media'] = external_media_params(SAFE['stand'], request['request_id'])
    # Exclusive durable issue. A timeout is not authorization for a second attempt.
    save(folder, 'used-' + request['approval_id'] + '.json', request)
    save(folder, key + '.request.json', request)
    return request


def artifact(folder, ref):
    fields(ref, 'file sha256')
    require(ref.keys() == {'file', 'sha256'})
    return read(folder, ref['file'], ref['sha256'])


def recording(blob):
    """Reject empty, truncated, flat or non-audio files. Meaning needs independent review."""
    try:
        with wave.open(io.BytesIO(blob), 'rb') as sound:
            count = sound.getnframes()
            require(count > 0 and sound.getsampwidth() == 2 and sound.getnchannels() == 1)
            pcm = sound.readframes(count)
            require(len(pcm) == count * 2 and pcm != pcm[:2] * count)
    except (wave.Error, EOFError) as exc:
        raise ValueError('recording') from exc


def check_correction(probe, variant, data):
    """A variant label is only meaningful within its own acceptance probe."""
    if (probe, variant) == ('AC-MP-03', 'correct'):
        require(data['enterprise_before'] is None or
                type(data['enterprise_before']) is str and not data['enterprise_before'].strip())
        fields(data, 'enterprise_after shipment_item_id')
        flags(data, 'held_before c3_allowed', 'held_after complete')
        conforms(ms(data['shipment_questions']) == 1 and data['vat'] is None, 'enterprise correction')
    elif (probe, variant) in (('AC-F-13', 'correct'), ('AC-F-14', 'E18')):
        path, old, new = (('offers/P2/price', 14000, 14500) if variant == 'E18'
                          else ('offers/B/price', 12500, 13000))
        conforms(same_json(data['changes'], {path: [old, new]}), 'wrong lot')
        fields(data, 'statement_id confirmation_id')
        require(data['statement_id'] != data['confirmation_id'])


def _ui(case, data, refs, ledger, build_id, export=None):
    from .release_demo import trace_rows
    probe, variant = case['probe'], case['variant']
    # These three AC-F-20 objects have no robot operation or browser session.
    if probe == 'AC-F-20' and variant == 'calendar':
        record = calendar(ledger, build_id)
        witness = decode(refs['time_witness'])
        flags(witness, 'independent whole_delivery')
        require(witness['build_id'] == build_id and all(
            data[k] == witness[k] == record[k] for k in ('start_sha256', 'submitted_sha256')))
        conforms(record['within'], '72h')
        return record
    if probe == 'AC-F-20' and variant == 'boundaries':
        inspection = decode(refs['inventory'])
        require(inspection['build_id'] == build_id and inspection['status'] == OK and
                'startup' in inspection and 'components' in inspection)
        require(inspection['boundaries']['excluded'] == {k: [] for k in EXCLUSIONS})
        require(data['without'].keys() == EXCLUSIONS.keys() and
                all(v is True for v in data['without'].values()))
        return {}
    if probe == 'AC-F-20' and variant == 'install':
        flags(data, 'clean_environment')
        check = decode(refs['doctor'])
        require(check['build_id'] == data['installed_build'] == build_id and
                check['status'] == OK and not check['missing'])
        flags(check['boundaries'], 'clean')
        require('smoke' in check and 'startup' in check and 'install_log' in refs)
        return {}
    require({'before', 'after', 'events'} <= refs.keys())
    rows = trace_rows(refs['http'], build_id)
    require(unique(data['receipts']) and data['receipts'])
    selected = [rows[k] for k in data['receipts']]
    require(all(r['status'] < 500 for r in selected))
    require(any(200 <= r['status'] < 400 for r in selected))
    flags(data, 'neighbour_unchanged')
    if probe == 'AC-F-20':
        flags(data, 'clean_environment')
        require(data['installed_build'] == build_id)
        if variant == 'restart':
            prior = trace_rows(refs['first_http'], build_id)
            require(prior[data['prior_receipt']]['process'] != selected[0]['process'])
        fields(data, 'profile_id')
        require(ms(data['version']) > 0 and data['version'] == ms(data['reopened_version']))
    if variant in ('E17-before', 'E17-after'):
        conforms(data['axes'] == ['answered', 'Б5', 'manager_review', 'active'] and
                 ms(data['results']) == ms(data['cards']) == 1 and not data['jobs'], 'E17')
        a, b = ms(data['computed_at']), ms(data['external_at'])
        require(a != b and (a < b) == (variant == 'E17-before'))
        flags(data, 'operation_only')
    if probe == 'AC-F-16' and variant.startswith('Б'):
        tech, stage, action, refusal = data['axes']
        conforms(tech == 'answered' and stage == variant and
                 refusal == ('refused_non_target' if stage == 'Б1' else 'active'), 'qualification')
        fields(data, 'rule_id')
        if stage == 'Б2':
            conforms(action == 'complete' and data['offers'] == [], 'empty')
        if stage == 'Б3':
            conforms(action == 'schedule_date' and len(data['jobs']) == 1, 'later')
        if stage == 'Б5':
            require(type(data['offers']) is list and data['offers'])
    check_correction(probe, variant, data)
    if (probe, variant) == ('AC-MP-03','correct'):
        require('recording' in refs, 'shipment question recording')
    if probe == 'AC-MP-06' and variant not in ('combined', 'decrease'):
        conforms(ms(data['starts']) == 1 and ms(data['partial_reservations']) == 0, 'capacity')
    if probe == 'AC-F-21':
        conforms(ms(data['duplicate_starts']) == 0, 'recovery')
        flags(data, 'reconciled')
    if variant in ('E19', 'E20'):
        action = 'manager_review' if variant == 'E19' else 'callback_evening'
        conforms(data['axes'] == ['answered', 'Б4', action, 'active'], 'busy')
        if variant == 'E19':
            flags(data, 'urgent', 'requested confirmed')
            conforms(data['jobs'] == [] and data['callback_at'] is None, 'unagreed')
        else:
            flags(data, 'confirmed readback')
            conforms(data['jobs'] == ['18:40'] and data['callback_at'] == '2026-12-18T15:40:00Z', 'slot')
    if variant in ('E21-default', 'E21-edited'):
        check, bound = ('12:15', '13:05') if variant == 'E21-default' else ('12:07', '12:35')
        conforms(data['next_check_at'] == data['checked_at'] == check and
                 data['dial_not_before'] == bound and ms(data['extra_attempts']) == 0, 'E21')
        flags(data, 'same_job unchanged_axes')
    if variant.startswith('E22-'):
        conforms(ms(data['commands']) == int(variant == 'E22-after'), 'ban fence')
        if variant == 'E22-after':
            flags(data, 'stopped reconciled')
    if variant == 'E23':
        conforms(data['allowed'] == ['18:30', '18:32'] and data['denied'] == ['18:29', '18:35'], 'slot')
    if probe == 'AC-F-17' and variant in ('csv', 'json'):
        require(export is not None and export['zip_sha256'] == sha(refs['csv'])
                and export['json_sha256'] == sha(refs['json'])
                and export['owner'] == decode(refs['events'])['owner_id'])
        flags(data, 'same_slice typed no_cross_product')
        require(any(row['method'] == 'GET' and row['route'] == '/api/campaigns/{cid}/export'
                    and row['status'] == 200 and row.get('body_sha256') == sha(refs[variant])
                    for row in selected), 'missing download receipt')
        if variant == 'csv':
            require(ms(data['rows']) == export['count'])
    if variant == 'rental':
        flags(data, 'new_conversation previous_intact markdown days_null')
        require(data['started_before'] == data['started_after'] and text(data['started_before']))
    if probe == 'VТ2':
        conforms(ms(data['egress']) == 0, 'export')
    return {}


def validate(folder, key, case, build_id, ledger=None, *, exports=None):
    filename = key + '.json'
    blob = read(folder, filename)
    report = decode(blob)
    require(report['case'] == key and report['build_id'] == build_id and report['route'] == case['route'])
    fields(report, 'event_id cause_id run_id conditions expected actual')
    flags(report, 'observed synthetic', 'simulated')
    require(report['verdict'] in (OK, FAIL))
    require(report['deviation'] == '' if report['verdict'] == OK else text(report['deviation']))
    when = stamp(report['at'])
    require(isinstance(report['observations'], dict) and set(report['observations']) == set(case['ids']))
    for observation in report['observations'].values():
        fields(observation, 'actual locator')
    refs, data = report['refs'], report['data']
    require(isinstance(refs, dict) and isinstance(data, dict) and 'events' in refs)
    require(unique([ref['sha256'] for ref in refs.values()]))
    artifacts = {name: artifact(folder, ref) for name, ref in refs.items()}
    for role in ('recording', 'incoming', 'outgoing', 'private_audio'):
        if role in artifacts:
            recording(artifacts[role])
    events = decode(artifacts['events'])
    require(all(report[k] == events[k] for k in ('case', 'build_id', 'run_id', 'event_id', 'cause_id', 'at')))
    require(same_json(events['observations'], report['observations']) and same_json(events['data'], data))
    fields(events, 'source owner_id')
    flags(events, 'real_component', 'simulated')
    route, variant = case['route'], case['variant']
    metrics = {}
    if route == 'UI':
        kit = case['probe'] == 'AC-F-20' and variant in ('calendar', 'boundaries', 'install')
        require(events['source'] == ('delivery' if kit else 'browser'))
        metrics = _ui(case, data, artifacts, ledger, build_id, (exports or {}).get(key))
    else:
        request = decode(read(folder, key + '.request.json'))
        require(re.fullmatch(r'[A-Za-z0-9_-]{1,80}', request['approval_id']))
        require(same_json(request, decode(read(folder, 'used-' + request['approval_id'] + '.json'))))
        fields(request, 'request_id approval_id')
        require(all(request[k] == report[k] for k in ('case', 'route', 'build_id', 'request_id', 'approval_id')))
        require(request['rights'] == rights(route, variant))
        flags(request, 'synthetic_only', 'adr003')
        expiry = datetime.fromisoformat(request['expires_at'])
        require(expiry.utcoffset() == timedelta(0) and stamp(request['issued_at']) <= when < expiry)
        independent = decode(artifacts['independent'])
        require(all(independent[k] == report[k] for k in ('case', 'build_id', 'run_id', 'request_id')))
        fields(independent, 'source')
        require(independent['source'].strip().casefold() != events['source'].strip().casefold())
        for source in (independent['source'], events['source']):
            require(not re.search(r'mock|stub|fixture|fake|simulat|имитац|заглуш', source, re.I))
        flags(independent, 'independent', 'simulated revoked')
        if route in ('L', 'audio-L'):
            carrier(request['provider'])
            require(request['provider'] == independent['provider'])
            require(unique(request['dids']) and len(request['dids']) >= 2)
            for call in independent['calls']:
                require(call['did'] in request['dids'] and call['recipient'] in request['recipients'])
        if route in ('T', 'L'):
            line(case, data, independent)
            if variant in ('sip', 'api'):
                metrics = dict(latency_ms=independent['latency_ms'], components=ms(independent['components']),
                               provider=independent['provider'])
            if (variant in ('echo', 'media') or
                    any(c.get('call_id') for c in independent.get('calls', []))):
                require({'incoming', 'outgoing'} <= refs.keys())
        elif route == 'R':
            rest(case, data, independent)
            if case['probe'] in ('VA-05', 'VA-08'):
                require('private_audio' in refs)
        elif route == 'cloud':
            require(request['provider'] == 'DeepSeek' and request['mode'] == 'CLOUD_SYNTHETIC')
            cloud(case, data, independent)
        elif route == 'models':
            fields(independent, 'model revision hardware')
            flags(independent, 'local approved loaded', 'prerecorded')
            require('recording' in refs)
            if variant == 'final-only':
                flags(data, no='early_generation')
            elif variant == 'tts':
                flags(data, 'novel_phrase')
            elif variant == 'cancel':
                flags(data, 'stopped drained')
        elif route.startswith('audio-'):
            require({'incoming', 'outgoing', 'tasks'} <= refs.keys())
            if route == 'audio-T':
                flags(independent, 'private pjsip', 'external_route public_ari public_sip public_rtp')
            task_log = decode(artifacts['tasks'])
            require(task_log['series_id'] == independent['series_id'] and task_log['build_id'] == build_id)
            require(same_json(task_log['interruptions'], independent['interruptions']))
            mode = variant if case['probe'] == 'AC-MP-18' else 'solo'
            metrics = audio(independent, mode, route == 'audio-L')
            metrics.update(series_id=independent['series_id'], corpus=independent['corpus'])
            if variant == 'slow':
                flags(independent, 'slow_background')
        else:
            raise ValueError('route')
    return dict(status=combine([report['verdict'], metrics.get('status', OK)]), file=filename, sha256=sha(blob),
                event_id=report['event_id'], at=report['at'], refs=refs, metrics=metrics)


def combine(values):
    states = set(values)
    if FAIL in states:
        return FAIL
    return OK if states == {OK} else OPEN


def collect(folder, matrix, build_id, ledger=None, *, exports=None):
    results = {}
    seen = {}
    for key, case in matrix['cases'].items():
        try:
            result = validate(folder, key, case, build_id, ledger, exports=exports)
            tokens = ['event:' + result['event_id'], 'events:' + result['refs']['events']['sha256']]
            if case['route'].startswith('audio-') and case['probe'] == 'AC-MP-18':
                tokens.extend(('series:' + result['metrics']['series_id'],
                               'track:' + result['refs']['incoming']['sha256']))
            for token in tokens:
                if token in seen:
                    previous = results[seen[token]]
                    previous['status'] = combine([previous['status'], OPEN])
                    result['status'] = combine([result['status'], OPEN])
                seen[token] = key
        except Violation as exc:
            result = dict(status=FAIL, reason=str(exc), file=key + '.json')
        except ERRORS:
            result = dict(status=OPEN, reason='missing or inconsistent evidence', file=key + '.json')
        results[key] = result
    pair = ['UI.AC-F-17.' + mode for mode in ('csv', 'json')]
    if all(results.get(key, {}).get('status') == OK for key in pair):
        if len({exports[key]['json_sha256'] for key in pair}) != 1:
            for key in pair:
                results[key]['status'] = OPEN
    previous = None
    for variant in ('echo', 'media', 'models'):
        row = results['T.AC-F-04.' + variant]
        if previous is not None and row['status'] == OK and (
                previous['status'] != OK or stamp(previous['at']) >= stamp(row['at'])):
            row['status'] = OPEN
        previous = row
    return results


def summarize(matrix, results):
    probes = {p: combine(results[k]['status'] for k in info['cases'])
              for p, info in matrix['probes'].items()}
    ids = {i: combine(results[k]['status'] for p in info['probes']
                      for k in matrix['probes'][p]['cases'] if i in matrix['cases'][k]['ids'])
           for i, info in matrix['ids'].items()}
    groups = {g: combine(ids[k] for k, row in matrix['ids'].items() if row['group'] == g)
              for g in ('MVP', 'extensions', 'bonus', 'dual', 'boundaries')}
    groups['deadline'] = ids['R-151']
    routes = {route: combine(results[k]['status'] for k, case in matrix['cases'].items()
                             if case['route'] == route) for route in ('UI', *SCOPES)}
    paths = {v: results['L.AC-F-04.' + v] for v in ('sip', 'api')}
    comparison = dict(status=combine(r['status'] for r in paths.values()))
    if comparison['status'] == OK:
        comparison['observed'] = {v: r['metrics'] for v, r in paths.items()}
        comparison['latency_delta_ms'] = paths['sip']['metrics']['latency_ms'] - paths['api']['metrics']['latency_ms']
    return dict(probes=probes, ids=ids, groups=groups, routes=routes, sip_api=comparison)
