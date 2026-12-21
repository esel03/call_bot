"""Read the durable browser attempts through the manager's reporting contracts."""
from contextlib import closing
import json
from pathlib import Path
import wave

from agrobot.post_call_materials import project_fields, _cells
from agrobot.schema import validate_card
from integration.contracts import DialogueCapture
from integration.postcall_merge import verified_evidence, same


RUN = 'browser-test'


class BrowserAttempt:
    def __init__(self, row, recordings):
        self.packet = json.loads(row['packet'])
        self.snapshot = json.loads(row['snapshot'])
        self.capture = DialogueCapture.model_validate_json(row['capture']) if row['capture'] else None
        self.decision = json.loads(row['decision']) if row['decision'] else None
        self.provenance = json.loads(row['provenance']) if row['provenance'] else {}
        self.conflicts = json.loads(row['conflicts']) if row['conflicts'] else []
        self.state = row['state']
        self.recordings = recordings
        scope = self.packet['scope']
        self.identity = dict(manager_id=scope['manager_id'], campaign_id=scope['campaign_id'],
                             run_id=RUN, contact_id=None, attempt_id=scope['attempt_id'], call_id=None)
        self.valid = verified_evidence(self.capture) if self.capture else {}

    def audio_path(self, track):
        aid = self.identity['attempt_id']
        if track in (f'{aid}-in.wav', f'{aid}-out.wav') and track in self.packet['materials']['audio_refs']:
            path = self.recordings / track
            if path.is_file():
                return path
        raise PermissionError('Недоступная запись тестового разговора')

    def tracks(self):
        tracks = []
        for track in self.packet['materials']['audio_refs']:
            try:
                with wave.open(str(self.audio_path(track)), 'rb') as audio:
                    tracks.append(dict(track_id=track, direction='in' if track.endswith('-in.wav') else 'out',
                                       media_type='audio/wav', sample_rate=audio.getframerate(),
                                       duration_ms=round(1000 * audio.getnframes() / audio.getframerate()),
                                       start_ms=None))
            except (PermissionError, OSError, wave.Error, EOFError):
                continue
        return tracks

    def summary(self):
        packet = self.packet
        tracks = self.tracks()
        return dict(self.identity, mode='browser_test', enterprise='Тестовый разговор', phone_e164=None,
                    job_id=None, line_id=None, status=packet['technical_status'], started_at=packet['started_at'],
                    ringing_at=None, answered_at=packet['answered_at'], ended_at=packet['ended_at'],
                    snapshot_id=packet['snapshot_id'], plan_version=None, run_version=None,
                    recording_state='ready' if tracks else 'unavailable' if packet['answered_at'] else 'no_answer',
                    has_refusal=bool(self.capture and self.capture.refusal_reason), processing_status=self.state)

    def sources(self):
        return [dict(source_id=ref.evidence_id, kind='quote', utterance_id=ref.transcript_ref,
                     quote=ref.quote, turn_id=ref.turn_id, start_char=ref.start_char, end_char=ref.end_char)
                for ref in self.valid.values() if ref.kind == 'transcript_quote']

    def result(self):
        if self.decision is None:
            return None
        decision = self.decision
        schema = self.snapshot['blocks']['schema']
        values = decision['card']['fields']
        card = project_fields(schema, values, {})
        for path, _, cell in _cells(card):
            observation = self.provenance.get(path)
            if not observation or not same(observation['value'], cell['value']):
                continue
            refs = [self.valid.get(key) for key in observation['evidence_refs']]
            links = [dict(attempt_id=self.identity['attempt_id'], source_id=ref.evidence_id,
                          quote=ref.quote, start_char=ref.start_char, end_char=ref.end_char)
                     for ref in refs if ref and ref.kind == 'transcript_quote']
            if links and all(refs):
                cell['status'] = 'withdrawn' if observation['status'] == 'revoked' else 'confirmed'
                cell['source'] = links[0] if len(links) == 1 else links
        checked = validate_card(schema, values)
        axes = decision['axes']
        plan = decision['next_plan']
        review = decision['review']
        return dict(card, **self.identity, **axes, axes=axes, mode='browser_test',
                    enterprise='Тестовый разговор', phone_e164=None, started_at=self.packet['started_at'],
                    ended_at=self.packet['ended_at'], snapshot_id=self.packet['snapshot_id'],
                    config_version=self.snapshot['config_version'], card_version=decision['card']['version'],
                    decision_id=decision['decision_id'], json_ref=decision['json_ref'], refusal_id=decision['refusal_id'],
                    reason=decision['reason'], rule_id=decision['rule_id'], urgent=bool(review and review['urgent']),
                    review=review, plan_ref=plan, plan=plan, complete=checked['complete'],
                    incomplete=not checked['complete'], missing=checked['missing'], conflicts=self.conflicts,
                    occurred_at=decision['applied_at'])

    def utterances(self):
        if self.capture is None:
            return []
        capture = self.capture
        # Browser streams are concatenated PCM, without an utterance-to-track
        # offset map. Keep the actual order and audio tracks independently.
        playback = {p.response_id: p for p in capture.playback if p.delivered_text}
        lines = []

        def speech_lines(turn):
            for response in capture.speech:
                played = playback.get(response.response_id)
                if response.turn_id == turn and played:
                    lines.append(dict(utterance_id=response.response_id, turn_id=turn,
                                      direction='out', speaker='manager', text=played.delivered_text,
                                      revision=0, track_id=None, start_ms=None, end_ms=None,
                                      playback_status=played.status))

        speech_lines('opening')
        for transcript in capture.transcripts:
            lines.append(dict(utterance_id=transcript.transcript_ref, turn_id=transcript.turn_id,
                              direction='in', speaker='contact', text=transcript.text, revision=transcript.revision,
                              track_id=None, start_ms=None, end_ms=None))
            speech_lines(transcript.turn_id)
        return lines

    def detail(self):
        capture = self.capture
        summary = self.summary()
        tools = [dict(r.model_dump(mode='json', exclude={'scope'}), status=r.outcome)
                 for r in capture.tool_receipts] if capture else []
        events = [dict(p.model_dump(mode='json', exclude={'scope'}), kind='playback_' + p.status)
                  for p in capture.playback] if capture else []
        refusal = None
        if capture and capture.refusal_reason:
            ref = next((r for r in self.sources() if r['source_id'] in capture.refusal_evidence_refs), None)
            refusal = dict(reason=capture.refusal_reason, quote=ref['quote'] if ref else None,
                           source_id=ref['source_id'] if ref else None, occurred_at=summary['ended_at'])
        return dict(summary, result=self.result(), tracks=self.tracks(), utterances=self.utterances(),
                    tools=tools, sources=self.sources(), events=events, admissions=[], line_events=[], refusal=refusal,
                    recording_ref=f'recording:{summary["attempt_id"]}' if summary['recording_state']=='ready' else None,
                    transcript_ref=self.packet['materials']['transcript_ref'], delivery_ref=None,
                    tool_refs=[r['tool_call_id'] for r in tools])

    def source(self, source_id):
        link = next((s for s in self.sources() if s['source_id'] == source_id), None)
        if link is None:
            raise PermissionError('Недоступное доказательство тестового разговора')
        line = next(u for u in self.utterances() if u['utterance_id'] == link['utterance_id'])
        return dict(self.identity, **link, utterance=line, revision=line['revision'], track_id=None,
                    audio_start_ms=None, audio_end_ms=None)


class BrowserReports:
    def __init__(self, coordinator, recordings):
        self.coordinator = coordinator
        self.recordings = Path(recordings)

    def attempts(self, actor, attempt_id=None):
        if actor.get('run_id', RUN) != RUN:
            return []
        with closing(self.coordinator._connect()) as db:
            rows = db.execute('''SELECT f.*, r.decision, r.provenance, r.conflicts FROM callbot_finish f
                                 LEFT JOIN callbot_result r USING(attempt_id)
                                 WHERE f.owner_id=? AND f.campaign_id=?
                                   AND (? IS NULL OR f.attempt_id=?)
                                   AND (? IS NULL OR json_extract(f.packet,'$.scope.manager_id')=?)
                                 ORDER BY json_extract(f.packet,'$.started_at'), f.attempt_id''',
                              (actor['owner_id'], actor['campaign_id'], attempt_id, attempt_id,
                               actor.get('manager_id'), actor.get('manager_id'))).fetchall()
        return [BrowserAttempt(row, self.recordings) for row in rows]

    def attempt(self, actor, attempt_id):
        return next(iter(self.attempts(actor, attempt_id)), None)

    def results(self, actor, args):
        if args['contact_ids'] is not None or args['run_id'] not in (None, RUN):
            return []
        if args['manager_id'] is not None:
            if actor.get('manager_id', args['manager_id']) != args['manager_id']:
                return []
            actor = dict(actor, manager_id=args['manager_id'])
        return [result for attempt in self.attempts(actor) if (result := attempt.result()) is not None]
