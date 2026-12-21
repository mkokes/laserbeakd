import json
import time

import pytest

from laserbeakd.daemon import (
    ALWAYS_ALLOWED,
    FORBIDDEN_TOOL_NAMES,
    TOOL_LEVELS,
    AuditChain,
    Daemon,
    RpcError,
    Session,
    TokenStore,
    validate_stream_line,
    verify_audit_chain,
)
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.jobs import create_job
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT, ProfileStore

GCODE = "G21\nG90\nM5\nG0 X1.000 Y1.000\nM3 S400\nG1 X10.000 Y10.000 F300\nM5\n"


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class Harness:
    def __init__(self, tmp_path, fake_kwargs=None, **daemon_kwargs):
        self.roots = resolve_roots(data_dir=tmp_path)
        self.store = ProfileStore(self.roots)
        self.store.seed_defaults()
        self.fakes = []
        self.fake_kwargs = fake_kwargs or {}

        def factory(**kw):
            kw2 = dict(boot_noise=[])
            kw2.update(self.fake_kwargs)
            f = FakeGrblSerial(**kw2)
            self.fakes.append(f)
            return f

        daemon_kwargs.setdefault("stream_timeout", 0.2)
        self.daemon = Daemon(
            self.roots,
            serial_factory=factory,
            settle=0.01,
            **daemon_kwargs,
        )

    def session(self, level="read", actor="agent"):
        s = Session(actor=actor)
        if level != "read":
            self.daemon.rpc_grant_access(s, {"level": level})
        return s

    def make_job(self, gcode=GCODE, slug="job"):
        job = create_job(self.roots, slug=slug, input_name="in.svg", input_bytes=b"<svg/>")
        job.gcode_path.write_text(gcode, encoding="utf-8")
        return job

    def start_stream(self, gcode=GCODE, job=None, **send_kw):
        d = self.daemon
        s = self.session("machine")
        d.handle(s, "attach", {"port": "FAKE0"})
        d.handle(s, "home", {})
        job = job or self.make_job(gcode)
        d.handle(s, "arm_job", {"job_id": job.job_id})
        token = d.handle(s, "mint_grant", {"kind": "send", "scope": {"job_id": job.job_id}})["token"]
        d.handle(s, "send", {"job_id": job.job_id, "token": token, **send_kw})
        return d, s, job


# --------------------------------------------------------------------------- #
# tool surface & fire-never-standalone
# --------------------------------------------------------------------------- #
def test_every_rpc_is_level_mapped_and_no_fire_tool():
    rpc_methods = {n[4:] for n in dir(Daemon) if n.startswith("rpc_")}
    assert rpc_methods, "expected rpc_* methods"
    assert rpc_methods <= set(TOOL_LEVELS), f"unmapped RPCs: {rpc_methods - set(TOOL_LEVELS)}"
    assert "abort" in ALWAYS_ALLOWED and TOOL_LEVELS.get("abort", "read") == "read"
    lowered = {m.lower() for m in rpc_methods}
    for bad in FORBIDDEN_TOOL_NAMES:
        assert not any(bad in name for name in lowered), f"forbidden tool {bad} exposed"


def test_access_levels_enforced_per_tool(tmp_path):
    h = Harness(tmp_path)
    d = h.daemon
    read_s = h.session("read")
    with pytest.raises(RpcError) as exc:
        d.handle(read_s, "arm_job", {"job_id": "x"})
    assert exc.value.code == -32001
    design_s = h.session("design")
    with pytest.raises(RpcError) as exc:
        d.handle(design_s, "send", {"job_id": "x"})
    assert exc.value.code == -32001
    with pytest.raises(RpcError) as exc:
        d.handle(design_s, "home", {})
    assert exc.value.code == -32001
    # read-level tools still work
    assert d.handle(read_s, "get_status", {})["session_level"] == "read"
    # abort works at every level, in idle/error/armed states
    for level in ("read", "design", "machine"):
        res = d.handle(h.session(level), "abort", {})
        assert res["aborted"] is True


def test_machine_level_expires_on_idle_timeout(tmp_path):
    clock = Clock()
    h = Harness(tmp_path, clock=clock, session_idle_timeout=60.0)
    d = h.daemon
    s = Session(actor="agent", granted_at=clock())
    d.handle(s, "grant_access", {"level": "machine"})
    d.handle(s, "abort", {})
    clock.advance(61.0)
    with pytest.raises(RpcError) as exc:
        d.handle(s, "home", {})
    assert exc.value.code == -32001
    assert s.level == "read"
    audit = [json.loads(line) for line in (h.roots.logs_dir / "audit.jsonl").read_text().splitlines()]
    assert any(a["action"] == "session_expired" for a in audit)


# --------------------------------------------------------------------------- #
# single-use grants
# --------------------------------------------------------------------------- #
def test_grant_single_use_and_scope_mismatch(tmp_path):
    clock = Clock()
    h = Harness(tmp_path, clock=clock, token_ttl=30.0)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job()
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = d.handle(s, "mint_grant", {"kind": "send", "scope": {"job_id": job.job_id}})["token"]
    # machine mismatch on set_profile scope is refused
    d.handle(s, "grant_access", {"level": "design"})
    pt = d.handle(
        s, "mint_grant", {"kind": "set_profile", "scope": {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}}}
    )["token"]
    with pytest.raises(RpcError) as exc:
        d.handle(s, "set_profile", {"machine_id": "other", "delta": {"30": 900}, "token": pt})
    assert exc.value.code == -32004 or exc.value.code == -32001
    # matching delta works, replay refused
    res = d.handle(s, "set_profile", {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}, "token": pt})
    assert res["zero"] is True
    with pytest.raises(RpcError) as exc:
        d.handle(s, "set_profile", {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}, "token": pt})
    assert exc.value.code == -32001
    # send token works once, replay refused
    d.handle(s, "grant_access", {"level": "machine"})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    d.wait_for_job(timeout=3)
    d.handle(s, "arm_job", {"job_id": job.job_id})
    with pytest.raises(RpcError) as exc:
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert exc.value.code == -32001


def test_expired_tokens_refused(tmp_path):
    clock = Clock()
    store = TokenStore(clock=clock)
    tok = store.mint("send", {"job_id": "j"}, ttl_s=10.0)
    clock.advance(11.0)
    assert store.consume(tok, "send", {"job_id": "j"}) is False
    tok2 = store.mint("send", {"job_id": "j"}, ttl_s=None)
    assert store.consume(tok2, "send", {"job_id": "j"}) is True
    # daemon path with expired token
    h = Harness(tmp_path, clock=clock, token_ttl=10.0)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job()
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = d.handle(s, "mint_grant", {"kind": "send", "scope": {"job_id": job.job_id}})["token"]
    clock.advance(11.0)
    with pytest.raises(RpcError) as exc:
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert exc.value.code == -32001


# --------------------------------------------------------------------------- #
# per-line envelope clamp / S-F caps / homed-before-move
# --------------------------------------------------------------------------- #
def test_validate_stream_line_rules():
    p = MachineProfile.from_dict(T1_PRO_DICT)
    assert validate_stream_line("G21", p, True) is None
    assert validate_stream_line("G0 X0.000 Y0.000", p, False) is None  # park allowed
    assert validate_stream_line("G0 X10 Y10", p, True) is None
    assert "outside envelope" in validate_stream_line("G0 X60 Y10", p, True)
    assert "outside envelope" in validate_stream_line("G1 X0.1 Y10 F300", p, True)
    assert "exceeds feed_max" in validate_stream_line("G1 X10 Y10 F5000", p, True)
    assert "exceeds $30" in validate_stream_line("M3 S1500", p, True)
    assert validate_stream_line("M3 S400", p, True) is None
    assert "not homed" in validate_stream_line("G0 X10 Y10", p, False)
    assert "not homed" in validate_stream_line("M3 S400", p, False)
    assert "raw controller command" in validate_stream_line("$H", p, True)
    assert "unrecognised" in validate_stream_line("HELLO", p, True)


def test_send_path_guard_stops_and_never_sends_bad_line(tmp_path):
    h = Harness(tmp_path, fake_kwargs={})
    d, s, job = h.start_stream(gcode="G21\nG90\nM5\nG1 X60 Y10 F300\nG0 X1 Y1\n")
    d.wait_for_job(timeout=3)
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "GuardViolation"
    assert any("outside envelope" in e for e in result["errors"])
    # the offending line was never written to the controller
    sent = b"".join(h.fakes[-1].written)
    assert b"X60" not in sent
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "! G1 X60 Y10 F300" in ev


def test_send_path_guard_rejects_over_speed_and_unhomed(tmp_path):
    h = Harness(tmp_path, fake_kwargs={})
    d, s, job = h.start_stream(gcode="G21\nM3 S9999\nG1 X1 Y1\n")
    d.wait_for_job(timeout=3)
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["lines_ok"] == 1
    assert any("exceeds $30" in e for e in result["errors"])
    # homed check re-done per line: simulate losing homing mid-job (slowed fake)
    h2 = Harness(tmp_path / "b", fake_kwargs={"reply_delay": 0.02})
    d2 = h2.daemon
    s2 = h2.session("machine")
    d2.handle(s2, "attach", {"port": "FAKE0"})
    d2.handle(s2, "home", {})
    job2 = h2.make_job(gcode="G21\nG1 X5 Y5 F300\nG1 X6 Y6 F300\n")
    d2.handle(s2, "arm_job", {"job_id": job2.job_id})
    token2 = d2.handle(s2, "mint_grant", {"kind": "send", "scope": {"job_id": job2.job_id}})["token"]
    d2.handle(s2, "send", {"job_id": job2.job_id, "token": token2})
    d2._homed = False  # lost homing before the first burn move is checked
    d2.wait_for_job(timeout=3)
    result2 = json.loads(job2.result_path.read_text(encoding="utf-8"))
    assert result2["end_state"] == "GuardViolation"
    assert any("not homed" in e for e in result2["errors"])
    assert b"X5.000" not in b"".join(h2.fakes[-1].written)


# --------------------------------------------------------------------------- #
# stopped-sender watchdog
# --------------------------------------------------------------------------- #
def test_watchdog_client_disconnected_mid_job(tmp_path):
    # $H + G21 + G90 answered; M5 stalls (no ok)
    h = Harness(tmp_path, fake_kwargs={"stall_after": 3})
    d, s, job = h.start_stream()
    deadline = time.time() + 2
    while time.time() < deadline and (d._job is None or d._job.lines_done < 2):
        time.sleep(0.01)
    assert d.state == "streaming"
    d.client_disconnected(s)
    d.wait_for_job(timeout=3)
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: client_disconnected offending_line=M5" in ev
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written and b"\x18" in written and b"\nM5\n" in written


def test_watchdog_ok_timeout_mid_job(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"stall_after": 3})
    d, s, job = h.start_stream()
    d.wait_for_job(timeout=5)
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: ok_timeout offending_line=M5" in ev
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written and b"\x18" in written


def test_watchdog_laser_on_no_motion(tmp_path):
    long_gcode = "G21\nG90\nM5\n" + "".join("G1 X10 Y10 F300\n" for _ in range(40))
    h = Harness(
        tmp_path,
        fake_kwargs={"reply_delay": 0.015, "run_spindle": 400, "run_feed": 0},
        watchdog_interval=0.02,
        watchdog_no_motion_s=0.1,
        stream_timeout=1.0,
    )
    d, s, job = h.start_stream(gcode=long_gcode)
    d.wait_for_job(timeout=8)
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "laser_on_no_motion offending_line=G1 X10 Y10 F300" in ev
    assert result["lines_ok"] < 43  # stopped early
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written and b"\x18" in written


# --------------------------------------------------------------------------- #
# frame is beam-off
# --------------------------------------------------------------------------- #
def test_frame_is_beam_off(tmp_path):
    h = Harness(tmp_path)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    job = h.make_job()
    job.write_result({"bbox": {"x_min": 5.0, "y_min": 6.0, "x_max": 20.0, "y_max": 30.0}})
    before = len(h.fakes[-1].written)
    res = d.handle(s, "frame", {"job_id": job.job_id})
    assert res["laser_on"] is False
    for line in res["lines"]:
        assert not line.startswith(("M3", "M4"))
        assert " S" not in line
    new_writes = b"".join(h.fakes[-1].written[before:])
    assert b"M3" not in new_writes and b"M4" not in new_writes
    assert b"G0 X5.000 Y6.000" in new_writes
    # frame requires homed
    d._homed = False
    with pytest.raises(RpcError):
        d.handle(s, "frame", {"job_id": job.job_id})


# --------------------------------------------------------------------------- #
# hash-chained audit trail
# --------------------------------------------------------------------------- #
def test_audit_chain_hashes_and_tamper_detection(tmp_path):
    h = Harness(tmp_path)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    d.handle(s, "use_machine", {"machine_id": "hanboost-t1-pro"})
    d.handle(s, "abort", {})
    path = h.roots.logs_dir / "audit.jsonl"
    ok, msg = verify_audit_chain(path)
    assert ok, msg
    recs = [json.loads(line) for line in path.read_text().splitlines()]
    assert recs[0]["prev_hash"] == "0" * 64
    assert [r["seq"] for r in recs] == list(range(1, len(recs) + 1))
    for prev, cur in zip(recs, recs[1:], strict=False):
        assert cur["prev_hash"] == prev["hash"]
    assert all({"actor", "action", "args", "result", "token"} <= set(r) for r in recs)
    # chain continues across a daemon restart on the same roots
    d2 = Daemon(h.roots, serial_factory=lambda **kw: FakeGrblSerial(boot_noise=[]), settle=0.01)
    d2.handle(Session(actor="cli"), "abort", {})
    ok2, msg2 = verify_audit_chain(path)
    assert ok2, msg2
    recs2 = [json.loads(line) for line in path.read_text().splitlines()]
    assert recs2[-1]["seq"] == recs[-1]["seq"] + 1
    # tampering a middle record breaks the chain
    lines = path.read_text().splitlines()
    tampered = json.loads(lines[len(lines) // 2])
    tampered["result"] = "tampered"
    lines[len(lines) // 2] = json.dumps(tampered)
    bad_path = tmp_path / "tampered.jsonl"
    bad_path.write_text("\n".join(lines) + "\n")
    ok3, _ = verify_audit_chain(bad_path)
    assert ok3 is False


# --------------------------------------------------------------------------- #
# LBK-13: fail closed (stop the beam) on guard violation / device error; no
# concurrent serial polling during a job
# --------------------------------------------------------------------------- #
def test_guard_violation_stops_beam_via_watchdog(tmp_path):
    h = Harness(tmp_path)
    d, s, job = h.start_stream(gcode="G21\nG90\nM3 S400\nG1 X60 Y10 F300\nM5\n")
    d.wait_for_job(timeout=3)
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "GuardViolation"
    assert any("outside envelope" in e for e in result["errors"])
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written, "feed hold not sent on guard violation"
    assert b"M5\n" in written, "M5 not sent on guard violation"
    assert b"\x18" in written, "soft reset not sent on guard violation"
    assert b"X60" not in written  # the offending line itself is never streamed
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: guard_violation offending_line=G1 X60 Y10 F300" in ev
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev


def test_device_error_stops_beam_via_watchdog(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"error_on": "G1 X5 Y5 F300"})
    d, s, job = h.start_stream(gcode="G21\nG1 X5 Y5 F300\nG1 X6 Y6 F300\n")
    d.wait_for_job(timeout=3)
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Error"
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written and b"M5\n" in written and b"\x18" in written
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: device_error offending_line=G1 X5 Y5 F300" in ev


def test_polling_get_status_mid_stream_does_not_trigger_watchdog(tmp_path):
    long_gcode = "G21\nG90\nM5\n" + "".join("G1 X10 Y10 F300\n" for _ in range(15)) + "M5\n"
    h = Harness(tmp_path, fake_kwargs={"reply_delay": 0.01}, stream_timeout=0.5)
    d, s, job = h.start_stream(gcode=long_gcode)
    reader = h.session("read")
    polls = 0
    saw_streaming = False
    deadline = time.time() + 5
    while time.time() < deadline and d.state == "streaming":
        st = d.handle(reader, "get_status", {})
        polls += 1
        if st["state"] == "streaming":
            saw_streaming = True
        time.sleep(0.002)
    d.wait_for_job(timeout=5)
    assert saw_streaming and polls > 5
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == len(long_gcode.strip().splitlines())
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev


# --------------------------------------------------------------------------- #
# LBK-14: validation gaps, _homed cleared on soft reset
# --------------------------------------------------------------------------- #
def test_validate_stream_line_m1_fail_closed():
    p = MachineProfile.from_dict(T1_PRO_DICT)
    # S on G1/G0 moves is now capped
    assert "exceeds $30" in validate_stream_line("G1 X10 Y10 S5000", p, True)
    assert "exceeds $30" in validate_stream_line("G0 X10 Y10 S1001 F300", p, True)
    assert validate_stream_line("G1 X10 Y10 S400 F300", p, True) is None
    assert validate_stream_line("M3 S400", p, True) is None
    assert validate_stream_line("M4 S400", p, True) is None
    # arcs, relative mode, coordinate offsets, unknown codes all fail closed
    for bad in (
        "G2 X10 Y10 I5 J5",
        "G3 X10 Y10 R5",
        "G91",
        "G92 X0 Y0",
        "G10 L2 P1",
        "G28",
        "M30",
        "M3X10",
        "G1 X10 Y10 I5",
    ):
        v = validate_stream_line(bad, p, True)
        assert v is not None, f"{bad} should be rejected"
        assert "unrecognised" in v or "unsupported" in v


def test_send_rejects_g91_relative_mode(tmp_path):
    h = Harness(tmp_path)
    d, s, job = h.start_stream(gcode="G21\nG90\nM3 S400\nG91\nG1 X10 Y10 F300\nM5\n")
    d.wait_for_job(timeout=3)
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "GuardViolation"
    assert any("G91" in e for e in result["errors"])
    written = b"".join(h.fakes[-1].written)
    assert b"G91" not in written
    assert b"!" in written and b"M5\n" in written and b"\x18" in written


def test_abort_and_watchdog_clear_homed(tmp_path):
    h = Harness(tmp_path)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    assert d.handle(s, "get_status", {})["homed"] is True
    d.handle(s, "abort", {})
    assert d.handle(s, "get_status", {})["homed"] is False
    # after abort's soft reset a job cannot be sent until homed again
    job = h.make_job()
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = d.handle(s, "mint_grant", {"kind": "send", "scope": {"job_id": job.job_id}})["token"]
    with pytest.raises(RpcError) as exc:
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert "not homed" in exc.value.message
    # watchdog path also clears homed
    h2 = Harness(tmp_path / "wd", fake_kwargs={"error_on": "G1 X5 Y5 F300"})
    d2, s2, job2 = h2.start_stream(gcode="G21\nG1 X5 Y5 F300\n")
    d2.wait_for_job(timeout=3)
    assert d2.handle(Session(actor="reader"), "get_status", {})["homed"] is False


def test_audit_chain_direct(tmp_path):
    chain = AuditChain(tmp_path / "audit.jsonl")
    chain.append({"actor": "cli", "action": "a", "args": {}, "result": "ok"})
    chain.append({"actor": "http", "action": "b", "args": {}, "result": "ok"})
    ok, msg = verify_audit_chain(tmp_path / "audit.jsonl")
    assert ok, msg
