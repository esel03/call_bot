"""Tests of real policy, storage, schema and denial paths. No transport simulation."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from agrobot.data_policy import dual_project
from agrobot.dual import Dual, DualError, TIMEOUT, read_envelope
from dual_support import synthetic


class Protocol(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(TemporaryDirectory())
        self.path = Path(self.home) / 'test.sqlite'
        self.cfg = synthetic('local', 'one')
        self.profile = dict(description='На вы, коротко, без давления', role='Менеджер', style='Ясно', language='ru')
        self.scope = dict(contact=1, attempt='line', card=1, profile=1, plan=1, campaign='one')

    def test_existing_database_and_local(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE preexisting(n TEXT)')
            db.execute("INSERT INTO preexisting VALUES('первая версия')")
        for config in [None, self.cfg, None]:
            dual = Dual(self.path, 'local', config=config)
            with closing(dual.connect()) as db:
                self.assertEqual('первая версия', db.execute('SELECT n FROM preexisting').fetchone()[0])
                self.assertEqual('ok', db.execute('PRAGMA integrity_check').fetchone()[0])
        for operation in TIMEOUT:
            scope = {'manager': 'one', 'profile': 1} if operation == 'profile_draft' else self.scope
            with self.assertRaisesRegex(DualError, 'access_closed'):
                dual.request(operation, scope=scope, event='a', version=1, payload={}, instruction='', validate=dict)
        with closing(dual.connect()) as db:
            self.assertEqual((4, 0), tuple(db.execute('SELECT count(*),sum(sent) FROM dual_audit').fetchone()))

    def test_modes_and_campaign_isolation(self):
        for mode in ('LOCAL_ONLY', 'CLOUD_FILTERED', 'CLOUD_AUTHORIZED', 'unknown', None):
            dual = Dual(self.path, 'local', config=dict(self.cfg, mode=mode))
            self.assertFalse(dual.options('call_review', 'one')['enabled'])
        self.assertFalse(Dual(self.path, 'other', config=self.cfg).options('call_plan', 'one')['enabled'])
        d = Dual(self.path, 'local', config=self.cfg)
        self.assertFalse(d.options('call_plan', 'two')['enabled'])
        self.assertFalse(d.options('profile_draft', 'one')['enabled'])
        self.assertTrue(d.options('profile_draft')['enabled'])
        for op in TIMEOUT:
            cid = '' if op == 'profile_draft' else 'one'
            old = d.options(op, cid)
            self.assertTrue(d.current(op, cid, old['revision']))
            with self.assertRaisesRegex(DualError, 'permission_denied'):
                d.restrict(op, cid, revision=old['revision'], enabled=True, fields=['phone'])
            d.restrict(op, cid, revision=old['revision'], enabled=False)
            self.assertFalse(d.current(op, cid, old['revision']))
            self.assertFalse(Dual(self.path, 'local', config=self.cfg).options(op, cid)['enabled'])
            with self.assertRaises(DualError):
                d.restrict(op, cid, revision=old['revision'], enabled=True)

    def test_fields_and_text(self):
        d = Dual(self.path, 'local', config=self.cfg)
        opts = d.options('profile_draft')
        self.assertEqual(dual_project('profile_draft', self.profile, opts), self.profile)
        for extra in [dict(phone='123'), dict(audio='не передавать'), dict(enterprise='поле'),
                      dict(description='test@example.com'), dict(description='Меня зовут Антон'),
                      dict(description='Адрес дом 1'), dict(description='+1 202 555 0143'),
                      dict(description='ООО Рожь'), dict(description='https://example.com')]:
            with self.assertRaises(ValueError):
                dual_project('profile_draft', dict(self.profile, **extra), opts)
        real = dict(self.cfg, mode='CLOUD_AUTHORIZED', approved=True)
        opts = Dual(self.path, 'local', config=real).options('profile_draft')
        with self.assertRaises(ValueError):
            dual_project('profile_draft', self.profile, opts)
        dual_project('profile_draft', self.profile, opts, list(self.profile.values()))

    def test_alias_and_message(self):
        msg = dict(request_alias='x', schema_version=1, operation='turn_review', result={'actions': []})
        for patch in [dict(request_alias='y'), dict(schema_version=True), dict(operation='call_review'),
                      dict(result={'publish': True}), dict(command='send'), dict(result=None)]:
            with self.assertRaises(DualError):
                read_envelope(dict(msg, **patch), 'turn_review', 'x', dict)

    def test_no_key_and_revocation(self):
        d = Dual(self.path, 'local', config=self.cfg)
        args = dict(scope={'manager':'m', 'profile':1}, event='create', version='1', payload=self.profile,
                    instruction='', validate=dict)
        with self.assertRaisesRegex(DualError, 'no_key'):
            d.request('profile_draft', **args)
        d.rollback()
        with self.assertRaisesRegex(DualError, 'access_closed'):
            d.request('profile_draft', **args)
        with closing(d.connect()) as db:
            rows = [tuple(r) for r in db.execute('SELECT * FROM dual_audit')]
            self.assertNotIn(self.profile['description'], str(rows))
            self.assertEqual(0, db.execute('SELECT sum(sent) FROM dual_audit').fetchone()[0])
