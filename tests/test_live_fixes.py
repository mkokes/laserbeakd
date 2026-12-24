"""Regression tests for the defects found by the live T1 Pro smoke QA (LBK-18/19/20/21)."""

import json
import os
import socket
import subprocess
import sys
import time

import pytest

from laserbeakd import cli
from laserbeakd.daemon import ERR_STATE, Daemon, RpcError, Session
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.jobs import create_job
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MachineProfile
from laserbeakd.rpc import DaemonClient
from laserbeakd.store import T1_PRO_DICT, ProfileStore
from laserbeakd.transport import GrblStreamer, GrblTimeout, MotionModel, probe

# 13 executable lines, same shape as the live job 20261223-162843-lbk9-square-10mm
# (2 mm square at F600 so the queued motion is ~0.8 s instead of ~8 s).
SQUARE_13 = (
    "G21\n"
    "G90\n"
    "M5\n"
    "G0 X0.000 Y0.000\n"
    "M3 S150\n"
    "G0 X1.000 Y1.000\n"
    "G1 F600\n"
    "G1 X3.000 Y1.000\n"
    "G1 X3.000 Y3.000\n"
    "G1 X1.000 Y3.000\n"
    "G1 X1.000 Y1.000\n"
    "M5\n"
    "G0 X0.000 Y0.000\n"
)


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

        daemon_kwargs.setdefault("stream_timeout", 0.3)
        self.daemon = Daemon(self.roots, serial_factory=factory, settle=0.01, **daemon_kwargs)
        self.admin = Session(actor="cli", admin=True)

    def mint(self, kind, scope):
        return self.daemon.handle(self.admin, "mint_grant", {"kind": kind, "scope": scope})["token"]

    def start_stream(self, gcode=SQUARE_13, slug="job"):
        d = self.daemon
        s = Session(actor="agent")
        d.register_session(s)
        d.handle(self.admin, "grant_access", {"level": "machine", "session_id": s.id})
        d.handle(s, "attach", {"port": "FAKE0"})
        d.handle(s, "home", {})
        job = create_job(self.roots, slug=slug, input_name="in.svg", input_bytes=b"<svg/>")
        job.gcode_path.write_text(gcode, encoding="utf-8")
        d.handle(s, "arm_job", {"job_id": job.job_id})
        token = self.mint("send", {"job_id": job.job_id})
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
        return d, job


# --------------------------------------------------------------------------- #
# LBK-18: laser-mode planner sync — motion-aware ok-wait
# --------------------------------------------------------------------------- #
def test_trailing_m5_delayed_by_queued_motion_completes_ok(tmp_path):
    # FakeGrblSerial(laser_sync=True) models GRBL 1.1h $32=1: the trailing M5's `ok` is
    # withheld until the planner drains (~0.8 s), way past the flat 0.3 s stream_timeout.
    h = Harness(tmp_path, fake_kwargs={"laser_sync": True})
    d, job = h.start_stream()
    t0 = time.monotonic()
    d.wait_for_job(timeout=10)
    elapsed = time.monotonic() - t0

    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 13
    assert d._last_job["errors"] == []
    assert elapsed >= 0.6, "the fake should have withheld the M5 ok for the queued motion"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Idle" and result["lines_ok"] == 13
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "end_state=Idle" in ev


def test_dead_board_with_queued_motion_still_trips_watchdog_bounded(tmp_path):
    # $H + 11 job lines acked (planner has ~0.8 s queued), then the trailing M5 gets no
    # reply ever: the watchdog must trip within the bounded motion-aware wait.
    h = Harness(tmp_path, fake_kwargs={"laser_sync": True, "stall_after": 12})
    d, job = h.start_stream()
    t0 = time.monotonic()
    d.wait_for_job(timeout=10)
    elapsed = time.monotonic() - t0

    assert elapsed < 6.0, f"watchdog took {elapsed:.2f}s (bound is base + queued motion)"
    assert d.state == "error"
    assert d._last_job["state"] == "error"
    assert d._last_job["end_state"] == "Watchdog"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Watchdog"
    assert any("timeout" in e and "M5" in e for e in result["errors"])
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: ok_timeout offending_line=M5" in ev
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written and b"\x18" in written
    assert d._homed is False  # soft reset wiped the position reference


def test_safety_m5_never_waits_for_queued_motion():
    # _trigger_watchdog sends M5 with allow_sync_wait=False: the flat timeout applies
    # even with a huge motion backlog, so the intervention is fast.
    conn = FakeGrblSerial(boot_noise=[], laser_sync=True, stall_after=0)
    s = GrblStreamer(conn, timeout=0.2)
    conn.reset_input_buffer()
    s.motion.backlog_s = 15.0
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("M5", allow_sync_wait=False)
    assert time.monotonic() - t0 < 0.8


def test_motion_model_estimates_and_caps_queued_motion():
    p = MachineProfile.from_dict(T1_PRO_DICT)
    budget = (p.work_area.x + p.work_area.y) * 60.0 / p.min_feed_mm_per_min
    assert budget == pytest.approx(22.0)  # 110 mm bed traversal at F300

    m = MotionModel(max_queued_s=budget)
    t = 1000.0
    assert m.note("G21", t) is False
    assert m.note("M5", t) is True  # spindle state change is always synced
    assert m.note("M3 S150", t) is True
    assert m.note("G1 F300", t) is True  # G0->G1 switch with the beam on
    assert m.note("G1 X54.500 Y54.500", t) is False  # plain motion: not synced
    # 54.5 mm diagonal at F300 = 15.4 s of queued motion
    assert m.remaining(t) == pytest.approx(15.4, abs=0.1)
    assert m.note("M5", t) is True
    assert m.remaining(t) == pytest.approx(15.4, abs=0.1)
    # drains with the wall clock
    assert m.remaining(t + 5.0) == pytest.approx(10.4, abs=0.1)
    # capped at a full bed traversal at the profile's minimum feed
    m.note("G1 X0.500 Y0.500", t + 5.0)
    m.note("G1 X54.500 Y54.500", t + 5.0)
    assert m.remaining(t + 5.0) == pytest.approx(budget)
    # a soft reset (or homing) empties the planner and clears modal state
    m.reset()
    assert m.remaining(t + 5.0) == 0.0 and m.spindle_on is False


def test_streamer_bed_size_backlog_is_covered_on_t1_pro(tmp_path):
    # A legitimate job whose final M5 trails bed-size motion at the profile minimum feed
    # (F300) must be waited for, not aborted: budget = 110 mm / F300 = 22 s.
    h = Harness(tmp_path, stream_timeout=0.3)
    d = h.daemon
    s = Session(actor="agent")
    d.register_session(s)
    d.handle(h.admin, "grant_access", {"level": "machine", "session_id": s.id})
    d.handle(s, "attach", {"port": "FAKE0"})
    motion = d._streamer.motion
    assert motion is not None
    assert motion.max_queued_s == pytest.approx(22.0)
    t = time.monotonic()
    motion.note("G1 F300", t)
    motion.note("G1 X54.500 Y0.500", t)
    motion.note("G1 X54.500 Y54.500", t)
    assert motion.note("M5", t) is True
    assert motion.remaining(t) == pytest.approx(21.7, abs=0.1)


# --------------------------------------------------------------------------- #
# LBK-19: probe banner acquisition on a running (no reset-on-open) T1 Pro
# --------------------------------------------------------------------------- #
def test_probe_t1_pro_banner_only_after_soft_reset():
    # Running T1 Pro: no reset on open, blank-line nudge answers `ok` only, the banner
    # appears only after a Ctrl-X soft reset.
    conn = None

    def factory(**kw):
        nonlocal conn
        conn = FakeGrblSerial(boot_noise=[], reset_on_open=False, banner_on_nudge=False)
        return conn

    r = probe("COM8", timeout=0.3, settle=0.05, serial_factory=factory)
    assert r.ok and r.healthy
    assert r.banner == "Grbl 1.1h"
    assert r.banner_source == "soft_reset" and r.reset_used is True
    assert r.producer == "THMG LS WIFI V1.1" and r.version.startswith("1.1h")
    assert r.settings["30"] == 1000 and r.settings["32"] == 1 and r.settings["130"] == 55
    assert r.status["state"] == "Idle"
    assert r.error == ""
    # the probe really sent Ctrl-X and reports its timings
    assert b"\x18" in b"".join(conn.written)
    for key in ("settle_s", "drain_s", "banner_s", "first_response_s", "total_s"):
        assert key in r.timings
    assert r.timings["total_s"] >= r.timings["banner_s"] >= 0
    assert r.to_dict()["banner_source"] == "soft_reset"


def test_probe_bannerless_live_board_is_accepted():
    # Board that never emits a banner but answers $I / $$ / ? : live, not healthy=false.
    def factory(**kw):
        return FakeGrblSerial(boot_noise=[], banner="", reset_on_open=False)

    r = probe("COM8", timeout=0.3, settle=0.05, serial_factory=factory)
    assert r.ok and r.healthy
    assert r.banner == "" and r.banner_source == ""
    assert r.producer == "THMG LS WIFI V1.1" and r.version.startswith("1.1h")
    assert r.settings["110"] == 1000 and r.settings["22"] == 1
    assert r.status["state"] == "Idle"
    assert r.error == ""


def test_probe_dead_board_fails_cleanly():
    # Board that never answers anything: bounded, clean failure (no banner, no $I).
    t0 = time.monotonic()
    r = probe("COM9", timeout=0.3, settle=0.05, serial_factory=lambda **kw: _Silent())
    elapsed = time.monotonic() - t0
    assert not r.ok and not r.healthy
    assert r.banner == "" and r.settings == {} and r.status == {}
    assert "no GRBL banner" in r.error
    assert elapsed < 3.0, f"probe hung for {elapsed:.2f}s on a dead board"
    assert "total_s" in r.timings


class _Silent:
    """A dead port: writes are accepted, nothing is ever read back."""

    closed = False

    def write(self, data):
        return len(data)

    def flush(self):
        return None

    def readline(self):
        return b""

    def close(self):
        self.closed = True


def test_probe_rpc_reports_banner_source_and_timings(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"reset_on_open": False, "banner_on_nudge": False})
    s = Session(actor="agent")
    h.daemon.register_session(s)
    out = h.daemon.handle(s, "probe", {"port": "FAKE0", "settle": 0.05, "timeout": 0.3})
    assert out["ok"] is True and out["healthy"] is True
    assert out["banner"] == "Grbl 1.1h"
    assert out["banner_source"] == "soft_reset" and out["reset_used"] is True
    assert out["settings"]["30"] == 1000 and "total_s" in out["timings"]


def test_t1_pro_profile_reset_on_open_is_false(tmp_path):
    p = MachineProfile.from_dict(T1_PRO_DICT)
    assert p.transport.reset_on_open is False
    assert MachineProfile.from_dict(p.to_dict()).transport.reset_on_open is False
    assert p.transport.settle_s == 1.5
    roots = resolve_roots(data_dir=tmp_path)
    store = ProfileStore(roots)
    store.seed_defaults()
    assert store.get_machine("hanboost-t1-pro").transport.reset_on_open is False
    # the schema default for other boards is unchanged
    from laserbeakd.profiles import Transport

    assert Transport.from_dict({"type": "serial", "baud": 115200}).reset_on_open is True


# --------------------------------------------------------------------------- #
# LBK-20: shutdown lifecycle — serve loop stops, daemon.json removed, clean CLI
# --------------------------------------------------------------------------- #
def test_shutdown_closes_daemon_and_refuses_further_ops(tmp_path):
    h = Harness(tmp_path)
    d = h.daemon
    s = Session(actor="agent")
    d.register_session(s)
    d.handle(h.admin, "grant_access", {"level": "machine", "session_id": s.id})
    d.handle(s, "attach", {"port": "FAKE0"})
    assert d.closed is False and not d.shutdown_event.is_set()

    # LBK-30: an agent session (even at machine level) can never shut the daemon down
    with pytest.raises(RpcError) as exc:
        d.handle(s, "shutdown", {})
    assert exc.value.code == -32001 and "admin-only" in exc.value.message
    assert d.closed is False and d._streamer is not None

    res = d.handle(h.admin, "shutdown", {})
    assert res == {"ok": True, "was_streaming": False}
    assert d.closed is True and d.shutdown_event.is_set()
    assert d._streamer is None and d.state == "idle"

    # a closed daemon refuses everything except abort and an idempotent admin shutdown
    with pytest.raises(RpcError) as exc:
        d.handle(s, "attach", {"port": "FAKE0"})
    assert exc.value.code == ERR_STATE and "shut down" in exc.value.message
    assert d.handle(s, "abort", {})["aborted"] is True
    with pytest.raises(RpcError) as exc:
        d.handle(s, "shutdown", {})
    assert exc.value.code == -32001  # still admin-only after close
    assert d.handle(h.admin, "shutdown", {}) == {"ok": True, "was_streaming": False}
    audit = [json.loads(line) for line in (h.roots.logs_dir / "audit.jsonl").read_text().splitlines()]
    assert [a["action"] for a in audit].count("shutdown") == 3  # 2 denied:admin + the one ok
    assert any(a["action"] == "attach" and a["result"] == "denied:closed" for a in audit)
    denied = [a for a in audit if a["action"] == "shutdown" and a["result"] == "denied:admin"]
    assert len(denied) == 2
    done = [a for a in audit if a["action"] == "shutdown" and a["result"] == "ok"]
    assert len(done) == 1 and done[0]["actor"] == h.admin.actor
    assert done[0]["args"]["session_id"] == h.admin.id


def test_serve_process_exits_on_shutdown_rpc_and_removes_daemon_json(tmp_path, capsys):
    data = str(tmp_path / "data")
    env = dict(os.environ)
    env.pop("LASERBEAKD_HOME", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "laserbeakd", "--data-dir", data, "serve"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    info_path = tmp_path / "data" / "daemon.json"
    try:
        info = json.loads(proc.stdout.readline())
        assert info["port"] > 0 and info["admin_port"] > 0
        assert info_path.is_file()
        with DaemonClient("127.0.0.1", info["port"], timeout=5) as c:
            assert c.call("ping")["pong"] is True
            # LBK-30: the agent port refuses shutdown; the human admin port allows it
            from laserbeakd.rpc import RpcCallError

            with pytest.raises(RpcCallError) as exc:
                c.call("shutdown")
            assert exc.value.code == -32001
        with DaemonClient("127.0.0.1", info["admin_port"], timeout=5) as c:
            assert c.call("shutdown") == {"ok": True, "was_streaming": False}
        assert proc.wait(timeout=10) == 0, "serve did not exit after the shutdown RPC"
        assert not info_path.exists(), "daemon.json left behind after shutdown"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    # and the CLI now reports a clean "daemon not running" message
    assert cli.main(["--data-dir", data, "status"]) == 1
    err = capsys.readouterr().err
    assert "daemon not running" in err and "daemon not reachable" in err


def test_cli_status_reports_daemon_not_running_when_daemon_json_is_missing(tmp_path, capsys):
    assert cli.main(["--data-dir", str(tmp_path / "empty"), "status"]) == 1
    err = capsys.readouterr().err
    assert "daemon not running" in err
    assert "daemon not reachable" in err
    assert "daemon.json" in err


def test_cli_status_reports_stale_daemon_json_cleanly(tmp_path, capsys):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()
    (tmp_path / "daemon.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": dead_port, "admin_port": dead_port, "pid": 999999}),
        encoding="utf-8",
    )
    assert cli.main(["--data-dir", str(tmp_path), "status"]) == 1
    err = capsys.readouterr().err
    assert "daemon not running" in err and "stale daemon.json" in err
    assert "daemon not reachable" in err


# --------------------------------------------------------------------------- #
# LBK-21: abort evidence trail once + ok/line attribution (no lines_ok > lines_done)
# --------------------------------------------------------------------------- #
def _abort_while_line_in_flight(h, wait_lines_done=11):
    d = h.daemon
    reader = Session(actor="agent")
    d.register_session(reader)
    job = create_job(h.roots, slug="abortjob", input_name="in.svg", input_bytes=b"<svg/>")
    job.gcode_path.write_text(SQUARE_13, encoding="utf-8")
    s = Session(actor="agent")
    d.register_session(s)
    d.handle(h.admin, "grant_access", {"level": "machine", "session_id": s.id})
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    deadline = time.time() + 5
    while time.time() < deadline and d._job.lines_done < wait_lines_done:
        time.sleep(0.005)
    assert d._job.lines_done == wait_lines_done and d.state == "streaming"
    res = d.handle(reader, "abort", {})  # abort is live at read level
    assert res == {"aborted": True, "was_streaming": True, "delivered": True}
    d.wait_for_job(timeout=5)
    return d, job


def test_abort_does_not_count_the_post_reset_ok_line(tmp_path):
    # Live shape: the abort's soft reset emits a bare `ok` that arrives while the in-flight
    # line is waiting. That line must NOT be counted ok (live QA saw lines_ok 27 > 26).
    h = Harness(tmp_path, fake_kwargs={"laser_sync": True, "reset_ok": True}, stream_timeout=0.3)
    d, job = _abort_while_line_in_flight(h)

    assert d.state == "idle"
    assert d._job.state == "aborted" and d._job.end_state == "Aborted"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["state"] == "aborted" and result["end_state"] == "Aborted"
    assert result["errors"] == []
    assert result["lines_ok"] == 11 == d._job.lines_done
    assert result["lines_ok"] <= result["lines_total"]

    ev = job.evidence_path.read_text(encoding="utf-8")
    assert ev.count("# abort requested; stream stopped") == 1
    assert ev.count("# abort: feed hold -> soft reset (0x18); beam off; homed cleared") == 1
    assert "# watchdog" not in ev, "an abort must not also run the watchdog path"
    assert "< abort/reset before ok; line not counted" in ev
    assert ev.rstrip().splitlines()[-1].startswith("# done lines_ok=11 lines_total=13 errors=0")
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written and b"\x18" in written


def test_abort_without_post_reset_ok_records_trail_once_and_no_watchdog(tmp_path):
    # Board that does not re-ack after the reset: the in-flight line times out, but the
    # abort already intervened, so no watchdog fires and the trail is written once.
    h = Harness(tmp_path, fake_kwargs={"stall_after": 12}, stream_timeout=0.3)
    d, job = _abort_while_line_in_flight(h)

    assert d.state == "idle"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["state"] == "aborted" and result["end_state"] == "Aborted"
    assert result["errors"] == []
    assert result["lines_ok"] == 11 == d._job.lines_done
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert ev.count("# abort requested; stream stopped") == 1
    assert ev.count("# abort: feed hold -> soft reset (0x18); beam off; homed cleared") == 1
    assert "# watchdog" not in ev
    assert "< abort: no ok for in-flight line after soft reset" in ev
    written = b"".join(h.fakes[-1].written)
    assert b"!" in written and b"\x18" in written
