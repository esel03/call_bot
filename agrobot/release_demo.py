"""Local ASGI trace and acceptance:138–143. No client, guessed endpoints or simulated calls."""

from datetime import UTC, datetime
from hashlib import sha256
import json
from uuid import uuid4

from .release_evidence import OK, OPEN, ERRORS, artifact, decode, read, stamp
from .release_probes import fields, require, unique

CAMPAIGN = '/api/campaigns/{cid}'
EXPORT = CAMPAIGN + '/export'
CREATE = ('POST', '/api/managers/{mid}/campaigns')
PUBLISH = ('POST', CAMPAIGN + '/publish')
IMPORT = ('POST', CAMPAIGN + '/import')
QUEUE = ('GET', CAMPAIGN + '/queue')
COMMAND = ('POST', CAMPAIGN + '/commands')
KNOWLEDGE = ('POST', CAMPAIGN + '/knowledge')

STEPS = (
    ('UI.AC-F-20.profile', 'UI.AC-F-03.csv', 'T.AC-F-04.models', 'L.AC-F-04.caller-hangup',
     'cloud.VТ2.synthetic'),
    (*(f'UI.AC-F-16.Б{i}' for i in range(1, 6)), 'UI.AC-F-16.E19', 'UI.AC-F-06.E20',
     'UI.AC-F-07.ban', 'UI.AC-F-13.correct', 'R.AC-F-12.replace',
     'UI.AC-F-17.csv', 'UI.AC-F-17.json'),
    ('UI.AC-F-18.rental', 'R.VA-08.rental'),
    ('T.AC-MP-04.two-contacts', 'T.AC-MP-05.two-campaigns', 'L.AC-F-19.dual',
     'L.AC-MP-19.pause', 'UI.NТ4.E21-default', 'UI.NТ4.E21-edited', 'UI.NТ4.cancel'),
)


class Trace:
    """Record only request receipts. Never log query, headers, body or raw URLs."""
    def __init__(self, app, stream, build_id):
        self._asgi = app
        self.stream = stream
        self.build_id = build_id
        self.process = uuid4().hex
        self.started = datetime.now(UTC).isoformat()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self._asgi(scope, receive, send)
        receipt = uuid4().hex
        status = None
        outgoing = sha256()
        command = bytearray()
        cancellation = None

        async def receive_action():
            nonlocal cancellation
            message = await receive()
            if (message['type'] == 'http.request' and scope['method'] == 'POST'
                    and scope['path'].endswith('/commands') and len(command) < 65536):
                command.extend(message.get('body', b'')[:65536 - len(command)])
                if not message.get('more_body') and len(command) < 65536:
                    try:
                        kind = decode(bytes(command))['kind']
                        if kind in ('cancel_slot', 'cancel_waiting'):
                            cancellation = kind
                    except ERRORS:
                        pass
                    command.clear()
            return message

        async def record(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
                headers = list(message.get('headers', []))
                headers.append((b'x-agrobot-receipt', receipt.encode('ascii')))
                message = dict(message, headers=headers)
            await send(message)
            if message['type'] != 'http.response.body':
                return
            route = getattr(scope.get('route'), 'path', None)
            if route == EXPORT and scope['method'] == 'GET':
                outgoing.update(message.get('body', b''))
            if not message.get('more_body'):
                row = dict(build_id=self.build_id, process=self.process, started=self.started,
                           at=datetime.now(UTC).isoformat(), method=scope['method'], status=status,
                           route=route, receipt=receipt)
                if route == EXPORT and scope['method'] == 'GET':
                    row['body_sha256'] = outgoing.hexdigest()
                if (scope['method'], route) == COMMAND and cancellation:
                    row['operation'] = cancellation
                self.stream.write(json.dumps(row) + '\n')
                self.stream.flush()
        await self._asgi(scope, receive_action, record)


def trace_rows(blob, build_id):
    rows = [decode(line) for line in blob.splitlines()]
    require(rows and unique([r['receipt'] for r in rows]))
    for r in rows:
        fields(r, 'process method')
        require(r['build_id'] == build_id and stamp(r['started']) <= stamp(r['at']))
        require(type(r['status']) is int and 100 <= r['status'] <= 599)
    return {r['receipt']: r for r in rows}


def operations(key):
    """Only these product routes witness the corresponding action."""
    if key.startswith('UI.AC-F-16.') or key == 'UI.AC-F-06.E20':
        return {('GET', CAMPAIGN + '/results'), ('GET', CAMPAIGN + '/attempts/{aid}')}
    return {
        'UI.AC-F-20.profile': {PUBLISH},
        'UI.AC-F-03.csv': {IMPORT},
        'UI.AC-F-07.ban': {('GET', CAMPAIGN + '/refusals')},
        'UI.AC-F-13.correct': {('GET', CAMPAIGN + '/attempts/{aid}/sources/{source_id}')},
        'UI.AC-F-17.csv': {('GET', EXPORT)},
        'UI.AC-F-17.json': {('GET', EXPORT)},
        'UI.AC-F-18.rental': {PUBLISH},
        'UI.NТ4.E21-default': {QUEUE},
        'UI.NТ4.E21-edited': {('POST', CAMPAIGN + '/time')},
        'UI.NТ4.cancel': {COMMAND},
    }[key]


def _action(key, report, rows, selected):
    allowed = operations(key)
    for token in report['data']['receipts']:
        if token not in selected:
            continue
        row = rows[token]
        require(row == selected[token] and stamp(row['at']) <= stamp(report['at']))
        if (row['method'], row['route']) not in allowed:
            continue
        if row['route'] == EXPORT and row.get('body_sha256') != report['refs'][key.rsplit('.', 1)[1]]['sha256']:
            continue
        if (row['method'], row['route']) == COMMAND and row.get('operation') not in ('cancel_slot', 'cancel_waiting'):
            continue
        return token
    raise ValueError('action is not witnessed by the case')


def _order(number, selected, matched):
    tokens = list(selected)
    actions = [(r['method'], r['route']) for r in selected.values()]
    if number == 0:
        manager = actions.index(('POST', '/api/managers'))
        create = actions.index(CREATE, manager + 1)
        publish = tokens.index(matched['UI.AC-F-20.profile'])
        upload = tokens.index(matched['UI.AC-F-03.csv'])
        require(create < publish < upload and QUEUE in actions[upload + 1:])
    elif number == 2:
        create = actions.index(CREATE)
        publish = tokens.index(matched['UI.AC-F-18.rental'])
        require(create < publish and KNOWLEDGE in actions[create + 1:])


def demonstration(folder, build_id, results, *, repeat_results=None):
    """Validate two actual sets of reports and the browser actions behind each."""
    evidence = []
    receipts, screens = set(), set()
    earlier = set()
    last = None
    try:
        for name, base, checks in (('demo.json', folder, results),
                                   ('repeat.json', folder / 'repeat', repeat_results)):
            require(checks is not None)
            record = decode(read(folder, name))
            require(record['build_id'] == build_id and record['browser_observed'] is True)
            rows = trace_rows(artifact(folder, record['http']), build_id)
            require(len(record['steps']) == len(STEPS))
            process = set()
            current = set()
            for number, (step, expected) in enumerate(zip(record['steps'], STEPS, strict=True)):
                require(set(step['reports']) == set(expected))
                image = step['screen']
                require(image['sha256'] not in screens)
                picture = artifact(folder, image)
                # PNG signature and mandatory IHDR header, then an empty IEND
                # with its standard network-order CRC (ISO/IEC 15948).
                import zlib
                require(len(picture) >= 45 and int.from_bytes(picture[:8], 'big') == 0x89504E470D0A1A0A
                        and int.from_bytes(picture[8:12], 'big') == 13 and picture[12:16] == b'IHDR'
                        and int.from_bytes(picture[29:33], 'big') == zlib.crc32(picture[12:29])
                        and int.from_bytes(picture[-12:-8], 'big') == 0 and picture[-8:-4] == b'IEND'
                        and int.from_bytes(picture[-4:], 'big') == zlib.crc32(b'IEND'))
                screens.add(image['sha256'])
                require(step['receipts'] and unique(step['receipts']))
                selected = {}
                for key in step['receipts']:
                    row = rows[key]
                    require(key not in receipts and 200 <= row['status'] < 300)
                    selected[key] = row
                    receipts.add(key)
                    process.add((row['process'], row['started']))
                    at = stamp(row['at'])
                    require(last is None or at >= last)
                    last = at
                matched = {}
                for key in expected:
                    digest = step['reports'][key]
                    require(checks[key]['status'] == OK and checks[key]['sha256'] == digest)
                    report = decode(read(base, key + '.json', digest))
                    require(report['case'] == key and report['build_id'] == build_id)
                    current.update((tag, report[tag]) for tag in ('event_id', 'run_id'))
                    current.add(('report', digest))
                    current.add(('events', report['refs']['events']['sha256']))
                    if key.startswith('UI.'):
                        trace = trace_rows(artifact(base, report['refs']['http']), build_id)
                        matched[key] = _action(key, report, trace, selected)
                    else:
                        current.update((tag, report[tag]) for tag in ('request_id', 'approval_id'))
                        current.add(('independent', report['refs']['independent']['sha256']))
                _order(number, selected, matched)
            require(len(process) == 1)
            require(not earlier.intersection(current))
            earlier.update(current)
            evidence.append(name)
    except ERRORS:
        return dict(status=OPEN, files=evidence)
    return dict(status=OK, files=evidence)
