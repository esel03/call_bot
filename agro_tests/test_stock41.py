"""Проверки склада без сети. Каждый файл действительно создаётся в SQLite."""

import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from agrobot.stock import Stock, decode, install


class TestStock41(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'stock.sqlite'
        self.catalog = dict(owner_id='пункт', campaign_id='прокат', items=[
            dict(model='Д-1', category='дрель', stock=1),
            dict(model='Д-2', category='дрель', stock=0),
            dict(model='П-1', category='пила', stock=3)])
        self.catalog_id = install(self.path, self.catalog)
        self.stock = Stock(self.path)

    def test_strict_catalog_and_scoped_install(self):
        other = self.path.with_name('other.sqlite')
        with self.assertRaises(ValueError):
            decode(b'{"stock":1,"stock":0}')
        for extra in [dict(model='д-1', category='иная', stock=1),
                      dict(model='А', category='иная', stock=False),
                      dict(model='А', category='иная', stock=-1)]:
            with self.assertRaises(ValueError):
                install(other, dict(self.catalog, items=self.catalog['items'] + [extra]))
            self.assertFalse(other.exists())
        with self.assertRaises(FileExistsError):
            install(self.path, self.catalog)
        self.assertNotEqual(install(other, dict(self.catalog, owner_id='другой')), self.catalog_id)
        for store in (self.stock, Stock(other)):
            self.assertEqual(store.request('reserve', dict(model='Д-1', days=2), role='write', key='one')[0], 201)
        self.assertNotEqual(self.stock.journal()['effects'][0]['external_id'],
                            Stock(other).journal()['effects'][0]['external_id'])

    def test_no_effect_for_invalid_fields_or_wrong_role(self):
        submit = self.stock.request
        valid = dict(model='Д-1', days=1)
        self.assertEqual(submit('reserve', valid, role='read', key='k')[0], 403)
        self.assertEqual(submit('reserve', valid, role='write')[0], 400)
        for value in (None, False, True, 0, '1', 1.5, 366):
            self.assertEqual(submit('reserve', dict(valid, days=value), role='write', key='k')[0], 400)
        for data in (dict(model='Д-1'), dict(valid, model=' '), dict(valid, allow_retry=True)):
            self.assertEqual(submit('reserve', data, role='write', key='k')[0], 400)
        self.assertEqual(submit('availability', dict(model='Д-2'), role='read')[1]['stock'], 0)
        self.assertEqual(submit('availability', dict(model='неизвестна'), role='read')[0], 404)
        self.assertEqual(submit('availability', dict(model='Д-1'), role='read')[1]['stock'], 1)
        self.assertEqual(self.stock.journal()['effects'], [])

    def test_completed_key_survives_reopen_and_binds_the_whole_input(self):
        data = dict(model='П-1', days=2)
        code, first = self.stock.request('reserve', data, role='write', key='first')
        self.assertEqual((code, first['status']), (201, 'confirmed'))
        self.assertNotIn(first['external_id'], ('', first['request_id'], 'first'))
        submit = Stock(self.path).request
        code, duplicate = submit('reserve', dict(days=2, model='П-1'), role='write', key='first')
        self.assertEqual((code, duplicate['external_id']), (200, first['external_id']))
        self.assertNotEqual(duplicate['request_id'], first['request_id'])
        for changed in (dict(data, days=3), dict(data, days=2.0), dict(data, model='Д-1')):
            self.assertEqual(submit('reserve', changed, role='write', key='first')[0], 409)
            self.assertEqual(submit('status', dict(changed, reservation_key='first'), role='verify')[0], 409)
        _, status = submit('status', dict(data, reservation_key='first'), role='verify')
        self.assertEqual(status['external_id'], first['external_id'])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(dict(db.execute('SELECT model,stock FROM items')), {'Д-1': 1, 'Д-2': 0, 'П-1': 2})
            self.assertEqual(db.execute('SELECT request_id,days FROM effects').fetchall(), [(first['request_id'], 2)])

    def test_conflict_requires_exclusion_and_fresh_same_category_options(self):
        submit = self.stock.request
        data = dict(model='Д-2', days=4)
        lookup = dict(data, reservation_key='old')
        self.assertEqual(submit('reserve', data, role='write', key='old')[0], 409)
        self.assertEqual(submit('options', lookup, role='verify')[0], 409)
        self.assertEqual(submit('status', lookup, role='verify')[1]['status'], 'excluded')
        self.assertEqual(submit('options', lookup, role='verify')[1]['options'],
                         [dict(resource='Д-1', model='Д-1', days=4)])
        self.assertEqual(self.stock.journal()['effects'], [])
        replacement = dict(data, model='Д-1')
        self.assertEqual(submit('reserve', replacement, role='write', key='old')[0], 409)
        self.assertEqual(submit('reserve', replacement, role='write', key='new')[0], 201)
        self.assertEqual(submit('options', lookup, role='verify')[1]['options'], [])
        self.assertEqual(submit('reserve', data, role='write', key='old', allow_retry=True)[0], 409)
        self.assertEqual([x['idempotency_key'] for x in self.stock.journal()['effects']], ['new'])

    def test_retry_requires_own_verification_and_live_permission(self):
        self.stock.pause(True)
        data = dict(model='П-1', days=2)
        submit = self.stock.request
        for key in ('left', 'right'):
            self.assertEqual(submit('reserve', data, role='write', key=key)[0], 503)
        self.stock.pause(False)
        lookup = dict(data, reservation_key='left')
        self.assertEqual(submit('status', dict(lookup, reservation_key='other'), role='verify')[0], 404)
        self.assertEqual(submit('status', lookup, role='verify')[1]['status'], 'review')
        self.assertEqual(submit('reserve', data, role='write', key='left', allow_retry=True)[0], 403)
        self.assertEqual(submit('status', lookup, role='verify', allow_retry=True)[1]['status'], 'excluded')
        self.assertEqual(submit('reserve', data, role='write', key='right', allow_retry=True)[0], 403)
        self.assertEqual(submit('reserve', data, role='write', key='left')[0], 403)
        self.assertEqual(submit('reserve', data, role='write', key='left', allow_retry=True)[0], 201)
        self.assertEqual([r['idempotency_key'] for r in self.stock.journal()['effects']], ['left'])

    def test_two_connections_compete_for_last_unit_and_duplicate(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            for model, keys, expected in [('Д-1', ('a', 'b'), [201, 409]), ('П-1', ('c', 'c'), [200, 201])]:
                work = [pool.submit(self.stock.request, 'reserve', dict(model=model, days=1), role='write', key=k)
                        for k in keys]
                self.assertEqual(sorted(job.result()[0] for job in work), expected)
        journal = self.stock.journal()
        self.assertEqual(len({r['request_id'] for r in journal['requests']}), 4)
        self.assertEqual([e['resource'] for e in journal['effects']], ['Д-1', 'П-1'])
        self.assertEqual(self.stock.request('availability', dict(model='П-1'), role='read')[1]['stock'], 2)
