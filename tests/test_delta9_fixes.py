"""Regression tests for delta-9 follow-ups (LBK-22, LBK-50, LBK-24, LBK-25)."""

from __future__ import annotations

import json
import threading
import time

import pytest
from test_delta2_fixes import SQUARE_13, Harness

from laserbeakd.daemon import ERR_STATE, RpcError
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.paths import resolve_roots
from laserbeakd.store import T1_PRO_DICT, ProfileStore
from laserbeakd.transport import parse_status, probe


class _RunThenIdleFake(FakeGrblSerial):
    """Stays in `Run` for the first `run_polls` `?` queries, then reports `Idle`."""

    def __init__(self, *, run_polls: int = 3, **kw):
        super().__init__(**kw)
        self._remaining_run_polls = run_polls
        self.status_polls = 0
        if run_polls > 0:
            self.state = "Run"

    def _status_line(self) -> str:
        self.status_polls += 1
        if self._remaining_run_polls > 0:
            self._remaining_run_polls -= 1
            if self._remaining_run_polls == 0:
                # Next poll (or after this Run) transitions; keep this one Run so caller
                # definitely sees at least `run_polls` Run samples.
                pass
            return super()._status_line()
        self.state = "Idle"
        return super()._status_line()


class _AlwaysRunFake(FakeGrblSerial):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.state = "Run"

    def _process(self, line: str) -> None:
        super()._process(line)
        # Keep state as Run even after $H so we test send's Idle gate
        if line.strip().upper() == "$H":
            self.state = "Run"


class _MposWcoFake(FakeGrblSerial):
    """Simulates a board with $10=1: reports MPos+WCO on first poll, then MPos only."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._poll_idx = 0

    def _status_line(self) -> str:
        self._poll_idx += 1
        if self._poll_idx == 1:
            return "<Idle|MPos:15.000,25.000,0.000|FS:0,0|WCO:5.000,10.000,0.000>"
        return "<Idle|MPos:20.000,30.000,0.000|FS:0,0>"


# --------------------------------------------------------------------------- #
# LBK-22: gate `send` on machine-status Idle + resolve wpos from MPos+WCO
# --------------------------------------------------------------------------- #


def test_send_waits_for_idle_after_frame_happy_path(tmp_path):
    h = Harness(
        tmp_path,
        fake_cls=_RunThenIdleFake,
        fake_kwargs={"run_polls": 3},
        idle_wait_timeout_s=2.0,
        idle_poll_interval_s=0.01,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    # _RunThenIdleFake started in Run; ensure $H didn't leave it Idle for this test:
    h.fakes[0].state = "Run"
    h.fakes[0]._remaining_run_polls = 3

    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    h.daemon.handle(s, "frame", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})
    res = h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert res["started"] is True
    assert h.fakes[0].status_polls >= 4  # 3 Run + at least 1 Idle
    assert h.daemon.wait_for_job(timeout=5.0)
    assert h.daemon.state == "idle"
    assert h.daemon._job is not None
    assert h.daemon._job.state == "done"
    assert h.daemon._job.end_state == "Idle"


def test_send_times_out_when_machine_never_becomes_idle(tmp_path):
    h = Harness(
        tmp_path,
        fake_cls=_AlwaysRunFake,
        idle_wait_timeout_s=0.12,
        idle_poll_interval_s=0.02,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    with pytest.raises(RpcError) as exc:
        h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert exc.value.code == ERR_STATE
    assert "idle" in exc.value.message.lower()
    # Fail-closed: no stream started, job remains armed
    assert h.daemon.state == "armed"
    assert h.daemon._job is not None
    assert h.daemon._job.state == "armed"
    assert h.daemon._job.lines_done == 0
    assert h.daemon._stream_thread is None

    # D9-3: Idle-wait timeout is audited as denied:not_idle
    audit_path = h.roots.logs_dir / "audit.jsonl"
    audits = [
        json.loads(ln)
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(
        a.get("action") == "send" and a.get("result") == "denied:not_idle"
        for a in audits
    )

    # D9-2: Timeout did not burn the single-use send token — still redeemable once Idle
    h.fakes[0].state = "Idle"
    res = h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert res["started"] is True
    assert h.daemon.wait_for_job(timeout=5.0)


def test_send_alarm_refusal_audits_and_preserves_token(tmp_path):
    h = Harness(tmp_path, idle_wait_timeout_s=1.0, idle_poll_interval_s=0.02)
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    h.fakes[0].state = "Alarm:1"
    with pytest.raises(RpcError) as exc:
        h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert exc.value.code == ERR_STATE
    assert "alarm" in exc.value.message.lower()

    audit_path = h.roots.logs_dir / "audit.jsonl"
    audits = [
        json.loads(ln)
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(
        a.get("action") == "send" and a.get("result") == "denied:alarm"
        for a in audits
    )

    # D9-2: Alarm refusal did not burn the single-use send token
    h.fakes[0].state = "Idle"
    res = h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert res["started"] is True
    assert h.daemon.wait_for_job(timeout=5.0)


def test_send_abort_during_idle_wait_fails_closed_and_sends_zero_lines(tmp_path):
    """D9-1: abort during Idle wait must not be swallowed by Ctrl-X making machine Idle."""
    import threading
    import time

    # Disable require_homed so we prove the Idle gate (not the homed guard) stops the job
    h = Harness(
        tmp_path,
        fake_cls=_AlwaysRunFake,
        fake_kwargs={"reset_on_open": False},
        idle_wait_timeout_s=3.0,
        idle_poll_interval_s=0.02,
    )
    prof = h.daemon._active_profile()
    prof.homing.require_homed = False
    h.daemon.store.save_machine(prof)

    s = h.session("machine")
    reader = h.session("read")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    send_exc: list[BaseException] = []

    def do_send():
        try:
            h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
        except BaseException as e:
            send_exc.append(e)

    t = threading.Thread(target=do_send)
    t.start()
    time.sleep(0.25)
    abort_res = h.daemon.handle(reader, "abort", {})
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert abort_res["aborted"] is True

    assert len(send_exc) == 1 and isinstance(send_exc[0], RpcError)
    assert send_exc[0].code == ERR_STATE
    assert h.daemon.state == "armed"
    assert h.daemon._job is not None
    assert h.daemon._job.state == "armed"
    assert h.daemon._job.lines_done == 0
    assert h.daemon._stream_thread is None

    # Zero job lines written after Ctrl-X (\x18)
    raw_written = b"".join(h.fakes[0].written)
    last_reset_idx = raw_written.rfind(b"\x18")
    assert last_reset_idx != -1
    after_reset = raw_written[last_reset_idx + 1 :].decode("ascii", errors="replace")
    for line in SQUARE_13.splitlines():
        assert line not in after_reset, f"job line {line!r} was sent after Ctrl-X!"

    audit_path = h.roots.logs_dir / "audit.jsonl"
    audits = [
        json.loads(ln)
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert sum(1 for a in audits if a.get("action") == "abort") == 1
    assert not any(
        a.get("action") == "send" and a.get("result") == "started"
        for a in audits
    )
    assert any(
        a.get("action") == "send" and a.get("result") == "denied:aborted"
        for a in audits
    )


def test_send_abort_between_post_wait_recheck_and_stream_start_fails_closed(tmp_path):
    """LBK-52 / D10-1: abort landing after post-wait re-check must not be swallowed."""
    h = Harness(tmp_path, idle_wait_timeout_s=2.0, idle_poll_interval_s=0.01)
    s = h.session("machine")
    s_abort = h.session("read")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    orig_read_gcode = h.daemon._read_gcode

    def read_gcode_with_abort(path):
        lines = orig_read_gcode(path)
        h.daemon.handle(s_abort, "abort", {})
        return lines

    h.daemon._read_gcode = read_gcode_with_abort

    with pytest.raises(RpcError) as exc:
        h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert exc.value.code == ERR_STATE
    assert h.daemon.state == "armed"
    assert h.daemon._job is not None
    assert h.daemon._job.state == "armed"
    assert h.daemon._job.lines_done == 0
    assert h.daemon._stream_thread is None

    raw_written = b"".join(h.fakes[0].written)
    last_reset_idx = raw_written.rfind(b"\x18")
    assert last_reset_idx != -1
    after_reset = raw_written[last_reset_idx + 1 :].decode("ascii", errors="replace")
    for line in SQUARE_13.splitlines():
        assert line not in after_reset, f"job line {line!r} was sent after Ctrl-X!"

    audit_path = h.roots.logs_dir / "audit.jsonl"
    audits = [
        json.loads(ln)
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert sum(1 for a in audits if a.get("action") == "abort") == 1
    assert not any(
        a.get("action") == "send" and a.get("result") == "started"
        for a in audits
    )
    assert sum(
        1 for a in audits if a.get("action") == "send" and a.get("result") == "denied:aborted"
    ) == 1


@pytest.mark.parametrize("reattach", [False, True])
def test_send_detach_or_reattach_during_idle_wait_refused_and_audited(tmp_path, reattach):
    """LBK-52 / D10-2 & D10-3: detach or detach+attach during Idle wait refuses send & audits."""
    h = Harness(
        tmp_path,
        fake_cls=_AlwaysRunFake,
        idle_wait_timeout_s=2.0,
        idle_poll_interval_s=0.01,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    send_exc: list[BaseException] = []

    def do_send():
        try:
            h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
        except BaseException as e:
            send_exc.append(e)

    t = threading.Thread(target=do_send)
    t.start()
    time.sleep(0.05)
    h.daemon.detach()
    if reattach:
        h.daemon.handle(s, "attach", {"port": "FAKE2"})
    t.join(timeout=5.0)
    assert not t.is_alive()

    assert len(send_exc) == 1 and isinstance(send_exc[0], RpcError)
    assert send_exc[0].code == ERR_STATE
    assert h.daemon.state == "armed"
    assert h.daemon._job is not None
    assert h.daemon._job.lines_done == 0
    assert h.daemon._stream_thread is None

    audit_path = h.roots.logs_dir / "audit.jsonl"
    audits = [
        json.loads(ln)
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(
        a.get("action") == "send" and a.get("result") == "denied:detached"
        for a in audits
    )


def test_parse_status_and_get_status_resolve_wpos_from_mpos_and_wco(tmp_path):
    st = parse_status("<Idle|MPos:15.000,25.000,0.000|FS:0,0|WCO:5.000,10.000,0.000>")
    assert st["mpos"] == [15.0, 25.0, 0.0]
    assert st["wpos"] == [10.0, 15.0, 0.0]

    # Without WCO, parse_status leaves wpos as None
    st_no_wco = parse_status("<Idle|MPos:15.000,25.000,0.000|FS:0,0>")
    assert st_no_wco["mpos"] == [15.0, 25.0, 0.0]
    assert st_no_wco["wpos"] is None

    # Daemon get_status caches WCO across polls on the same attachment
    h = Harness(tmp_path, fake_cls=_MposWcoFake)
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})

    gs1 = h.daemon.handle(s, "get_status", {})
    assert gs1["mpos"] == [15.0, 25.0, 0.0]
    assert gs1["wpos"] == [10.0, 15.0, 0.0]

    gs2 = h.daemon.handle(s, "get_status", {})
    assert gs2["mpos"] == [20.0, 30.0, 0.0]
    assert gs2["wpos"] == [15.0, 20.0, 0.0]


class _MposOnlyT1ProFake(FakeGrblSerial):
    """Simulates Hanboost T1 Pro with $10=1: MPos only, never emits WCO:."""

    def __init__(self, *, g54: str = "0.000,0.000,0.000", active_wcs: str = "G54", **kw):
        super().__init__(**kw)
        self.g54 = g54
        self.active_wcs = active_wcs
        self.mpos = [0.0, 0.0, 0.0]
        self.query_counts = {"$G": 0, "$#": 0}

    def _status_line(self) -> str:
        x, y, z = self.mpos
        return f"<Idle|MPos:{x:.3f},{y:.3f},{z:.3f}|FS:0,0|Ov:100,100,100>"

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()
        if cmd == "$G":
            self.query_counts["$G"] += 1
            self._emit(f"[GC:G0 {self.active_wcs} G17 G21 G90 G94 M5 M9 T0 F0 S0]")
            self._emit("ok")
            return
        if cmd == "$#":
            self.query_counts["$#"] += 1
            self._emit(f"[G54:{self.g54}]")
            self._emit("[G55:1.000,2.000,0.000]")
            self._emit("ok")
            return
        super()._process(line)


class _ErrorOnOffsetsFake(_MposOnlyT1ProFake):
    """Board that returns error:20 on $# (and/or $G)."""

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()
        if cmd == "$#":
            self.query_counts["$#"] += 1
            self._emit("error:20")
            return
        super()._process(line)


class _TimeoutOnOffsetsFake(_MposOnlyT1ProFake):
    """Board that never answers $# (simulates timeout)."""

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()
        if cmd == "$#":
            self.query_counts["$#"] += 1
            return  # no ok/error -> timeout
        super()._process(line)


def test_get_status_resolves_wpos_for_mpos_only_board_no_wco(tmp_path):
    """LBK-22-F1 (a): MPos-only board with no WCO ever resolves wpos and caches WCO."""
    h = Harness(
        tmp_path,
        fake_cls=_MposOnlyT1ProFake,
        fake_kwargs={"g54": "2.500,3.500,0.000"},
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})

    gs1 = h.daemon.handle(s, "get_status", {})
    assert gs1["mpos"] == [0.0, 0.0, 0.0]
    assert gs1["wpos"] == [-2.5, -3.5, 0.0]
    assert gs1["wpos_source"] == "offsets"

    h.fakes[0].mpos = [12.5, 7.25, 0.0]
    gs2 = h.daemon.handle(s, "get_status", {})
    assert gs2["mpos"] == [12.5, 7.25, 0.0]
    assert gs2["wpos"] == [10.0, 3.75, 0.0]
    assert gs2["wpos_source"] == "offsets"
    # Hot status-poll path must not re-query $G/$# on every poll
    assert h.fakes[0].query_counts["$G"] <= 1
    assert h.fakes[0].query_counts["$#"] <= 1


def test_get_status_resolves_wpos_from_nonzero_g54_offset(tmp_path):
    """LBK-22-F1 (c): non-zero G54 from $# yields wpos = mpos - G54."""
    h = Harness(tmp_path, fake_cls=_MposOnlyT1ProFake, fake_kwargs={"g54": "5.000,10.000,0.000"})
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.fakes[0].mpos = [15.0, 25.0, 0.0]

    gs = h.daemon.handle(s, "get_status", {})
    assert gs["mpos"] == [15.0, 25.0, 0.0]
    assert gs["wpos"] == [10.0, 15.0, 0.0]


@pytest.mark.parametrize("fake_cls", [_ErrorOnOffsetsFake, _TimeoutOnOffsetsFake])
def test_get_status_falls_back_to_zero_wco_when_offsets_error_or_timeout(tmp_path, fake_cls):
    """LBK-22-F1 (d): error or timeout on $# still attaches and falls back to [0,0,0]."""
    h = Harness(tmp_path, fake_cls=fake_cls, stream_timeout=0.1)
    s = h.session("machine")
    att = h.daemon.handle(s, "attach", {"port": "FAKE"})
    assert att["attached"] is True

    h.fakes[0].mpos = [3.0, 4.0, 0.0]
    gs = h.daemon.handle(s, "get_status", {})
    assert gs["mpos"] == [3.0, 4.0, 0.0]
    assert gs["wpos"] == [3.0, 4.0, 0.0]

    # Subsequent poll does not stall or re-query $#
    gs2 = h.daemon.handle(s, "get_status", {})
    assert gs2["wpos"] == [3.0, 4.0, 0.0]
    assert h.fakes[0].query_counts["$#"] == 1


# --------------------------------------------------------------------------- #
# LBK-50: delta-8 follow-ups (D8-1..D8-5, D8-7, D8-9)
# --------------------------------------------------------------------------- #


class _BetweenLinePollOsErrorFake(FakeGrblSerial):
    """Raises OSError when `?` is polled after at least 2 G-code lines have run."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._g_lines = 0

    def write(self, data: bytes) -> int:
        if b"?" in data and self._g_lines >= 2:
            raise OSError("simulated USB disconnect on status poll")
        return super().write(data)

    def _process(self, line: str) -> None:
        if line.strip().upper().startswith(("G0", "G1", "M3", "M5")):
            self._g_lines += 1
        super()._process(line)


def test_between_line_watchdog_poll_oserror_ends_as_error_with_serial_lost(tmp_path):
    """D8-3: OSError in between-line _watchdog_poll settles job as Error + serial_lost."""
    h = Harness(
        tmp_path,
        fake_cls=_BetweenLinePollOsErrorFake,
        watchdog_interval=0.0,
    )
    d, _s, job = h.start_stream(gcode=SQUARE_13)
    assert d.wait_for_job(timeout=5.0)
    res = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert res["end_state"] == "Error"
    assert res["state"] == "error"
    audit_path = h.roots.logs_dir / "audit.jsonl"
    audits = [
        json.loads(ln)
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    lost = [a for a in audits if a.get("action") == "serial_lost"]
    assert len(lost) == 1
    assert "simulated USB disconnect" in lost[0]["args"]["error"]


class _PauseDuringWaitFake(FakeGrblSerial):
    """Reports `pause_state` (Hold:0 or Door:0) for `pause_s`, then `Run` at slow then fast speed."""

    def __init__(
        self,
        *,
        pause_state: str = "Hold:0",
        pause_s: float = 1.30,
        slow_s: float = 1.20,
        **kw,
    ):
        super().__init__(**kw)
        self.pause_state = pause_state
        self.pause_s = pause_s
        self.slow_s = slow_s
        self._motion_started_at: float | None = None
        self._last_poll_at: float | None = None
        self._x = 1.0
        self.saw_pause = False

    def _status_line(self) -> str:
        import time

        in_motion = self._spindle_on or self._planner_s > 0 or self._pending_ok_at is not None
        if not in_motion:
            return super()._status_line()
        now = time.monotonic()
        if self._motion_started_at is None:
            self._motion_started_at = now
            self._last_poll_at = now
        elapsed = now - self._motion_started_at
        dt = max(0.0, now - (self._last_poll_at or now))
        self._last_poll_at = now
        if elapsed < self.pause_s:
            self.saw_pause = True
            return f"<{self.pause_state}|WPos:{self._x:.3f},1.000,0.000|FS:0,150|Pn:XYZ>"
        if elapsed < self.pause_s + self.slow_s:
            # Advance at F48 (0.80 mm/s)
            self._x += 0.80 * dt
            return f"<Run|WPos:{self._x:.3f},1.000,0.000|FS:48,150|Pn:XYZ>"
        self._x += 10.0 * dt
        return f"<Run|WPos:{self._x:.3f},1.000,0.000|FS:600,150|Pn:XYZ>"


@pytest.mark.parametrize("pause_state", ["Hold:0", "Door:0"])
def test_job_level_hold_and_door_pause_pauses_fifo_drain_and_resumes(tmp_path, pause_state):
    """D8-2 + D8-5: job-level Hold/Door pause pauses FIFO yardstick so slow segment doesn't trip."""
    # Mixed-feed job: 1.20 s at F48 (0.80 mm/s, required 0.36 mm/s) followed by 2.00 s at F600
    # (10.0 mm/s, required 0.45 mm/s). The pause lasts 1.30 s > 1.20 s.
    # If the FIFO yardstick does NOT pause, it drains past F48 into F600 during the pause,
    # so resuming at F48's real 0.80 mm/s (~0.37 mm/s avg since pause start) fails F600's
    # 0.45 mm/s check and false-trips at in_wait_no_motion_s=2.60 s.
    gcode = (
        "G21\n"
        "G90\n"
        "M5\n"
        "G0 X1.000 Y1.000\n"
        "M3 S150\n"
        "G1 F48\n"
        "G1 X1.960 Y1.000\n"
        "G1 F600\n"
        "G1 X21.960 Y1.000\n"
        "M5\n"
    )
    h = Harness(
        tmp_path,
        fake_cls=_PauseDuringWaitFake,
        fake_kwargs={"pause_state": pause_state, "pause_s": 1.30, "slow_s": 1.60, "laser_sync": True},
        stream_timeout=5.0,
        watchdog_interval=0.05,
        in_wait_no_motion_s=2.60,
    )
    d, _s, job = h.start_stream(gcode=gcode)
    assert d.wait_for_job(timeout=8.0)
    assert h.fakes[0].saw_pause
    res = json.loads(job.result_path.read_text(encoding="utf-8"))
    assert res["end_state"] == "Idle"
    assert res["state"] == "done"
    # Verify MotionModel's expected_rate_mm_s pauses on Door just like Hold
    from laserbeakd.transport import is_paused_state

    assert is_paused_state("Hold:0")
    assert is_paused_state("Door:1")
    assert not is_paused_state("Run")


# --------------------------------------------------------------------------- #
# LBK-24: probe after Ctrl-X reset ignores boot [MSG:...] + ok before $I reply
# --------------------------------------------------------------------------- #


class _BootMsgBurstFake(FakeGrblSerial):
    """Simulates a board whose Ctrl-X reset emits banner+ok, then [MSG:...] + ok before $I."""

    def __init__(self, **kw):
        super().__init__(
            banner="Grbl 1.1h ['$' for help]",
            producer="THMG LS WIFI V1.1",
            version="1.1h.20261006:",
            boot_noise=[],
            reset_on_open=False,
            banner_on_nudge=False,
            **kw,
        )
        self._inject_boot_msg_on_i = False

    def _on_reset(self) -> None:
        super()._on_reset()
        self._inject_boot_msg_on_i = True

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()
        if cmd == "$I" and self._inject_boot_msg_on_i:
            self._inject_boot_msg_on_i = False
            # Boot [MSG:...] + ok arriving after probe's drain gap, before $I reply
            self._emit("[MSG:TELNET Started 8080]")
            self._emit("ok")
            self._emit(f"[VER:{self.version}]")
            self._emit(f"[PRODUCER:{self.producer}]")
            self._emit("[OPT:VPH,63,512]")
            self._emit("ok")
            return
        super()._process(line)


def test_probe_after_reset_ignores_boot_msg_and_ok_before_dollar_i():
    def factory(**_kw):
        return _BootMsgBurstFake()

    res = probe("FAKE", baud=115200, timeout=1.0, settle=0.05, serial_factory=factory)
    assert res.ok is True
    assert res.healthy is True
    assert res.banner_source == "soft_reset"
    assert res.version == "1.1h.20261006:"
    assert res.producer == "THMG LS WIFI V1.1"
    assert res.options == "VPH,63,512"
    assert res.info["VER"] == "1.1h.20261006:"
    assert res.info["PRODUCER"] == "THMG LS WIFI V1.1"
    assert res.info["OPT"] == "VPH,63,512"


# --------------------------------------------------------------------------- #
# LBK-25: seed_defaults migrates legacy on-disk profile without clobbering edits
# --------------------------------------------------------------------------- #


def test_seed_migrates_legacy_t1_pro_profile_preserving_user_edits(tmp_path):
    roots = resolve_roots(data_dir=tmp_path).ensure()
    legacy = json.loads(json.dumps(T1_PRO_DICT))
    legacy["transport"]["reset_on_open"] = True
    legacy["feed_max_mm_per_min"] = 800
    legacy["min_feed_mm_per_min"] = 200
    legacy["s_scale"] = {"max": 900, "power_pct": "S / 9"}
    legacy["grbl_settings"]["30"] = 900
    del legacy["grbl_settings"]["32"]
    path = roots.machines_dir / "hanboost-t1-pro.json"
    path.write_text(json.dumps(legacy, indent=2) + "\n", encoding="utf-8")

    store = ProfileStore(roots)
    store.seed_defaults()

    migrated = store.get_machine("hanboost-t1-pro")
    assert migrated.transport.reset_on_open is False
    assert migrated.feed_max_mm_per_min == 800
    assert migrated.min_feed_mm_per_min == 200
    assert migrated.s_scale.max == 900
    assert migrated.grbl_settings["30"] == 900
    assert migrated.grbl_settings["32"] == 1
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["grbl_settings"]["32"] == 1

    # Idempotent on second call
    store.seed_defaults()
    assert store.get_machine("hanboost-t1-pro").transport.reset_on_open is False



