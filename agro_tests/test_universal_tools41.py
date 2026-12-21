"""Проверки публикаций и реальных выборок SQLite. Сетевой REST проверяется отдельно."""
import json
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from agrobot.api_campaigns import Editor
from agrobot.knowledge import KnowledgeStore
from agrobot.publication import PublicationStore
from agrobot.read_references import compatible
from agrobot.source_lookup import (bind_position, iter_lookup_inputs, lookup_binding,
                                   published_lookup, validate_request)
from agrobot.tools import authorize_tool, validate_tool


def catalog(match, label, kinds, **extra):
    return dict(id='find', skill='availability', kind='knowledge', mode='read',
                inputs=list(match), lookup=dict(source_id='current', match=match, speak=label,
                                                 types=kinds, **extra))


class PublishedLookup(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = KnowledgeStore(Path(folder.name) / 'source.db')
        self.addCleanup(self.store.close)
        self.view = dict(manager_id='m', campaign_id='c', kb_versions={'m': 0, 'c': 0},
                         source_id='current')
        self.parts = catalog(dict(article='sku', warehouse='location'),
                             dict(quantity='Остаток, шт'), dict(quantity='number'))
        self.slots = catalog(dict(service='job', branch='office', day='date', zone='tz'),
                             dict(begin='Начало'), dict(begin='datetime'), option_id='code',
                             time=dict(date='day', timezone='zone', start='begin'))
        self.selection = dict(service='шиномонтаж', branch='Юг', day='2026-12-24', zone='Europe/Moscow')

    def publish(self, content):
        versions = self.view['kb_versions']
        versions['c'] = self.store.publish('campaign', 'c', versions['c'], [
            dict(id='current', format='csv', commercial=True, content=content)])

    def test_exact_warehouse_with_zero_unknown_and_versioned_correction(self):
        rows = ('sku,location,quantity,notes\n007-А,Запад,5,внутреннее\n'
                '007-А,Восток,0,закрыто\n007-Б,Восток,,нет информации')
        self.publish(rows)
        old = deepcopy(self.view)
        a = dict(article='007-А', warehouse='Запад')
        b = dict(a, warehouse='Восток')
        ref, text = published_lookup(self.store, old, self.parts, a)
        self.assertEqual(ref['rows'], [dict(values={'quantity': 5}, locator='row:2')])
        self.assertNotIn('внутреннее', json.dumps([ref, text], ensure_ascii=False))
        self.assertNotIn('notes', json.dumps(ref))
        zero, _ = published_lookup(self.store, old, self.parts, b)
        self.assertEqual(zero['rows'][0]['values']['quantity'], 0)
        self.assertTrue(compatible(ref, [zero]))
        for data in (dict(b, article='007-Б'), dict(b, article='7-А'), dict(a, warehouse='Юг')):
            with self.assertRaises(ValueError):
                published_lookup(self.store, old, self.parts, data)
        self.publish(rows.replace(',5,', ',8,'))
        newer, _ = published_lookup(self.store, self.view, self.parts, a)
        self.assertFalse(compatible(ref, [newer]))
        self.assertEqual(published_lookup(self.store, old, self.parts, a), (ref, text))
        self.publish(rows + '\n007-А,Запад,5,повтор')
        with self.assertRaises(ValueError):
            published_lookup(self.store, self.view, self.parts, a)

    def test_no_http_metadata_needed_to_access_authorized_knowledge(self):
        fields = dict(article='007-А', warehouse='Юг')
        req = authorize_tool(self.parts, ['availability'], [self.parts], fields)
        self.assertEqual(req, dict(inputs=fields, source_id='current', kind='knowledge'))
        with self.assertRaises(ValueError):
            authorize_tool(self.parts, [], [self.parts], fields)
        self.publish('sku,location,quantity\n007-А,Юг,2')
        with self.assertRaises(ValueError):
            published_lookup(self.store, dict(self.view, source_id='another'), self.parts, fields)
        with self.assertRaises(ValueError):
            published_lookup(self.store, self.view, self.parts, dict(article='007-А'))

    def test_editor_rejects_bad_headers_and_keeps_each_published_source(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'studio.sqlite'
            editor = Editor(path)
            manager = editor.create_manager('Проверка', 'blank')
            mid = manager['id']
            editor.edit_manager(mid, 1, dict(manager['profile'], skills=['availability']))
            campaign = editor.create_campaign(mid, 'Склад', 'blank')
            cid, blocks = campaign['id'], campaign['blocks']
            blocks['schema']['fields'] = [dict(key=k, type='string') for k in self.parts['inputs']]
            blocks['actions']['tools'].append(self.parts)
            blocks['dialogue']['source_id'] = 'current'
            editor.edit_campaign(cid, 1, 'Склад', blocks)
            with self.assertRaisesRegex(ValueError, 'lookup.source_id'):
                editor.preview(cid, 2, 2)
            doc = dict(id='current', format='csv', commercial=True,
                       content='sku,location,quantity\n007-А,Запад,5')
            editor.save_knowledge(cid, 1, [dict(doc, content='sku,location,left\n007-А,Запад,5')])
            with self.assertRaisesRegex(ValueError, 'quantity'):
                editor.preview(cid, 2, 2)
            editor.save_knowledge(cid, 2, [doc])
            editor.publish(cid, editor.preview(cid, 2, 2)['token'], 'first')
            with closing(PublicationStore(path)) as pub, closing(KnowledgeStore(path)) as kb:
                with editor.db() as db:
                    old_live = editor.live(db, editor.campaign(cid, db), published=True)
                first = pub.confirm(pub.reserve(editor.owner, cid), old_live)
                pending = pub.reserve(editor.owner, cid)
                editor.save_knowledge(cid, 3, [dict(doc, content='sku,location,quantity\n007-А,Запад,9')])
                editor.publish(cid, editor.preview(cid, 2, 2)['token'], 'second')
                with editor.db() as db:
                    new_live = editor.live(db, editor.campaign(cid, db), published=True)
                self.assertEqual(pub.confirm(pending, new_live)['status'], 'recheck_required')
                second = pub.confirm(pub.reserve(editor.owner, cid), new_live)
                inputs = dict(article='007-А', warehouse='Запад')
                original = pub.snapshot(editor.owner, first['snapshot_id'])
                a, _ = published_lookup(kb, original, self.parts, inputs)
                self.assertEqual(a['rows'][0]['values']['quantity'], 5)
                b, _ = published_lookup(kb, second, self.parts, inputs)
                self.assertEqual(b['rows'][0]['values']['quantity'], 9)
                self.assertEqual([a['version'], b['version']], [3, 4])

    def test_calendar_requires_each_dimension_and_keeps_each_option_separate(self):
        self.publish('job,office,date,tz,code,begin\n'
                     'шиномонтаж,Юг,2026-12-24,Europe/Moscow,a,2026-12-24T11:00:00+03:00\n'
                     'шиномонтаж,Север,2026-12-24,Europe/Moscow,b,2026-12-24T12:00:00+03:00\n'
                     'шиномонтаж,Юг,2026-12-24,Europe/Moscow,c,2026-12-24T13:00:00+03:00\n'
                     'осмотр,Юг,2026-12-24,Europe/Moscow,d,2026-12-24T14:00:00+03:00')
        ref, text = published_lookup(self.store, self.view, self.slots, self.selection)
        self.assertEqual([r['option_id'] for r in ref['rows']], ['a', 'c'])
        self.assertIn('24 декабря 2026 года в 11:00 UTC+03:00', text)
        self.assertIn('24 декабря 2026 года в 13:00 UTC+03:00', text)
        self.assertIn(ref['rows'][1]['spoken'], text)
        self.assertNotIn('12:00', text)
        self.assertNotIn('tool_call_id', ref)
        for override in (dict(zone='Asia/Vladivostok'), dict(day='2026-12-25'),
                         dict(day='2026-02-29'), dict(zone=''), dict(zone='Europe/Unknown')):
            with self.assertRaises(ValueError):
                published_lookup(self.store, self.view, self.slots, self.selection | override)

    def test_tabular_keys_only_use_the_named_row_and_native_scope(self):
        test = deepcopy(self.parts)
        test['lookup'].update(table='parts', columns=['article'])
        self.publish('sku,location,quantity\n007-А,Запад,5\n007-Б,Запад,0\n007-А,Юг,30')
        schema = dict(fields=[dict(key='warehouse', type='string'),
                              dict(key='article', type='number'),
                              dict(key='parts', type='array<object>', fields=[
                                  dict(key='article', type='string'), dict(key='warehouse', type='string')])])
        card = dict(warehouse='Запад', article=123, parts=[
            dict(item_id='first', article='007-А', warehouse='Юг'),
            dict(item_id='second', article='007-Б')])
        results = []
        for iid, args in iter_lookup_inputs(test, card):
            validate_request(schema, test, args, item_id=iid, table_key='parts', card=card)
            ref, _ = published_lookup(self.store, self.view, test, args)
            bind_position(ref, test, iid)
            results.append((ref['table_key'], ref['item_id'], ref['rows'][0]['values']['quantity']))
        self.assertEqual(results, [('parts', 'first', 5), ('parts', 'second', 0)])
        with self.assertRaises(ValueError):
            validate_request(schema, test, args, item_id='first', table_key='parts', card=card)
        with self.assertRaises(ValueError):
            validate_request(schema, test, args, item_id='second', table_key='other', card=card)
        with self.assertRaises(ValueError):
            list(iter_lookup_inputs(test, dict(card, parts=card['parts']*2)))
        self.assertEqual(list(iter_lookup_inputs(self.parts, card)),
                         [(None, dict(warehouse='Запад', article=123))])
        for override in (dict(columns=[]), dict(columns=['foreign']), dict(table=''),
                         dict(columns=['article', 'article'])):
            with self.assertRaises(ValueError):
                validate_tool(dict(test, lookup=test['lookup'] | override))

    def test_invalid_calendar_and_ambiguous_options_fail_closed(self):
        main = ('job,office,date,tz,code,begin\n'
                'шиномонтаж,Юг,2026-12-24,Europe/Moscow,a,2026-12-24T11:00:00+03:00')
        for suffix in ('a,2026-12-24T12:00:00+03:00', 'b,2026-12-24T11:00:00+03:00',
                       'b,2026-12-24T12:00:00+06:00', 'b,2026-12-25T02:00:00+03:00'):
            self.publish(main + '\nшиномонтаж,Юг,2026-12-24,Europe/Moscow,' + suffix)
            with self.assertRaises(ValueError):
                published_lookup(self.store, self.view, self.slots, self.selection)

    def test_declaration_does_not_grant_side_effects_or_arbitrary_projections(self):
        for override in (dict(types={'quantity': 'other'}), dict(match={'article': 'sku'}),
                         dict(match={'article': 'sku', 'warehouse': 'sku'}),
                         dict(speak={'auth.password.value': 'Данные'}, types={'auth.password.value': 'string'}),
                         dict(speak={'quantity[*]': 'Ответ'}, types={'quantity[*]': 'number'}),
                         dict(option_id='quantity'), dict(source_id=''), dict(execute='anything')):
            with self.assertRaises(ValueError):
                validate_tool(dict(self.parts, lookup=self.parts['lookup'] | override))
        for override in (dict(mode='write'), dict(secret_ref='x'), dict(verification={})):
            with self.assertRaises(ValueError):
                validate_tool(self.parts | override)
        lookup_binding(self.slots, self.selection)
        with self.assertRaises(ValueError):
            lookup_binding(self.slots, dict(self.selection, resource='незапрошенный ключ'))
