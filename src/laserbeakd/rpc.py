"""Loopback TCP JSON-RPC 2.0 server + client for the daemon JSON-RPC surface.

Transport choice: **loopback TCP on 127.0.0.1** (ephemeral port by default), newline-
delimited JSON-RPC 2.0. It is the one local-IPC mechanism identical on Windows, Linux and
macOS (named pipes and Unix domain sockets are not). The bound endpoint is published in
`<data_root>/daemon.json` (host, port, pid) so façades can connect; the socket never binds
a non-loopback address.
"""

from __future__ import annotations

import json
import os
import socket
import socketserver
import threading
from pathlib import Path
from typing import Any

from laserbeakd.daemon import Daemon, RpcError, Session
from laserbeakd.paths import Roots


class _ThreadingServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, app: DaemonServer):
        self.app = app
        super().__init__(addr, handler)

    def handle_error(self, request, client_address) -> None:
        # Connection teardown races (reset/abort/broken pipe) are routine, never tracebacks.
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (*_DISCONNECT_ERRORS, OSError)):
            return
        super().handle_error(request, client_address)


# Socket errors that mean "the client went away" (Windows raises Reset on abrupt close).
_DISCONNECT_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        app = self.server.app  # type: ignore[attr-defined]
        session = Session(actor="admin" if app.admin else "rpc", admin=app.admin)
        app.daemon.register_session(session)
        try:
            try:
                for raw in self.rfile:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        req = json.loads(line)
                    except json.JSONDecodeError:
                        self._send(
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {"code": -32700, "message": "parse error"},
                            }
                        )
                        continue
                    resp = dispatch_request(app.daemon, session, req)
                    if resp is not None:
                        self._send(resp)
            except _DISCONNECT_ERRORS:
                # abrupt reset (ECONNRESET / WinError 10054) → same clean path as EOF
                pass
        finally:
            # a controlling client disappearing mid-job trips the watchdog; drop session state
            try:
                app.daemon.end_session(session)
            except Exception:
                pass

    def _send(self, payload: dict) -> None:
        data = (json.dumps(payload, default=str) + "\n").encode("utf-8")
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except (*_DISCONNECT_ERRORS, OSError):
            pass


def dispatch_request(daemon: Daemon, session: Session, req: Any) -> dict | None:
    """Handle one JSON-RPC request object; returns the response (None for notifications)."""
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or "method" not in req:
        return {"jsonrpc": "2.0", "id": req.get("id") if isinstance(req, dict) else None,
                "error": {"code": -32600, "message": "invalid request"}}
    req_id = req.get("id")
    method = req["method"]
    params = req.get("params") or {}
    try:
        result = daemon.handle(session, method, params)
        resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
    except RpcError as e:
        resp = {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": e.code, "message": e.message, "data": e.data}}
    except Exception as e:  # unexpected
        resp = {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}
    if req_id is None:
        return None
    return resp


class DaemonServer:
    """Loopback JSON-RPC server.

    `admin=True` marks every connection as the human-only admin channel (CLI `grant` /
    `mint-grant`); the normal agent/script socket never gets admin sessions, so
    `grant_access` and `mint_grant` are refused there.
    """

    def __init__(
        self,
        daemon: Daemon,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        admin: bool = False,
        publish: bool = True,
    ):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("daemon JSON-RPC binds loopback only")
        self.daemon = daemon
        self.host = "127.0.0.1" if host == "localhost" else host
        self.admin = admin
        self.publish = publish
        self._server: _ThreadingServer | None = None
        self._thread: threading.Thread | None = None
        self._requested_port = port
        self.info_file: Path = daemon.roots.data_dir / "daemon.json"

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    def start(self, extra: dict | None = None) -> dict:
        self._server = _ThreadingServer((self.host, self._requested_port), _Handler, self)
        info = {"host": self.host, "port": self.port, "pid": os.getpid()}
        if extra:
            info.update(extra)
        if self.publish:
            existing = {}
            if self.info_file.is_file():
                try:
                    existing = json.loads(self.info_file.read_text(encoding="utf-8"))
                except ValueError:
                    existing = {}
            if self.admin:
                existing.update(info)
                info = existing
            self.info_file.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
        self._thread = threading.Thread(target=self._server.serve_forever, name="laserbeakd-rpc", daemon=True)
        self._thread.start()
        return info

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self.publish:
            try:
                self.info_file.unlink(missing_ok=True)
            except OSError:
                pass


class DaemonClient:
    """Minimal JSON-RPC client (one connection per call keeps sessions simple; pass a session
    object via `call` on a persistent connection with `connect()`)."""

    def __init__(self, host: str, port: int, timeout: float = 30.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._fh = None
        self._next_id = 0

    @classmethod
    def from_roots(cls, roots: Roots, timeout: float = 30.0, admin: bool = False) -> DaemonClient:
        info = json.loads((roots.data_dir / "daemon.json").read_text(encoding="utf-8"))
        port = int(info["admin_port"]) if admin else int(info["port"])
        return cls(info["host"], port, timeout=timeout)

    def connect(self) -> DaemonClient:
        self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self._fh = self._sock.makefile("rwb")
        return self

    def close(self) -> None:
        try:
            if self._fh is not None:
                self._fh.close()
        finally:
            self._fh = None
            if self._sock is not None:
                self._sock.close()
            self._sock = None

    def __enter__(self) -> DaemonClient:
        return self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    def call(self, method: str, params: dict | None = None) -> Any:
        own = self._fh is None
        if own:
            self.connect()
        try:
            self._next_id += 1
            req = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}}
            assert self._fh is not None
            self._fh.write((json.dumps(req) + "\n").encode("utf-8"))
            self._fh.flush()
            line = self._fh.readline()
            if not line:
                raise ConnectionError("daemon closed the connection")
            resp = json.loads(line)
            if "error" in resp and resp["error"] is not None:
                err = resp["error"]
                raise RpcCallError(err.get("code"), err.get("message"), err.get("data"))
            return resp.get("result")
        finally:
            if own:
                self.close()


class RpcCallError(Exception):
    def __init__(self, code: int | None, message: str, data: Any = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data
