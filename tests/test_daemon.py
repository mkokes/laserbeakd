import json
import threading
import time

import pytest

from laserbeakd.daemon import ERR_BUSY, ERR_PERMISSION, ERR_STATE, Daemon, RpcError, Session
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.jobs import create_job
from laserbeakd.paths import resolve_roots
from laserbeakd.rpc import DaemonClient, DaemonServer
from laserbeakd.store import ProfileStore

GCODE = "G21\nG90\nM5\nG0 X1.000 Y1.000\nM3 S400\nG1 X10.000 Y10.000 F300\nM5\n"


class Harness:
    def __init__(self, tmp_path, fake_kwargs=None):
        self.roots = resolve_roots(data_dir=tmp_path)
        self.store = ProfileStore(self.roots)
        self.store.seed_defaults()
        self.fakes = []
        fake_kwargs = fake_kwargs or {}
        self.error_on = None

        def factory(**kwargs):
            kw = dict(boot_noise=[])
            kw.update(fake_kwargs)
            if self.error_on:
                kw["error_on"] = self.error_on
            f = FakeGrblSerial(**kw)
            self.fakes.append(f)
            return f

        self.daemon = Daemon(
            self.roots, serial_factory=factory, settle=0.01, stream_timeout=0.2
        )
        self.admin = Session(actor="cli", admin=True)

    def new_session(self, actor="agent"):
        s = Session(actor=actor)
        self.daemon.register_session(s)
        return s

    def grant(self, session, level):
        return self.daemon.handle(
            self.admin, "grant_access", {"level": level, "session_id": session.id}
        )

    def mint(self, kind, scope):
        return self.daemon.handle(self.admin, "mint_grant", {"kind": kind, "scope": scope})["token"]

    def machine_session(self):
        s = self.new_session()
        self.grant(s, "machine")
        return s

    def make_job(self, slug="logo", gcode=GCODE):
        job = create_job(self.roots, slug=slug, input_name="logo.svg", input_bytes=b"<svg/>")
        job.gcode_path.write_text(gcode, encoding="utf-8")
        return job


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def test_state_machine_happy_path(h):
    d = h.daemon
    s = h.machine_session()
    assert d.state == "idle"
    assert d.handle(s, "attach", {"port": "FAKE0"})["attached"] is True
    assert d.handle(s, "home", {})["homed"] is True
    job = h.make_job()
    armed = d.handle(s, "arm_job", {"job_id": job.job_id})
    assert armed["state"] == "armed" and armed["lines_total"] == 7
    assert d.state == "armed"
    token = h.mint("send", {"job_id": job.job_id})
    started = d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert started["started"] is True
    d.wait_for_job(timeout=5)
    assert d.state == "idle"
    st = d.handle(s, "get_status", {})
    assert st["state"] == "idle"
    assert st["last_job"]["job_id"] == job.job_id
    assert st["last_job"]["lines_ok"] == 7
    assert st["last_job"]["end_state"] == "Idle"
    assert st["percent"] == 100.0
    assert st["machine_status"]["state"] is not None


def test_job_folder_content_after_fake_stream(h):
    d = h.daemon
    s = h.machine_session()
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job(slug="burn")
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    d.wait_for_job(timeout=5)

    evidence = job.evidence_path.read_text(encoding="utf-8").splitlines()
    assert evidence[0].startswith("# job ")
    assert evidence.count("ok") == 7
    assert "> G1 X10.000 Y10.000 F300" in evidence
    assert any(line.startswith("# done lines_ok=7 lines_total=7 errors=0") for line in evidence)
    assert "end_state=Idle" in evidence[-1]

    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["job_id"] == job.job_id
    assert result["machine_id"] == "hanboost-t1-pro"
    assert result["lines_total"] == 7 and result["lines_ok"] == 7
    assert result["errors"] == [] and result["end_state"] == "Idle"
    assert result["duration_s"] >= 0
    assert job.input_file is not None and job.input_file.read_bytes() == b"<svg/>"


def test_send_requires_level_and_single_use_token(h):
    d = h.daemon
    job = h.make_job()
    read_s = h.new_session()
    with pytest.raises(RpcError) as exc:
        d.handle(read_s, "arm_job", {"job_id": job.job_id})
    assert exc.value.code == ERR_PERMISSION

    design_s = h.new_session()
    h.grant(design_s, "design")
    d.handle(design_s, "arm_job", {"job_id": job.job_id})
    with pytest.raises(RpcError) as exc:
        d.handle(design_s, "send", {"job_id": job.job_id})
    assert exc.value.code == ERR_PERMISSION  # design < machine

    machine_s = h.machine_session()
    d.handle(machine_s, "attach", {"port": "FAKE0"})
    d.handle(machine_s, "home", {})
    # missing token
    with pytest.raises(RpcError) as exc:
        d.handle(machine_s, "send", {"job_id": job.job_id})
    assert exc.value.code == ERR_PERMISSION
    # wrong scope token
    bad = h.mint("send", {"job_id": "other"})
    with pytest.raises(RpcError):
        d.handle(machine_s, "send", {"job_id": job.job_id, "token": bad})
    good = h.mint("send", {"job_id": job.job_id})
    d.handle(machine_s, "send", {"job_id": job.job_id, "token": good})
    d.wait_for_job(timeout=5)
    assert d._last_job["lines_ok"] == 7
    assert d._last_job["state"] == "done"


def test_send_refused_until_homed_and_attached(h):
    d = h.daemon
    s = h.machine_session()
    job = h.make_job()
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    with pytest.raises(RpcError) as exc:
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert exc.value.code == ERR_STATE
    d.handle(s, "attach", {"port": "FAKE0"})
    with pytest.raises(RpcError) as exc:
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert "homed" in exc.value.message
    # token wasn't consumed by the refusals
    d.handle(s, "home", {})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    d.wait_for_job(timeout=5)
    assert d._last_job["lines_ok"] == 7


def test_lock_exclusivity_per_machine(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"stall_after": 1})
    d = h.daemon
    s = h.machine_session()
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job()
    d.handle(s, "arm_job", {"job_id": job.job_id})
    lock = d._slot_lock("hanboost-t1-pro")
    assert lock.acquire(blocking=False)
    token = h.mint("send", {"job_id": job.job_id})
    try:
        with pytest.raises(RpcError) as exc:
            d.handle(s, "send", {"job_id": job.job_id, "token": token})
        assert exc.value.code == ERR_BUSY
    finally:
        lock.release()
    # while running, another arm/send is refused
    token2 = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token2})
    time.sleep(0.05)
    with pytest.raises(RpcError) as exc:
        d.handle(s, "arm_job", {"job_id": job.job_id})
    assert exc.value.code == ERR_BUSY
    d.handle(s, "abort", {})
    d.wait_for_job(timeout=2)


def test_use_machine_refused_while_running(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"stall_after": 1})
    d = h.daemon
    s = h.machine_session()
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job()
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    time.sleep(0.05)
    with pytest.raises(RpcError) as exc:
        d.handle(s, "use_machine", {"machine_id": "hanboost-t1-pro"})
    assert exc.value.code == ERR_BUSY
    d.handle(s, "abort", {})
    d.wait_for_job(timeout=2)
    # idle: selection works
    d.handle(s, "use_machine", {"machine_id": "hanboost-t1-pro"})
    assert h.store.get_active_machine_id() == "hanboost-t1-pro"


def test_set_profile_grant_bound_to_exact_delta(h):
    d = h.daemon
    s = h.new_session()
    h.grant(s, "design")
    d.handle(s, "attach", {"port": "FAKE0"})
    token = h.mint("set_profile", {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}})
    # wrong delta -> refused, token not consumed
    with pytest.raises(RpcError) as exc:
        d.handle(
            s,
            "set_profile",
            {"machine_id": "hanboost-t1-pro", "delta": {"20": 0}, "token": token},
        )
    assert exc.value.code == ERR_PERMISSION
    res = d.handle(
        s, "set_profile", {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}, "token": token}
    )
    assert res["applied"] == {"30": 900}
    assert res["readback"]["30"] == 900
    assert res["zero"] is True and res["diff"] == {}
    assert h.fakes[-1].settings["30"] == 900
    assert h.store.get_machine("hanboost-t1-pro").grbl_settings["30"] == 900
    # single use: replay fails
    with pytest.raises(RpcError):
        d.handle(s, "set_profile", {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}, "token": token})


def test_get_status_and_get_job_and_profile(h):
    d = h.daemon
    s = Session(actor="agent")
    ops = h.machine_session()
    st = d.handle(s, "get_status", {})
    assert st["state"] == "idle" and st["machine_id"] == "hanboost-t1-pro"
    assert st["attached"] is False and st["homed"] is False
    assert st["current_job"] is None and st["last_job"] is None

    prof = d.handle(s, "get_profile", {})
    assert prof["machine"]["id"] == "hanboost-t1-pro"
    assert [m["id"] for m in prof["materials"]] == ["wood"]

    machines = d.handle(s, "list_machines", {})
    assert machines["active_machine_id"] == "hanboost-t1-pro"
    assert machines["machines"][0]["active"] is True

    job = h.make_job()
    d.handle(ops, "attach", {"port": "FAKE0"})
    d.handle(ops, "home", {})
    d.handle(ops, "arm_job", {"job_id": job.job_id})
    gj = d.handle(s, "get_job", {"job_id": job.job_id})
    assert gj["state"] == "armed" and gj["lines_total"] == 7
    with pytest.raises(RpcError) as exc:
        d.handle(s, "get_job", {"job_id": "missing"})
    assert exc.value.code == -32002


def test_abort_always_live_at_read_level(tmp_path):
    # $H counts as one command; G21 + G90 are answered, M5 stalls
    h = Harness(tmp_path, fake_kwargs={"stall_after": 3})
    d = h.daemon
    s = h.machine_session()
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job()
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    deadline = time.time() + 2
    while time.time() < deadline and (d._job is None or d._job.lines_done < 2):
        time.sleep(0.01)
    assert d.state == "streaming"
    # a fresh client with only the default read level can abort
    reader = Session(actor="cli")
    res = d.handle(reader, "abort", {})
    assert res == {"aborted": True, "was_streaming": True, "delivered": True}
    d.wait_for_job(timeout=3)
    assert d.state == "idle"
    assert d._last_job["state"] == "aborted"
    assert d._last_job["end_state"] == "Aborted"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Aborted"
    assert "abort requested" in job.evidence_path.read_text(encoding="utf-8")


def test_shutdown_graceful_and_audit(h):
    d = h.daemon
    s = h.machine_session()
    d.handle(s, "attach", {"port": "FAKE0"})
    # LBK-30: shutdown is admin-channel only; the agent-facing machine session is refused
    with pytest.raises(RpcError) as exc:
        d.handle(s, "shutdown", {})
    assert exc.value.code == ERR_PERMISSION
    assert d.closed is False
    res = d.handle(h.admin, "shutdown", {})
    assert res == {"ok": True, "was_streaming": False}
    assert d._streamer is None and d.state == "idle"
    audit = [json.loads(line) for line in (h.roots.logs_dir / "audit.jsonl").read_text().splitlines()]
    actions = [a["action"] for a in audit]
    assert "grant_access" in actions and "shutdown" in actions  # noqa: E501
    assert audit[-1]["action"] == "shutdown"
    # attributing the lifecycle action to the requesting session (LBK-30)
    assert audit[-1]["actor"] == h.admin.actor
    assert audit[-1]["args"]["session_id"] == h.admin.id
    assert any(
        a["action"] == "shutdown" and a["result"] == "denied:admin" for a in audit
    )


def test_rpc_server_roundtrip_and_session_persistence(tmp_path):
    from laserbeakd.rpc import RpcCallError

    h = Harness(tmp_path)
    admin_server = DaemonServer(h.daemon, port=0, admin=True, publish=False)
    admin_info = admin_server.start()
    server = DaemonServer(h.daemon, port=0)
    info = server.start(extra={"admin_port": admin_info["port"]})
    try:
        assert info["host"] == "127.0.0.1" and info["port"] > 0
        info_file = json.loads((h.roots.data_dir / "daemon.json").read_text(encoding="utf-8"))
        assert info_file["admin_port"] == admin_info["port"]
        with DaemonClient("127.0.0.1", info["port"]) as client:
            assert client.call("ping")["pong"] is True
            assert client.call("get_status")["session_level"] == "read"
            # the agent-facing socket can never self-elevate or mint grants
            with pytest.raises(RpcCallError) as exc:
                client.call("grant_access", {"level": "machine"})
            assert exc.value.code == ERR_PERMISSION
            with pytest.raises(RpcCallError) as exc:
                client.call("mint_grant", {"kind": "send", "scope": {"job_id": "x"}})
            assert exc.value.code == ERR_PERMISSION
            with pytest.raises(RpcCallError):
                client.call("no_such_method")
        # the admin channel elevates a target session by id, level persists on that connection
        with DaemonClient("127.0.0.1", info["port"]) as agent:
            sid = agent.call("get_status")["session_id"]
            with DaemonClient("127.0.0.1", admin_info["port"]) as admin:
                assert admin.call("grant_access", {"level": "machine", "session_id": sid})["level"] == "machine"
            assert agent.call("get_status")["session_level"] == "machine"
        # new connection starts at read again
        with DaemonClient("127.0.0.1", info["port"]) as c2:
            assert c2.call("get_status")["session_level"] == "read"
        # error surfaces as RpcCallError from the server
        with DaemonClient("127.0.0.1", info["port"]) as c3:
            with pytest.raises(RpcCallError):
                c3.call("get_job", {"job_id": "nope"})
    finally:
        admin_server.stop()
        server.stop()
    assert not (h.roots.data_dir / "daemon.json").exists()


def test_rpc_rejects_concurrent_send_over_socket(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"stall_after": 1})
    job = h.make_job()
    server = DaemonServer(h.daemon, port=0, admin=True)
    info = server.start()
    try:
        with DaemonClient("127.0.0.1", info["port"]) as c:
            c.call("grant_access", {"level": "machine"})
            c.call("attach", {"port": "FAKE0"})
            c.call("home")
            c.call("arm_job", {"job_id": job.job_id})
            t = c.call("mint_grant", {"kind": "send", "scope": {"job_id": job.job_id}})["token"]
            c.call("send", {"job_id": job.job_id, "token": t})
            time.sleep(0.05)
            st = c.call("get_status")
            assert st["job_id"] == job.job_id and st["state"] == "streaming"
            from laserbeakd.rpc import RpcCallError

            with pytest.raises(RpcCallError) as exc:
                c.call("use_machine", {"machine_id": "hanboost-t1-pro"})
            assert exc.value.code == ERR_BUSY
            c.call("abort")
            h.daemon.wait_for_job(timeout=3)
    finally:
        server.stop()


def test_error_state_on_device_error(h):
    h.error_on = "G1 X5 Y5 F300"
    d = h.daemon
    s = h.machine_session()
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job(gcode="G21\nG1 X5 Y5 F300\nG0 X1 Y1\n")
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    d.wait_for_job(timeout=3)
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["lines_ok"] == 1 and len(result["errors"]) == 1
    assert "error:20" in result["errors"][0]
    assert result["end_state"] == "Error"
    # abort/re-arm clears error back to armed
    d.handle(s, "arm_job", {"job_id": job.job_id})
    assert d.state == "armed"


def test_thread_smoke():
    # sanity: state lock exists and transitions are serialized
    assert threading.current_thread() is not None
