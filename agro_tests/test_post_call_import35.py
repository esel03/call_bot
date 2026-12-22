"""Real contact imports through the stage 33 projection and stage 35 source resolver."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.commands import contact
from agrobot.imports import ImportStore
from agrobot.operations import now
from agrobot.post_call import _card, _import_sources
from agrobot.post_call_materials import _project_materials
from agrobot.storage import connect


class PostCallImport35(unittest.TestCase):
    def test_first_accepted_source_is_specific_to_contact_row_and_field(self):
        actor = dict(owner_id='south', campaign_id='grain')
        mapping = dict(phone='Телефон', enterprise='Организация', timezone='Пояс')
        schema = dict(fields=[dict(key=k, type='string', required_for_completion=True) for k in mapping])
        header = 'Телефон,Организация,Пояс\n'
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'contacts.sqlite'
            with closing(ImportStore(path, now)) as store:
                first = store.preview_import(actor, 'csv', header +
                    '+12025550141,Север,UTC\n+12025550142,Север,\n', mapping, schema)
                original = store.commit_import(actor, first['import_id'])
                left, right = original['rows']
                self.assertEqual(left['enterprise'], right['enterprise'])
                self.assertNotEqual(left['contact_id'], right['contact_id'])
                text = 'Телефон\tОрганизация\tПояс\n+12025550142\tСевер\tUTC\n'
                added = store.preview_import(actor, 'paste', text, mapping, schema)
                later = store.commit_import(actor, added['import_id'])
                new, = later['rows']
                self.assertEqual(new['contact_id'], right['contact_id'])
                foreign = dict(actor, campaign_id='another')
                other = store.preview_import(foreign, 'paste', text, mapping, schema)
                elsewhere = store.commit_import(foreign, other['import_id'])

            with closing(connect(path)) as db:
                row = dict(contact(db, actor, dict(actor, contact_id=right['contact_id'])))
                details = dict(phone=row['phone_e164'], enterprise=row['enterprise'], timezone=row['timezone'])
                fields, facts = _card(schema, {}, details, _import_sources(db, row, details))
                resolved = _project_materials(db, actor, row, schema, fields, facts, {})['fields']
                for key in mapping:
                    batch, record = (later, new) if key == 'timezone' else (original, right)
                    self.assertEqual(resolved[key]['status'], 'imported')
                    self.assertEqual(resolved[key]['source'], dict(kind='import', origin=batch['source'],
                                     import_id=batch['import_id'], row_number=record['row_number']))
                for key, batch, number in (('enterprise', original, left['row_number']),
                                           ('enterprise', original, right['row_number'] + 1),
                                           ('enterprise', later, new['row_number']),
                                           ('timezone', original, right['row_number']),
                                           ('timezone', elsewhere, elsewhere['rows'][0]['row_number'])):
                    with self.subTest(field=key, origin=batch['source'], number=number):
                        address = dict(import_id=batch['import_id'], row_number=number)
                        mixed = dict(facts)
                        mixed[key] = dict(facts[key], source=address)
                        result = _project_materials(db, actor, row, schema, fields, mixed, {})['fields']
                        self.assertEqual(result[key]['status'], 'unverified')
                        self.assertIsNone(result[key]['source'])
                        self.assertEqual(result['phone'], resolved['phone'])
                self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT count(*) FROM attempt_events').fetchone()[0], 0)
