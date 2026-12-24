"""Regression tests for delta-9 follow-ups (LBK-22, LBK-50, LBK-24, LBK-25)."""

from __future__ import annotations

import pytest
from test_delta2_fixes import SQUARE_13, Harness

from laserbeakd.daemon import ERR_STATE, RpcError
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.transport import parse_status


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

    # Recoverable once machine becomes Idle (slot lock was not leaked)
    h.fakes[0].state = "Idle"
    tok2 = h.mint("send", {"job_id": job.job_id})
    res = h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok2})
    assert res["started"] is True
    assert h.daemon.wait_for_job(timeout=5.0)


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
