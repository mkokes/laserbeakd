"""Regression tests for LBK-40: the beam-on progress rule is relative to the job's own
commanded feed instead of a fixed 0.5 mm/s floor, the sync-wait extension cap scales with
the job, and the delta-4 "while in the area" robustness fixes (D4-4/D4-5/D4-6/D4-7).

Each test runs on the fake serial harness (no hardware). The shape under test: a
planner-synced ok (`M5`) is withheld while the head finishes the queued motion, and the
in-wait observer decides whether the head is really progressing.
"""

import json
import time

import pytest
from test_delta2_fixes import Harness, MovingFake

from laserbeakd.daemon import job_motion_time_s, sync_extension_cap_s
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT
from laserbeakd.transport import (
    MAX_MALFORMED_STATUS,
    MAX_QUEUED_MOTION_S,
    MAX_SYNC_EXTENSION_S,
    MIN_PROGRESS_RATE_FLOOR_MM_S,
    MIN_PROGRESS_RATE_MM_S,
    PROGRESS_FEED_FRACTION,
    GrblStreamer,
    GrblTimeout,
    HeadProgress,
    MotionModel,
    required_rate_mm_s,
    status_shows_motion,
)


def _audit(h):
    path = h.roots.logs_dir / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _written(h, idx=-1):
    return b"".join(h.fakes[idx].written)


def _result(job):
    return json.loads(job.result_path.read_text(encoding="utf-8"))


def _burn_job(feed: float, distance: float = 2.0) -> str:
    """Head-on burn at `feed` mm/min over `distance` mm (8 lines, trailing M5 synced)."""
    return (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        f"G1 F{feed:g}\n"
        f"G1 X{1.0 + distance:.3f} Y1.000\n"
        "M5\n"
    )


def _burn_job_s(feed: float, duration_s: float = 8.0) -> str:
    """Head-on burn at `feed` mm/min whose queued motion lasts `duration_s` seconds."""
    return _burn_job(feed, distance=feed / 60.0 * duration_s)


class NoPositionFake(FakeGrblSerial):
    """Status reports `FS` but no position field (GRBL `$10` position bits off)."""

    def _status_line(self) -> str:
        if self.state in ("Run", "Hold", "Idle"):
            if self.state == "Idle":
                feed, spindle = 0, 0
            else:
                feed = self.run_feed if self.run_feed is not None else self.settings.get("110", 0)
                spindle = self.run_spindle
            return f"<{self.state}|FS:{feed},{spindle}|Pn:XYZ>"
        return f"<{self.state}>"


# --------------------------------------------------------------------------- #
# LBK-40: the rule itself — required rate is derived from the commanded feed
# --------------------------------------------------------------------------- #
def test_required_rate_is_relative_to_the_commanded_feed():
    # required = max(0.05, min(0.5, commanded_mm_s * 0.5)): the relative rule lowers the
    # LBK-32 0.5 mm/s bar for a slow feed, never raises it above 0.5 for a fast one, and
    # floors at 0.05 mm/s so an absurdly slow command counts any real movement
    assert PROGRESS_FEED_FRACTION == 0.5
    assert MIN_PROGRESS_RATE_MM_S == 0.5  # ceiling + fallback unchanged
    assert MIN_PROGRESS_RATE_FLOOR_MM_S == 0.05
    assert required_rate_mm_s(300 / 60) == pytest.approx(0.5)  # F300: capped at 0.5
    assert required_rate_mm_s(60 / 60) == pytest.approx(0.5)  # F60: capped at 0.5
    assert required_rate_mm_s(30 / 60) == pytest.approx(0.25)  # F30
    assert required_rate_mm_s(27 / 60) == pytest.approx(0.225, rel=1e-3)  # F27
    assert required_rate_mm_s(25 / 60) == pytest.approx(0.2083, rel=1e-3)  # F25
    assert required_rate_mm_s(20 / 60) == pytest.approx(0.1667, rel=1e-3)  # F20
    assert required_rate_mm_s(10 / 60) == pytest.approx(0.0833, rel=1e-3)  # F10
    assert required_rate_mm_s(6 / 60) == pytest.approx(0.05)  # F6 = the floor
    # an absurdly slow command: the required rate floors at 0.05 mm/s
    assert required_rate_mm_s(0.001 / 60) == pytest.approx(0.05)
    assert required_rate_mm_s(0.5 / 60) == pytest.approx(0.05)  # F0.5
    # unknown expected rate -> the absolute fallback
    assert required_rate_mm_s(None, 0.5) == 0.5
    assert required_rate_mm_s(0.0, 0.5) == 0.5


def test_head_progress_is_judged_against_its_own_commanded_feed():
    # F20 head (0.333 mm/s) against a commanded F20 (required 0.167 mm/s): progress
    slow = HeadProgress()
    assert slow.note((0.0, 0.0, 0.0), 0.0) is False
    assert slow.note((0.0667, 0.0, 0.0), 0.2, expected_rate_mm_s=20 / 60) is True
    assert slow.anchor_pos == (0.0667, 0.0, 0.0)
    # the same 0.333 mm/s head against a commanded F300 (required 0.5 mm/s) is a creep
    creep = HeadProgress()
    creep.note((0.0, 0.0, 0.0), 0.0)
    assert creep.note((0.0667, 0.0, 0.0), 0.2, expected_rate_mm_s=300 / 60) is False
    for n in range(2, 20):
        assert creep.note((0.0667 * n, 0.0, 0.0), 0.2 * n, expected_rate_mm_s=300 / 60) is False
    # F0.001 commanded (required floored at 0.05 mm/s): the fork's 0.363 mm/s clamp is
    # progress; a sub-tick and a sub-epsilon delta are not
    tiny = HeadProgress()
    tiny.note((0.0, 0.0, 0.0), 0.0)
    assert tiny.note((0.002, 0.0, 0.0), 0.2, expected_rate_mm_s=0.001 / 60) is False
    assert tiny.note((0.0726, 0.0, 0.0), 0.4, expected_rate_mm_s=0.001 / 60) is True
    # a head at 0.01 mm/s is under the 0.05 mm/s floor: never progress, whatever F0.001 says
    slowest = HeadProgress()
    slowest.note((0.0, 0.0, 0.0), 0.0)
    for n in range(1, 10):
        assert slowest.note((0.01 * n, 0.0, 0.0), 1.0 * n, expected_rate_mm_s=0.001 / 60) is False


def test_fallback_rate_when_expected_is_unknown():
    # no commanded feed to compare against: the absolute 0.5 mm/s fallback applies
    p = HeadProgress()
    p.note((0.0, 0.0, 0.0), 0.0)
    # 0.2 mm over 0.2 s = 1 mm/s -> above the 0.5 mm/s fallback
    assert p.note((0.2, 0.0, 0.0), 0.2) is True
    # F20's 0.333 mm/s is NOT progress without a commanded feed to compare against
    q = HeadProgress()
    q.note((0.0, 0.0, 0.0), 0.0)
    assert q.note((0.0667, 0.0, 0.0), 0.2) is False
    # ... but it IS once the commanded feed is known (F20)
    assert q.note((0.1334, 0.0, 0.0), 0.4, expected_rate_mm_s=20 / 60) is True


def test_status_shows_motion_without_position_uses_the_relative_feed_threshold():
    p = HeadProgress()
    # commanded F5 (0.0833 mm/s) reported at FS 5 mm/min and no position: progress
    # (required for F5 is floored at 0.05 mm/s)
    slow = {"state": "Run", "wpos": None, "mpos": None, "feed": 5.0, "spindle": 150.0}
    assert status_shows_motion(slow, p, 0.0, expected_rate_mm_s=5 / 60) is True
    # ... but the same FS 5 against a commanded F300 (required 0.5 mm/s) is a creep
    assert status_shows_motion(slow, p, 0.2, expected_rate_mm_s=300 / 60) is False
    # a healthy F300 job reporting FS 300 is progress
    fast = {"state": "Run", "wpos": None, "mpos": None, "feed": 300.0, "spindle": 150.0}
    assert status_shows_motion(fast, p, 0.25, expected_rate_mm_s=300 / 60) is True
    # a parked head (feed 0) is never motion, whatever was commanded
    parked = {"state": "Run", "wpos": None, "mpos": None, "feed": 0.0, "spindle": 150.0}
    assert status_shows_motion(parked, p, 0.4, expected_rate_mm_s=5 / 60) is False
    assert status_shows_motion(parked, p, 0.6) is False
    # FS 1.0 (the fork's clamp) against F0.001: the feed-only heuristic has no floor, so
    # the reported feed (above half the commanded ~0 mm/s) counts as motion
    clamped = {"state": "Run", "wpos": None, "mpos": None, "feed": 1.0, "spindle": 150.0}
    assert status_shows_motion(clamped, p, 0.8, expected_rate_mm_s=0.001 / 60) is True
    # ... but FS 1.0 against a commanded F5 (required 0.0417 mm/s) is under half: not motion
    assert status_shows_motion(clamped, p, 1.0, expected_rate_mm_s=5 / 60) is False


def test_motion_model_exposes_the_commanded_feed_of_the_queued_motion():
    m = MotionModel(rapid_feed_mm_per_min=1000.0)
    # power-on G0, nothing commanded yet -> no expected feed
    assert m.expected_feed_mm_per_min() is None
    m.note("G1 F20")  # feed word only
    assert m.expected_feed_mm_per_min() == 20.0
    m.note("G1 X1.000 Y1.000")
    assert m.expected_feed_mm_per_min() == 20.0
    # a fast F while the slow segment is still queued keeps the slow yardstick
    m.note("G1 F300")
    m.note("G1 X2.000 Y1.000")
    assert m.expected_feed_mm_per_min() == 20.0, "the queued F20 segment is what the head runs"
    # a rapid while a G1 segment is still queued keeps it too
    m.note("G0 X0.000 Y0.000")
    assert m.expected_feed_mm_per_min() == 20.0
    m.reset()
    assert m.expected_feed_mm_per_min() is None
    # a lone rapid has no laser-mode feed to judge against -> the absolute fallback
    lone = MotionModel(rapid_feed_mm_per_min=1000.0)
    lone.note("G0 X1.000 Y1.000")
    assert lone.expected_feed_mm_per_min() is None
    # once the queue drains, the modal F of the next G1 applies again
    drained = MotionModel(rapid_feed_mm_per_min=1000.0)
    drained.note("G1 F20", 0.0)
    drained.note("G1 X1.000 Y1.000", 0.0)  # 3 s queued at F20
    assert drained.expected_feed_mm_per_min() == 20.0
    drained.note("G1 F300", 5.0)  # the F20 segment has drained by now
    assert drained.expected_feed_mm_per_min() == 300.0

    conn = FakeGrblSerial(boot_noise=[], laser_sync=True)
    s = GrblStreamer(conn, timeout=0.1, sync_poll_s=0.02)
    assert s.expected_rate_mm_s() is None
    s.motion.note("G1 F300")
    assert s.expected_rate_mm_s() == pytest.approx(5.0)
    no_model = GrblStreamer(FakeGrblSerial(boot_noise=[]), planner_sync=False)
    assert no_model.expected_rate_mm_s() is None


# --------------------------------------------------------------------------- #
# LBK-40 regression: a legitimate slow preset (F10..F30) completes, is not aborted
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("feed", [10, 20, 25, 27, 30, 60])
def test_legitimate_slow_preset_completes_its_in_wait(tmp_path, feed):
    # The old fixed 0.5 mm/s (30 mm/min) floor classified F10/F20/F25/F27 in-waits as
    # no-motion and aborted a healthy slow burn with laser_on_no_motion. The rule is now
    # relative to the job's own commanded feed, so the head tracks its own motion.
    # Every feed runs the same 8 s of queued motion (2 s after the fake's 0.25 scale).
    mm_s = feed / 60.0
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": feed,
            "advance_mm_per_s": mm_s,  # the head moves at the commanded feed
            "planner_time_scale": 0.25,  # compress the fake's hold; the model is unscaled
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.6,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=_burn_job_s(feed, 8.0))
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed > 1.5, "the fake should have withheld the trailing M5 ok for the slow move"
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    assert d._last_job["errors"] == []
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "laser_on_no_motion" not in ev
    assert d._homed is True
    assert b"?" in _written(h), "the in-wait poll must have run (and seen the head move)"


def test_f20_slow_preset_completes_with_the_default_in_wait_floor(tmp_path):
    # Same regression with the PRODUCTION thresholds: in_wait_no_motion_s = max(2, 5, 5)
    # = 5.0 s and a 2 mm F20 move that holds the trailing M5 ok for ~6 s. Under the old
    # 0.5 mm/s floor this tripped laser_on_no_motion at 5 s; now it completes 8/8 Idle.
    assert Harness(tmp_path).daemon.in_wait_no_motion_s == 5.0
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 20,
            "advance_mm_per_s": 20 / 60.0,
        },
        watchdog_interval=0.2,
    )
    d, s, job = h.start_stream(gcode=_burn_job(20, distance=2.0))
    t0 = time.monotonic()
    d.wait_for_job(timeout=25)
    elapsed = time.monotonic() - t0

    assert elapsed >= 5.5, f"the fake should have held the trailing M5 ok ~6 s (got {elapsed:.2f}s)"
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "laser_on_no_motion" not in ev
    assert d._homed is True


def test_fork_clamped_f0001_move_completes_as_progress(tmp_path):
    # Live T1 Pro shape: the job commands F0.001 (1.67e-5 mm/s), the fork clamps it to
    # FS 1.0 and moves the head ~0.363 mm/s. That head is FAR FASTER than the feed the
    # job asked for, so it is progress and the move completes — no laser_on_no_motion.
    # (The 1 mm F0.001 fixture is a legitimate very slow move, not a stall.)
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F0.001\n"
        "G1 X2.000 Y1.000\n"  # 1 mm; the fake's planner caps this at 60 s, scaled below
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 1.0,  # what the fork reports on FS
            "advance_mm_per_s": 0.363,  # measured live creep of the clamped F0.001
            "planner_time_scale": 0.03,
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.75,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert elapsed >= 1.0, "the fake should have withheld the trailing M5 ok for the move"
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    assert d._last_job["errors"] == []
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "laser_on_no_motion" not in ev
    assert d._homed is True
    assert not [a for a in _audit(h) if a["action"] == "intervene"]


# --------------------------------------------------------------------------- #
# LBK-40: a beam-on head that STOPS still trips; a head far slower than commanded trips
# --------------------------------------------------------------------------- #
def test_beam_on_head_with_no_position_change_trips_at_the_in_wait_threshold(tmp_path):
    # Claim (ii): a beam-on head that makes no progress. With the DEFAULT thresholds
    # (in_wait_no_motion_s = 5.0 s) and the trailing M5 ok withheld for 60 s, the rule
    # fires at ~5 s — well inside the 23 s base budget and the 60 s extension cap.
    h = Harness(
        tmp_path,
        fake_kwargs={"laser_sync": True, "run_spindle": 400, "run_feed": 0},
        watchdog_interval=0.2,
    )
    assert h.daemon.in_wait_no_motion_s == 5.0
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S400\n"
        "G1 F0.5\n"
        "G1 X10.000 Y10.000\n"
        "M5\n"
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert 4.5 <= elapsed < 7.5, f"parked beam-on head tripped at {elapsed:.2f}s, expected ~5 s"
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    assert result["lines_ok"] == 7 and result["lines_total"] == 8
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert "ok_timeout" not in ev, "the intervention must happen inside the sync wait"
    assert b"!" in _written(h) and b"\x18" in _written(h)
    assert d._homed is False
    rec = [a for a in _audit(h) if a["action"] == "intervene"][-1]
    motion = rec["args"]["motion"]
    assert motion["moved"] is False
    assert motion["observed_rate_mm_s"] == pytest.approx(0.0, abs=1e-6)
    assert motion["expected_rate_mm_s"] == pytest.approx(0.5 / 60.0, abs=1e-4)
    # F0.5 -> required floored at 0.05 mm/s (x 0.9 jitter tolerance)
    assert motion["required_rate_mm_s"] == pytest.approx(0.045, abs=1e-4)


def test_head_far_slower_than_commanded_trips_as_an_under_speed_creep(tmp_path):
    # Claim (iii): commanded F300 = 5 mm/s, observed 0.3 mm/s (6 % of commanded). The
    # trailing M5 ok is withheld 40 s (planner_time_scale), the in-wait rule fires in
    # ~0.25 s — far inside the 60 s extension cap, no ok_timeout.
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 150,
            "run_feed": 300,
            "advance_mm_per_s": 0.3,
            "planner_time_scale": 16.0,  # 2.5 s queued x 16 = 40 s hold
        },
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "M3 S150\n"
        "G1 F300\n"
        "G1 X10.000 Y10.000\n"  # 10 mm at F300 = 2.0 s queued (x16 = 32 s hold)
        "M5\n"
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=20)
    elapsed = time.monotonic() - t0

    assert elapsed < 5.0, f"under-speed creep took {elapsed:.2f}s to trip"
    assert elapsed < MAX_SYNC_EXTENSION_S
    assert MAX_SYNC_EXTENSION_S == 60.0
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    assert result["lines_ok"] == 6 and result["lines_total"] == 7
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert "ok_timeout" not in ev
    assert b"!" in _written(h) and b"\x18" in _written(h)
    assert d._homed is False
    rec = [a for a in _audit(h) if a["action"] == "intervene"][-1]
    motion = rec["args"]["motion"]
    assert motion["expected_rate_mm_s"] == pytest.approx(5.0)
    assert motion["required_rate_mm_s"] == pytest.approx(0.45)  # 0.5 mm/s ceiling x 0.9
    assert motion["observed_rate_mm_s"] == pytest.approx(0.3, abs=0.15)
    assert motion["moved"] is False


def test_slow_preset_on_a_board_without_a_position_field_completes(tmp_path):
    # LBK-35 + LBK-34 + LBK-40: an F1 job (the QA low-feed preset) on a board that reports
    # FS but no position. Against the commanded F1 the reported FS 1.0 is 100 % of the
    # expected feed, so it completes; the old absolute 10 mm/min floor aborted it.
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F1\n"
        "G1 X2.000 Y1.000\n"
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=NoPositionFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 1.0,
                     "planner_time_scale": 0.03},
        watchdog_interval=0.05,
        watchdog_no_motion_s=2.0,
        in_wait_no_motion_s=0.75,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert elapsed >= 1.0, "the fake should have withheld the trailing M5 ok for the F1 move"
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "laser_on_no_motion" not in ev
    assert d._homed is True


# --------------------------------------------------------------------------- #
# LBK-40: the caps still hold — 60 s total extension and the LBK-32 hard deadline
# --------------------------------------------------------------------------- #
def test_extension_cap_and_hard_deadline_still_bound_a_slow_head():
    # A head progressing at its commanded F20 keeps extending the wait, but the total
    # extension is still capped (max_sync_extension_s) and the hard deadline holds: the
    # withheld M5 ok (60 s in the fake) is never waited for.
    conn = MovingFake(
        boot_noise=[], laser_sync=True, run_spindle=150, run_feed=20,
        advance_mm_per_s=20 / 60.0, planner_time_scale=60.0,
    )
    s = GrblStreamer(
        conn, timeout=0.1, max_queued_motion_s=1.0, sync_margin_s=0.1,
        sync_poll_s=0.02, max_sync_extension_s=0.5,
    )
    conn.reset_input_buffer()
    s.send_line("M5")
    s.send_line("G1 F20")
    s.send_line("G1 X1.000 Y1.000")  # 1 mm at F20 = 3 s queued; M5's ok is not released
    assert s.expected_rate_mm_s() == pytest.approx(20 / 60.0)
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("M5", status_observer=lambda st: None)
    elapsed = time.monotonic() - t0
    # base = 0.1 timeout + (1.0 budget + 0.1 margin) = 1.2 s, + 0.5 s extension cap
    assert 1.1 <= elapsed < 2.6, f"expected the capped wait (~1.7 s), got {elapsed:.2f}s"
    assert b"?" in b"".join(conn.written)
    assert MAX_SYNC_EXTENSION_S == 60.0


# --------------------------------------------------------------------------- #
# LBK-40 / D4-1: the BETWEEN-LINE 2 s rule uses the same relative rate
# --------------------------------------------------------------------------- #
def test_below_min_feed_preset_artwork_completes_on_a_moving_fake(tmp_path):
    # rev probe E2E: the daemon's own artwork for an F20 preset (below the profile's
    # min_feed 300, honoured + warned by LBK-34) on a head moving at the commanded feed.
    # The between-line poll keeps its 2 s window and shares the rate tracker: with the
    # old fixed 0.5 mm/s it aborted at 2.27 s (offending_line=G1 F20, 7/13); now the
    # relative rule (required 0.167 mm/s for F20) sees progress and the job completes.
    from test_delta3_fixes import _rect_svg, _slow_preset

    from laserbeakd.artwork import prepare_job

    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={
            "laser_sync": True,
            "run_spindle": 300,
            "run_feed": 20,
            "advance_mm_per_s": 20 / 60.0,  # the head moves at the commanded feed
            "planner_time_scale": 0.05,  # compress the fake's holds, not the daemon model
        },
        watchdog_interval=0.05,
    )
    assert h.daemon.watchdog_no_motion_s == 2.0 and h.daemon.in_wait_no_motion_s == 5.0
    _slow_preset(h.store, feed=20, power_s=300)
    res = prepare_job(h.roots, _rect_svg(tmp_path), material="slowwood", thickness_mm=3.0)
    assert res["feed_mm_per_min"] == 20.0
    job_dir = h.roots.jobs_dir / res["job_id"]
    gcode = (job_dir / "job.gcode").read_text(encoding="utf-8")
    assert "G1 F20\n" in gcode
    from laserbeakd.jobs import open_job

    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    d.handle(s, "arm_job", {"job_id": res["job_id"]})
    token = h.mint("send", {"job_id": res["job_id"]})
    t0 = time.monotonic()
    d.handle(s, "send", {"job_id": res["job_id"], "token": token})
    d.wait_for_job(timeout=25)
    elapsed = time.monotonic() - t0

    assert elapsed > 2.0, f"the job should have run for a couple of seconds (got {elapsed:.2f}s)"
    assert d.state == "idle"
    assert d._last_job["state"] == "done", f"aborted: {d._last_job}"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"]
    ev = open_job(h.roots, res["job_id"]).evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "laser_on_no_motion" not in ev
    assert d._homed is True


# --------------------------------------------------------------------------- #
# LBK-40 / D4-2: the extension cap scales with the job's own motion time
# --------------------------------------------------------------------------- #
def test_job_motion_time_and_extension_cap_scale_with_the_job():
    prof = MachineProfile.from_dict(T1_PRO_DICT)
    # rev probe B: a 54 mm raster scanline at F30 = 108 s of commanded motion (the 30 s
    # model ceiling would hide it from job_queued_motion_s)
    slow = ["G21", "G90", "M5", "M3 S150", "G1 F30", "G1 X54.500 Y0.500", "M5"]
    motion = job_motion_time_s(slow, prof)
    assert motion == pytest.approx(108.0, abs=6.0)  # 54 mm at F30 = 108 s (+ the G0 rapid)
    assert sync_extension_cap_s(motion) == pytest.approx(2.0 * motion, rel=1e-6)
    # ... and that is what the daemon would grant: base 36 s + 216 s cap > 108 s
    base = 5.0 + MAX_QUEUED_MOTION_S + 1.0
    assert base + sync_extension_cap_s(motion) > 108.0
    # a short job keeps the default 60 s cap
    assert sync_extension_cap_s(job_motion_time_s(["G1 F60", "G1 X10.000 Y0.000"], prof)) == 60.0
    # a tighter explicit cap is only widened to 2x the job's motion, never to 60 s
    assert sync_extension_cap_s(1.0, 0.3) == pytest.approx(2.0)
    assert sync_extension_cap_s(40.0, 60.0) == pytest.approx(80.0)


def test_long_slow_line_outlasts_the_old_flat_cap_and_stays_bounded(tmp_path):
    # Scaled rev probe C3: a head advancing at its commanded F30 (0.5 mm/s) whose trailing
    # M5 ok lands well after the base budget (timeout 0.1 + job-derived budget 2.1 +
    # margin 0.05 = 2.25 s). With a flat small cap (0.5 s, the old 60 s scaled) the wait
    # timed out on a healthy burn; the job-scaled cap (2 x the job's own ~2.1 s motion =
    # ~4.2 s) lets it complete. The same job with an ok that never comes (16 s) still
    # times out at base + cap — the wait stays bounded.
    import json as _json

    def tiny_profile(h):
        prof = _json.loads(_json.dumps(T1_PRO_DICT))
        prof["id"] = "tiny-bed"
        prof["name"] = "Tiny bed"
        prof["work_area"] = {"x": 10, "y": 10, "units": "mm", "origin": "bottom-left", "margin_mm": 0.5}
        prof["min_feed_mm_per_min"] = 1000  # 20 mm bed -> 1.2 s floor budget
        h.store.save_machine(MachineProfile.from_dict(prof))
        h.store.set_active("tiny-bed")

    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F30\n"
        "G1 X2.000 Y1.000\n"  # 1 mm at F30 = 2 s queued (+ the G0 rapid)
        "M5\n"
    )
    lines = gcode.splitlines()

    def run(workdir, scale):
        h = Harness(
            workdir,
            fake_cls=MovingFake,
            fake_kwargs={
                "laser_sync": True,
                "run_spindle": 150,
                "run_feed": 30,
                "advance_mm_per_s": 30 / 60.0,
                "planner_time_scale": scale,
            },
            stream_timeout=0.1,
            watchdog_interval=0.05,
        )
        tiny_profile(h)
        d = h.daemon
        s = h.session("machine")
        d.handle(s, "attach", {"port": "FAKE0"})
        d.handle(s, "home", {})
        job = h.make_job(gcode=gcode)
        d.handle(s, "arm_job", {"job_id": job.job_id})
        token = h.mint("send", {"job_id": job.job_id})
        d._streamer.sync_margin_s = 0.05
        d._streamer.max_sync_extension_s = 0.5  # the old flat cap, scaled down
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
        return h, d, job

    job_motion = job_motion_time_s(lines, MachineProfile.from_dict(T1_PRO_DICT))

    h, d, job = run(tmp_path / "ok", 1.5)  # ok at ~3 s
    t0 = time.monotonic()
    d.wait_for_job(timeout=25)
    elapsed = time.monotonic() - t0
    cap = d._streamer.max_sync_extension_s
    assert cap == pytest.approx(2.0 * job_motion, rel=1e-3), f"cap not scaled to the job: {cap}"
    assert elapsed >= 2.5, f"the ok should have landed at ~3 s (got {elapsed:.2f}s)"
    assert d.state == "idle"
    assert d._last_job["state"] == "done" and d._last_job["end_state"] == "Idle"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev and "ok_timeout" not in ev

    # the same job with an ok that never comes still times out at base + cap (bounded)
    h2, d2, job2 = run(tmp_path / "never", 8.0)  # ok at ~16 s
    t0 = time.monotonic()
    d2.wait_for_job(timeout=30)
    elapsed2 = time.monotonic() - t0
    base = 0.1 + d2._streamer.motion.max_queued_s + d2._streamer.sync_margin_s
    assert base + d2._streamer.max_sync_extension_s <= elapsed2
    assert elapsed2 < base + d2._streamer.max_sync_extension_s + 2.0
    assert d2.state == "error"
    result2 = _result(job2)
    assert result2["end_state"] == "Watchdog"
    ev2 = job2.evidence_path.read_text(encoding="utf-8")
    assert "< timeout:" in ev2
    assert "laser_on_no_motion" not in ev2


# --------------------------------------------------------------------------- #
# LBK-40 / D4-4..D4-7: delta-4 "while in the area" robustness fixes
# --------------------------------------------------------------------------- #
def test_settlement_failure_in_the_worker_finally_does_not_leak_the_slot_lock(tmp_path, monkeypatch):
    # rev probe D1: a non-OSError from the result write inside the worker's finally killed
    # the thread before it released the job-slot lock -> every later send got -32003
    # "already has a running job" until restart.
    import threading

    from laserbeakd.jobs import JobFolder

    h = Harness(tmp_path, stream_timeout=0.3, watchdog_interval=0.05)
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    gcode = "G21\nG90\nM5\nM3 S150\nG1 F60\nG1 X2.000 Y1.000\nM5\n"
    job = h.make_job(gcode=gcode)
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})

    def boom(self, data):
        raise RuntimeError("kaboom: result write failed")

    monkeypatch.setattr(JobFolder, "write_result", boom)
    uncaught: list[str] = []
    orig_hook = threading.excepthook
    threading.excepthook = lambda args: uncaught.append(repr(args.exc_value))
    try:
        d.handle(s, "send", {"job_id": job.job_id, "token": token})
        assert d.wait_for_job(timeout=10) is True
    finally:
        threading.excepthook = orig_hook
    assert uncaught == [], f"uncaught exception in the stream thread: {uncaught}"
    assert d.is_job_running() is False
    assert d._last_job is not None and d._last_job["job_id"] == job.job_id
    assert d._last_job["state"] == "done"

    monkeypatch.undo()
    h.fakes[0]._planner_s = 0.0
    h.fakes[0]._blocks.clear()
    h.fakes[0]._motion_running = False
    h.fakes[0].state = "Idle"
    job2 = h.make_job(gcode=gcode, slug="job2")
    d.handle(s, "arm_job", {"job_id": job2.job_id})
    token2 = h.mint("send", {"job_id": job2.job_id})
    d.handle(s, "send", {"job_id": job2.job_id, "token": token2})  # -32003 if the lock leaked
    assert d.wait_for_job(timeout=10) is True
    assert d._last_job["job_id"] == job2.job_id and d._last_job["state"] == "done"


def test_watchdog_sends_the_stop_bytes_before_a_failing_audit(tmp_path, monkeypatch):
    # rev probe D2: a non-OSError from the audit sink (AuditChain.append) used to abort the
    # intervention before `!`, `M5` and 0x18. The stop bytes now go out first and the
    # audit is guarded on its own.
    h = Harness(tmp_path, stream_timeout=0.3, watchdog_interval=0.05)
    d = h.daemon
    real_audit = d.audit

    def flaky_audit(actor, action, args, result, token=None):
        if action == "watchdog":
            raise RuntimeError("audit chain append failed")
        return real_audit(actor, action, args, result, token)

    monkeypatch.setattr(d, "audit", flaky_audit)
    d, s, job = h.start_stream(gcode="G21\nG90\nM3 S-5\nM5\n")  # guard violation triggers it
    d.wait_for_job(timeout=10)

    result = _result(job)
    assert result["end_state"] == "GuardViolation"
    written = _written(h)
    assert b"!" in written, "feed hold must be sent even when the audit raises"
    assert b"\x18" in written, "soft reset must be sent even when the audit raises"
    assert d._homed is False, "the soft reset must still clear homed"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: guard_violation" in ev
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev


def test_machine_status_stale_is_present_in_every_status_shape(tmp_path):
    # D4-6: the key was only added in the polling branch (absent when detached)
    h = Harness(tmp_path)
    d = h.daemon
    reader = h.session("read")
    detached = d.handle(reader, "get_status", {})
    assert "machine_status_stale" in detached and detached["machine_status_stale"] is True
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    attached = d.handle(reader, "get_status", {})
    assert attached["machine_status_stale"] is False  # a fresh poll was made


def test_malformed_status_streak_is_per_wait_and_reset_on_a_good_parse():
    # D4-7: three isolated garbled samples spread across different waits are not "three
    # in a row". The streak starts over for every send_line wait and a good parse in
    # request_status clears it.
    conn = FakeGrblSerial(boot_noise=[], laser_sync=True)
    s = GrblStreamer(conn, timeout=0.3, sync_poll_s=0.02)
    conn.reset_input_buffer()
    s._malformed_run = 2  # two garbled samples from an earlier wait
    res = s.send_line("M5")
    assert res["ok"] is True and s._malformed_run == 0
    s._malformed_run = 2
    st = s.request_status()
    assert st["state"] == "Idle" and s._malformed_run == 0
    # the streak still fails closed when it really is 3 in a row inside one wait
    assert MAX_MALFORMED_STATUS == 3


# --------------------------------------------------------------------------- #
# LBK-41: delta-4 leftovers + delta-5 nits
# --------------------------------------------------------------------------- #


def test_get_status_exposes_motion_evidence_and_stale_on_poll_error(tmp_path, monkeypatch):
    # D4-3 + D5-5: motion_evidence reports position|feed|none; poll_error sets stale=True
    h = Harness(tmp_path)
    d = h.daemon
    reader = h.session("read")
    detached = d.handle(reader, "get_status", {})
    assert detached["motion_evidence"] == "none"

    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    pos_status = d.handle(reader, "get_status", {})
    assert pos_status["motion_evidence"] == "position"
    assert pos_status["machine_status_stale"] is False

    # No-position status with feed -> "feed"
    monkeypatch.setattr(
        d._streamer,
        "request_status",
        lambda: {"state": "Idle", "mpos": None, "wpos": None, "feed": 300.0, "spindle": 0.0},
    )
    feed_status = d.handle(reader, "get_status", {})
    assert feed_status["motion_evidence"] == "feed"
    assert feed_status["machine_status_stale"] is False

    # Poll error (OSError) -> serial_lost, machine_status_stale=True, motion_evidence="none"
    def _boom():
        raise OSError("usb unplugged")

    monkeypatch.setattr(d._streamer, "request_status", _boom)
    lost_status = d.handle(reader, "get_status", {})
    assert lost_status["serial_lost"] is True
    assert lost_status["machine_status_stale"] is True
    assert lost_status["motion_evidence"] == "none"


def test_normalize_port_handles_win_device_and_colon_aliases():
    # D4-8: \\?\COM8, \.\COM8, COM8: must all normalise to com8
    from laserbeakd.daemon import _normalize_port, _same_port

    aliases = [
        "COM8",
        "com8",
        " COM8 ",
        r"\\.\COM8",
        "//./COM8",
        r"\\?\COM8",
        "//?/COM8",
        r"\.\COM8",
        "COM8:",
        " com8: ",
    ]
    assert {_normalize_port(a) for a in aliases} == {"com8"}
    for a in aliases[1:]:
        assert _same_port("COM8", a)


def test_material_preset_rejects_feed_below_emit_floor():
    # D4-10(a): MaterialPreset rejects feed_mm_per_min < 0.001 so result matches emit_gcode
    from laserbeakd.profiles import MaterialPreset, ValidationError

    with pytest.raises(ValidationError, match="0.001"):
        MaterialPreset.from_dict(
            {
                "schema_version": 1,
                "id": "too-slow",
                "power_s": 100,
                "feed_mm_per_min": 0.0005,
                "passes": 1,
            }
        )
    ok = MaterialPreset.from_dict(
        {
            "schema_version": 1,
            "id": "at-floor",
            "power_s": 100,
            "feed_mm_per_min": 0.001,
            "passes": 1,
        }
    )
    assert ok.feed_mm_per_min == 0.001


def test_prepare_job_flags_power_clamped_to_s_max(tmp_path):
    # D4-11: power_s > $30 is flagged in preflight.issues, warnings, and gcode header
    from laserbeakd.artwork import prepare_job
    from laserbeakd.profiles import MaterialPreset

    h = Harness(tmp_path)
    h.store.save_material(
        MaterialPreset.from_dict(
            {
                "schema_version": 1,
                "id": "overpower",
                "power_s": 1500,
                "feed_mm_per_min": 300,
                "passes": 1,
                "match": {"material": "overpower"},
            }
        )
    )
    svg = tmp_path / "box.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        '<rect x="1" y="1" width="8" height="8" fill="none" stroke="black"/></svg>',
        encoding="utf-8",
    )
    res = prepare_job(h.roots, svg, material="overpower")
    assert res["power_s"] == 1000.0
    codes = [i["code"] for i in res["preflight"]["issues"]]
    assert "power_clamped_to_s_max" in codes
    assert any("$30=1000" in w for w in res["warnings"])
    gcode = (h.roots.jobs_dir / res["job_id"] / "job.gcode").read_text(encoding="ascii")
    assert "; WARNING: preset power S1500 exceeds $30=1000" in gcode


def test_evaluate_status_motion_single_source_of_truth():
    # D5-6: evaluate_status_motion returns (moved, basis, required, observed)
    from laserbeakd.transport import evaluate_status_motion

    p = HeadProgress(0.5)
    st_feed = {"state": "Run", "mpos": None, "wpos": None, "feed": 12.0, "spindle": 150.0}
    moved, basis, req, obs = evaluate_status_motion(
        st_feed, p, 0.0, expected_rate_mm_s=20.0 / 60.0
    )
    assert moved is True and basis == "feed"
    assert req == pytest.approx(20.0 / 60.0 * 0.5, rel=1e-4)
    assert obs == pytest.approx(12.0 / 60.0, rel=1e-4)
    assert status_shows_motion(st_feed, p, 0.0, expected_rate_mm_s=20.0 / 60.0) is True
