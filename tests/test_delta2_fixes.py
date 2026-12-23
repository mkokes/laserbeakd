"""Regression tests for the pre-release delta-audit-2 follow-ups (LBK-26..LBK-31).

Each section maps to one ticket; everything runs on the fake serial harness (no hardware).
"""

import json
import time

import pytest

from laserbeakd.daemon import (
    Daemon,
    Session,
    queued_motion_budget_s,
)
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.jobs import create_job
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MachineProfile, ValidationError
from laserbeakd.store import T1_PRO_DICT, ProfileStore
from laserbeakd.transport import (
    MAX_QUEUED_MOTION_S,
    GrblStreamer,
    GrblTimeout,
    MotionModel,
)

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
    def __init__(self, tmp_path, fake_kwargs=None, fake_cls=FakeGrblSerial, **daemon_kwargs):
        self.roots = resolve_roots(data_dir=tmp_path)
        self.store = ProfileStore(self.roots)
        self.store.seed_defaults()
        self.fakes = []
        self.fake_kwargs = fake_kwargs or {}
        self.fake_cls = fake_cls

        def factory(**kw):
            kw2 = dict(boot_noise=[])
            kw2.update(self.fake_kwargs)
            f = self.fake_cls(**kw2)
            self.fakes.append(f)
            return f

        daemon_kwargs.setdefault("stream_timeout", 0.3)
        self.daemon = Daemon(self.roots, serial_factory=factory, settle=0.01, **daemon_kwargs)
        self.admin = Session(actor="cli", admin=True)

    def grant(self, session, level):
        return self.daemon.handle(
            self.admin, "grant_access", {"level": level, "session_id": session.id}
        )

    def mint(self, kind, scope):
        return self.daemon.handle(self.admin, "mint_grant", {"kind": kind, "scope": scope})["token"]

    def session(self, level="read", actor="agent"):
        s = Session(actor=actor)
        self.daemon.register_session(s)
        if level != "read":
            self.grant(s, level)
        return s

    def make_job(self, gcode=SQUARE_13, slug="job"):
        job = create_job(self.roots, slug=slug, input_name="in.svg", input_bytes=b"<svg/>")
        job.gcode_path.write_text(gcode, encoding="utf-8")
        return job

    def start_stream(self, gcode=SQUARE_13, job=None):
        d = self.daemon
        s = self.session("machine")
        d.handle(s, "attach", {"port": "FAKE0"})
        d.handle(s, "home", {})
        job = job or self.make_job(gcode)
        d.handle(s, "arm_job", {"job_id": job.job_id})
        token = self.mint("send", {"job_id": job.job_id})
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
        return d, s, job


def _audit(h):
    path = h.roots.logs_dir / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _written(h, idx=-1):
    return b"".join(h.fakes[idx].written)


def _big_profile(**over):
    d = json.loads(json.dumps(T1_PRO_DICT))
    d["id"] = "big-bed"
    d["name"] = "Big bed 300"
    d["work_area"] = {"x": 300, "y": 300, "units": "mm", "origin": "bottom-left", "margin_mm": 0.5}
    d["feed_max_mm_per_min"] = 2000
    d.pop("min_feed_mm_per_min", None)  # schema default (60) -> 600 s without a ceiling
    d.update(over)
    return d


# --------------------------------------------------------------------------- #
# LBK-26: absolute ceiling on the queued-motion budget + min_feed floor
# --------------------------------------------------------------------------- #
def test_large_profile_budget_is_clamped_to_absolute_ceiling(tmp_path):
    # 300x300 bed with the schema-default min_feed 60 would be 600 s of blind ok-wait.
    prof = MachineProfile.from_dict(_big_profile())
    assert prof.min_feed_mm_per_min == 60.0
    assert (prof.work_area.x + prof.work_area.y) * 60.0 / prof.min_feed_mm_per_min == 600.0
    from laserbeakd.daemon import queued_motion_budget_s as budget

    assert budget(prof) == MAX_QUEUED_MOTION_S == 30.0
    assert MAX_QUEUED_MOTION_S <= 30.0

    h = Harness(tmp_path)
    h.store.save_machine(prof)
    h.store.set_active("big-bed")
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE0"})
    motion = h.daemon._streamer.motion
    assert motion is not None
    assert motion.max_queued_s == pytest.approx(30.0)
    # the worst-case ok-wait is stream_timeout + ceiling + 1 s margin, not minutes
    worst = h.daemon.stream_timeout + motion.max_queued_s + h.daemon._streamer.sync_margin_s
    assert worst <= 30.0 + 5.0 + 1.0
    # the model itself enforces the ceiling even if a caller asks for more
    assert MotionModel(max_queued_s=600.0).max_queued_s == 30.0
    m = MotionModel(max_queued_s=600.0)
    t = 1000.0
    m.note("G1 F60", t)
    m.note("G1 X299.5 Y0.5", t)
    assert m.remaining(t) == pytest.approx(30.0)


def test_t1_pro_budget_stays_inside_the_ceiling(tmp_path):
    prof = MachineProfile.from_dict(T1_PRO_DICT)
    assert queued_motion_budget_s(prof) == pytest.approx(22.0)
    h = Harness(tmp_path)
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE0"})
    assert h.daemon._streamer.motion.max_queued_s == pytest.approx(22.0)


@pytest.mark.parametrize("bad", [0, -1, 0.001, -60, 0.5, "300", True, None])
def test_min_feed_floor_is_validated(bad):
    d = _big_profile()
    d["min_feed_mm_per_min"] = bad
    with pytest.raises(ValidationError) as exc:
        MachineProfile.from_dict(d)
    assert "min_feed_mm_per_min" in str(exc.value)


def test_min_feed_floor_accepts_sane_values():
    assert MachineProfile.from_dict(_big_profile(min_feed_mm_per_min=10)).min_feed_mm_per_min == 10.0
    assert MachineProfile.from_dict(T1_PRO_DICT).min_feed_mm_per_min == 300.0
    # a min_feed above feed_max is rejected (it would make the budget degenerate)
    with pytest.raises(ValidationError):
        MachineProfile.from_dict(_big_profile(min_feed_mm_per_min=5000))


# --------------------------------------------------------------------------- #
# LBK-27: beam-on/no-motion watchdog is blind during the motion-aware ok-wait
# --------------------------------------------------------------------------- #
class MovingFake(FakeGrblSerial):
    """Fake whose reported WPos advances while it is 'running' (a head in motion)."""

    def __init__(self, *, advance_mm_per_s: float = 0.5, **kw):
        self._adv_at = time.monotonic()
        self._adv_pos = 0.0
        self._advance = advance_mm_per_s
        super().__init__(**kw)

    def _status_line(self) -> str:
        base = super()._status_line()
        if self.state != "Run":
            return base
        now = time.monotonic()
        self._adv_pos += max(0.0, now - self._adv_at) * self._advance
        self._adv_at = now
        return base.replace("WPos:0.000,0.000,0.000", f"WPos:{self._adv_pos:.3f},0.000,0.000")


# S>0 with a near-zero feed on a parked head: the trailing M5's ok is withheld by the
# planner model, so the daemon waits inside send_line with the beam logically on.
CRAFTED_PARK = (
    "G21\n"
    "G90\n"
    "M5\n"
    "G0 X1.000 Y1.000\n"
    "M3 S400\n"
    "G1 F0.5\n"  # queue a bed-crossing move at a near-zero feed
    "G1 X10.000 Y10.000\n"
    "M5\n"  # planner-synced: its ok is withheld for the (huge) queued motion
)


def test_in_wait_watchdog_fires_on_beam_on_no_motion_before_ok_timeout(tmp_path):
    h = Harness(
        tmp_path,
        fake_kwargs={"laser_sync": True, "run_spindle": 400, "run_feed": 0},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=CRAFTED_PARK)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    # the ok-timeout for the trailing M5 is stream_timeout + 22 s budget + 1 s margin
    assert elapsed < 3.0, f"in-wait watchdog took {elapsed:.2f}s (ok-timeout is ~23 s)"
    assert d.state == "error"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert result["lines_ok"] == 7 and result["lines_total"] == 8  # trailing M5 in flight
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev
    assert "ok_timeout" not in ev, "the intervention must happen inside the sync wait"
    written = _written(h)
    assert b"!" in written, "feed hold not sent"
    assert b"\x18" in written, "soft reset not sent"
    assert b"?" in written, "the in-wait poll never asked the controller for status"
    assert d._homed is False, "soft reset from the in-wait watchdog must clear homed"


def test_in_wait_watchdog_does_not_trip_a_legitimate_slow_move(tmp_path):
    # F60, head really moving (advancing WPos), beam on: the trailing M5 ok is withheld
    # for ~2 s of queued motion. The in-wait poll must see motion and keep waiting.
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X0.000 Y0.000\n"
        "M3 S150\n"
        "G0 X1.000 Y1.000\n"
        "G1 F60\n"
        "G1 X3.000 Y1.000\n"
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 60},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
    d.wait_for_job(timeout=15)

    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 9
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    written = _written(h)
    assert written.count(b"?") >= 3, "expected in-wait status polls during the sync wait"
    assert b"!" not in written and b"\x18" not in written


def test_flat_waits_and_safety_m5_never_poll():
    # allow_sync_wait=False (the watchdog safety M5) keeps the flat timeout: no `?`, no
    # observer calls, even with a huge motion backlog and a silent board.
    conn = FakeGrblSerial(boot_noise=[], laser_sync=True, stall_after=0)
    s = GrblStreamer(conn, timeout=0.2, sync_poll_s=0.01)
    conn.reset_input_buffer()
    s.motion.backlog_s = 15.0
    seen: list[dict] = []
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("M5", allow_sync_wait=False, status_observer=lambda st: seen.append(st))
    assert time.monotonic() - t0 < 0.8
    assert seen == []
    assert b"?" not in b"".join(conn.written)

    # and without an observer the extended wait stays poll-free too
    conn2 = FakeGrblSerial(boot_noise=[], laser_sync=True)
    s2 = GrblStreamer(conn2, timeout=0.3, max_queued_motion_s=1.0, sync_poll_s=0.01)
    conn2.reset_input_buffer()
    s2.motion.note("G1 F300")
    s2.motion.note("G1 X10 Y0")
    s2.send_line("M5")
    assert b"?" not in b"".join(conn2.written)
