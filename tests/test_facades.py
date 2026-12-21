import asyncio
import json
import sys
import urllib.error
import urllib.request

import pytest

from laserbeakd import cli
from laserbeakd.daemon import Daemon, Session
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.http_api import HttpApiServer, http_enabled, set_http_enabled
from laserbeakd.mcp import TOOL_DESCRIPTIONS, build_mcp_server
from laserbeakd.mcp import main as mcp_main
from laserbeakd.paths import resolve_roots
from laserbeakd.rpc import DaemonClient, DaemonServer
from laserbeakd.store import ProfileStore

SVG_RECT = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10">'
    '<rect x="0" y="0" width="20" height="10"/></svg>'
)

EXPECTED_TOOLS = sorted(
    [
        "get_status",
        "get_job",
        "list_jobs",
        "detect_device",
        "probe",
        "list_machines",
        "use_machine",
        "get_profile",
        "preview",
        "abort",
        "prepare_job",
        "set_profile",
        "attach",
        "home",
        "frame",
        "send",
    ]
)


def _sync(coro):
    return asyncio.run(coro)


class FakeDaemonEnv:
    """In-process daemon + fake serial; rpc_call preserves one session (like MCP/HTTP would)."""

    def __init__(self, tmp_path):
        self.roots = resolve_roots(data_dir=tmp_path).ensure()
        store = ProfileStore(self.roots)
        store.seed_defaults()
        self.fakes = []

        def factory(**kw):
            kw.pop("port", None)
            kw.pop("baudrate", None)
            kw.pop("timeout", None)
            f = FakeGrblSerial(boot_noise=[])
            self.fakes.append(f)
            return f

        self.daemon = Daemon(self.roots, serial_factory=factory, settle=0.01, stream_timeout=0.5)
        self.session = Session(actor="agent")
        self.daemon.register_session(self.session)
        self.admin = Session(actor="cli", admin=True)

    def rpc_call(self, method, params):
        return self.daemon.handle(self.session, method, params)

    def elevate(self, level, session=None):
        """Human admin path: elevate a session via the admin channel."""
        target = session or self.session
        return self.daemon.handle(
            self.admin, "grant_access", {"level": level, "session_id": target.id}
        )

    def mint(self, kind, scope):
        return self.daemon.handle(
            self.admin, "mint_grant", {"kind": kind, "scope": scope}
        )["token"]


# --------------------------------------------------------------------------- #
# MCP facade
# --------------------------------------------------------------------------- #
def test_mcp_tool_list_snapshot(tmp_path):
    env = FakeDaemonEnv(tmp_path)
    server = build_mcp_server(env.rpc_call)
    tools = _sync(server.list_tools())
    names = sorted(t.name for t in tools)
    assert names == EXPECTED_TOOLS
    for t in tools:
        assert t.description and len(t.description) > 20
        assert t.input_schema.get("type") == "object"
        assert t.name in TOOL_DESCRIPTIONS
    # forbidden fire tools never appear
    assert not any("fire" in n or "laser_on" in n or "jog" in n for n in names)


def test_mcp_tool_call_roundtrip_in_memory(tmp_path):
    env = FakeDaemonEnv(tmp_path)
    src = tmp_path / "logo.svg"
    src.write_text(SVG_RECT, encoding="utf-8")
    server = build_mcp_server(env.rpc_call)

    def call(name, args=None):
        res = _sync(server.call_tool(name, args or {}))
        if getattr(res, "is_error", False):
            raise AssertionError(f"tool {name} errored: {res}")
        sc = getattr(res, "structured_content", None)
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        if sc is not None:
            return sc
        return json.loads(res.content[0].text)

    st = call("get_status")
    assert st["state"] == "idle" and st["machine_id"] == "hanboost-t1-pro"
    assert call("list_machines")["machines"][0]["id"] == "hanboost-t1-pro"
    assert call("get_profile")["machine"]["id"] == "hanboost-t1-pro"
    assert isinstance(call("detect_device")["ports"], list)

    # the agent cannot self-elevate or mint grants through MCP
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError):
        call("grant_access", {"level": "machine"})
    with pytest.raises(ToolError):
        call("mint_grant", {"kind": "send", "scope": {"job_id": "x"}})

    # design: human grants the level out-of-band (admin channel), then prepare + preview
    assert env.elevate("design")["level"] == "design"
    prep = call("prepare_job", {"source": str(src), "material": "wood", "thickness_mm": 3.0})
    job_id = prep["job_id"]
    assert prep["chosen_preset_id"] == "wood" and prep["armed"]["state"] == "armed"
    prev = call("preview", {"job_id": job_id})
    assert prev["preview_exists"] is True and prev["inside_bed"] is True
    assert call("get_job", {"job_id": job_id})["lines_total"] == prep["line_count"]

    # machine: human grants machine level + mints send token out-of-band
    assert env.elevate("machine")["level"] == "machine"
    assert call("attach", {"port": "FAKE0"})["attached"] is True
    assert call("home")["homed"] is True
    tok = env.mint("send", {"job_id": job_id})
    started = call("send", {"job_id": job_id, "token": tok})
    env.daemon.wait_for_job(timeout=5)
    assert started["started"] is True
    st = call("get_status")
    assert st["state"] == "idle"
    assert st["last_job"]["job_id"] == job_id and st["last_job"]["lines_ok"] == prep["line_count"]
    # abort tool works
    assert call("abort")["aborted"] is True


def test_mcp_level_gate_surfaces_error(tmp_path):
    from mcp.server.mcpserver.exceptions import ToolError

    env = FakeDaemonEnv(tmp_path)
    server = build_mcp_server(env.rpc_call)
    with pytest.raises(ToolError):
        _sync(server.call_tool("home", {}))


def test_mcp_main_is_stdio_entrypoint():
    import inspect

    assert callable(mcp_main)
    assert inspect.signature(mcp_main).parameters


# --------------------------------------------------------------------------- #
# HTTP facade
# --------------------------------------------------------------------------- #
def _http(port, path, payload=None, headers=None, timeout=5):
    url = f"http://127.0.0.1:{port}{path}"
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_http_facade_loopback_only_and_roundtrip(tmp_path):
    env = FakeDaemonEnv(tmp_path)
    with pytest.raises(ValueError):
        HttpApiServer(env.daemon, host="0.0.0.0", port=0)
    with pytest.raises(ValueError):
        HttpApiServer(env.daemon, host="192.168.1.10", port=0)
    server = HttpApiServer(env.daemon, host="127.0.0.1", port=0)
    info = server.start()
    assert info["host"] == "127.0.0.1" and info["port"] > 0
    assert server._server.server_address[0] == "127.0.0.1"
    try:
        code, health = _http(info["port"], "/health")
        assert code == 200 and health["ok"] is True
        code, resp = _http(
            info["port"], "/rpc", {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
        )
        assert resp["result"]["pong"] is True
        _, resp = _http(
            info["port"], "/rpc", {"jsonrpc": "2.0", "id": 2, "method": "get_status", "params": {}}
        )
        assert resp["result"]["state"] == "idle"
        # per-client sessions: header key selects a persistent session, no header = ephemeral read
        hdr_a = {"X-Laserbeak-Session": "client-a"}
        hdr_b = {"X-Laserbeak-Session": "client-b"}
        _, resp = _http(
            info["port"], "/rpc",
            {"jsonrpc": "2.0", "id": 3, "method": "get_status", "params": {}}, headers=hdr_a,
        )
        sid_a = resp["result"]["session_id"]
        assert resp["result"]["session_level"] == "read"
        # the HTTP facade cannot self-elevate: grant_access is admin-only
        _, resp = _http(
            info["port"], "/rpc",
            {"jsonrpc": "2.0", "id": 4, "method": "grant_access", "params": {"level": "design"}},
            headers=hdr_a,
        )
        assert resp["error"]["code"] == -32001
        # human admin elevates client A's session out-of-band; client B stays read
        session_a = server._sessions["client-a"]
        assert session_a.id == sid_a
        env.elevate("design", session=session_a)
        src = tmp_path / "logo.svg"
        src.write_text(SVG_RECT, encoding="utf-8")
        prep_req = {
            "jsonrpc": "2.0", "id": 5, "method": "prepare_job",
            "params": {"source": str(src), "material": "wood", "thickness_mm": 3.0},
        }
        _, resp_b = _http(info["port"], "/rpc", prep_req, headers=hdr_b)
        assert resp_b["error"]["code"] == -32001  # other client not elevated
        _, resp = _http(info["port"], "/rpc", prep_req, headers=hdr_a)
        assert resp["result"]["chosen_preset_id"] == "wood"
        # requests without a session header get a throw-away read session
        _, resp = _http(
            info["port"], "/rpc",
            {"jsonrpc": "2.0", "id": 6, "method": "get_status", "params": {}},
        )
        assert resp["result"]["session_level"] == "read"
        assert resp["result"]["session_id"] not in {s.id for s in server._sessions.values()}
        # error path is a JSON-RPC error object
        _, resp = _http(
            info["port"], "/rpc", {"jsonrpc": "2.0", "id": 7, "method": "get_job", "params": {"job_id": "nope"}}
        )
        assert resp["error"]["code"] == -32002
    finally:
        server.stop()


def test_http_disabled_unless_enabled_in_config(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()
    assert http_enabled(roots) is False
    set_http_enabled(roots, True)
    assert http_enabled(roots) is True
    assert store.get_active_machine_id() == "hanboost-t1-pro"  # preserved
    set_http_enabled(roots, False)
    assert http_enabled(roots) is False


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_cli_seed_devices_profile_jobs(tmp_path, capsys):
    data = str(tmp_path / "data")
    assert cli.main(["--data-dir", data, "seed"]) == 0
    capsys.readouterr()

    assert cli.main(["--data-dir", data, "devices"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "ports" in out

    assert cli.main(["--data-dir", data, "profile", "show"]) == 0
    prof = json.loads(capsys.readouterr().out)
    assert prof["machine"]["id"] == "hanboost-t1-pro"
    assert [m["id"] for m in prof["materials"]] == ["wood"]

    assert cli.main(["--data-dir", data, "jobs", "list"]) == 0
    assert json.loads(capsys.readouterr().out) == {"jobs": []}

    roots = resolve_roots(data_dir=data)
    from datetime import datetime, timedelta

    from laserbeakd.jobs import create_job

    roots.ensure()
    create_job(roots, slug="old", now=datetime.now() - timedelta(days=30), input_bytes=b"x")
    create_job(roots, slug="new", now=datetime.now(), input_bytes=b"y")
    assert cli.main(["--data-dir", data, "jobs", "purge", "--older-than", "7"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1 and "old" in out["purged"][0]
    assert cli.main(["--data-dir", data, "jobs", "list"]) == 0
    assert len(json.loads(capsys.readouterr().out)["jobs"]) == 1


def test_cli_status_without_daemon_fails_cleanly(tmp_path, capsys):
    assert cli.main(["--data-dir", str(tmp_path / "none"), "status"]) == 1
    err = capsys.readouterr().err
    assert "daemon not reachable" in err


def test_cli_status_against_running_daemon(tmp_path, capsys):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()
    daemon = Daemon(roots, serial_factory=lambda **kw: FakeGrblSerial(boot_noise=[]), settle=0.01)
    server = DaemonServer(daemon, port=0)
    server.start()
    try:
        assert cli.main(["--data-dir", str(tmp_path), "status"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["state"] == "idle" and out["machine_id"] == "hanboost-t1-pro"
        # client helper agrees
        with DaemonClient.from_roots(roots, timeout=5) as c:
            assert c.call("ping")["pong"] is True
    finally:
        server.stop()


def test_readme_documents_hermes_mcp_add():
    from pathlib import Path

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    assert "hermes mcp add laserbeak -- python -m laserbeakd.mcp" in readme
    assert "hermes mcp add laserbeak -- .venv/Scripts/python -m laserbeakd.mcp" in readme
    assert "hermes mcp add laserbeak -- .venv/bin/python -m laserbeakd.mcp" in readme


# --------------------------------------------------------------------------- #
# LBK-12: abrupt client reset must not raise / print traceback
# --------------------------------------------------------------------------- #
def test_rpc_abrupt_reset_handled_cleanly(tmp_path, monkeypatch):
    import socket
    import struct
    import time

    import laserbeakd.rpc as rpc_mod

    env = FakeDaemonEnv(tmp_path)
    ended: list[tuple[str, str]] = []
    orig_end = env.daemon.end_session

    def spy_end(session):
        before = session.level
        orig_end(session)
        ended.append((before, session.level))

    env.daemon.end_session = spy_end
    app_errors: list[str] = []
    monkeypatch.setattr(
        rpc_mod._ThreadingServer,
        "handle_error",
        lambda self, request, client_address: app_errors.append(repr(sys.exc_info()[1])),
        raising=False,
    )

    admin_server = DaemonServer(env.daemon, port=0, admin=True, publish=False)
    admin_info = admin_server.start()
    server = DaemonServer(env.daemon, port=0)
    info = server.start(extra={"admin_port": admin_info["port"]})
    try:
        # admin client elevates to machine, then dies abruptly with a TCP RST (SO_LINGER 0)
        sock = socket.create_connection(("127.0.0.1", admin_info["port"]), timeout=5)
        fh = sock.makefile("rwb")
        req = {"jsonrpc": "2.0", "id": 1, "method": "grant_access", "params": {"level": "machine"}}
        fh.write((json.dumps(req) + "\n").encode())
        fh.flush()
        resp = json.loads(fh.readline())
        assert resp["result"]["level"] == "machine"
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        fh.close()
        sock.close()  # RST, not FIN

        deadline = time.time() + 3
        while time.time() < deadline and not ended:
            time.sleep(0.02)
        assert ended, "server did not run end_session on abrupt reset"
        assert ended[0] == ("machine", "read")  # elevated level dropped cleanly
        assert app_errors == [], f"unhandled handler error: {app_errors}"

        # server still healthy for a new client (no traceback in server thread)
        with DaemonClient("127.0.0.1", info["port"], timeout=5) as c:
            assert c.call("ping")["pong"] is True
    finally:
        admin_server.stop()
        server.stop()


def test_end_session_triggers_watchdog_for_controlling_client(tmp_path):
    env = FakeDaemonEnv(tmp_path)
    d = env.daemon
    s = Session(actor="rpc", level="machine", granted_at=123.0)
    d._job_controller = s.id
    d._set_state("streaming")
    reasons: list[str] = []
    orig = d._trigger_watchdog
    d._trigger_watchdog = lambda reason: reasons.append(reason)
    d.end_session(s)
    d._trigger_watchdog = orig
    assert reasons == ["client_disconnected"]
    assert s.level == "read" and s.granted_at == 0.0
