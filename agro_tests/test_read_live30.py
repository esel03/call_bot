"""Этап 30, 05/06в–г: коммерческие справки из версий одной БЗ, без REST."""
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from agrobot.knowledge import KnowledgeStore
from agrobot.read_references import compatible, knowledge_reference


class LiveCsv(unittest.TestCase):
    def reference(self, store, version, sku, line, fragment, stock):
        hits = store.search(sku, manager_id='M1', manager_version=1,
                            campaign_id='C1', campaign_version=version,
                            commercial=True, source_id='prices')
        ref, text = knowledge_reference(hits, f'Какая цена {sku} за июнь?', True, sku)
        self.assertEqual((text, ref['fragment'], ref['locator']),
                         (fragment, fragment, f'row:{line}'))
        self.assertEqual((ref['scope'], ref['owner_id'], ref['document_id'], ref['version']),
                         ('campaign', 'C1', 'prices', version))
        self.assertEqual((ref['resource'], ref['period'], ref['price']), (sku, 'июнь', '15000'))
        if stock == '':
            self.assertNotIn('stock', ref)
        else:
            self.assertEqual(ref['stock'], stock)
        return ref

    def test_stock_cell_across_headers(self):
        layouts = (
            ('resource,period,price,unit,stock', '{},июнь,15000,руб/т,{}'),
            ('resource,stock,price,unit,period', '{},{},15000,руб/т,июнь'),
            ('resource,stock,price,unit,period', '{},{},15000,руб / т,июнь'),
        )
        with TemporaryDirectory() as folder, closing(KnowledgeStore(Path(folder) / 'kb.db')) as store:
            version = 0
            rows = []
            for header, pattern in layouts:
                for stock in ('', '0', '5'):
                    main = pattern.format('K-7', stock)
                    other = pattern.format('K-8', '5')
                    doc = dict(id='prices', format='csv', commercial=True,
                               content='\n'.join((header, main, other)))
                    version = store.publish('campaign', 'C1', version, [doc])
                    self.assertEqual(version, len(rows) + 1)
                    rows.append((version, main, other, stock))

            # После смены схемы старые строки читаются со своим заголовком.
            for version, main, other, stock in reversed(rows):
                with self.subTest(version=version, stock=stock):
                    left = self.reference(store, version, 'K-7', 2, main, stock)
                    neighbor = self.reference(store, version, 'K-8', 3, other, '5')
                    self.assertTrue(compatible(neighbor, [left]))
                    self.assertTrue(compatible(left, [neighbor]))
                    for target, row, _, value in rows:
                        with self.subTest(target=target, value=value):
                            right = self.reference(store, target, 'K-7', 2, row, value)
                            expected = {stock, value} != {'0', '5'}
                            self.assertIs(compatible(left, [right]), expected)
                            self.assertIs(compatible(left, [neighbor, right]), expected)
                            self.assertIs(compatible(left, [right, neighbor]), expected)
                    self.assertEqual(self.reference(store, version, 'K-7', 2, main, stock), left)
