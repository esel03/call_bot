"""Карточка проверки Проката. Только фактические ответы склада и текущая реплика.

Состояние живёт в памяти студии. История, переданная браузером, не является
источником ни позиций, ни ответов на уточнения. Нет попыток, брони или заданий.
"""

from copy import deepcopy
import re
import time

from .api_campaigns import Conflict, key, version


DAYS = {str(n): n for n in range(1, 91)}
DAYS.update({'один': 1, 'одни': 1, 'два': 2, 'двое': 2, 'три': 3, 'трое': 3, 'четыре': 4,
             'пять': 5, 'шесть': 6, 'семь': 7, 'восемь': 8, 'девять': 9, 'десять': 10})
_TERM = re.compile(r'(?:(?P<model>.+?)\s+)?(?:на\s+)?(?P<days>\w+)\s+(?:день|дня|дней|сутки|суток)')
_UNCERTAIN = re.compile(
    r'(?:(?:я|точно|пока|ещё|еще|сейчас|срок|срок пока|по сроку|на сколько)\s+){0,4}'
    r'(?:не (?:знаю|скажу|уверен[а]?|решил[а]?|определил(?:ся|ась)|помню|могу сказать|могу уточнить)|'
    r'неизвестно|неясно|затрудняюсь ответить|трудно сказать|скажу (?:позже|потом)|уточню позже)')


def _literal(text, items, pending):
    """Resolve one unambiguous duration or a direct non-answer to the last question."""
    statement = ' '.join(text.casefold().strip().rstrip('.!').split())
    if pending and _UNCERTAIN.fullmatch(statement):
        return pending, None
    statement = re.sub(r'^(?:поправка[,:.]? |исправляю[,:.]? )', '', statement)
    if statement.startswith('на '):
        statement = statement[3:]
    match = _TERM.fullmatch(statement)
    if not match or match['days'] not in DAYS:
        return None, None
    subject = match['model']
    if subject:
        subject = re.sub(r'\s*(?:[,—–:]|\bнуж(?:на|ен|но))\s*$', '', subject)
        matches = [it['item_id'] for it in items if it['model'].casefold() == subject]
        if len(matches) != 1:
            return None, None
        pending, = matches
    return pending, DAYS[match['days']]


def _compatible(view):
    schema = view['blocks']['schema']
    fields = {f['key']: f for f in schema['fields']}
    rows = fields.get('items', {})
    columns = {f['key']: f for f in rows.get('fields', [])}
    if (view['template'] != 'rental' or rows.get('type') != 'array<object>'
            or fields.get('available', {}).get('type') != 'boolean'
            or fields.get('delivery_needed', {}).get('type') != 'boolean'
            or columns.get('model', {}).get('type') != 'string'
            or columns.get('days', {}).get('type') != 'number'
            or columns.get('days', {}).get('unit') not in ('сутки', 'дни', 'день')
            or columns.get('pickup', {}).get('type') != 'datetime'
            or view['blocks']['funnel'].get('positions_field') != 'items'):
        raise Conflict('rental_session: проверьте опубликованную схему и единицу срока проката')


class RentalSessions:
    """One writer under LocalStudio._turn. Install a revised copy only on success."""

    def __init__(self):
        self.active = {}

    def begin(self, service, cid, view, session, expected, rid, check_stock):
        if session is None:
            if expected is not None:
                raise ValueError('rental_session: требуется идентификатор карточки')
            return None
        if service.stock is None or view['template'] != 'rental':
            raise PermissionError
        _compatible(view)
        server = service.stock._current(cid, view)
        scope = (service.owner, str(service.path), cid, server.warehouse.catalog_id)
        binding = {name:view[name] for name in ('config_version', 'manager_id', 'manager_version', 'kb_versions')}
        now = time.monotonic()
        self.active = {k:v for k,v in self.active.items() if v['until'] > now}
        if session == 'new':
            if expected is not None or not check_stock:
                raise ValueError('rental_session: сначала разрешите проверку склада для новой позиции')
            if len(self.active) >= 64:
                raise Conflict('rental_session: слишком много активных карточек')
            state = dict(session_id=key(), scope=scope, binding=binding, version=0,
                         items=[], sources={}, freshness={}, by_item={}, terms={}, attempts={},
                         pending_item_id=None, seen=set())
        else:
            if not isinstance(session, str) or not re.fullmatch('[a-f0-9]{32}', session):
                raise ValueError('rental_session: неверный идентификатор')
            state = self.active.get(session)
            if not state or state['scope'] != scope:
                raise PermissionError
            version(state['version'], expected)
            if state['binding'] != binding:
                raise Conflict('rental_session: публикация изменилась. Начните новую беседу')
            if state['version'] >= 64 or rid in state['seen']:
                raise Conflict('request_id: повтор хода либо исчерпан лимит беседы')
            state = deepcopy(state)
        state['seen'].add(rid)
        return state

    @staticmethod
    def _stock(state, ref, turn_id):
        if (ref['kind'] != 'stock' or ref['catalog_id'] != state['scope'][-1]
                or type(ref['stock']) is not int or ref['stock'] < 0):
            raise Conflict('stock: источник не соответствует диалогу')
        model = ref['resource']
        row = next((r for r in state['items'] if r['model'] == model), None)
        if row is None:
            if len(state['items']) >= 12:
                raise Conflict('rental_session: в карточке уже двенадцать позиций')
            row = dict(item_id=key(), model=model, days=None, pickup=None)
            state['items'].append(row)
            state['by_item'][row['item_id']] = 0
        iid = row['item_id']
        source = {k:ref[k] for k in ('catalog_id','request_id','tool_call_id','checked_at','stock','link')}
        state['sources'][iid] = dict(source, item_id=iid, model=model, turn_id=turn_id)
        state['freshness'][iid] = time.monotonic() + 120
        return iid

    def apply(self, service, cid, state, rid, text, check_stock, references, reply):
        if not state:
            return reply, None
        items = state['items']
        pending = state['pending_item_id']
        if references:
            ref, = references
            pending = self._stock(state, ref, rid)
        elif not check_stock:
            iid, days = _literal(text, items, pending)
            if iid:
                row = next(r for r in items if r['item_id'] == iid)
                if days is not None:
                    row['days'] = days
                    state['terms'][iid] = dict(turn_id=rid, days=days, quote=text)
                    state['by_item'][iid] = 0
                elif iid == pending and row['days'] is None:
                    state['by_item'][iid] += 1
                    state['attempts'].setdefault(iid, []).append(
                        dict(question_id=state['question_id'], answer_id=rid))
        if not items:
            return reply, None
        now = time.monotonic()
        available = (all(ref['stock'] > 0 for ref in state['sources'].values())
                     if all(t > now for t in state['freshness'].values()) else None)
        failures = max(state['by_item'].values())
        # Use the same published schema and rule evaluator as the card editor.
        # Do not expose a preview's technical axis as an event on a phone line.
        data = dict(items=items, delivery_needed=None, available=available)
        preview = service.preview_card(cid, data, failures)
        candidate = [r for r in items if r['days'] is None and state['by_item'][r['item_id']] < 2]
        focus = next((r for r in candidate if r['item_id'] == pending), candidate[0] if candidate else None)
        if focus:
            pending = focus['item_id']
            prompt = (f'На сколько дней нужна модель «{focus["model"]}»?' if not state['by_item'][pending]
                      else f'Уточните, пожалуйста, срок в сутках для модели «{focus["model"]}».')
        else:
            pending = None
            prompt = ('Срок остался неизвестным. Карточка требует разбора.' if failures >= 2 else
                      'Когда вы планируете забрать технику?')
        state.update(pending_item_id=pending, question_id=rid if pending else None,
                     version=state['version'] + 1, until=now + 1200)
        result = {k:preview[k] for k in ('card','stage','rule_id','next_action','urgent','complete')}
        result.update(session_id=state['session_id'], version=state['version'], pending_item_id=pending,
                      failures=failures, by_item=state['by_item'], terms=state['terms'],
                      clarifications=state['attempts'], sources=list(state['sources'].values()))
        return ' '.join(part for part in (reply, prompt) if part), deepcopy(result)

    def commit(self, state, cancelled):
        if state is not None:
            if cancelled:
                self.active.pop(state['session_id'], None)
            elif state['items']:
                self.active[state['session_id']] = state
