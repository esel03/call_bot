"""Локальная часть AC-F-01 / AC-MP-02: R-001/002/015, M-07/21/22."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

from test_drafts import PROFILE, blocks


def manager(base, **edits):
    return dict(expected_version=base, profile=dict(deepcopy(PROFILE), **edits))


def campaign(base, mid='M1', second=False):
    data = blocks(second)
    if not second:
        data['schema']['fields'][0]['unit'] = 'руб/т'
    return dict(expected_version=base, manager_id=mid, blocks=data, field_mapping={})


def changes(m=None, c=None):
    return dict(managers={'M1': m} if m else {}, campaigns={'C1': c} if c else {})


def edited(base):
    c = campaign(base)
    c['blocks']['dialogue'].update(role='Покупатель', goal='Уточнить срок',
                                    script='Когда поставите?', branches={'да': 'срок'},
                                    objections={'позже': 'В пятницу?'})
    c['blocks']['funnel']['rules'] = [dict(rule_id='r', stage='price',
                                          when=dict(op='eq', field='price', value=10))]
    return c


class PublicationTests(unittest.TestCase):
    def setUp(self):
        from agrobot.publication import PublicationStore
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'publication.db')
        self.store = PublicationStore(self.path)
        self.addCleanup(lambda: self.store.close())
        self.peer = PublicationStore(self.path)
        self.addCleanup(self.peer.close)
        self.live = dict(dids=list(PROFILE['dids']), skills=list(PROFILE['skills']),
                         blocked=False, attempts={}, jobs={}, kb_versions={'M1': 2, 'C1': 5,
                                                                       'M2': 1, 'C2': 3})
        seed = changes(manager(0), campaign(0))
        seed['managers']['M2'] = manager(0, voice='other')
        seed['campaigns']['C2'] = campaign(0, second=True)
        self.apply('seed', seed)

    def preview(self, delta, store=None):
        p = (store or self.store).preview('A', delta, self.live)
        self.assertEqual(p['errors'], [])
        self.assertTrue(p['token'])
        return p

    def apply(self, cmd, delta, store=None):
        token = self.preview(delta, store)['token']
        r = (store or self.store).publish('A', cmd, token, self.live)
        self.assertEqual(r['status'], 'config_published', r)
        self.assertEqual(r['errors'], [])
        self.assertTrue(r['versions'])
        return r

    def state(self):
        return deepcopy([self.peer.current('A', cid) for cid in ('C1', 'C2')])

    def pair(self, row, mv, cv):
        self.assertEqual((row['manager_version'], row['config_version']), (mv, cv))

    def test_preview_cancel_and_bound_payload(self):
        before = self.state()
        delta = changes(manager(1, voice='new'), edited(1))
        p = self.preview(delta)
        self.assertEqual(set(p['bindings']['M1']), {'C1', 'C2'})
        for cid in ('C1', 'C2'):
            view = p['effective'][cid]
            self.pair(view, 2, 2 if cid == 'C1' else 1)
            self.assertEqual(view['profile']['voice'], 'new')
            self.assertEqual(view['blocks'], edited(1)['blocks'] if cid == 'C1' else blocks(True))
            self.assertEqual(p['sources'][cid]['voice'], 'manager')
            self.assertEqual(p['sources'][cid]['script'], 'campaign')
            self.assertIn('voice', str(p['diff'][cid]))
        self.assertIn('script', str(p['diff']['C1']))
        self.assertNotIn('script', str(p['diff']['C2']))
        self.store.close()  # Отмена: предложение не отправлено.
        self.store = type(self.peer)(self.path)
        self.assertEqual(self.state(), before)
        p = self.preview(delta)
        delta['managers']['M1']['profile']['voice'] = 'tampered'
        p['effective']['C1']['blocks']['dialogue'].clear()
        r = self.store.publish('A', 'edit', p['token'], self.live)
        self.assertEqual(r['status'], 'config_published')
        new = self.state()[0]
        self.assertEqual(new['profile']['voice'], 'new')
        self.assertEqual(new['blocks'], edited(1)['blocks'])
        self.assertEqual(self.store.current('A', 'C1'), new)
        with closing(type(self.peer)(self.path)) as reopened:
            self.assertEqual(reopened.current('A', 'C1'), new)

    def test_snapshot_37_to_48_and_stale_reservation(self):
        for i in range(1, 7):
            c = edited(i)
            c['blocks']['dialogue']['script'] = f'Версия {i+1}'
            self.apply(f'step{i}', changes(manager(i, voice=f'v{i+1}') if i <= 2 else None, c))
        pending = self.store.reserve('A', 'C1')
        old = self.store.confirm(self.store.reserve('A', 'C1'), self.live)
        self.pair(old, 3, 7)
        self.assertEqual(old['profile']['voice'], 'v3')
        self.assertEqual(old['blocks'], self.state()[0]['blocks'])
        self.assertEqual(old['blocks']['dialogue']['script'], 'Версия 7')
        self.assertEqual(old['kb_versions']['M1'], 2)
        self.assertEqual(old['kb_versions']['C1'], 5)
        saved = deepcopy(old)
        old['blocks']['actions'].clear()
        self.live['attempts']['C1'] = 'active'
        self.apply('next', changes(manager(3, voice='v4'), edited(7)), self.peer)
        self.live['attempts'].clear()
        self.assertEqual(self.store.confirm(pending, self.live)['status'], 'recheck_required')
        self.live['kb_versions']['C1'] = 6
        for cid, cv in [('C1', 8), ('C2', 1)]:
            new = self.store.confirm(self.store.reserve('A', cid, live=self.live), self.live)
            self.assertEqual(new['kb_versions'], {'M1': 2, cid: 6 if cid == 'C1' else 3})
            self.pair(new, 4, cv)
            self.assertEqual(new['profile']['voice'], 'v4')
            self.assertEqual(new['blocks'], edited(7)['blocks'] if cv == 8 else blocks(True))
        with closing(type(self.peer)(self.path)) as reopened:
            self.assertEqual(reopened.snapshot('A', saved['snapshot_id']), saved)

    def persisted_kb(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute('SELECT resource_id, version FROM publication_kb_versions '
                                   'WHERE owner_id=?', ('A',)))

    def assert_no_snapshot(self):
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM config_snapshots').fetchone(), (0,))

    def test_reserve_after_restart(self):
        self.store.close()
        self.peer.close()
        self.store = type(self.peer)(self.path)
        reservation = self.store.reserve('A', 'C1')
        self.assertEqual(reservation['kb_versions'], {'M1': 2, 'C1': 5})
        snapshot = self.store.confirm(reservation, self.live)
        self.assertEqual(snapshot['kb_versions'], {'M1': 2, 'C1': 5})
        self.pair(snapshot, 1, 1)

    def test_publish_input_mutation_is_not_a_kb_update(self):
        before = self.persisted_kb()
        self.live['kb_versions']['M1'] = 99
        reservation = self.store.reserve('A', 'C1')
        self.live['kb_versions']['M1'] = 2
        result = self.store.confirm(reservation, self.live)
        with self.subTest(stage='reserve'):
            self.assertEqual(reservation['kb_versions'], {'M1': 2, 'C1': 5})
        with self.subTest(stage='sqlite'):
            self.assertEqual(self.persisted_kb(), before)
        with self.subTest(stage='confirm'):
            self.assertEqual(result.get('kb_versions'), {'M1': 2, 'C1': 5}, result)

    def test_explicit_reserve_and_confirm_take_values(self):
        supplied = deepcopy(self.live)
        supplied['kb_versions']['C1'] = 6
        current = deepcopy(supplied)
        reservation = self.store.reserve('A', 'C1', live=supplied)
        supplied['kb_versions']['C1'] = 99
        expected = {'M1': 2, 'C1': 6}
        self.assertEqual(reservation['kb_versions'], expected)
        self.assertEqual(self.store.reserve('A', 'C1')['kb_versions'], expected)
        snapshot = self.store.confirm(reservation, current)
        current['kb_versions']['M1'] = 99
        self.assertEqual(snapshot['kb_versions'], expected)
        self.assertEqual(self.peer.snapshot('A', snapshot['snapshot_id']), snapshot)
        self.assertEqual(self.store.reserve('A', 'C1')['kb_versions'], expected)
        self.assertEqual(self.persisted_kb(), dict(self.live['kb_versions'], C1=6))

    def test_kb_change_requires_fresh_reservation_on_peer(self):
        pending = self.store.reserve('A', 'C1')
        newer = deepcopy(self.live)
        newer['kb_versions']['C1'] = 6
        self.assertEqual(self.store.confirm(pending, newer), {'status': 'recheck_required'})
        self.assert_no_snapshot()
        self.assertEqual(self.persisted_kb(), newer['kb_versions'])
        fresh = self.peer.reserve('A', 'C1')
        self.assertEqual(fresh['kb_versions'], {'M1': 2, 'C1': 6})
        snapshot = self.peer.confirm(fresh, newer)
        self.assertEqual(snapshot['kb_versions'], {'M1': 2, 'C1': 6})
        self.assertEqual(self.store.snapshot('A', snapshot['snapshot_id']), snapshot)

    def test_stale_connection_cannot_lower_confirmed_kb(self):
        pending = self.store.reserve('A', 'C1')
        newer = deepcopy(self.live)
        newer['kb_versions']['M1'] = 3
        active = self.peer.reserve('A', 'C2', live=newer)
        snapshot = self.peer.confirm(active, newer)
        self.assertEqual(snapshot['kb_versions'], {'M1': 3, 'C2': 3})
        self.assertEqual(self.store.confirm(pending, self.live), {'status': 'recheck_required'})
        stale = self.store.reserve('A', 'C1', live=self.live)
        self.assertEqual(stale['kb_versions'], {'M1': 3, 'C1': 5})
        self.assertEqual(self.store.confirm(stale, self.live), {'status': 'recheck_required'})
        self.assertEqual(self.persisted_kb(), newer['kb_versions'])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT snapshot_id FROM config_snapshots').fetchall(),
                             [(snapshot['snapshot_id'],)])

    def test_kb_id_collision_rejected_before_publication(self):
        before = self.state(), self.persisted_kb()
        for cid, managers, campaigns in [('M1', {}, {'M1': campaign(0)}),
                                         ('C1', {'C1': manager(0)}, {}),
                                         ('X', {'X': manager(0)}, {'X': campaign(0, 'X')})]:
            with self.subTest(cid=cid):
                delta = dict(managers=managers, campaigns=campaigns)
                result = self.store.preview('A', delta, self.live)
                self.error(result, cid, 'manager_id')
                self.assertIsNone(result['token'])
                self.assertEqual((self.state(), self.persisted_kb()), before)
                self.assert_no_snapshot()

    def test_live_rights_and_restriction(self):
        for key, value in [('blocked', True), ('dids', PROFILE['dids'][1:]), ('skills', ['stock'])]:
            with self.subTest(key=key):
                res = self.store.reserve('A', 'C1')
                r = self.store.confirm(res, dict(self.live, **{key: value}))
                self.assertEqual(r['status'], 'recheck_required')
                self.assertNotIn('snapshot_id', r)
        self.pair(self.store.confirm(self.store.reserve('A', 'C1'), self.live), 1, 1)

    def error(self, result, cid, field):
        self.assertTrue(any(e['campaign_id'] == cid and field in e['field']
                            for e in result['errors']), result)

    def test_bad_reference_and_incompatible_schema(self):
        before = self.state()
        bad = edited(1)
        bad['blocks']['funnel']['rules'][0]['when']['field'] = 'missing'
        self.error(self.store.preview('A', changes(c=bad), self.live), 'C1', 'funnel')
        for field in [dict(key='price', type='string'), dict(key='price', type='number', unit='кг'),
                      dict(key='rows', type='array<object>', fields=[dict(key='price', type='number')]),
                      dict(key='text_price', type='string')]:
            with self.subTest(field=field):
                c = campaign(1)
                c['blocks']['schema']['fields'] = [field]
                self.error(self.store.preview('A', changes(c=c), self.live), 'C1', 'schema')
                self.assertEqual(self.state(), before)
        c = campaign(1)
        c['blocks']['schema']['fields'] = [dict(key='text_price', type='string')]
        c['field_mapping'] = {'price': 'text_price'}
        self.apply('mapped', changes(c=c))
        self.assertEqual(self.state()[0]['blocks']['schema'], c['blocks']['schema'])

    def test_dependency_not_in_patch_and_rights_revoked_after_preview(self):
        before = self.state()
        for key, field in [('skills', 'skill'), ('dids', 'did')]:
            with self.subTest(key=key):
                reduced = self.live[key][:1]
                delta = changes(manager(1, **{key: reduced}), edited(1))
                self.error(self.store.preview('A', delta, self.live), 'C2', field)
                p = self.preview(changes(manager(1, voice='next'), edited(1)))
                r = self.store.publish('A', key, p['token'], dict(self.live, **{key: reduced}))
                self.assertEqual(r['status'], 'config_rejected')
                self.error(r, 'C2', field)
                self.assertEqual(self.state(), before)

    def test_races_dependency_version_new_binding_and_manager(self):
        other = campaign(1, second=True)
        other['blocks']['dialogue']['goal'] = 'Новая цель'
        for i, competing in enumerate([
                dict(managers={}, campaigns={'C2': other}),
                dict(managers={}, campaigns={'C3': campaign(0)}),
                changes(manager(1, voice='winner'))]):
            p = self.preview(changes(manager(1, voice='loser'), edited(1)))
            self.apply(f'winner{i}', competing, self.peer)
            before = self.state()
            r = self.store.publish('A', f'late{i}', p['token'], self.live)
            self.assertEqual(r['status'], 'preview_required')
            self.assertEqual(self.state(), before)
        self.assertEqual(self.peer.current('A', 'C3')['profile']['voice'], 'winner')

    def test_owner_scope(self):
        p = self.preview(changes(c=edited(1)))
        before = self.state()
        with self.assertRaises(KeyError):
            self.peer.current('B', 'C1')
        snap = self.store.confirm(self.store.reserve('A', 'C1'), self.live)
        with self.assertRaises(KeyError):
            self.peer.snapshot('B', snap['snapshot_id'])
        try:
            result = self.peer.publish('B', 'edit', p['token'], self.live)
        except (KeyError, PermissionError):
            pass
        else:
            self.assertIn(result['status'], ('forbidden', 'preview_required', 'config_rejected'))
        self.assertEqual(self.state(), before)
        self.assertEqual(self.store.publish('A', 'edit', p['token'], self.live)['status'], 'config_published')

    def test_reassignment_waits_for_reconciliation(self):
        old = self.store.confirm(self.store.reserve('A', 'C1'), self.live)
        pending = self.store.reserve('A', 'C1')
        self.live['jobs'] = {'C1': [dict(job_id='ok', compatible=True),
                                   dict(job_id='manual', compatible=False)],
                             'C2': [dict(job_id='unrelated', compatible=False)]}
        delta = changes(c=campaign(1, 'M2'))
        before = self.state()
        for state in ('active', 'unknown'):
            p = self.preview(delta)
            self.assertCountEqual(p['affected_jobs'], ['ok', 'manual'])
            self.live['attempts']['C1'] = state
            r = self.store.publish('A', state, p['token'], self.live)
            self.assertEqual(r['status'], 'config_rejected')
            self.assertEqual(self.state(), before)
            self.live['attempts'].clear()
        self.live['attempts']['C2'] = 'active'
        result = self.apply('move', delta)
        self.assertEqual(result['review_jobs'], ['manual'])
        self.assertEqual(self.store.confirm(pending, self.live)['status'], 'recheck_required')
        self.assertEqual(self.state()[0]['manager_id'], 'M2')
        self.assertEqual(self.state()[1], before[1])
        self.assertEqual(self.peer.snapshot('A', old['snapshot_id'])['manager_id'], 'M1')

    def test_atomic_event_failure_retry_and_replay(self):
        before = self.state()
        token = self.preview(changes(manager(1, voice='changed'), edited(1)))['token']
        with closing(sqlite3.connect(self.path)) as db:
            # Найти журнал публикаций по уже сохранённой команде, не по имени таблицы.
            tables = []
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                table = '"' + name.replace('"', '""') + '"'
                cols = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
                if {'owner_id', 'command_id', 'applied_at', 'event_id'} <= cols:
                    if db.execute(f"SELECT 1 FROM {table} WHERE command_id='seed'").fetchone():
                        tables.append(table)
            self.assertEqual(len(tables), 1, tables)
            table = tables[0]
            db.execute(f'''CREATE TRIGGER qa_abort AFTER INSERT ON {table}
                           WHEN NEW.command_id='atomic' BEGIN SELECT RAISE(ABORT,'qa_abort'); END''')
            query = f"SELECT event_id, applied_at FROM {table} WHERE owner_id='A' AND command_id='atomic'"
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'qa_abort'):
                self.store.publish('A', 'atomic', token, self.live)
            self.assertEqual(db.execute(query).fetchall(), [])
            self.assertEqual(self.state(), before)
            db.execute('DROP TRIGGER qa_abort')
            r = self.store.publish('A', 'atomic', token, self.live)
            self.assertEqual(r['status'], 'config_published')
            self.assertEqual(self.peer.publish('A', 'atomic', token, self.live), r)
            self.pair(self.state()[0], 2, 2)
            self.pair(self.state()[1], 2, 1)
            [(event_id, stamp)] = db.execute(query).fetchall()
            self.assertTrue(event_id)
            self.assertEqual(datetime.fromisoformat(stamp).utcoffset(), timedelta(0))
