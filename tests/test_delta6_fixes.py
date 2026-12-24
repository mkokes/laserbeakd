"""Regression tests for the delta-5 audit follow-ups (LBK-42..LBK-45).

Each test runs on the fake serial harness (no hardware). The shapes under test:

- LBK-42 / D5-1: the progress yardstick is the feed of the segment the head is executing
  (head of MotionModel's queued-motion FIFO), not the min over the whole backlog.
- LBK-43 / D5-2: the sync-wait extension cap is derived per job from the configured base,
  never ratcheted from the previous job's derived cap.
- LBK-44 / D5-3 + D5-4: feeds below F3 are documented as stopped on a compliant board;
  feed-only evidence (no-position board) is bounded by the base cap, not the job cap.
- LBK-45 / D5-7: any line with queued motion gets the motion-aware ok-wait, so a slow
  vector job that fills GRBL's 16-block planner no longer trips ok_timeout.
"""

import json
import time

import pytest
from test_delta2_fixes import Harness, MovingFake
from test_delta4_fixes import NoPositionFake

from laserbeakd.daemon import job_motion_time_s, sync_extension_cap_s
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT
from laserbeakd.transport import (
    MAX_SYNC_EXTENSION_S,
    GrblStreamer,
    GrblTimeout,
    HeadProgress,
    MotionModel,
    required_rate_mm_s,
)

F300_PLUS_F1_MICRO_SEGMENT = (
    "G21\n"
    "G90\n"
    "M5\n"
    "G0 X1.000 Y1.000\n"
    "M3 S150\n"
    "G1 F300\n"
    "G1 X31.000 Y1.000\n"  # 30 mm at F300 = 6.0 s
    "G1 F1\n"
    "G1 X31.001 Y1.001\n"  # 0.0014 mm at F1 = 0.085 s, queued behind the fast move
    "M5\n"
)


def _audit(h):
    path = h.roots.logs_dir / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _written(h, idx=-1):
    return b"".join(h.fakes[idx].written)


def _result(job):
    return json.loads(job.result_path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# LBK-42 / D5-1: the yardstick is the feed of the segment the head is executing
# --------------------------------------------------------------------------- #
def test_motion_model_yardstick_is_the_segment_the_head_is_executing():
    # rev probe P4: the min over the whole backlog let a 0.0014 mm F1 segment lower the
    # required rate to 0.045 mm/s for the whole ~6 s F300 drain. The yardstick is now the
    # head of the queued-motion FIFO — the segment the head is executing right now.
    m = MotionModel(rapid_feed_mm_per_min=1000.0)
    m.note("G0 X1.000 Y1.000", 0.0)  # the rapid to the start point (not a G1 segment)
    m.note("G1 F300", 0.0)
    m.note("G1 X31.000 Y1.000", 0.0)  # 30 mm at F300 = 6.0 s queued
    assert m.expected_feed_mm_per_min() == 300.0
    m.note("G1 F1", 0.0)
    m.note("G1 X31.001 Y1.001", 0.0)  # 0.085 s at F1, behind the fast move
    assert m.expected_feed_mm_per_min() == 300.0, "a slow segment behind must not lower it"
    # 1.1 s in: the head is still executing the F300 segment
    m.remaining(1.1)
    assert m.expected_feed_mm_per_min() == 300.0
    # 6.05 s in: the F300 segment is done and the head is on the F1 segment
    m.remaining(6.05)
    assert m.backlog_s > 0.0
    assert m.expected_feed_mm_per_min() == 1.0

    # a mixed-feed job: the yardstick follows the pass the head is in
    mixed = MotionModel(rapid_feed_mm_per_min=1000.0)
    mixed.note("G0 X1.000 Y1.000", 0.0)
    mixed.note("G1 F20", 0.0)
    mixed.note("G1 X1.500 Y1.000", 0.0)  # 0.5 mm at F20 = 1.5 s
    assert mixed.expected_feed_mm_per_min() == 20.0
    mixed.note("G1 F100", 1.6)  # the slow pass has drained by now
    assert mixed.expected_feed_mm_per_min() == 100.0
    mixed.note("G1 X2.500 Y1.000", 1.6)  # 1 mm at F100 = 0.6 s
    assert mixed.expected_feed_mm_per_min() == 100.0

    conn = FakeGrblSerial(boot_noise=[], laser_sync=True)
    s = GrblStreamer(conn, timeout=0.1, sync_poll_s=0.02)
    s.motion.note("G1 F300")
    s.motion.note("G1 X31.000 Y1.000")
    s.motion.note("G1 F1")
    s.motion.note("G1 X31.001 Y1.001")
    assert s.expected_rate_mm_s() == pytest.approx(5.0)


def test_f300_move_with_a_f1_micro_segment_behind_still_trips_the_creep(tmp_path):
    # rev probe P4 at daemon level: 30 mm at F300 (6 s queued) with a 0.0014 mm F1
    # segment behind it and a head creeping at 0.1 mm/s (2 % of the commanded 5 mm/s).
    # Before LBK-42 the backlog min made the required rate 0.045 mm/s for the whole drain
    # and the job completed 10/10; now the yardstick is the F300 segment the head is
    # actually executing, so the in-wait rule trips laser_on_no_motion.
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 300,
            "advance_mm_per_s": 0.1,  # the creep
            "planner_time_scale": 3.0,  # the trailing M5 ok is held ~18 s
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.8,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=F300_PLUS_F1_MICRO_SEGMENT)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0, f"the creep took {elapsed:.2f}s to trip (the ok lands at ~18 s)"
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    assert result["lines_ok"] == 9 and result["lines_total"] == 10
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert "ok_timeout" not in ev
    assert b"!" in _written(h) and b"\x18" in _written(h)
    assert d._homed is False
    rec = [a for a in _audit(h) if a["action"] == "intervene"][-1]
    motion = rec["args"]["motion"]
    assert motion["expected_rate_mm_s"] == pytest.approx(5.0), "judged against F300, not F1"
    assert motion["required_rate_mm_s"] == pytest.approx(0.45)
    assert motion["observed_rate_mm_s"] == pytest.approx(0.1, abs=0.05)
    assert motion["moved"] is False


def test_f300_move_with_a_f1_micro_segment_completes_on_a_head_at_the_commanded_feed(tmp_path):
    # the same job with a head actually moving at F300 (5 mm/s) completes — the head-of-
    # queue yardstick does not false-trip a healthy fast move
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 300,
            "advance_mm_per_s": 300 / 60.0,
            "planner_time_scale": 0.2,  # the trailing M5 ok lands at ~1.2 s
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.8,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=F300_PLUS_F1_MICRO_SEGMENT)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed >= 1.0, "the fake should have held the trailing M5 ok for the move"
    assert d.state == "idle"
    assert d._last_job["state"] == "done" and d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 10
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev and "laser_on_no_motion" not in ev
    assert d._homed is True


def test_parked_head_still_trips_with_a_low_feed_segment_behind(tmp_path):
    # a genuinely stopped head trips the in-wait rule even with the low-feed segment
    # queued behind the fast one (zero movement is never progress)
    h = Harness(
        tmp_path,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 0,
            "planner_time_scale": 3.0,
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.8,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=F300_PLUS_F1_MICRO_SEGMENT)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    rec = [a for a in _audit(h) if a["action"] == "intervene"][-1]
    motion = rec["args"]["motion"]
    assert motion["moved"] is False
    assert motion["observed_rate_mm_s"] == pytest.approx(0.0, abs=1e-6)
    assert motion["expected_rate_mm_s"] == pytest.approx(5.0)
    assert d._homed is False


MIXED_FEED_JOB = (
    "G21\n"
    "G90\n"
    "M5\n"
    "G0 X1.000 Y1.000\n"
    "M3 S150\n"
    "G1 F20\n"
    "G1 X1.150 Y1.000\n"  # 0.15 mm at F20 = 0.45 s (engrave pass)
    "G1 X1.400 Y1.000 S200\n"  # 0.25 mm at F20 = 0.75 s; S change -> planner-synced
    "G1 F100\n"
    "G1 X2.400 Y1.000\n"  # 1 mm at F100 = 0.6 s (cut pass)
    "G1 X3.400 Y1.000 S250\n"  # 1 mm at F100 = 0.6 s; planner-synced
    "G1 X4.400 Y1.000\n"  # 1 mm at F100 = 0.6 s
    "M5\n"
)


def test_mixed_feed_job_judges_the_fast_pass_against_the_fast_feed(tmp_path):
    # A normal mixed-feed job: engrave at F20, then cut at F100. The backlog min judged
    # the whole cut pass at the F20 bar (0.15 mm/s), so a 0.3 mm/s creep during the cut
    # was never caught. The yardstick is now the feed of the segment being executed: the
    # F20 pass completes on a 0.3 mm/s head, then the F100 pass trips.
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 100,
            "advance_mm_per_s": 0.3,  # progress for F20 (0.15), a creep for F100 (0.45)
            "planner_time_scale": 1.1,
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.6,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=MIXED_FEED_JOB)
    t0 = time.monotonic()
    d.wait_for_job(timeout=25)
    elapsed = time.monotonic() - t0

    assert elapsed < 8.0
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    # the F20 pass (lines 7-8) is behind it; the trip is in the wait for the F100 pass
    assert result["lines_ok"] == 10 and result["lines_total"] == 13
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=G1 X3.400 Y1.000 S250" in ev
    assert "ok_timeout" not in ev
    rec = [a for a in _audit(h) if a["action"] == "intervene"][-1]
    motion = rec["args"]["motion"]
    assert motion["expected_rate_mm_s"] == pytest.approx(100 / 60.0, abs=1e-3)
    assert motion["required_rate_mm_s"] == pytest.approx(0.45)
    assert motion["moved"] is False
    assert d._homed is False


def test_mixed_feed_job_completes_on_a_head_at_the_commanded_feeds(tmp_path):
    # the same job with a head tracking its commanded feeds (F20 then F100) completes
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 100,
            "advance_mm_per_s": 100 / 60.0,
            "planner_time_scale": 1.1,
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.6,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=MIXED_FEED_JOB)
    t0 = time.monotonic()
    d.wait_for_job(timeout=25)
    elapsed = time.monotonic() - t0

    assert elapsed >= 2.0, "the fake should have held the synced ok's for the slow passes"
    assert d.state == "idle"
    assert d._last_job["state"] == "done" and d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 13
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev and "laser_on_no_motion" not in ev
    assert d._homed is True


# --------------------------------------------------------------------------- #
# LBK-46 / D6-1: the FIFO yardstick advances by wall time during an ok-wait
# --------------------------------------------------------------------------- #
class _ScheduledMovingFake(MovingFake):
    """MovingFake whose head speed follows a `(duration_s, mm_per_s)` schedule."""

    def __init__(self, *, feed_schedule: list[tuple[float, float]], **kw):
        self._schedule = list(feed_schedule)
        self._run_started_at: float | None = None
        super().__init__(advance_mm_per_s=0.0, **kw)

    def _status_line(self) -> str:
        if self.state == "Run":
            now = time.monotonic()
            if self._run_started_at is None:
                self._run_started_at = now
                self._adv_at = now
            elapsed = now - self._run_started_at
            acc = 0.0
            rate = self._schedule[-1][1]
            for dur, spd in self._schedule:
                acc += dur
                if elapsed < acc:
                    rate = spd
                    break
            self._advance = rate
        return super()._status_line()


def test_expected_feed_advances_fifo_by_wall_time_without_external_drain():
    m = MotionModel(rapid_feed_mm_per_min=1000.0)
    m.note("G1 F300", 0.0)
    m.note("G1 X2.500 Y0.000", 0.0)  # 2.5 mm at F300 = 0.5 s
    m.note("G1 F20", 0.0)
    m.note("G1 X3.500 Y0.000", 0.0)  # 1.0 mm at F20 = 3.0 s
    assert m.expected_feed_mm_per_min(0.2) == 300.0
    assert m.expected_feed_mm_per_min(0.6) == 20.0


def test_fast_to_slow_sync_wait_does_not_false_trip_healthy_head(tmp_path):
    # rev probe P1: fast pass (F300, 0.5 s) -> slow pass (F20, 3.0 s) -> M5 in one
    # planner-synced wait, with the head moving at each segment's commanded feed.
    # A frozen yardstick stays at F300 (required 0.45 mm/s) and false-trips at 1.2 s;
    # advancing the FIFO by wall time switches to F20 at 0.5 s and completes done/Idle.
    gcode = (
        "G21\nG90\nM5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F300\n"
        "G1 X3.500 Y1.000\n"  # 2.5 mm at F300 = 0.5 s
        "G1 F20\n"
        "G1 X4.500 Y1.000\n"  # 1.0 mm at F20 = 3.0 s
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=_ScheduledMovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 20,
            "feed_schedule": [(0.5, 300 / 60.0), (10.0, 20 / 60.0)],
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=1.2,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed >= 3.0
    assert d.state == "idle"
    assert d._last_job["state"] == "done" and d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 10
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev and "laser_on_no_motion" not in ev
    assert d._homed is True


def test_slow_to_fast_sync_wait_catches_creep_in_fast_pass(tmp_path):
    # rev probe P2: slow pass (F20, 0.9 s) -> fast pass (F300, 2.5 s) -> M5 in one
    # planner-synced wait, with the head creeping at 0.2 mm/s (passes F20's 0.15 bar,
    # fails F300's 0.45 bar). Advancing the FIFO catches the creep once F300 starts.
    gcode = (
        "G21\nG90\nM5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F20\n"
        "G1 X1.300 Y1.000\n"  # 0.3 mm at F20 = 0.9 s
        "G1 F300\n"
        "G1 X13.800 Y1.000\n"  # 12.5 mm at F300 = 2.5 s
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 300,
            "advance_mm_per_s": 0.2,
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.6,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    rec = [a for a in _audit(h) if a["action"] == "intervene"][-1]
    motion = rec["args"]["motion"]
    assert motion["expected_rate_mm_s"] == pytest.approx(5.0)
    assert motion["required_rate_mm_s"] == pytest.approx(0.45)
    assert motion["moved"] is False
    assert d._homed is False


# --------------------------------------------------------------------------- #
# LBK-43 / D5-2: the extension cap is derived per job from the configured base
# --------------------------------------------------------------------------- #
def test_sync_extension_cap_is_derived_from_the_base_not_the_last_job():
    conn = FakeGrblSerial(boot_noise=[], laser_sync=True)
    s = GrblStreamer(conn, timeout=0.1, max_sync_extension_s=0.5)
    assert s.base_sync_extension_s == 0.5 and s.max_sync_extension_s == 0.5
    assert s.apply_sync_extension_cap(4.0) == 4.0  # max(base 0.5, 4.0)
    assert s.base_sync_extension_s == 0.5, "the derived cap must never become the base"
    assert s.apply_sync_extension_cap(1.0) == 1.0, "a later job is derived from the base"
    assert s.apply_sync_extension_cap(0.2) == 0.5, "the configured base is the floor"
    # setting the cap is configuring the base (an operator/test knob)
    s.max_sync_extension_s = 2.0
    assert s.base_sync_extension_s == 2.0 and s.max_sync_extension_s == 2.0


def test_extension_cap_does_not_ratchet_across_jobs_on_one_attachment(tmp_path):
    # rev probe P5: the cap took max() with the previously derived value, so a 109 s job
    # left a 218 s cap for every later (even 1 s) job until re-attach.
    h = Harness(tmp_path, stream_timeout=0.3, watchdog_interval=0.05)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    assert d._streamer.base_sync_extension_s == MAX_SYNC_EXTENSION_S == 60.0

    big = (
        "G21\nG90\nM5\nM3 S150\n"
        "G1 F30\n"
        "G1 X54.000 Y1.000\n"  # 54 mm at F30 = 108 s of commanded motion
        "M5\n"
    )
    small = (
        "G21\nG90\nM5\nG0 X1.000 Y1.000\nM3 S150\n"
        "G1 F60\n"
        "G1 X2.000 Y1.000\n"  # 1 mm at F60 = 1.0 s (+ the G0 rapid = ~1.09 s)
        "M5\n"
    )

    def run(gcode, slug):
        job = h.make_job(gcode=gcode, slug=slug)
        d.handle(s, "arm_job", {"job_id": job.job_id})
        token = h.mint("send", {"job_id": job.job_id})
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
        assert d.wait_for_job(timeout=15) is True
        assert d._last_job["state"] == "done", f"{slug} did not complete: {d._last_job}"
        return job

    prof = MachineProfile.from_dict(T1_PRO_DICT)
    big_motion = job_motion_time_s(big.splitlines(), prof)
    run(big, "big")
    assert big_motion == pytest.approx(108.0, abs=6.0)
    assert d._streamer.max_sync_extension_s == pytest.approx(2.0 * big_motion, rel=1e-3)
    assert d._streamer.max_sync_extension_s > 200.0
    assert d._streamer.base_sync_extension_s == 60.0, "the base cap must not be ratcheted"

    # Seed the fake as already-settled after `big` (laser_sync=False leaves 60s in planner)
    h.fakes[0]._planner_s = 0.0
    h.fakes[0]._blocks.clear()
    h.fakes[0]._motion_running = False
    h.fakes[0].state = "Idle"
    small_motion = job_motion_time_s(small.splitlines(), prof)
    run(small, "small")
    assert small_motion == pytest.approx(1.09, abs=0.05)
    assert d._streamer.max_sync_extension_s == pytest.approx(60.0), (
        "the 1.1 s job must get max(base 60, 2 x 1.1), not the 218 s the big job derived"
    )
    assert d._streamer.max_sync_extension_s == pytest.approx(
        sync_extension_cap_s(small_motion, MAX_SYNC_EXTENSION_S)
    )
    assert d._streamer.base_sync_extension_s == 60.0
    # the same attachment is still usable (no re-attach needed for the rule to hold)
    assert d._port == "FAKE0"


# --------------------------------------------------------------------------- #
# LBK-44 / D5-3 + D5-4: the F3 floor is documented; feed-only evidence is bounded
# by the base cap, not the job-scaled one
# --------------------------------------------------------------------------- #
def test_the_feed_only_required_rate_floors_at_zero_not_at_f3():
    # D5-3: the 0.05 mm/s floor is a hard cutoff for a POSITION-reporting board (F1/F2
    # are treated as stopped). The feed-only heuristic of a no-position board has no
    # floor: any reported feed at least half the commanded one counts.
    assert required_rate_mm_s(1 / 60.0) == pytest.approx(0.05)  # F1: floored
    assert required_rate_mm_s(2 / 60.0) == pytest.approx(0.05)  # F2: floored
    assert required_rate_mm_s(3 / 60.0) == pytest.approx(0.05)  # F3 == the floor
    assert required_rate_mm_s(5 / 60.0) == pytest.approx(0.05)
    assert required_rate_mm_s(1 / 60.0, floor_mm_s=0.0) == pytest.approx((1 / 60.0) * 0.5)
    # a compliant F1/F2 head is below the 0.05 mm/s floor -> not progress (documented)
    f2 = HeadProgress()
    f2.note((0.0, 0.0, 0.0), 0.0)
    assert f2.note((2 / 60.0 * 0.2, 0.0, 0.0), 0.2, expected_rate_mm_s=2 / 60.0) is False
    f3 = HeadProgress()
    f3.note((0.0, 0.0, 0.0), 0.0)
    assert f3.note((3 / 60.0 * 0.2, 0.0, 0.0), 0.2, expected_rate_mm_s=3 / 60.0) is True


def test_implausible_feed_only_evidence_does_not_extend_wait():
    # LBK-47 / D6-2: a no-position board reporting FS:300 while commanded F1 is
    # implausible (> 2x commanded) and must NOT extend the wait at all.
    conn = NoPositionFake(
        boot_noise=[], laser_sync=True, run_spindle=150, run_feed=300,
        planner_time_scale=1000.0,
    )
    s = GrblStreamer(
        conn, timeout=0.2, max_queued_motion_s=0.5, sync_margin_s=0.1,
        sync_poll_s=0.02, max_sync_extension_s=0.4,
    )
    conn.reset_input_buffer()
    s.apply_sync_extension_cap(10.0)
    s.send_line("M5")
    s.send_line("G1 F1")
    s.send_line("G1 X2.000 Y0.000")
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("M5", status_observer=lambda st: None)
    elapsed = time.monotonic() - t0
    base = 0.2 + 0.5 + 0.1  # timeout + queued-motion budget + margin
    assert elapsed >= base - 0.1
    assert elapsed < base + 0.3, f"implausible FS:300 extended wait to {elapsed:.2f}s (base {base:.2f})"
    assert b"?" in b"".join(conn.written)


def test_parked_no_position_board_reporting_fs300_trips_watchdog(tmp_path):
    # LBK-47 / D6-2: commanded F1, parked no-position board reporting FS:300.
    # Because FS:300 is > 2x commanded F1, it is rejected immediately and the in-wait
    # watchdog trips laser_on_no_motion instead of waiting out an extended timeout.
    gcode = (
        "G21\nG90\nM5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F1\n"
        "G1 X1.020 Y1.000\n"
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=NoPositionFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 300,
            "planner_time_scale": 10.0,
        },
        stream_timeout=0.3,
        watchdog_interval=0.05,
        in_wait_no_motion_s=0.6,
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert "ok_timeout" not in ev
    assert b"!" in _written(h) and b"\x18" in _written(h)
    assert d._homed is False


def test_honest_slow_no_position_job_keeps_job_scaled_cap_and_completes(tmp_path):
    # rev probe P3 (LBK-47 / D6-2): 2 mm at F12 (= 10 s motion, compressed to ~2.5 s
    # with planner_time_scale=0.25), honest FS:12, base cap 0.4 s, job-scaled cap > 2.5 s.
    # Must keep the job-scaled cap and complete done/Idle without GrblTimeout.
    gcode = (
        "G21\nG90\nM5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F12\n"
        "G1 X3.000 Y1.000\n"  # 2 mm at F12 = 10 s commanded motion
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=NoPositionFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 12,
            "planner_time_scale": 0.25,  # M5 ok lands at ~2.5 s
        },
        stream_timeout=0.3,
        watchdog_interval=0.05,
        in_wait_no_motion_s=0.6,
    )
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    d._streamer.sync_margin_s = 0.1
    d._streamer.max_sync_extension_s = 0.4  # base cap 0.4 s < 2.5 s wait
    job = h.make_job(gcode=gcode)
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    # Force a small queued budget (0.4 s) so base + base_cap (~1.2 s) < 2.5 s wait
    d._streamer.motion.max_queued_s = 0.4
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert d.wait_for_job(timeout=20) is True
    assert d.state == "idle"
    assert d._last_job["state"] == "done" and d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    assert d._homed is True


def test_honest_slow_no_position_streamer_exceeds_base_cap():
    # Exact P3 streamer shape: base_cap 0.4 s, queued budget 0.4 s, base timeout 0.2 s,
    # margin 0.1 s -> base + base_cap = 1.1 s. Honest FS:12 on F12 takes ~2.0 s and
    # completes using the job-scaled cap (5.0 s) instead of timing out at 1.1 s.
    conn = NoPositionFake(
        boot_noise=[], laser_sync=True, run_spindle=150, run_feed=12,
        planner_time_scale=0.2,  # 10 s F12 -> 2.0 s
    )
    s = GrblStreamer(
        conn, timeout=0.2, max_queued_motion_s=0.4, sync_margin_s=0.1,
        sync_poll_s=0.05, max_sync_extension_s=0.4,
    )
    conn.reset_input_buffer()
    s.apply_sync_extension_cap(5.0)
    s.send_line("M5")
    s.send_line("G1 F12")
    s.send_line("G1 X2.000 Y0.000")  # 2 mm at F12 = 10 s
    res = s.send_line("M5", status_observer=lambda st: None)
    assert res["ok"] is True


# --------------------------------------------------------------------------- #
# LBK-45 / D5-7: the motion-aware ok-wait covers any line with queued motion
# --------------------------------------------------------------------------- #
# A slow VECTOR job: consecutive G1 lines at F20, each 2 mm = 6 s of motion — longer
# than stream_timeout (0.1 s in these tests, 5 s at production default). The fake models
# GRBL's 16-block planner, so the 17th line's ok is withheld until a block finishes.
SLOW_VECTOR_LINES = (
    ["G21", "G90", "M5", "G0 X1.000 Y1.000", "M3 S150", "G1 F20"]
    + [f"G1 X{1.0 + 2.0 * i:.3f} Y1.000" for i in range(1, 21)]
    + ["M5"]
)
SLOW_VECTOR_JOB = "\n".join(SLOW_VECTOR_LINES) + "\n"


def test_slow_vector_job_of_long_g1_lines_completes_without_ok_timeout(tmp_path):
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "planner_blocks": 16,  # GRBL's 16-block planner
            "run_spindle": 150,
            "run_feed": 20,
            "advance_mm_per_s": 20 / 60.0,  # the head at the commanded F20
            "planner_time_scale": 0.03,  # a 6 s F20 block takes 0.18 s in the fake
        },
        stream_timeout=0.1,  # shorter than one block: the old flat wait timed out
        watchdog_interval=0.05,
    )
    d, s, job = h.start_stream(gcode=SLOW_VECTOR_JOB)
    t0 = time.monotonic()
    d.wait_for_job(timeout=30)
    elapsed = time.monotonic() - t0

    assert elapsed < 12.0, f"the vector job took {elapsed:.2f}s"
    assert d.state == "idle"
    assert d._last_job["state"] == "done" and d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == len(SLOW_VECTOR_LINES)
    assert d._last_job["errors"] == []
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev and "ok_timeout" not in ev
    assert d._homed is True
    # the wait for the blocked line was extended (and the in-wait poll ran)
    assert b"?" in _written(h)


def test_slow_vector_job_with_a_parked_head_still_trips_bounded(tmp_path):
    # same full-planner vector job on a parked head with the beam on: the extended wait
    # is still guarded by the in-wait no-motion rule and trips bounded
    h = Harness(
        tmp_path,
        fake_kwargs={
            "laser_sync": True,
            "planner_blocks": 16,
            "run_spindle": 150,
            "run_feed": 20,
            "planner_time_scale": 0.03,
        },
        stream_timeout=0.1,
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.4,
    )
    d, s, job = h.start_stream(gcode=SLOW_VECTOR_JOB)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0, f"the parked head took {elapsed:.2f}s to trip"
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=G1 X" in ev
    assert "ok_timeout" not in ev, "the intervention must happen inside the extended wait"
    assert b"!" in _written(h) and b"\x18" in _written(h)
    assert d._homed is False
    rec = [a for a in _audit(h) if a["action"] == "intervene"][-1]
    motion = rec["args"]["motion"]
    assert motion["moved"] is False
    assert motion["expected_rate_mm_s"] == pytest.approx(20 / 60.0, abs=1e-3)
    assert motion["required_rate_mm_s"] == pytest.approx(0.15, abs=1e-3)


def test_dead_board_on_a_moving_line_wait_still_times_out_bounded():
    # streamer-level: a non-synced G1 line with 0.4 s of queued motion on a silent board.
    # The wait is extended by the queued motion (0.2 timeout + 0.4 budget + 0.05 margin =
    # 0.65 s) and is still bounded — no status samples arrive, so nothing extends it.
    conn = FakeGrblSerial(boot_noise=[], stall_after=0)
    s = GrblStreamer(
        conn, timeout=0.2, max_queued_motion_s=0.4, sync_margin_s=0.05,
        sync_poll_s=0.02, max_sync_extension_s=0.1,
    )
    conn.reset_input_buffer()
    s.motion.note("M3 S150")
    s.motion.note("G1 F300")
    s.motion.note("G1 X1.000 Y0.000")  # 1 mm at F300 = 0.2 s
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        # a plain motion line (not planner-synced) with queued motion behind it
        s.send_line("G1 X2.000 Y0.000", status_observer=lambda st: None)
    elapsed = time.monotonic() - t0
    base = 0.2 + 0.4 + 0.05
    assert elapsed >= base - 0.05, f"wait ended before the queued-motion budget: {elapsed:.2f}s"
    assert elapsed < base + 0.1 + 0.5, f"dead-board wait was not bounded: {elapsed:.2f}s"
    assert b"?" in b"".join(conn.written), "the in-wait poll must run for a moving line"


def test_flat_wait_for_a_line_with_no_queued_motion_is_unchanged():
    # a G-code line with no motion queued keeps the flat stream_timeout: nothing to wait
    # for, nothing to poll
    conn = FakeGrblSerial(boot_noise=[], stall_after=0)
    s = GrblStreamer(conn, timeout=0.2, max_queued_motion_s=5.0, sync_margin_s=0.05,
                     sync_poll_s=0.02)
    conn.reset_input_buffer()
    seen: list[dict] = []
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("G21", status_observer=lambda st: seen.append(st))
    elapsed = time.monotonic() - t0
    assert elapsed < 0.6
    assert seen == [] and b"?" not in b"".join(conn.written)


# --------------------------------------------------------------------------- #
# LBK-48 / D6-3..D6-8: FIFO/backlog accounting, job reset, per-job budget, fake
# --------------------------------------------------------------------------- #
def test_fifo_not_cleared_when_capped_backlog_reaches_zero():
    # D6-3 / rev probe P4: a 108 s F30 block saturates backlog_s at 30 s, so at t=31
    # backlog_s drains to 0 while 77 s of the F30 block is still executing. The FIFO
    # must NOT be cleared prematurely or fall back to a later modal F100.
    m = MotionModel(rapid_feed_mm_per_min=1000.0, max_queued_s=30.0)
    m.note("G1 F30", 0.0)
    m.note("G1 X54.000 Y0.000", 0.0)  # 54 mm at F30 = 108 s; backlog capped to 30 s
    assert m.backlog_s == pytest.approx(30.0)
    m.note("G1 F100", 31.0)
    assert m.backlog_s == 0.0
    assert m.expected_feed_mm_per_min(31.0) == 30.0


def test_rpc_send_resets_motion_model_between_jobs(tmp_path):
    # D6-3: a new job via rpc_send resets MotionModel so a leftover FIFO tail from a
    # previous job cannot carry over.
    h = Harness(tmp_path, stream_timeout=0.3, watchdog_interval=0.05)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    # Seed stale state in MotionModel as if a previous job left an un-drained tail
    d._streamer.motion.note("G1 F10")
    d._streamer.motion.note("G1 X50.000 Y0.000")
    assert len(d._streamer.motion._queued_segments) == 1

    job = h.make_job(gcode="G21\nG90\nM5\nG0 X1.000 Y1.000\nM5\n", slug="clean")
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    assert d.wait_for_job(timeout=10) is True
    assert d._last_job["state"] == "done"
    assert len(d._streamer.motion._queued_segments) == 0


def test_per_job_extension_budget_is_cumulative_across_waits():
    # D6-5: max_sync_extension_s is a per-job cumulative budget across waits, not
    # multiplied by N lines; apply_sync_extension_cap resets it for the next job.
    conn = MovingFake(
        boot_noise=[], laser_sync=True, run_spindle=150, run_feed=60,
        advance_mm_per_s=1.0, planner_time_scale=100.0,
    )
    s = GrblStreamer(
        conn, timeout=0.1, max_queued_motion_s=0.1, sync_margin_s=0.05,
        sync_poll_s=0.02, max_sync_extension_s=0.3,
    )
    conn.reset_input_buffer()
    s.send_line("M5")
    s.send_line("G1 F60")
    s.send_line("G1 X5.000 Y0.000")
    with pytest.raises(GrblTimeout):
        s.send_line("M5", status_observer=lambda st: None)
    assert s._job_extension_used_s >= 0.2

    # Second extended wait on the same job has almost no budget left
    s.send_line("G1 X10.000 Y0.000")
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("M5", status_observer=lambda st: None)
    elapsed2 = time.monotonic() - t0
    assert elapsed2 < 0.35, f"second wait exceeded remaining job budget: {elapsed2:.2f}s"

    # New job resets the cumulative budget
    s.apply_sync_extension_cap(0.3)
    assert s._job_extension_used_s == 0.0


def test_fake_planner_blocks_withholds_at_capacity_and_syncs_via_blocks():
    # D6-6: FakeGrblSerial(planner_blocks=16) withholds on the 16th buffered block
    # (14 queued + 1 executing acked, 16th withheld) and sync waits on the unified _blocks model.
    conn = FakeGrblSerial(
        boot_noise=[], banner="", laser_sync=True, planner_blocks=16, planner_time_scale=1.0,
    )
    conn.reset_input_buffer()
    conn.write(b"M3 S150\nG1 F60\n")
    assert conn.readline() == b"ok\n"
    assert conn.readline() == b"ok\n"
    for i in range(1, 16):
        conn.write(f"G1 X{float(i):.1f} Y0.0\n".encode("ascii"))
        assert conn.readline() == b"ok\n", f"block {i} should fit in 16-block planner"
    conn.write(b"G1 X16.0 Y0.0\n")
    assert conn.readline() == b"", "16th block should withhold ok until head drains"


# --------------------------------------------------------------------------- #
# LBK-49: delta-7 leftovers (N1, M3, N4)
# --------------------------------------------------------------------------- #


def test_motion_model_drain_ignores_out_of_order_timestamp_and_pauses_on_hold():
    # N1: earlier timestamp must not rewind _at and double-drain on next call.
    # M3: advance=False (Hold) updates _at without consuming queued segments.
    m = MotionModel(rapid_feed_mm_per_min=1000.0)
    m.note("M3 S150", 0.0)
    m.note("G1 F60", 0.0)
    m.note("G1 X1.0 Y0.0", 0.0)  # 1.0 s at F60
    m.note("G1 F300", 0.0)
    m.note("G1 X6.0 Y0.0", 0.0)  # 1.0 s at F300

    # Advance 0.4 s into F60 segment
    assert m.expected_feed_mm_per_min(0.4) == 60.0
    # Out-of-order earlier timestamp (0.2 < 0.4) must be ignored
    assert m.expected_feed_mm_per_min(0.2) == 60.0
    # At 0.6 s total (0.2 s after 0.4, NOT 0.4 s after 0.2), still in F60 (0.4 s left)
    assert m.expected_feed_mm_per_min(0.6) == 60.0

    # Simulate Hold from t=0.6 to t=5.0: advance=False freezes the FIFO
    assert m.expected_feed_mm_per_min(5.0, advance=False) == 60.0
    # Resume at t=5.2 (0.2 s elapsed since 5.0): still 0.2 s left in F60!
    assert m.expected_feed_mm_per_min(5.2) == 60.0
    # At t=5.5 (0.5 s after resume): now in F300
    assert m.expected_feed_mm_per_min(5.5) == 300.0


def test_unknown_feed_feed_only_evidence_bounded_by_base_cap_not_job_cap():
    # N4: retained unknown-feed (expected is None) base-cap ceiling test.
    # Even when max_sync_extension_s is raised above base_sync_extension_s,
    # a no-position board with unknown commanded feed (G0 rapid) is bounded by
    # base_sync_extension_s (0.3 s), not max_sync_extension_s (2.0 s).
    conn = NoPositionFake(
        boot_noise=[], laser_sync=True, run_spindle=0, run_feed=300,
        planner_time_scale=10.0,  # ok never arrives in test window
    )
    s = GrblStreamer(
        conn, timeout=0.2, max_queued_motion_s=0.3, sync_margin_s=0.1,
        sync_poll_s=0.05, max_sync_extension_s=0.3,
    )
    conn.reset_input_buffer()
    s.apply_sync_extension_cap(2.0)  # job-scaled cap = 2.0 s > base 0.3 s
    assert s.base_sync_extension_s == 0.3
    assert s.max_sync_extension_s == 2.0
    # G0 (rapid) has expected_rate_mm_s = None; send M5 after G0 so sync=True
    s.send_line("G0 X5.0 Y0.0")
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("M5")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.2, f"unknown-feed wait exceeded base cap: {elapsed:.2f}s"
