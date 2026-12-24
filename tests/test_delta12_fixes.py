"""Regression tests for delta-12 follow-ups (LBK-51: D9-7..D9-10, LBK-53: D11-1..D11-6)."""

from __future__ import annotations

import json
import threading
import time

import pytest
from test_delta2_fixes import SQUARE_13, Harness

from laserbeakd.daemon import (
    DEFAULT_IDLE_WAIT_TIMEOUT_S,
    ERR_BUSY,
    ERR_DEVICE,
    ERR_STATE,
    MAX_IDLE_WAIT_TIMEOUT_S,
    RpcError,
    frame_idle_wait_bound_s,
    verify_audit_chain,
)
from laserbeakd.fake_serial import FakeGrblSerial
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import SEED_VERSION, T1_PRO_DICT, ProfileStore
from laserbeakd.transport import probe

# --------------------------------------------------------------------------- #
# LBK-51 / D9-7: seed migration marker + unknown top-level key preservation
# --------------------------------------------------------------------------- #


def test_seed_deleted_key_stays_deleted_after_subsequent_seed(tmp_path):
    """D9-7(a): once migrated/seeded, a deliberately deleted key is not resurrected."""
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()

    path = roots.machines_dir / "hanboost-t1-pro.json"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["seed_version"] == SEED_VERSION
    assert "30" in on_disk["grbl_settings"]

    del on_disk["grbl_settings"]["30"]
    path.write_text(json.dumps(on_disk, indent=2) + "\n", encoding="utf-8")

    # Subsequent seed_defaults() must NOT resurrect grbl_settings["30"]
    store.seed_defaults()
    after = json.loads(path.read_text(encoding="utf-8"))
    assert "30" not in after["grbl_settings"]
    assert "30" not in store.get_machine("hanboost-t1-pro").grbl_settings


def test_seed_preserves_unknown_top_level_keys_through_round_trip(tmp_path):
    """D9-7(b): unknown top-level keys survive MachineProfile + save_machine round-trip."""
    roots = resolve_roots(data_dir=tmp_path).ensure()
    legacy = json.loads(json.dumps(T1_PRO_DICT))
    legacy["my_extension"] = {"nested": [1, 2, 3], "flag": True}
    path = roots.machines_dir / "hanboost-t1-pro.json"
    path.write_text(json.dumps(legacy, indent=2) + "\n", encoding="utf-8")

    store = ProfileStore(roots)
    store.seed_defaults()

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["my_extension"] == {"nested": [1, 2, 3], "flag": True}

    # Also survives an explicit get_machine -> save_machine round-trip
    prof = store.get_machine("hanboost-t1-pro")
    prof.feed_max_mm_per_min = 950
    store.save_machine(prof)
    on_disk2 = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk2["my_extension"] == {"nested": [1, 2, 3], "flag": True}
    assert on_disk2["feed_max_mm_per_min"] == 950


# --------------------------------------------------------------------------- #
# LBK-51 / D9-8: soft_reset() clears _last_wco and _wco_queried
# --------------------------------------------------------------------------- #


class _WcoBeforeResetThenMposOnlyFake(FakeGrblSerial):
    """Reports WCO before reset, then MPos-only after reset with a different G54."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.reset_seen = False
        self.g54 = "1.000,2.000,0.000"

    def _on_reset(self) -> None:
        super()._on_reset()
        self.reset_seen = True

    def _status_line(self) -> str:
        if not self.reset_seen:
            return "<Idle|MPos:15.000,25.000,0.000|FS:0,0|WCO:5.000,10.000,0.000>"
        return "<Idle|MPos:20.000,30.000,0.000|FS:0,0>"

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()
        if cmd == "$G":
            self._emit("[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]")
            self._emit("ok")
            return
        if cmd == "$#":
            self._emit(f"[G54:{self.g54}]")
            self._emit("ok")
            return
        super()._process(line)


def test_soft_reset_clears_last_wco_and_re_resolves(tmp_path):
    """D9-8: after soft_reset(), an MPos-only status must not reuse pre-reset WCO."""
    h = Harness(
        tmp_path,
        fake_cls=_WcoBeforeResetThenMposOnlyFake,
        fake_kwargs={"reset_on_open": False},
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})

    gs1 = h.daemon.handle(s, "get_status", {})
    assert gs1["wpos"] == [10.0, 15.0, 0.0]

    assert h.daemon._streamer is not None
    h.daemon._streamer.soft_reset()
    assert h.daemon._streamer._last_wco is None
    assert h.daemon._streamer._wco_queried is False

    gs2 = h.daemon.handle(s, "get_status", {})
    # Re-resolved from $# ([1, 2, 0]), NOT stale [5, 10, 0] (which would give [15, 20, 0])
    assert gs2["wpos"] == [19.0, 28.0, 0.0]


# --------------------------------------------------------------------------- #
# LBK-51 / D9-9: idle-wait bound derived from frame travel
# --------------------------------------------------------------------------- #


def test_frame_idle_wait_bound_floor_derived_and_cap():
    """D9-9: small frame hits 10 s floor, large frame scales > 10 s, huge frame caps at 120 s."""
    prof = MachineProfile.from_dict(T1_PRO_DICT)
    # Small 1x1 mm frame at 1000 mm/min -> ~0.24 s -> floored at 10.0 s
    small = frame_idle_wait_bound_s(
        prof, {"bbox": {"x_min": 0.0, "y_min": 0.0, "x_max": 1.0, "y_max": 1.0}}
    )
    assert small == DEFAULT_IDLE_WAIT_TIMEOUT_S

    # Large 200x200 mm frame at $110/$111 = 600 mm/min (10 mm/s) -> 800 mm / 10 = 80 s > 10 s
    large_dict = json.loads(json.dumps(T1_PRO_DICT))
    large_dict["work_area"]["x"] = 250.0
    large_dict["work_area"]["y"] = 250.0
    large_dict["grbl_settings"]["110"] = 600
    large_dict["grbl_settings"]["111"] = 600
    large_prof = MachineProfile.from_dict(large_dict)
    large = frame_idle_wait_bound_s(
        large_prof,
        {"bbox": {"x_min": 10.0, "y_min": 10.0, "x_max": 210.0, "y_max": 210.0}},
    )
    assert large > DEFAULT_IDLE_WAIT_TIMEOUT_S
    assert large < MAX_IDLE_WAIT_TIMEOUT_S

    # Huge frame -> capped at MAX_IDLE_WAIT_TIMEOUT_S (120 s)
    huge = frame_idle_wait_bound_s(
        large_prof,
        {"bbox": {"x_min": 0.0, "y_min": 0.0, "x_max": 1000.0, "y_max": 1000.0}},
    )
    assert huge == MAX_IDLE_WAIT_TIMEOUT_S


def test_send_uses_derived_idle_wait_bound_when_not_explicit(tmp_path, monkeypatch):
    """D9-9: Daemon(roots) with default idle_wait_timeout_s passes derived > 10s bound."""
    h = Harness(tmp_path)
    # Simulate production Daemon where idle_wait_timeout_s was not explicitly overridden
    h.daemon._idle_wait_explicit = False
    prof = h.daemon._active_profile()
    prof.grbl_settings["110"] = 300
    prof.grbl_settings["111"] = 300
    h.daemon.store.save_machine(prof)

    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    # Write a bbox whose frame travel at 300 mm/min (5 mm/s) exceeds 10 s: 4*50 = 200 mm -> 40 s
    res = job.read_result() or {}
    res["bbox"] = {"x_min": 0.0, "y_min": 0.0, "x_max": 50.0, "y_max": 50.0}
    job.write_result(res)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    seen_timeouts: list[float] = []
    orig_wait = h.daemon._wait_for_machine_idle

    def spy_wait(timeout_s, **kw):
        seen_timeouts.append(timeout_s)
        return orig_wait(timeout_s, **kw)

    monkeypatch.setattr(h.daemon, "_wait_for_machine_idle", spy_wait)
    out = h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert out["started"] is True
    assert h.daemon.wait_for_job(timeout=5.0)
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0] >= 39.0


# --------------------------------------------------------------------------- #
# LBK-51 / D9-10: probe $I with PRODUCER-only (no VER / OPT)
# --------------------------------------------------------------------------- #


class _ProducerOnlyDollarIFake(FakeGrblSerial):
    def __init__(self, *, with_boot_msg: bool = False, **kw):
        super().__init__(
            banner="Grbl 1.1h ['$' for help]",
            producer="THMG LS WIFI V1.1",
            boot_noise=[],
            reset_on_open=False,
            banner_on_nudge=False,
            **kw,
        )
        self._with_boot_msg = with_boot_msg

    def _process(self, line: str) -> None:
        if line.strip().upper() == "$I":
            if self._with_boot_msg:
                self._emit("[MSG:TELNET Started 8080]")
                self._emit("ok")
            self._emit(f"[PRODUCER:{self.producer}]")
            self._emit("ok")
            return
        super()._process(line)


def test_probe_dollar_i_producer_only_completes():
    res = probe(
        "FAKE",
        baud=115200,
        timeout=0.5,
        settle=0.02,
        serial_factory=lambda **_kw: _ProducerOnlyDollarIFake(with_boot_msg=False),
    )
    assert res.ok is True
    assert res.healthy is True
    assert res.producer == "THMG LS WIFI V1.1"
    assert res.info["PRODUCER"] == "THMG LS WIFI V1.1"


def test_probe_dollar_i_boot_msg_burst_before_producer_only_still_ignored():
    res = probe(
        "FAKE",
        baud=115200,
        timeout=0.5,
        settle=0.02,
        serial_factory=lambda **_kw: _ProducerOnlyDollarIFake(with_boot_msg=True),
    )
    assert res.ok is True
    assert res.healthy is True
    assert res.producer == "THMG LS WIFI V1.1"
    assert res.info["PRODUCER"] == "THMG LS WIFI V1.1"


# --------------------------------------------------------------------------- #
# LBK-53 / D11-1 & D11-6: late $# reply resync + shorter offset-query timeout
# --------------------------------------------------------------------------- #


class _LateDollarHashFake(FakeGrblSerial):
    """Simulates a board that answers $# late (after timeout), leaving stale ok if not drained."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.mpos = [10.0, 20.0, 0.0]
        self._dollar_hash_seen = False

    def _status_line(self) -> str:
        x, y, z = self.mpos
        return f"<{self.state}|MPos:{x:.3f},{y:.3f},{z:.3f}|FS:0,0>"

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()
        if cmd == "$G":
            self._emit("[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]")
            self._emit("ok")
            return
        if cmd == "$#":
            self._dollar_hash_seen = True
            return  # withhold reply until test injects it late
        super()._process(line)

    def emit_late_dollar_hash(self) -> None:
        self._emit("[G54:7.000,8.000,0.000]")
        self._emit("ok")


class _SilentDollarHashFake(_LateDollarHashFake):
    """Never answers $# at all."""

    pass


def test_late_dollar_hash_reply_after_timeout_does_not_shift_next_job_acks(tmp_path):
    """D11-1: late $# [G54:...]+ok arriving after timeout is drained and never shifts acks."""
    h = Harness(tmp_path, fake_cls=_LateDollarHashFake, stream_timeout=0.08)
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})

    gs = h.daemon.handle(s, "get_status", {})
    assert gs["wpos"] == [10.0, 20.0, 0.0]
    assert gs["wpos_source"] == "fallback"
    assert h.fakes[0]._dollar_hash_seen is True

    # Board now emits the late $# reply into the RX buffer
    h.fakes[0].emit_late_dollar_hash()

    # Subsequent send_line('G21') must NOT consume the stale [G54:...] / ok
    assert h.daemon._streamer is not None
    res = h.daemon._streamer.send_line("G21")
    assert res["ok"] is True
    assert not any("[G54:" in m for m in res["messages"])

    # Full job also streams cleanly with no shifted acks
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})
    out = h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert out["started"] is True
    assert h.daemon.wait_for_job(timeout=5.0)
    assert h.daemon._job is not None
    assert h.daemon._job.state == "done"


def test_never_answered_dollar_hash_refuses_send_fail_closed(tmp_path):
    """D11-1: if $# times out and no late ack ever arrives, send refuses fail-closed."""
    h = Harness(
        tmp_path,
        fake_cls=_SilentDollarHashFake,
        stream_timeout=0.08,
        idle_wait_timeout_s=0.5,
        idle_poll_interval_s=0.01,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})

    gs = h.daemon.handle(s, "get_status", {})
    assert gs["wpos_source"] == "fallback"

    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    with pytest.raises(RpcError) as exc:
        h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert exc.value.code == ERR_STATE
    assert "desynchronised" in exc.value.message.lower()
    assert h.daemon.state == "armed"
    assert h.daemon._job is not None
    assert h.daemon._job.lines_done == 0


def test_offset_query_uses_shorter_dedicated_timeout(tmp_path):
    """D11-6: $# timeout uses offset_query_timeout_s (~1 s) instead of full 5 s stream_timeout."""
    h = Harness(tmp_path, fake_cls=_SilentDollarHashFake, stream_timeout=5.0)
    assert h.daemon._streamer is None
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    assert h.daemon._streamer is not None
    h.daemon._streamer.offset_query_timeout_s = 0.12

    t0 = time.monotonic()
    gs = h.daemon.handle(s, "get_status", {})
    elapsed = time.monotonic() - t0
    assert gs["wpos_source"] == "fallback"
    assert elapsed < 1.5


# --------------------------------------------------------------------------- #
# LBK-53 / D11-2: set_profile refused during send's Idle wait
# --------------------------------------------------------------------------- #


class _HoldRunFake(FakeGrblSerial):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.state = "Run"

    def _process(self, line: str) -> None:
        super()._process(line)
        if line.strip().upper() == "$H":
            self.state = "Run"


def test_set_profile_refused_during_send_idle_wait_and_preserves_token(tmp_path):
    """D11-2: set_profile is refused with ERR_BUSY during Idle wait and does not burn token."""
    h = Harness(
        tmp_path,
        fake_cls=_HoldRunFake,
        idle_wait_timeout_s=0.6,
        idle_poll_interval_s=0.02,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    send_tok = h.mint("send", {"job_id": job.job_id})
    prof_tok = h.mint("set_profile", {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}})

    send_exc: list[BaseException] = []

    def do_send():
        try:
            h.daemon.handle(s, "send", {"job_id": job.job_id, "token": send_tok})
        except BaseException as e:
            send_exc.append(e)

    t = threading.Thread(target=do_send)
    t.start()
    time.sleep(0.1)

    with pytest.raises(RpcError) as exc:
        h.daemon.handle(
            s,
            "set_profile",
            {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}, "token": prof_tok},
        )
    assert exc.value.code == ERR_BUSY
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert len(send_exc) == 1

    # No $30=900 was written during the Idle wait
    written = b"".join(h.fakes[0].written).decode("ascii", errors="replace")
    assert "$30=900" not in written

    # Token was preserved and works once the Idle wait is over
    res = h.daemon.handle(
        s,
        "set_profile",
        {"machine_id": "hanboost-t1-pro", "delta": {"30": 900}, "token": prof_tok},
    )
    assert res["applied"] == {"30": 900}


# --------------------------------------------------------------------------- #
# LBK-53 / D11-3: wpos_source exposed in get_status
# --------------------------------------------------------------------------- #


def test_get_status_exposes_wpos_source_status(tmp_path):
    """D11-3: status report with WPos/WCO exposes wpos_source == 'status'."""
    h = Harness(tmp_path)
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    gs = h.daemon.handle(s, "get_status", {})
    assert gs["wpos_source"] == "status"
    assert gs["machine_status"]["wpos_source"] == "status"


# --------------------------------------------------------------------------- #
# LBK-53 / D11-4: link drop during Idle wait writes send + serial_lost audits
# --------------------------------------------------------------------------- #


class _OsErrorOnWaitPollFake(FakeGrblSerial):
    def __init__(self, **kw):
        super().__init__(**kw)
        self._drop_on_poll = False

    def write(self, data: bytes) -> int:
        if b"?" in data and self._drop_on_poll:
            raise OSError("simulated USB disconnect during idle wait")
        return super().write(data)


def test_send_serial_lost_during_idle_wait_audits_both_and_chain_verifies(tmp_path):
    """D11-4: OSError in Idle wait writes one serial_lost + one send(denied:serial_lost)."""
    h = Harness(
        tmp_path,
        fake_cls=_OsErrorOnWaitPollFake,
        idle_wait_timeout_s=1.0,
        idle_poll_interval_s=0.01,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    h.fakes[0]._drop_on_poll = True
    with pytest.raises(RpcError) as exc:
        h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert exc.value.code == ERR_DEVICE

    audit_path = h.roots.logs_dir / "audit.jsonl"
    audits = [
        json.loads(ln)
        for ln in audit_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert sum(1 for a in audits if a.get("action") == "serial_lost") == 1
    assert (
        sum(
            1
            for a in audits
            if a.get("action") == "send" and a.get("result") == "denied:serial_lost"
        )
        == 1
    )
    ok, _msg = verify_audit_chain(audit_path)
    assert ok is True


# --------------------------------------------------------------------------- #
# D12-1: _drain_stale_rx must not block on empty RX buffer
# --------------------------------------------------------------------------- #


class _BlockingEmptyReadFake(FakeGrblSerial):
    """Simulates pyserial.Serial(timeout=0.1): readline() sleeps timeout when RX is empty."""

    def readline(self) -> bytes:
        with self._lock:
            if self._pending_ok_at is not None and time.monotonic() >= self._pending_ok_at:
                self._pending_ok_at = None
                self._drain_blocks()
                self._out.append("ok")
            has_data = bool(self._out)
        if not has_data:
            time.sleep(self.timeout)
            return b""
        return super().readline()


class _BlockingLateDollarHashFake(_BlockingEmptyReadFake, _LateDollarHashFake):
    """Blocking pyserial-like fake that also withholds $# until emit_late_dollar_hash()."""

    pass


def test_blocking_empty_read_does_not_add_per_line_timeout_latency(tmp_path):
    """D12-1: streaming 13 lines on a blocking-empty-read port must not sleep 0.1s/line."""
    h = Harness(
        tmp_path,
        fake_cls=_BlockingEmptyReadFake,
        fake_kwargs={"reset_on_open": False, "banner_on_nudge": False},
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    h.daemon.handle(s, "home", {})
    job = h.make_job(SQUARE_13)
    h.daemon.handle(s, "arm_job", {"job_id": job.job_id})
    tok = h.mint("send", {"job_id": job.job_id})

    t0 = time.monotonic()
    out = h.daemon.handle(s, "send", {"job_id": job.job_id, "token": tok})
    assert out["started"] is True
    assert h.daemon.wait_for_job(timeout=5.0)
    elapsed = time.monotonic() - t0

    assert h.daemon._job is not None
    assert h.daemon._job.state == "done"
    assert elapsed < 0.5, f"13-line job took {elapsed:.3f}s (expected < 0.5s)"


def test_blocking_fake_still_drains_late_ack_before_next_write(tmp_path):
    """D12-1: late $# ack in RX buffer is still drained on a blocking port without extra stall."""
    h = Harness(
        tmp_path,
        fake_cls=_BlockingLateDollarHashFake,
        fake_kwargs={"reset_on_open": False, "banner_on_nudge": False},
        stream_timeout=0.08,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})

    gs = h.daemon.handle(s, "get_status", {})
    assert gs["wpos_source"] == "fallback"
    assert h.fakes[0]._dollar_hash_seen is True

    h.fakes[0].emit_late_dollar_hash()
    assert h.daemon._streamer is not None

    t0 = time.monotonic()
    res = h.daemon._streamer.send_line("G21")
    elapsed = time.monotonic() - t0

    assert res["ok"] is True
    assert not any("[G54:" in m for m in res["messages"])
    assert elapsed < 0.08, f"send_line after late ack took {elapsed:.3f}s"


# --------------------------------------------------------------------------- #
# D12-2: _resync_after_timeout consumes late reply inside 0.25s resync window
# --------------------------------------------------------------------------- #


class _DelayedInWindowDollarHashFake(_LateDollarHashFake):
    """Emits the late $# reply after offset_query_timeout_s but inside the 0.25s resync window."""

    def __init__(self, *, reply_after_s: float = 0.08, **kw):
        super().__init__(**kw)
        self._reply_after_s = reply_after_s
        self._timer: threading.Timer | None = None

    def _process(self, line: str) -> None:
        if line.strip().upper() == "$#":
            self._dollar_hash_seen = True
            self._timer = threading.Timer(self._reply_after_s, self.emit_late_dollar_hash)
            self._timer.daemon = True
            self._timer.start()
            return
        super()._process(line)

    def close(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        super().close()


def test_resync_after_timeout_consumes_late_reply_inside_window(tmp_path):
    """D12-2: late $# reply arriving inside 0.25s resync window is drained by resync itself."""
    h = Harness(
        tmp_path,
        fake_cls=_DelayedInWindowDollarHashFake,
        fake_kwargs={"reply_after_s": 0.08, "reset_on_open": False, "banner_on_nudge": False},
        stream_timeout=0.5,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    assert h.daemon._streamer is not None
    h.daemon._streamer.offset_query_timeout_s = 0.04

    gs = h.daemon.handle(s, "get_status", {})
    assert gs["wpos_source"] == "fallback"
    assert h.fakes[0]._dollar_hash_seen is True

    # Without any subsequent write/pre-write drain, resync itself must have consumed the reply
    # and cleared stream_desynced.
    assert h.daemon._streamer.stream_desynced is False
    assert h.fakes[0].in_waiting == 0


# --------------------------------------------------------------------------- #
# D12-4: soft_reset does not re-pay $# timeout when last WCO source was fallback
# --------------------------------------------------------------------------- #


def test_soft_reset_does_not_re_query_dollar_hash_after_fallback(tmp_path):
    """D12-4: after fallback on silent-$# board, soft_reset must not re-query $# on next status."""
    h = Harness(
        tmp_path,
        fake_cls=_SilentDollarHashFake,
        fake_kwargs={"reset_on_open": False, "banner_on_nudge": False},
        stream_timeout=0.08,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})

    gs1 = h.daemon.handle(s, "get_status", {})
    assert gs1["wpos_source"] == "fallback"
    assert sum(1 for w in h.fakes[0].written if b"$#" in w) == 1

    assert h.daemon._streamer is not None
    h.daemon._streamer.soft_reset()

    t0 = time.monotonic()
    gs2 = h.daemon.handle(s, "get_status", {})
    elapsed = time.monotonic() - t0

    assert gs2["wpos_source"] == "fallback"
    assert gs2["wpos"] == [10.0, 20.0, 0.0]
    assert sum(1 for w in h.fakes[0].written if b"$#" in w) == 1
    assert h.daemon._streamer.stream_desynced is False
    assert elapsed < 0.08


# --------------------------------------------------------------------------- #
# D12-5: frame_idle_wait_bound_s guards null / malformed bbox values
# --------------------------------------------------------------------------- #


def test_frame_idle_wait_bound_handles_null_and_malformed_bbox_values():
    """D12-5: null or non-numeric bbox coordinates fall back cleanly instead of raising TypeError."""
    prof = MachineProfile.from_dict(T1_PRO_DICT)
    expected_default = frame_idle_wait_bound_s(prof, None)

    null_all = frame_idle_wait_bound_s(
        prof, {"bbox": {"x_min": None, "y_min": None, "x_max": None, "y_max": None}}
    )
    assert null_all == expected_default

    partial = frame_idle_wait_bound_s(
        prof, {"bbox": {"x_min": None, "y_min": 0.0, "x_max": "bad", "y_max": 10.0}}
    )
    assert partial >= DEFAULT_IDLE_WAIT_TIMEOUT_S
    assert partial <= MAX_IDLE_WAIT_TIMEOUT_S

    non_dict = frame_idle_wait_bound_s(prof, {"bbox": ["bad"]})
    assert non_dict == expected_default

    # D13-5: pin bool and non-finite (inf / -inf / nan) branches
    bool_vals = frame_idle_wait_bound_s(
        prof, {"bbox": {"x_min": True, "y_min": False, "x_max": True, "y_max": False}}
    )
    assert bool_vals == expected_default

    inf_vals = frame_idle_wait_bound_s(
        prof,
        {
            "bbox": {
                "x_min": float("inf"),
                "y_min": float("-inf"),
                "x_max": float("nan"),
                "y_max": float("inf"),
            }
        },
    )
    assert inf_vals == expected_default
