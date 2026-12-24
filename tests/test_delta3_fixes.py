"""Regression tests for the delta-3 audit findings (LBK-32..LBK-39).

Each section maps to one ticket; everything runs on the fake serial harness (no hardware).
"""

import json
import time

import pytest
from test_delta2_fixes import CRAFTED_PARK, Harness, MovingFake

from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT
from laserbeakd.transport import (
    MAX_SYNC_EXTENSION_S,
    MIN_PROGRESS_RATE_MM_S,
    GrblStreamer,
    GrblTimeout,
    HeadProgress,
)


def _audit(h):
    path = h.roots.logs_dir / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _written(h, idx=-1):
    return b"".join(h.fakes[idx].written)


def _result(job):
    return json.loads(job.result_path.read_text(encoding="utf-8"))


def _tiny_profile(h, *, min_feed=1000, bed=20):
    """Small-bed profile so the queued-motion budget is seconds, not tens of seconds."""
    prof = json.loads(json.dumps(T1_PRO_DICT))
    prof["id"] = "tiny-bed"
    prof["name"] = "Tiny bed"
    prof["work_area"] = {"x": bed, "y": bed, "units": "mm", "origin": "bottom-left", "margin_mm": 0.5}
    prof["min_feed_mm_per_min"] = min_feed
    h.store.save_machine(MachineProfile.from_dict(prof))
    h.store.set_active("tiny-bed")
    return "tiny-bed"


class TickingFake(FakeGrblSerial):
    """Fake whose reported position ticks 0.001 mm per status report (the audit's demo)."""

    def __init__(self, **kw):
        self._ticks = 0
        super().__init__(**kw)

    def _status_line(self) -> str:
        base = super()._status_line()
        if self.state != "Run":
            return base
        self._ticks += 1
        return base.replace("WPos:0.000,0.000,0.000", f"WPos:{self._ticks * 0.001:.3f},0.000,0.000")


# --------------------------------------------------------------------------- #
# LBK-32: a creeping head defeats the no-motion rule; the extension is unbounded
# --------------------------------------------------------------------------- #
def test_head_progress_needs_a_minimum_rate_not_any_tick():
    # baseline is not evidence
    p = HeadProgress(min_rate_mm_s=0.5)
    assert p.note((0.0, 0.0, 0.0), 0.0) is False
    # a 0.001 mm tick per 0.2 s sample is not progress
    assert p.note((0.001, 0.0, 0.0), 0.2) is False
    assert p.note((0.002, 0.0, 0.0), 0.4) is False
    # a creep at the T1 Pro clamp speed (0.35 mm/s) is not progress
    creep = HeadProgress(min_rate_mm_s=0.5)
    creep.note((0.0, 0.0, 0.0), 0.0)
    assert creep.note((0.07, 0.0, 0.0), 0.2) is False
    for n in range(2, 20):
        assert creep.note((0.07 * n, 0.0, 0.0), 0.2 * n) is False
    # a real F60 head (1 mm/s) is progress, and the anchor advances with it
    fast = HeadProgress(min_rate_mm_s=0.5)
    fast.note((0.0, 0.0, 0.0), 0.0)
    assert fast.note((0.2, 0.0, 0.0), 0.2) is True
    assert fast.anchor_pos == (0.2, 0.0, 0.0)
    assert fast.note((0.4, 0.0, 0.0), 0.4) is True
    # no position at all is never evidence
    assert fast.note(None, 0.6) is False


def test_creeping_head_trips_the_in_wait_intervention_before_the_budget(tmp_path):
    # Live LBK-9-F6 shape: F0.001 clamped to FS 1.0, head crawling ~0.35 mm/s at S150,
    # trailing M5 ok withheld for the (30 s) queued-motion budget. Every 0.2 s sample
    # used to see a position delta, so the rule never fired; now a creep is no-motion.
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 1.0, "advance_mm_per_s": 0.35},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=CRAFTED_PARK)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0, f"creeping head took {elapsed:.2f}s to trip (budget is ~23 s)"
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    assert result["lines_ok"] == 7 and result["lines_total"] == 8
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert "ok_timeout" not in ev, "the intervention must happen inside the sync wait"
    written = _written(h)
    assert b"!" in written and b"\x18" in written
    assert b"?" in written
    assert d._homed is False


def test_ticking_head_trips_the_in_wait_intervention(tmp_path):
    # 0.001 mm per status report (the audit's "mpos ticking" demo): the old `pos !=
    # prev_pos` extension kept the wait alive past the ceiling; it must trip instead.
    h = Harness(
        tmp_path,
        fake_cls=TickingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 0},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=CRAFTED_PARK)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert "ok_timeout" not in ev
    assert d._homed is False


def test_genuinely_advancing_slow_move_completes_and_does_not_trip(tmp_path):
    # A head really moving at its feed (F60 = 1 mm/s) is meaningful progress: the wait
    # is extended and the job completes with no intervention.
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
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 60, "advance_mm_per_s": 1.0},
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
    assert d._homed is True


def test_total_sync_wait_is_bounded_even_with_real_motion():
    # A head that keeps advancing keeps extending the wait, but only up to the hard cap
    # on total extension: the wait can no longer grow without limit.
    conn = MovingFake(
        boot_noise=[], laser_sync=True, run_spindle=300, run_feed=60, advance_mm_per_s=2.0
    )
    s = GrblStreamer(
        conn, timeout=0.1, max_queued_motion_s=1.0, sync_margin_s=0.1,
        sync_poll_s=0.02, max_sync_extension_s=0.5,
    )
    conn.reset_input_buffer()
    s.send_line("M5")
    s.send_line("G1 F60")
    s.send_line("G1 X10.000 Y0.000")  # 10 mm at F60 = 10 s queued; ok is not sync'd
    t0 = time.monotonic()
    with pytest.raises(GrblTimeout):
        s.send_line("M5", status_observer=lambda st: None)
    elapsed = time.monotonic() - t0
    # base wait = 0.1 timeout + (1.0 budget + 0.1 margin) = 1.2 s, + 0.5 s extension cap
    assert 1.1 <= elapsed < 2.4, f"expected the capped wait (~1.7 s), got {elapsed:.2f}s"
    assert b"?" in b"".join(conn.written)
    assert MAX_SYNC_EXTENSION_S == 60.0 and MIN_PROGRESS_RATE_MM_S == 0.5


def test_daemon_ok_wait_is_bounded_when_the_head_keeps_moving(tmp_path):
    # The audit reproduced `still streaming at 38 s against a 31.5 s ceiling` with the
    # head parked and the position ticking. With a head that genuinely advances, the
    # extension applies — but only up to the hard total cap, after which the ok-timeout
    # watchdog fires (fail closed) instead of waiting forever.
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 60,
                     "advance_mm_per_s": 2.0, "planner_time_scale": 40.0},
        stream_timeout=0.2,
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
    )
    _tiny_profile(h)  # 20x20 bed @ min_feed 1000 -> 2.4 s profile budget
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F300\n"
        "G1 X2.000 Y1.000\n"  # 1 mm at F300 = 0.2 s of queued motion (x40 in the fake)
        "M5\n"
    )
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    assert d._streamer.motion.max_queued_s == pytest.approx(2.4)
    # shrink the knobs so the bound is exercised in seconds, not a minute
    d._streamer.sync_margin_s = 0.1
    d._streamer.max_sync_extension_s = 0.3
    d.handle(s, "home", {})
    job = h.make_job(gcode=gcode)
    d.handle(s, "arm_job", {"job_id": job.job_id})
    token = h.mint("send", {"job_id": job.job_id})
    d.handle(s, "send", {"job_id": job.job_id, "token": token})
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    # base = 0.2 timeout + 2.4 budget + 0.1 margin = 2.7 s, + 0.3 s extension cap
    assert elapsed < 5.0, f"wait was not bounded: {elapsed:.2f}s (the fake ok was at ~8 s)"
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "< timeout:" in ev, "the bounded wait must end in the ok-timeout watchdog"
    assert "laser_on_no_motion" not in ev
    assert d._homed is False
    written = _written(h)
    assert b"!" in written and b"\x18" in written
