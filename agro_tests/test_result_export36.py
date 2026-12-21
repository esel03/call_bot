"""One snapshot, versioned exports and authorized replay on the real SQLite repository."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agrobot.storage import connect
from agrobot.evidence import install, store_evidence, bind_result, list_attempts
from agrobot.result_export import list_results, export_results, repeat_export
from test_evidence35 import record_attempt, track, speech, field


class Exports(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'calls.db'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        install(self.db)
        self.actor = dict(owner_id='O', campaign_id='A')
        self.cid = record_attempt(self.db, 'A', 'R', '+12025550120', 'first', minutes=2)
        self.other = record_attempt(self.db, 'B', 'R', '+12025550120', 'neighbor')

    def add_material(self):
        return store_evidence(self.db, self.actor, 'first', tracks=[track('T', 'in'), track('P', 'out')],
                              utterances=[speech()],
                              tools=[dict(tool_call_id='api', tool_id='lookup', at_ms=8, end_ms=24,
                                          status='ok', http_status=200, external_id='receipt',
                                          headers={'extra': 'not public'}, request={'key': 'not public'})],
                              events=[dict(event_id='E', kind='answer', at_ms=95, utterance_id='U')],
                              sources=[dict(source_id='amount', kind='quote', utterance_id='U',
                                            start_char=4, end_char=6, field='weight'),
                                       dict(source_id='lookup', kind='tool', tool_call_id='api')])

    def test_export_two_tables_without_products_and_typed_values(self):
        self.add_material()
        second = record_attempt(self.db, 'A', 'R', '+12025550121', 'empty')
        bind_result(self.db, self.actor, 'empty', dict(tables={'positions': [], 'taxes': []}))
        first = dict(fields=dict(weight=field(12, dict(source_id='amount')), zero=field(0),
                                 enabled=field(False), missing=field(None), tax=dict(field(False), status='без НДС')),
                     tables=dict(positions=[dict(item_id=i, fields={'price': field(10)}) for i in ('A', 'B')],
                                 taxes=[dict(item_id=i, fields={'vat': field(None)}) for i in ('C', 'D', 'E')]))
        bind_result(self.db, self.actor, 'first', first)
        text, files = export_results(self.db, self.actor, 'A')
        cards = {r['contact_id']: r for r in json.loads(text)['cards']}
        self.assertEqual(cards[second]['tables']['positions'], [])
        fields = cards[self.cid]['fields']
        self.assertIs(type(fields['zero']['value']), int)
        self.assertIs(fields['enabled']['value'], False)
        self.assertIsNone(fields['missing']['value'])
        self.assertEqual(fields['tax']['status'], 'без НДС')
        self.assertEqual(len(files['contacts.csv'].splitlines()), 3)
        self.assertEqual(sorted(len(v.splitlines()) for k, v in files.items() if k != 'contacts.csv'), [4, 5])
        self.assertIn('без НДС', files['contacts.csv'])
        self.assertIn('amount', files['contacts.csv'])

    def test_export_scope_predicates_and_empty_selection(self):
        bind_result(self.db, self.actor, 'first', dict(axes=dict(activity='active'), urgent=False))
        self.assertEqual(len(list_results(self.db, self.actor, 'A', manager_id='M',
                                         run_id='R', filters=dict(activity='active', urgent=False))), 1)
        self.assertEqual(list_results(self.db, self.actor, 'A', filters=dict(urgent=0)), [])
        self.assertEqual(list_results(self.db, self.actor, 'A', manager_id='N'), [])
        self.assertEqual(list_results(self.db, self.actor, 'A', run_id='missing'), [])
        self.assertEqual(list_results(self.db, self.actor, 'A', contact_ids=[self.other]), [])
        self.assertEqual(json.loads(export_results(self.db, self.actor, 'A', contact_ids=[])[0])['total'], 1)
        with self.assertRaises(PermissionError):
            export_results(self.db, self.actor, 'B')

    def test_repeat_and_latest_card_do_not_resurrect_old_state(self):
        bind_result(self.db, self.actor, 'first', dict(stage='one'))
        prior = export_results(self.db, self.actor, 'A')
        version = json.loads(prior[0])['snapshot_version']
        record_attempt(self.db, 'A', 'R', '+12025550120', 'second')
        bind_result(self.db, self.actor, 'second', dict(stage='two'))
        self.assertEqual(list_results(self.db, self.actor, 'A', filters=dict(stage='one')), [])
        self.assertEqual(list_results(self.db, self.actor, 'A')[0]['attempt_id'], 'second')
        self.assertEqual(prior, repeat_export(self.db, self.actor, version))
        for actor in (dict(self.actor, campaign_id='B'), dict(self.actor, run_id='wrong')):
            with self.assertRaises(PermissionError):
                repeat_export(self.db, actor, version)

    def test_invalid_export_data_never_produces_a_partial_snapshot(self):
        with self.assertRaises(ValueError):
            bind_result(self.db, self.actor, 'first', dict(fields=dict(amount=field(float('nan')))))
        with self.assertRaises(ValueError):
            bind_result(self.db, self.actor, 'first', dict(tables={'lots': [dict(item_id='same')]*2}))
        with self.assertRaises(ValueError):
            bind_result(self.db, self.actor, 'first', dict(headers={'unsafe': 'private'}))
        self.assertEqual(self.db.execute('SELECT count(*) FROM evidence_exports').fetchone()[0], 0)

    def test_complete_campaign_history_and_combined_ui_filters(self):
        record_attempt(self.db, 'A', 'R2', '+12025550121', 'last', manager='another')
        self.assertEqual([r['attempt_id'] for r in list_attempts(self.db, self.actor)], ['first', 'last'])
        self.assertEqual(len(list_attempts(self.db, self.actor, run_id='R2')), 1)
        self.assertEqual(len(list_attempts(self.db, dict(self.actor, manager_id='M'))), 1)
        bind_result(self.db, self.actor, 'first',
                    dict(enterprise='Учебная заявка', axes=dict(stage='B1', action='complete', business='won'),
                         urgent=False, incomplete=True))
        filters = dict(q='учЕБнаЯ', stage='B1', technical_status='answered', next_action='complete',
                       business_outcome='won', urgent=False, incomplete=True)
        selected = list_results(self.db, self.actor, 'A', filters=filters)
        self.assertEqual(len(selected), 1)
        self.assertEqual(json.loads(export_results(self.db, self.actor, 'A', filters=filters)[0])['cards'], selected)
        self.assertEqual(list_results(self.db, self.actor, 'A', filters=dict(filters, q='нет совпадения')), [])

    def test_frozen_empty_filter_cannot_leak_totals_after_access_is_narrowed(self):
        bind_result(self.db, self.actor, 'first', dict(stage='closed'))
        text, files = export_results(self.db, self.actor, 'A', filters=dict(stage='open'))
        self.assertEqual(len(files['contacts.csv'].splitlines()), 1)
        with self.assertRaises(PermissionError):
            repeat_export(self.db, dict(self.actor, run_id='R'), json.loads(text)['snapshot_version'])

    def test_refusal_status_falls_back_to_legacy_activity_for_listing_and_export(self):
        record_attempt(self.db, 'A', 'R', '+12025550122', 'current')
        bind_result(self.db, self.actor, 'first', dict(axes=dict(activity='active')))
        bind_result(self.db, self.actor, 'current',
                    dict(axes=dict(activity='active', refusal_status='refused_non_target')))
        for status, expected in [('active', 'first'), ('refused_non_target', 'current')]:
            filters = dict(refusal_status=status)
            rows = list_results(self.db, self.actor, 'A', filters=filters, manager_id='M')
            self.assertEqual([row['attempt_id'] for row in rows], [expected])
            body, files = export_results(self.db, self.actor, 'A', filters=filters, manager_id='M')
            self.assertEqual(json.loads(body)['cards'], rows)
            self.assertEqual(len(files['contacts.csv'].splitlines()), 2)
        original = list_results(self.db, self.actor, 'A', filters=dict(activity='active'))
        self.assertEqual({row['attempt_id'] for row in original}, {'first', 'current'})
        self.assertEqual(list_results(self.db, self.actor, 'A', manager_id='other',
                                      filters=dict(refusal_status='active')), [])
