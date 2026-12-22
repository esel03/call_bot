"""M-42..44. Local admission/knowledge probes, never an originate or a call event.

Each stand owns a fresh file. The observation path for actual calls is separate:
only the line journal can establish answer/hangup, never a reservation.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from time import monotonic_ns
from uuid import uuid4

from .attempts import AttemptStore
from .delivery import validate_delivery
from .imports import ImportStore
from .knowledge import KnowledgeStore
from .storage import connect


# manager, name, voice, did, limit, script, source, read tool, recipients
CAMPAIGNS = {
    'C1': ('M1', 'Александр', 'voice-A', '+442079460991', 2, 'Пшеница',
           'Колос: 15 000 ₽/т', 'wheat_price', ('P1', 'P2')),
    'C2': ('M1', 'Александр', 'voice-A', '+442079460991', 2, 'Ячмень',
           'Поле: 13 500 ₽/т', 'barley_price', ('P3',)),
    'C3': ('M2', 'Елена', 'voice-E', '+442079460992', 1, 'Прокат',
           'Прокат: навесное оборудование', 'rental_catalog', ('P4',)),
}
MODES = {'single': ('C1',), 'same': ('C1', 'C1'),
         'campaigns': ('C1', 'C2'), 'dual': ('C1', 'C3')}


def now():
    return datetime.now(UTC)


def _actor(campaign):
    return dict(owner_id='synthetic', campaign_id=campaign)


def _scope(campaign):
    return dict(_actor(campaign), run_id='RUN-' + campaign[1:])


def _require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


class ParallelStand:
    def __init__(self, directory, *, channels=2, shared=False):
        if type(channels) is not int or channels < 1:
            raise ValueError('channels')
        self.path = Path(directory) / ('parallel-' + uuid4().hex + '.sqlite')
        self.path.touch(mode=0o600, exist_ok=False)
        self.channels = channels
        self.shared = shared
        self.imports = {}
        # Use the real clock, choosing a local window away from midnight.
        zone = 'UTC' if 6 <= now().hour < 18 else 'Etc/GMT+12'
        for campaign, spec in CAMPAIGNS.items():
            manager, name, voice, did, limit, script, source, tool, people = spec
            if shared and 'P1' not in people:
                people = ('P1', *people)
            actor = _actor(campaign)
            mapping = dict(phone='phone', enterprise='enterprise')
            field = 'rental_days' if manager == 'M2' else 'tonnes'
            schema = dict(fields=[dict(key='enterprise', type='string', required_before_call=manager == 'M1'),
                                  dict(key=field, type='number')])
            table = 'phone,enterprise\n' + ''.join(
                f'+44207946000{p[1:]},Демо-{p}\n' for p in people)
            with closing(ImportStore(self.path, now)) as imports:
                preview = imports.preview_import(actor, 'csv', table, mapping, schema)
                receipt = imports.commit_import(actor, preview['import_id'])
                contacts = dict(zip(people, receipt['contact_ids'], strict=True))
                self.imports[campaign] = receipt
            with closing(KnowledgeStore(self.path)) as kb:
                version = kb.publish('campaign', campaign, 0, [dict(
                    id='catalog', format='markdown', commercial=True, content=source)])
            profile = dict(limit=limit, dids=[did], default_did=did)
            delivery = validate_delivery(dict(
                line_id='stand', inherit_did=True, timezone=zone, days=list(range(1, 8)),
                window_start='00:00', window_end='23:59', evening_start='18:00', weight=1,
                attempt_limit=2, busy_minutes=5, no_answer_minutes=9, limit=limit), profile, [did])
            stamp = now().isoformat()
            self.apply(campaign, 'create_run', selection=list(contacts.values()), starts_at=stamp,
                       manager_id=manager, manager_name=name, voice=voice, script=script, tool=tool,
                       schema=schema, kb_version=version,
                       did=delivery['did'], profile_id='stand', source='synthetic', delivery=delivery,
                       resource_limits=dict(platform=4, compute=4, owner=4, oats=channels,
                                            did=limit, manager=limit, campaign=limit),
                       limit=limit, attempt_limit=2, busy_minutes=5, no_answer_minutes=9, pause_minutes=3)
            for person, cid in contacts.items():
                if not shared or person == 'P1':
                    self.apply(campaign, 'create_job', job_id=campaign + '-' + person, contact_id=cid,
                               due_at=stamp, plan_version=1, basis='initial', card=dict(activity='active', stage='Б2'))

    def snapshot(self, campaign):
        with closing(AttemptStore(self.path, now)) as store:
            return store.snapshot(_actor(campaign), _scope(campaign))

    def execute(self, campaign, kind, **payload):
        if kind not in ('create_run', 'create_job', 'reserve', 'release', 'pause', 'resume'):
            raise ValueError('stand: admission only')
        version = 0 if kind == 'create_run' else self.snapshot(campaign)['version']
        command = dict(scope=_scope(campaign), kind=kind, command_id=uuid4().hex,
                       expected_version=version, occurred_at=now().isoformat(), payload=payload)
        with closing(AttemptStore(self.path, now)) as store:
            return store.execute(_actor(campaign), command)

    def apply(self, campaign, kind, **payload):
        result = self.execute(campaign, kind, **payload)
        _require(result['outcome'] == 'applied', (campaign, kind, result))
        return result

    def reserve(self, campaign, person, **route):
        return self.execute(campaign, 'reserve', job_id=campaign + '-' + person,
                            reservation_id=uuid4().hex, **route)

    def release(self, campaign, reservation):
        return self.execute(campaign, 'release', **{key: reservation[key] for key in (
            'job_id', 'reservation_id', 'claim_version', 'admission_version')})

    def race(self):
        """Simultaneous P1 requests via independent SQLite connections."""
        if not self.shared:
            raise ValueError('shared stand required')
        gate = Barrier(len(CAMPAIGNS), timeout=10)

        def compete(campaign):
            gate.wait()
            return self.reserve(campaign, 'P1')

        with ThreadPoolExecutor(len(CAMPAIGNS)) as pool:
            results = dict(zip(CAMPAIGNS, pool.map(compete, CAMPAIGNS)))
        winners = [c for c, r in results.items() if r['outcome'] == 'applied']
        _require(len(winners) == 1, results)
        with closing(connect(self.path)) as db:
            claims = db.execute('''SELECT c.campaign_id FROM recipients r JOIN campaign_contacts c
                ON c.contact_id=r.holder WHERE r.holder IS NOT NULL''').fetchall()
            _require([r[0] for r in claims] == winners, 'claim mismatch')
        for campaign in results:
            state = self.snapshot(campaign)
            _require(len(state['reservations']) == int(campaign in winners) and not state['attempts']
                     and not state['run']['spent'] and state['admission_decisions'], 'partial reservation')
        return results

    def _lookup(self, reservation, campaign, gate):
        with closing(KnowledgeStore(self.path)) as kb:
            run = self.snapshot(campaign)['run']
            started = monotonic_ns()
            hits = kb.search(':', campaign_id=campaign, campaign_version=run['kb_version'],
                             manager_id=run['manager_id'], manager_version=0,
                             commercial=True, source_id='catalog')
            _require([h['fragment'] for h in hits] == [CAMPAIGNS[campaign][6]], 'foreign knowledge')
            _require(reservation['snapshot']['manager_id'] == run['manager_id']
                     and run['did'] == CAMPAIGNS[campaign][3], 'wrong route')
            # Keep both real read sessions open while the coordinator pauses C1.
            gate.wait()
            gate.wait()
            if campaign != 'C1':
                current = self.snapshot(campaign)
                _require(not current['run']['pauses'] and reservation in current['reservations'], 'peer revoked')
                again = kb.search(':', campaign_id=campaign, campaign_version=run['kb_version'],
                                  manager_id=run['manager_id'], manager_version=0,
                                  commercial=True, source_id='catalog')
                _require(again == hits, 'peer lookup changed during pause')
            return dict(start_ns=started, end_ns=monotonic_ns(), job_id=reservation['job_id'],
                        reservation_id=reservation['reservation_id'], hits=hits, did=run['did'],
                        script=run['script'], tool=run['tool'], voice=run['voice'])

    def probe(self, mode):
        """A virgin stand per probe. Overlap here is of KB sessions, NOT phone calls."""
        if self.shared or mode not in MODES:
            raise ValueError('mode')
        campaigns = MODES[mode]
        for c in CAMPAIGNS.keys() - set(campaigns):
            self.apply(c, 'pause', level='campaign')
        active = []
        for c, person in zip(campaigns, ('P1', {'same': 'P2', 'campaigns': 'P3', 'dual': 'P4'}.get(mode))):
            result = self.reserve(c, person)
            if active and self.channels == 1:
                _require(result['outcome'] == 'blocked', 'single channel')
                break
            _require(result['outcome'] == 'applied', result)
            active.append((self.snapshot(c)['reservations'][-1], c))
        if mode == 'campaigns' and len(active) == 2:
            _require(self.reserve('C1', 'P2')['outcome'] == 'blocked', 'third admission')
        before = {c: self.snapshot(c) for c in CAMPAIGNS}
        gate = Barrier(len(active) + 1, timeout=10)
        with ThreadPoolExecutor(len(active)) as pool:
            tasks = [pool.submit(self._lookup, r, c, gate) for r, c in active]
            gate.wait()
            self.apply('C1', 'pause', level='campaign')
            paused_ns = monotonic_ns()
            gate.wait()
            sessions = [task.result() for task in tasks]
        overlap = None
        if len(active) == 2:
            overlap = min(s['end_ns'] for s in sessions) - max(s['start_ns'] for s in sessions)
            _require(overlap > 0, 'serial lookups')
        if len(active) == 2 and campaigns[1] != 'C1':
            peer = campaigns[1]
            after = self.snapshot(peer)
            _require(after['reservations'] == before[peer]['reservations'] and not after['run']['pauses'],
                     'peer affected')
        return dict(mode=mode, track='И', sessions=sessions, lookup_overlap_ns=overlap, paused_ns=paused_ns,
                    before_pause=before, after_pause={c: self.snapshot(c) for c in CAMPAIGNS},
                    audible_overlap=None)


def line_sessions(db, owner_id):
    """Actual call bounds and media identity, for a trusted stand operator only."""
    return [dict(row) for row in db.execute('''
        SELECT r.owner_id,r.campaign_id,r.run_id,json_extract(r.settings,'$.manager_id') AS manager_id,
               json_extract(r.settings,'$.did') AS did, b.did AS routed_did, a.job_id,
               a.attempt_id,a.line_id,c.call_id,c.answered_at,a.ended_at,p.media_session_id,
               s.reservation_id,s.admission_version,s.claim_version
        FROM attempt_calls c JOIN attempts a USING(run,attempt_id,contact_id) JOIN attempt_runs r ON r.id=a.run
        JOIN attempt_events e ON e.run=a.run AND e.attempt_id=a.attempt_id AND e.line_id=a.line_id
          AND e.kind='dispatch' AND e.outcome='applied'
        JOIN reservations s ON s.run=a.run AND s.job_id=a.job_id
          AND s.reservation_id=json_extract(e.request,'$.payload.reservation_id')
          AND s.admission_version=json_extract(e.request,'$.payload.admission_version')
          AND s.claim_version=json_extract(e.request,'$.payload.claim_version')
        JOIN reservation_progress p ON p.run=s.run AND p.reservation_id=s.reservation_id
          AND p.admission_version=s.admission_version
        LEFT JOIN ari_bindings b ON b.channel_id=a.line_id AND b.event_id=e.event_id
        WHERE r.owner_id=? ORDER BY c.answered_at,c.call_id''', (owner_id,))]


def intersection(first, second):
    if first['owner_id'] != second['owner_id'] or any(
            s['routed_did'] and s['routed_did'] != s['did'] for s in (first, second)):
        return None
    if any(not a.get(k) or a[k] == b.get(k) for a, b in ((first, second), (second, first))
           for k in ('attempt_id', 'call_id', 'media_session_id', 'line_id')):
        return None
    if not first['ended_at'] or not second['ended_at']:
        return None
    start = max(datetime.fromisoformat(r['answered_at']) for r in (first, second))
    end = min(datetime.fromisoformat(r['ended_at']) for r in (first, second))
    return (start, end) if start < end else None
