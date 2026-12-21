"""Loopback-only HTTP/JSON facade over the daemon (disabled unless enabled in config).

Mirrors the daemon JSON-RPC surface: `POST /rpc` takes a JSON-RPC 2.0 request body and
returns the JSON-RPC response; `GET /health` is a liveness probe. Binds 127.0.0.1 only.
Enable by setting `settings.http_enabled = true` in config/active.json or `--http` on
`laserbeakd serve`.

Sessions are per client: a client opts into a persistent session by sending the
`X-Laserbeak-Session: <key>` header (the daemon session id is returned by `get_status`);
requests without the header get a throw-away `read` session that is dropped after the
request, so one client elevating never leaks to another.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from laserbeakd.daemon import Daemon, Session
from laserbeakd.paths import Roots
from laserbeakd.rpc import dispatch_request

LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
DEFAULT_HTTP_PORT = 8787
SESSION_HEADER = "X-Laserbeak-Session"


def http_enabled(roots: Roots) -> bool:
    path = roots.active_file
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool((data.get("settings") or {}).get("http_enabled", False))


def set_http_enabled(roots: Roots, enabled: bool) -> dict:
    roots.config_dir.mkdir(parents=True, exist_ok=True)
    path = roots.active_file
    data = {"schema_version": 1, "machine_id": None, "settings": {}}
    if path.is_file():
        try:
            data.update(json.loads(path.read_text(encoding="utf-8")))
        except ValueError:
            pass
    settings = dict(data.get("settings") or {})
    settings["http_enabled"] = bool(enabled)
    data["settings"] = settings
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


class _Handler(BaseHTTPRequestHandler):
    server_version = "laserbeakd-http/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # keep stdout/stderr clean
        return

    def _json(self, code: int, payload: Any) -> None:
        body = (json.dumps(payload, default=str) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] in ("/health", "/"):
            self._json(200, {"ok": True, "service": "laserbeakd-http"})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/rpc":
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            req = json.loads(raw)
        except (ValueError, TypeError):
            self._json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
            )
            return
        app: HttpApiServer = self.server.app  # type: ignore[attr-defined]
        key = self.headers.get(SESSION_HEADER)
        session, ephemeral = app.session_for(key)
        try:
            if isinstance(req, list):
                responses = [
                    r
                    for r in (dispatch_request(app.daemon, session, item) for item in req)
                    if r is not None
                ]
                self._json(200, responses)
                return
            resp = dispatch_request(app.daemon, session, req)
            self._json(200, resp or {"jsonrpc": "2.0", "id": None, "result": None})
        finally:
            if ephemeral:
                app.daemon.end_session(session)


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, app: HttpApiServer):
        self.app = app
        super().__init__(addr, handler)


class HttpApiServer:
    def __init__(self, daemon: Daemon, host: str = "127.0.0.1", port: int = DEFAULT_HTTP_PORT):
        if host not in LOOPBACK_HOSTS:
            raise ValueError("HTTP facade binds loopback only (127.0.0.1 / ::1)")
        self.daemon = daemon
        self.host = "127.0.0.1" if host in ("localhost", "::1") else host
        self._requested_port = port
        self._sessions: dict[str, Session] = {}
        self._sessions_lock = threading.Lock()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    def session_for(self, key: str | None) -> tuple[Session, bool]:
        """Return (session, ephemeral). Header key → persistent per-client session."""
        if not key:
            s = Session(actor="http")
            self.daemon.register_session(s)
            return s, True
        with self._sessions_lock:
            s = self._sessions.get(key)
            if s is None:
                s = Session(actor="http")
                self.daemon.register_session(s)
                self._sessions[key] = s
            return s, False

    def start(self) -> dict:
        self._server = _Server((self.host, self._requested_port), _Handler, self)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="laserbeakd-http", daemon=True
        )
        self._thread.start()
        return {"host": self.host, "port": self.port}

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        with self._sessions_lock:
            for s in self._sessions.values():
                self.daemon.end_session(s)
            self._sessions.clear()
