"""Loopback HTTP fixture. All mutable state belongs to this run's scratch directory."""
from __future__ import annotations

import os
import sys
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def run(action: str, scratch: Path, *, sample: bytes = b'beacon-42') -> None:
    port = scratch / 'port'
    value = scratch / 'value'
    log = scratch / 'events'

    def record(event: str) -> None:
        with log.open('a') as stream:
            stream.write(event + '\n')

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status: int, body: bytes = b'') -> None:
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == '/health':
                ready = not (scratch / 'unhealthy').exists()
                record('healthy' if ready else 'unhealthy')
                self.reply(200 if ready else 503)
            elif self.path == '/item':
                record('read')
                self.reply(200, value.read_bytes())
            else:
                self.reply(404)

        def do_POST(self) -> None:
            if self.path == '/item':
                value.write_bytes(self.rfile.read(int(self.headers['Content-Length'])))
                record('write')
                self.reply(201)
            elif self.path == '/stop':
                record('stop')
                (scratch / 'stopped').touch()
                self.reply(200)
            else:
                self.reply(404)

    def request(method: str, path: str, body: bytes = b'') -> bytes:
        conn = HTTPConnection('127.0.0.1', int(port.read_text()), timeout=2)
        try:
            conn.request(method, path, body)
            response = conn.getresponse()
            if response.status >= 400:
                raise SystemExit(f'HTTP {response.status}')
            return response.read()
        finally:
            conn.close()

    if action == 'init':
        (scratch / 'stopped').unlink(missing_ok=True)
        value.write_bytes(b'initial')
        record('init')
    elif action == 'start':
        if value.read_bytes() != b'initial':
            raise SystemExit('not initialized')
        with HTTPServer(('127.0.0.1', 0), Handler) as server:
            (scratch / 'pid').write_text(str(os.getpid()))
            record('start')
            port.write_text(str(server.server_port))
            while not (scratch / 'stopped').exists():
                server.handle_request()
        record('exit')
    elif action == 'health':
        request('GET', '/health')
    elif action == 'verify':
        request('POST', '/item', sample)
        if request('GET', '/item') != sample:
            raise SystemExit('round trip failed')
    elif action == 'stop':
        request('POST', '/stop')
    else:
        raise SystemExit('unknown operation')


if __name__ == '__main__':
    run(sys.argv[1], Path(sys.argv[2]))
