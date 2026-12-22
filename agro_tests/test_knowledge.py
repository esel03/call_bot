"""R-021–023, R-095–096, AC-F-10; отдельно предложение M-08 / AC-MP-05."""

import tempfile
import unittest
from pathlib import Path


def doc(key, text, fmt='markdown', commercial=False):
    return dict(id=key, content=text, format=fmt, commercial=commercial)


class StoreCase(unittest.TestCase):
    def setUp(self):
        from agrobot.knowledge import KnowledgeStore

        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / 'knowledge.db')
        self.store = self.open_store(KnowledgeStore)

    def open_store(self, factory):
        store = factory(self.path)
        if hasattr(store, 'close'):
            self.addCleanup(store.close)
        return store

    def publish(self, scope, owner, *documents, version=0):
        result = self.store.publish(scope, owner, version, list(documents))
        self.assertIs(type(result), int)
        self.assertEqual(result, version + 1)

    def search(self, query, **changes):
        context = dict(manager_id='M1', manager_version=1,
                       campaign_id='C1', campaign_version=1)
        result = self.store.search(query, **(context | changes))
        self.assertIsInstance(result, list)
        return result

    def check_hits(self, hits, *expected):
        actual = []
        for hit in hits:
            self.assertIs(type(hit['version']), int)
            self.assertIsInstance(hit['fragment'], str)
            self.assertIsNotNone(hit['locator'])
            self.assertTrue(str(hit['locator']).strip())
            actual.append(tuple(hit[k] for k in (
                'scope', 'owner_id', 'version', 'document_id', 'fragment')))
        self.assertCountEqual(actual, expected)


class KnowledgeTests(StoreCase):
    def test_csv_price_points_to_physical_row(self):
        self.publish('manager', 'M1', doc('help', 'Памятка'))
        self.publish('campaign', 'C1', doc(
            'price', 'name,price\nРожь,11000\n"Лён, белый",15000\n', 'csv', True))
        hits = self.search('Лён', commercial=True, source_id='price')
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertRegex(str(hit['locator']), r'(?<!\d)3(?!\d)')
        self.assertIn('Лён, белый', hit['fragment'])
        self.assertIn('15000', hit['fragment'])
        self.assertNotIn('11000', hit['fragment'])
        self.check_hits(hits, ('campaign', 'C1', 1, 'price', hit['fragment']))

    def test_json_nested_catalog_path(self):
        self.publish('manager', 'M1', doc('catalog',
            '{"items":[{"model":"Вега"},{"model":"Орион"}]}', 'json'))
        self.publish('campaign', 'C1', doc('help', 'Памятка'))
        hits = self.search('Орион')
        self.check_hits(hits, ('manager', 'M1', 1, 'catalog', 'Орион'))
        self.assertRegex(str(hits[0]['locator']), r'items\D+1\D+model')

    def test_markdown_distinct_reproducible_fragments_and_miss(self):
        self.publish('manager', 'M1', doc('help', '# Север\n\nСосна\n\n# Юг\n\nКипарис'))
        self.publish('campaign', 'C1', doc('local', 'Берёза'))
        locators = []
        for marker, other in [('Сосна', 'Кипарис'), ('Кипарис', 'Сосна')]:
            hits = self.search(marker)
            self.assertEqual(len(hits), 1)
            fragment = hits[0]['fragment']
            self.check_hits(hits, ('manager', 'M1', 1, 'help', fragment))
            self.assertIn(marker, fragment)
            self.assertNotIn(other, fragment)
            locators.append(hits[0]['locator'])
            self.assertEqual(self.search('Несуществующий'), [])
            self.assertEqual(self.search(marker), hits)
        self.assertNotEqual(*locators)

    def test_bad_batch_and_stale_writer_leave_no_partial_version(self):
        self.publish('manager', 'M1', doc('general', 'Памятка'))
        self.publish('campaign', 'C1', doc('old', 'Сосна'))
        before = self.search('Сосна')
        self.check_hits(before, ('campaign', 'C1', 1, 'old', 'Сосна'))
        for version, bad in [(1, doc('bad', 'a,b\n1,2\n3\n', 'csv')),
                             (1, doc('bad', '{"items":[', 'json')),
                             (0, doc('valid', 'Клён'))]:
            with self.subTest(version=version, document=bad):
                with self.assertRaises(ValueError):
                    self.store.publish('campaign', 'C1', version, [doc('new', 'Липа'), bad])
                self.store = self.open_store(type(self.store))
                self.assertEqual(self.search('Сосна'), before)
                for v in (1, 2):
                    self.assertEqual(self.search('Липа', campaign_version=v), [])
        self.publish('campaign', 'C1', doc('fixed', 'Липа'), version=1)
        self.check_hits(self.search('Липа', campaign_version=2),
                        ('campaign', 'C1', 2, 'fixed', 'Липа'))
        self.assertEqual(self.search('Сосна', campaign_version=2), [])
        self.assertEqual(self.search('Сосна'), before)

    def test_conflict_returns_evidence_not_a_merged_answer(self):
        self.publish('manager', 'M1', doc('hours', 'Приём до 17:00'))
        self.publish('campaign', 'C1', doc('hours', 'Приём до 19:00'))
        self.check_hits(self.search('Приём'),
                        ('manager', 'M1', 1, 'hours', 'Приём до 17:00'),
                        ('campaign', 'C1', 1, 'hours', 'Приём до 19:00'))


class ProposedM08Tests(StoreCase):
    def test_warm_lookup_isolated_by_scope_owner_and_pinned_version(self):
        def put(scope, owner, marker, version=0):
            self.publish(scope, owner, doc('ref', 'Склад ' + marker), version=version)

        put('manager', 'M1', 'Общий')
        put('manager', 'M2', 'Другой')
        put('campaign', 'C1', 'Колос')
        put('campaign', 'C2', 'Поле')
        put('campaign', 'M1', 'Тёзка')

        def check(manager, mv, general, campaign, cv, local):
            hits = self.search('Склад', manager_id=manager, manager_version=mv,
                               campaign_id=campaign, campaign_version=cv)
            self.check_hits(hits, ('manager', manager, mv, 'ref', 'Склад ' + general),
                            ('campaign', campaign, cv, 'ref', 'Склад ' + local))

        check('M1', 1, 'Общий', 'C1', 1, 'Колос')
        check('M1', 1, 'Общий', 'C2', 1, 'Поле')
        check('M2', 1, 'Другой', 'C2', 1, 'Поле')
        check('M1', 1, 'Общий', 'M1', 1, 'Тёзка')
        put('manager', 'M1', 'Центр', 1)
        put('campaign', 'C1', 'Нива', 1)
        for reopen in (False, True):
            if reopen:
                self.store = self.open_store(type(self.store))
            check('M1', 2, 'Центр', 'C1', 1, 'Колос')
            check('M1', 1, 'Общий', 'C1', 2, 'Нива')
            check('M1', 2, 'Центр', 'C2', 1, 'Поле')
            check('M1', 1, 'Общий', 'C1', 1, 'Колос')
            self.assertEqual(self.search('Склад', manager_version=3, campaign_version=3), [])

    def test_commercial_source_cannot_leak_or_fall_back(self):
        def price(key, amount):
            return doc(key, 'Пшеница ' + amount, commercial=True)

        self.publish('manager', 'M1', price('common', '99999'))
        self.publish('campaign', 'C1', price('price', '15000'), price('other', '17000'),
                     doc('info', 'Пшеница сортовая'))
        self.publish('campaign', 'C2', price('price', '13500'), price('foreign', '18000'))

        def lookup(source, **options):
            return self.search('Пшеница', commercial=True, source_id=source, **options)

        for campaign, amount in [('C1', '15000'), ('C2', '13500'), ('C1', '15000')]:
            self.check_hits(lookup('price', campaign_id=campaign),
                            ('campaign', campaign, 1, 'price', 'Пшеница ' + amount))
        self.check_hits(lookup('other'), ('campaign', 'C1', 1, 'other', 'Пшеница 17000'))
        for source in (None, 'foreign', 'common', 'info', 'unknown'):
            with self.subTest(source=source):
                self.assertEqual(lookup(source), [])
        self.check_hits(self.search('Пшеница'), ('campaign', 'C1', 1, 'info', 'Пшеница сортовая'))
        self.assertEqual(lookup('price', campaign_version=2), [])
        self.publish('campaign', 'C1', price('price', '16000'), version=1)
        self.check_hits(lookup('price', campaign_version=2),
                        ('campaign', 'C1', 2, 'price', 'Пшеница 16000'))
        self.check_hits(lookup('price'), ('campaign', 'C1', 1, 'price', 'Пшеница 15000'))
