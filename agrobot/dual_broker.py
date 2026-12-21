"""A single-purpose Unix endpoint for private Studio. No HTTP proxy and no key in the guest."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import socket
from socketserver import BaseRequestHandler, ThreadingUnixStreamServer
import struct
from threading import BoundedSemaphore, Thread, Timer, Event
from time import time, monotonic

from .data_policy import dual_project
from .deepseek import CheckTransport, DeepSeekClient, _unique
from .dual import Dual, DualError, digest, encode


def _send(sock, data):
    raw = encode(data).encode()
    if not 0 < len(raw) <= 128*1024:
        raise ValueError('size')
    sock.sendall(struct.pack('!I',len(raw))+raw)


def _receive(sock):
    def exact(n):
        buffer = bytearray()
        while len(buffer) < n:
            block = sock.recv(n-len(buffer))
            if not block:
                raise EOFError
            buffer.extend(block)
        return bytes(buffer)
    size, = struct.unpack('!I',exact(4))
    if not 0 < size <= 128*1024:
        raise ValueError('size')
    return json.loads(exact(size), object_pairs_hook=_unique)


def exchange(path, control, envelope):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        control.sock = sock
        sock.settimeout(control.remaining())
        sock.connect(str(path))
        _send(sock, envelope)
        response = _receive(sock)
        control.remaining()
        if 'error' in response:
            raise DualError(response['error'] if response['error'] in ('revoked','deadline','budget') else 'broker_error')
        control.usage = response['usage']
        return response['message']


def _instruction(name, payload):
    if name == 'profile_draft':
        from .dual_profile import _PROMPT
        return _PROMPT
    if name == 'call_plan':
        from .dual_plan import _INSTRUCTION
    elif name == 'turn_review':
        from .dual_dialogue import _INSTRUCTION
        offsets = [(m.start(), m.end()) for m in re.finditer(r'\w+', payload['text'])]
        return _INSTRUCTION + ' Интервалы слов в text в порядке следования: ' + str(offsets)
    elif name == 'call_review':
        from .dual_final import _INSTRUCTION
    else:
        raise ValueError('purpose')
    return _INSTRUCTION


def _watch(controller, args, control, done):
    """The guest can withdraw a single task without revoking the whole operation."""
    try:
        with closing(controller.connect()) as db:
            db.execute('PRAGMA busy_timeout=100')
            while not done.wait(.05):
                if not db.execute("SELECT 1 FROM dual_jobs WHERE owner=? AND purpose=? AND request_alias=? "
                                  "AND state='pending' AND deadline>?", (*args, time())).fetchone():
                    control.cancel()
                    return
    except Exception:
        control.cancel()


def _relay(controller, message):
    if (set(message) != {'schema_version','operation','request_alias','data'}
            or type(message['schema_version']) is not int or message['schema_version'] != 1
            or not re.fullmatch(r'r[a-f0-9]{12}', message['request_alias'])):
        raise ValueError('shape')
    started = monotonic()
    name = message['operation']
    args = (controller.owner, name, message['request_alias'])
    with closing(controller.connect()) as db:
        row = db.execute("""SELECT * FROM dual_jobs WHERE owner=? AND purpose=? AND request_alias=?
                            AND state='pending'""", args).fetchone()
    if not row:
        raise DualError('revoked')
    cid, revision, job = row['campaign'], row['policy'], row['job']
    opts = controller.options(name, cid)
    if not opts['enabled'] or opts['revision'] != revision:
        raise DualError('revoked')
    data = dual_project(name, message['data'], opts, controller._config.get('vocabulary', ()))
    instruction = _instruction(name, data)
    if digest([data, instruction]) != row['digest']:
        raise ValueError('content')
    remaining = min(row['deadline'] - time(), opts['timeout'])
    if remaining <= 0:
        raise DualError('deadline')

    def authorize():
        with closing(controller.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if not controller.current(name,cid,revision,db=db) or not db.execute(
                    """SELECT 1 FROM dual_jobs WHERE owner=? AND purpose=? AND request_alias=?
                       AND state='pending' AND deadline>?""", (*args, time())).fetchone():
                raise DualError('revoked')
            count, repeat = db.execute("""SELECT count(*),coalesce(sum(job=? AND stamp>=?),0) FROM dual_audit
                                WHERE owner=? AND purpose=? AND sent=1 AND stamp>?""",
                                (job,row['started'],controller.owner,name,time()-86400)).fetchone()
            if count >= opts['limit'] or repeat:
                raise DualError('budget')
            control.remaining()
            controller._audit(db,cid,name,revision,job,'sent',started,sent=1)

    control = CheckTransport(started+remaining, authorize)
    timer = Timer(control.remaining(),control.cancel)
    timer.daemon = True
    timer.start()
    done = Event()
    observer = Thread(target=_watch, args=(controller,args,control,done),daemon=True)
    observer.start()
    try:
        client = DeepSeekClient('https://api.deepseek.com/chat/completions', controller._key, timeout=remaining)
        result = client.request_dual(message,instruction,control=control)
        return dict(message=result, usage=control.usage)
    finally:
        done.set()
        timer.cancel()


class _Handler(BaseRequestHandler):
    def handle(self):
        self.request.settimeout(3)
        if not self.server.slots.acquire(False):
            return
        try:
            try:
                response = _relay(self.server.controller,_receive(self.request))
            except DualError as exc:
                response = dict(error=str(exc))
            except Exception:
                response = dict(error='provider_failure')
            _send(self.request,response)
        except (OSError,ValueError):
            pass
        finally:
            self.server.slots.release()


@contextmanager
def broker(path, db, policy, key):
    """The host path and the credential are never supplied by a browser."""
    if not key or 'api_key' in policy or 'broker' in policy or policy.get('owner') != 'local':
        raise ValueError('private studio policy')
    controller = Dual(db,'local',config=dict(policy,api_key=key))
    with ThreadingUnixStreamServer(str(path),_Handler) as server:
        server.controller = controller
        server.slots = BoundedSemaphore(12)
        server.daemon_threads = True
        Path(path).chmod(0o600)
        thread = Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
            Path(path).unlink(missing_ok=True)
