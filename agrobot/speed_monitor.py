"""Короткие счётчики ускорения за время работы процесса. Без идентификаторов звонков."""
from collections import Counter, OrderedDict
from threading import RLock, Thread
from time import monotonic
import logging

_lock=RLock()
_counts=OrderedDict()
_tripped=set()
_EVENTS=frozenset(('stable','candidate_discarded','miss','first_sent','playback_done',
                   'revoke','player_empty','endpoint','safety_stop','reset_failed'))
_SOURCES=('early_text','semantic_audio','map','regular')


def _key(dual,campaign):
    return dual.path,dual.owner,campaign


def record(dual,campaign,channel,event,source=None):
    if not dual or event not in _EVENTS:
        return
    key=(_key(dual,campaign),channel)
    with _lock:
        item=_counts.pop(key,None)
        counts=item[1] if item and item[0]>monotonic() else Counter()
        counts[event]+=1
        if event=='first_sent' and source in _SOURCES:
            counts[source]+=1
        _counts[key]=(monotonic()+3600,counts)
        if len(_counts)>256:
            _counts.popitem(last=False)


def report(dual,campaign,channel):
    with _lock:
        item=_counts.get((_key(dual,campaign),channel))
        return dict(item[1]) if item and item[0]>monotonic() else {}


def tripped(dual,campaign):
    with _lock:
        return bool(dual and _key(dual,campaign) in _tripped)


def stop(dual,campaign):
    # No session locks or media I/O in the SQLite worker. Every frame observes
    # the shared interlock first, including during an unavailable database.
    key=_key(dual,campaign)
    with _lock:
        if key in _tripped:
            return
        _tripped.add(key)
    def persist():
        from .speed_settings import _save,notify
        try:
            _save(dual,campaign,None)
        except Exception:
            logging.getLogger(__name__).error('Ускорение остановлено в памяти. Проверьте запись настроек.')
            notify(dual,campaign)
        else:
            with _lock:
                _tripped.discard(key)
    Thread(target=persist,daemon=True,name='speech-safety').start()
