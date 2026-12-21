"""Per-call media recorder. Capture actual PCM only; no SQL in the audio path."""

from datetime import datetime, timezone

from .audio_frames import FRAME_BYTES, SLIN16
from .evidence import (_attempt, _check, _duration, _id, _safe_code, _text, _transaction,
                       install, store_evidence)
from .storage import connect


class _Lane:
    """Map received sample offsets to the line clock without filling gaps with invented audio."""

    def __init__(self, direction):
        self.direction = direction
        self.data = bytearray()
        self.segments = []

    def append(self, pcm, at):
        _check(type(pcm) is bytes and len(pcm) == FRAME_BYTES, 'Повреждённый кадр')
        size = SLIN16.frame_ms
        at = max(0, at - size)
        if self.segments and at <= self.segments[-1]['end_ms'] + 1:
            at = self.segments[-1]['end_ms']
            self.segments[-1]['end_ms'] += size
        else:
            offset = len(self.data) // FRAME_BYTES * size
            self.segments.append(dict(start_ms=at, end_ms=at + size, offset_ms=offset))
        self.data.extend(pcm)
        return at, at + size

    def track(self, end_ms=None):
        segments = []
        duration_ms = 0
        for segment in self.segments:
            start = segment['start_ms']
            end = segment['end_ms'] if end_ms is None else min(segment['end_ms'], end_ms)
            if start >= end:
                break
            segments.append(dict(start_ms=start, end_ms=end, offset_ms=duration_ms))
            duration_ms += end - start
        if not segments:
            return None
        size = duration_ms * FRAME_BYTES // SLIN16.frame_ms
        return dict(track_id=self.direction, direction=self.direction,
                    media_type='audio/pcm', sample_rate=SLIN16.sample_rate, data=bytes(self.data[:size]),
                    start_ms=segments[0]['start_ms'], segments=segments)


class CallRecording:
    """One writer, one session. Store a complete sealed batch after the ASR tail is drained."""

    def __init__(self, *, attempt_id, call_id, line_id, session_id, started_ms):
        self.address = dict(attempt_id=_id(attempt_id), call_id=_id(call_id),
                            line_id=_id(line_id), session_id=_id(session_id))
        _check(type(started_ms) is int)
        self.origin = started_ms
        self.lanes = {k: _Lane(k) for k in ('in', 'out')}
        self._positions = {}
        self._voiced = {}
        self._outputs = {}
        self._lines = {}
        self._tools = {}
        self._events = []
        self._closed = False
        self._truncated = False
        self.saved = False

    @classmethod
    def from_call(cls, db, actor, address, now_ms):
        """Use the attempt's UTC origin and an observation of the owning pipeline clock."""
        row = _attempt(db, actor, address['attempt_id'])
        _check(row['call_id'] == address['call_id'] and row['line_id'] == address['line_id']
               and row['started_at'] and not row['ended_at'], 'Чужая или завершённая линия')
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row['started_at'])
        return cls(**{k: address[k] for k in ('attempt_id', 'call_id', 'line_id', 'session_id')},
                   started_ms=now_ms - max(0, round(age.total_seconds() * 1000)))

    def _own(self, event):
        return (not self._closed and all(event.get(k) == self.address[k]
                for k in ('attempt_id', 'line_id', 'session_id')))

    def _point(self, tick):
        return max(0, tick - self.origin)

    def _event(self, kind, at, **data):
        if len(self._events) >= 50000:
            self._truncated = True
            return
        item = {k: v for k, v in data.items() if v is not None}
        self._events.append(dict(event_id='media:' + str(len(self._events)), kind=kind, at_ms=at, **item))

    def _room(self, side):
        if len(self.lanes[side].data) + FRAME_BYTES > 128 * 1024 * 1024:
            self._truncated = True
            return False
        return not self._closed

    def incoming(self, sequence, pcm, received_ms, now_ms, accepted):
        """Append one 20 ms SLIN16 block; the recorder owns no queue or clock."""
        if not self._room('in'):
            return
        _check(type(sequence) is int and sequence >= 0 and sequence not in self._positions)
        tick = now_ms if received_ms is None else received_ms
        span = self.lanes['in'].append(pcm, self._point(tick))
        self._positions[sequence] = span
        if not accepted:
            self._event('rx_loss', span[0])
        if received_ms is None:
            self._event('rx_timestamp_missing', span[0])

    def speech_event(self, event):
        if not self._own(event):
            return
        turn = _safe_code(event.get('turn_id'))
        kind = event['kind']
        if kind == 'vad':
            span = self._positions.pop(event['sequence'], None)
            if event['voiced'] and turn and span is not None:
                self._voiced.setdefault(turn, [span[0], span[1]])[1] = span[1]
        elif kind == 'final' and turn and turn in self._voiced:
            start, end = self._voiced[turn]
            try:
                text = _text(event['text'], 16384)
            except ValueError:
                self._event('transcript_unavailable', end, turn_id=turn)
                return
            self._lines.setdefault(turn, dict(utterance_id=turn, track_id='in', turn_id=turn,
                                             speaker='customer', text=text, revision=event['revision'],
                                             start_ms=start, end_ms=end))
            self._event('final', end, turn_id=turn, revision=event['revision'], utterance_id=turn)
        elif kind in ('speech_started', 'review', 'no_speech', 'hangup_request', 'ended', 'awaiting_final'):
            self._event(kind, self._point(event['at_ms']), turn_id=turn, reason=_safe_code(event.get('reason')))

    def begin_output(self, turn, response, epoch, permit, now_ms):
        """Capture a permitted draft only inside the exact turn/response boundary."""
        if self._closed:
            return
        address = dict(turn_id=turn, response_id=response, playback_epoch=epoch)
        text, question = None, None
        if (type(permit) is dict and self._own(permit)
                and all(permit.get(k) == v for k, v in address.items())):
            try:
                text = _text(permit.get('text'), 16384)
            except ValueError:
                pass
            question = _safe_code(permit.get('question_id'))
        self._outputs[response, epoch] = dict(turn=turn, text=text, question=question, frames=0)
        self._event('output_started', self._point(now_ms), turn_id=turn, response_id=response,
                    question_id=question)

    def sent(self, response, epoch, sequence, pcm, now_ms):
        """Called only on successful return from MediaSession.sendAudio."""
        if not self._room('out'):
            return
        start, end = self.lanes['out'].append(pcm, self._point(now_ms))
        work = self._outputs.get((response, epoch))
        if work is None or sequence != work['frames']:
            self._event('delivery_unknown', start, response_id=response)
            if work is not None:
                work['text'] = None
            return
        work.setdefault('start', start)
        work['end'] = end
        work['frames'] += 1

    def release(self, response, epoch, reason, now_ms):
        work = self._outputs.pop((response, epoch), None)
        if self._closed or work is None:
            return
        turn = work['turn']
        end = work.get('end', self._point(now_ms))
        uid = None
        if reason == 'sent' and work['frames'] and work['text']:
            uid = f'out:{response}:{epoch}'
            if _safe_code(uid) and uid not in self._lines:
                self._lines[uid] = dict(utterance_id=uid, track_id='out', speaker='agent', turn_id=turn,
                                        start_ms=work['start'], end_ms=end, text=work['text'])
            else:
                uid = None
        self._event('output_sent' if reason == 'sent' else 'output_interrupted', end,
                    reason=_safe_code(reason), turn_id=turn, response_id=response,
                    question_id=work['question'], utterance_id=uid)

    def delivery(self, event):
        if self._own(event) and event['kind'] in ('playback_done', 'playback_aborted', 'delivery_unknown',
                                                'interrupted', 'voice_error'):
            self._event(event['kind'], self._point(event['at_ms']), turn_id=_safe_code(event.get('turn_id')),
                        response_id=_safe_code(event.get('response_id')),
                        question_id=_safe_code(event.get('question_id')))

    def read_event(self, event):
        """Whitelist only receipt metadata from the read executor's accepted journal."""
        if not self._own(event):
            return
        tid, kind = _safe_code(event.get('tool_call_id')), event['kind']
        if not tid:
            return
        at = self._point(event['at_ms'])
        if kind in ('tool_started', 'tool_denied'):
            tool = _safe_code(event.get('tool_id'))
            if tool:
                self._tools.setdefault(tid, dict(tool_call_id=tid, tool_id=tool, at_ms=at,
                                                 turn_id=_safe_code(event.get('turn_id')), status=kind))
        elif tid in self._tools:
            if kind == 'tool_sent':
                self._tools[tid].update(status='sent')
            elif kind == 'tool_finished':
                reason = _safe_code(event.get('reason'))
                self._tools[tid].update(status=reason or ('failed' if event.get('reason') else 'ok'), end_ms=at)

    def save(self, db, actor):
        """Single atomic write, including the late accepted final. Retrying is idempotent."""
        self._closed = True
        aid = self.address['attempt_id']
        with _transaction(db, write=True):
            row = _attempt(db, actor, aid)
            _check(all(row[k] == self.address[k] for k in ('call_id', 'line_id')), 'Изменена привязка линии')
            install(db)
            end = _duration(row)
            events = [event.copy() for event in self._events]
            # The PCM clock can be a little ahead of a confirmed line end
            # when buffered native frames arrive together. Keep only actual
            # samples within the attempt, preserving the original cue mapping.
            tracks = [track for lane in self.lanes.values() if (track := lane.track(end)) is not None]
            lines = [line for line in self._lines.values() if end is None or line['end_ms'] <= end]
            omitted = self._lines.keys() - {line['utterance_id'] for line in lines}
            if self._truncated or len(tracks) != 2 or omitted:
                events.append(dict(event_id='media:missing', kind='recording_incomplete', at_ms=0))
            if end is not None:
                if any(lane.segments and lane.segments[-1]['end_ms'] > end for lane in self.lanes.values()):
                    events.append(dict(event_id='media:tail', kind='recording_tail_trimmed', at_ms=end))
                for event in events:
                    # A clipped utterance cannot be used as evidence for its
                    # full text. Preserve the observed event without that link.
                    if event.get('utterance_id') in omitted:
                        event.pop('utterance_id')
                    if event['at_ms'] > end:
                        event['observed_ms'], event['at_ms'] = event['at_ms'], end
            return store_evidence(db, actor, aid, tracks=tracks, utterances=lines,
                                  tools=list(self._tools.values()), events=events)

    def save_file(self, path, actor):
        db = connect(path)
        try:
            return self.save(db, actor)
        finally:
            db.close()
