"""Bounded in-process studio conversations. No booking or dial capability."""

from contextlib import closing
from copy import deepcopy
from threading import RLock
import time

from . import collection
from .api_campaigns import Conflict, key, now, version
from .knowledge import KnowledgeStore
from .studio_sources import StudioSources


class Conversations:
    def __init__(self, sources=None):
        self._active = {}
        self._lock = RLock()
        self._reader = sources if sources is not None else StudioSources()

    def _entry(self, service, cid, sid, expected):
        if not isinstance(sid, str):
            raise Conflict('collection_id: не найдена карточка')
        address = (str(service.path), service.owner, cid, sid)
        with self._lock:
            item = self._active.get(address)
            if not item or item['expires'] < time.monotonic():
                raise Conflict('collection_id: сеанс истёк. Начните новый разговор')
            version(item['version'], expected)
            return deepcopy(item)

    def pinned(self, service, cid, sid, expected, config):
        view = self._entry(service, cid, sid, expected)['view']
        version(view['config_version'], config)
        return view

    def _refresh(self, service, view, state, current):
        # Re-read with the original complete key. A new HTTP receipt has its own ID.
        if current() != view:
            raise Conflict('config_version: обновите публикацию')
        tools = {t['id']: t for t in view['blocks']['actions']['tools'] if 'lookup' in t}
        with closing(KnowledgeStore(service.path)) as kb:
            for saved in state['sources']:
                ref, _ = self._reader.read(view, tools[saved['tool_id']], saved['lookup_key'],
                    owner_id=service.owner, skills=service.skills, current=current, knowledge=kb,
                    item_id=saved.get('item_id'), card=state['card'])
                if any(ref.get(k) != saved.get(k) for k in ('rows', 'version', 'table_key', 'item_id', 'document_id')):
                    raise Conflict('lookup: ответ изменился. Получите варианты заново')

    def voice(self, studio, service, cid, *, collection_id, collection_version, config_version, request_id):
        from .api_studio import _publish_state
        def current():
            return _publish_state(service, cid, config_version)
        def entry():
            return self._entry(service, cid, collection_id, collection_version)
        item = entry()
        if item['rid'] != request_id or not item['state']['sources']:
            raise Conflict('request_id: нет подтверждённого источника')
        view = item['view']
        self._refresh(service, view, item['state'], current)
        mid = view['manager_id']
        result = studio.voice_result(service, mid, campaign_id=cid, config_version=config_version,
            manager_version=view['manager_version'], version=service.manager(mid)['version'], text=item['text'])
        self._refresh(service, view, item['state'], current)
        entry()
        return result

    def turn(self, service, cid, view, text, rid, sid, expected, correction, backend, stop, current):
        if sid is None:
            sid, expected = key(), 0
            previous = collection.begin(view, now())
            seen = set()
        else:
            entry = self._entry(service, cid, sid, expected)
            previous, seen = entry['state'], entry['seen']
        if rid in seen or len(seen) >= 240:
            raise Conflict('request_id: повтор запроса или превышен лимит беседы')

        def lookup(tool, inputs, *, item_id, card):
            if stop.is_set():
                raise Conflict('request_id: операция отменена')
            with closing(KnowledgeStore(service.path)) as kb:
                return self._reader.read(view, tool, inputs, owner_id=service.owner, skills=service.skills,
                                         current=current, knowledge=kb, card=card, item_id=item_id)

        state, text_out = collection.advance(view, previous, text, rid, backend, stop,
                                             correction=correction, lookup=lookup)
        if state['sources'] and previous['sources'] and state.get('selected'):
            self._refresh(service, view, state, current)
        if state['sources'] and current() != view:
            raise Conflict('config_version: обновите данные источника в новом разговоре')
        address = (str(service.path), service.owner, cid, sid)
        def commit():
            with self._lock:
                timestamp = time.monotonic()
                self._active = {k: v for k, v in self._active.items() if v['expires'] > timestamp}
                if expected:
                    self._entry(service, cid, sid, expected)
                elif len(self._active) >= 128:
                    raise Conflict('collection_id: достигнут лимит одновременных бесед')
                self._active[address] = dict(state=state, view=view, version=expected + 1, rid=rid, text=text_out,
                                             seen=seen | {rid}, expires=timestamp + 1800)

        summary = dict(deepcopy(state), session_id=sid, version=expected + 1)
        kind = 'cancelled' if state['status'] == 'refused' else 'read' if state['sources'] else 'clarify'
        result = dict(kind=kind, collection=summary, items=[], references=[], request_id=rid, text=text_out,
                      config_version=view['config_version'], manager_version=view['manager_version'],
                      warnings=['Учебная карточка. Записей во внешние системы и звонков нет.'],
                      operations=[], dial=False)
        return result, commit
