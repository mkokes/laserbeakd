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
    GrblDeviceError,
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


# --------------------------------------------------------------------------- #
# LBK-33: a garbled status report / worker exception fails OPEN (done/Idle)
# --------------------------------------------------------------------------- #
class GarbledStatusFake(MovingFake):
    """Fake whose `?` reply is `<Run|MPos:1.0,zzz,0.0|FS:150,150>` on chosen calls."""

    def __init__(self, *, garbled_calls=(), garbled_all=False, **kw):
        self._status_calls = 0
        self._garbled_calls = set(garbled_calls)
        self._garbled_all = bool(garbled_all)
        super().__init__(**kw)

    def _status_line(self) -> str:
        self._status_calls += 1
        if self._garbled_all or self._status_calls in self._garbled_calls:
            return "<Run|MPos:1.0,zzz,0.0|FS:150,150>"
        return super()._status_line()


class ExplodingFake(FakeGrblSerial):
    """Fake that raises a non-OSError (unexpected) exception from readline mid-stream."""

    def __init__(self, *, after_lines=5, **kw):
        self._after = after_lines
        super().__init__(**kw)

    def readline(self):
        if self._line_count >= self._after and self.state == "Run":
            raise ValueError("boom: unexpected transport failure")
        return super().readline()


def test_garbled_status_report_is_a_failed_sample_not_an_exception():
    # ONE unparseable report must not escape the read loop: it is counted and skipped,
    # the wait continues and the ok still lands.
    conn = GarbledStatusFake(
        boot_noise=[], laser_sync=True, run_spindle=150, run_feed=60,
        advance_mm_per_s=1.0, garbled_calls={2},
    )
    s = GrblStreamer(
        conn, timeout=0.1, max_queued_motion_s=0.4, sync_margin_s=0.1,
        sync_poll_s=0.02, max_sync_extension_s=1.0,
    )
    conn.reset_input_buffer()
    s.send_line("M5")
    s.send_line("G1 F60")
    s.send_line("G1 X1.000 Y0.000")  # 1 mm at F60 = 1 s queued, ok is not sync'd
    res = s.send_line("M5", status_observer=lambda st: None)
    assert res["ok"] is True
    assert s.malformed_status == 1
    assert conn._status_calls >= 4, "the poll loop must have kept reading after the garbled line"


def test_a_run_of_garbled_status_reports_fails_closed_with_a_device_error():
    # Three unparseable reports in a row: the status channel is broken -> a device error
    # (handled by the worker as a fail-closed device error), never a crash out of the loop
    # and never a silent extension.
    conn = GarbledStatusFake(boot_noise=[], laser_sync=True, garbled_all=True)
    s = GrblStreamer(
        conn, timeout=0.1, max_queued_motion_s=0.4, sync_margin_s=0.1, sync_poll_s=0.02,
    )
    conn.reset_input_buffer()
    s.send_line("M5")
    s.send_line("G1 F60")
    s.send_line("G1 X1.000 Y0.000")
    t0 = time.monotonic()
    with pytest.raises(GrblDeviceError) as exc:
        s.send_line("M5", status_observer=lambda st: None)
    assert "unparseable status report" in str(exc.value)
    assert "zzz" in str(exc.value)
    assert time.monotonic() - t0 < 2.0
    assert s.malformed_status == 3


def test_request_status_skips_a_garbled_report_instead_of_raising():
    # get_status / the between-line poll share request_status: a garbled reply is a
    # failed sample, not an exception out of the lock
    class DoubleStatusFake(FakeGrblSerial):
        def write(self, data):
            text = data.decode("ascii", errors="replace") if isinstance(data, bytes) else str(data)
            if text == "?" and not self._buf:
                with self._lock:
                    self.written.append(data)
                    self._emit("<Run|MPos:1.0,zzz,0.0|FS:0,0>")
                    self._emit(self._status_line())
                return len(data)
            return super().write(data)

    conn = DoubleStatusFake(boot_noise=[])
    s = GrblStreamer(conn, timeout=0.5)
    conn.reset_input_buffer()
    st = s.request_status()
    assert st["state"] == "Idle"
    assert s.malformed_status == 1


def test_daemon_garbled_status_intervenes_and_never_settles_done(tmp_path):
    # The audit's repro: 6 good status polls, then the board answers `?` with
    # `<Run|MPos:0.5,zzz,0.0|...>` during the in-wait. Pre-fix: ValueError killed the
    # worker, the job was published done / end_state Idle / lines_ok 7/8, no feed hold,
    # no soft reset, homed still True. Post-fix: intervention + error settlement.
    import threading

    h = Harness(
        tmp_path,
        fake_cls=GarbledStatusFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 0,
                     "garbled_calls": {7, 8, 9, 10}},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    uncaught: list[str] = []
    orig_hook = threading.excepthook
    threading.excepthook = lambda args: uncaught.append(repr(args.exc_value))
    try:
        d, s, job = h.start_stream(gcode=CRAFTED_PARK)
        t0 = time.monotonic()
        d.wait_for_job(timeout=15)
        elapsed = time.monotonic() - t0
    finally:
        threading.excepthook = orig_hook

    assert uncaught == [], f"uncaught exception in the stream thread: {uncaught}"
    assert elapsed < 3.0, f"garbled status must fail closed quickly, took {elapsed:.2f}s"
    assert d.state == "error"
    result = _result(job)
    assert result["state"] == "error"
    assert result["end_state"] != "Idle", "a garbled status must never settle done/Idle"
    assert result["end_state"] == "Error"
    assert result["lines_ok"] == 7 and result["lines_total"] == 8
    assert any("unparseable status report" in e for e in result["errors"])
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "< " in ev and "unparseable status report" in ev
    assert "# watchdog: device_error offending_line=M5" in ev
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev
    written = _written(h)
    assert b"!" in written, "feed hold not sent"
    assert b"\x18" in written, "soft reset not sent"
    assert d._homed is False
    assert any(a["action"] == "intervene" and a["args"]["reason"] == "device_error" for a in _audit(h))


def test_worker_exception_settles_fail_closed_not_done(tmp_path):
    # Any unexpected exception inside the stream (not just OSError): the worker must
    # catch it, run the fail-closed intervention and publish an error settlement.
    import threading

    h = Harness(tmp_path, fake_cls=ExplodingFake, fake_kwargs={"after_lines": 5},
                stream_timeout=0.3, watchdog_interval=0.05)
    uncaught: list[str] = []
    orig_hook = threading.excepthook
    threading.excepthook = lambda args: uncaught.append(repr(args.exc_value))
    try:
        d, s, job = h.start_stream()
        assert d.wait_for_job(timeout=10) is True
    finally:
        threading.excepthook = orig_hook

    assert uncaught == [], f"uncaught exception in the stream thread: {uncaught}"
    assert d.state == "error"
    result = _result(job)
    assert result["state"] == "error"
    assert result["end_state"] == "Error"
    assert result["lines_ok"] < result["lines_total"]
    assert any("worker error: ValueError" in e for e in result["errors"])
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "< worker error: ValueError" in ev
    assert "# watchdog: worker_error" in ev
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev
    written = _written(h)
    assert b"!" in written and b"\x18" in written
    assert d._homed is False
    assert any(a["action"] == "intervene" and a["args"]["reason"] == "worker_error" for a in _audit(h))
