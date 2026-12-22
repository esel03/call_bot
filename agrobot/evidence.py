"""Attempt-bound call materials and immutable Post-Call projections (PRD II.6, T-CORE-11)."""

from contextlib import contextmanager
from datetime import datetime
import hashlib
import io
import json
import re
import sqlite3
import wave

from .storage import begin_write


_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS evidence_audio (
        attempt_id TEXT NOT NULL REFERENCES attempts, track_id TEXT NOT NULL,
        direction TEXT NOT NULL CHECK(direction IN ('in','out')),
        start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL CHECK(end_ms>start_ms),
        sha256 TEXT NOT NULL, audio BLOB NOT NULL,
        PRIMARY KEY(attempt_id,track_id), UNIQUE(attempt_id,direction))''',
    '''CREATE TABLE IF NOT EXISTS evidence_entries (
        attempt_id TEXT NOT NULL REFERENCES attempts, category TEXT NOT NULL,
        entry_id TEXT NOT NULL, at_ms INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(attempt_id,category,entry_id))''',
    '''CREATE TABLE IF NOT EXISTS evidence_cues (
        attempt_id TEXT NOT NULL, track_id TEXT NOT NULL, segments TEXT NOT NULL,
        PRIMARY KEY(attempt_id,track_id),
        FOREIGN KEY(attempt_id,track_id) REFERENCES evidence_audio)''',
    '''CREATE TABLE IF NOT EXISTS evidence_results (
        sequence INTEGER PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts,
        body TEXT NOT NULL, digest TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS evidence_exports (
        snapshot_version TEXT PRIMARY KEY, owner_id TEXT NOT NULL, campaign_id TEXT NOT NULL,
        selection TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS evidence_export_events (
        sequence INTEGER PRIMARY KEY, snapshot_version TEXT NOT NULL REFERENCES evidence_exports,
        kind TEXT NOT NULL, occurred_at TEXT NOT NULL)''',
)

_IDS = ('manager_id', 'campaign_id', 'run_id', 'contact_id', 'attempt_id', 'call_id')
_CATEGORIES = {'utterances': 'utterance_id', 'events': 'event_id',
               'tools': 'tool_call_id', 'sources': 'source_id'}
_SECRET = re.compile(
    r'(?:^|[^a-z0-9])(?:authorization|proxy-authorization|cookie|set-cookie|password|passwd|secret|'
    r'access[_-]?token|api[_-]?key|refresh[_-]?token|private[_-]?key|credentials?|bearer|basic\s+[a-z0-9+/=]+)'
    r'(?=$|[\s:="&])|[a-z][a-z0-9+.-]*://[^\s/]+@|-----BEGIN [\w ]*PRIVATE KEY-----', re.I)

_ATTEMPTS = '''SELECT a.attempt_id,a.run,a.job_id,a.contact_id,a.line_id,a.status,
               a.started_at,a.ringing_at,a.ended_at,c.call_id,c.answered_at,
               r.owner_id,r.campaign_id,r.run_id,r.version AS run_version,
               json_extract(r.settings,'$.manager_id') AS manager_id,
               json_extract(r.settings,'$.snapshot_id') AS snapshot_id,
               j.plan_version,p.phone_e164,k.enterprise
        FROM attempts a JOIN attempt_runs r ON r.id=a.run
        JOIN attempt_jobs j ON j.run=a.run AND j.job_id=a.job_id AND j.contact_id=a.contact_id
        JOIN campaign_contacts k ON k.contact_id=a.contact_id AND k.campaign_id=r.campaign_id
        JOIN recipients p ON p.recipient_id=k.recipient_id AND p.owner_id=r.owner_id
        LEFT JOIN attempt_calls c ON c.attempt_id=a.attempt_id AND c.run=a.run AND c.contact_id=a.contact_id
        WHERE r.owner_id=? AND r.campaign_id=?'''


def _check(ok, message='Некорректный материал'):
    if not ok:
        raise ValueError(message)


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _text(value, limit=256):
    _check(type(value) is str and value and len(value) <= limit and value == value.strip()
           and value.isprintable() and not _SECRET.search(value), 'Недопустимый текст или идентификатор')
    return value


def _id(value):
    _text(value)
    _check(not any(c in value for c in ('/', '\\', '?', '#', '@', '=', '&', '\0'))
           and value not in ('.', '..'), 'Не локальный идентификатор')
    return value


def _integer(value, minimum=0):
    _check(type(value) is int and minimum <= value <= 2**63 - 1, 'Неверная граница')
    return value


@contextmanager
def _transaction(db, *, write=False):
    """Keep the caller's transaction intact, including on a failed append."""
    outer = db.in_transaction
    if outer:
        db.execute('SAVEPOINT evidence_change')
    elif write:
        begin_write(db)
    else:
        db.execute('BEGIN')
    try:
        yield
        if outer:
            db.execute('RELEASE evidence_change')
        else:
            db.commit()
    except BaseException:
        if outer:
            db.execute('ROLLBACK TO evidence_change')
            db.execute('RELEASE evidence_change')
        else:
            db.rollback()
        raise


def install(db):
    """Idempotent extension of storage.connect; no separate PRAGMA user_version."""
    with _transaction(db, write=True):
        for sql in _SCHEMA:
            db.execute(sql)


def _scope(actor, campaign_id=None):
    if (type(actor) is not dict or any(type(actor.get(k)) is not str or not actor[k].strip()
                                      for k in ('owner_id', 'campaign_id'))
            or campaign_id is not None and actor['campaign_id'] != campaign_id):
        raise PermissionError('Недоступная область')
    return actor['owner_id'], actor['campaign_id']


def _visible(actor, row):
    return all(k not in actor or actor[k] == row[k] for k in ('manager_id', 'run_id'))


def _attempt(db, actor, aid):
    scope = _scope(actor)
    if type(aid) is not str:
        raise PermissionError('Недоступная попытка')
    row = db.execute(_ATTEMPTS + ' AND a.attempt_id=?', (*scope, aid)).fetchone()
    if not row or not _visible(actor, row):
        raise PermissionError('Недоступная попытка')
    return dict(row)


def _duration(row):
    if not row['started_at'] or not row['ended_at']:
        return None
    diff = datetime.fromisoformat(row['ended_at']) - datetime.fromisoformat(row['started_at'])
    return _integer(round(diff.total_seconds() * 1000))


def _time(row, value):
    limit = _duration(row)
    _check(_integer(value) >= 0 and (limit is None or value <= limit), 'За пределами попытки')
    return value


def _wav(data, media_type, rate):
    """Store self-contained mono PCM WAV and derive the interval from decoded frame count."""
    _check(type(data) is bytes and 0 < len(data) <= 128 * 1024 * 1024, 'Нужны байты аудио')
    if media_type == 'audio/pcm':
        _check(type(rate) is int and 8000 <= rate <= 96000 and len(data) % 2 == 0)
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as out:
            out.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
            out.writeframes(data)
        data = buf.getvalue()
    else:
        _check(media_type == 'audio/wav' and rate is None)
    try:
        with wave.open(io.BytesIO(data), 'rb') as src:
            rate, width, count = src.getframerate(), src.getsampwidth(), src.getnframes()
            _check(src.getnchannels() == 1 and 8000 <= rate <= 96000 and width in (1, 2, 3, 4)
                   and src.getcomptype() == 'NONE' and count > 0, 'Неподдерживаемый WAV')
            frames = src.readframes(count)
            _check(len(frames) == width * count, 'Оборванная запись')
    except (wave.Error, EOFError, OverflowError) as exc:
        raise ValueError('Повреждённый WAV') from exc
    # Strip arbitrary container metadata before serving the recording to a browser.
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as out:
        out.setparams((1, width, rate, 0, 'NONE', 'not compressed'))
        out.writeframes(frames)
    return buf.getvalue(), (count * 1000 + rate - 1) // rate


def _recorded_segments(raw, start, duration):
    if raw is None:
        return [dict(start_ms=start, end_ms=start + duration, offset_ms=0)]
    _check(type(raw) is list and raw and len(raw) <= 200000, 'Нет шкалы дорожки')
    offset, previous = 0, start
    for cell in raw:
        _check(type(cell) is dict and cell.keys() == {'start_ms', 'end_ms', 'offset_ms'})
        left, right = _integer(cell['start_ms']), _integer(cell['end_ms'])
        _check(previous <= left < right and _integer(cell['offset_ms']) == offset,
               'Разрыв адреса WAV или пересечение интервалов')
        previous, offset = right, offset + right - left
    _check(raw[0]['start_ms'] == start and offset == duration, 'Шкала не покрывает WAV')
    return raw


def _cue(segments, at, *, end=False):
    for segment in segments:
        left, right = segment['start_ms'], segment['end_ms']
        if (left < at <= right if end else left <= at < right):
            return segment['offset_ms'] + at - left
    raise ValueError('Граница реплики вне записанного звука')


def _segments(db, aid, tid, start, end):
    row = db.execute('SELECT segments FROM evidence_cues WHERE attempt_id=? AND track_id=?',
                     (aid, tid)).fetchone()
    return json.loads(row[0]) if row else _recorded_segments(None, start, end-start)


def _track(db, row, track):
    _check(set(track) <= {'track_id', 'direction', 'data', 'media_type', 'sample_rate', 'start_ms', 'end_ms',
                         'segments'})
    aid, tid, direction = row['attempt_id'], _id(track['track_id']), track['direction']
    _check(direction in ('in', 'out'))
    audio, duration = _wav(track['data'], track.get('media_type', 'audio/wav'), track.get('sample_rate'))
    start = _time(row, track.get('start_ms', 0))
    segments = _recorded_segments(track.get('segments'), start, duration)
    end = _time(row, segments[-1]['end_ms'])
    _check('end_ms' not in track or _integer(track['end_ms']) == end, 'Неверная длительность')
    values = (aid, tid, direction, start, end, _hash(audio))
    old = db.execute('''SELECT attempt_id,track_id,direction,start_ms,end_ms,sha256 FROM evidence_audio
                          WHERE attempt_id=? AND (direction=? OR track_id=?)''', (aid, direction, tid)).fetchall()
    if old:
        _check(len(old) == 1 and tuple(old[0]) == values and _segments(db, aid, tid, start, end) == segments,
               'Другое содержимое дорожки')
        return
    for line in _entries(db, aid, 'utterances'):
        if line['track_id'] == tid:
            _check(line['direction'] == direction and start <= line['start_ms'] < line['end_ms'] <= end,
                   'Поздняя дорожка не соответствует транскрипту')
            _cue(segments, line['start_ms'])
            _cue(segments, line['end_ms'], end=True)
        elif line['direction'] == direction:
            raise ValueError('Перепутана дорожка транскрипта')
    db.execute('INSERT INTO evidence_audio VALUES(?,?,?,?,?,?,?)', (*values, audio))
    db.execute('INSERT INTO evidence_cues VALUES(?,?,?)', (aid, tid, _dumps(segments)))


def _tracks(db, aid):
    return [dict(row, media_type='audio/wav',
                 segments=_segments(db, aid, row['track_id'], row['start_ms'], row['end_ms'])) for row in db.execute(
        '''SELECT track_id,direction,start_ms,end_ms,sha256 FROM evidence_audio
           WHERE attempt_id=? ORDER BY direction''', (aid,))]


def _entries(db, aid, category):
    return [json.loads(row[0]) for row in db.execute(
        '''SELECT body FROM evidence_entries WHERE attempt_id=? AND category=?
           ORDER BY at_ms,entry_id''', (aid, category))]


def _entry(db, aid, category, key):
    row = db.execute('''SELECT body FROM evidence_entries
                        WHERE attempt_id=? AND category=? AND entry_id=?''', (aid, category, key)).fetchone()
    _check(row is not None, 'Неизвестный адрес материала')
    return json.loads(row[0])


def _put(db, aid, category, data, at):
    key = _id(data[_CATEGORIES[category]])
    body = _dumps(data)
    old = db.execute('''SELECT body FROM evidence_entries WHERE attempt_id=?
                        AND category=? AND entry_id=?''', (aid, category, key)).fetchone()
    if old:
        _check(old[0] == body, 'Конфликт повторного свидетельства')
    else:
        db.execute('INSERT INTO evidence_entries VALUES(?,?,?,?,?)', (aid, category, key, at, body))


def _utterance(db, row, data):
    allowed = {'utterance_id', 'track_id', 'turn_id', 'speaker', 'start_ms', 'end_ms', 'text',
               'revision', 'direction'}
    _check(allowed - {'revision', 'direction'} <= data.keys() <= allowed)
    _id(data['turn_id'])
    _text(data['text'], 16384)
    data['revision'] = _integer(data.get('revision', 1))
    start, end = _time(row, data['start_ms']), _time(row, data['end_ms'])
    track = db.execute('SELECT direction,start_ms,end_ms FROM evidence_audio WHERE attempt_id=? AND track_id=?',
                       (row['attempt_id'], _id(data['track_id']))).fetchone()
    if track:
        _check(track['start_ms'] <= start < end <= track['end_ms'], 'Реплика вне своей дорожки')
        segments = _segments(db, row['attempt_id'], data['track_id'], track['start_ms'], track['end_ms'])
        _cue(segments, start)
        _cue(segments, end, end=True)
        _check(data.setdefault('direction', track['direction']) == track['direction'])
    else:
        # A transcript can arrive first. Reserve the exact future track identity and bounds.
        _check(start < end and data.get('direction') in ('in', 'out'), 'Не указана дорожка')
        _check(not db.execute('SELECT 1 FROM evidence_audio WHERE attempt_id=? AND direction=?',
                              (row['attempt_id'], data['direction'])).fetchone())
        for line in _entries(db, row['attempt_id'], 'utterances'):
            _check((line['direction'] == data['direction']) == (line['track_id'] == data['track_id']))
    speakers = {'in': ('customer', 'caller', 'person', 'user', 'client', 'human'),
                'out': ('agent', 'bot', 'assistant', 'manager')}
    _check(data['speaker'] in speakers[data['direction']], 'Перепутаны направления')
    _put(db, row['attempt_id'], 'utterances', data, start)


def _tool(db, row, data):
    # Only the public receipt is persisted. Never store request, headers, URL or response bodies.
    fields = ('tool_call_id', 'tool_id', 'at_ms', 'status', 'end_ms', 'turn_id', 'external_id', 'http_status')
    safe = {k: data[k] for k in fields if k in data and data[k] is not None}
    _id(safe['tool_id'])
    _id(safe['status'])
    start = _time(row, safe['at_ms'])
    if 'http_status' in safe:
        _check(100 <= _integer(safe['http_status']) <= 599)
    if 'end_ms' in safe:
        _check(_integer(safe['end_ms']) >= start)
    for k in ('external_id', 'turn_id'):
        if k in safe:
            _id(safe[k])
    _put(db, row['attempt_id'], 'tools', safe, start)


def _event(db, row, data):
    allowed = {'event_id', 'kind', 'at_ms', 'turn_id', 'question_id', 'utterance_id', 'tool_call_id',
               'reason', 'status', 'response_id', 'revision', 'before', 'after', 'build_id', 'actor_id',
               'observed_ms'}
    _check(data.keys() <= allowed)
    _id(data['kind'])
    for k in data.keys() - {'at_ms', 'revision', 'observed_ms'}:
        _id(data[k])
    if 'revision' in data:
        _integer(data['revision'])
    if 'observed_ms' in data:
        _check(_integer(data['observed_ms']) >= _integer(data['at_ms']))
    for k, category in (('utterance_id', 'utterances'), ('tool_call_id', 'tools')):
        if k in data:
            _entry(db, row['attempt_id'], category, data[k])
    _put(db, row['attempt_id'], 'events', data, _time(row, data['at_ms']))


def _source(db, row, data):
    aid = row['attempt_id']
    base = {'source_id', 'kind', 'field', 'table_key', 'item_id', 'card_version'}
    for key in ('field', 'table_key', 'item_id'):
        if key in data:
            _id(data[key])
    _check(('table_key' in data) == ('item_id' in data))
    if 'card_version' in data:
        _integer(data['card_version'])
    if data['kind'] == 'quote':
        _check(data.keys() <= base | {'utterance_id', 'start_char', 'end_char', 'revision', 'quote'})
        utterance = _entry(db, aid, 'utterances', _id(data['utterance_id']))
        text = utterance['text']
        start = _integer(data.get('start_char', 0))
        end = _integer(data.get('end_char', len(text)))
        _check(start < end <= len(text) and data.get('quote', text[start:end]) == text[start:end])
        _check(_integer(data.get('revision', utterance['revision'])) == utterance['revision'])
        data.update(start_char=start, end_char=end, revision=utterance['revision'], quote=text[start:end])
        at = utterance['start_ms']
    else:
        _check(data['kind'] == 'tool' and data.keys() <= base | {'tool_call_id'})
        tool = _tool_reference(db, row, _id(data['tool_call_id']))
        at = tool['at_ms']
    _put(db, aid, 'sources', data, at)


def store_evidence(db, actor, attempt_id, *, tracks=(), utterances=(), events=(), tools=(), sources=()):
    """Atomically append new material or confirm an identical retry."""
    with _transaction(db, write=True):
        row = _attempt(db, actor, attempt_id)
        if tracks or utterances or tools or sources:
            _check(row['call_id'] is not None and row['started_at'], 'Нет подтверждённого разговора')
        try:
            for entries, apply in ((tracks, _track), (utterances, _utterance), (tools, _tool),
                                   (events, _event), (sources, _source)):
                _check(type(entries) in (list, tuple))
                for entry in entries:
                    _check(type(entry) is dict)
                    apply(db, row, entry.copy())
        except (KeyError, TypeError, sqlite3.IntegrityError) as exc:
            raise ValueError('Неверная структура материала') from exc
        _attach_refusal(db, row)
        return _summary(db, row)


def get_audio(db, actor, attempt_id, track_id):
    with _transaction(db):
        _attempt(db, actor, attempt_id)
        row = db.execute('SELECT audio,sha256 FROM evidence_audio WHERE attempt_id=? AND track_id=?',
                         (attempt_id, _id(track_id))).fetchone()
        if not row:
            raise PermissionError('Недоступная запись')
        _check(_hash(row[0]) == row[1], 'Нарушена целостность аудио')
        return row[0], 'audio/wav'


def resolve_source(db, actor, attempt_id, source_id):
    with _transaction(db):
        row = _attempt(db, actor, attempt_id)
        _id(source_id)
        materials = _materials(db, row)
        prefix = f'transcript:{attempt_id}:'
        if source_id.startswith(prefix):
            ids = source_id[len(prefix):].split('+')
            lines = {u['utterance_id']: u for u in materials['utterances']}
            if len(set(ids)) != len(ids) or not all(i in lines for i in ids):
                raise PermissionError('Недоступная ссылка на транскрипт')
            address = {k: row[k] for k in _IDS}
            if len(ids) > 1:
                return dict(address, kind='quotes', source_id=source_id,
                            utterances=[lines[i] for i in ids])
            line = lines[ids[0]]
            return dict(address, kind='quote', source_id=source_id, utterance=line,
                        utterance_id=ids[0], quote=line['text'], track_id=line['track_id'],
                        revision=line['revision'], start_char=0, end_char=len(line['text']),
                        audio_start_ms=line.get('audio_start_ms'), audio_end_ms=line.get('audio_end_ms'))
        link = next((s for s in materials['sources'] if s['source_id'] == source_id), None)
        if not link:
            raise PermissionError('Недоступное доказательство')
        result = {k: row[k] for k in _IDS}
        result.update(link)
        if link['kind'] == 'quote':
            result['utterance'] = next(u for u in materials['utterances'] if u['utterance_id'] == link['utterance_id'])
            result['track_id'] = result['utterance']['track_id']
            result['audio_start_ms'] = result['utterance'].get('audio_start_ms')
            result['audio_end_ms'] = result['utterance'].get('audio_end_ms')
        else:
            result['tool'] = _tool_reference(db, row, link['tool_call_id'])
        return result


def _summary(db, row):
    aid = row['attempt_id']
    out = {k: row[k] for k in (*_IDS, 'job_id', 'line_id', 'status', 'started_at', 'ringing_at',
                              'answered_at', 'ended_at', 'snapshot_id', 'plan_version', 'run_version')}
    if not row['call_id'] and (row['ended_at'] or row['status'] in ('busy', 'no_answer', 'failed', 'rejected')):
        state = 'no_answer'
    elif db.execute("""SELECT 1 FROM evidence_entries WHERE attempt_id=? AND category='events'
                        AND json_extract(body,'$.kind')='recording_incomplete' LIMIT 1""", (aid,)).fetchone():
        state = 'unavailable'
    elif db.execute('SELECT count(*) FROM evidence_audio WHERE attempt_id=?', (aid,)).fetchone()[0] == 2:
        state = 'ready'
    elif db.execute("""SELECT 1 FROM evidence_entries WHERE attempt_id=? AND category='events'
                        AND json_extract(body,'$.kind')='recording_unavailable' LIMIT 1""", (aid,)).fetchone():
        state = 'unavailable'
    else:
        state = 'pending'
    out['recording_state'] = state
    return out


def list_attempts(db, actor, contact_id=None, *, run_id=None, include_contact=False):
    """Past attempts are selected by actual campaign contact, never by a shared phone."""
    with _transaction(db):
        owner, campaign = _scope(actor)
        if contact_id is not None:
            _integer(contact_id, 1)
            if not db.execute('''SELECT 1 FROM campaign_contacts k JOIN recipients p USING(recipient_id)
                                 WHERE k.contact_id=? AND k.campaign_id=? AND p.owner_id=?''',
                              (contact_id, campaign, owner)).fetchone():
                raise PermissionError('Недоступный контакт')
        query = _ATTEMPTS + ''' AND (? IS NULL OR a.contact_id=?)
                                 ORDER BY julianday(a.started_at),a.rowid'''
        if include_contact:
            query = '''SELECT q.*, EXISTS(SELECT 1 FROM refusals f WHERE f.attempt_id=q.attempt_id)
                       AS has_refusal FROM (''' + query + ') q'
        rows = []
        for row in db.execute(query, (owner, campaign, contact_id, contact_id)):
            if not _visible(actor, row) or run_id is not None and row['run_id'] != run_id:
                continue
            summary = _summary(db, row)
            if include_contact:
                summary.update(enterprise=row['enterprise'], phone_e164=row['phone_e164'],
                               has_refusal=bool(row['has_refusal']))
            rows.append(summary)
        return rows


def _safe_code(value):
    if value is None:
        return None
    try:
        return _id(value)
    except ValueError:
        return None


def _recorded_tools(db, row):
    """Project durable operation receipts; never read operation inputs or endpoint configuration."""
    sql = '''SELECT c.tool_call_id,c.tool_id,c.sent_at,c.purpose,
                    e.kind,e.occurred_at,json_extract(e.receipt,'$.external_id') AS external_id,
                    json_extract(e.payload,'$.http_status') AS http_status
             FROM operation_intents i JOIN operation_calls c USING(idempotency_key)
             LEFT JOIN operation_events e ON e.idempotency_key=i.idempotency_key
                    AND e.sequence=(SELECT max(s.sequence) FROM operation_events s
                         WHERE s.idempotency_key=i.idempotency_key AND
                         json_extract(s.payload,'$.tool_call_id')=c.tool_call_id)
             WHERE i.attempt_id=? ORDER BY c.sent_at,c.tool_call_id'''
    for call in db.execute(sql, (row['attempt_id'],)):
        start = datetime.fromisoformat(call['sent_at'])
        relative = start - datetime.fromisoformat(row['started_at'])
        code = call['http_status']
        yield dict(tool_call_id=_id(call['tool_call_id']), tool_id=_safe_code(call['tool_id']),
                   at_ms=round(relative.total_seconds()*1000), sent_at=call['sent_at'],
                   occurred_at=call['occurred_at'], status=_safe_code(call['kind']) or 'pending',
                   purpose=_safe_code(call['purpose']), external_id=_safe_code(call['external_id']),
                   http_status=code if type(code) is int and 100 <= code <= 599 else None)


def _tool_reference(db, row, tid):
    if row['call_id'] and row['started_at']:
        for tool in _recorded_tools(db, row):
            if tool['tool_call_id'] == tid:
                return tool
    return _entry(db, row['attempt_id'], 'tools', tid)


def _materials(db, row):
    aid = row['attempt_id']
    result = {key: _entries(db, aid, key) for key in _CATEGORIES}
    segments = {t['track_id']: t['segments'] for t in _tracks(db, aid)}
    for line in result['utterances']:
        if line['track_id'] in segments:
            track = segments[line['track_id']]
            line['audio_start_ms'] = _cue(track, line['start_ms'])
            line['audio_end_ms'] = _cue(track, line['end_ms'], end=True)
    tools = {item['tool_call_id']: item for item in result['tools']}
    if row['call_id'] and row['started_at']:
        for tool in _recorded_tools(db, row):
            tools[tool['tool_call_id']] = tool
    result['tools'] = sorted(tools.values(), key=lambda item: (item['at_ms'], item['tool_call_id']))
    explicit = {s['source_id'] for s in result['sources']}
    # Native turn and tool identifiers are also usable links when unambiguous in this attempt.
    lines = {u['utterance_id']: u for u in result['utterances']}
    for uid, line in lines.items():
        if uid not in explicit and uid not in tools:
            result['sources'].append(dict(source_id=uid, kind='quote', utterance_id=uid,
                                          revision=line['revision'], quote=line['text'],
                                          start_char=0, end_char=len(line['text'])))
    for tid in tools:
        if tid not in explicit and tid not in lines:
            result['sources'].append(dict(source_id=tid, kind='tool', tool_call_id=tid))
    return result


def addressed_refusal(db, refusal, utterances=None):
    if utterances is None:
        utterances = _entries(db, refusal['attempt_id'], 'utterances')
    event = db.execute('''SELECT request FROM refusal_events WHERE refusal_id=?
                          AND kind='ban_applied' ORDER BY rowid DESC LIMIT 1''',
                       (refusal['refusal_id'],)).fetchone()
    if event:
        source = json.loads(event[0])
        if 'source_turn_id' in source:
            utterances = [u for u in utterances if u['turn_id'] == source['source_turn_id']
                          and u['revision'] == source.get('source_revision') and u['text'] == refusal['quote']]
    return _refusal_line(refusal, utterances)


def _refusal_line(refusal, utterances):
    inbound = [u for u in utterances if u['direction'] == 'in']
    # Preserve the recorded turn if available. A reused substring in a different
    # utterance must never override a complete, unambiguous original statement.
    exact = [u for u in inbound if refusal['quote'] == u['text']]
    if len(exact) == 1:
        return exact[0]
    quotes = [u for u in inbound if refusal['quote'] in u['text']]
    if len(quotes) == 1 and quotes[0]['text'].count(refusal['quote']) == 1:
        return quotes[0]
    return None


def _attach_refusal(db, row):
    """Only add a missing material reference. This does not reapply or alter a ban."""
    aid = row['attempt_id']
    refusal = db.execute('SELECT * FROM refusals WHERE attempt_id=?', (aid,)).fetchone()
    if not refusal:
        return
    line = addressed_refusal(db, refusal)
    if line is None:
        return
    complete = len(_tracks(db, aid)) == 2
    db.execute('''UPDATE refusals SET audio_ref=coalesce(audio_ref,?),
                  transcript_ref=coalesce(transcript_ref,?) WHERE attempt_id=?''',
               (line['track_id'] if complete else None, line['utterance_id'], aid))


def _read_result(db, aid):
    found = db.execute('SELECT body,digest FROM evidence_results WHERE attempt_id=?', (aid,)).fetchone()
    if found is None:
        return None
    return _verified_result(*found)


def _verified_result(body, digest):
    _check(_hash(body.encode()) == digest, 'Нарушена целостность результата')
    return json.loads(body)


def _refs(out):
    aid = out['attempt_id']
    delivered = any(event['kind'] in ('playback_done', 'playback_aborted', 'delivery_unknown',
                                       'interrupted', 'voice_error') for event in out['events'])
    return dict(recording_ref=f'recording:{aid}' if out['recording_state'] == 'ready' else None,
                transcript_ref=f'transcript:{aid}' if out['utterances'] else None,
                delivery_ref=f'delivery:{aid}' if delivered else None,
                tool_refs=[tool['tool_call_id'] for tool in out['tools']])


def material_refs(db, actor, attempt_id):
    """Read current evidence addresses, without opening a recording or changing a sealed packet."""
    with _transaction(db):
        row = _attempt(db, actor, attempt_id)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='evidence_entries'").fetchone():
            return dict(recording_ref=None, transcript_ref=None, delivery_ref=None, tool_refs=[])
        out = _summary(db, row)
        out.update(_materials(db, row))
        return _refs(out)


def get_evidence(db, actor, attempt_id):
    """Single snapshot for the call log. The recording itself has a separate access check."""
    with _transaction(db):
        row = _attempt(db, actor, attempt_id)
        out = _summary(db, row)
        out.update(_materials(db, row))
        out.update(_refs(out))
        out['tracks'] = _tracks(db, attempt_id)
        out['phone_e164'] = row['phone_e164']
        from .post_call_materials import current_result
        out['result'] = current_result(db, actor, attempt_id)
        out['admissions'] = [dict(event) for event in db.execute(
            '''SELECT event_id,plan_version,settings_version,occurred_at,conflict_id,conflict_at,scheduled_at,
                      checked_at,next_check_at,dial_not_before,limiter,decision,reason,spent_before,spent_after,
                      axes_before,axes_after FROM admission_decided
               WHERE run=? AND job_id=? ORDER BY occurred_at,event_id''', (row['run'], row['job_id']))]
        out['line_events'] = [dict(event) for event in db.execute(
            '''SELECT event_id,version,kind,outcome,occurred_at,received_at,applied_at,line_id
               FROM attempt_events WHERE run=? AND attempt_id=? ORDER BY occurred_at,event_id''',
            (row['run'], attempt_id))]
        refusal = db.execute('''SELECT refusal_id,reason,quote,occurred_at FROM refusals WHERE attempt_id=?''',
                             (attempt_id,)).fetchone()
        out['refusal'] = None
        if refusal:
            match = addressed_refusal(db, refusal, out['utterances'])
            out['refusal'] = dict(refusal, enterprise=row['enterprise'], phone_e164=row['phone_e164'],
                                  utterance_id=match['utterance_id'] if match else None,
                                  source_id=match['utterance_id'] if match else None,
                                  track_id=match['track_id'] if match else None,
                                  complete=bool(match and row['enterprise'] and out['recording_state'] == 'ready'))
        return out


def _permitted_json(value, depth=0):
    _check(depth <= 32, 'Слишком глубокий результат')
    if type(value) is dict:
        for name, child in value.items():
            _text(name)
            _check(name.lower() not in {'headers', 'request_body', 'response_body', 'auth', 'token',
                                        'credentials', 'authorization', 'password', 'access_token',
                                        'api_key', 'secret', 'raw_request', 'raw_response', 'cookie'},
                   'Служебное поле в итогах')
            _permitted_json(child, depth + 1)
    elif type(value) is list:
        for child in value:
            _permitted_json(child, depth + 1)
    elif type(value) is str:
        _check(not _SECRET.search(value) and '\0' not in value, 'Закрытые данные в итогах')
    else:
        _check(value is None or type(value) in (bool, int, float), 'Не значение JSON')


def _address(db, actor, row, reference, field, table, item):
    if reference is None:
        return
    if isinstance(reference, list):
        for part in reference:
            _address(db, actor, row, part, field, table, item)
        return
    if type(reference) is str:
        # Legacy local addresses can arrive before their recording. No implicit global lookup.
        _text(reference)
        return
    _check(type(reference) is dict)
    prior = _attempt(db, actor, reference.get('attempt_id', row['attempt_id']))
    _check(prior['contact_id'] == row['contact_id'], 'Ссылка на другой контакт')
    if prior['attempt_id'] != row['attempt_id']:
        _check(prior['ended_at'] and row['started_at'] and
               datetime.fromisoformat(prior['ended_at']) <= datetime.fromisoformat(row['started_at']),
               'Источник не из предыдущей попытки')
    for key in (*_IDS, 'owner_id'):
        if key in reference:
            _check(reference[key] == prior[key], 'Несовпадение принадлежности источника')
    if 'source_id' in reference:
        link = resolve_source(db, actor, prior['attempt_id'], reference['source_id'])
        for key, expected in (('field', field), ('item_id', item), ('table_key', table)):
            if key in link:
                _check(link[key] == expected, 'Ссылка на другое поле')


def _field_map(db, actor, row, record, table=None, item=None):
    fields = record.setdefault('fields', {})
    _check(type(fields) is dict)
    for name, cell in fields.items():
        _text(name)
        _check(type(cell) is dict and {'value', 'unit', 'status', 'source'} <= cell.keys(),
               'Нужны значение, единица, статус и источник')
        _text(cell['status'])
        _check(cell['unit'] is None or type(cell['unit']) is str)
        _address(db, actor, row, cell['source'], name, table, item)


def bind_result(db, actor, attempt_id, result):
    """Bind the finalizer's operator projection under the same commit, never replace an earlier decision."""
    with _transaction(db, write=True):
        row = _attempt(db, actor, attempt_id)
        _check(row['ended_at'] and type(result) is dict, 'Требуется завершённая попытка')
        _permitted_json(result)
        card = json.loads(_dumps(result))
        for key in (*_IDS, 'owner_id'):
            if key in card:
                _check(type(card[key]) is type(row[key]) and card[key] == row[key], 'Чужой результат')
        card.pop('owner_id', None)
        card.update({key: row[key] for key in _IDS})
        card.setdefault('technical_status', row['status'])
        card.setdefault('ended_at', row['ended_at'])
        _field_map(db, actor, row, card)
        tables = card.setdefault('tables', {})
        _check(type(tables) is dict)
        for key, items in tables.items():
            _text(key)
            _check(type(items) is list)
            used = set()
            for item in items:
                _check(type(item) is dict and 'item_id' in item)
                iid = _id(item['item_id'])
                _check(iid not in used, 'Повтор позиции')
                used.add(iid)
                _field_map(db, actor, row, item, key, iid)
        body = _dumps(card)
        digest = _hash(body.encode())
        old = db.execute('SELECT body,digest FROM evidence_results WHERE attempt_id=?', (attempt_id,)).fetchone()
        if old:
            _check(tuple(old) == (body, digest), 'Попытка уже имеет другой итог')
        else:
            db.execute('INSERT INTO evidence_results(attempt_id,body,digest) VALUES(?,?,?)',
                       (attempt_id, body, digest))
        _attach_refusal(db, row)
        return card
