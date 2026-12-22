"""Прикладные операции редактора. Владелец задаётся при создании приложения."""

import hashlib
import json
import re
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from . import dual_profile, api_assignment, drafts, funnel, knowledge, publication, schema, delivery
from .storage import begin_write, connect


class Conflict(ValueError):
    """Данные на экране устарели."""


class PublicationConflict(Conflict):
    """Открытая часть фактического отказа в применении команды."""

    def __init__(self, status):
        if status not in ('config_rejected', 'preview_required'):
            raise Conflict('token: выполните предпросмотр заново')
        super().__init__('token: выполните предпросмотр заново')
        self.status = status


def now():
    return datetime.now(timezone.utc)


def key():
    return uuid4().hex


def title(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        raise ValueError('name: укажите название до 160 символов')
    return value.strip()


def version(actual, requested):
    if type(requested) is not int or requested != actual:
        raise Conflict('version: данные изменились. Обновите страницу')


def blank_blocks():
    """Пустая схема. Ни один подключённый сервис не выбирается автоматически."""
    return dict(
        dialogue=dict(role='Менеджер', goal='Собрать сведения по карточке',
                      script='Представьтесь и задавайте вопросы по одному.',
                      knowledge_base='', branches={}, objections={}, collect=True),
        schema=dict(fields=[]),
        funnel=dict(stages=['Новая'], rules=[], triggers=[]),
        actions=dict(tools=[]),
        delivery=dict(did=None, line_id=None, timezone='Europe/Moscow', days=[1, 2, 3, 4, 5],
                      window_start='10:00', window_end='18:00', evening_start='17:00',
                      busy_minutes=30, no_answer_minutes=60, attempt_limit=2, weight=1, limit=1))


def rental_blocks():
    def field(name, label, kind, required=False, **extra):
        return dict(key=name, label=label, type=kind, ask_in_call=True,
                    required_for_completion=required, **extra)

    days = dict(field='items.days', op='any_null')
    empty = dict(field='items', op='empty_array')
    ready = dict(field='available', op='eq', value=True)
    return dict(
        dialogue=dict(role='Консультант пункта проката', goal='Уточнить состав заказа и срок аренды',
                      script='Представьтесь. Уточните модель, число дней, дату выдачи и необходимость доставки.',
                      knowledge_base='Условия выдачи и возврата',
                      branches={'Не выбрана модель': 'Спросите, для какой работы нужна техника.'},
                      objections={'Нет точной даты': 'Уточните удобный срок обратной связи.'}),
        schema=dict(fields=[
            field('delivery_needed', 'Нужна доставка', 'boolean', True),
            dict(key='available', label='Наличие подтверждено', type='boolean'),
            field('items', 'Техника', 'array<object>', True, fields=[
                field('model', 'Модель', 'string', True),
                field('days', 'Срок', 'number', True, unit='сутки'),
                field('pickup', 'Дата выдачи', 'datetime', True)])]),
        funnel=dict(stages=['Новая заявка', 'Уточнить срок', 'Готово к выдаче'],
                    positions_field='items',
                    rules=[dict(rule_id='no_items', when=empty, stage='Новая заявка'),
                           dict(rule_id='missing_days', when=days, stage='Уточнить срок'),
                           dict(rule_id='available', when=ready, stage='Готово к выдаче')],
                    triggers=[dict(rule_id='ask_items', when=empty, next_action='manager_review'),
                              dict(rule_id='ask_days', when=days, next_action='manager_review'),
                              dict(rule_id='issue', when=ready, next_action='complete')]),
        actions=dict(tools=[]),
        delivery=dict(did=None, line_id=None, timezone='Europe/Moscow', days=[1, 2, 3, 4, 5, 6],
                      window_start='10:00', window_end='20:00', evening_start='18:00',
                      busy_minutes=20, no_answer_minutes=45, attempt_limit=3, weight=1, limit=1))


def dependencies(blocks):
    links = {}
    for group in ('rules', 'triggers'):
        for index, rule in enumerate(blocks['funnel'].get(group, [])):
            links.setdefault(rule['when']['field'], []).append(f'funnel.{group}.{index}.when.field')
    if 'positions_field' in blocks['funnel']:
        links.setdefault(blocks['funnel']['positions_field'], []).append('funnel.positions_field')
    for index, tool in enumerate(blocks['actions']['tools']):
        for name in tool.get('inputs', []):
            mapping = tool.get('lookup', {})
            if name in mapping.get('columns', []):
                name = mapping['table'] + '.' + name
            links.setdefault(name.replace('/', '.'), []).append(f'actions.tools.{index}.inputs')
        if 'verification' in tool:
            name = tool['verification']['key_input'].replace('/', '.')
            links.setdefault(name, []).append(f'actions.tools.{index}.verification.key_input')
    return links


def sample(fields):
    result = {}
    for field in fields:
        value = None
        if field['type'] == 'array<object>':
            value = [dict(sample(field['fields']), item_id='row-1')]
        result[field['key']] = value
    return result


def _index(db, scope, resource, docs, expected):
    if not isinstance(docs, list) or not all(isinstance(d, dict) for d in docs):
        raise ValueError('documents: нужен список документов')
    current = db.execute('''SELECT coalesce(max(version),0) FROM knowledge_versions
                           WHERE scope=? AND owner_id=?''', (scope, resource)).fetchone()[0]
    version(current, expected)
    params = (scope, resource, current + 1)
    normalized = [dict(d, format='markdown') if d.get('format') in ('md', 'txt') else d for d in docs]
    fragments, headers = knowledge._index(normalized)
    db.execute('INSERT INTO knowledge_versions VALUES (?,?,?)', params)
    db.executemany('INSERT INTO knowledge_csv_headers VALUES (?,?,?,?,?)',
                   ((*params, name, json.dumps(header)) for name, header in headers.items()))
    db.executemany('INSERT INTO knowledge_fragments VALUES (?,?,?,?,?,?,?,?,?)',
                   ((*params, *fragment) for fragment in fragments))
    db.execute('INSERT INTO web_documents VALUES (?,?,?,?)', (*params, drafts._encode(docs)))
    return current + 1


def _manager_docs(profile):
    content = profile['knowledge_base']
    if not content.strip():
        return []
    return [dict(id='manager-profile', format='markdown', commercial=False, content=content)]


class Editor:
    def __init__(self, path, owner_id='local', *, dids=None, lines=None, skills=None):
        self.path = path
        self.voices = ()
        self.owner = title(owner_id)
        self.dids = list(('+12025550101', '+12025550102') if dids is None else dids)
        self.lines = list(('local-1', 'local-2') if lines is None else lines)
        self.skills = list(('prices', 'availability', 'catalogue') if skills is None else skills)
        with self.db() as db:
            api_assignment.install(db)
            dual_profile.install_schema(db)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS web_campaigns(
                    owner_id TEXT, campaign_id TEXT, name TEXT NOT NULL, template TEXT NOT NULL,
                    PRIMARY KEY(owner_id,campaign_id));
                CREATE TABLE IF NOT EXISTS web_documents(
                    scope TEXT, resource_id TEXT, version INTEGER, documents TEXT NOT NULL,
                    PRIMARY KEY(scope,resource_id,version));
                CREATE TABLE IF NOT EXISTS web_previews(
                    token TEXT PRIMARY KEY, owner_id TEXT, manager_id TEXT, campaign_id TEXT,
                    draft_version INTEGER, profile_version INTEGER, knowledge_version INTEGER);
                CREATE TABLE IF NOT EXISTS web_campaign_history(
                    owner_id TEXT, campaign_id TEXT, version INTEGER, manager_id TEXT,
                    blocks TEXT NOT NULL, knowledge_version INTEGER,
                    PRIMARY KEY(owner_id,campaign_id,version));
                CREATE TABLE IF NOT EXISTS web_starts(
                    owner_id TEXT, command_id TEXT, request TEXT, receipt TEXT,
                    PRIMARY KEY(owner_id,command_id));
            ''')

    @contextmanager
    def db(self, write=False):
        with closing(connect(self.path)) as db, db:
            if write:
                begin_write(db)
            else:
                db.execute('BEGIN')
            yield db

    def actor(self, cid):
        return dict(owner_id=self.owner, campaign_id=cid)

    def manager(self, mid, db=None):
        if db is None:
            with self.db() as conn:
                return self.manager(mid, conn)
        row = db.execute('''SELECT version,profile FROM manager_drafts
                            WHERE owner_id=? AND manager_id=?''', (self.owner, mid)).fetchone()
        if not row:
            raise PermissionError
        profile = json.loads(row['profile'])
        return dict(id=mid, name=profile['identity']['name'], profile=profile, version=row['version'])

    def tree(self):
        with self.db() as db:
            managers = {row[0]: dict(self.manager(row[0], db), campaigns=[]) for row in db.execute(
                'SELECT manager_id FROM manager_drafts WHERE owner_id=? ORDER BY rowid', (self.owner,))}
            for row in db.execute('''SELECT c.campaign_id id,c.manager_id,c.version,w.name,w.template,
                      coalesce(p.version,0) published_version FROM campaign_drafts c
                      JOIN web_campaigns w USING(owner_id,campaign_id)
                      LEFT JOIN published_campaigns p USING(owner_id,campaign_id)
                      WHERE c.owner_id=? ORDER BY c.rowid''', (self.owner,)):
                managers[row['manager_id']]['campaigns'].append(dict(row))
            for mid, manager in managers.items():
                resource = db.execute("""SELECT capacity,
                    (SELECT count(*) FROM resource_places p JOIN reservations s
                     USING(run,reservation_id,admission_version)
                     WHERE p.resource_key=l.resource_key AND s.released_at IS NULL) AS used
                    FROM resource_limits l WHERE l.resource_key=?""",
                    (json.dumps(['manager', self.owner, mid]),)).fetchone()
                paused = db.execute("""SELECT 1 FROM scope_pauses WHERE owner_id=?
                                     AND level='manager' AND target=?""", (self.owner, mid)).fetchone()
                decisions = {r[0] for r in db.execute("""SELECT s.decision FROM attempt_runs r
                       JOIN attempt_jobs j ON j.run=r.id AND j.state='waiting'
                       LEFT JOIN scheduler_state s ON s.run=j.run AND s.job_id=j.job_id
                       WHERE r.owner_id=? AND json_extract(r.settings,'$.manager_id')=?""", (self.owner, mid))}
                decision = 'idle'
                if decisions:
                    decision = 'ready' if 'ready' in decisions else 'wait' if 'wait' in decisions else 'hold'
                manager['usage'] = dict(used=resource['used'] if resource else 0,
                                         limit=resource['capacity'] if resource else manager['profile']['limit'],
                                         decision='paused' if paused else decision)
        return dict(managers=list(managers.values()), dids=self.dids, lines=self.lines, skills=self.skills)

    def _profile(self, profile):
        drafts._validate_profile(profile)
        if self.voices and profile['voice'] not in self.voices:
            raise ValueError('profile.voice: голос не установлен')
        if not set(profile['dids']) <= set(self.dids) or profile.get('default_did') not in profile['dids']:
            raise ValueError('profile.default_did: выберите доступный номер')
        if not set(profile['skills']) <= set(self.skills):
            raise ValueError('profile.skills: навык недоступен')
        for field in ('style', 'pace', 'instructions'):
            if field in profile and not isinstance(profile[field], str):
                raise ValueError('profile.' + field)
        return drafts._encode(profile)

    def _creation(self, db, command_id, kind, data, create):
        # Older programmatic callers request one new resource per invocation.
        # The browser retains one command ID for the lifetime of a creation form.
        if command_id is None:
            return create()
        if not isinstance(command_id, str) or not re.fullmatch(
                r'[0-9a-f]{32}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', command_id, re.I):
            raise ValueError('command_id: требуется UUID')
        request = json.dumps(data, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()
        signature = json.dumps(dict(create=kind, sha256=hashlib.sha256(request).hexdigest()))
        prior = db.execute('SELECT request,receipt FROM web_starts WHERE owner_id=? AND command_id=?',
                           (self.owner, command_id)).fetchone()
        if prior:
            if prior['request'] != signature:
                raise Conflict('command_id: этой командой уже создан другой объект')
            receipt = json.loads(prior['receipt'])
            (self.manager if kind == 'manager' else self.campaign)(receipt['id'], db)
            return receipt
        receipt = create()
        db.execute('INSERT INTO web_starts VALUES (?,?,?,?)',
                   (self.owner, command_id, signature, json.dumps(receipt, allow_nan=False)))
        return receipt

    def create_manager(self, name, template, profile=None, *, command_id=None):
        with self.db(True) as db:
            return self._creation(db, command_id, 'manager', [name, template, profile],
                                  lambda: self._new_manager(db, name, template, profile))

    def _new_manager(self, db, name, template, profile):
        name = title(name)
        if template not in ('agro', 'rental', 'blank') or not self.dids:
            raise ValueError('template: недоступный шаблон или номер')
        mid = key()
        if profile is None:
            rental = template == 'rental'
            role = 'Консультант по прокату' if rental else 'Менеджер по закупкам'
            skill = 'availability' if rental else 'prices'
            organization = 'Прокат' if rental else 'Агро'
            if template == 'blank':
                role, organization, skill = 'Менеджер', 'Организация', None
            profile = dict(identity=dict(name=name, organization=organization, position=role),
                           role=role, voice=(self.voices[-1 if rental else 0] if self.voices else
                                             ('Нейтральный' if rental else 'Деловой')), language='ru',
                           timezone='Europe/Moscow', knowledge_base='', style='Вежливый',
                           pace='Средний', instructions='', dids=self.dids,
                           default_did=self.dids[-1 if rental else 0], limit=2,
                           skills=[skill] if skill in self.skills else [])
        else:
            drafts._validate_profile(profile)
            profile = dict(profile, identity=dict(profile['identity'], name=name))
        db.execute('INSERT INTO manager_drafts(owner_id,manager_id,profile) VALUES (?,?,?)',
                   (self.owner, mid, self._profile(profile)))
        _index(db, 'manager', mid, _manager_docs(profile), 0)
        return self.manager(mid, db)

    def _invalidate(self, db, mid, cid=None):
        db.execute('''DELETE FROM publication_previews WHERE owner_id=? AND token IN
                      (SELECT token FROM web_previews WHERE owner_id=?
                       AND ((? IS NULL AND manager_id=?) OR campaign_id=?))''',
                       (self.owner, self.owner, cid, mid, cid))

    def edit_manager(self, mid, version_number, profile, *, _assistant=None):
        with self.db(True) as db:
            previous = self.manager(mid, db)
            version(previous['version'], version_number)
            if _assistant is not None:
                _assistant(db, previous)
            data = self._profile(profile)
            dual_profile.record_change(db, self.owner, previous, profile)
            db.execute('''UPDATE manager_drafts SET version=version+1,profile=?
                          WHERE owner_id=? AND manager_id=?''', (data, self.owner, mid))
            if previous['profile']['knowledge_base'] != profile['knowledge_base']:
                _index(db, 'manager', mid, _manager_docs(profile), self._kb_version(db, 'manager', mid))
            self._invalidate(db, mid)
            return self.manager(mid, db)

    def _validate(self, cid, manager, blocks):
        publication._validated_view(cid, dict(manager_id=manager['id'], version=1, blocks=blocks), manager)
        if blocks['delivery'].get('line_id') not in self.lines:
            raise ValueError('delivery.line_id: выберите доступную линию')
        delivery.validate_delivery(blocks['delivery'], manager['profile'], self.dids)
        return drafts._encode(blocks)

    def create_campaign(self, mid, name, template, *, command_id=None):
        with self.db(True) as db:
            manager = self.manager(mid, db)
            return self._creation(db, command_id, 'campaign', [mid, name, template],
                                  lambda: self._new_campaign(db, manager, name, template))

    def _new_campaign(self, db, manager, name, template):
        if template == 'agro':
            from .agro_template import build_agro_blocks
            blocks = build_agro_blocks()
        elif template == 'rental':
            blocks = rental_blocks()
        elif template == 'blank':
            blocks = blank_blocks()
        else:
            raise ValueError('template: неизвестный шаблон')
        if not self.lines:
            raise ValueError('delivery.line_id: нет доступных линий')
        cid = key()
        profile = manager['profile']
        d = blocks['delivery']
        d.update(did=profile['default_did'], line_id=self.lines[-1 if template == 'rental' else 0],
                 limit=min(d['limit'], profile['limit']), timezone=profile['timezone'])
        db.execute('''INSERT INTO campaign_drafts(owner_id,campaign_id,manager_id,blocks)
                      VALUES (?,?,?,?)''', (self.owner, cid, manager['id'], self._validate(cid, manager, blocks)))
        db.execute('INSERT INTO web_campaigns VALUES (?,?,?,?)', (self.owner, cid, title(name), template))
        _index(db, 'campaign', cid, [], 0)
        return self.campaign(cid, db)

    def campaign(self, cid, db=None):
        if db is None:
            with self.db() as conn:
                return self.campaign(cid, conn)
        row = db.execute('''SELECT c.manager_id,c.version,c.blocks,w.name,w.template,
                    coalesce(p.version,0) published_version FROM campaign_drafts c
                    JOIN web_campaigns w USING(owner_id,campaign_id)
                    LEFT JOIN published_campaigns p USING(owner_id,campaign_id)
                    WHERE c.owner_id=? AND c.campaign_id=?''', (self.owner, cid)).fetchone()
        if not row:
            raise PermissionError
        manager = self.manager(row['manager_id'], db)
        blocks = json.loads(row['blocks'])
        published = publication.current_view(db, self.owner, cid) if row['published_version'] else None
        history = [r[0] for r in db.execute('''SELECT version FROM web_campaign_history
                   WHERE owner_id=? AND campaign_id=? AND version<? ORDER BY version DESC''',
                   (self.owner, cid, row['published_version']))]
        return dict(row, id=cid, profile=manager['profile'], manager_version=manager['version'],
                    previous_versions=history,
                    published_manager_id=published['manager_id'] if published else None,
                    published_manager_version=published['manager_version'] if published else None,
                    published_source_id=published.get('source_id') if published else None,
                    published_knowledge_version=publication.kb_pair(db, self.owner, published['manager_id'], cid).get(cid)
                    if published else None,
                    can_reassign=not api_assignment.blocked(api_assignment.pending(db, self.owner, cid)),
                    published_fields=published['blocks']['schema']['fields'] if published else [],
                    blocks=blocks, dependencies=dependencies(blocks), sample=sample(blocks['schema']['fields']),
                    knowledge_version=self._kb_version(db, 'campaign', cid))

    def restore_draft(self, cid, version_number, knowledge_version, target):
        """Copy an earlier configuration into a draft. Publication and access checks still apply."""
        with self.db(True) as db:
            c = self.campaign(cid, db)
            version(c['version'], version_number)
            version(c['knowledge_version'], knowledge_version)
            if target == 'agro-migration' and c['template'] == 'agro':
                from .agro_template import upgrade_agro_blocks
                blocks = upgrade_agro_blocks(c['blocks'])
            else:
                if type(target) is not int or target not in c['previous_versions']:
                    raise ValueError('target: неизвестная версия')
                saved = db.execute('''SELECT * FROM web_campaign_history WHERE owner_id=?
                                     AND campaign_id=? AND version=?''', (self.owner, cid, target)).fetchone()
                if saved['manager_id'] != c['manager_id']:
                    raise Conflict('manager_id: для восстановления требуется исходный профиль')
                blocks = json.loads(saved['blocks'])
                docs = db.execute("""SELECT documents FROM web_documents WHERE scope='campaign'
                                   AND resource_id=? AND version=?""", (cid, saved['knowledge_version'])).fetchone()
                if not docs:
                    raise Conflict('knowledge_version: исходная база знаний недоступна')
                _index(db, 'campaign', cid, json.loads(docs[0]), knowledge_version)
            manager = self.manager(c['manager_id'], db)
            data = self._validate(cid, manager, blocks)
            db.execute('''UPDATE campaign_drafts SET version=version+1,blocks=?
                          WHERE owner_id=? AND campaign_id=?''', (data, self.owner, cid))
            self._invalidate(db, c['manager_id'], cid)
            return self.campaign(cid, db)

    def edit_campaign(self, cid, version_number, name, blocks, *, _assistant=None):
        with self.db(True) as db:
            if _assistant is not None:
                _assistant(db)
            c = self.campaign(cid, db)
            version(c['version'], version_number)
            if c['template'] == 'blank' and (not isinstance(blocks, dict) or
                    not isinstance(blocks.get('dialogue'), dict) or blocks['dialogue'].get('collect') is not True):
                raise ValueError('dialogue.collect: нужен режим вопросов по схеме')
            manager = self.manager(c['manager_id'], db)
            if c['published_version']:
                published = publication.current_view(db, self.owner, cid)['blocks']
                validation = publication.draft_collection_validation(blocks, published)
                self._validate(cid, manager, validation)
                data = drafts._encode(blocks)
            else:
                blocks = publication.rebind_draft_collection_routes(c['blocks'], blocks)
                data = self._validate(cid, manager, blocks)
            db.execute('''UPDATE campaign_drafts SET version=version+1,blocks=?
                          WHERE owner_id=? AND campaign_id=?''', (data, self.owner, cid))
            db.execute('UPDATE web_campaigns SET name=? WHERE owner_id=? AND campaign_id=?',
                       (title(name), self.owner, cid))
            self._invalidate(db, c['manager_id'], cid)
            return self.campaign(cid, db)

    @staticmethod
    def _kb_version(db, scope, resource):
        return db.execute('''SELECT coalesce(max(version),0) FROM knowledge_versions
                            WHERE scope=? AND owner_id=?''', (scope, resource)).fetchone()[0]

    def knowledge(self, cid):
        with self.db() as db:
            v = self.campaign(cid, db)['knowledge_version']
            row = db.execute('''SELECT documents FROM web_documents WHERE scope='campaign'
                               AND resource_id=? AND version=?''', (cid, v)).fetchone()
            return dict(version=v, documents=json.loads(row[0]))

    def save_knowledge(self, cid, version_number, documents):
        with self.db(True) as db:
            c = self.campaign(cid, db)
            v = _index(db, 'campaign', cid, documents, version_number)
            self._invalidate(db, c['manager_id'], cid)
            return dict(version=v)

    def search(self, cid, query, commercial=False, source_id=None):
        with self.db() as db:
            c = self.campaign(cid, db)
            mid = c['manager_id']
            mv = self._kb_version(db, 'manager', mid)
        with closing(knowledge.KnowledgeStore(self.path)) as kb:
            return dict(rows=kb.search(query, manager_id=mid, manager_version=mv, campaign_id=cid,
                                       campaign_version=c['knowledge_version'], commercial=commercial,
                                       source_id=source_id))

    def live(self, db, c, *, published=False):
        mid, cid = c['manager_id'], c['id']
        versions = {mid: self._kb_version(db, 'manager', mid), cid: c['knowledge_version']}
        if published:
            # Правки текста профиля до подтверждения остаются в черновике.
            pinned = publication.kb_pair(db, self.owner, mid, cid)
            if db.execute('''SELECT 1 FROM knowledge_versions WHERE scope='manager'
                             AND owner_id=? AND version=?''', (mid, pinned.get(mid))).fetchone():
                versions[mid] = pinned[mid]
        return dict(blocked=False, dids=self.dids, skills=self.skills, kb_versions=versions)

    def preview(self, cid, draft_version, manager_version, field_mapping=None, manager_id=None):
        with self.db() as db:
            c = self.campaign(cid, db)
            version(c['version'], draft_version)
            mid = c['manager_id'] if manager_id is None else title(manager_id)
            manager = self.manager(mid, db)
            version(manager['version'], manager_version)
            mapped = publication.rebind_collection_routes(c['blocks'], field_mapping or {})
            self._validate(cid, manager, mapped)
            row = db.execute('SELECT version,profile FROM published_managers WHERE owner_id=? AND manager_id=?',
                             (self.owner, mid)).fetchone()
            layers = dual_profile.publication_layers(
                db, self.owner, mid, manager['profile'], c['blocks']['dialogue'], row)
            profiles = {}
            if not row or json.loads(row['profile']) != manager['profile']:
                profiles[mid] = dict(expected_version=row[0] if row else 0, profile=manager['profile'])
            edit = dict(manager_id=mid, blocks=c['blocks'], expected_version=c['published_version'],
                        field_mapping={} if field_mapping is None else field_mapping)
            live = self.live(db, dict(c, manager_id=mid))
        with closing(api_assignment.AssignmentStore(self.path)) as store:
            result = store.preview(self.owner, dict(managers=profiles, campaigns={cid: edit}), live)
        if result['blocked']:
            return dict(result, affected=sorted(k for k in result['effective'] if k != mid), profile_layers=layers)
        if result['errors']:
            raise ValueError(result['errors'][0]['field'])
        with self.db(True) as db:
            current = self.campaign(cid, db)
            version(self.manager(mid, db)['version'], manager_version)
            for attr in ('version', 'manager_version', 'knowledge_version'):
                version(current[attr], c[attr])
            db.execute('INSERT INTO web_previews VALUES (?,?,?,?,?,?,?)',
                       (result['token'], self.owner, mid, cid, draft_version, manager_version, c['knowledge_version']))
        return dict(result, affected=sorted(k for k in result['effective'] if k != mid), profile_layers=layers)

    def publish(self, cid, token, command_id):
        with self.db() as db:
            c = self.campaign(cid, db)
            stamp = db.execute('''SELECT manager_id FROM web_previews WHERE owner_id=? AND campaign_id=? AND token=?''',
                               (self.owner, cid, token)).fetchone()
            if not stamp:
                raise Conflict('token: требуется предпросмотр этой кампании')
            live = self.live(db, dict(c, manager_id=stamp['manager_id']))
        with self.db(True) as db:
            c = self.campaign(cid, db)
            if c['published_version']:
                prev = publication.current_view(db, self.owner, cid)
                kb = publication.kb_pair(db, self.owner, prev['manager_id'], cid)
                db.execute('''INSERT OR IGNORE INTO web_campaign_history VALUES (?,?,?,?,?,?)''',
                           (self.owner, cid, prev['config_version'], prev['manager_id'],
                            drafts._encode(prev['blocks']), kb.get(cid)))
        with closing(api_assignment.AssignmentStore(self.path)) as store:
            receipt = store.publish(self.owner, title(command_id), token, live)
        if receipt['status'] != 'config_published':
            raise PublicationConflict(receipt['status'])
        return dict(self.campaign(cid), receipt=receipt)

    def preview_card(self, cid, card, failures=0):
        with self.db() as db:
            self.campaign(cid, db)
            blocks = publication.current_view(db, self.owner, cid)['blocks']
        checked = schema.validate_card(blocks['schema'], card)
        preview = funnel.preview(blocks['schema'], blocks['funnel'], checked['card'],
                                 dict(technical_status='answered', stage=funnel.initial_stage(blocks['funnel']),
                                      failures=failures))
        return dict(checked, **preview)
