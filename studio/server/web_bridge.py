"""Local HTTP + SSE JSON-RPC bridge for running Endfield Studio desktop UI in
Edge App mode / browser without requiring a Rust Tauri rebuild.

Usage::

    python -m studio.server.web_bridge \\
        --resource-root <repo> \\
        --data-root "D:\\Program Files\\Endfield-Studio" \\
        --dist-dir apps/studio-desktop/dist \\
        --port 18420
"""
from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import unquote, urlparse
import webbrowser

from studio.paths import Work, export_data_root_env
from studio.server import rpc
from studio.server.context import ServerContext


class _EventHub:
    """Fan-out broadcaster for JSON-RPC server notifications over SSE."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[queue.Queue[str]] = set()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=256)
        with self._lock:
            self._clients.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._clients.discard(q)

    def publish(self, frame: dict[str, Any]) -> None:
        data = json.dumps(frame, ensure_ascii=False)
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(data)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(data)
                except queue.Empty:
                    pass


class _BridgeStream:
    """Drop-in replacement for ServerContext's stdout pipe that pushes frames to SSE."""

    def __init__(self, hub: _EventHub) -> None:
        self._hub = hub

    def write(self, data: bytes) -> int:
        try:
            text = data.decode('utf-8').strip()
            if text:
                for line in text.splitlines():
                    obj = json.loads(line)
                    if isinstance(obj, dict) and 'method' in obj:
                        self._hub.publish(obj)
        except Exception:
            pass
        return len(data)

    def flush(self) -> None:
        return


def _pick_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return int(s.getsockname()[1])


def _open_desktop_window(url: str) -> None:
    edge_paths = [
        r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
        r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    ]
    for edge in edge_paths:
        if Path(edge).is_file():
            try:
                subprocess.Popen([edge, f'--app={url}', '--window-size=1360,860'])
                return
            except OSError:
                pass
    webbrowser.open(url)


def build_bridge_server(
    resource_root: Path,
    data_root: Path,
    dist_dir: Path,
    host: str = '127.0.0.1',
    port: int = 0,
) -> tuple[ThreadingHTTPServer, ServerContext]:
    from studio.server.methods import build_registry

    export_data_root_env(data_root)
    hub = _EventHub()
    stream = _BridgeStream(hub)
    ctx = ServerContext(resource_root, data_root, stream, data_root_explicit=True)
    ctx.roots.register('resource', resource_root)
    ctx.roots.register('data', data_root)
    for sub_id, rel in (
        ('character-sources', ('inputs', 'eff-character-sources')),
        ('outputs', ('outputs',)),
        ('work', Work.ROOT.parts),
    ):
        candidate = data_root.joinpath(*rel)
        if candidate.is_dir():
            ctx.roots.register(sub_id, candidate)

    handlers = build_registry()
    methods = {name: (lambda fn: lambda params: fn(ctx, params))(fn) for name, fn in handlers.items()}

    dist_resolved = dist_dir.resolve()

    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _cors_headers(self) -> None:
            origin = self.headers.get('Origin') or ''
            if origin.startswith('http://127.0.0.1') or origin.startswith('http://localhost'):
                self.send_header('Access-Control-Allow-Origin', origin)
                self.send_header('Access-Control-Allow-Headers', 'Content-Type')
                self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self._cors_headers()
            self.send_header('Content-Length', '0')
            self.end_headers()

        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self._cors_headers()
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _serve_file(self, path: Path) -> None:
            if not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(path))
            if path.suffix.lower() == '.webp':
                mime = 'image/webp'
            elif path.suffix.lower() == '.svg':
                mime = 'image/svg+xml'
            ctype = mime or 'application/octet-stream'
            if ctype.startswith('text/') or path.suffix.lower() in ('.js', '.mjs', '.css', '.html', '.json'):
                ctype += '; charset=utf-8'

            range_hdr = (self.headers.get('Range') or '').strip()
            if range_hdr and range_hdr.lower().startswith('bytes=') and path.name.lower() != 'index.html':
                file_size = path.stat().st_size
                spec = range_hdr[6:].split(',', 1)[0].strip()
                if '-' in spec:
                    start_s, end_s = spec.split('-', 1)
                    try:
                        if start_s == '' and end_s != '':
                            suffix = int(end_s)
                            start = max(0, file_size - suffix)
                            end = file_size - 1
                        else:
                            start = int(start_s)
                            end = int(end_s) if end_s != '' else file_size - 1
                    except ValueError:
                        start, end = -1, -1
                    if 0 <= start <= end and start < file_size:
                        end = min(end, file_size - 1)
                        length = end - start + 1
                        with open(path, 'rb') as fp:
                            fp.seek(start)
                            chunk = fp.read(length)
                        self.send_response(HTTPStatus.PARTIAL_CONTENT)
                        self._cors_headers()
                        self.send_header('Content-Type', ctype)
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('Content-Range', f'bytes {start}-{end}/{file_size}')
                        self.send_header('Content-Length', str(len(chunk)))
                        self.send_header('Cache-Control', 'no-cache')
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self._cors_headers()
                self.send_header('Content-Range', f'bytes */{file_size}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return

            data = path.read_bytes()
            if path.name.lower() == 'index.html':
                text = data.decode('utf-8', errors='replace')
                marker = '<script>window.__STUDIO_WEB_BRIDGE__=true;</script>'
                if marker not in text:
                    if '<head>' in text:
                        text = text.replace('<head>', f'<head>{marker}', 1)
                    else:
                        text = marker + text
                data = text.encode('utf-8')
            self.send_response(HTTPStatus.OK)
            self._cors_headers()
            self.send_header('Content-Type', ctype)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            p = parsed.path

            if p == '/api/health':
                self._send_json({'ok': True, 'dataRoot': str(data_root), 'resourceRoot': str(resource_root)})
                return

            if p == '/api/events':
                self.send_response(HTTPStatus.OK)
                self._cors_headers()
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'keep-alive')
                self.end_headers()
                q = hub.subscribe()
                try:
                    self.wfile.write(b': connected\n\n')
                    self.wfile.flush()
                    while not ctx.shutdown_event.is_set():
                        try:
                            payload = q.get(timeout=15.0)
                            self.wfile.write(f'data: {payload}\n\n'.encode('utf-8'))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b': ping\n\n')
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    hub.unsubscribe(q)
                return

            if p.startswith('/studiofs/'):
                rest = p[len('/studiofs/'):]
                parts = rest.split('/', 1)
                root_id = unquote(parts[0])
                rel = unquote(parts[1]) if len(parts) > 1 else ''
                base = ctx.roots.path_for(root_id)
                if base is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                candidate = (base / rel).resolve()
                try:
                    candidate.relative_to(base.resolve())
                except ValueError:
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                self._serve_file(candidate)
                return

            # Static SPA serving from dist_dir
            rel_path = p.lstrip('/') or 'index.html'
            target = (dist_resolved / rel_path).resolve()
            try:
                target.relative_to(dist_resolved)
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            if target.is_file():
                self._serve_file(target)
                return
            index_file = dist_resolved / 'index.html'
            if index_file.is_file():
                self._serve_file(index_file)
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != '/api/rpc':
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            try:
                length = int(self.headers.get('Content-Length') or '0')
                raw = self.rfile.read(length) if length > 0 else b'{}'
                msg = json.loads(raw.decode('utf-8'))
            except Exception as exc:
                self._send_json({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': str(exc)}}, 400)
                return
            resp = rpc.dispatch(methods, msg)
            self._send_json(resp if resp is not None else {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': None})

    actual_port = port if port > 0 else _pick_port()
    server = ThreadingHTTPServer((host, actual_port), BridgeHandler)
    return server, ctx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='studio.server.web_bridge')
    repo_default = Path(__file__).resolve().parents[2]
    parser.add_argument('--resource-root', default=str(repo_default))
    parser.add_argument('--data-root', default=r'D:\Program Files\Endfield-Studio')
    parser.add_argument('--dist-dir', default=str(repo_default / 'apps' / 'studio-desktop' / 'dist'))
    parser.add_argument('--port', type=int, default=18420)
    parser.add_argument('--no-open', action='store_true')
    args = parser.parse_args(argv)

    server, ctx = build_bridge_server(
        resource_root=Path(args.resource_root).resolve(),
        data_root=Path(args.data_root).resolve(),
        dist_dir=Path(args.dist_dir).resolve(),
        port=args.port,
    )
    url = f'http://127.0.0.1:{server.server_port}/'
    print(f'Endfield Studio Web Bridge listening on {url}', flush=True)
    if not args.no_open:
        threading.Timer(0.5, lambda: _open_desktop_window(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ctx.shutdown_event.set()
        ctx.jobs.cancel_all()
        server.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
