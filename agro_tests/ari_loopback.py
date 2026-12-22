"""Синтетический ARI. Журнал на стороне линии; нет импорта продукта."""
import base64
import hashlib
import json
import socket
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from urllib.parse import parse_qsl, unquote, urlsplit


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        raw = json.dumps(data).encode() if status != 204 else b''
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_request(self):
        pbx = self.server
        url = urlsplit(self.path)
        path = unquote(url.path)
        args = dict(parse_qsl(url.query))
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if body:
            args.update(json.loads(body) if body.startswith(b'{') else dict(parse_qsl(body.decode())))
        auth = self.headers.get('Authorization') == 'Basic ' + base64.b64encode(b'qa:synthetic').decode()
        auth |= args.pop('api_key', '') == 'qa:synthetic'
        pbx.trace.append((self.command, path, args))
        if not auth:
            return self.reply({}, 401)
        if path == '/ari/events' and self.headers.get('Upgrade', '').lower() == 'websocket':
            key = self.headers['Sec-WebSocket-Key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.send_header('Sec-WebSocket-Accept', base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
            self.end_headers()
            self.close_connection = True
            pbx.ws = self.connection
            pbx.connected.set()
            while self.connection.recv(1024):
                pass
            return
        if path == '/ari/endpoints/PJSIP/trunk':
            pbx.checking.set()
            pbx.check_gate.wait(5)
            return self.reply(dict(technology='PJSIP', resource='trunk', state=pbx.state,
                                   channel_ids=list(pbx.channels)), pbx.code)
        if path == '/ari/asterisk/info':
            return self.reply({'system': {'version': '22.0.0'}})
        if self.command == 'POST' and path == '/ari/channels':
            line = args.get('channelId', '')
            channel = dict(id=line, name='PJSIP/trunk-00000001', state='Down',
                           caller={'name': '', 'number': args.get('callerId')})
            pbx.channels[line] = channel
            pbx.posted.set()
            pbx.post_gate.wait(5)
            if pbx.drop:
                self.close_connection = True
                return
            return self.reply(channel)
        line = path.removeprefix('/ari/channels/')
        if line in pbx.channels:
            if self.command == 'DELETE':
                pbx.deleting.set()
                pbx.delete_gate.wait(5)
                return self.reply(None, 204)
            return self.reply(pbx.channels[line])
        self.reply({}, 404)

    do_GET = do_POST = do_DELETE = handle_request


class PBX(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server_port}/ari'
        self.state, self.code, self.drop = 'online', 200, False
        self.trace, self.channels, self.frames = [], {}, []
        self.posted, self.connected, self.checking, self.deleting = Event(), Event(), Event(), Event()
        self.check_gate, self.post_gate, self.delete_gate = Event(), Event(), Event()
        for gate in (self.check_gate, self.post_gate, self.delete_gate):
            gate.set()
        self.thread = Thread(target=self.serve_forever, args=(0.02,))
        self.thread.start()

    def handle_error(self, request, client_address):
        import sys
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)

    def requests(self, method):
        return [(path, args) for verb, path, args in self.trace if verb == method]

    def emit(self, event):
        if not self.connected.wait(2):
            raise TimeoutError('no ARI WebSocket')
        data = json.dumps(event).encode()
        size = bytes([len(data)]) if len(data) < 126 else b'\x7e' + struct.pack('!H', len(data))
        self.frames.append(event)
        self.ws.sendall(b'\x81' + size + data)

    def disconnect(self):
        if self.connected.is_set():
            self.connected.clear()
            try:
                self.ws.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        for gate in (self.check_gate, self.post_gate, self.delete_gate):
            gate.set()
        self.disconnect()
        self.shutdown()
        self.server_close()
        self.thread.join(2)
