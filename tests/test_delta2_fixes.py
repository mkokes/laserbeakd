"""Regression tests for the pre-release delta-audit-2 follow-ups (LBK-26..LBK-31).

Each section maps to one ticket; everything runs on the fake serial harness (no hardware).
"""

import json
import time

import pytest

from laserbeakd.daemon import (
    Daemon,
    RpcError,
    Session,
    job_queued_motion_s,
    queued_motion_budget_s,
    validate_stream_line,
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
        in_wait_no_motion_s=0.25,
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
        in_wait_no_motion_s=0.25,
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


# --------------------------------------------------------------------------- #
# LBK-28: the motion-aware cap under-estimated legitimate slow-feed jobs
# --------------------------------------------------------------------------- #
def test_budget_derives_from_the_jobs_own_feed_not_only_the_profile():
    # audit repro: F60 with a 53.5 mm move on the T1 Pro profile (min_feed 300). The old
    # profile-only cap was 22 s, so the trailing M5 timed out at 23.3 s and the watchdog
    # aborted a healthy burn. The budget now follows the job's own motion time.
    prof = MachineProfile.from_dict(T1_PRO_DICT)
    assert queued_motion_budget_s(prof) == pytest.approx(22.0)  # profile floor unchanged
    gcode = (
        "G21\nG90\nM5\n"
        "M3 S150\n"
        "G1 F60\n"
        "G1 X54.500 Y0.500\n"  # 53.5 mm at F60 = 53.5 s of queued motion
        "M5\n"
    )
    lines = [ln for ln in gcode.splitlines() if ln and not ln.startswith(";")]
    assert job_queued_motion_s(lines, prof) == pytest.approx(30.0)  # model caps at the ceiling
    budget = queued_motion_budget_s(prof, lines)
    assert budget == pytest.approx(30.0)  # was 22.0 before the fix
    assert budget > 22.0
    # a job at/above the profile floor keeps the profile budget (no change in behaviour)
    fast = ["G21", "G90", "M5", "M3 S150", "G1 F600", "G1 X10.000 Y10.000", "M5"]
    assert queued_motion_budget_s(prof, fast) == pytest.approx(22.0)
    # and the ceiling still bounds it
    assert queued_motion_budget_s(prof, lines) <= MAX_QUEUED_MOTION_S


def test_slow_job_survives_the_ok_wait_where_the_profile_only_budget_timed_out(tmp_path):
    # Scaled profile so the test runs in seconds instead of a minute: 20x20 bed with
    # min_feed = feed_max = 1000 -> old profile budget 40 mm / F1000 = 2.4 s (old
    # ok-timeout 3.7 s), while F60 over 4 mm queues 4 s. Old code: GrblTimeout -> watchdog.
    # New code: budget = job's own 4 s -> the trailing M5 is waited for and completes.
    h = Harness(tmp_path)
    prof = json.loads(json.dumps(T1_PRO_DICT))
    prof["id"] = "tiny-bed"
    prof["name"] = "Tiny bed"
    prof["work_area"] = {"x": 20, "y": 20, "units": "mm", "origin": "bottom-left", "margin_mm": 0.5}
    prof["min_feed_mm_per_min"] = 1000
    h.store.save_machine(MachineProfile.from_dict(prof))
    h.store.set_active("tiny-bed")
    h.fake_cls = MovingFake
    h.fake_kwargs = {"laser_sync": True, "run_spindle": 150, "run_feed": 60}
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F60\n"
        "G1 X5.000 Y1.000\n"  # 4 mm at F60 = 4 s of queued motion
        "M5\n"
    )
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    assert d._streamer.motion.max_queued_s == pytest.approx(2.4)
    d.handle(s, "home", {})
    job = h.make_job(gcode=gcode)
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert 4.0 <= d._streamer.motion.max_queued_s < 4.5  # job-derived (4 s move + G0 rapid)
    d.wait_for_job(timeout=15)

    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert d._homed is True


def test_audit_f60_53_5mm_job_completes_without_a_watchdog(tmp_path):
    # The audit's exact geometry: F60 with a 53.5 mm move on the T1 Pro profile. The
    # fake's planner-drain time is compressed (planner_time_scale) so the suite does not
    # sleep for the full 53.5 s; the daemon-side model still sees 53.5 s of queued motion
    # (capped to the 30 s ceiling) and the job must finish Idle with every line acked.
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 60,
                     "planner_time_scale": 0.06, "advance_mm_per_s": 1.0},
        stream_timeout=0.3,
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.25,
    )
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "M3 S150\n"
        "G1 F60\n"
        "G1 X54.500 Y0.500\n"  # 53.5 mm at F60
        "M5\n"
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 7
    assert d._last_job["errors"] == []
    assert elapsed >= 1.0, "the fake should have withheld the trailing M5 ok"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "end_state=Idle" in ev


def test_sync_wait_extends_only_while_the_controller_reports_motion():
    # streamer-level: the budget (1 s) is shorter than the withheld ok (1.8 s).
    # A moving head (advancing WPos) extends the wait and the ok lands; a stationary
    # head on the same timing still times out at the budget.
    def moving(**kw):
        conn = MovingFake(boot_noise=[], laser_sync=True, run_spindle=300, run_feed=60,
                          planner_time_scale=0.6, advance_mm_per_s=1.0)
        s = GrblStreamer(conn, timeout=0.1, max_queued_motion_s=1.0, sync_margin_s=0.1,
                         sync_poll_s=0.02)
        conn.reset_input_buffer()
        s.send_line("M5")
        s.send_line("G1 F60")
        s.send_line("G1 X3.000 Y0.000")  # 3 mm at F60 = 3 s queued; ok is not planned-synced
        return s, conn

    s, conn = moving()
    t0 = time.monotonic()
    res = s.send_line("M5", status_observer=lambda st: None)  # base deadline ~1.2 s
    assert res["ok"] is True
    assert time.monotonic() - t0 >= 1.5, "the wait must have been extended past the budget"
    assert b"?" in b"".join(conn.written)

    static = FakeGrblSerial(boot_noise=[], laser_sync=True, planner_time_scale=0.6)
    s2 = GrblStreamer(static, timeout=0.1, max_queued_motion_s=1.0, sync_margin_s=0.1,
                      sync_poll_s=0.02)
    static.reset_input_buffer()
    s2.send_line("M5")
    s2.send_line("G1 F60")
    s2.send_line("G1 X3.000 Y0.000")
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s2.send_line("M5", status_observer=lambda st: None)
    assert time.monotonic() - t0 < 2.0, "a stationary head must time out at the budget"


def test_prepare_job_keeps_a_slow_preset_feed_and_warns(tmp_path):
    # LBK-34 (was: clamped up to min_feed): a preset slower than the profile floor is
    # used as requested — the clamp up is gone, and the deviation is a preflight warning.
    from laserbeakd.artwork import prepare_job
    from laserbeakd.profiles import MaterialPreset

    h = Harness(tmp_path)
    slow = MaterialPreset.from_dict(
        {
            "schema_version": 1,
            "id": "slowwood",
            "power_s": 300,
            "feed_mm_per_min": 60,  # below the T1 Pro floor of 300
            "passes": 1,
            "thickness_mm": 3.0,
            "match": {"material": "slowwood", "thickness_mm": 3.0, "machine": "hanboost-t1-pro"},
        }
    )
    h.store.save_material(slow)
    src = tmp_path / "rect.svg"
    src.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 10">'
        '<rect x="0" y="0" width="20" height="10"/></svg>',
        encoding="utf-8",
    )
    res = prepare_job(h.roots, src, material="slowwood", thickness_mm=3.0)
    assert res["feed_mm_per_min"] == 60.0  # used as requested, never rewritten to 300
    gcode = (h.roots.jobs_dir / res["job_id"] / "job.gcode").read_text(encoding="utf-8")
    assert "F60" in gcode and "F300" not in gcode
    assert "feed F60 mm/min" in gcode
    codes = {i["code"] for i in res["preflight"]["issues"]}
    assert "feed_below_min_feed" in codes
    assert res["warnings"] and "min_feed_mm_per_min=300" in res["warnings"][0]
    assert "WARNING: preset feed F60 mm/min is below" in gcode


# --------------------------------------------------------------------------- #
# LBK-29: probe is state-mutating (Ctrl-X) but was read-level and ungated
# --------------------------------------------------------------------------- #
def test_probe_is_refused_while_a_job_is_streaming(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"reply_delay": 0.05}, stream_timeout=0.5)
    long_gcode = "G21\nG90\nM5\n" + "".join("G1 X10 Y10 F300\n" for _ in range(20)) + "M5\n"
    d, s, job = h.start_stream(gcode=long_gcode)
    deadline = time.time() + 5
    while time.time() < deadline and d._job is not None and d._job.lines_done < 2:
        time.sleep(0.005)
    assert d.state == "streaming"
    before = len(_written(h))
    reader = h.session("read")
    with pytest.raises(RpcError) as exc:
        d.handle(reader, "probe", {"port": "FAKE0", "settle": 0.01, "timeout": 0.2})
    assert exc.value.code == -32003
    assert "job is running" in exc.value.message
    assert b"\x18" not in _written(h)[before:], "a refused probe must not reset the controller"
    d.handle(reader, "abort", {})
    d.wait_for_job(timeout=5)
    assert any(a["action"] == "probe" and a["result"] == "denied:busy" for a in _audit(h))


def test_probe_is_refused_on_the_attached_port_even_when_idle(tmp_path):
    h = Harness(tmp_path, fake_kwargs={"reset_on_open": False, "banner_on_nudge": False})
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    assert d._homed is True
    reader = h.session("read")
    before = len(_written(h))
    for port in ("FAKE0", "fake0"):  # case-insensitive match on the owned port
        with pytest.raises(RpcError) as exc:
            d.handle(reader, "probe", {"port": port, "settle": 0.01, "timeout": 0.2})
        assert exc.value.code == -32003
        assert "owns that port" in exc.value.message
    assert b"\x18" not in _written(h)[before:]
    assert d._homed is True
    assert any(a["action"] == "probe" and a["result"] == "denied:attached" for a in _audit(h))
    # detaching releases the port; probing it is then a normal, audited probe
    d.detach()
    out = d.handle(reader, "probe", {"port": "FAKE0", "settle": 0.01, "timeout": 0.3})
    assert out["ok"] is True
    rec = [a for a in _audit(h) if a["action"] == "probe"][-1]
    assert rec["result"] == "soft_reset" and rec["args"]["reset_used"] is True
    assert rec["actor"] == reader.actor


def test_probe_reset_on_another_port_clears_homed_and_is_audited(tmp_path):
    # T1 Pro style: attached to FAKE0 (homed), probe FAKE1 which needs a Ctrl-X reset.
    h = Harness(tmp_path)
    per_port: dict[str, list] = {}

    def factory(**kw):
        port = kw.get("port", "FAKE0")
        kw2 = {"boot_noise": []}
        if port == "FAKE1":
            kw2.update(reset_on_open=False, banner_on_nudge=False)  # requires the reset
        f = FakeGrblSerial(**kw2)
        per_port.setdefault(port, []).append(f)
        h.fakes.append(f)
        return f

    h.daemon.serial_factory = factory
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    assert d._homed is True
    reader = h.session("read")
    out = d.handle(reader, "probe", {"port": "FAKE1", "settle": 0.02, "timeout": 0.3})
    assert out["ok"] is True and out["reset_used"] is True
    assert out["banner_source"] == "soft_reset"
    assert b"\x18" in b"".join(per_port["FAKE1"][0].written)
    assert d._homed is False, "a probe reset must not leave homed stale"
    rec = [a for a in _audit(h) if a["action"] == "probe"][-1]
    assert rec["result"] == "soft_reset" and rec["args"]["reset_used"] is True
    assert rec["actor"] == reader.actor


def test_probe_without_reset_leaves_homed_and_writes_no_ctrlx(tmp_path):
    # Non-mutating path unchanged: a board that banners on open needs no reset.
    h = Harness(tmp_path)
    per_port: dict[str, list] = {}

    def factory(**kw):
        port = kw.get("port", "FAKE0")
        f = FakeGrblSerial(boot_noise=[], reset_on_open=(port == "FAKE1"))
        per_port.setdefault(port, []).append(f)
        h.fakes.append(f)
        return f

    h.daemon.serial_factory = factory
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    reader = h.session("read")
    out = d.handle(reader, "probe", {"port": "FAKE1", "settle": 0.02, "timeout": 0.3})
    assert out["ok"] is True and out["reset_used"] is False
    assert out["banner_source"] in ("drain", "nudge")
    assert b"\x18" not in b"".join(per_port["FAKE1"][0].written)
    assert d._homed is True, "a non-mutating probe must not clear homed"
    rec = [a for a in _audit(h) if a["action"] == "probe"][-1]
    assert rec["result"] == "ok" and rec["args"]["reset_used"] is False


def test_probe_timeout_and_settle_are_bounded(tmp_path):
    h = Harness(tmp_path)
    d = h.daemon
    reader = h.session("read")
    out = d.handle(reader, "probe", {"port": "FAKE1", "timeout": 10_000, "settle": 10_000})
    assert out["ok"] is True
    assert out["timeout_s"] == 5.0 and out["settle_s"] == 3.0  # clamped
    assert out["timings"]["settle_s"] == 3.0
    rec = [a for a in _audit(h) if a["action"] == "probe"][-1]
    assert rec["args"]["timeout_s"] == 5.0 and rec["args"]["settle_s"] == 3.0
    # lower bound: negative/zero timeout is clamped, zero settle is allowed
    out2 = d.handle(reader, "probe", {"port": "FAKE2", "timeout": -5, "settle": 0})
    assert out2["timeout_s"] == 0.1 and out2["settle_s"] == 0.0
    for bad in ("soon", None, float("nan")):
        params = {"port": "FAKE3"}
        if bad is not None:
            params["timeout"] = bad
        else:
            params["timeout"] = "x"
        with pytest.raises(RpcError) as exc:
            d.handle(reader, "probe", params)
        assert exc.value.code == -32602
    with pytest.raises(RpcError):
        d.handle(reader, "probe", {"port": "FAKE3", "baud": -1})


def test_mcp_probe_description_is_not_read_only_and_surface_is_16():
    from laserbeakd.mcp import TOOL_DESCRIPTIONS, build_mcp_server

    assert len(TOOL_DESCRIPTIONS) == 16
    desc = TOOL_DESCRIPTIONS["probe"]
    assert "Read-only" not in desc
    assert "NOT read-only" in desc and "reset_used" in desc
    server = build_mcp_server(lambda m, p: {})
    import asyncio

    names = sorted(t.name for t in asyncio.run(server.list_tools()))
    assert len(names) == 16 and "probe" in names
    assert "shutdown" not in names and "grant_access" not in names and "mint_grant" not in names


# --------------------------------------------------------------------------- #
# LBK-30: shutdown at read level + HTTP facade dispatched any method at read level
# --------------------------------------------------------------------------- #
def _http(port, path, payload=None, headers=None, timeout=5):
    import urllib.error
    import urllib.request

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


def test_read_level_shutdown_refused_over_the_rpc_socket(tmp_path):
    from laserbeakd.rpc import DaemonClient, DaemonServer, RpcCallError

    h = Harness(tmp_path)
    server = DaemonServer(h.daemon, port=0)
    server.start()
    try:
        with DaemonClient("127.0.0.1", server.port, timeout=5) as c:
            assert c.call("get_status")["session_level"] == "read"
            with pytest.raises(RpcCallError) as exc:
                c.call("shutdown")
            assert exc.value.code == -32001
            assert "admin-only" in exc.value.message
            # abort stays always-live at read level
            assert c.call("abort")["aborted"] is True
        assert h.daemon.closed is False
        admin_server = DaemonServer(h.daemon, port=0, admin=True, publish=False)
        admin_server.start()
        try:
            with DaemonClient("127.0.0.1", admin_server.port, timeout=5) as c:
                assert c.call("shutdown") == {"ok": True, "was_streaming": False}
            assert h.daemon.closed is True
        finally:
            admin_server.stop()
    finally:
        server.stop()
    recs = _audit(h)
    assert any(r["action"] == "shutdown" and r["result"] == "denied:admin" for r in recs)
    ok = [r for r in recs if r["action"] == "shutdown" and r["result"] == "ok"]
    assert len(ok) == 1
    # the audit names the requesting session, not a generic 'daemon' actor
    assert ok[0]["actor"] == "admin" and ok[0]["args"]["session_id"]
    assert ok[0]["args"]["session_id"] != "daemon"


def test_http_facade_refuses_shutdown_and_privileged_or_unknown_methods(tmp_path):
    from laserbeakd.http_api import HTTP_ALLOWED_METHODS, HttpApiServer
    from laserbeakd.mcp import TOOL_DESCRIPTIONS

    # the facade allowlist is exactly the 16 agent tools plus ping
    assert set(TOOL_DESCRIPTIONS) <= HTTP_ALLOWED_METHODS
    assert HTTP_ALLOWED_METHODS - set(TOOL_DESCRIPTIONS) == {"ping"}
    assert "shutdown" not in HTTP_ALLOWED_METHODS
    assert "grant_access" not in HTTP_ALLOWED_METHODS
    assert "mint_grant" not in HTTP_ALLOWED_METHODS
    assert "arm_job" not in HTTP_ALLOWED_METHODS

    h = Harness(tmp_path)
    d = h.daemon
    server = HttpApiServer(d, host="127.0.0.1", port=0)
    info = server.start()
    try:
        def rpc(method, params=None, headers=None, req_id=1):
            return _http(
                info["port"],
                "/rpc",
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
                headers=headers,
            )[1]

        # ephemeral read session (no header) cannot shut the daemon down or elevate
        for method, params in (
            ("shutdown", {}),
            ("grant_access", {"level": "machine"}),
            ("mint_grant", {"kind": "send", "scope": {"job_id": "x"}}),
            ("arm_job", {"job_id": "x"}),
        ):
            resp = rpc(method, params)
            assert resp["error"]["code"] == -32001, f"{method} was not refused over HTTP"
        assert d.closed is False
        # a persistent header session is still refused (read level)
        hdr = {"X-Laserbeak-Session": "client-a"}
        resp = rpc("shutdown", headers=hdr)
        assert resp["error"]["code"] == -32001 and d.closed is False
        # even a machine-level HTTP session is refused shutdown: admin-only
        server._sessions["client-a"].level = "machine"
        resp = rpc("shutdown", headers=hdr)
        assert resp["error"]["code"] == -32001 and d.closed is False
        # unknown method is a plain method-not-found, and it is not dispatched
        resp = rpc("definitely_not_a_method")
        assert resp["error"]["code"] == -32601 and "not found" in resp["error"]["message"]
        # the per-method access map is enforced at the facade: machine-only tool at read
        resp = rpc("home")
        assert resp["error"]["code"] == -32001
        # allowed agent tools still work at read level
        assert rpc("ping")["result"]["pong"] is True
        assert rpc("get_status")["result"]["state"] == "idle"
        assert rpc("list_jobs")["result"] == {"jobs": []}
        # batch requests are gated item by item
        reqs = [
            {"jsonrpc": "2.0", "id": 10, "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": 11, "method": "shutdown", "params": {}},
        ]
        _, batch = _http(info["port"], "/rpc", reqs)
        by_id = {r["id"]: r for r in batch}
        assert by_id[10]["result"]["pong"] is True
        assert by_id[11]["error"]["code"] == -32001
        assert d.closed is False
        # a notification (no id) for a refused method gets no response and no effect
        _, nothing = _http(
            info["port"], "/rpc",
            {"jsonrpc": "2.0", "method": "shutdown", "params": {}},
        )
        assert nothing.get("error", {}).get("code") in (-32001, None)
        assert d.closed is False
    finally:
        server.stop()
    recs = _audit(h)
    assert any(r["action"] == "shutdown" and r["result"] == "denied:facade" for r in recs)
    assert any(r["action"] == "grant_access" and r["result"] == "denied:facade" for r in recs)
    assert any(r["action"] == "arm_job" and r["result"] == "denied:facade" for r in recs)


def test_admin_shutdown_still_works_after_http_refusal(tmp_path):
    h = Harness(tmp_path)
    d = h.daemon
    admin = Session(actor="admin", admin=True)
    assert d.closed is False
    assert d.handle(admin, "shutdown", {}) == {"ok": True, "was_streaming": False}
    assert d.closed is True
    rec = [r for r in _audit(h) if r["action"] == "shutdown"][-1]
    assert rec["actor"] == "admin" and rec["args"]["session_id"] == admin.id


# --------------------------------------------------------------------------- #
# LBK-31: grouped minors/nits
# --------------------------------------------------------------------------- #
def test_watchdog_reset_ends_an_inflight_long_wait_early(tmp_path):
    # (a) the watchdog soft reset carries the same generation/grace as abort: a worker
    # sitting in a motion-budget-long sync wait (31 s here) must settle within the grace
    # (1.5 s) after the watchdog's lock-free reset, not at the original deadline.
    h = Harness(
        tmp_path,
        fake_kwargs={"laser_sync": True},
        stream_timeout=0.3,
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.25,
    )
    d, s, job = h.start_stream(gcode=CRAFTED_PARK)
    deadline = time.time() + 5
    while time.time() < deadline and d._job is not None and d._job.lines_done < 7:
        time.sleep(0.005)
    assert d.state == "streaming"
    t0 = time.monotonic()
    d.client_disconnected(s)  # watchdog from another thread while M5's wait is in flight
    done = d.wait_for_job(timeout=10)
    elapsed = time.monotonic() - t0
    assert done is True
    assert elapsed < 6.0, f"worker waited {elapsed:.2f}s after the watchdog reset (was ~31 s)"
    assert d.state == "error"
    assert d._last_job["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: client_disconnected offending_line=M5" in ev
    assert "< reset by watchdog: no ok for in-flight line after soft reset" in ev
    assert "< timeout:" not in ev
    assert b"\x18" in _written(h)
    assert d._homed is False


def test_shutdown_handles_a_stuck_worker_without_raising(tmp_path):
    # (b) wait_for_job reports the worker's exit state; shutdown records a stuck join and
    # closes the port anyway instead of raising or waiting forever.
    import threading

    h = Harness(tmp_path)
    d = h.daemon
    assert d.wait_for_job(timeout=0.1) is True  # no worker yet

    sleeper = threading.Thread(target=lambda: time.sleep(5.0), daemon=True)
    sleeper.start()
    d._stream_thread = sleeper
    assert d.wait_for_job(timeout=0.02) is False  # still alive
    real_wait = d.wait_for_job
    d.wait_for_job = lambda timeout=5.0: False  # simulate the full 5 s join timing out
    try:
        res = d.handle(h.admin, "shutdown", {})
        assert res == {"ok": True, "was_streaming": False, "worker_stuck": True}
    finally:
        d.wait_for_job = real_wait
        sleeper.join(timeout=0.01)
    assert d.closed is True and d._streamer is None
    recs = _audit(h)
    assert any(r["action"] == "shutdown_worker_stuck" for r in recs)
    done = [r for r in recs if r["action"] == "shutdown" and r["result"] == "ok"][-1]
    assert done["args"]["worker_stuck"] is True


def test_worker_settles_cleanly_when_the_port_closes_underneath_it(tmp_path):
    # (b) a closed port must not raise an uncaught OSError out of the stream thread
    import threading

    class CloseRaisesFake(FakeGrblSerial):
        def readline(self):
            if self.closed:
                raise OSError("port is closed")
            return super().readline()

    h = Harness(tmp_path, fake_cls=CloseRaisesFake, fake_kwargs={"reply_delay": 0.02})
    errors: list[str] = []
    orig_hook = threading.excepthook
    threading.excepthook = lambda args: errors.append(repr(args.exc_value))
    try:
        gcode = "G21\nG90\nM5\n" + "".join("G1 X10 Y10 F300\n" for _ in range(15)) + "M5\n"
        d, s, job = h.start_stream(gcode=gcode)
        deadline = time.time() + 5
        while time.time() < deadline and d._job is not None and d._job.lines_done < 3:
            time.sleep(0.005)
        assert d.state == "streaming"
        d._streamer.close()  # close the port underneath the worker
        assert d.wait_for_job(timeout=5) is True
    finally:
        threading.excepthook = orig_hook
    assert errors == [], f"uncaught exception in stream thread: {errors}"
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "Error"
    assert any("serial error" in e for e in result["errors"])
    assert d.state == "error"


def test_ping_is_gated_on_closed_daemon(tmp_path):
    # (c) a closed daemon refuses ping like everything else except abort/admin shutdown
    h = Harness(tmp_path)
    d = h.daemon
    reader = h.session("read")
    assert d.handle(reader, "ping", {})["pong"] is True
    assert d.handle(h.admin, "shutdown", {}) == {"ok": True, "was_streaming": False}
    with pytest.raises(RpcError) as exc:
        d.handle(reader, "ping", {})
    assert exc.value.code == -32004 and "shut down" in exc.value.message
    assert d.handle(reader, "abort", {})["aborted"] is True  # abort stays live
    recs = _audit(h)
    assert any(r["action"] == "ping" and r["result"] == "denied:closed" for r in recs)
    # ping is deliberately not audited while the daemon is open
    h2 = Harness(tmp_path / "open")
    r2 = h2.session("read")
    h2.daemon.handle(r2, "abort", {})  # writes an audit record so the log exists
    h2.daemon.handle(r2, "ping", {})
    assert not any(r["action"] == "ping" for r in _audit(h2))


def test_validate_stream_line_rejects_zero_and_negative_feed(tmp_path):
    # (d) GRBL errors on F0 / negative F on a motion line -> fail closed at the gate
    p = MachineProfile.from_dict(T1_PRO_DICT)
    for bad in ("G1 X10 Y10 F0", "G1 F0", "G0 X10 Y10 F0", "G1 X10 Y10 F-5", "g1 x10 y10 f0"):
        v = validate_stream_line(bad, p, True)
        assert v is not None and "must be > 0" in v, f"{bad} should be rejected, got {v!r}"
    # positive feeds still pass
    assert validate_stream_line("G1 X10 Y10 F0.5", p, True) is None
    assert validate_stream_line("G1 F300", p, True) is None
    # and the send path stops the beam instead of streaming the bad line
    h = Harness(tmp_path)
    d, s, job = h.start_stream(gcode="G21\nG90\nM3 S400\nG1 X10 Y10 F0\nM5\n")
    d.wait_for_job(timeout=5)
    result = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert result["end_state"] == "GuardViolation"
    assert any("must be > 0" in e for e in result["errors"])
    assert b"F0\n" not in _written(h)
    assert b"\x18" in _written(h)
