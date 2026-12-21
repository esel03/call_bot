"""Этап 39 · AC-F-03/07/17, AC-MP-17.

Материалы для чтения — исторические записи на временном диске и два PCM-канала.
Проверяется хранение, представление и выборка данных. Внешних вызовов здесь нет.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agrobot.api_reports import Reports
from agrobot.evidence import bind_result, store_evidence


def history(path):
    service = Reports(path)
    mid = service.create_manager('Прокат', 'rental')['id']
    cid = service.create_campaign(mid, 'Инструменты', 'rental')['id']
    other = service.create_campaign(mid, 'Машины', 'rental')['id']
    for number in (cid, other):
        service.publish(number, service.preview(number, 1, 1)['token'], number)
    data = service.preview_import(cid, 'csv', 'Телефон,Цех\n+12025550129,Деревообработка',
                                  dict(phone='Телефон', enterprise='Цех'))
    person, = service.commit_import(cid, data['import_id'])['contact_ids']
    actor = service.actor(cid)
    end = datetime.now(timezone.utc)
    with service.db(True) as db:
        rid = db.execute('''INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                            VALUES (?,?,?,?,?)''',
                         (service.owner, cid, 'R', json.dumps(dict(manager_id=mid)), 'running')).lastrowid
        db.execute("INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,'{}')", (rid, person))
        for aid, status, seconds in [('first', 'busy', 20), ('latest', 'answered', 10)]:
            start = (end - timedelta(seconds=seconds)).isoformat()
            stop = (end - timedelta(seconds=seconds-2)).isoformat()
            db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version,state,attempt_id)
                          VALUES(?,?,?,'initial',?,1,'finished',?)''', (rid, aid, person, start, aid))
            db.execute('''INSERT INTO attempts(attempt_id,run,job_id,contact_id,previous_line,status,started_at,ended_at)
                          VALUES (?,?,?,?,'queued',?,?,?)''', (aid, rid, aid, person, status, start, stop))
        db.execute('INSERT INTO attempt_calls VALUES(?,?,?,?,?)', ('conversation', rid, 'latest', person, start))
        db.execute('''INSERT INTO refusals(refusal_id,attempt_id,reason,quote,occurred_at)
                      VALUES ('local','latest','non_target','Не по адресу',?)''', (stop,))
        bind_result(db, actor, 'first', dict(stage='На обзвоне'))
        store_evidence(db, actor, 'latest',
                       tracks=[dict(track_id='in', direction='in', data=bytes(range(256))*25,
                                    media_type='audio/pcm', sample_rate=8000),
                               dict(track_id='out', direction='out', data=bytes(3200),
                                    start_ms=100, media_type='audio/pcm', sample_rate=8000)],
                       utterances=[dict(utterance_id='word', track_id='in', speaker='customer',
                                        turn_id='turn', start_ms=10, end_ms=290, text='Срок 12. Не по адресу')],
                       tools=[dict(tool_call_id='query', tool_id='catalog', at_ms=20, status='pending',
                                   headers={'internal': 'private-marker'})],
                       sources=[dict(source_id='term', kind='quote', utterance_id='word',
                                     start_char=5, end_char=7, field='days')])
        cell = dict(value=12, unit='сутки', source='term', status='confirmed')
        bind_result(db, actor, 'latest', dict(fields={'days': cell}, stage='Разбор',
                    tables=dict(items=[dict(item_id='A', fields={}), dict(item_id='B', fields={})]),
                    axes=dict(next_action='manager_review', business_outcome='refused'),
                    urgent=True, incomplete=False))
    return service, cid, other, person


class Stage39ReportsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'reports.db'
        self.reports, self.cid, self.other, self.person = history(self.path)

    def test_screen_and_export_show_the_same_rows_for_all_filters(self):
        pairs = [('run_id', 'R'), ('stage', 'Разбор'), ('q', 'рАзБоР'), ('urgent', 'true'),
                 ('incomplete', 'false'), ('technical_status', 'answered'),
                 ('business_outcome', 'refused'), ('next_action', 'manager_review')]
        view = self.reports.results(self.cid, pairs)
        body, mime, filename = self.reports.export(self.cid, pairs)
        self.assertEqual((mime, filename), ('application/json', 'results.json'))
        self.assertEqual(view['total'], 1)
        self.assertEqual(view['rows'], json.loads(body)['cards'])
        self.assertEqual([x['item_id'] for x in view['rows'][0]['tables']['items']], ['A', 'B'])

    def test_old_stage_does_not_restore_an_obsolete_result(self):
        self.assertFalse(self.reports.results(self.cid, [('stage', 'На обзвоне')])['rows'])
        self.assertFalse(self.reports.results(self.cid, [('urgent', 'false')])['rows'])
        self.assertEqual(self.reports.results(self.cid, [])['rows'][0]['attempt_id'], 'latest')

    def test_csv_archive_contains_both_table_and_contacts_files(self):
        data, mime, filename = self.reports.export(self.cid, [('format', 'csv')])
        self.assertEqual((mime, filename), ('application/zip', 'results.zip'))
        self.assertTrue(data.startswith(b'PK'))
        self.assertIn(b'contacts.csv', data)
        self.assertIn(b'table-6974656d73.csv', data)

    def test_repeat_export_is_persistent_and_scoped(self):
        prior = self.reports.export(self.cid, [])
        selections = [('snapshot_version', json.loads(prior[0])['snapshot_version'])]
        reopened = Reports(self.path)
        self.assertEqual(reopened.export(self.cid, selections), prior)
        with patch('zipfile.time.localtime', return_value=(2026, 12, 21, 12, 0, 0, 0, 0, 0)):
            zipped = reopened.export(self.cid, selections + [('format', 'csv')])
        with patch('zipfile.time.localtime', return_value=(2026, 12, 22, 12, 0, 0, 0, 0, 0)):
            self.assertEqual(reopened.export(self.cid, selections + [('format', 'csv')]), zipped)
        with self.assertRaises(PermissionError):
            reopened.export(self.other, selections)
        with self.assertRaises(ValueError):
            reopened.export(self.cid, selections + [('q', 'новая выборка')])

    def test_refusal_register_opens_only_its_source_conversation(self):
        row, = self.reports.refusals(self.cid, 'R')['rows']
        self.assertEqual((row['contact_id'], row['audio_ref'], row['transcript_ref']), (self.person, 'in', 'word'))
        self.assertTrue(row['complete'])
        self.assertEqual(row['quote'], self.reports.detail(self.cid, row['attempt_id'])['refusal']['quote'])
        self.assertEqual(row['scope'], 'campaign')
        self.assertEqual(row['source_id'], 'word')
        source = self.reports.source(self.cid, row['attempt_id'], row['source_id'])
        self.assertIn(row['quote'], source['quote'])
        self.assertEqual(self.reports.refusals(self.other)['rows'], [])
        self.assertEqual(self.reports.refusals(self.cid, 'unknown')['rows'], [])

    def test_refusal_register_owner_ban_and_missing_source(self):
        with self.reports.db(True) as db:
            db.execute("UPDATE refusals SET reason='do_not_call', quote='Нет записи такой фразы'")
        row, = self.reports.refusals(self.cid, 'R')['rows']
        self.assertEqual(row['scope'], 'owner')
        self.assertIsNone(row['source_id'])

    def test_unknown_repeated_and_ambiguous_filters_fail_closed(self):
        for pairs in [[('owner_id', 'other')], [('urgent', '0')], [('stage', 'A'), ('stage', 'B')]]:
            with self.assertRaises(ValueError):
                self.reports.results(self.cid, pairs)
            with self.assertRaises(ValueError):
                self.reports.export(self.cid, pairs)

    def test_other_owner_cannot_read_or_download(self):
        other = Reports(self.path, owner_id='unrelated')
        with self.assertRaises(PermissionError):
            other.results(self.cid, [])
        with self.assertRaises(PermissionError):
            other.export(self.cid, [('format', 'csv')])
        with self.assertRaises(PermissionError):
            other.refusals(self.cid)
