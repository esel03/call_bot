"""Этап 20. Локальная сигнализация, без SIP, звука и внешнего оператора."""
import base64
import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import copy, deepcopy
from datetime import datetime, timedelta
from http.client import HTTPConnection
from queue import Queue
from threading import Event
from urllib.parse import urlencode

import test_dispatch as d
import test_publication as pub
from ari_loopback import PBX


class StandTests(unittest.TestCase):
    def test_loopback(self):
        with closing(PBX()) as pbx, closing(HTTPConnection('127.0.0.1', pbx.server_port, timeout=2)) as conn:
            auth = {'Authorization': 'Basic ' + base64.b64encode(b'qa:synthetic').decode()}
            conn.request('GET', '/ari/endpoints/PJSIP/trunk', headers=auth)
            self.assertEqual(json.load(conn.getresponse())['state'], 'online')
            args = dict(channelId='test', callerId=d.DID, endpoint='PJSIP/' + d.PHONE + '@trunk')
            conn.request('POST', '/ari/channels?' + urlencode(args), headers=auth)
            self.assertEqual(json.load(conn.getresponse())['id'], 'test')
            self.assertEqual(pbx.requests('POST'), [('/ari/channels', args)])
            conn.request('DELETE', '/ari/channels/test', headers=auth)
            self.assertEqual(conn.getresponse().status, 204)
            with socket.create_connection(pbx.server_address, timeout=2) as ws, ws.makefile('rb') as stream:
                ws.sendall(b'GET /ari/events?app=qa HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n'
                           b'Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n'
                           b'Sec-WebSocket-Version: 13\r\nAuthorization: ' + auth['Authorization'].encode() + b'\r\n\r\n')
                self.assertIn(b'101', stream.readline())
                headers = []
                while header := stream.readline().strip():
                    headers.append(header)
                self.assertIn(b's3pPLMBiTxaQ9kYGzzhZRbK+xOo=', b''.join(headers))
                pbx.emit({'type': 'Dial'})
                self.assertEqual(stream.read(1), b'\x81')
                self.assertEqual(json.loads(stream.read(stream.read(1)[0])), {'type': 'Dial'})


class Core(d.Fixture):
    def publish(self, mv=None, cv=None):
        self.f.limits['oats'] = getattr(self, 'channels', self.f.limits['oats'])
        self.publish_line('M1', 'C1', d.DID, getattr(self, 'inherit', False))

    def event(self, status, key, **extra):
        return dict(dict(scope=self.scope, profile_id='pbx', source='adapter', attempt_id=self.aid,
                         line_id=self.channel, status=status, event_id=key, occurred_at=self.f.now.isoformat()), **extra)

    def persist(self, event):
        with closing(self.f.store(self.f.path, self.f.clock)) as db:
            return db.on_call_event(self.actor, event)

    def apply(self, event, outcome='applied'):
        receipt = self.persist(deepcopy(event))
        self.assertEqual(receipt['outcome'], outcome, receipt)
        row, = [e for e in self.state()['journal'] if e['event_id'] == receipt['event_id']]
        self.assertEqual((row['version'], row['outcome'], row['request']), (receipt['version'], outcome, event))
        return receipt

    def places(self, n):
        rows = self.f.resources(self.j)
        self.assertEqual((rows['oats']['used'], rows['did']['used']), (n, n))

    def publish_line(self, manager, campaign, did, inherit=False):
        m = pub.manager(0, dids=[did], default_did=did, voice='voice-' + manager)
        c = pub.campaign(0, manager)
        c['blocks']['schema']['fields'][0].update(ask_in_call=True, required_for_completion=True)
        c['blocks']['dialogue'].update(script='Цена ' + campaign, knowledge_base='База ' + campaign)
        delivery = c['blocks']['delivery']
        if inherit:
            del delivery['did']
        else:
            delivery['did'] = did
        delta = dict(managers={manager: m}, campaigns={campaign: c})
        preview = self.p.preview('A', delta, self.live)
        self.assertEqual(preview['errors'], [])
        self.assertEqual(self.p.publish('A', 'seed-' + campaign, preview['token'], self.live)['status'], 'config_published')


    def peer(self):
        from agrobot.registry import PhoneRegistry
        f = self.f
        self.live['kb_versions'].update(M2=3, C3=6)
        self.publish_line('M2', 'C3', d.OTHER)
        peer = copy(self)
        peer.config = self.p.confirm(self.p.reserve('A', 'C3', self.live), self.live)
        peer.actor = dict(owner_id='A', campaign_id='C3')
        peer.scope = dict(peer.actor, run_id='R3')
        peer.j = 'second'
        with closing(PhoneRegistry(f.path, f.clock)) as db:
            peer.cid = db.attach(**peer.actor, raw_phone='+44 20 7946 0002')[1]
        f.jobs[peer.j] = peer.actor, peer.scope, peer.cid
        f.ok(peer.j, 'create_run', selection=[peer.cid], manager_id='M2', profile_id='pbx', source='adapter',
             starts_at=f.now.isoformat(), resource_limits=f.limits, limit=2, attempt_limit=2, did=d.OTHER,
             busy_minutes=5, no_answer_minutes=9, pause_minutes=0, protection_minutes=2,
             snapshot_id=peer.config['snapshot_id'], lateness_minutes=5)
        f.ok(peer.j, 'create_job', contact_id=peer.cid, card=dict(activity='active', stage='Б2'),
             basis='initial', plan_version=1, due_at=f.now.isoformat())
        return peer


class LedgerTests(Core, unittest.TestCase):
    def test_channel_limit(self):
        for self.channels in (1, 2):
            with self.subTest(channels=self.channels):
                self.fresh(capacity=2)
                peer = self.peer()
                if self.channels == 1:
                    self.f.deny(peer.j)
                    decision = peer.state()['admission_decisions'][-1]
                    self.assertEqual(decision['reason'], 'capacity')
                    self.assertIn(decision['limiter'], ('oats', self.f.resources(peer.j)['oats']['resource_key']))
                    self.assertEqual(self.line.log, [])
                    self.f.release(self.j)
                peer.reserve()
                self.f.ok(self.j, 'pause', level='campaign')
                r = peer.send()
                self.assertEqual(r['outcome'], 'applied', r)
                self.assertEqual(self.line.log, [('dial', d.PHONE[:-1] + '2', d.OTHER, r['attempt_id'])])

    def start(self):
        self.fresh()
        self.aid = self.send()['attempt_id']
        self.channel = self.state()['attempts'][0]['line_id']
        self.f.now += timedelta(seconds=1)
        self.apply(self.event('dial_started', 'start', sequence=1))
        self.f.now += timedelta(seconds=1)

    def test_retry_ledger(self):
        for status, minutes in [('busy', 5), ('no_answer', 9)]:
            with self.subTest(status=status):
                self.start()
                self.apply(self.event('ringing', 'ring'))
                self.f.now += timedelta(seconds=1)
                event = self.event(status, 'end')
                receipt = self.apply(event)
                before = self.state()
                self.assertEqual(self.apply(event), receipt)
                self.apply(dict(event, event_id='copy'), 'duplicate')
                self.apply(self.event('ringing', 'late'), 'late')
                state = self.state()
                for key in ('attempts', 'calls', 'jobs', 'cards', 'resources', 'run'):
                    self.assertEqual(state[key], before[key], key)
                self.assertEqual((state['run']['spent'], state['calls']), (1, []))
                attempt, = state['attempts']
                self.assertEqual((attempt['status'], datetime.fromisoformat(attempt['ended_at'])), (status, self.f.now))
                retry, = [j for j in state['jobs'] if j['basis'] == 'retry']
                self.assertNotEqual(retry['job_id'], self.j)
                self.assertEqual(datetime.fromisoformat(retry['due_at']), self.f.now + timedelta(minutes=minutes))
                card, = state['cards']
                self.assertEqual((card['action'], card['stage'], card['activity']), ('retry', 'Б2', 'active'))
                self.places(0)

    def test_answered_requires_proven_end(self):
        self.start()
        self.apply(self.event('answered', 'up'))
        self.places(1)
        self.f.now += timedelta(seconds=3)
        end = self.event('line_ended', 'end')
        receipt = self.apply(end)
        self.assertEqual(self.apply(end), receipt)
        self.places(0)
        state = self.state()
        self.assertEqual(datetime.fromisoformat(state['attempts'][0]['ended_at']), self.f.now)
        self.assertEqual((state['run']['spent'], len(state['calls'])), (1, 1))

    def test_conflict_and_order(self):
        for bad in ('missing', 'changed', 'order', 'time', 'terminal', 'status'):
            with self.subTest(bad=bad):
                self.start()
                if bad == 'terminal':
                    self.apply(self.event('busy', 'busy'))
                event = self.event('no_answer', 'end')
                if bad == 'missing':
                    del event['event_id']
                elif bad == 'changed':
                    event['event_id'] = 'start'
                elif bad == 'order':
                    event['sequence'] = 0
                elif bad == 'time':
                    event['occurred_at'] = (self.f.now - timedelta(seconds=2)).isoformat()
                elif bad == 'status':
                    event['status'] = 'unrecognized'
                before = self.state()
                self.apply(event, 'reconcile')
                after = self.state()
                for key in ('attempts', 'cards', 'jobs', 'calls', 'run', 'resources'):
                    self.assertEqual(after[key], before[key], key)

    def test_published_number(self):
        for inherit in (False, True):
            for authority in ('manager', 'oats'):
                with self.subTest(inherit=inherit, authority=authority):
                    self.inherit = inherit
                    self.fresh()
                    self.assertEqual(self.config['did'], d.DID)
                    before = self.p.current('A', 'C1')
                    c = pub.campaign(1)
                    c['blocks']['delivery']['did'] = d.OTHER if authority == 'manager' else d.DID
                    if authority == 'oats':
                        self.live['dids'] = [d.OTHER]
                    result = self.p.preview('A', pub.changes(c=c), self.live)
                    self.assertIn('выберите доступный номер', str(result['errors']).lower())
                    self.assertEqual(self.p.current('A', 'C1'), before)
                    self.assertEqual(self.line.log, [])

class TelephoneTests(Core, unittest.TestCase):
    def setUp(self):
        from agrobot.telephony import AriAdapter
        self.adapter = AriAdapter

    def server(self):
        pbx = PBX()
        self.addCleanup(pbx.close)
        return pbx

    def client(self, pbx, profile='pbx', dids=None):
        config = dict(profile_id=profile, source='adapter', base_url=pbx.url, app='qa', trunk='trunk',
                      username='qa', password='synthetic', dids=[d.OTHER, d.DID] if dids is None else dids,
                      connect_timeout=1, event_timeout=2, stop_timeout=1, db_path=self.f.path)
        line = self.adapter(config, self.f.clock, self.callback)
        self.addCleanup(line.close)
        return line

    def callback(self, event):
        r = self.persist(event)
        self.events.put((deepcopy(event), r))
        return r

    def ready(self, line, profile='pbx'):
        info = line.connect()
        self.assertTrue(info['ready'], info)
        self.assertEqual(info['profile_id'], profile)
        self.assertTrue(info['capabilities'])
        self.assertIn('reason', info)
        self.assertNotIn('synthetic', str(info))

    def setup_line(self, **kw):
        self.fresh(**kw)
        self.events = Queue()
        self.pbx = self.server()
        self.line = self.client(self.pbx)
        self.ready(self.line)
        self.live['dids'] = self.line.listCallerIds()
        self.assertCountEqual(self.live['dids'], [d.DID, d.OTHER])

    def originate(self):
        r = self.send(restart=True)
        self.assertEqual(r['outcome'], 'applied', r)
        self.aid = r['attempt_id']
        (path, args), = self.pbx.requests('POST')
        self.channel = args['channelId']
        self.assertTrue(self.channel)
        self.assertEqual((path, args['endpoint'], args['callerId'], args['app']),
                         ('/ari/channels', 'PJSIP/' + d.PHONE + '@trunk', d.DID, 'qa'))
        state = self.state()
        attempt, = state['attempts']
        self.assertEqual((attempt['attempt_id'], attempt['line_id'], attempt['started_at'], state['run']['spent']),
                         (self.aid, self.channel, None, 0))
        entry, = [e for e in state['journal'] if e['event_id'] == r['event_id']]
        self.assertEqual((entry['request'], entry['version'], entry['line_id']), (self.cmd, r['version'], self.channel))
        self.assertNotIn('synthetic', str(state['journal']))
        self.places(1)
        return r

    def frame(self, kind, key, state, **extra):
        self.f.now += timedelta(seconds=1)
        ch = dict(self.pbx.channels[self.channel], state=state)
        return dict(type=kind, application='qa', timestamp=self.f.now.isoformat(), event_id=key,
                    **({'peer': ch} if kind == 'Dial' else {'channel': ch}), **extra)

    def receive(self, frame, status):
        self.pbx.emit(frame)
        event, r = self.events.get(timeout=3)
        expected = self.event(status, frame['event_id'], occurred_at=frame['timestamp'])
        for key, value in expected.items():
            self.assertEqual(event[key], value, key)
        self.assertEqual(r['outcome'], 'applied', r)
        self.assertIn(r['event_id'], [e['event_id'] for e in self.state()['journal']])

    def test_profiles(self):
        self.setup_line()
        peer = self.server()
        other = self.client(peer, 'second', [d.OTHER])
        self.ready(other, 'second')
        for pbx in (peer, self.pbx):
            self.assertTrue(pbx.connected.wait(2))
            self.assertIn(('/ari/endpoints/PJSIP/trunk', {}), pbx.requests('GET'))
            self.assertIn('qa', [a.get('app') for path, a in pbx.requests('GET') if path == '/ari/events'])
        for code, state in ((503, 'online'), (200, 'offline')):
            with self.subTest(code=code):
                self.pbx.code, self.pbx.state = code, state
                info = self.line.connect()
                self.assertFalse(info['ready'])
                self.assertTrue(info['reason'])
                self.assertEqual(self.line.listCallerIds(), [])
                self.assertEqual(other.listCallerIds(), [d.OTHER])
                self.pbx.code, self.pbx.state = 200, 'online'
                self.ready(self.line)
                self.assertCountEqual(self.line.listCallerIds(), self.live['dids'])
        empty = self.client(self.server(), 'empty', [])
        self.assertFalse(empty.connect()['ready'])
        self.assertEqual(empty.listCallerIds(), [])
        self.assertEqual(self.pbx.requests('POST') + peer.requests('POST'), [])

    def test_wait_limits(self):
        for operation in ('connect', 'hangup'):
            with self.subTest(operation=operation), ThreadPoolExecutor(1) as pool:
                self.setup_line()
                pbx = self.pbx
                if operation == 'connect':
                    pbx.checking.clear()
                    pbx.check_gate.clear()
                    gate, entered = pbx.check_gate, pbx.checking
                    pending = pool.submit(self.line.connect)
                else:
                    self.originate()
                    pbx.delete_gate.clear()
                    gate, entered = pbx.delete_gate, pbx.deleting
                    pending = pool.submit(self.line.hangup, self.channel)
                try:
                    self.assertTrue(entered.wait(2))
                    origin = self.f.now
                    for micros in (999999, 1000000, 1000001):
                        self.f.now = origin + timedelta(microseconds=micros)
                        self.places(1)
                        self.assertEqual(self.state()['run']['spent'], 0)
                    error = pending.exception(timeout=2)
                    if operation == 'connect':
                        info = pending.result()
                        self.assertFalse(info['ready'])
                        self.assertTrue(info['reason'])
                        self.assertEqual(pbx.requests('POST'), [])
                    else:
                        if error is not None:
                            self.assertIsInstance(error, OSError)
                        self.assertIsNone(self.state()['attempts'][0]['ended_at'])
                        self.assertEqual(len(pbx.requests('POST')), 1)
                        self.assertEqual([p for p, _ in pbx.requests('DELETE')], ['/ari/channels/' + self.channel])
                        self.places(1)
                finally:
                    gate.set()
                if operation == 'connect':
                    self.ready(self.line)

    def test_manager_revoked_after_reserve(self):
        self.setup_line()
        manager = pub.manager(1, dids=[d.OTHER], default_did=d.OTHER)
        campaign = pub.campaign(1)
        campaign['blocks']['delivery']['did'] = d.OTHER
        preview = self.p.preview('A', pub.changes(manager, campaign), self.live)
        self.assertEqual(preview['errors'], [])
        self.assertEqual(self.p.publish('A', 'change', preview['token'], self.live)['status'], 'config_published')
        r = self.send()
        self.assertNotEqual(r['outcome'], 'applied')
        self.assertTrue(r['reason'])
        self.assertEqual(self.pbx.requests('POST'), [])
        self.assertEqual(self.state()['run']['spent'], 0)
        self.assertEqual(self.config['did'], d.DID)

    def test_revocation_and_restore(self):
        for inherit in (False, True):
            with self.subTest(inherit=inherit):
                self.inherit = inherit
                self.setup_line()
                self.live['dids'] = [d.OTHER]
                old = self.cmd
                r = self.send()
                self.assertNotEqual(r['outcome'], 'applied')
                self.assertTrue(r['reason'])
                self.assertEqual(self.state()['cards'], self.before['cards'])
                self.places(0)
                self.live['dids'] = self.line.listCallerIds()
                self.assertEqual(self.send(old), r)
                self.assertEqual(self.pbx.requests('POST'), [])
                self.reserve()
                self.assertGreater(self.tokens['admission_version'], old['payload']['admission_version'])
                self.originate()

    def test_campaign_traces(self):
        for probe in ('AC-F-19', 'AC-MP-19'):
            for self.channels in (1, 2):
                with self.subTest(probe=probe, channels=self.channels):
                    self.setup_line(capacity=2)
                    peer = self.peer()
                    self.originate()
                    self.apply(self.event('dial_started', 'first'))
                    if self.channels == 1:
                        self.f.deny(peer.j)
                        self.assertEqual(len(self.pbx.requests('POST')), 1)
                        self.assertEqual(peer.state()['attempts'], [])
                        continue
                    peer.reserve()
                    if probe == 'AC-F-19':
                        self.f.ok(self.j, 'pause', level='campaign')
                    r = peer.send()
                    self.assertEqual(r['outcome'], 'applied', r)
                    first, second = [args for _, args in self.pbx.requests('POST')]
                    peer.aid, peer.channel = r['attempt_id'], second['channelId']
                    self.assertNotEqual(peer.channel, first['channelId'])
                    self.assertEqual((second['callerId'], second['endpoint']),
                                     (d.OTHER, 'PJSIP/' + d.PHONE[:-1] + '2@trunk'))
                    peer.apply(peer.event('dial_started', 'second'))
                    if probe == 'AC-MP-19':
                        self.f.ok(self.j, 'pause', level='campaign')
                    peer.apply(peer.event('answered', 'up'))
                    self.assertEqual((peer.state()['run']['spent'], len(peer.state()['calls'])), (1, 1))
                    self.assertEqual(self.state()['calls'], [])
                    self.assertNotIn('/ari/channels/' + peer.channel, [p for p, _ in self.pbx.requests('DELETE')])

    def test_ban_order(self):
        for first in ('ban', 'dial'):
            with self.subTest(first=first), ThreadPoolExecutor(2) as pool:
                self.setup_line(source=('A', d.PHONE))
                pbx = self.pbx
                if first == 'ban':
                    ready, proceed = Event(), Event()
                    sent = pool.submit(d.Line(self).queued, ready, proceed, self.cmd)
                    try:
                        self.assertTrue(ready.wait(2))
                        self.assertEqual(self.ban()['outcome'], 'applied')
                    finally:
                        proceed.set()
                    self.assertNotEqual(sent.result(3)['outcome'], 'applied')
                    self.assertEqual(pbx.requests('POST'), [])
                else:
                    pbx.post_gate.clear()
                    sent = pool.submit(self.send)
                    try:
                        self.assertTrue(pbx.posted.wait(2))
                        line, = pbx.channels
                        self.assertEqual(self.state()['attempts'][0]['line_id'], line)
                        ban = pool.submit(self.ban)
                        self.assertTrue(ban.result(2)['stop_required'])
                    finally:
                        pbx.post_gate.set()
                    self.assertEqual(sent.result(3)['outcome'], 'applied')
                    self.assertEqual(len(pbx.requests('POST')), 1)
                    self.assertEqual([p for p, _ in pbx.requests('DELETE')], ['/ari/channels/' + line])
                    self.assertIn('/ari/channels/' + line, [p for p, _ in pbx.requests('GET')])
                    self.places(1)
                self.assertEqual(self.state()['run']['spent'], 0)

    def test_lost_reply(self):
        self.setup_line()
        self.pbx.drop = True
        r = self.originate()
        self.assertEqual(self.state()['attempts'][0]['dispatch_result'], 'unknown')
        self.line.close()
        self.line = self.client(self.pbx)
        self.ready(self.line)
        self.assertEqual(self.send(restart=True), r)
        self.assertEqual(self.line.status(self.aid)['line_id'], self.channel)
        self.assertIn('/ari/channels/' + self.channel, [p for p, _ in self.pbx.requests('GET')])
        for micros in (1999999, 2000000, 2000001):
            self.f.now = d.at(12) + timedelta(microseconds=micros)
            self.line.reconcile(self.aid)
            self.assertEqual(self.state()['run']['spent'], 0)
            self.places(1)
        start = self.event('dial_started', 'late')
        receipt = self.line.onCallEvent(start)
        self.assertEqual(receipt['outcome'], 'applied')
        self.assertEqual(self.line.onCallEvent(start), receipt)
        self.assertEqual(self.state()['run']['spent'], 1)
        self.assertEqual(len(self.pbx.requests('POST')), 1)

    def test_event_binding(self):
        self.setup_line()
        self.originate()
        start = self.event('dial_started', 's')
        before = self.state()
        for field in ('source', 'profile_id', 'attempt_id', 'line_id', 'scope'):
            with self.subTest(field=field):
                wrong = dict(self.scope, owner_id='foreign') if field == 'scope' else 'foreign'
                r = self.line.onCallEvent(dict(start, **{field: wrong}))
                self.assertIn(r['outcome'], ('forbidden', 'reconcile', 'rejected'))
                for key in ('attempts', 'resources', 'jobs', 'run', 'cards'):
                    self.assertEqual(self.state()[key], before[key])
        del start['event_id']
        self.assertEqual(self.line.onCallEvent(start)['outcome'], 'reconcile')
        self.assertEqual(self.state()['run']['spent'], 0)
        start['sequence'] = 1
        r = self.line.onCallEvent(start)
        self.assertEqual(r['outcome'], 'applied')
        self.assertEqual(self.state()['run']['spent'], 1)
        self.assertEqual(self.line.onCallEvent(start), r)

    def test_ws_without_key(self):
        self.setup_line()
        self.originate()
        frame = self.frame('Dial', 's', 'Dialing', dialstatus='')
        del frame['event_id']
        self.pbx.emit(frame)
        event, r = self.events.get(timeout=3)
        self.assertFalse(event.get('event_id'))
        self.assertIsNone(event.get('sequence'))
        self.assertEqual(r['outcome'], 'reconcile')
        self.assertEqual(self.state()['run']['spent'], 0)
        self.places(1)
        self.receive(dict(frame, event_id='confirmed'), 'dial_started')
        self.assertEqual(self.state()['run']['spent'], 1)

    def test_ws_outcomes(self):
        for status, dialstatus in [('busy', 'BUSY'), ('no_answer', 'NOANSWER')]:
            with self.subTest(status=status):
                self.setup_line()
                self.originate()
                self.receive(self.frame('Dial', 'start', 'Dialing', dialstatus=''), 'dial_started')
                self.receive(self.frame('ChannelStateChange', 'r', 'Ringing'), 'ringing')
                end = self.frame('Dial', 'end', 'Down', dialstatus=dialstatus)
                self.receive(end, status)
                self.pbx.emit(end)
                self.pbx.emit(dict(end, event_id='copy'))
                self.pbx.emit(self.frame('ChannelStateChange', 'late', 'Ringing'))
                for _ in range(3):
                    event, receipt = self.events.get(timeout=3)
                    if event.get('event_id') == 'late':
                        break
                self.assertEqual(receipt['outcome'], 'late')
                state = self.state()
                self.assertEqual((len(state['jobs']), state['calls'], state['run']['spent']), (2, [], 1))
                self.assertEqual(state['attempts'][0]['status'], status)
                self.assertEqual(len(self.pbx.requests('POST')), 1)

    def test_hangup_order(self):
        for mode in ('local', 'remote', 'disconnect'):
            with self.subTest(mode=mode):
                self.setup_line()
                self.originate()
                self.receive(self.frame('Dial', 'start', 'Dialing', dialstatus=''), 'dial_started')
                self.receive(self.frame('ChannelStateChange', 'up', 'Up'), 'answered')
                path = '/ari/channels/' + self.channel
                if mode == 'local':
                    self.line.hangup(self.channel)
                    self.assertEqual([p for p, _ in self.pbx.requests('DELETE')], [path])
                if mode == 'disconnect':
                    self.pbx.disconnect()
                    self.f.now += timedelta(seconds=3)
                    self.line.reconcile(self.aid)
                self.places(1)
                self.assertIsNone(self.state()['attempts'][0]['ended_at'])
                if mode == 'disconnect':
                    self.ready(self.line)
                end = self.frame('ChannelDestroyed', 'end', 'Down', cause=16, cause_txt='Normal Clearing')
                self.receive(end, 'line_ended')
                self.line.onCallEvent(self.event('line_ended', 'end'))
                if mode == 'remote':
                    self.line.hangup(self.channel)
                self.places(0)
                state = self.state()
                self.assertEqual(datetime.fromisoformat(state['attempts'][0]['ended_at']), self.f.now)
                self.assertEqual((len(state['calls']), state['run']['spent']), (1, 1))
                self.assertTrue(all(p == path for p, _ in self.pbx.requests('DELETE')))
