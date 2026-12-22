"""Сравнение одного и того же реального turn_review, только на синтетическом стенде.

Запись использует штатный частный брокер, без изменения данных или ответа.
Потребитель не принимает ключ и никогда не дополняет запись недостающим ответом.
"""
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from socketserver import BaseRequestHandler, ThreadingUnixStreamServer
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic_ns, sleep

from agrobot.dual import Dual, DualError, digest, encode
from agrobot.dual_broker import _instruction, _receive, _relay, _send

_NAMES = {'request_alias': 'r', 'turn_alias': 't', 'item_alias': 'i'}
_LOCK = Lock()


def _policy(policy):
    if (policy.get('mode') != 'CLOUD_SYNTHETIC' or policy.get('synthetic') is not True
            or policy.get('api_key') or policy.get('owner') != 'local'
            or set(policy.get('operations', ())) != {'turn_review'}):
        raise ValueError('Требуется изолированное разрешение только на синтетический turn_review')


def _canonical(envelope, instruction, context):
    if (set(envelope) != {'request_alias', 'operation', 'schema_version', 'data'}
            or envelope['operation'] != 'turn_review'
            or type(envelope['schema_version']) is not int or envelope['schema_version'] != 1
            or not isinstance(context, dict) or set(context) != {'profile', 'schema', 'card', 'plan', 'policy'}
            or any(type(v) not in (str,int) or not str(v).strip() for v in context.values())):
        raise ValueError('Несовместимый снимок')
    names = {}

    def visit(value, field=''):
        if field in _NAMES and value is not None:
            if type(value) is not str or not re.fullmatch(_NAMES[field]+r'[0-9a-f]{12}',value):
                raise ValueError('Некорректный псевдоним в запросе')
            return names.setdefault(value, len(names))
        if type(value) is list:
            return [visit(v) for v in value]
        if type(value) is dict:
            return {k:visit(value[k],k) for k in sorted(value)}
        return value

    canonical = visit(envelope)
    return digest([canonical, instruction, context]), list(names)


def _substitute(value, aliases, field=''):
    # Ни цитаты, ни номера, ни текстовый ответ, ни посторонние псевдонимы не исправляются.
    if field in _NAMES and type(value) is str and value.startswith(_NAMES[field]):
        return aliases.get(value, value)
    if type(value) is list:
        return [_substitute(v, aliases) for v in value]
    if type(value) is dict:
        return {k:_substitute(v, aliases, k) for k,v in value.items()}
    return value


def private(root):
    root = Path(root)
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise PermissionError('Архив ответов должен быть закрытым')
    return root


def _save(root, name, obj):
    blob = encode(obj).encode()
    stamped = encode(dict(observation=obj, sha256=sha256(blob).hexdigest())).encode()
    with os.fdopen(os.open(root/(name+'.json'), os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600),'wb') as stream:
        stream.write(stamped)


@contextmanager
def record_reviews(path, policy, key, root, context):
    """Только для новой отдельной БД теста. Настоящие вызовы, политики и контроль бюджета."""
    _policy(policy)
    root = private(root)
    if (not key or not Path(path).resolve().is_relative_to(root.parent.resolve())
            or Path(path).resolve() == root.parent.resolve()):
        raise PermissionError('Требуется БД синтетического стенда рядом с архивом')
    context = deepcopy(context)
    controller = Dual(path, 'local', config=dict(policy, api_key=key))
    pending = set()
    counts = dict(observed=0, failed=0, duplicate=0)

    class Handler(BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            try:
                envelope = _receive(self.request)
                if envelope.get('operation') != 'turn_review':
                    raise PermissionError('Другие операции не записываются')
                instruction = _instruction('turn_review', envelope['data'])
                name, aliases = _canonical(envelope, instruction, context)
                with _LOCK:
                    if name in pending or (root/(name+'.json')).exists():
                        counts['duplicate'] += 1
                        raise DualError('cancelled')
                    pending.add(name)
                try:
                    started = monotonic_ns()
                    try:
                        actual = _relay(controller, envelope)
                    except DualError as err:
                        actual = dict(error=str(err))
                    except Exception:
                        actual = dict(error='provider_failure')
                    duration = monotonic_ns()-started
                    _save(root, name, dict(request=name, aliases=aliases, duration_ns=duration, actual=actual))
                    with _LOCK:
                        counts['failed' if 'error' in actual else 'observed'] += 1
                finally:
                    with _LOCK:
                        pending.remove(name)
                _send(self.request, actual)
            except (OSError, EOFError, ValueError, KeyError, TypeError):
                return

    with TemporaryDirectory(dir=root) as tmp:
        sock = Path(tmp)/'r'
        with ThreadingUnixStreamServer(str(sock), Handler) as server:
            sock.chmod(0o600)
            thread = Thread(target=server.serve_forever,args=(.05,),daemon=True)
            thread.start()
            try:
                yield Dual(path, 'local', config=policy, broker=sock), counts
            finally:
                server.shutdown()
                thread.join()


class Replay:
    """Изолированное воспроизведение. Любое несовпадение считается разрывом пары."""
    def __init__(self, root, context):
        self.root, self.context = private(root), deepcopy(context)
        self.events = []

    def provider(self, path, policy):
        _policy(policy)
        return Dual(path, 'local', config=policy, transport=self)

    def __call__(self, envelope, instruction, *, control):
        start = monotonic_ns()
        name, new = _canonical(envelope, instruction, self.context)
        event = dict(source='recorded_turn_review', request=name, status='unpaired')
        with _LOCK:
            self.events.append(event)
        try:
            path = self.root/(name+'.json')
            if not path.is_file() or path.is_symlink() or path.stat().st_mode & 0o077:
                raise DualError('stale_input')
            blob = json.loads(path.read_text())
            obs = blob['observation']
            old = obs['aliases']
            if (blob['sha256'] != digest(obs) or obs['request'] != name
                    or len(old) != len(new) or len(set(old)) != len(old)
                    or any(not re.fullmatch(k[0]+r'[0-9a-f]{12}', v) for v,k in zip(old,new))
                    or type(obs['duration_ns']) is not int or not 0 <= obs['duration_ns'] <= 60_000_000_000):
                raise DualError('stale_input')
            aliases = dict(zip(old,new,strict=True))
            event.update(status='waiting',duration_ns=obs['duration_ns'])
            due = start+obs['duration_ns']
            while (remaining := (due-monotonic_ns())/1e9) > 0:
                sleep(min(remaining, control.remaining(), .02))
            control.remaining()
            actual = obs['actual']
            if 'error' in actual:
                event['status'] = 'observed_error'
                reason = actual['error']
                raise DualError(reason if reason in ('revoked','deadline','budget') else 'broker_error')
            replayed = _substitute(actual['message'], aliases)
            # Уникальный посторонний псевдоним в ошибочном ответе не может случайно стать действующим.
            if _substitute(replayed, {v:k for k,v in aliases.items()}) != actual['message']:
                event['status'] = 'unpaired'
                raise DualError('stale_input')
            event['status'] = 'replayed'
            return replayed
        except TimeoutError:
            event['status'] = 'deadline'
            raise
        finally:
            event['actual_ns'] = monotonic_ns()-start
