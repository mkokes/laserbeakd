"""Regression tests for the delta-3 audit findings (LBK-32..LBK-39).

Each section maps to one ticket; everything runs on the fake serial harness (no hardware).
"""

import json
import time

import pytest
from test_delta2_fixes import CRAFTED_PARK, Harness, MovingFake

from laserbeakd.daemon import Daemon, RpcError, validate_stream_line
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import T1_PRO_DICT, ProfileStore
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
    # LBK-40: a real creeping head is one moving FAR SLOWER than the feed the job
    # commanded. Here the job commands F300 (5 mm/s) and the head advances ~0.35 mm/s
    # (~7 % of commanded) while the trailing M5 ok is withheld for ~2.5 s. The LBK-32
    # rate rule refuses to call that progress, so the in-wait rule fires.
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S400\n"
        "G1 F300\n"  # commanded 5 mm/s
        "G1 X10.000 Y10.000\n"  # 12.73 mm at F300 = 2.55 s of queued motion
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 400, "run_feed": 1.0, "advance_mm_per_s": 0.35},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0, f"creeping head took {elapsed:.2f}s to trip (budget is ~24 s)"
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
    # LBK-40: the audit record names the head's rate against the required rate, so a
    # creep can be told apart from a standstill after the fact
    rec = [a for a in _audit(h) if a["action"] == "intervene" and a["args"]["reason"] == "laser_on_no_motion"][-1]
    motion = rec["args"]["motion"]
    assert motion["expected_rate_mm_s"] == pytest.approx(5.0)
    assert motion["required_rate_mm_s"] == pytest.approx(0.45)  # 0.5 mm/s ceiling x 0.9
    assert motion["observed_rate_mm_s"] < 1.0 and motion["moved"] is False


def test_ticking_head_trips_the_in_wait_intervention(tmp_path):
    # 0.001 mm per status report against a commanded F300 (5 mm/s = 0.083 mm per 0.05 s
    # poll): the tick is ~0.02 mm/s, ~0.4 % of commanded. The old `pos != prev_pos`
    # extension kept the wait alive past the ceiling; the LBK-32/40 relative rate rule
    # sees a head that does not advance as commanded and trips.
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S400\n"
        "G1 F300\n"
        "G1 X10.000 Y10.000\n"
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=TickingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 0},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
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
    # LBK-40: the head advances at the commanded F300 (5 mm/s) — the rule is relative to
    # the job's own feed, so a 2 mm/s head against a commanded 5 mm/s is a creep not progress.
    h = Harness(
        tmp_path,
        fake_cls=MovingFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 60,
                     "advance_mm_per_s": 5.0, "planner_time_scale": 40.0},
        stream_timeout=0.2,
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.25,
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

    # base = 0.2 timeout + 2.4 budget + 0.1 margin = 2.7 s, + 0.54 s job-scaled extension cap (from 0.3 s base)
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
        in_wait_no_motion_s=0.25,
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


# --------------------------------------------------------------------------- #
# LBK-34: prepare_job silently clamped a slow preset's feed UP to min_feed
# --------------------------------------------------------------------------- #
def _slow_preset(store, feed=60, power_s=300):
    from laserbeakd.profiles import MaterialPreset

    store.save_material(
        MaterialPreset.from_dict(
            {
                "schema_version": 1,
                "id": "slowwood",
                "power_s": power_s,
                "feed_mm_per_min": feed,
                "passes": 1,
                "thickness_mm": 3.0,
                "match": {"material": "slowwood", "thickness_mm": 3.0, "machine": "hanboost-t1-pro"},
            }
        )
    )


def _rect_svg(tmp_path):
    src = tmp_path / "rect.svg"
    src.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 4">'
        '<rect x="0" y="0" width="8" height="4"/></svg>',
        encoding="utf-8",
    )
    return src


def test_prepare_job_does_not_rewrite_a_slow_preset_feed_and_surfaces_a_warning(tmp_path):
    from laserbeakd.artwork import prepare_job

    h = Harness(tmp_path)
    _slow_preset(h.store, feed=60)
    res = prepare_job(h.roots, _rect_svg(tmp_path), material="slowwood", thickness_mm=3.0)
    # used as requested: preset F60 / S300 -> G-code F60 (no 5x energy change)
    assert res["feed_mm_per_min"] == 60.0
    assert res["power_s"] == 300.0
    job_dir = h.roots.jobs_dir / res["job_id"]
    gcode = (job_dir / "job.gcode").read_text(encoding="utf-8")
    assert "G1 F60" in gcode
    assert "F300" not in gcode
    assert "; WARNING: preset feed F60 mm/min is below the profile's min_feed_mm_per_min=300" in gcode
    # the warning is in the preflight result + the result's own warnings list
    codes = {i["code"] for i in res["preflight"]["issues"]}
    assert "feed_below_min_feed" in codes
    assert res["preflight"]["issues_found"] == len(res["preflight"]["issues"])
    assert any("feed_below_min_feed" == i["code"] for i in res["preflight"]["issues"])
    assert len(res["warnings"]) == 1 and "min_feed_mm_per_min" in res["warnings"][0]
    persisted = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
    assert persisted["feed_mm_per_min"] == 60.0
    assert persisted["warnings"] == res["warnings"]
    # preview surfaces the same issue list (read-only view of the prepared job)
    from laserbeakd.artwork import preview_job

    prev = preview_job(h.roots, res["job_id"])
    assert any(i["code"] == "feed_below_min_feed" for i in prev["issues"])


def test_slow_preset_job_completes_under_the_slow_preset_feed(tmp_path):
    # The slow preset's job (F60 on a profile whose floor is 300) is prepared as requested
    # and still streams to completion on the fake controller — LBK-28's job-derived budget
    # covers the slower queued motion.
    from laserbeakd.artwork import prepare_job

    h = Harness(tmp_path, stream_timeout=0.3, watchdog_interval=0.05, watchdog_no_motion_s=0.25)
    _slow_preset(h.store, feed=60)
    res = prepare_job(h.roots, _rect_svg(tmp_path), material="slowwood", thickness_mm=3.0)
    assert res["feed_mm_per_min"] == 60.0
    job = h.roots.jobs_dir / res["job_id"]
    from laserbeakd.jobs import open_job

    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    d.handle(s, "arm_job", {"job_id": res["job_id"]})
    token = h.mint("send", {"job_id": res["job_id"]})
    d.handle(s, "send", {"job_id": res["job_id"], "token": token})
    d.wait_for_job(timeout=15)
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"]
    written = _written(h)
    assert b"G1 F60\n" in written and b"G1 F300" not in written
    assert open_job(h.roots, res["job_id"]).evidence_path.is_file()
    assert job.is_dir()


def test_fast_preset_feed_is_still_clamped_down_to_feed_max_with_a_warning(tmp_path):
    from laserbeakd.artwork import prepare_job

    h = Harness(tmp_path)
    _slow_preset(h.store, feed=5000)
    res = prepare_job(h.roots, _rect_svg(tmp_path), material="slowwood", thickness_mm=3.0)
    assert res["feed_mm_per_min"] == 1000.0  # feed_max is a hard machine limit
    codes = {i["code"] for i in res["preflight"]["issues"]}
    assert "feed_clamped_to_feed_max" in codes
    assert any("clamped down" in w for w in res["warnings"])
    gcode = (h.roots.jobs_dir / res["job_id"] / "job.gcode").read_text(encoding="utf-8")
    assert "G1 F1000" in gcode


def test_emit_gcode_never_raises_a_low_feed():
    from laserbeakd.artwork import emit_gcode

    fitted = [[(1.0, 1.0), (2.0, 2.0)]]
    g = emit_gcode(
        fitted, power_s=300, feed_mm_per_min=60, passes=1,
        bed_x=55, bed_y=55, margin=0.5, s_max=1000, feed_max=1000,
    )
    assert "G1 F60" in g and "F300" not in g


# --------------------------------------------------------------------------- #
# LBK-35: a status report with no position field used to abort healthy jobs
# --------------------------------------------------------------------------- #
class NoPositionFake(FakeGrblSerial):
    """Fake whose status reports `FS` but no position field (GRBL `$10` position bits off)."""

    def _status_line(self) -> str:
        if self.state in ("Run", "Hold", "Idle"):
            if self.state == "Idle":
                feed, spindle = 0, 0
            else:
                feed = self.run_feed if self.run_feed is not None else self.settings.get("110", 0)
                spindle = self.run_spindle
            return f"<{self.state}|FS:{feed},{spindle}|Pn:XYZ>"
        return f"<{self.state}>"


def test_status_motion_evidence_without_a_position_field_uses_the_reported_feed():
    from laserbeakd.transport import status_shows_motion

    p = HeadProgress(min_rate_mm_s=0.5)
    no_pos_running = {"state": "Run", "wpos": None, "mpos": None, "feed": 60.0, "spindle": 150.0}
    no_pos_parked = {"state": "Run", "wpos": None, "mpos": None, "feed": 0.0, "spindle": 150.0}
    no_pos_crawl = {"state": "Run", "wpos": None, "mpos": None, "feed": 1.0, "spindle": 150.0}
    assert status_shows_motion(no_pos_running, p, 0.0) is True
    assert status_shows_motion(no_pos_parked, p, 0.2) is False
    assert status_shows_motion(no_pos_crawl, p, 0.4) is False  # below the feed floor
    assert status_shows_motion({"state": "Run", "feed": None, "spindle": 150.0}, p, 0.6) is False


def test_board_without_a_position_field_completes_a_legit_move(tmp_path):
    # Audit A/B: a 3 s move on a fake that reports FS but no position. Pre-fix: Watchdog
    # `laser_on_no_motion` at 2.42 s; the rule must treat the missing position as unknown
    # (feed as evidence), not as "not moving".
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X14.250 Y13.250\n"
        "M3 S150\n"
        "G1 F60\n"
        "G1 X14.250 Y16.250\n"  # 3 mm at F60 = 3 s of queued motion
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=NoPositionFake,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 60},
        watchdog_interval=0.05,
        watchdog_no_motion_s=0.25,
        in_wait_no_motion_s=0.25,
        stream_timeout=0.3,
    )
    d, s, job = h.start_stream(gcode=gcode)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert elapsed >= 2.5, "the fake should have withheld the trailing M5 ok for ~3 s"
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    assert d._last_job["errors"] == []
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert "laser_on_no_motion" not in ev
    assert d._homed is True
    assert b"?" in _written(h), "the in-wait poll must have run (and the feed evidence used)"


def test_parked_head_without_a_position_field_still_trips(tmp_path):
    # No position AND no feed (parked head): the rule must still fire.
    h = Harness(
        tmp_path,
        fake_cls=NoPositionFake,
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

    assert elapsed < 3.0
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert "ok_timeout" not in ev
    written = _written(h)
    assert b"!" in written and b"\x18" in written
    assert d._homed is False


# --------------------------------------------------------------------------- #
# LBK-36: the 2.0 s in-wait threshold had ~0.1-0.3 s of headroom vs live latency
# --------------------------------------------------------------------------- #
def test_in_wait_no_motion_threshold_defaults_above_the_live_ok_latency(tmp_path):
    from laserbeakd.daemon import IN_WAIT_NO_MOTION_FLOOR_S

    roots = resolve_roots(data_dir=tmp_path).ensure()
    ProfileStore(roots).seed_defaults()
    kw = {"serial_factory": lambda **k: FakeGrblSerial(boot_noise=[]), "settle": 0.01}
    d = Daemon(roots, **kw)
    assert d.stream_timeout == 5.0
    # the in-wait rule must clear the 2.115 s live force-sync hold with real headroom
    assert IN_WAIT_NO_MOTION_FLOOR_S >= 5.0
    assert d.in_wait_no_motion_s == max(5.0, d.stream_timeout) == 5.0
    assert d.watchdog_no_motion_s == 2.0, "the between-line rule keeps its 2 s threshold"
    # ... and follows a longer stream_timeout
    assert Daemon(roots, stream_timeout=8.0, **kw).in_wait_no_motion_s == 8.0
    # ... and a larger between-line threshold
    assert Daemon(roots, watchdog_no_motion_s=6.0, **kw).in_wait_no_motion_s == 6.0
    # explicit override (tests) is honoured
    assert Daemon(roots, in_wait_no_motion_s=0.25, **kw).in_wait_no_motion_s == 0.25


# The live shape: a force-synced move acked after ~2.115 s with the beam on (run_spindle
# 150) while the reported head position is stationary.
LIVE_LATENCY_JOB = (
    "G21\n"
    "G90\n"
    "M5\n"
    "M3 S150\n"
    "G0 X1.000 Y1.000\n"
    "G1 F300\n"
    "G1 X1.000 Y11.150\n"  # 10.15 mm at F300 = 2.03 s, + the G0 rapid = ~2.115 s queued
    "M5\n"
)


def test_2_115s_sync_hold_with_the_beam_on_does_not_trip_the_default_threshold(tmp_path):
    # Audit D3-5: the unit tests only ever used 0.25 s / 0.05 s thresholds, so the real
    # ok latency was never exercised. With the default thresholds a 2.1 s hold with the
    # beam on and a stationary reported position must NOT trip the in-wait rule.
    h = Harness(
        tmp_path,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 300},
        watchdog_interval=0.2,
    )
    assert h.daemon.in_wait_no_motion_s >= 5.0
    d, s, job = h.start_stream(gcode=LIVE_LATENCY_JOB)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert elapsed >= 2.0, f"the fake should have held the trailing M5 ok ~2.1 s (got {elapsed:.2f}s)"
    assert d.state == "idle"
    assert d._last_job["state"] == "done"
    assert d._last_job["end_state"] == "Idle"
    assert d._last_job["lines_ok"] == d._last_job["lines_total"] == 8
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog" not in ev
    assert d._homed is True
    assert b"?" in _written(h)


def test_same_2_115s_hold_would_trip_a_shorter_threshold(tmp_path):
    # positive control: the same hold DOES trip when the threshold is lowered to 1.5 s,
    # which is what the old 2.0 s default did on a healthy burn (~0.1-0.3 s headroom).
    h = Harness(
        tmp_path,
        fake_kwargs={"laser_sync": True, "run_spindle": 150, "run_feed": 300},
        watchdog_interval=0.2,
        in_wait_no_motion_s=1.5,
    )
    d, s, job = h.start_stream(gcode=LIVE_LATENCY_JOB)
    t0 = time.monotonic()
    d.wait_for_job(timeout=15)
    elapsed = time.monotonic() - t0

    assert elapsed < 2.1, f"the shortened threshold should have tripped before the ok ({elapsed:.2f}s)"
    assert d.state == "error"
    result = _result(job)
    assert result["end_state"] == "Watchdog"
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "# watchdog: laser_on_no_motion offending_line=M5" in ev
    assert d._homed is False


# --------------------------------------------------------------------------- #
# LBK-37: serial loss mid-job left the daemon attached, homed and serving stale status
# --------------------------------------------------------------------------- #
class UnplugFake(FakeGrblSerial):
    """Fake that drops off the bus mid-stream: reads/writes raise OSError like the CH340.

    Attempted writes are still recorded (the wire went away mid-attempt), so a test can
    assert that the fail-closed steps were attempted on the dead handle.
    """

    def __init__(self, *, after_lines=5, **kw):
        self._after = after_lines
        self.unplugged = False
        super().__init__(**kw)

    def _raise(self):
        raise OSError(
            "GetOverlappedResult failed (PermissionError(13, 'Access is denied.', None, 5))"
        )

    def readline(self):
        if self.unplugged:
            self._raise()
        if self._line_count >= self._after and self.state == "Run":
            self.unplugged = True
            self._raise()
        return super().readline()

    def write(self, data):
        if self.unplugged:
            self.written.append(data if isinstance(data, bytes) else data.encode())
            self._raise()
        return super().write(data)


def test_serial_loss_mid_stream_marks_link_lost_and_clears_state(tmp_path):
    from test_delta2_fixes import SQUARE_13

    h = Harness(tmp_path, fake_cls=UnplugFake, fake_kwargs={"after_lines": 5}, stream_timeout=0.3)
    d, s, job = h.start_stream(gcode=SQUARE_13)
    assert d.wait_for_job(timeout=10) is True

    # the job settled as a serial error (LBK-31b), and the link is now marked lost
    assert d.state == "error"
    result = _result(job)
    assert result["state"] == "error" and result["end_state"] == "Error"
    assert any("serial error" in e for e in result["errors"])
    assert result["lines_ok"] < result["lines_total"]

    assert d._serial_lost is True and d._homed is False
    assert d._last_machine_status is None, "the cached Run/FS sample must be dropped"
    reader = h.session("read")
    st = d.handle(reader, "get_status", {})
    assert st["attached"] is False, "a dead link must not report attached"
    assert st["link"] == "lost" and st["serial_lost"] is True and st["serial_error"]
    assert st["homed"] is False
    assert st["machine_status"] is None and st["mpos"] is None and st["fs"] is None
    # no stale Run/Idle sample is ever served afterwards
    st2 = d.handle(reader, "get_status", {})
    assert st2["link"] == "lost" and st2["machine_status"] is None and st2["mpos"] is None
    lm = d.handle(reader, "list_machines", {})
    assert lm["machines"][0]["connected"] is False

    # audit: one serial_lost record + the fail-closed intervention, attempted on the handle
    recs = _audit(h)
    lost = [r for r in recs if r["action"] == "serial_lost"]
    assert len(lost) == 1
    assert lost[0]["result"] == "port_lost"
    assert lost[0]["args"]["port"] == "FAKE0"
    assert "Access is denied" in lost[0]["args"]["error"]
    assert lost[0]["args"]["fail_closed_attempted"] is True
    assert any(r["action"] == "intervene" and r["args"]["reason"] == "serial_lost" for r in recs)
    ev = job.evidence_path.read_text(encoding="utf-8")
    assert "< serial error:" in ev
    assert "# watchdog: serial_lost offending_line=" in ev
    assert "# watchdog: feed hold -> M5 -> soft reset" in ev
    written = _written(h)
    assert b"!" in written, "feed hold not attempted on the dead handle"
    assert b"\x18" in written, "soft reset not attempted on the dead handle"

    # abort on a dead port is honest: accepted, not delivered, error named, audited
    res = d.handle(reader, "abort", {})
    assert res["aborted"] is True and res["was_streaming"] is False
    assert res["delivered"] is False
    assert "serial abort failed" in res["error"]
    assert d._homed is False
    rec = [r for r in _audit(h) if r["action"] == "abort"][-1]
    assert rec["result"] == "serial_error" and rec["args"]["delivered"] is False

    # commands that need the controller are refused until the port is re-attached
    with pytest.raises(RpcError) as exc:
        d.handle(s, "home", {})
    assert exc.value.code == -32004 and "serial link lost" in exc.value.message

    # re-attach clears the lost state
    out = d.handle(s, "attach", {"port": "FAKE0"})
    assert out["attached"] is True
    assert d._serial_lost is False
    st3 = d.handle(reader, "get_status", {})
    assert st3["attached"] is True and st3["link"] == "attached" and st3["serial_lost"] is False


def test_get_status_poll_on_a_dead_link_marks_it_lost_and_never_serves_the_cache(tmp_path):
    h = Harness(
        tmp_path, fake_cls=UnplugFake, fake_kwargs={"after_lines": 999}, stream_timeout=0.3
    )
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    assert d._homed is True
    reader = h.session("read")
    before = d.handle(reader, "get_status", {})
    assert before["attached"] is True and before["machine_status"]["state"] == "Idle"
    assert before["link"] == "attached"

    h.fakes[0].unplugged = True  # the CH340 drops off the bus while idle
    st = d.handle(reader, "get_status", {})
    assert st["attached"] is False and st["link"] == "lost"
    assert st["serial_lost"] is True
    assert st["homed"] is False, "a lost link cannot keep a position reference"
    assert st["machine_status"] is None and st["mpos"] is None and st["fs"] is None
    recs = [r for r in _audit(h) if r["action"] == "serial_lost"]
    assert len(recs) == 1 and recs[0]["result"] == "port_lost"

    st2 = d.handle(reader, "get_status", {})
    assert st2["link"] == "lost" and st2["machine_status"] is None
    assert len([r for r in _audit(h) if r["action"] == "serial_lost"]) == 1


# --------------------------------------------------------------------------- #
# LBK-38: minors group (D3-6..D3-12 + observations)
# --------------------------------------------------------------------------- #
def test_same_port_resolves_windows_and_posix_aliases():
    from laserbeakd.daemon import _normalize_port, _same_port

    # (a) Windows device namespace prefix
    assert _same_port("\\\\.\\FAKE0", "FAKE0")
    assert _same_port("//./fake0", "FAKE0")
    assert _same_port("  COM8 ", "com8")
    assert not _same_port("FAKE0", "FAKE1")
    # (a) POSIX path normalisation (realpath) — `..` segments collapse
    assert _same_port("/dev/serial/../ttyUSB0", "/dev/ttyUSB0")
    assert _normalize_port("/dev/serial/by-id/..") == _normalize_port("/dev/serial")
    assert not _same_port("/dev/ttyUSB0", "/dev/ttyUSB1")


def test_probe_refuses_an_alias_of_the_attached_port(tmp_path):
    import os

    h = Harness(tmp_path, fake_kwargs={"reset_on_open": False, "banner_on_nudge": False})
    d = h.daemon
    s = h.session("machine")
    d.handle(s, "attach", {"port": "FAKE0"})
    d.handle(s, "home", {})
    reader = h.session("read")
    before = len(_written(h))
    for alias in ("FAKE0", "\\\\.\\FAKE0", "//./FAKE0", "  fake0 "):
        with pytest.raises(RpcError) as exc:
            d.handle(reader, "probe", {"port": alias, "settle": 0.01, "timeout": 0.2})
        assert exc.value.code == -32003, f"{alias!r} bypassed the owned-port refusal"
        assert "owns that port" in exc.value.message
    assert b"\x18" not in _written(h)[before:]
    assert d._homed is True

    # a POSIX symlink alias resolves to the attached port too (POSIX-only: Windows
    # COM ports are not filesystem symlinks, even when Developer Mode allows os.symlink)
    if os.name != "posix":
        return
    real = tmp_path / "ttyUSB0"
    real.touch()
    alias = tmp_path / "by-id-usb-X"
    try:
        os.symlink(real, alias)
    except (OSError, NotImplementedError):
        return
    d.detach()
    d.handle(s, "attach", {"port": str(real)})
    with pytest.raises(RpcError) as exc:
        d.handle(reader, "probe", {"port": str(alias), "settle": 0.01})
    assert exc.value.code == -32003


def test_attach_is_serialised_with_a_probe_and_get_status_stays_non_blocking(tmp_path):
    import threading

    h = Harness(tmp_path, fake_kwargs={"reset_on_open": False, "banner_on_nudge": False})
    d = h.daemon
    ops = h.session("machine")
    reader = h.session("read")
    d.handle(ops, "attach", {"port": "FAKE0"})
    assert d.handle(reader, "get_status", {})["machine_status_stale"] is False

    results: dict = {}

    def run_probe():
        results["probe"] = d.handle(reader, "probe", {"port": "FAKE1", "settle": 0.8, "timeout": 0.5})

    t = threading.Thread(target=run_probe, daemon=True)
    t.start()
    time.sleep(0.15)  # the probe now holds the serial lock inside its settle drain

    t0 = time.monotonic()
    st = d.handle(reader, "get_status", {})
    status_elapsed = time.monotonic() - t0
    assert status_elapsed < 0.3, f"get_status blocked {status_elapsed:.2f}s on the probe's lock"
    assert st["machine_status_stale"] is True, "a cached sample served behind a probe is stale"

    t0 = time.monotonic()
    out = d.handle(ops, "attach", {"port": "FAKE0"})
    attach_elapsed = time.monotonic() - t0
    t.join(timeout=5)
    assert out["attached"] is True
    assert attach_elapsed >= 0.3, f"attach was not serialised with the probe ({attach_elapsed:.2f}s)"
    assert results["probe"]["ok"] is True


def test_probe_baud_is_validated_numerically_and_audited_with_the_session(tmp_path):
    from laserbeakd.daemon import PROBE_BAUD_RANGE

    assert PROBE_BAUD_RANGE == (1, 4_000_000)
    h = Harness(tmp_path)
    d = h.daemon
    reader = h.session("read")
    bad_values = ["abc", 0, -1, 10**12, True, 115200.5, float("nan"), [115200], {"baud": 1}]
    for bad in bad_values:
        with pytest.raises(RpcError) as exc:
            d.handle(
                reader, "probe", {"port": "FAKE1", "baud": bad, "settle": 0.01, "timeout": 0.2}
            )
        assert exc.value.code == -32602, f"baud={bad!r} -> {exc.value.code}: {exc.value.message}"
        assert "baud" in exc.value.message
    assert h.fakes == [], "no invalid baud may reach the serial factory"
    recs = [r for r in _audit(h) if r["action"] == "probe"]
    assert len(recs) == len(bad_values)
    assert all(r["result"] == "denied:params" for r in recs)
    assert all(r["args"]["session_id"] == reader.id for r in recs)

    # a valid explicit baud still works; the audit names the session and the baud
    out = d.handle(reader, "probe", {"port": "FAKE1", "baud": 9600, "settle": 0.02, "timeout": 0.3})
    assert out["ok"] is True
    rec = [r for r in _audit(h) if r["action"] == "probe"][-1]
    assert rec["args"]["session_id"] == reader.id
    assert rec["args"]["baud"] == 9600
    assert rec["args"]["port"] == "FAKE1"


def test_legacy_min_feed_below_the_floor_is_clamped_with_a_warning_not_rejected():
    d = json.loads(json.dumps(T1_PRO_DICT))
    d["min_feed_mm_per_min"] = 5  # valid under the pre-LBK-26 schema
    with pytest.warns(UserWarning, match="below the 10 mm/min floor; clamping to 10"):
        p = MachineProfile.from_dict(d)
    assert p.min_feed_mm_per_min == 10.0
    # still rejected: non-positive and non-numeric values
    from laserbeakd.profiles import ValidationError

    for bad in (0, -1, -60, "300", True, None, [10]):
        d2 = json.loads(json.dumps(T1_PRO_DICT))
        d2["min_feed_mm_per_min"] = bad
        with pytest.raises(ValidationError):
            MachineProfile.from_dict(d2)


def test_validate_stream_line_rejects_zero_and_negative_speed(tmp_path):
    p = MachineProfile.from_dict(T1_PRO_DICT)
    for bad in ("M3 S0", "M3 S-5", "M4 S-1", "G1 X10 Y10 S-5", "G0 X10 Y10 S0", "g1 x10 y10 s-5"):
        v = validate_stream_line(bad, p, True)
        assert v is not None and "must be > 0" in v, f"{bad} should be rejected, got {v!r}"
    assert validate_stream_line("M3 S150", p, True) is None
    assert validate_stream_line("G1 X10 Y10 S150", p, True) is None
    # the send path stops the beam instead of streaming a negative-speed line
    h = Harness(tmp_path)
    d, s, job = h.start_stream(gcode="G21\nG90\nM3 S-5\nM5\n")
    d.wait_for_job(timeout=5)
    result = _result(job)
    assert result["end_state"] == "GuardViolation"
    assert any("must be > 0" in e for e in result["errors"])
    assert b"S-5" not in _written(h)
    assert b"\x18" in _written(h)


def test_daemon_json_publishes_the_http_endpoint(tmp_path):
    import os
    import subprocess
    import sys

    from test_delta2_fixes import _http

    data = str(tmp_path / "data")
    env = dict(os.environ)
    env.pop("LASERBEAKD_HOME", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "laserbeakd", "--data-dir", data, "serve", "--http", "--http-port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    info_path = tmp_path / "data" / "daemon.json"
    try:
        info = json.loads(proc.stdout.readline())
        published = json.loads(info_path.read_text(encoding="utf-8"))
        assert published["admin_port"] > 0
        assert "http" in published, "daemon.json must publish the HTTP endpoint with --http"
        assert published["http"]["host"] == "127.0.0.1"
        assert published["http"]["port"] > 0
        assert published["http"] == info["http"]
        code, body = _http(published["http"]["port"], "/health")
        assert code == 200 and body["ok"] is True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


# --------------------------------------------------------------------------- #
# LBK-39: prepare_job with bad param types returned -32603 and left an orphan folder
# --------------------------------------------------------------------------- #
def test_prepare_job_rejects_bad_types_as_params_error_without_an_orphan_folder(tmp_path):
    h = Harness(tmp_path)
    _slow_preset(h.store)
    src = _rect_svg(tmp_path)
    d = h.daemon
    designer = h.session("design")
    jobs_dir = h.roots.jobs_dir
    assert not jobs_dir.is_dir() or list(jobs_dir.iterdir()) == []

    bad_cases = [
        ({"size_mm": [10, 10]}, "size_mm must be a number"),
        ({"size_mm": "10"}, "size_mm must be a number"),
        ({"size_mm": -5}, "size_mm must be > 0"),
        ({"size_mm": True}, "size_mm must be a number"),
        ({"thickness_mm": "3"}, "thickness_mm must be a number"),
        ({"thickness_mm": -1}, "thickness_mm must be >= 0"),
        ({"threshold": "128"}, "threshold must be an integer"),
        ({"threshold": 128.5}, "threshold must be an integer"),
        ({"min_dot_mm": [0.1]}, "min_dot_mm must be a number"),
        ({"min_dot_mm": 0}, "min_dot_mm must be > 0"),
        ({"mode": 3}, "mode must be a string"),
        ({"material": 7}, "material must be a non-empty string"),
        ({"slug": 5}, "slug must be a non-empty string"),
        ({"source": ["x.svg"]}, "source must be a path string"),
    ]
    for extra, needle in bad_cases:
        params = {"source": str(src), "material": "slowwood", "thickness_mm": 3.0}
        params.update(extra)
        with pytest.raises(RpcError) as exc:
            d.handle(designer, "prepare_job", params)
        assert exc.value.code == -32602, f"{extra!r} -> {exc.value.code}: {exc.value.message}"
        assert needle in exc.value.message, f"{extra!r} -> {exc.value.message!r}"

    # no rejected request created or left behind a job folder
    assert not jobs_dir.is_dir() or list(jobs_dir.iterdir()) == []

    # the same call through the JSON-RPC dispatcher is -32602, never the old -32603
    from laserbeakd.rpc import dispatch_request

    resp = dispatch_request(
        d,
        designer,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "prepare_job",
            "params": {"source": str(src), "material_id": "slowwood", "size_mm": [10, 10]},
        },
    )
    assert resp["error"]["code"] == -32602
    assert "size_mm must be a number" in resp["error"]["message"]
    assert not jobs_dir.is_dir() or list(jobs_dir.iterdir()) == []

    # a valid request still works and creates exactly one job folder
    ok = d.handle(
        designer,
        "prepare_job",
        {"source": str(src), "material_id": "slowwood", "size_mm": 10},
    )
    assert ok["job_id"] and ok["size_mm"]
    assert [p.name for p in jobs_dir.iterdir()] == [ok["job_id"]]


def test_prepare_job_failure_after_folder_creation_leaves_no_orphan(tmp_path, monkeypatch):
    from PIL import Image

    from laserbeakd import artwork

    h = Harness(tmp_path)
    _slow_preset(h.store)
    jobs_dir = h.roots.jobs_dir
    png = tmp_path / "sq.png"
    img = Image.new("L", (8, 8), 255)
    img.paste(0, (2, 2, 6, 6))  # dark square on a white background
    img.save(png)

    # potrace missing: an ArtworkError raised after the folder was created
    monkeypatch.setattr(artwork.shutil, "which", lambda name: None)
    with pytest.raises(artwork.ArtworkError) as exc:
        artwork.prepare_job(h.roots, png, material_id="slowwood", mode="vectorize")
    assert "potrace" in str(exc.value)
    assert not jobs_dir.is_dir() or list(jobs_dir.iterdir()) == []

    # an unexpected error inside the folder build is converted + cleaned up too
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(artwork, "render_preview", boom)
    with pytest.raises(artwork.ArtworkError) as exc2:
        artwork.prepare_job(h.roots, png, material_id="slowwood", mode="threshold")
    assert "failed to prepare job" in str(exc2.value) and "kaboom" in str(exc2.value)
    assert not jobs_dir.is_dir() or list(jobs_dir.iterdir()) == []

    # a direct library call with a bad size_mm is a clean ArtworkError, no folder
    with pytest.raises(artwork.ArtworkError) as exc3:
        artwork.prepare_job(h.roots, _rect_svg(tmp_path), material_id="slowwood", size_mm=[10, 10])
    assert "size_mm must be a number" in str(exc3.value)
    assert not jobs_dir.is_dir() or list(jobs_dir.iterdir()) == []
