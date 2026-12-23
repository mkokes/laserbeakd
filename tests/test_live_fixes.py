"""Regression tests for the defects found by the live T1 Pro smoke QA (LBK-18/19/20/21)."""

import json
import time

import pytest

from laserbeakd.daemon import Daemon, Session
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.jobs import create_job
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT, ProfileStore
from laserbeakd.transport import GrblStreamer, GrblTimeout, MotionModel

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
