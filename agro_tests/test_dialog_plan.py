"""18A–G. V-03–07, VТ1/2 до dial. Только тестовые данные и loopback.
Словарь примеров: permissions.provider/fields, provenance.synthetic/actual_input,
policy.individual_required/template, путь offers.price, условие field/op/value.
Наблюдение: dialog_plan_checked со столбцами как в trace(), plan — JSON.
"""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from unittest.mock import Mock, patch
from urllib.request import ProxyHandler, Request, build_opener

import test_resources
from test_drafts import blocks
from test_promises import policy, settings
from test_time_settings import at


CLOUD = 'CLOUD_SYNTHETIC'
KEY = 'synthetic-key-qa-only'
REF = 'local://private-reference-41'
GOAL = 'Уточнить условия закупки'
PRODUCT = 'Пшеница'
HELP = 'Базис поставки — склад'
FIELDS = dict(lot='string', volume='number', price='number', unit='string',
              vat='boolean', quality='string', shipment='string')
SCOPE = dict(owner_id='owner-private', campaign_id='campaign-private', run_id='run-private')


def config():
    data = blocks()
    data['dialogue'].update(goal=GOAL, subject=PRODUCT, script='private-script')
    fields = [dict(key=k, type=v, ask_in_call=True, required_for_completion=True)
              for k, v in FIELDS.items()]
    data['schema']['fields'] = [dict(key='offers', type='array<object>', fields=fields),
                                dict(key='internal_memo', type='string')]
    return dict(**SCOPE, snapshot_id='snapshot-private', config_version=3, manager_id='M1',
                blocks=data, references=[dict(ref=REF, text=HELP, allowed=True, available=True),
                    dict(ref='local://2', text='private-denied', allowed=False, available=True),
                    dict(ref='local://3', text='private-missing', allowed=True, available=False)])


def plan(revision=7):
    return dict(scope=SCOPE.copy(), revision=revision, facts=[
        dict(path='offers.' + k, type=v, required=True, branches=[]) for k, v in FIELDS.items()])


def rules():
    return dict(mode=CLOUD, permissions=dict(provider=True, fields=True),
                provenance=dict(synthetic=True, actual_input=True),
                individual_required=False, template=plan())


def encoded(data):
    return json.dumps(data, ensure_ascii=False)


@contextmanager
def endpoint(reply, fault=None):
    hits, finish = [], Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            hits.append((self.path, self.headers, self.rfile.read(int(self.headers.get('Content-Length', 0)))))
            if fault == 'timeout' and finish.wait(2):
                return
            if fault == 'redirect' and self.path != '/other':
                self.send_response(307)
                self.send_header('Location', '/other')
                self.end_headers()
                return
            data = dict(choices=[dict(message=dict(role='assistant', content=encoded(reply)))])
            self.send_response(503 if fault == '503' else 200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{invalid' if fault == 'json' else encoded(data).encode())

        do_GET = do_POST

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            yield 'http://127.0.0.1:%s/chat/completions' % server.server_port, hits
        finally:
            finish.set()
            server.shutdown()
            worker.join()


class DialogTests(unittest.TestCase):
    def setup_job(self, promised=False):
        f = self.f = test_resources.ResourceTests()
        self.addCleanup(f.doCleanups)
        f.fresh(run=2)
        self.j, self.other = f.group(SCOPE['run_id'], [1, 2], SCOPE['campaign_id'],
                                     SCOPE['owner_id'], slot=at(12, 5) if promised else None)
        f.now = at(12, 5)
        self.snapshot, self.policy = config(), rules()
        self.client = Mock(spec=['request_plan'])
        self.client.request_plan.return_value = plan()
        with closing(f.connect(f.path)) as db, db:
            db.execute('INSERT INTO config_snapshots VALUES (?,?,?)',
                       (self.snapshot['snapshot_id'], SCOPE['owner_id'], encoded(self.snapshot)))
        self.reserve()

    def reserve(self):
        f = self.f
        f.ok(self.j)
        row = f.snap(self.j)['reservations'][-1]
        self.tokens = {k: row[k] for k in ('reservation_id', 'admission_version', 'claim_version')}
        # Привязка опубликованной конфигурации в синтетическом резерве.
        with closing(f.connect(f.path)) as db, db:
            db.execute("""UPDATE reservations SET snapshot=json_set(snapshot,'$.snapshot_id',?)
                          WHERE job_id=? AND released_at IS NULL""", (self.snapshot['snapshot_id'], self.j))
        self.before = f.snap(self.j)
        self.assertEqual(f.claim(self.j), (f.jobs[self.j][2], row['claim_version']))
        f.used(self.j, 1)

    def prepare(self, scope=SCOPE, **changes):
        from agrobot.dialog_plan import prepare_dialog_plan
        args = dict(self.tokens, snapshot=deepcopy(self.snapshot), revision=7,
                    policy=deepcopy(self.policy), client=self.client, now=self.f.clock)
        args.update(changes)
        with closing(self.f.connect(self.f.path)) as db:
            return prepare_dialog_plan(db, scope.copy(), self.j, **args)

    def rows(self):
        with closing(self.f.connect(self.f.path)) as db:
            return [dict(row) for row in db.execute(
                'SELECT * FROM dialog_plan_checked WHERE job_id=? ORDER BY rowid', (self.j,))]

    def trace(self, result, allowed, *banned):
        row, = self.rows()
        self.assertEqual(row['mode'], self.policy.get('mode', 'LOCAL_ONLY'))
        self.assertTrue(row['filter_version'])
        self.assertEqual((row['purpose'], row['allowed'], row['revision']), ('dialog_plan', allowed, 7))
        for k in ('status', 'source', 'reason'):
            self.assertTrue(result[k], k)
            self.assertEqual(row[k], result[k])
        for k, value in self.tokens.items():
            self.assertEqual(row[k], value)
        when = datetime.fromisoformat(row['checked_at'])
        self.assertEqual((when, when.utcoffset()), (self.f.now, timedelta(0)))
        self.assertEqual(json.loads(row['plan']) if row['plan'] else None, result['plan'])
        for marker in (KEY, REF, 'private-script', *banned):
            self.assertNotIn(marker, str(row))

    def outcome(self, result, held=False):
        f, j = self.f, self.j
        snap = f.snap(j)
        self.assertEqual(result['status'], 'held' if held else 'ready')
        self.assertEqual((snap['attempts'], snap['calls'], snap['run']['spent']), ([], [], 0))
        self.assertEqual(f.job(j)['plan_version'], 1)
        self.assertEqual(snap['jobs'][1], self.before['jobs'][1])
        self.assertEqual(snap['cards'][1], self.before['cards'][1])
        if held:
            self.assertIsNone(result['plan'])
            self.assertIsNone(f.job(j)['reservation_id'])
            self.assertEqual(f.claim(j), (None, self.tokens['claim_version'] + 1))
            self.assertEqual(datetime.fromisoformat(snap['reservations'][-1]['released_at']), f.now)
            f.used(j, 0)
            f.deny(j, reservation_id='no-auto-retry')
        else:
            self.assertEqual(result['plan']['facts'], plan()['facts'])
            self.assertTrue(result['plan']['questions'])
            self.assertEqual(f.job(j)['state'], 'reserved')
            self.assertEqual(f.claim(j), (f.jobs[j][2], self.tokens['claim_version']))
            self.assertEqual(snap['reservations'], self.before['reservations'])
            f.used(j, 1)

    def test_reservation_fixture(self):
        self.setup_job()
        self.f.release(self.j)
        self.f.used(self.j, 0)
        old = self.tokens.copy()
        self.reserve()
        for key in ('claim_version', 'admission_version'):
            self.assertGreater(self.tokens[key], old[key])

    def test_loopback_fixture(self):
        with endpoint(plan()) as (url, hits):
            opener = build_opener(ProxyHandler({}))
            with opener.open(Request(url, data=b'{}'), timeout=2) as response:
                content = json.load(response)['choices'][0]['message']['content']
            self.assertEqual(json.loads(content), plan())
            self.assertEqual([body for _, _, body in hits], [b'{}'])

    def test_local_modes(self):
        self.setup_job()
        from agrobot.deepseek import DeepSeekClient
        for mode in (None, 'LOCAL_ONLY', 'CLOUD_FILTERED', 'unknown'):
            with self.subTest(mode=mode), endpoint(plan()) as (url, hits):
                if mode is None:
                    self.policy.pop('mode')
                else:
                    self.setup_job()
                    self.policy['mode'] = mode
                result = self.prepare(client=DeepSeekClient(url, KEY, timeout=1))
                self.assertEqual(hits, [])
                self.outcome(result)
                self.assertIn(result['source'], ('local_template', 'local_stub'))
                self.trace(result, False)

    def test_minimal_post_and_replay(self):
        self.setup_job()
        from agrobot.deepseek import DeepSeekClient
        with endpoint(plan()) as (url, hits):
            client = DeepSeekClient(url, KEY, timeout=1)
            result = self.prepare(client=client)
            self.outcome(result)
            self.assertEqual(result['source'], 'deepseek')
            self.assertEqual(self.prepare(client=client), result)
            self.trace(result, True)
            (path, headers, raw), = hits
            self.assertEqual(path, '/chat/completions')
            self.assertEqual(headers['Authorization'], 'Bearer ' + KEY)
            self.assertEqual(headers.get_content_type(), 'application/json')
            body = json.loads(raw)
            payload = json.loads(body['messages'][-1]['content'])
            self.assertEqual((payload['goal'], payload['subject']), (GOAL, PRODUCT))
            self.assertCountEqual([v['path'] for v in payload['fields']], [v['path'] for v in plan()['facts']])
            ref, = payload['references']
            self.assertTrue(ref['ref'])
            self.assertEqual(ref['text'], HELP)
            for marker in [KEY, 'local://', 'private', 'internal_memo', 'contact_id', 'card',
                           'manager_id', 'delivery', 'script', 'actions']:
                self.assertNotIn(marker, encoded(body))

            # Сравниваем целые значения. Цифры в случайной метке и True не являются ID.
            cid = self.f.jobs[self.j][2]

            def check_id(value):
                if isinstance(value, dict):
                    for name, item in value.items():
                        self.assertNotEqual(name, str(cid))
                        check_id(item)
                elif isinstance(value, list):
                    for item in value:
                        check_id(item)
                elif type(value) in (int, float, str):
                    self.assertNotIn(value, (cid, str(cid)))

            check_id(body)
            check_id(payload)

    def test_filter_whitelist_and_revocation(self):
        from agrobot.data_policy import filter_outbound
        data = dict(goal=GOAL, subject=PRODUCT, fields=plan()['facts'], references=[dict(ref=REF, text=HELP)])
        p = rules()

        def check(value, allow):
            original = deepcopy(value)
            r = filter_outbound(CLOUD, 'dialog_plan', value, permissions=p['permissions'],
                                provenance=p['provenance'])
            self.assertIs(r['allowed'], allow)
            self.assertTrue(r['filter_version'])
            self.assertEqual(value, original)
            self.assertNotIn(REF, str(r))
            if allow:
                self.assertEqual(r['payload']['goal'], GOAL)
                self.assertTrue(r['payload']['references'][0]['ref'])
            else:
                self.assertTrue(r['reason'])
                self.assertFalse(r['payload'])

        check(data, True)
        for key in ('audio', 'transcript', 'enterprise_id', 'phone', 'bank_account', 'unknown'):
            with self.subTest(key=key):
                check(dict(data, **{key: 'qa-sensitive'}), False)
        p['permissions']['provider'] = False
        check(data, False)
        p['permissions']['provider'] = True
        check(data, True)

    def test_denied_egress(self):
        from agrobot import data_policy, dialog_plan
        target = (dialog_plan if getattr(dialog_plan, 'filter_outbound', None) is data_policy.filter_outbound
                  else data_policy)
        for cause in ('provider', 'fields', 'synthetic', 'actual_input', 'unknown', 'action_only',
                      'phone', 'audio', 'enterprise', 'bank', 'transcript', 'filter_error', 'both'):
            with self.subTest(cause=cause):
                self.setup_job()
                marker = 'qa-sensitive'
                p = self.policy
                if cause in ('provider', 'fields'):
                    p['permissions'][cause] = False
                elif cause in ('synthetic', 'actual_input'):
                    p['provenance'][cause] = False
                elif cause == 'unknown':
                    p['provenance'].pop('actual_input')
                elif cause == 'action_only':
                    p['permissions'] = dict(action=True)
                elif cause == 'both':
                    p.update(mode='LOCAL_ONLY', permissions={})
                elif cause != 'filter_error':
                    marker = dict(phone='+7 999 000-00-01', audio='data:audio/wav;base64,UklGRg==',
                                  enterprise='ИНН 0000000000', bank='р/с 00000000000000000000',
                                  transcript='полный транскрипт: клиент: да; оператор: спасибо')[cause]
                    if cause == 'transcript':
                        self.snapshot['blocks']['dialogue']['goal'] = marker[:9]
                        self.snapshot['references'][0]['text'] = marker[9:]
                    else:
                        self.snapshot['references'][0]['text'] = HELP + ' ' + marker
                    with closing(self.f.connect(self.f.path)) as db, db:
                        db.execute('UPDATE config_snapshots SET body=?', (encoded(self.snapshot),))
                with patch.object(target, 'filter_outbound', wraps=data_policy.filter_outbound) as gate:
                    if cause == 'filter_error':
                        gate.side_effect = RuntimeError(marker)
                    result = self.prepare()
                    if cause == 'filter_error':
                        gate.assert_called_once()
                self.client.request_plan.assert_not_called()
                self.outcome(result)
                self.trace(result, False, marker, 'оператор: спасибо')
                self.assertIn(result['source'], ('local_stub', 'local_template'))
                if cause == 'both':
                    self.assertIn('local', result['reason'].lower())

    def test_checked_facts_and_branches(self):
        from agrobot.dialog_plan import validate_dialog_plan
        snapshot = config()
        original = deepcopy(snapshot)

        def validate(value):
            return validate_dialog_plan(value, snapshot, scope=SCOPE.copy(), revision=7)

        good = plan()
        branch = dict(field='offers.vat', op='eq', value=True)
        good['facts'][2]['branches'] = [branch]
        checked = validate(deepcopy(good))
        self.assertEqual(checked['facts'], good['facts'])
        for key in FIELDS:
            self.assertIn(key, encoded(checked['questions']))
        self.assertNotIn('private-script', encoded(checked))
        for name, changes in [('foreign', dict(path='offers.secret')), ('wrong_parent', dict(path='other.lot')),
                              ('type', dict(type='boolean')), ('required', dict(required=False)),
                              ('integer', dict(required=1)), ('command', dict(command='dial')),
                              ('script', dict(branches=['Скажите да'])),
                              ('op', dict(branches=[dict(branch, op='exec')])),
                              ('operand', dict(branches=[dict(branch, value='yes')])),
                              ('field', dict(branches=[dict(branch, field='foreign')])),
                              ('nested_command', dict(branches=[dict(branch, command='dial')]))]:
            with self.subTest(name=name):
                bad = deepcopy(good)
                bad['facts'][0].update(changes)
                with self.assertRaises(ValueError):
                    validate(bad)
                self.assertEqual(snapshot, original)
        for name, changes in [('revision', dict(revision=1)), ('scope', dict(scope=dict(SCOPE, owner_id='B'))),
                              ('extra', dict(questions=['dial'])), ('missing', dict(facts=good['facts'][1:])),
                              ('duplicate', dict(facts=good['facts'] + good['facts'][:1]))]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate(deepcopy(dict(good, **changes)))
        self.assertEqual(snapshot, original)
        self.assertEqual(validate(plan())['facts'], plan()['facts'])

    def test_http_failure_and_hostile_plan(self):
        from agrobot.deepseek import DeepSeekClient
        for fault in ('timeout', '503', 'json', 'redirect', 'command'):
            for required in (False, True):
                with self.subTest(fault=fault, required=required):
                    self.setup_job()
                    self.policy['individual_required'] = required
                    response = plan()
                    if fault == 'command':
                        response['command'] = 'hostile-dial'
                    with endpoint(response, fault) as (url, hits):
                        result = self.prepare(client=DeepSeekClient(url, KEY, timeout=0.25))
                        self.assertEqual(len(hits), 1)
                    self.outcome(result, required)
                    self.trace(result, True, 'hostile-dial')
                    if not required:
                        self.assertEqual(result['source'], 'local_template')

    def test_bad_template_and_deadline(self):
        self.setup_job(promised=True)
        self.policy.update(mode='LOCAL_ONLY', template=plan(1))
        deadline = datetime.fromisoformat(self.before['cards'][0]['time_agreement']['D'])
        result = self.prepare()
        self.outcome(result, True)
        self.trace(result, False)
        self.client.request_plan.assert_not_called()
        from agrobot.scheduler import tick
        f = self.f
        for delta in (-1, 0, 1):
            f.now = deadline + timedelta(seconds=delta)
            with closing(f.connect(f.path)) as db:
                decision = tick(db, SCOPE.copy(), self.j, policy(), settings(), {}, f.now)
            self.assertNotEqual(decision['decision'], 'ready')
            card = f.snap(self.j)['cards'][0]
            self.assertEqual(bool(card.get('urgent')), delta >= 0)
            if delta >= 0:
                self.assertEqual(card['action'], 'manager_review')
            f.used(self.j, 0)
            self.assertFalse(f.snap(self.j)['attempts'])

    def test_stale_before_request(self):
        self.setup_job()
        from agrobot import dialog_plan
        for case in ('claim_version', 'admission_version', 'reservation_id', 'scope', 'snapshot',
                     'plan_version', 'places', 'released'):
            with self.subTest(case=case):
                self.setup_job()
                kw = {}
                if case in self.tokens:
                    kw[case] = 'foreign' if case == 'reservation_id' else self.tokens[case] + 1
                elif case == 'scope':
                    kw['scope'] = dict(SCOPE, campaign_id='foreign')
                elif case == 'snapshot':
                    kw['snapshot'] = dict(self.snapshot, snapshot_id='foreign')
                elif case == 'released':
                    self.f.release(self.j)
                else:
                    with closing(self.f.connect(self.f.path)) as db, db:
                        if case == 'places':
                            db.execute('DELETE FROM resource_places WHERE rowid=(SELECT min(rowid) FROM resource_places)')
                        else:
                            db.execute('UPDATE attempt_jobs SET plan_version=2 WHERE job_id=?', (self.j,))
                before = self.f.snap(self.j)
                self.assertEqual(self.prepare(**kw)['status'], 'stale')
                self.client.request_plan.assert_not_called()
                self.assertEqual(self.f.snap(self.j), before)

    def test_concurrent_and_late(self):
        from agrobot import dialog_plan
        for event in ('duplicate', 'release', 'recapture', 'started', 'revision', 'places', 'plan_version',
                      'snapshot', 'lost_claim'):
            with self.subTest(event=event):
                self.setup_job()
                f, j = self.f, self.j
                entered, proceed = Event(), Event()

                def request(payload):
                    entered.set()
                    if not proceed.wait(8):
                        raise TimeoutError('barrier')
                    return plan()

                self.client.request_plan.side_effect = request
                with ThreadPoolExecutor(2) as pool:
                    first = pool.submit(self.prepare)
                    try:
                        self.assertTrue(entered.wait(3))
                        with closing(f.connect(f.path)) as db:
                            db.execute('PRAGMA busy_timeout=100')
                            db.execute('BEGIN IMMEDIATE')
                            db.rollback()
                        f.now += timedelta(seconds=1)
                        if event == 'duplicate':
                            second = pool.submit(self.prepare)
                            second.result(timeout=3)
                        elif event in ('release', 'recapture'):
                            f.release(j)
                            if event == 'recapture':
                                self.reserve()
                        elif event == 'started':
                            f.dispatch(j)
                            f.line(j, 'dial_started')
                        elif event == 'revision':
                            new = self.prepare(revision=8, policy=dict(rules(), mode='LOCAL_ONLY', template=plan(8)))
                            self.assertEqual(new['status'], 'ready')
                        else:
                            with closing(f.connect(f.path)) as db, db:
                                if event == 'places':
                                    db.execute('DELETE FROM resource_places WHERE rowid=(SELECT min(rowid) FROM resource_places)')
                                elif event == 'snapshot':
                                    db.execute("""UPDATE reservations SET snapshot=json_set(snapshot,'$.snapshot_id','other')
                                                  WHERE job_id=?""", (j,))
                                elif event == 'lost_claim':
                                    db.execute('UPDATE recipients SET holder=NULL,claim_version=claim_version+1 WHERE holder=?',
                                               (f.jobs[j][2],))
                                else:
                                    db.execute('UPDATE attempt_jobs SET plan_version=2 WHERE job_id=?', (j,))
                        before, claim = f.snap(j), f.claim(j)
                    finally:
                        proceed.set()
                    result = first.result(timeout=4)
                self.client.request_plan.assert_called_once()
                if event == 'duplicate':
                    self.outcome(result)
                    self.trace(result, True)
                    f.release(j)
                    self.reserve()
                    self.assertEqual(self.prepare()['status'], 'ready')
                    self.assertEqual(self.client.request_plan.call_count, 2)
                else:
                    self.assertEqual(result['status'], 'stale')
                    self.assertFalse(result['plan'])
                    self.assertEqual((f.snap(j), f.claim(j)), (before, claim))
                    ready = [r['revision'] for r in self.rows() if r['status'] == 'ready']
                    self.assertEqual(ready, [8] if event == 'revision' else [])
