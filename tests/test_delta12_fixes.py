"""Regression tests for delta-12 follow-ups (LBK-51: D9-7..D9-10, LBK-53: D11-1..D11-6)."""

from __future__ import annotations

import json

from test_delta2_fixes import SQUARE_13, Harness

from laserbeakd.daemon import (
    DEFAULT_IDLE_WAIT_TIMEOUT_S,
    MAX_IDLE_WAIT_TIMEOUT_S,
    frame_idle_wait_bound_s,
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
