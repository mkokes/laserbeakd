"""Regression tests for LBK-54 (delta-12 & delta-13 minor/nit follow-ups)."""

from __future__ import annotations

import json
import time

import pytest
from test_delta2_fixes import SQUARE_13, Harness
from test_delta12_fixes import (
    _BlockingEmptyReadFake,
    _LateDollarHashFake,
    _SilentDollarHashFake,
)

from laserbeakd.daemon import ERR_BUSY, ERR_STATE, RpcError, verify_audit_chain
from laserbeakd.paths import resolve_roots
from laserbeakd.profiles import ValidationError
from laserbeakd.store import SEED_VERSION, ProfileStore

# --------------------------------------------------------------------------- #
# D12-3: actionable ValidationError when at-current-seed_version profile loses required field
# --------------------------------------------------------------------------- #


def test_missing_required_field_at_current_seed_version_gives_actionable_error(tmp_path):
    """D12-3: fail closed with actionable message naming the field and 'laserbeakd seed'."""
    roots = resolve_roots(data_dir=tmp_path).ensure()
    store = ProfileStore(roots)
    store.seed_defaults()

    path = roots.machines_dir / "hanboost-t1-pro.json"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["seed_version"] == SEED_VERSION
    del on_disk["feed_max_mm_per_min"]
    path.write_text(json.dumps(on_disk, indent=2) + "\n", encoding="utf-8")

    store.seed_defaults()  # must not resurrect on at-current-seed_version file
    with pytest.raises(ValidationError) as exc:
        store.get_machine("hanboost-t1-pro")
    msg = str(exc.value)
    assert "feed_max_mm_per_min" in msg
    assert "laserbeakd seed" in msg


# --------------------------------------------------------------------------- #
# D12-6: set_profile busy check under slot lock
# --------------------------------------------------------------------------- #


def test_set_profile_refuses_when_slot_lock_held_before_idle_wait_flag(tmp_path):
    """D12-6: set_profile refuses ERR_BUSY if send holds the slot lock (even pre-flag)."""
    h = Harness(tmp_path)
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})

    delta = {"30": 900}
    machine_id = h.daemon.store.get_active_machine_id()
    assert machine_id is not None
    tok = h.mint("set_profile", {"machine_id": machine_id, "delta": delta})

    lock = h.daemon._slot_lock(machine_id)
    assert lock.acquire(blocking=False)
    try:
        with pytest.raises(RpcError) as exc:
            h.daemon.handle(
                s,
                "set_profile",
                {"machine_id": machine_id, "delta": delta, "token": tok},
            )
        assert exc.value.code == ERR_BUSY
    finally:
        lock.release()

    # Token must not have been consumed by the refused call
    out = h.daemon.handle(
        s,
        "set_profile",
        {"machine_id": machine_id, "delta": delta, "token": tok},
    )
    assert out["zero"] is True

    audits = [
        json.loads(ln)
        for ln in h.daemon.audit_log.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(
        a.get("action") == "set_profile" and a.get("result") == "denied:busy" for a in audits
    )
    ok, _msg = verify_audit_chain(h.daemon.audit_log)
    assert ok is True


# --------------------------------------------------------------------------- #
# D12-7: home and frame gated on stream_desynced
# --------------------------------------------------------------------------- #


def test_home_and_frame_refuse_fail_closed_while_desynced(tmp_path):
    """D12-7: home and frame must refuse ERR_STATE + denied:desync when stream is desynced."""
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

    # Trigger $# timeout -> _stream_desynced = True
    gs = h.daemon.handle(s, "get_status", {})
    assert gs["wpos_source"] == "fallback"
    assert h.daemon._streamer is not None
    assert h.daemon._streamer.stream_desynced is True

    with pytest.raises(RpcError) as home_exc:
        h.daemon.handle(s, "home", {})
    assert home_exc.value.code == ERR_STATE
    assert "desynchronised" in home_exc.value.message.lower()

    job = h.make_job(SQUARE_13)
    with pytest.raises(RpcError) as frame_exc:
        h.daemon.handle(s, "frame", {"job_id": job.job_id})
    assert frame_exc.value.code == ERR_STATE
    assert "desynchronised" in frame_exc.value.message.lower()

    # D14-3: set_profile must also be gated on stream_desynced AND
    # the single-use token must not be consumed by the refusal (the check
    # happens inside the slot lock before the token is consumed).
    machine_id = h.daemon.store.get_active_machine_id()
    delta = {"30": 800}
    tok = h.mint("set_profile", {"machine_id": machine_id, "delta": delta})
    with pytest.raises(RpcError) as sp_exc:
        h.daemon.handle(
            s, "set_profile",
            {"machine_id": machine_id, "delta": delta, "token": tok},
        )
    assert sp_exc.value.code == ERR_STATE
    assert "desynchronised" in sp_exc.value.message.lower()
    # Token survives: clear desync flag, retry with the SAME token
    h.daemon._streamer._stream_desynced = False
    out = h.daemon.handle(
        s, "set_profile",
        {"machine_id": machine_id, "delta": delta, "token": tok},
    )
    assert out["zero"] is True
    # Re-trigger desync so the denied:desync audit entry is the last
    # set_profile event in the chain (before home/frame refusals).
    gs2 = h.daemon.handle(s, "get_status", {})
    assert gs2["wpos_source"] == "fallback"

    audits = [
        json.loads(ln)
        for ln in h.daemon.audit_log.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(a.get("action") == "home" and a.get("result") == "denied:desync" for a in audits)
    assert any(a.get("action") == "frame" and a.get("result") == "denied:desync" for a in audits)
    assert any(a.get("action") == "set_profile" and a.get("result") == "denied:desync" for a in audits)
    ok, _msg = verify_audit_chain(h.daemon.audit_log)
    assert ok is True


# --------------------------------------------------------------------------- #
# D13-1: _resync_after_timeout must skip blocking readline when in_waiting == 0
# --------------------------------------------------------------------------- #


class _BlockingSilentDollarHashFake(_BlockingEmptyReadFake, _SilentDollarHashFake):
    """Blocking pyserial-like fake that never answers $#."""

    def __init__(self, *, read_timeout_s: float = 0.18, **kw):
        super().__init__(**kw)
        self.timeout = read_timeout_s
        self.empty_reads = 0

    def readline(self) -> bytes:
        with self._lock:
            has_data = bool(self._out) or (
                self._pending_ok_at is not None and time.monotonic() >= self._pending_ok_at
            )
        if not has_data:
            self.empty_reads += 1
        return super().readline()


def test_resync_after_timeout_does_not_block_on_empty_rx(tmp_path):
    """D13-1: when $# is never answered on a blocking port, resync must not sleep per read."""
    h = Harness(
        tmp_path,
        fake_cls=_BlockingSilentDollarHashFake,
        fake_kwargs={"read_timeout_s": 0.18, "reset_on_open": False, "banner_on_nudge": False},
        stream_timeout=0.5,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    assert h.daemon._streamer is not None
    h.daemon._streamer.offset_query_timeout_s = 0.02

    reads_before = h.fakes[0].empty_reads
    t0 = time.monotonic()
    gs = h.daemon.handle(s, "get_status", {})
    elapsed = time.monotonic() - t0
    reads_during = h.fakes[0].empty_reads - reads_before

    assert gs["wpos_source"] == "fallback"
    assert h.daemon._streamer.stream_desynced is True
    # ~0.18s ($# timeout) + 0.25s (resync sleep) ~= 0.43 s on a fast box.
    # D14-4: loosened to 0.60 s (was 0.48 s) to avoid flaky CI timeouts (the
    # measured 0.439 s sat only 41 ms below the old bound).
    assert elapsed < 0.60, f"get_status took {elapsed:.3f}s (expected < 0.60s)"
    assert reads_during <= 1, f"expected <= 1 empty read during $# + resync, got {reads_during}"


# --------------------------------------------------------------------------- #
# D13-6: connection without in_waiting falls back to blocking drain
# --------------------------------------------------------------------------- #


class _NoInWaitingLateDollarHashFake(_LateDollarHashFake):
    """Connection without an `in_waiting` attribute (getattr returns None)."""

    @property
    def in_waiting(self):  # type: ignore[override]
        return None


def test_connection_without_in_waiting_still_drains_stale_ack(tmp_path):
    """D13-6: when in_waiting is absent (None), _drain_stale_rx falls back and drains stale ack."""
    h = Harness(
        tmp_path,
        fake_cls=_NoInWaitingLateDollarHashFake,
        fake_kwargs={"reset_on_open": False, "banner_on_nudge": False},
        stream_timeout=0.08,
    )
    s = h.session("machine")
    h.daemon.handle(s, "attach", {"port": "FAKE"})
    assert h.daemon._streamer is not None
    assert h.daemon._streamer._rx_bytes_waiting() is None

    gs = h.daemon.handle(s, "get_status", {})
    assert gs["wpos_source"] == "fallback"
    assert h.daemon._streamer.stream_desynced is True

    h.fakes[0].emit_late_dollar_hash()
    res = h.daemon._streamer.send_line("G21")
    assert res["ok"] is True
    assert not any("[G54:" in m for m in res["messages"])
    assert h.daemon._streamer.stream_desynced is False
