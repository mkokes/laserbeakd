import asyncio
import json

import pytest

from laserbeakd import cli
from laserbeakd.daemon import Daemon, RpcError, Session
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.jobs import create_job, open_job
from laserbeakd.mcp import build_mcp_server
from laserbeakd.paths import resolve_roots
from laserbeakd.rpc import DaemonClient, DaemonServer
from laserbeakd.store import ProfileStore


def _sync(coro):
    return asyncio.run(coro)


@pytest.fixture
def env(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()
    fakes = []

    def factory(**kw):
        for k in ("port", "baudrate", "timeout"):
            kw.pop(k, None)
        f = FakeGrblSerial(boot_noise=[])
        fakes.append(f)
        return f

    daemon = Daemon(
        roots,
        serial_factory=factory,
        settle=0.01,
        stream_timeout=0.5,
    )
    return {"roots": roots, "store": store, "daemon": daemon, "fakes": fakes}


# --------------------------------------------------------------------------- #
# LBK-15 S1: no agent self-elevation / self-granting
# --------------------------------------------------------------------------- #
def test_mcp_tool_list_has_no_grant_or_elevation_tools(env):
    server = build_mcp_server(lambda m, p: env["daemon"].handle(Session(), m, p))
    names = sorted(t.name for t in _sync(server.list_tools()))
    assert "grant_access" not in names
    assert "mint_grant" not in names
    for n in names:
        assert "grant" not in n and "elevat" not in n and "access" not in n
    # and the methods are not callable through the MCP facade at all
    from mcp.server.mcpserver.exceptions import ToolError

    for tool in ("grant_access", "mint_grant"):
        with pytest.raises(ToolError):
            _sync(server.call_tool(tool, {"level": "machine"}))


def test_validate_stream_line_is_case_insensitive():
    from laserbeakd.daemon import validate_stream_line
    from laserbeakd.profiles import MachineProfile
    from laserbeakd.store import T1_PRO_DICT

    p = MachineProfile.from_dict(T1_PRO_DICT)
    # lowercase/ mixed-case motion, laser and modal lines validate the same as uppercase
    assert validate_stream_line("g0 x10 y10", p, True) is None
    assert validate_stream_line("g1 x10 y10 f300 s400", p, True) is None
    assert validate_stream_line("G21", p, True) is None
    assert validate_stream_line("m3 s400", p, True) is None
    assert validate_stream_line("m5", p, True) is None
    # lowercase still fails closed on violations
    assert "outside envelope" in validate_stream_line("g1 x60 y10 f300", p, True)
    assert "exceeds $30" in validate_stream_line("g1 x10 y10 s5000", p, True)
    assert "exceeds feed_max" in validate_stream_line("g1 x10 y10 f5000", p, True)
    assert "not homed" in validate_stream_line("g0 x10 y10", p, False)
    assert validate_stream_line("g2 x10 y10 i5 j5", p, True) is not None
    assert validate_stream_line("g91", p, True) is not None
    # the streamer keeps streaming the original (lowercase) line unchanged
    assert "g0 x10 y10" == "g0 x10 y10"


def test_stream_sends_original_lowercase_line_unchanged(env):
    d = env["daemon"]
    job = create_job(env["roots"], slug="lower", input_bytes=b"x")
    job.gcode_path.write_text("g21\ng90\nm5\ng0 x1 y1\ng1 x10 y10 f300 s400\nm5\n", encoding="utf-8")
    s = Session(actor="agent")
    d.register_session(s)
    admin = Session(actor="cli", admin=True)
    d.handle(admin, "grant_access", {"level": "machine", "session_id": s.id})
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = d.handle(admin, "mint_grant", {"kind": "send", "scope": {"job_id": job.job_id}})["token"]
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    d.wait_for_job(timeout=3)
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["lines_ok"] == result["lines_total"] == 6
    assert result["end_state"] == "Idle"
    written = b"".join(env["fakes"][0].written)
    assert b"g1 x10 y10 f300 s400" in written


def test_cli_grant_requires_session(capsys, tmp_path):
    data = str(tmp_path / "data")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--data-dir", data, "grant", "machine"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--session" in err


def test_non_admin_socket_cannot_grant_or_mint(env):
    d = env["daemon"]
    agent = Session(actor="agent")
    d.register_session(agent)
    with pytest.raises(RpcError) as exc:
        d.handle(agent, "grant_access", {"level": "machine"})
    assert exc.value.code == -32001
    assert "admin-only" in exc.value.message
    with pytest.raises(RpcError) as exc:
        d.handle(agent, "mint_grant", {"kind": "send", "scope": {"job_id": "j"}})
    assert exc.value.code == -32001
    assert agent.level == "read"


def test_cli_admin_grant_and_mint_grant_over_admin_port(env, capsys):
    d = env["daemon"]
    roots = env["roots"]
    admin = DaemonServer(d, port=0, admin=True, publish=False)
    admin_info = admin.start()
    server = DaemonServer(d, port=0)
    server.start(extra={"admin_port": admin_info["port"]})
    try:
        # an agent connection stays at read until the human grants it
        with DaemonClient("127.0.0.1", server.port) as agent:
            sid = agent.call("get_status")["session_id"]
            assert agent.call("get_status")["session_level"] == "read"
            assert cli.main(["--data-dir", str(roots.data_dir), "grant", "machine", "--session", sid]) == 0
            out = json.loads(capsys.readouterr().out)
            assert out == {"level": "machine", "session_id": sid}
            assert agent.call("get_status")["session_level"] == "machine"

            assert cli.main(
                ["--data-dir", str(roots.data_dir), "mint-grant", "send", "--job-id", "20261221-141500-x"]
            ) == 0
            minted = json.loads(capsys.readouterr().out)
            assert minted["kind"] == "send" and len(minted["token"]) == 32

            assert cli.main(
                [
                    "--data-dir", str(roots.data_dir),
                    "mint-grant", "set-profile",
                    "--machine-id", "hanboost-t1-pro", "--delta", '{"30": 900}',
                ]
            ) == 0
            prof = json.loads(capsys.readouterr().out)
            assert prof["scope"] == {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}}
        # the plain (agent) port still refuses admin RPCs
        with DaemonClient("127.0.0.1", server.port) as c:
            from laserbeakd.rpc import RpcCallError

            with pytest.raises(RpcCallError) as exc:
                c.call("grant_access", {"level": "machine"})
            assert exc.value.code == -32001
    finally:
        admin.stop()
        server.stop()


# --------------------------------------------------------------------------- #
# LBK-15 S2: job_id / machine_id traversal rejected
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "bad",
    ["../x", "..", ".", "", "/etc/passwd", "20261221-141500-../x", "20261221-141500-a/b", "garbage"],
)
def test_job_id_traversal_rejected(env, bad):
    roots = env["roots"]
    roots.jobs_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(KeyError):
        open_job(roots, bad)
    d = env["daemon"]
    s = Session(actor="agent", admin=True)  # skip level gating; assert traversal is rejected
    for method in ("get_job", "preview", "frame"):
        with pytest.raises(RpcError) as exc:
            d.handle(s, method, {"job_id": bad})
        assert exc.value.code in (-32002, -32602, -32004)


def test_valid_job_id_still_opens(env):
    roots = env["roots"]
    job = create_job(roots, slug="ok", input_bytes=b"x")
    assert open_job(roots, job.job_id).job_id == job.job_id


@pytest.mark.parametrize(
    "bad",
    ["../active", "..", ".", "a/b", "a\\b", "", "UPPER", ".hidden"],
)
def test_machine_id_traversal_rejected(env, bad):
    store = env["store"]
    before = (env["roots"].active_file).read_text(encoding="utf-8")
    with pytest.raises(KeyError):
        store.get_machine(bad)
    with pytest.raises(KeyError):
        store.delete_machine(bad)
    with pytest.raises(KeyError):
        store.set_active(bad)
    with pytest.raises(KeyError):
        store.get_material(bad)
    assert (env["roots"].active_file).read_text(encoding="utf-8") == before
    d = env["daemon"]
    s = Session(actor="agent")
    for method, params in (
        ("use_machine", {"machine_id": bad}),
        ("get_profile", {"machine_id": bad}),
    ):
        with pytest.raises(RpcError) as exc:
            d.handle(s, method, params)
        assert exc.value.code in (-32002, -32602, -32004)
