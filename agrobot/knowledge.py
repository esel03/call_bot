"""Поиск по неизменяемым публикациям БЗ, без генерации ответа."""

import csv
import io
import json
import re

from .storage import connect


def _text(value):
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise ValueError('Ожидается непустой текст без NUL')
    value.encode('utf-8')
    return value


def _version(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError('Некорректная версия БЗ')
    return value


# strict=True допускает кавычки внутри некавыченного поля.
_CSV_FIELD = r'(?:[^",\r\n]*|"(?:[^"]|"")*")'
_CSV_RECORD = re.compile(rf'{_CSV_FIELD}(?:,{_CSV_FIELD})*')


def _csv_record(lines, start, end):
    record = ''.join(lines[start:end]).rstrip('\r\n')
    if not _CSV_RECORD.fullmatch(record):
        raise ValueError(f'Некорректные кавычки CSV в строке {start + 1}')
    return record


def _csv_rows(content):
    lines = io.StringIO(content, newline='').readlines()
    reader = csv.reader(lines, strict=True)
    try:
        header = [field.strip() for field in next(reader, [])]
        _csv_record(lines, 0, reader.line_num)
        if not header or not all(header) or len(set(header)) != len(header):
            raise ValueError('Некорректный заголовок CSV')
        rows = []
        start = reader.line_num
        for row in reader:
            if len(row) != len(header) or not any(field.strip() for field in row):
                raise ValueError(f'Некорректная строка CSV: {start + 1}')
            rows.append((f'row:{start + 1}', _csv_record(lines, start, reader.line_num)))
            start = reader.line_num
        return header, rows
    except csv.Error as exc:
        raise ValueError(f'Ошибка CSV на строке {reader.line_num}') from exc


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('Повтор ключа JSON')
    return obj


def _invalid_number(token):
    raise ValueError(f'Недопустимое число JSON: {token}')


def _json_values(value, path='$'):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _json_values(child, f'{path}[{json.dumps(key, ensure_ascii=False)}]')
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _json_values(child, f'{path}[{index}]')
    elif value is not None and not isinstance(value, str):
        yield path, json.dumps(value)
    elif value and value.strip():
        yield path, value


def _fragments(fmt, content):
    if fmt == 'json':
        try:
            data = json.loads(content, object_pairs_hook=_unique_object,
                              parse_constant=_invalid_number, parse_float=str, parse_int=str)
            yield from _json_values(data)
        except RecursionError as exc:
            raise ValueError('Слишком глубокая вложенность JSON') from exc
    elif fmt == 'markdown':
        for index, block in enumerate(re.split(r'(?:\r?\n[ \t]*){2,}', content.strip()), 1):
            yield f'block:{index}', block
    else:
        raise ValueError('Неизвестный формат БЗ')


def _index(documents):
    if not isinstance(documents, list):
        raise ValueError('Ожидается список документов')
    seen = set()
    rows = []
    headers = {}
    for doc in documents:
        if not isinstance(doc, dict) or type(doc.get('commercial')) is not bool:
            raise ValueError('Некорректный документ БЗ или признак commercial')
        key = _text(doc.get('id'))
        if key in seen:
            raise ValueError('Повтор идентификатора документа')
        seen.add(key)
        fmt, content = doc.get('format'), _text(doc.get('content'))
        if fmt == 'csv':
            headers[key], fragments = _csv_rows(content)
        else:
            fragments = _fragments(fmt, content)
        before = len(rows)
        for ordinal, (locator, fragment) in enumerate(fragments):
            rows.append((doc['commercial'], key, ordinal, _text(locator),
                         _text(fragment), fragment.casefold()))
        if len(rows) == before:
            raise ValueError(f'Нет данных в документе {key}')
    return rows, headers


def fragment(row, commercial):
    hit = dict(row, commercial=commercial)
    columns = hit.pop('columns_json')
    if commercial and columns:
        header = json.loads(columns)
        if len(header) > 1:
            values, = csv.reader(io.StringIO(hit['fragment'], newline=''), strict=True)
            hit['csv_fields'] = dict(zip(header, values, strict=True))
    return hit


class KnowledgeStore:
    def __init__(self, path):
        self._db = connect(path)

    def close(self):
        self._db.close()

    def publish(self, scope, owner_id, expected_version, documents):
        if scope not in ('manager', 'campaign'):
            raise ValueError('Неизвестная область БЗ')
        owner = (scope, _text(owner_id))
        version = _version(expected_version) + 1
        rows, headers = _index(documents)
        with self._db as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('''SELECT COALESCE(MAX(version), 0) FROM knowledge_versions
                                    WHERE scope=? AND owner_id=?''', owner).fetchone()[0]
            if current != expected_version:
                raise ValueError('Конфликт версий БЗ')
            db.execute('INSERT INTO knowledge_versions VALUES (?, ?, ?)', (*owner, version))
            db.executemany('INSERT INTO knowledge_csv_headers VALUES (?, ?, ?, ?, ?)',
                           ((*owner, version, key, json.dumps(header)) for key, header in headers.items()))
            db.executemany('''INSERT INTO knowledge_fragments
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                           ((*owner, version, *row) for row in rows))
        return version

    def search(self, query, *, manager_id, manager_version, campaign_id, campaign_version,
               commercial=False, source_id=None):
        """Версии и назначенный источник задаёт доверенный контекст кампании."""
        if type(commercial) is not bool or not isinstance(query, str):
            raise ValueError('Некорректные параметры поиска')
        if not query.strip() or (commercial and source_id is None):
            return []
        if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
            return []
        params = dict(manager=_text(manager_id), mv=_version(manager_version),
                      campaign=_text(campaign_id), cv=_version(campaign_version),
                      commercial=commercial, source=source_id, query=_text(query).strip().casefold())
        # Кеш нормализованного текста хранится в самом индексе версии, не в ответах.
        rows = self._db.execute('''
            WITH requested(scope, owner_id, version) AS (
                VALUES ('manager', :manager, :mv), ('campaign', :campaign, :cv)
            )
            SELECT f.scope, f.owner_id, f.version, document_id, locator, fragment, columns_json
            FROM requested JOIN knowledge_fragments f USING(scope, owner_id, version)
            LEFT JOIN knowledge_csv_headers USING(scope, owner_id, version, document_id)
            WHERE commercial=:commercial AND (:commercial=0 OR f.scope='campaign')
              AND (:source IS NULL OR document_id=:source)
              AND instr(search_text, :query) > 0
            ORDER BY f.scope, document_id, ordinal
        ''', params)
        # Preserve the purpose enforced by the query for downstream authorization.
        return [fragment(row, commercial) for row in rows]
