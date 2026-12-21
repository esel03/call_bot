"""Campaign-local acceleration. The settings never grant access to a provider or to a phone."""
from contextlib import closing
import json
import logging
import sqlite3
from threading import RLock

from .api_campaigns import Conflict
from .dual import digest, encode
from . import speed_monitor

CHANNELS = ('engine', 'studio', 'browser')
FLAGS = ('partial', 'plan', 'text', 'audio', 'adaptive')
_CAPS = ('partial', 'qwen', 'piper')
_MODES = ('off', 'observe', 'active')
_SCHEMA = """CREATE TABLE IF NOT EXISTS speed_preferences(
 owner TEXT NOT NULL, campaign TEXT NOT NULL, version INTEGER NOT NULL,
 enabled INTEGER NOT NULL, channels TEXT NOT NULL, PRIMARY KEY(owner,campaign))"""
_lock = RLock()
_watchers = {}


def _off():
    return dict(mode='off', **dict.fromkeys(FLAGS, False))


def _validate(channels):
    if (type(channels) is not dict or set(channels) != set(CHANNELS)
            or any(type(r) is not dict or set(r) != {'mode', *FLAGS}
                   or r['mode'] not in _MODES or any(type(r[f]) is not bool for f in FLAGS)
                   for r in channels.values())):
        raise ValueError('speed: проверьте каналы, режимы и параметры ускорения')


def _load(db, dual, cid):
    channels = {c: _off() for c in CHANNELS}
    enabled, version = False, 0
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='speed_preferences'").fetchone():
        row = db.execute('SELECT version,enabled,channels FROM speed_preferences WHERE owner=? AND campaign=?',
                         (dual.owner, cid)).fetchone()
        if row:
            version, enabled, channels = row[0], row[1] == 1, json.loads(row[2])
            _validate(channels)
    # A provider policy change invalidates work already based on that policy.
    policy = [tuple(r) for r in db.execute("""SELECT campaign,purpose,version FROM dual_access
             WHERE owner=? AND campaign IN ('',?) ORDER BY campaign,purpose""", (dual.owner, cid))]
    revision = digest([dual.owner, cid, version, enabled, channels, policy])
    return dict(enabled=enabled, channels=channels, revision=revision)


def _caps(values):
    return {f: isinstance(values, dict) and values.get(f) is True for f in _CAPS}


def _effective(state, channel, capabilities):
    request = state['channels'][channel]
    out = dict(_off(), enabled=False, revision=state['revision'], reasons=[])
    if not state['enabled'] or request['mode'] == 'off':
        return out
    caps = _caps(capabilities)
    def allow(key, ready, why):
        if request[key]:
            out[key] = ready
            if not ready:
                out['reasons'].append(why)
    allow('partial', caps['partial'], 'Распознавание по частям недоступно.')
    allow('plan', caps['piper'], 'Для подготовки вопросов нужен Piper.')
    allow('text', out['partial'] and caps['qwen'], 'Для раннего текста нужны промежуточные реплики и Qwen.')
    allow('audio', out['text'] and caps['piper'], 'Для раннего звука нужны ранний текст и Piper.')
    # The endpoint detector does not require the user to enable speculative decoding.
    allow('adaptive', caps['partial'], 'Нет входящего потока для определения конца речи.')
    if any(out[f] for f in FLAGS):
        out.update(enabled=True, mode=request['mode'])
    elif not out['reasons']:
        out['reasons'].append('Ни одна функция не выбрана.')
    return out


def read_settings(dual, campaign, channel, capabilities, *, fast=False):
    """Report only features actually available to this running channel, including LOCAL_ONLY."""
    off = dict(_off(), enabled=False, revision='off', reasons=[])
    if dual is None or channel not in CHANNELS or not campaign:
        return off
    try:
        if not getattr(dual, '_speed_allowed', lambda: True)():
            return off
        with closing(dual.connect()) as db:
            if fast:
                db.execute('PRAGMA busy_timeout=0')
            db.execute('BEGIN')
            state = _load(db, dual, campaign)
        return _effective(state, channel, capabilities)
    except (ValueError, TypeError, sqlite3.Error):
        return dict(off, reasons=['Настройки недоступны. Работает обычный режим.'])


def watch(dual, campaign, channel, callback):
    """One subscription per running session, independent of the requesting browser tab."""
    if dual is None or channel not in CHANNELS:
        return lambda: None
    address = (dual.path, dual.owner, campaign, channel)
    token = object()
    with _lock:
        _watchers.setdefault(address, {})[token] = callback

    def unsubscribe():
        with _lock:
            matches = _watchers.get(address)
            if matches is not None:
                matches.pop(token, None)
                if not matches:
                    _watchers.pop(address, None)
    return unsubscribe


def notify(dual, campaign):
    # Transactions and the registry lock are never held while user callbacks run.
    with _lock:
        handlers = [fn for (path, owner, cid, _), group in _watchers.items()
                    if path == dual.path and owner == dual.owner and (not campaign or campaign == cid)
                    for fn in group.values()]
    for callback in handlers:
        try:
            callback()
        except Exception:
            logging.getLogger(__name__).error('Не удалось уведомить сеанс об изменении ускорения')


def _save(dual, cid, edit):
    if not getattr(dual, '_speed_allowed', lambda: True)():
        raise PermissionError
    with closing(dual.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute(_SCHEMA)
        if edit is None:
            # Always allow the owner to stop, even from a stale tab. A settings
            # update in the other tab can no longer re-enable this revision.
            enabled, channels = False, {c: _off() for c in CHANNELS}
        else:
            state = _load(db, dual, cid)
            enabled, channels = edit(state)
        if type(enabled) is not bool:
            raise ValueError('speed: требуется явное включение')
        _validate(channels)
        db.execute("""INSERT INTO speed_preferences VALUES(?,?,1,?,?)
            ON CONFLICT(owner,campaign) DO UPDATE SET version=version+1,
            enabled=excluded.enabled,channels=excluded.channels""", (dual.owner,cid,int(enabled),encode(channels)))
        revision = _load(db, dual, cid)['revision']
    notify(dual, cid)
    return revision


def configure(dual, campaign, channel, *, mode, partial=False, plan=False, text=False, audio=False, adaptive=False):
    """Explicit local configuration for a trusted host or isolated measurement."""
    if channel not in CHANNELS or type(campaign) is not str or not campaign.strip():
        raise ValueError('speed: неизвестная кампания или канал')
    def edit(state):
        channels = state['channels']
        if not state['enabled']:
            channels = {key: _off() for key in CHANNELS}
        channels[channel] = dict(mode=mode, partial=partial, plan=plan, text=text, audio=audio, adaptive=adaptive)
        return any(row['mode'] != 'off' for row in channels.values()), channels
    return _save(dual, campaign, edit)


def install_speed(app, service, studio, dual):
    path = '/api/campaigns/{cid}/speed'
    def permitted():
        return dual is not None and service.owner == dual.owner and not getattr(app.state, 'public_demo', False)

    if dual is not None:
        dual._speed_allowed = permitted
    if not hasattr(app.state, 'speed_capabilities'):
        app.state.speed_capabilities = {}

    def owner(cid):
        if not permitted():
            raise PermissionError
        service.campaign(cid)

    def capacity(key):
        try:
            caps = app.state.speed_capabilities.get(key, {})
            return _caps(caps() if callable(caps) else caps)
        except Exception:
            return _caps({})

    @app.get(path)
    def overview(cid: str):
        owner(cid)
        with closing(dual.connect()) as db:
            db.execute('BEGIN')
            state = _load(db, dual, cid)
        caps = {channel: capacity(channel) for channel in CHANNELS}
        effective={key: _effective(state,key,caps[key]) for key in CHANNELS}
        if speed_monitor.tripped(dual,cid):
            effective={key:dict(_off(),enabled=False,reasons=['Аварийное отключение. Проверьте запись настроек.'])
                       for key in CHANNELS}
        return dict(state, capabilities=caps,effective=effective,
                    counters={key:speed_monitor.report(dual,cid,key) for key in CHANNELS})

    @app.post(path)
    def update(cid: str, body: dict):
        owner(cid)
        def edit(state):
            if set(body) != {'enabled', 'channels', 'revision'}:
                raise ValueError('speed: проверьте параметры ускорения')
            if body['revision'] != state['revision']:
                raise Conflict('speed: настройки уже изменены в другой вкладке')
            return body['enabled'], body['channels']
        stop = set(body) == {'disable'} and body['disable'] is True
        _save(dual, cid, None if stop else edit)
        return overview(cid)
