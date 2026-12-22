"""Этап 40 · AC-F-17, AC-MP-17.

Материалы для чтения — исторические записи на временном диске и два PCM-канала.
Проверяется хранение, представление и выборка данных. Внешних вызовов здесь нет.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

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


class Stage40ConversationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.reports, self.cid, self.other, self.person = history(Path(folder.name) / 'audio.db')

    def test_history_cannot_mix_contact_or_campaign(self):
        history_rows = self.reports.history(self.cid, self.person, 'R')['rows']
        self.assertEqual([row['attempt_id'] for row in history_rows], ['first', 'latest'])
        self.assertEqual(self.reports.history(self.cid)['rows'], history_rows)
        self.assertEqual(self.reports.history(self.other)['rows'], [])
        with self.assertRaises(PermissionError):
            self.reports.history(self.other, self.person)

    def test_unanswered_attempt_has_no_borrowed_audio(self):
        detail = self.reports.detail(self.cid, 'first')
        self.assertEqual(detail['recording_state'], 'no_answer')
        self.assertIsNone(detail['call_id'])
        self.assertFalse(detail['tracks'] or detail['utterances'])
        with self.assertRaises(PermissionError):
            self.reports.audio(self.cid, 'first', 'in')

    def test_tracks_have_independent_offsets_and_durations(self):
        detail = self.reports.detail(self.cid, 'latest')
        self.assertEqual(detail['recording_state'], 'ready')
        self.assertEqual([(t['direction'], t['start_ms'], t['end_ms']) for t in detail['tracks']],
                         [('in', 0, 400), ('out', 100, 300)])
        self.assertNotEqual(self.reports.audio(self.cid, 'latest', 'in')[2],
                            self.reports.audio(self.cid, 'latest', 'out')[2])

    def test_quote_jumps_to_digits_and_the_correct_track(self):
        reference = self.reports.detail(self.cid, 'latest')['result']['fields']['days']['source']
        source = self.reports.source(self.cid, 'latest', reference)
        self.assertEqual(source['quote'], '12')
        self.assertEqual(source['track_id'], 'in')
        self.assertEqual(source['utterance']['start_ms'], 10)

    def test_tool_link_has_no_private_headers(self):
        source = self.reports.source(self.cid, 'latest', 'query')
        self.assertEqual(source['tool']['tool_call_id'], 'query')
        self.assertNotIn('private-marker', json.dumps(source))
        self.assertNotIn('private-marker', json.dumps(self.reports.detail(self.cid, 'latest')))

    def test_audio_ranges_for_reposition_and_end_of_file(self):
        code, _, full, mime = self.reports.audio(self.cid, 'latest', 'in')
        self.assertEqual((code, full[:4], mime), (200, b'RIFF', 'audio/wav'))
        for value, expected in [('bytes=0-3', full[:4]), ('bytes=-11', full[-11:]), ('bytes=350-', full[350:])]:
            code, headers, body, _ = self.reports.audio(self.cid, 'latest', 'in', value)
            self.assertEqual((code, body), (206, expected))
            self.assertTrue(headers['Content-Range'].endswith('/' + str(len(full))))
        for value in ('bytes=90000-', 'bytes=100-90', 'bytes=1-3,6-9', 'bytes=-0'):
            code, _, body, _ = self.reports.audio(self.cid, 'latest', 'in', value)
            self.assertEqual((code, body), (416, b''))

    def test_scope_is_verified_again_for_every_media_and_source_read(self):
        with self.assertRaises(PermissionError):
            self.reports.detail(self.other, 'latest')
        with self.assertRaises(PermissionError):
            self.reports.audio(self.other, 'latest', 'in', 'bytes=0-15')
        with self.assertRaises(PermissionError):
            self.reports.source(self.other, 'latest', 'term')
