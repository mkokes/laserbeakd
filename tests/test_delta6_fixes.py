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

from laserbeakd.daemon import job_motion_time_s, sync_extension_cap_s
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT
from laserbeakd.transport import MAX_SYNC_EXTENSION_S, GrblStreamer, MotionModel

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
