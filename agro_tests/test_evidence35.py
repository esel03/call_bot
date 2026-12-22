"""SQLite call materials over real campaign, contact and attempt rows."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from agrobot.storage import connect
from agrobot.audio_frames import SLIN16, encode_frame
from agrobot.call_recording import CallRecording
from agrobot.evidence import (install, store_evidence, bind_result, get_evidence, get_audio,
                              list_attempts, resolve_source, material_refs)


def record_attempt(db, campaign, run, person, aid, *, answered=True, minutes=0, manager='M'):
    end = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    start = end - timedelta(seconds=10)
    with db:
        db.execute('''INSERT OR IGNORE INTO recipients(owner_id,phone_e164) VALUES(?,?)''', ('O', person))
        recipient = db.execute('SELECT recipient_id FROM recipients WHERE phone_e164=?', (person,)).fetchone()[0]
        db.execute('''INSERT OR IGNORE INTO campaign_contacts(campaign_id,recipient_id,enterprise)
                      VALUES(?,?,?)''', (campaign, recipient, 'Хозяйство'))
        cid = db.execute('SELECT contact_id FROM campaign_contacts WHERE campaign_id=? AND recipient_id=?',
                         (campaign, recipient)).fetchone()[0]
        db.execute('''INSERT OR IGNORE INTO attempt_runs(owner_id,campaign_id,run_id,settings,state)
                      VALUES('O',?,?,?,'running')''',
                   (campaign, run, json.dumps(dict(manager_id=manager, snapshot_id='S'))))
        rid = db.execute('SELECT id FROM attempt_runs WHERE campaign_id=? AND run_id=?',
                         (campaign, run)).fetchone()[0]
        db.execute("INSERT OR IGNORE INTO attempt_cards(run,contact_id,card) VALUES(?,?,'{}')", (rid, cid))
        db.execute('''INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version,state,attempt_id)
                      VALUES(?,?,?,'initial',?,1,'finished',?)''', (rid, aid, cid, start.isoformat(), aid))
        db.execute('''INSERT INTO attempts(attempt_id,run,job_id,contact_id,previous_line,status,started_at,ended_at)
                      VALUES(?,?,?,?,'queued',?,?,?)''',
                   (aid, rid, aid, cid, 'answered' if answered else 'busy', start.isoformat(), end.isoformat()))
        if answered:
            db.execute('INSERT INTO attempt_calls VALUES(?,?,?,?,?)', ('C'+aid, rid, aid, cid, start.isoformat()))
    return cid


def track(name, direction):
    # Signed PCM samples. Exercise the storage format, without a media device.
    return dict(track_id=name, direction=direction, data=bytes(1600), media_type='audio/pcm', sample_rate=8000)


def speech():
    return dict(utterance_id='U', track_id='T', speaker='customer', turn_id='turn',
                start_ms=1, end_ms=95, text='Вес 12 тонн')


def field(value, source=None):
    return dict(value=value, unit='т', status='confirmed' if value is not None else 'unavailable', source=source)


class Materials(unittest.TestCase):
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

    def test_audio_reopens_with_derived_intervals(self):
        self.assertEqual(self.add_material()['recording_state'], 'ready')
        with_db = connect(self.path)
        self.addCleanup(with_db.close)
        install(with_db)
        evidence = get_evidence(with_db, self.actor, 'first')
        self.assertEqual([(t['direction'], t['end_ms']) for t in evidence['tracks']], [('in', 100), ('out', 100)])
        body, media = get_audio(with_db, self.actor, 'first', 'P')
        self.assertEqual((body[:4], media, body[-1600:]), (b'RIFF', 'audio/wav', bytes(1600)))
        self.assertEqual(evidence['events'][0]['utterance_id'], 'U')

    def test_field_and_tool_have_distinct_direct_sources(self):
        self.add_material()
        quote = resolve_source(self.db, self.actor, 'first', 'amount')
        self.assertEqual((quote['track_id'], quote['quote'], quote['utterance']['start_ms']), ('T', '12', 1))
        log = resolve_source(self.db, self.actor, 'first', 'lookup')['tool']
        self.assertEqual((log['status'], log['http_status'], log['external_id']), ('ok', 200, 'receipt'))
        self.assertNotIn('not public', json.dumps(log))
        self.assertNotIn('not public', self.db.execute(
            "SELECT body FROM evidence_entries WHERE category='tools'").fetchone()[0])

    def test_duplicate_delivery_and_conflict(self):
        self.add_material()
        self.add_material()
        with self.assertRaises(ValueError):
            store_evidence(self.db, self.actor, 'first', utterances=[dict(speech(), text='Другая реплика')])
        self.assertEqual(get_evidence(self.db, self.actor, 'first')['utterances'][0]['text'], speech()['text'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM evidence_audio').fetchone()[0], 2)

    def test_rolls_back_whole_batch_for_bad_interval(self):
        with self.assertRaises(ValueError):
            store_evidence(self.db, self.actor, 'first', tracks=[track('T', 'in')],
                           utterances=[dict(speech(), end_ms=101)])
        self.assertEqual(get_evidence(self.db, self.actor, 'first')['tracks'], [])

    def test_audio_and_utterance_cannot_switch_sides(self):
        with self.assertRaises(ValueError):
            store_evidence(self.db, self.actor, 'first', tracks=[track('T', 'out')], utterances=[speech()])
        with self.assertRaises(ValueError):
            store_evidence(self.db, self.actor, 'first', tracks=[dict(track('T', 'in'), data=b'1')])

    def test_call_scope_checked_for_reads_and_writes(self):
        self.add_material()
        for actor in (dict(self.actor, campaign_id='B'), dict(self.actor, owner_id='foreign'),
                      dict(self.actor, manager_id='elsewhere'), dict(self.actor, run_id='other')):
            with self.assertRaises(PermissionError):
                get_audio(self.db, actor, 'first', 'T')
            with self.assertRaises(PermissionError):
                resolve_source(self.db, actor, 'first', 'amount')
            with self.assertRaises(PermissionError):
                get_evidence(self.db, actor, 'first')
            with self.assertRaises(PermissionError):
                bind_result(self.db, actor, 'first', {})
            with self.assertRaises(PermissionError):
                store_evidence(self.db, actor, 'first', tracks=[track('T', 'in')])

    def test_no_answer_has_no_call_or_invented_media(self):
        record_attempt(self.db, 'A', 'R', '+12025550120', 'busy', answered=False)
        row = get_evidence(self.db, self.actor, 'busy')
        self.assertIsNone(row['call_id'])
        self.assertEqual(row['recording_state'], 'no_answer')
        self.assertFalse(row['tracks'] or row['utterances'] or row['tools'])
        with self.assertRaises(ValueError):
            store_evidence(self.db, self.actor, 'busy', tracks=[track('T', 'in')])
        self.assertEqual([r['attempt_id'] for r in list_attempts(self.db, self.actor, self.cid)], ['first', 'busy'])

    def test_missing_and_unavailable_material_are_distinct(self):
        self.assertEqual(get_evidence(self.db, self.actor, 'first')['recording_state'], 'pending')
        store_evidence(self.db, self.actor, 'first',
                       events=[dict(event_id='miss', kind='recording_unavailable', at_ms=1000)])
        self.assertEqual(get_evidence(self.db, self.actor, 'first')['recording_state'], 'unavailable')

    def test_refusal_exact_phrase_beats_incomplete_quote(self):
        from agrobot.evidence import _refusal_line
        refusal = dict(quote='Не звоните')
        a = dict(direction='in', text='Не звоните утром')
        b = dict(direction='in', text='Не звоните')
        self.assertEqual(_refusal_line(refusal, [a, b]), b)
        self.assertIsNone(_refusal_line(refusal, [a, b, dict(b)]))
        self.assertIsNone(_refusal_line(refusal, [dict(b, direction='out')]))

    def test_refusal_late_material_and_same_phone_isolation(self):
        with self.db:
            self.db.execute('''INSERT INTO refusals(refusal_id,attempt_id,reason,quote,occurred_at)
                               VALUES('ref','first','do_not_call','Не звоните',?)''',
                            (datetime.now(timezone.utc).isoformat(),))
        self.assertFalse(get_evidence(self.db, self.actor, 'first')['refusal']['complete'])
        store_evidence(self.db, self.actor, 'first', tracks=[track('T', 'in'), track('P', 'out')],
                       utterances=[dict(speech(), text='Не звоните больше')])
        refusal = get_evidence(self.db, self.actor, 'first')['refusal']
        self.assertEqual((refusal['refusal_id'], refusal['utterance_id'], refusal['complete']), ('ref', 'U', True))
        self.assertIsNone(get_evidence(self.db, dict(self.actor, campaign_id='B'), 'neighbor')['refusal'])

    def test_source_can_point_back_only_to_same_contact_and_field(self):
        self.add_material()
        record_attempt(self.db, 'A', 'R', '+12025550120', 'second')
        address = dict(attempt_id='first', source_id='amount')
        good = dict(fields=dict(weight=field(12, address)))
        bind_result(self.db, self.actor, 'second', good)
        self.assertEqual(get_evidence(self.db, self.actor, 'second')['result']['fields']['weight']['source'], address)
        record_attempt(self.db, 'A', 'R', '+12025550121', 'other')
        with self.assertRaises(ValueError):
            bind_result(self.db, self.actor, 'other', good)
        with self.assertRaises(ValueError):
            bind_result(self.db, self.actor, 'first', dict(fields=dict(another=field(12, address))))

    def test_commit_owned_by_finalizer(self):
        self.db.execute('BEGIN IMMEDIATE')
        bind_result(self.db, self.actor, 'first', dict(stage='ready'))
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()
        self.assertIsNone(get_evidence(self.db, self.actor, 'first')['result'])
        bind_result(self.db, self.actor, 'first', dict(stage='ready'))
        bind_result(self.db, self.actor, 'first', dict(stage='ready'))
        with self.assertRaises(ValueError):
            bind_result(self.db, self.actor, 'first', dict(stage='closed'))


    def test_transcript_can_arrive_before_audio_without_changing_track(self):
        store_evidence(self.db, self.actor, 'first', utterances=[dict(speech(), direction='in')])
        self.assertEqual(resolve_source(self.db, self.actor, 'first', 'U')['quote'], speech()['text'])
        with self.assertRaises(PermissionError):
            get_audio(self.db, self.actor, 'first', 'T')
        with self.assertRaises(ValueError):
            store_evidence(self.db, self.actor, 'first', tracks=[track('T', 'out')])
        with self.assertRaises(ValueError):
            store_evidence(self.db, self.actor, 'first', tracks=[dict(track('T', 'in'), data=bytes(40))])
        store_evidence(self.db, self.actor, 'first', tracks=[track('T', 'in')])
        self.assertEqual(get_audio(self.db, self.actor, 'first', 'T')[1], 'audio/wav')

    def test_native_tool_id_and_explicit_alias_resolve_only_inside_attempt(self):
        self.add_material()
        link = resolve_source(self.db, self.actor, 'first', 'api')
        self.assertEqual(link['tool'], resolve_source(self.db, self.actor, 'first', 'lookup')['tool'])
        with self.assertRaises(PermissionError):
            resolve_source(self.db, dict(self.actor, campaign_id='B'), 'neighbor', 'api')

    def test_late_materials_extend_only_original_refusal(self):
        with self.db:
            self.db.execute('''INSERT INTO refusals(refusal_id,attempt_id,reason,quote,occurred_at)
                               VALUES('episode','first','do_not_call','Не звоните',?)''',
                            (datetime.now(timezone.utc).isoformat(),))
        store_evidence(self.db, self.actor, 'first', utterances=[dict(speech(), text='Не звоните', direction='in')])
        store_evidence(self.db, self.actor, 'first', tracks=[track('T', 'in'), track('P', 'out')])
        material = self.db.execute('SELECT refusal_id,audio_ref,transcript_ref FROM refusals').fetchall()
        self.assertEqual([tuple(r) for r in material], [('episode', 'T', 'U')])
        self.assertEqual(resolve_source(self.db, self.actor, 'first', 'U')['quote'], 'Не звоните')

    def recording(self):
        with self.db:
            self.db.execute("UPDATE attempts SET line_id='line' WHERE attempt_id='first'")
        return CallRecording(attempt_id='first', call_id='Cfirst', line_id='line',
                             session_id='session', started_ms=0)

    def test_recorded_pcm_gap_maps_to_real_samples_and_scoped_source(self):
        take = self.recording()
        frames = [encode_frame((n,) * 320, SLIN16) for n in (3, -17)]
        for seq, tick in enumerate((20, 120)):
            take.incoming(seq, frames[seq], tick, tick, True)
            turn = 'U' + str(seq)
            take.speech_event(dict(take.address, kind='vad', at_ms=tick, turn_id=turn,
                                   voiced=True, sequence=seq))
            take.speech_event(dict(take.address, kind='final', at_ms=tick, turn_id=turn,
                                   revision=0, text=('Двенадцать', 'тонн')[seq]))
        take.save(self.db, self.actor)
        take.save(self.db, self.actor)
        refs = material_refs(self.db, self.actor, 'first')
        self.assertIsNone(refs['recording_ref'])
        address = refs['transcript_ref'] + ':U1'
        quote = resolve_source(self.db, self.actor, 'first', address)
        self.assertEqual((quote['utterance']['start_ms'], quote['utterance']['end_ms']), (100, 120))
        self.assertEqual((quote['audio_start_ms'], quote['audio_end_ms']), (20, 40))
        self.assertEqual(quote['quote'], 'тонн')
        raw, mime = get_audio(self.db, self.actor, 'first', quote['track_id'])
        self.assertEqual(mime, 'audio/wav')
        self.assertEqual(raw[44:], b''.join(frames))
        both = refs['transcript_ref'] + ':U0+U1'
        bind_result(self.db, self.actor, 'first',
                    dict(fields={'amount': field(12, dict(source_id=both))}))
        resolved = resolve_source(self.db, self.actor, 'first', both)
        self.assertEqual([u['text'] for u in resolved['utterances']], ['Двенадцать', 'тонн'])
        for key in ('transcript:neighbor:U1', both + '+U1', both + '+missing'):
            with self.assertRaises(PermissionError):
                resolve_source(self.db, self.actor, 'first', key)

    def test_committed_output_is_not_confirmed_delivery(self):
        take = self.recording()
        pcm = encode_frame((1024,) * 320, SLIN16)
        take.incoming(0, pcm, 20, 20, True)
        permit = dict(take.address, turn_id='q', response_id='offer', playback_epoch=1, text='Сколько тонн?')
        take.begin_output('q', 'offer', 1, permit, 20)
        take.sent('offer', 1, 0, pcm, 40)
        take.release('offer', 1, 'sent', 40)
        take.save_file(self.path, self.actor)
        row = get_evidence(self.db, self.actor, 'first')
        self.assertEqual(row['recording_state'], 'ready')
        self.assertEqual(row['recording_ref'], 'recording:first')
        self.assertIsNone(row['delivery_ref'])
        self.assertEqual([u['text'] for u in row['utterances']], ['Сколько тонн?'])
        self.assertEqual(get_audio(self.db, self.actor, 'first', 'out')[0][44:], pcm)
        self.assertEqual([e['kind'] for e in row['events']], ['output_started', 'output_sent'])

    def test_buffered_pcm_tail_does_not_discard_preceding_recording(self):
        take = self.recording()
        complete = encode_frame((17,) * 320, SLIN16)
        buffered = encode_frame((-31,) * 320, SLIN16)
        # A late native burst reaches beyond the verified 10-second line.
        for seq, tick, pcm in [(0, 20, complete), (1, 9990, buffered), (2, 10010, buffered)]:
            take.incoming(seq, pcm, tick, tick, True)
            turn = 'early' if seq == 0 else 'late'
            take.speech_event(dict(take.address, kind='vad', turn_id=turn, sequence=seq, voiced=True))
        for turn, word in [('early', 'Первый'), ('late', 'Последний')]:
            take.speech_event(dict(take.address, kind='final', turn_id=turn, revision=0, text=word))
        take.begin_output('greeting', 'greeting:0', 1, None, 20)
        take.sent('greeting:0', 1, 0, complete, 40)
        take.release('greeting:0', 1, 'sent', 40)
        take.save(self.db, self.actor)
        take.save(self.db, self.actor)
        row = get_evidence(self.db, self.actor, 'first')
        # The complete early quote and 30 ms of the late burst survive. We
        # cannot link the final late quote to a clipped recording.
        self.assertEqual([u['utterance_id'] for u in row['utterances']], ['early'])
        self.assertEqual(row['recording_state'], 'unavailable')
        track_in = next(t for t in row['tracks'] if t['direction'] == 'in')
        self.assertEqual(track_in['segments'], [dict(start_ms=0, end_ms=20, offset_ms=0),
                                               dict(start_ms=9970, end_ms=10000, offset_ms=20)])
        self.assertEqual(get_audio(self.db, self.actor, 'first', 'in')[0][44:],
                         complete + buffered + buffered[:320])
        self.assertEqual(resolve_source(self.db, self.actor, 'first', 'early')['quote'], 'Первый')
        self.assertTrue(any(event['kind'] == 'recording_tail_trimmed' for event in row['events']))
        self.assertFalse(any(event.get('utterance_id') == 'late' for event in row['events']))

    def test_tail_after_last_final_preserves_two_tracks_and_quote(self):
        take = self.recording()
        pcm = encode_frame((17,) * 320, SLIN16)
        take.incoming(0, pcm, 20, 20, True)
        take.speech_event(dict(take.address, kind='vad', turn_id='early', sequence=0, voiced=True))
        take.speech_event(dict(take.address, kind='final', turn_id='early', revision=0, text='Первый'))
        take.incoming(1, pcm, 10010, 10010, True)
        take.begin_output('greeting', 'greeting:0', 1, None, 20)
        take.sent('greeting:0', 1, 0, pcm, 40)
        take.release('greeting:0', 1, 'sent', 40)
        take.save(self.db, self.actor)
        self.assertEqual(material_refs(self.db, self.actor, 'first')['recording_ref'], 'recording:first')
        self.assertEqual(resolve_source(self.db, self.actor, 'first', 'early')['quote'], 'Первый')
        self.assertEqual(get_audio(self.db, self.actor, 'first', 'in')[0][44:], pcm + pcm[:320])

    def test_live_recording_waits_for_terminal_event_outside_write_transaction(self):
        from integration.telephony import LiveRuntime
        take = self.recording()
        ended = self.db.execute("SELECT ended_at FROM attempts WHERE attempt_id='first'").fetchone()[0]
        with self.db:
            self.db.execute("UPDATE attempts SET ended_at=NULL WHERE attempt_id='first'")

        async def verify():
            waiting = asyncio.create_task(LiveRuntime._wait_recording_boundary(
                self.db, self.actor, SimpleNamespace(**take.address)))
            await asyncio.sleep(.075)
            self.assertFalse(waiting.done())
            self.assertFalse(self.db.in_transaction)
            with self.db:
                self.db.execute("UPDATE attempts SET ended_at=? WHERE attempt_id='first'", (ended,))
            await asyncio.wait_for(waiting, 1)

        asyncio.run(verify())

    def test_live_recording_failure_has_durable_unavailable_marker(self):
        from integration.telephony import LiveRuntime
        take = self.recording()
        take.incoming(0, bytes(640), 20, 20, True)
        # A bad cue or malformed batch must roll back and leave an explicit
        # status, while the correctly scoped attempt remains available.
        take._events.append(dict(event_id='invalid', kind='final', at_ms=20, utterance_id='missing'))
        with self.assertLogs('integration.telephony', level='ERROR') as logs:
            LiveRuntime._persist_recording(self.db, self.actor, take)
        row = get_evidence(self.db, self.actor, 'first')
        self.assertIn('ValueError', logs.output[0])
        self.assertEqual(row['recording_state'], 'unavailable')
        self.assertEqual(row['tracks'], [])

    def test_cut_output_and_foreign_session_cannot_supply_a_quote(self):
        take = self.recording()
        sample = bytes(640)
        take.incoming(0, sample, 20, 20, True)
        take.speech_event(dict(take.address, turn_id='x', kind='vad', voiced=True, at_ms=20, sequence=0))
        take.speech_event(dict(take.address, session_id='another', turn_id='x', kind='final', at_ms=21,
                               text='Чужой ответ', revision=1))
        permit = dict(take.address, turn_id='x', response_id='r', playback_epoch=2, text='Вся фраза')
        take.begin_output('x', 'r', 2, permit, 25)
        take.sent('r', 2, 0, sample, 45)
        take.release('r', 2, 'cancelled', 50)
        take.delivery(dict(permit, kind='playback_aborted', at_ms=10020))
        take.save(self.db, self.actor)
        row = get_evidence(self.db, self.actor, 'first')
        self.assertEqual(row['utterances'], [])
        self.assertIsNone(row['transcript_ref'])
        self.assertEqual(row['delivery_ref'], 'delivery:first')
        self.assertEqual(row['events'][-1]['at_ms'], 10000)
        self.assertEqual(row['events'][-1]['observed_ms'], 10020)
        self.assertNotIn('Вся фраза', json.dumps(row, ensure_ascii=False))

    def test_recorded_read_receipt_exposes_metadata_only(self):
        take = self.recording()
        event = dict(take.address, tool_call_id='read', tool_id='weight', turn_id='turn',
                     inputs={'parameter': 'privatevalue'}, reference={'body': 'privatevalue'})
        take.read_event(dict(event, kind='tool_started', at_ms=25))
        take.read_event(dict(event, kind='tool_finished', at_ms=50, reason=None))
        take.save(self.db, self.actor)
        refs = material_refs(self.db, self.actor, 'first')
        self.assertEqual(refs['tool_refs'], ['read'])
        source = resolve_source(self.db, self.actor, 'first', 'read')
        self.assertEqual(source['tool']['end_ms'], 50)
        self.assertNotIn('privatevalue', json.dumps(source))
        with self.assertRaises(PermissionError):
            material_refs(self.db, dict(self.actor, run_id='other'), 'first')

    def test_changed_line_blocks_entire_recording_batch(self):
        take = self.recording()
        take.incoming(0, bytes(640), 20, 20, True)
        with self.db:
            self.db.execute("UPDATE attempts SET line_id='next' WHERE attempt_id='first'")
        with self.assertRaises(ValueError):
            take.save(self.db, self.actor)
        row = get_evidence(self.db, self.actor, 'first')
        self.assertEqual((row['tracks'], row['events']), ([], []))
