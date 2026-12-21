"""Учебные сеансы без вызовов АТС. Только синтез сервера, только память процесса."""

import base64
from contextlib import contextmanager
import json
import re
import sqlite3
from threading import RLock

from . import evidence, publication
from .api_campaigns import Conflict, key, now, version
from .api_reports import audio_range
from .api_studio import StudioUnavailable, _identity

_SMALL = ('ноль один два три четыре пять шесть семь восемь девять десять одиннадцать '
          'двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать '
          'восемнадцать девятнадцать').split()
_NUMBERS = {word: n for n, word in enumerate(_SMALL)}
_NUMBERS.update(одна=1, одно=1, две=2, нуль=0)
_DECADES = {word: n * 10 for n, word in enumerate(
    'двадцать тридцать сорок пятьдесят шестьдесят семьдесят восемьдесят девяносто'.split(), 2)}


def _number(text, start, end):
    """Извлекаем число только из буквальной, отмеченной оператором записи ASR."""
    start, end = evidence._integer(start), evidence._integer(end)
    if not 0 <= start < end <= len(text):
        raise ValueError('start_char: выделите цитату в пределах распознанной реплики')
    before, quote, after = text[:start], text[start:end], text[end:]
    if (re.search(r'\w$|\d[.,]$|[-−+]\s*$', before) or re.match(r'\w|[.,]\d', after)
            or quote.strip() != quote or len(quote) > 40):
        raise ValueError('quote: выделите число целиком')
    left = re.search(r'(\w+)\s+$', before.casefold())
    right = re.match(r'\s+(\w+)', after.casefold())
    for neighbour in (left, right):
        if neighbour and (neighbour[1].isdigit() or neighbour[1] in _NUMBERS or neighbour[1] in _DECADES
                          or re.fullmatch('минус|плюс|сто|двести|триста|четыреста|[а-яё]+сот|тысяч[аи]?|'
                                          'миллион[а-я]*|миллиард[а-я]*|цел[аяых]+|десятых|сотых', neighbour[1])):
            raise ValueError('quote: число неполное или не поддерживается')
    if re.fullmatch(r'[0-9]{1,9}(?:[.,][0-9]{1,4})?', quote):
        return quote, float(quote.replace(',', '.')) if re.search('[.,]', quote) else int(quote)
    words = quote.casefold().split()
    if words and words[0] in _NUMBERS and len(words) == 1:
        return quote, _NUMBERS[words[0]]
    if words and words[0] in _DECADES:
        if len(words) == 1:
            return quote, _DECADES[words[0]]
        if len(words) == 2 and 0 < _NUMBERS.get(words[1], 0) < 10:
            return quote, _DECADES[words[0]] + _NUMBERS[words[1]]
    raise ValueError('quote: выделите цифры или русское числительное от нуля до девяноста девяти')


def _numeric(fields, prefix=''):
    for node in fields:
        path = prefix + node['key']
        if node['type'] == 'number':
            yield dict(field=path, label=node.get('label', path), unit=node.get('unit', ''))
        elif node['type'] == 'array<object>':
            yield from _numeric(node['fields'], path + '.')


def _line(turn, direction, start, segment, text, engine):
    wav, duration, meta = segment
    end = start + duration
    offsets = evidence._recorded_segments(None, start, duration)
    track = dict(track_id=key(), turn_id=turn, direction=direction, start_ms=start, end_ms=end,
                 media_type='audio/wav', sha256=evidence._hash(wav), voice_sha256=meta['X-Voice-SHA256'],
                 engine_start_ns=int(meta['X-Engine-Start-Ns']), engine_end_ns=int(meta['X-Engine-End-Ns']))
    utterance = dict(utterance_id=key(), turn_id=turn, direction=direction, track_id=track['track_id'],
                     speaker='operator' if direction == 'in' else 'agent', text=evidence._text(text, 512),
                     start_ms=start, end_ms=end, audio_start_ms=evidence._cue(offsets, start),
                     audio_end_ms=evidence._cue(offsets, end, end=True), model=engine)
    return track, utterance


class Training:
    """Независимая БД без таблиц контактов, вызовов и результатов. Живёт до остановки приложения."""

    def __init__(self, service, studio):
        self.service, self.studio = service, studio
        self.lock = RLock()
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.executescript('''
            PRAGMA foreign_keys=ON;
            CREATE TABLE sessions(
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, campaign TEXT NOT NULL, meta TEXT NOT NULL);
            CREATE TABLE turns(
                sid TEXT NOT NULL REFERENCES sessions, id TEXT NOT NULL, digest TEXT NOT NULL,
                body TEXT NOT NULL, PRIMARY KEY(sid,id));
            CREATE TABLE clips(
                sid TEXT NOT NULL, turn TEXT NOT NULL, id TEXT NOT NULL, wav BLOB NOT NULL,
                PRIMARY KEY(sid,id), FOREIGN KEY(sid,turn) REFERENCES turns(sid,id));
            CREATE TABLE quotes(
                sid TEXT NOT NULL, turn TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY(sid,id), FOREIGN KEY(sid,turn) REFERENCES turns(sid,id));
        ''')

    def close(self):
        with self.lock:
            self.db.close()

    @contextmanager
    def _scope(self, cid, sid=None):
        with self.lock, self.service.db() as core, self.db as db:
            self.service.campaign(cid, core)
            scope = evidence._scope(self.service.actor(cid), cid)
            if sid is None:
                yield db, core, scope
            else:
                row = db.execute('SELECT meta FROM sessions WHERE owner=? AND campaign=? AND id=?',
                                 (*scope, evidence._id(sid))).fetchone()
                if not row:
                    raise PermissionError
                yield db, core, json.loads(row[0])

    def _view(self, core, cid, expected):
        draft = self.service.campaign(cid, core)
        version(draft['published_version'], expected)
        if not expected:
            raise Conflict('config_version: сначала опубликуйте кампанию')
        view = publication.current_view(core, self.service.owner, cid)
        kb = publication.kb_pair(core, self.service.owner, view['manager_id'], cid)
        if publication.check_publication(core, self.service.owner, view, kb,
                                         self.service.live(core, draft, published=True)):
            raise Conflict('config_version: изменились права или справочники')
        if view['profile']['voice'] not in self.service.voices:
            raise ValueError('profile.voice: голос не установлен')
        return dict(manager_id=view['manager_id'], manager_version=view['manager_version'],
                    config_version=view['config_version'], kb_versions=kb,
                    numeric_fields=list(_numeric(view['blocks']['schema']['fields'])))

    def _check(self, core, meta):
        state = self._view(core, meta['campaign_id'], meta['config_version'])
        if any(meta[k] != value for k, value in state.items()):
            raise Conflict('config_version: начните новую тренировку с актуальной публикацией')

    def start(self, cid, config_version, consent):
        if consent is not True:
            raise ValueError('consent: подтвердите сохранение исключительно учебных реплик')
        with self._scope(cid) as (db, core, scope):
            if db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0] >= 100:
                raise Conflict('training: достигнут лимит временных сеансов')
            meta = dict(self._view(core, cid, config_version), session_id=key(), campaign_id=cid,
                        kind='training', started_at=now().isoformat(), synthetic=True, consent=True,
                        dial=False, operations=[], timeline='training_playback')
            db.execute('INSERT INTO sessions VALUES (?,?,?,?)', (meta['session_id'], *scope, evidence._dumps(meta)))
            return self._detail(db, meta)

    def sessions(self, cid):
        with self._scope(cid) as (db, _, scope):
            rows = db.execute('''SELECT meta,(SELECT COUNT(*) FROM turns WHERE sid=sessions.id)
                                 FROM sessions WHERE owner=? AND campaign=? ORDER BY rowid DESC''', scope)
            return dict(rows=[dict(json.loads(meta), turn_count=count) for meta, count in rows])

    @staticmethod
    def _detail(db, meta):
        sid = meta['session_id']
        turns = [json.loads(v) for v, in db.execute('SELECT body FROM turns WHERE sid=? ORDER BY rowid', (sid,))]
        sources = [json.loads(v) for v, in db.execute('SELECT body FROM quotes WHERE sid=? ORDER BY rowid', (sid,))]
        inactive = {s['replaces'] for s in sources}
        for source in sources:
            source['active'] = source['source_id'] not in inactive
        return dict(meta, turn_count=len(turns), sources=sources, fields=[s for s in sources if s['active']],
                    tracks=[track for t in turns for track in t['tracks']],
                    utterances=[u for t in turns for u in t['utterances']])

    def detail(self, cid, sid):
        with self._scope(cid, sid) as (db, _, meta):
            return self._detail(db, meta)

    def _speak(self, meta, text):
        mid = meta['manager_id']
        audio, info = self.studio.voice_result(
            self.service, mid, version=self.service.manager(mid)['version'], text=text,
            campaign_id=meta['campaign_id'], config_version=meta['config_version'], manager_version=meta['manager_version'])
        return (*evidence._wav(audio, 'audio/wav', None), info)

    @staticmethod
    def _previous(db, sid, rid, digest):
        row = db.execute('SELECT digest FROM turns WHERE sid=? AND id=?', (sid, rid)).fetchone()
        if row and row[0] != digest:
            raise Conflict('request_id: этот идентификатор уже использован для другой реплики')
        return bool(row)

    def turn(self, cid, sid, text, request_id):
        rid = _identity(request_id)
        digest = evidence._hash(evidence._text(text, 180).encode())
        with self._scope(cid, sid) as (db, core, meta):
            doc = self._detail(db, meta)
            if self._previous(db, sid, rid, digest):
                return doc
            self._check(core, meta)
            if doc['turn_count'] >= 16:
                raise Conflict('training: в учебном сеансе не более 16 пар реплик')
        # Не держим транзакции во время синтеза и распознавания. Модель получает
        # услышанный текст. Оригинал ввода не заменяет и не дополняет расшифровку.
        lines = doc['utterances']
        history = [dict(user=u['text'], assistant=a['text']) for u, a in zip(lines[::2], lines[1::2])]
        first = self._speak(meta, text)
        heard = self.studio.transcribe(self.service, cid, base64.b64encode(first[0]).decode('ascii'))
        if any(heard['context'][k] != meta[k] for k in ('campaign_id', 'manager_id', 'config_version', 'manager_version')):
            raise Conflict('config_version: контекст распознавания изменился')
        last = lines[-1].get('collection') if lines else None
        link = dict(collection_id=last['session_id'], collection_version=last['version']) if last else {}
        answer = self.studio.dialogue(self.service, cid, heard['raw_text'], meta['config_version'],
                                      history[-3:], rid, **link)
        if answer['dial'] is not False or answer['operations'] or answer['manager_version'] != meta['manager_version']:
            raise StudioUnavailable
        second = self._speak(meta, answer['text'])
        start = lines[-1]['end_ms'] if lines else 0
        t1, u1 = _line(rid, 'in', start, first, heard['raw_text'], heard['model'])
        t2, u2 = _line(rid, 'out', t1['end_ms'], second, answer['text'], answer['model'])
        u1.update(engine_start_ns=heard['engine_start_ns'], engine_end_ns=heard['engine_end_ns'])
        if 'collection' in answer:
            u2['collection'] = {k: answer['collection'][k] for k in ('session_id', 'version')}
        u2.update(elapsed_ms=answer['elapsed_ms'], warnings=answer['warnings'], decision=answer['kind'])
        with self._scope(cid, sid) as (db, core, current):
            if self._previous(db, sid, rid, digest):
                return self._detail(db, current)
            self._check(core, current)
            if db.execute('SELECT COUNT(*) FROM turns WHERE sid=?', (sid,)).fetchone()[0] != doc['turn_count']:
                raise Conflict('request_id: диалог изменился, обновите тренировку')
            total = db.execute('SELECT COALESCE(SUM(length(wav)),0) FROM clips').fetchone()[0]
            if total + len(first[0]) + len(second[0]) > 64 * 1024 * 1024:
                raise Conflict('training: достигнут предел памяти аудиозаписей')
            body = evidence._dumps(dict(tracks=[t1, t2], utterances=[u1, u2]))
            db.execute('INSERT INTO turns VALUES (?,?,?,?)', (sid, rid, digest, body))
            for track, clip in ((t1, first), (t2, second)):
                db.execute('INSERT INTO clips VALUES (?,?,?,?)', (sid, rid, track['track_id'], clip[0]))
            return self._detail(db, current)

    def cite(self, cid, sid, utterance_id, field, item_id, start_char, end_char, replaces=None):
        item_id = evidence._id(item_id)
        with self._scope(cid, sid) as (db, _, meta):
            doc = self._detail(db, meta)
            if field not in {f['field'] for f in doc['numeric_fields']}:
                raise ValueError('field: выберите числовое поле опубликованной формы')
            utterance = next((u for u in doc['utterances'] if u['utterance_id'] == utterance_id), None)
            if not utterance:
                raise PermissionError
            if utterance['direction'] != 'in':
                raise ValueError('utterance_id: нужна распознанная реплика оператора')
            quote, value = _number(utterance['text'], start_char, end_char)
            active = next((s for s in doc['fields'] if s['field'] == field and s['item_id'] == item_id), None)
            if replaces != (active['source_id'] if active else None):
                raise Conflict('replaces: подтвердите замену действующего источника этой позиции')
            if active and (active['start_ms'] >= utterance['start_ms'] or active['value'] == value):
                raise Conflict('replaces: поправка требует нового значения в более поздней реплике')
            if any(s['utterance_id'] == utterance_id and start_char < s['end_char'] and s['start_char'] < end_char
                   for s in doc['sources']):
                raise Conflict('quote: это число уже адресовано другой позиции или полю')
            if len(doc['sources']) >= 128:
                raise Conflict('sources: достигнут предел числа цитат в сеансе')
            source = dict(source_id=key(), session_id=sid, kind='quote', utterance_id=utterance_id,
                          track_id=utterance['track_id'], turn_id=utterance['turn_id'], field=field,
                          item_id=item_id, start_char=start_char, end_char=end_char,
                          start_ms=utterance['start_ms'], end_ms=utterance['end_ms'],
                          audio_start_ms=utterance['audio_start_ms'], audio_end_ms=utterance['audio_end_ms'],
                          revision=active['revision'] + 1 if active else 1, precision='utterance',
                          quote=quote, value=value, replaces=replaces, confirmed_at=now().isoformat())
            db.execute('INSERT INTO quotes VALUES (?,?,?,?)',
                       (sid, source['turn_id'], source['source_id'], evidence._dumps(source)))
            return self._detail(db, meta)

    def source(self, cid, sid, source_id):
        doc = self.detail(cid, sid)
        source = next((s for s in doc['sources'] if s['source_id'] == source_id), None)
        if not source:
            raise PermissionError
        line = next(u for u in doc['utterances'] if u['utterance_id'] == source['utterance_id'])
        if line['text'][source['start_char']:source['end_char']] != source['quote'] or line['track_id'] != source['track_id']:
            raise Conflict('source_id: нарушена привязка цитаты')
        return dict(source, utterance=line)

    def audio(self, cid, sid, track_id, requested):
        with self._scope(cid, sid) as (db, _, meta):
            track = next((t for t in self._detail(db, meta)['tracks'] if t['track_id'] == track_id), None)
            if not track:
                raise PermissionError
            clip = db.execute('SELECT wav FROM clips WHERE sid=? AND id=? AND turn=?',
                              (sid, track_id, track['turn_id'])).fetchone()
            if not clip or evidence._hash(clip[0]) != track['sha256']:
                raise Conflict('track_id: нарушена целостность учебной записи')
            return audio_range(clip[0], requested)
