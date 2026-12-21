"""Контакт из CSV до допуска, повторного импорта и источника в карточке."""
import json
import tempfile
import unittest
from pathlib import Path

from agrobot.api_campaigns import Conflict
from agrobot.api_queue import Queue
from agrobot.post_call import _card, _import_sources
from agrobot.post_call_materials import _project_materials


class UniversalImportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.service = Queue(Path(folder.name) / 'contacts.db')
        self.mid = self.service.create_manager('Мастер', 'blank')['id']
        self.cid = self.service.create_campaign(self.mid, 'Запись', 'blank')['id']
        self.schema = dict(fields=[
            dict(key='branch_code', type='string', required_before_call=True),
            dict(key='stock', type='number', unit='шт', required_before_call=True),
            dict(key='portable', type='boolean', required_before_call=True),
            dict(key='visit', type='datetime', required_before_call=True),
            dict(key='service', type='enum', options=['Ремонт', 'Диагностика']),
        ])
        self.mapping = dict(phone='Телефон', branch_code='Филиал', stock='Остаток', portable='Выезд',
                            visit='Визит', service='Услуга')
        self.header = ','.join(self.mapping.values()) + '\n'
        self.data = '+12025550103,007-А,0,нет,2027-01-03T11:00:00+03:00,Ремонт'
        blocks = self.service.campaign(self.cid)['blocks']
        blocks['schema'] = self.schema
        self.service.edit_campaign(self.cid, 1, 'Запись', blocks)
        token = self.service.preview(self.cid, 2, 1)['token']
        self.service.publish(self.cid, token, 'publish')

    def submit(self, data):
        view = self.service.preview_import(self.cid, 'csv', self.header + data, self.mapping)
        return self.service.commit_import(self.cid, view['import_id'])

    def test_typed_values_reach_admission_and_original_source(self):
        receipt = self.submit(self.data)
        cid, = receipt['contact_ids']
        self.assertEqual(self.service.commit_import(self.cid, receipt['import_id']), receipt)
        fields = self.service.queue(self.cid)['contacts'][0]['fields']
        self.assertEqual(fields['branch_code'], '007-А')
        self.assertIs(fields['portable'], False)
        self.assertIs(type(fields['stock']), int)
        self.assertEqual(fields['stock'], 0)
        self.assertEqual(fields['visit'], '2027-01-03T11:00:00+03:00')
        self.submit(self.data)
        self.service.command(self.cid, dict(kind='start', version=0, command_id='start', contact_ids=[cid]))
        with self.service.db() as db:
            card = json.loads(db.execute('SELECT card FROM attempt_cards WHERE contact_id=?', (cid,)).fetchone()[0])
            self.assertEqual(card['fields'], fields)
            row = dict(self.service.actor(self.cid), contact_id=cid, phone_e164=receipt['rows'][0]['phone'])
            sources = _import_sources(db, row, fields, self.schema)
            data, facts = _card(self.schema, card, fields, sources)
            result = _project_materials(db, self.service.actor(self.cid), row, self.schema, data, facts, {})
            for key, cell in result['fields'].items():
                self.assertEqual(cell['status'], 'imported', key)
                self.assertEqual(cell['source']['import_id'], receipt['import_id'])
                self.assertEqual(cell['source']['row_number'], 2)

    def test_nonconforming_rows_never_enter_queue(self):
        rows = [self.data.replace('007-А', ''), self.data.replace(',0,', ',NaN,'),
                self.data.replace('нет', 'возможно'), self.data.replace('+03:00', ''),
                self.data.replace('Ремонт', 'Доставка')]
        receipt = self.submit('\n'.join(rows))
        self.assertEqual(receipt['errors'], 5)
        self.assertEqual(receipt['contact_ids'], [])
        self.assertEqual([list(row['errors']) for row in receipt['rows']],
                         [['branch_code'], ['stock'], ['portable'], ['visit'], ['service']])
        self.assertFalse(self.service.queue(self.cid)['contacts'])

    def test_repeated_phone_with_different_branch_requires_resolution(self):
        receipt = self.submit(self.data + '\n' + self.data + '\n' + self.data.replace('007-А', '008-А'))
        self.assertEqual((receipt['accepted'], receipt['duplicates'], receipt['errors']), (1, 1, 1))
        self.assertEqual(self.submit(self.data.replace(',0,', ',2,'))['accepted'], 0)
        self.assertEqual(self.service.queue(self.cid)['contacts'][0]['fields']['stock'], 0)

    def test_new_publication_requires_new_field_for_old_contacts(self):
        ids = self.submit(self.data)['contact_ids']
        pending = self.service.preview_import(self.cid, 'csv', self.header + self.data, self.mapping)
        campaign = self.service.campaign(self.cid)
        blocks = campaign['blocks']
        blocks['schema']['fields'].append(dict(key='bay', type='string', required_before_call=True))
        self.service.edit_campaign(self.cid, campaign['version'], 'Запись', blocks)
        updated = self.service.campaign(self.cid)
        token = self.service.preview(self.cid, updated['version'], updated['manager_version'])['token']
        self.service.publish(self.cid, token, 'second')
        with self.assertRaisesRegex(ValueError, 'схема'):
            self.service.commit_import(self.cid, pending['import_id'])
        with self.assertRaises(Conflict):
            self.service.command(self.cid, dict(kind='start', version=0, command_id='start', contact_ids=ids))
        self.assertEqual(self.service.queue(self.cid)['runs'], [])
