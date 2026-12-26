"""Daemon core: single-writer serial ownership, job state machine, slot+lock, JSON-RPC methods.

The daemon is the only process that opens the serial port. Clients (MCP/HTTP facades)
talk to it over the JSON-RPC surface in `rpc.py` (loopback TCP, newline-delimited
JSON-RPC 2.0). Session access levels, single-use grants and an audit hook live here so
the full safety gate (LBK-7) plugs in without changing the call surface.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from laserbeakd import __version__
from laserbeakd.discovery import discover_ports, match_ports
from laserbeakd.jobs import JobFolder, clear_tmp, list_jobs, open_job, rotate_logs
from laserbeakd.paths import Roots
from laserbeakd.profiles import MachineProfile
from laserbeakd.store import ProfileStore
from laserbeakd.transport import (
    MAX_QUEUED_MOTION_S,
    MAX_SYNC_EXTENSION_S,
    MIN_PROGRESS_RATE_MM_S,
    GrblDeviceError,
    GrblStreamer,
    GrblTimeout,
    GrblWaitAbort,
    HeadProgress,
    MotionModel,
    evaluate_status_motion,
    is_paused_state,
    probe,
    status_feed_mm_per_min,
    status_position,
)

LEVELS = {"read": 0, "design": 1, "machine": 2}

# Tool → minimum session access level (see PLAN.md "Access levels & audit").
TOOL_LEVELS: dict[str, str] = {
    "ping": "read",
    "get_status": "read",
    "get_job": "read",
    "list_jobs": "read",
    "list_machines": "read",
    "use_machine": "read",
    "get_profile": "read",
    "detect_device": "read",
    "probe": "read",
    "preview": "read",
    "grant_access": "read",  # admin-only inside the handler (_require_admin)
    "abort": "read",
    "shutdown": "read",  # LBK-30: admin-only inside the handler (_require_admin)
    "mint_grant": "design",
    "prepare_job": "design",
    "arm_job": "design",
    "set_profile": "design",
    "attach": "design",
    "home": "machine",
    "frame": "machine",
    "send": "machine",
}

STATES = ("idle", "preparing", "armed", "streaming", "error")


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class _IdleGateRefusal(RpcError):
    """Internal RpcError carrying the audit result for an Idle-gate refusal."""

    def __init__(self, code: int, message: str, audit_result: str):
        super().__init__(code, message)
        self.audit_result = audit_result


# JSON-RPC error codes used by the daemon
ERR_PARAMS = -32602
ERR_PERMISSION = -32001
ERR_NOT_FOUND = -32002
ERR_BUSY = -32003
ERR_STATE = -32004
ERR_DEVICE = -32005


@dataclass
class Session:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    level: str = "read"
    actor: str = "rpc"
    granted_at: float = 0.0
    admin: bool = False  # human-only admin channel (CLI); never set on agent-facing sockets

    def has_level(self, required: str) -> bool:
        return LEVELS.get(self.level, 0) >= LEVELS.get(required, 0)


# Tools that never move or fire — safe at any level; abort is always live.
ALWAYS_ALLOWED = {"abort", "ping"}
# Names that must never exist as tools ("fire is never a standalone tool").
FORBIDDEN_TOOL_NAMES = (
    "fire",
    "test_fire",
    "laser_on",
    "laseron",
    "jog_with_power",
    "beam_on",
    "pwm_test",
)


class TokenStore:
    """Single-use grants bound to an exact scope (e.g. `$n` delta, job_id), with expiry."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._tokens: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._clock = clock or time.time

    @staticmethod
    def _scope_key(kind: str, scope: Any) -> str:
        return json.dumps({"kind": kind, "scope": scope}, sort_keys=True, separators=(",", ":"))

    def mint(self, kind: str, scope: Any, ttl_s: float | None = None) -> str:
        token = uuid.uuid4().hex
        now = self._clock()
        with self._lock:
            self._tokens[token] = {
                "kind": kind,
                "scope": scope,
                "expires_at": (now + ttl_s) if ttl_s is not None else None,
            }
        return token

    def _validate_locked(self, token: str | None, kind: str, scope: Any) -> bool:
        if not token:
            return False
        now = self._clock()
        rec = self._tokens.get(token)
        if rec is None:
            return False
        expires_at = rec.get("expires_at")
        if expires_at is not None and now > expires_at:
            del self._tokens[token]
            return False
        if rec["kind"] != kind:
            return False
        return self._scope_key(kind, rec["scope"]) == self._scope_key(kind, scope)

    def check(self, token: str | None, kind: str, scope: Any) -> bool:
        """Validate a token without consuming it."""
        with self._lock:
            return self._validate_locked(token, kind, scope)

    def consume(self, token: str | None, kind: str, scope: Any) -> bool:
        with self._lock:
            if not self._validate_locked(token, kind, scope):
                return False
            assert token is not None
            del self._tokens[token]
            return True


GENESIS_HASH = "0" * 64


class AuditChain:
    """Append-only, hash-chained audit log (`audit.jsonl`)."""

    def __init__(self, path: Path, clock: Callable[[], float] | None = None):
        self.path = path
        self._lock = threading.Lock()
        self._clock = clock or time.time
        self._seq, self._prev_hash = self._load_tail()

    def _load_tail(self) -> tuple[int, str]:
        if not self.path.is_file():
            return 0, GENESIS_HASH
        last = None
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                last = line
        if last is None:
            return 0, GENESIS_HASH
        try:
            rec = json.loads(last)
            return int(rec.get("seq", 0)), str(rec.get("hash", GENESIS_HASH))
        except (ValueError, TypeError):
            return 0, GENESIS_HASH

    @staticmethod
    def _hash_record(prev_hash: str, body: dict) -> str:
        payload = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256((prev_hash + payload).encode("utf-8")).hexdigest()

    def append(self, record: dict) -> dict:
        with self._lock:
            seq = self._seq + 1
            prev = self._prev_hash
            body = {
                "seq": seq,
                "ts": self._clock(),
                "actor": record.get("actor"),
                "action": record.get("action"),
                "args": record.get("args"),
                "result": record.get("result"),
                "token": record.get("token"),
                "prev_hash": prev,
            }
            body["hash"] = self._hash_record(prev, body)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(body, sort_keys=True, default=str) + "\n")
            self._seq, self._prev_hash = seq, body["hash"]
            return body


def verify_audit_chain(path: Path) -> tuple[bool, str]:
    """Verify an audit.jsonl file: seq monotonic, prev_hash links, hash recomputes."""
    if not path.is_file():
        return False, "missing"
    prev = GENESIS_HASH
    expected_seq = 1
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            return False, f"line {n}: not JSON"
        body = {k: rec.get(k) for k in ("seq", "ts", "actor", "action", "args", "result", "token", "prev_hash")}
        if rec.get("prev_hash") != prev:
            return False, f"line {n}: prev_hash mismatch"
        if rec.get("seq") != expected_seq:
            return False, f"line {n}: seq mismatch"
        if rec.get("hash") != AuditChain._hash_record(prev, body):
            return False, f"line {n}: hash mismatch"
        prev = rec["hash"]
        expected_seq += 1
    return True, "ok"


_COORD_RE = re.compile(r"([XY])(-?\d+(?:\.\d+)?)")
_FEED_RE = re.compile(r"F(-?\d+(?:\.\d+)?)")
_SPEED_RE = re.compile(r"S(-?\d+(?:\.\d+)?)")
_PARK_LINES = {"G0 X0.000 Y0.000", "G0 X0 Y0"}

# LBK-29: bounds for the caller-supplied probe timing knobs. `probe` can send a Ctrl-X
# soft reset, so an unbounded timeout/settle from an agent would hold the serial lock and
# the controller's reset line for an arbitrary time.
PROBE_TIMEOUT_RANGE_S = (0.1, 5.0)
PROBE_SETTLE_RANGE_S = (0.0, 3.0)
# LBK-38(c): numeric baud bounds for rpc_probe. 0 is NOT "use the default" and absurd
# values must not reach the serial factory.
PROBE_BAUD_RANGE = (1, 4_000_000)

# LBK-36: floor (seconds) for the IN-WAIT beam-on/no-motion rule. The only live ok-latency
# measurement on the reference board with the beam on is 2.115 s on a force-synced
# `G1 F300` (only ~0.25 s of which can be motion), so a 2.0 s in-wait threshold left
# ~0.1-0.3 s of headroom on a healthy burn. The between-line rule stays at 2.0 s; the
# in-wait rule is at least this floor and at least `stream_timeout`.
IN_WAIT_NO_MOTION_FLOOR_S = 5.0


def _normalize_port(port: str) -> str:
    """Normalise a serial port name for the ownership compare (LBK-38a / D4-8).

    Strips Windows device-namespace prefixes (`\\\\.\\COM8`, `//./COM8`, `\\\\?\\COM8`,
    `//?/COM8`, `\\.\\COM8` → `COM8`) and trailing colons (`COM8:` → `COM8`), and
    dereferences POSIX aliases (`/dev/serial/by-id/...` → the real tty) with `realpath`.
    """
    s = str(port).strip()
    low = s.lower()
    for prefix in ("\\\\.\\", "//./", "\\\\?\\", "//?/", "\\.\\"):
        if low.startswith(prefix):
            s = s[len(prefix) :]
            break
    if s.startswith("/"):
        try:
            s = os.path.realpath(s)
        except OSError:
            pass
        return s.rstrip("/").lower()
    return s.rstrip(":").lower()


def _motion_evidence(st: dict[str, Any] | None) -> str:
    """Which basis the in-wait no-motion rule uses for ``st`` (position | feed | none)."""
    if not st:
        return "none"
    if status_position(st) is not None:
        return "position"
    if status_feed_mm_per_min(st) is not None:
        return "feed"
    return "none"


def _same_port(a: str, b: str) -> bool:
    """Case/whitespace-insensitive port compare that resolves aliases (LBK-38a).

    `com8` == `COM8` == `\\\\.\\COM8`; `/dev/serial/by-id/usb-X` == its real tty when the
    symlink resolves to it.
    """
    return _normalize_port(a) == _normalize_port(b)


_MOVE_RE = re.compile(r"^(G0|G1)(?=\s|$|[XYZFS])")
_LASER_ON_RE = re.compile(r"^M[34](?=\s|$|S)")
# exact, parameter-less lines that are safe to pass through untouched
_SAFE_STANDALONE = {"G21", "G90", "G17", "G94", "M5", "M9"}


def validate_stream_line(line: str, profile: MachineProfile, homed: bool) -> str | None:
    """Per-line safety re-check in the send path. Fails closed: only recognised lines pass.

    Validation is case-insensitive (GRBL accepts lowercase); the caller streams the
    original line unchanged.
    """
    s = line.strip().upper()
    if not s or s.startswith(";"):
        return None
    if s.startswith(("$", "?")):
        return f"raw controller command not permitted in a job: {s!r}"
    if _LASER_ON_RE.match(s):
        if profile.laser_mode != 1:
            return "laser-on line in a profile with $32 != 1"
        m = _SPEED_RE.search(s)
        if m:
            speed = float(m.group(1))
            if speed <= 0:
                # LBK-38(f): symmetric with F — S <= 0 is never a valid laser-on speed
                return f"S{m.group(1)} must be > 0 on a laser-on line"
            if speed > profile.s_scale.max:
                return f"S{m.group(1)} exceeds $30={profile.s_scale.max:g}"
        if not homed and profile.homing.require_homed:
            return "motion/laser line while not homed"
        return None
    if _MOVE_RE.match(s):
        if s in _PARK_LINES:
            return None
        if not homed and profile.homing.require_homed:
            return f"move line while not homed: {s!r}"
        wa = profile.work_area
        lo_x, hi_x = wa.margin_mm, wa.x - wa.margin_mm
        lo_y, hi_y = wa.margin_mm, wa.y - wa.margin_mm
        for axis, val in _COORD_RE.findall(s):
            v = float(val)
            lo, hi = (lo_x, hi_x) if axis == "X" else (lo_y, hi_y)
            if v < lo - 1e-6 or v > hi + 1e-6:
                return f"{axis}{val} outside envelope [{lo:g}, {hi:g}]"
        m = _SPEED_RE.search(s)
        if m:
            speed = float(m.group(1))
            if speed <= 0:
                # LBK-38(f): symmetric with F — S <= 0 is never a valid laser-on speed
                return f"S{m.group(1)} must be > 0 on a motion line"
            if speed > profile.s_scale.max:
                return f"S{m.group(1)} exceeds $30={profile.s_scale.max:g}"
        m = _FEED_RE.search(s)
        if m:
            feed = float(m.group(1))
            if feed <= 0:
                # LBK-31(d): GRBL rejects F0/negative F on a motion with error:N -> watchdog
                return f"F{m.group(1)} must be > 0 on a motion line"
            if feed > profile.feed_max_mm_per_min:
                return f"F{m.group(1)} exceeds feed_max={profile.feed_max_mm_per_min:g}"
        if re.search(r"[IJKR]", s):
            return f"unsupported motion parameter in {s!r}"
        return None
    if s in _SAFE_STANDALONE:
        return None
    # fail closed: arcs (G2/G3), relative mode (G91), offsets (G92), anything unknown
    return f"unrecognised or unsupported job line: {s!r}"


@dataclass
class JobProgress:
    job_id: str
    state: str = "armed"  # armed | streaming | done | error | aborted
    lines_done: int = 0
    lines_total: int = 0
    percent: float = 0.0
    errors: list[str] = field(default_factory=list)
    started_at: float | None = None
    finished_at: float | None = None
    end_state: str = ""

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "state": self.state,
            "lines_done": self.lines_done,
            "lines_total": self.lines_total,
            "percent": self.percent,
            "errors": list(self.errors),
            "end_state": self.end_state,
        }


def _default_factory(**kwargs) -> Any:
    import serial

    return serial.Serial(**kwargs)


def job_queued_motion_s(lines: Iterable[str], profile: MachineProfile) -> float:
    """Estimated execution time (s) of the job's motion at the job's own feeds.

    Runs a throw-away `MotionModel` over the job lines with no wall-clock drain, so the
    result is the queued-motion estimate the streamer would accumulate if every motion
    line stayed queued until the trailing planner-synced line. Capped by the model's own
    absolute ceiling.
    """
    return _job_motion_model(lines, profile).backlog_s


def job_motion_time_s(lines: Iterable[str], profile: MachineProfile) -> float:
    """Uncapped estimate (s) of the job's total commanded motion at its own feeds (LBK-40).

    Same accounting as `job_queued_motion_s` but without the 30 s model ceiling: a
    property of the G-code alone. Used to size the sync-wait extension cap so a long slow
    line (e.g. 54 mm at F30 = 108 s) is not truncated while its head is really advancing.
    A stopped or creeping head still trips the no-motion rule within the in-wait
    threshold (5 s), long before this matters.
    """
    return _job_motion_model(lines, profile).total_motion_s


def sync_extension_cap_s(job_motion_s: float, base_s: float = MAX_SYNC_EXTENSION_S) -> float:
    """Total sync-wait extension cap (s) for one job (LBK-40 / D4-2 / LBK-43).

    `max(base_s, 2 x the job's own commanded motion time)` — `base_s` is the CONFIGURED
    base cap (the default is `MAX_SYNC_EXTENSION_S` = 60 s, a tighter operator/test cap is
    never widened past 2x the job's motion), never a cap derived for an earlier job. The
    old flat 60 s truncated a genuinely progressing slow line (54 mm at F30 = 108 s
    against a 36 s base + 60 s cap); a job whose own motion needs longer raises the cap,
    and the next job is derived from the base again (no ratchet across jobs on one
    attachment). The cap scales with the G-code, never with the controller's behaviour,
    so the worst-case wait for a synced line stays bounded (stream_timeout + budget +
    margin + cap) while a head that really reports progress gets the time its own motion
    needs.
    """
    return max(float(base_s), 2.0 * max(0.0, float(job_motion_s)))


def _job_motion_model(lines: Iterable[str], profile: MachineProfile) -> MotionModel:
    """Throw-away `MotionModel` run over the job lines with no wall-clock drain."""
    model = MotionModel(
        rapid_feed_mm_per_min=profile.feed_max_mm_per_min,
        max_queued_s=MAX_QUEUED_MOTION_S,
    )
    now = time.monotonic()
    for line in lines:
        model.note(line, now)
    return model


def queued_motion_budget_s(profile: MachineProfile, lines: Iterable[str] | None = None) -> float:
    """Cap (seconds) for the motion-aware ok-wait: a full bed traversal at the profile's
    floor feed, raised to the job's own queued-motion time at its actual feeds, and
    clamped to the absolute ceiling `MAX_QUEUED_MOTION_S` (LBK-26 / LBK-28).

    The profile floor keeps the previous bound for jobs at/above `min_feed_mm_per_min`;
    the job's own estimate (LBK-28) means a job slower than the profile floor is waited
    for instead of being timed out by a profile-only budget, while the ceiling keeps
    dead-board detection bounded. A wait longer than the ceiling still needs positive
    motion evidence from the in-wait `?` poll (LBK-27).
    """
    bed = profile.work_area.x + profile.work_area.y
    budget = min(MAX_QUEUED_MOTION_S, bed * 60.0 / profile.min_feed_mm_per_min)
    if lines is not None:
        budget = max(budget, job_queued_motion_s(lines, profile))
    return min(MAX_QUEUED_MOTION_S, budget)


DEFAULT_IDLE_WAIT_TIMEOUT_S = 10.0
MAX_IDLE_WAIT_TIMEOUT_S = 120.0


def frame_idle_wait_bound_s(
    profile: MachineProfile,
    result: dict | None = None,
    *,
    floor_s: float = DEFAULT_IDLE_WAIT_TIMEOUT_S,
    cap_s: float = MAX_IDLE_WAIT_TIMEOUT_S,
) -> float:
    """D9-9: derive `send`'s Idle-wait bound from the job's frame G0 travel at rapid feed."""
    wa = profile.work_area
    raw_bbox = (result or {}).get("bbox")
    bbox = raw_bbox if isinstance(raw_bbox, dict) else {}

    def _coord(key: str, default: float) -> float:
        val = bbox.get(key)
        if val is None or isinstance(val, bool):
            return float(default)
        try:
            f = float(val)
        except (TypeError, ValueError):
            return float(default)
        return f if math.isfinite(f) else float(default)

    x0 = _coord("x_min", wa.margin_mm)
    y0 = _coord("y_min", wa.margin_mm)
    x1 = _coord("x_max", wa.x - wa.margin_mm)
    y1 = _coord("y_max", wa.y - wa.margin_mm)
    path_mm = 2.0 * math.hypot(x0, y0) + 2.0 * (abs(x1 - x0) + abs(y1 - y0))
    gs = profile.grbl_settings or {}
    # D12-8: fall back to feed_max_mm_per_min when $110/$111 are missing or unusable
    # (non-numeric or <= 0); very low rapid rates are clamped by cap_s (120 s).
    rates = [
        float(gs[k])
        for k in ("110", "111")
        if k in gs and isinstance(gs[k], (int, float)) and float(gs[k]) > 0
    ]
    rapid_mm_per_min = min(rates) if rates else float(profile.feed_max_mm_per_min)
    rapid_mm_per_min = max(1.0, rapid_mm_per_min)
    travel_s = path_mm * 60.0 / rapid_mm_per_min
    return min(float(cap_s), max(float(floor_s), travel_s))


class Daemon:
    def __init__(
        self,
        roots: Roots,
        *,
        serial_factory: Callable[..., Any] | None = None,
        settle: float | None = None,
        stream_timeout: float = 5.0,
        audit_hooks: list[Callable[[dict], None]] | None = None,
        clock: Callable[[], float] | None = None,
        session_idle_timeout: float = 1800.0,
        token_ttl: float = 300.0,
        watchdog_interval: float = 0.2,
        watchdog_no_motion_s: float = 2.0,
        min_progress_rate_mm_s: float = MIN_PROGRESS_RATE_MM_S,
        in_wait_no_motion_s: float | None = None,
        idle_wait_timeout_s: float | None = None,
        idle_poll_interval_s: float = 0.05,
    ):
        self.roots = roots.ensure()
        self.store = ProfileStore(roots)
        self.serial_factory = serial_factory or _default_factory
        self.settle = settle
        self.stream_timeout = stream_timeout
        self._clock = clock or time.time
        self.session_idle_timeout = session_idle_timeout
        self.token_ttl = token_ttl
        self.watchdog_interval = watchdog_interval
        self.watchdog_no_motion_s = watchdog_no_motion_s
        # LBK-36: the in-wait (beam-on, planner-synced ok pending) no-motion threshold is
        # deliberately well above the live ok latency: max(5 s, stream_timeout) unless a
        # caller overrides it explicitly (tests).
        self.in_wait_no_motion_s = (
            max(float(watchdog_no_motion_s), IN_WAIT_NO_MOTION_FLOOR_S, float(stream_timeout))
            if in_wait_no_motion_s is None
            else float(in_wait_no_motion_s)
        )
        # LBK-32: minimum head speed that counts as real progress (mm/s); a creep below
        # it is treated as beam-on/no-motion. LBK-40: fallback only — the rule is
        # relative to the awaited motion's commanded feed when that is known.
        self.min_progress_rate_mm_s = float(min_progress_rate_mm_s)
        self._idle_wait_explicit = idle_wait_timeout_s is not None
        self.idle_wait_timeout_s = (
            DEFAULT_IDLE_WAIT_TIMEOUT_S
            if idle_wait_timeout_s is None
            else float(idle_wait_timeout_s)
        )
        self.idle_poll_interval_s = float(idle_poll_interval_s)
        # LBK-40: last status sample's motion evidence (rate / required rate), attached to
        # the intervention audit record when the beam-on/no-motion rule trips.
        self._last_motion_sample: dict[str, Any] | None = None
        self._state = "idle"
        self._state_lock = threading.RLock()
        self._job: JobProgress | None = None
        self._last_job: dict | None = None
        self._job_folder: JobFolder | None = None
        self._stream_thread: threading.Thread | None = None
        self._aborted = False
        self._abort_generation = 0
        self._attach_generation = 0
        self._idle_wait_active = False
        self._homed = False
        self._port: str | None = None
        self._streamer: GrblStreamer | None = None
        self._last_machine_status: dict | None = None
        # LBK-37: the serial link died underneath us (USB unplug, handle closed). The dead
        # streamer is kept for diagnostics but no longer counts as attached.
        self._serial_lost = False
        self._serial_lost_error: str | None = None
        self._slots: dict[str, threading.Lock] = {}
        self._slots_lock = threading.Lock()
        self.tokens = TokenStore(clock=self._clock)
        self.audit_hooks: list[Callable[[dict], None]] = list(audit_hooks or [])
        self.audit_log = self.roots.logs_dir / "audit.jsonl"
        self._audit_chain = AuditChain(self.audit_log, clock=self._clock)
        self._closed = False
        self._shutdown_event = threading.Event()
        self._stream_lock = threading.Lock()
        self._serial_lock = threading.RLock()
        self._job_controller: str | None = None
        self._watchdog_reason: str | None = None
        self._watchdog_offending: str | None = None
        self._current_line: str | None = None
        self._last_sent_line: str | None = None
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._sessions: dict[str, Session] = {}
        self._sessions_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # public state helpers
    # ------------------------------------------------------------------ #
    @property
    def state(self) -> str:
        return self._state

    @property
    def closed(self) -> bool:
        """True once `shutdown()` has run: the serve loop must stop and exit."""
        return self._closed

    @property
    def shutdown_event(self) -> threading.Event:
        return self._shutdown_event

    def _set_state(self, state: str) -> None:
        assert state in STATES, state
        with self._state_lock:
            self._state = state

    def _slot_lock(self, machine_id: str) -> threading.Lock:
        with self._slots_lock:
            if machine_id not in self._slots:
                self._slots[machine_id] = threading.Lock()
            return self._slots[machine_id]

    def is_job_running(self) -> bool:
        return self._state in ("preparing", "streaming") or (
            self._stream_thread is not None and self._stream_thread.is_alive()
        )

    # ------------------------------------------------------------------ #
    # audit
    # ------------------------------------------------------------------ #
    def audit(self, actor: str, action: str, args: Any, result: Any, token: str | None = None) -> None:
        rec = {
            "ts": self._clock(),
            "actor": actor,
            "action": action,
            "args": args,
            "result": result,
            "token": token,
        }
        for hook in self.audit_hooks:
            try:
                hook(rec)
            except Exception:
                pass
        try:
            self._audit_chain.append(rec)
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # serial ownership
    # ------------------------------------------------------------------ #
    def attach(self, port: str, baud: int | None = None) -> dict:
        self._require_attachable()
        profile = self._active_profile()
        baud = baud or profile.transport.baud
        settle = self.settle if self.settle is not None else profile.transport.settle_s
        # LBK-38(b): attach/detach are serialised with probe and the stream (the serial lock)
        # so a probe in flight cannot race an attach on the same port
        with self._serial_lock:
            self.detach()
            conn = self.serial_factory(port=port, baudrate=baud, timeout=0.1)
            # drain whatever the board emits on open (only boards that reset on open emit
            # boot noise; the T1 Pro does not — see probe() and transport.reset_on_open)
            deadline = time.monotonic() + settle
            while time.monotonic() < deadline:
                raw = conn.readline()
                if not raw:
                    time.sleep(0.01)
            self._streamer = GrblStreamer(
                conn,
                timeout=self.stream_timeout,
                planner_sync=profile.laser_mode == 1,
                rapid_feed_mm_per_min=profile.feed_max_mm_per_min,
                # cap the queued-motion estimate at a full bed traversal at the profile's
                # minimum feed (absolute ceiling applied inside: LBK-26)
                max_queued_motion_s=queued_motion_budget_s(profile),
                # in-wait `?` cadence for the beam-on/no-motion rule (LBK-27); kept well
                # inside the extension window (stream_timeout + sync_margin_s)
                sync_poll_s=max(0.05, min(self.watchdog_interval, 0.25)),
            )
            self._port = port
            self._attach_generation += 1
            self._homed = False
            self._last_machine_status = None
            self._serial_lost = False
            self._serial_lost_error = None
        return {"port": port, "baud": baud, "attached": True}

    def detach(self) -> None:
        # LBK-38(b): serialised with probe/attach/stream
        with self._serial_lock:
            if self._streamer is not None:
                try:
                    self._streamer.close()
                except Exception:
                    pass
            self._streamer = None
            self._port = None
            self._attach_generation += 1
            self._homed = False
            self._last_machine_status = None
            self._serial_lost = False
            self._serial_lost_error = None

    def _mark_serial_lost(self, error: str, line: str | None = None) -> None:
        """LBK-37: the serial link is gone — drop every piece of state that assumed it.

        The dead handle stays for diagnostics but no longer counts as attached: `homed` is
        cleared (the position reference went with the link), the cached controller status
        is dropped so `get_status` can never serve a stale `Run / FS 0,150`, a `serial_lost`
        audit record is written once per loss, and a best-effort fail-closed intervention
        (feed hold → M5 → soft reset) is attempted and recorded.
        """
        first = not self._serial_lost
        self._serial_lost = True
        self._serial_lost_error = str(error)
        self._homed = False
        self._last_machine_status = None
        if first:
            self.audit(
                "daemon",
                "serial_lost",
                {
                    "port": self._port,
                    "error": self._serial_lost_error,
                    "line": line if line is not None else self._current_line,
                    "fail_closed_attempted": self._streamer is not None,
                },
                "port_lost",
            )
        if self._streamer is not None:
            # best-effort on a dead handle: each step is attempted and its failure ignored
            self._trigger_watchdog("serial_lost")

    def _require_attachable(self) -> None:
        if self.is_job_running():
            raise RpcError(ERR_BUSY, "job running; cannot reattach while streaming")

    def _require_streamer(self) -> GrblStreamer:
        if self._streamer is None:
            raise RpcError(ERR_STATE, "no serial port attached")
        if self._serial_lost:
            raise RpcError(
                ERR_STATE,
                f"serial link lost ({self._serial_lost_error}); re-attach the port",
            )
        return self._streamer

    def _active_profile(self) -> MachineProfile:
        active = self.store.get_active_machine_id()
        if not active:
            raise RpcError(ERR_STATE, "no active machine selected")
        try:
            return self.store.get_machine(active)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e

    # ------------------------------------------------------------------ #
    # authorization
    # ------------------------------------------------------------------ #
    def register_session(self, session: Session) -> None:
        with self._sessions_lock:
            self._sessions[session.id] = session

    def _refresh_session(self, session: Session) -> None:
        """Expire elevated session levels after the idle timeout."""
        if session.level != "read" and self.session_idle_timeout > 0:
            if self._clock() - session.granted_at > self.session_idle_timeout:
                old = session.level
                session.level = "read"
                session.granted_at = 0.0
                self.audit(session.actor, "session_expired", {"from": old, "to": "read"}, "expired")

    def _authorize(self, session: Session, method: str, token: str | None = None) -> str:
        if method in ALWAYS_ALLOWED or session.admin:
            return "any"
        required = TOOL_LEVELS.get(method, "machine")
        if not session.has_level(required):
            self.audit(session.actor, method, {"level": session.level}, "denied:level")
            raise RpcError(
                ERR_PERMISSION, f"{method} requires access level '{required}', session has '{session.level}'"
            )
        return required

    # ------------------------------------------------------------------ #
    # RPC dispatch
    # ------------------------------------------------------------------ #
    def handle(self, session: Session, method: str, params: dict | None = None) -> Any:
        params = params or {}
        if not isinstance(params, dict):
            raise RpcError(ERR_PARAMS, "params must be an object")
        if self._closed and method not in ("abort", "shutdown"):
            # shutdown really closed the daemon: refuse everything except the always-live
            # abort and an idempotent (admin-only) shutdown (the serve loop is exiting)
            self.audit(session.actor, method, {"level": session.level}, "denied:closed")
            raise RpcError(ERR_STATE, f"daemon has shut down; {method} refused")
        if method == "ping":
            # LBK-31(c): liveness ping is gated on the closed check like every other method;
            # it is deliberately not audited (no state, answered on every connection).
            return {"pong": True, "version": __version__}
        handler = getattr(self, f"rpc_{method}", None)
        if handler is None:
            raise RpcError(-32601, f"method not found: {method}")
        self._refresh_session(session)
        # `abort` is always live at any level; everything else is level-checked.
        if method == "abort":
            return handler(session, params)
        self._authorize(session, method, params.get("token"))
        return handler(session, params)

    # ------------------------------------------------------------------ #
    # read-only RPCs
    # ------------------------------------------------------------------ #
    def rpc_get_status(self, session: Session, params: dict) -> dict:
        active = self.store.get_active_machine_id()
        job = self._job
        attached = self._streamer is not None and not self._serial_lost
        out = {
            "state": self._state,
            "machine_id": active,
            "port": self._port,
            "attached": attached,
            # LBK-37: a dead link is reported as such — never as `attached` with a stale
            # cached `Run / FS 0,150` sample
            "link": "lost" if self._serial_lost else ("attached" if attached else "detached"),
            "serial_lost": self._serial_lost,
            "serial_error": self._serial_lost_error,
            "homed": self._homed,
            "machine_status": self._last_machine_status if not self._serial_lost else None,
            "wpos": (self._last_machine_status or {}).get("wpos") if not self._serial_lost else None,
            "wpos_source": (
                (self._last_machine_status or {}).get("wpos_source")
                if not self._serial_lost
                else None
            ),
            "mpos": (self._last_machine_status or {}).get("mpos") if not self._serial_lost else None,
            "fs": (self._last_machine_status or {}).get("fs") if not self._serial_lost else None,
            "job_id": job.job_id if job else None,
            "lines_done": job.lines_done if job else 0,
            "lines_total": job.lines_total if job else 0,
            "percent": job.percent if job else 0.0,
            "job_state": job.state if job else None,
            "current_job": job.to_dict() if job else None,
            "last_job": self._last_job,
            # LBK-40 / D4-6: always present — True until a fresh poll is made in this call
            # (detached, streaming, or a poll skipped behind a busy serial lock)
            "machine_status_stale": True,
            # LBK-41 / D4-3: which basis the in-wait no-motion rule uses (position|feed|none)
            "motion_evidence": _motion_evidence(
                self._last_machine_status if not self._serial_lost else None
            ),
            "session_id": session.id,
            "session_level": session.level,
        }
        if attached and not self.is_job_running():
            # Never poll the serial port while a job is streaming: the stream owns the
            # reader and a concurrent `?` would swallow `ok` lines (return the cache instead).
            # LBK-38(b): never block on the serial lock either — a probe in flight can hold
            # it for seconds, so take it only when it is free and otherwise serve the cache.
            poll_error: str | None = None
            polled = False
            if self._serial_lock.acquire(blocking=False):
                try:
                    self._last_machine_status = self._streamer.request_status()
                    polled = True
                except OSError as e:
                    poll_error = str(e)
                except (GrblTimeout, GrblDeviceError):
                    pass
                finally:
                    self._serial_lock.release()
            if poll_error is not None:
                # LBK-37: the link is gone — mark it lost instead of keeping the cache
                self._mark_serial_lost(poll_error)
                out.update(
                    {
                        "attached": False,
                        "link": "lost",
                        "serial_lost": True,
                        "serial_error": self._serial_lost_error,
                        "homed": self._homed,
                        "machine_status": None,
                        "wpos": None,
                        "wpos_source": None,
                        "mpos": None,
                        "fs": None,
                        "machine_status_stale": True,
                        "motion_evidence": "none",
                    }
                )
            else:
                out["machine_status"] = self._last_machine_status
                out["wpos"] = (self._last_machine_status or {}).get("wpos")
                out["wpos_source"] = (self._last_machine_status or {}).get("wpos_source")
                out["mpos"] = (self._last_machine_status or {}).get("mpos")
                out["fs"] = (self._last_machine_status or {}).get("fs")
                out["machine_status_stale"] = not polled
                out["motion_evidence"] = _motion_evidence(self._last_machine_status)
        return out

    def rpc_get_job(self, session: Session, params: dict) -> dict:
        job_id = params.get("job_id")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        if self._job is not None and self._job.job_id == job_id:
            return self._job.to_dict()
        try:
            folder = open_job(self.roots, job_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        result = folder.read_result() or {}
        lines_total = result.get("lines_total", 0)
        lines_done = result.get("lines_ok", lines_total if result.get("end_state") else 0)
        return {
            "job_id": job_id,
            "state": "error" if result.get("errors") else "done",
            "lines_done": lines_done,
            "lines_total": lines_total,
            "percent": 100.0 if lines_total and lines_done >= lines_total else 0.0,
            "errors": result.get("errors", []),
            "end_state": result.get("end_state", ""),
        }

    def rpc_list_jobs(self, session: Session, params: dict) -> dict:
        return {"jobs": [j.job_id for j in list_jobs(self.roots)]}

    def rpc_list_machines(self, session: Session, params: dict) -> dict:
        profiles = self.store.list_machines()
        active = self.store.get_active_machine_id()
        ports = discover_ports()
        candidates = match_ports(profiles, ports)
        matched: dict[str, list[dict]] = {}
        for cand in candidates:
            for mid in cand.machine_ids:
                matched.setdefault(mid, []).append(
                    {"device": cand.port.device, "ambiguous": cand.ambiguous}
                )
        out = []
        for p in profiles:
            connected = p.id == active and self._streamer is not None and not self._serial_lost
            hits = matched.get(p.id, [])
            out.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "active": p.id == active,
                    "connected": connected,
                    "detected": bool(hits),
                    "candidate_ports": hits,
                    "ambiguous": any(h["ambiguous"] for h in hits),
                }
            )
        return {"machines": out, "active_machine_id": active}

    def rpc_use_machine(self, session: Session, params: dict) -> dict:
        machine_id = params.get("machine_id")
        if not machine_id:
            raise RpcError(ERR_PARAMS, "machine_id is required")
        if self.is_job_running():
            raise RpcError(ERR_BUSY, "refusing to switch machine while a job is running")
        try:
            self.store.set_active(machine_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        if self._port is not None:
            self.detach()
        self.audit(session.actor, "use_machine", {"machine_id": machine_id}, "ok")
        return {"machine_id": machine_id, "active_machine_id": machine_id}

    def rpc_get_profile(self, session: Session, params: dict) -> dict:
        if params.get("machine_id") is not None:
            machine_id = params["machine_id"]
        else:
            machine_id = self.store.get_active_machine_id()
        if not machine_id:
            raise RpcError(ERR_STATE, "no active machine selected")
        try:
            profile = self.store.get_machine(machine_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        return {
            "machine": profile.to_dict(),
            "materials": [m.to_dict() for m in self.store.list_materials()],
        }

    @staticmethod
    def _int_param(params: dict, key: str, default: int | None) -> int:
        """Read an integer RPC param or raise ValueError naming it (LBK-39)."""
        raw = params.get(key, default)
        if raw is None:
            if default is None:
                raise ValueError(f"{key} is required")
            return default
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(f"{key} must be an integer, got {type(raw).__name__}")
        return raw

    @staticmethod
    def _float_param(
        params: dict,
        key: str,
        default: float | None,
        *,
        positive: bool = False,
        non_negative: bool = False,
    ) -> float | None:
        """Read a numeric RPC param or raise ValueError naming it (LBK-39)."""
        raw = params.get(key, default)
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"{key} must be a number, got {type(raw).__name__}")
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError(f"{key} must be a finite number, got {raw!r}")
        if positive and val <= 0:
            raise ValueError(f"{key} must be > 0, got {raw!r}")
        if non_negative and val < 0:
            raise ValueError(f"{key} must be >= 0, got {raw!r}")
        return val

    def rpc_prepare_job(self, session: Session, params: dict) -> dict:
        from laserbeakd import artwork

        source = params.get("source")
        if not source:
            raise RpcError(ERR_PARAMS, "source path is required")
        if not isinstance(source, (str, Path)):
            raise RpcError(
                ERR_PARAMS, f"source must be a path string, got {type(source).__name__}"
            )
        # LBK-39: validate the request up front so a caller mistake is -32602 with a clear
        # message (it used to be a -32603 TypeError) and never creates an orphan job folder
        try:
            threshold = self._int_param(params, "threshold", artwork.DEFAULT_DARK_THRESHOLD)
            min_dot_mm = self._float_param(
                params, "min_dot_mm", artwork.DEFAULT_MIN_DOT_MM, positive=True
            )
            size_mm = self._float_param(params, "size_mm", None, positive=True)
            thickness_mm = self._float_param(params, "thickness_mm", None, non_negative=True)
        except ValueError as e:
            raise RpcError(ERR_PARAMS, str(e)) from e
        try:
            checked = artwork.validate_prepare_args(
                source=source,
                machine_id=params.get("machine_id"),
                material=params.get("material") or "wood",
                material_id=params.get("material_id"),
                thickness_mm=thickness_mm,
                size_mm=size_mm,
                mode=params.get("mode"),
                threshold=threshold,
                min_dot_mm=min_dot_mm,
                slug=params.get("slug"),
            )
        except artwork.ArtworkError as e:
            raise RpcError(ERR_PARAMS, str(e)) from e
        try:
            result = artwork.prepare_job(
                self.roots,
                source,
                store=self.store,
                machine_id=params.get("machine_id"),
                material=params.get("material") or "wood",
                material_id=params.get("material_id"),
                thickness_mm=checked["thickness_mm"],
                size_mm=checked["size_mm"],
                mode=params.get("mode"),
                threshold=threshold,
                min_dot_mm=checked["min_dot_mm"],
                slug=params.get("slug"),
            )
        except artwork.ArtworkError as e:
            raise RpcError(ERR_PARAMS, str(e)) from e
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        job_id = result["job_id"]
        try:
            prog = self.arm_job(job_id)
        except RpcError:
            raise
        self.audit(session.actor, "prepare_job", {"source": str(source)}, {"job_id": job_id})
        out = dict(result)
        out["armed"] = prog.to_dict()
        return out

    def rpc_preview(self, session: Session, params: dict) -> dict:
        from laserbeakd import artwork

        job_id = params.get("job_id")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        try:
            return artwork.preview_job(self.roots, job_id)
        except artwork.ArtworkError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e

    def rpc_attach(self, session: Session, params: dict) -> dict:
        port = params.get("port")
        if not port:
            raise RpcError(ERR_PARAMS, "port is required")
        try:
            out = self.attach(port, baud=params.get("baud"))
        except Exception as e:
            raise RpcError(ERR_DEVICE, f"attach failed: {e}") from e
        self.audit(session.actor, "attach", {"port": port}, "ok")
        return out

    def rpc_detect_device(self, session: Session, params: dict) -> dict:
        ports = discover_ports()
        cands = match_ports(self.store.list_machines(), ports)
        return {"ports": [c.to_dict() for c in cands]}

    def _audit_probe(self, session: Session, port: str, result: str, **args: Any) -> None:
        """Write a probe audit record tied to the requesting session (LBK-38d)."""
        self.audit(
            session.actor,
            "probe",
            {"port": port, "session_id": session.id, **args},
            result,
        )

    @staticmethod
    def _probe_baud(raw: Any) -> int:
        """Validate rpc_probe's `baud` numerically (LBK-38c).

        0 is NOT "use the default" (an explicit 0 is rejected), non-numeric values are a
        params error instead of an uncaught ValueError, and out-of-range values are
        refused instead of being handed to the serial factory.
        """
        lo, hi = PROBE_BAUD_RANGE
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            raise RpcError(ERR_PARAMS, f"baud must be an integer, got {raw!r}")
        try:
            val = float(raw)
        except (TypeError, ValueError) as e:
            raise RpcError(ERR_PARAMS, f"baud must be an integer, got {raw!r}") from e
        if not math.isfinite(val) or val != int(val):
            raise RpcError(ERR_PARAMS, f"baud must be an integer, got {raw!r}")
        baud = int(val)
        if not (lo <= baud <= hi):
            raise RpcError(ERR_PARAMS, f"baud must be between {lo} and {hi}, got {baud}")
        return baud

    def rpc_probe(self, session: Session, params: dict) -> dict:
        """Probe a serial port. NOT read-only: it may send one Ctrl-X soft reset (LBK-29).

        Gated like the state-mutating operation it is:
        - refused while a job is preparing/streaming (a reset would abort the burn),
        - refused against the port the daemon already owns (attach must have released it;
          aliases like `\\\\.\\FAKE0` and `/dev/serial/by-id/...` are resolved — LBK-38a),
        - serialised with `_serial_lock` against attach/detach/stream (attach and detach
          take the lock too, LBK-38b; `get_status` never blocks on it),
        - `baud` validated numerically against PROBE_BAUD_RANGE, `timeout`/`settle` clamped
          to PROBE_*_RANGE_S,
        - audited with the requesting `session_id` (result `soft_reset` when 0x18 was
          actually sent), and `_homed` is cleared whenever a reset was sent because the
          position reference is gone.
        """
        port = params.get("port")
        if not port:
            raise RpcError(ERR_PARAMS, "port is required")
        port = str(port)
        raw_baud = params.get("baud", 115200)
        if raw_baud is None:
            raw_baud = 115200
        try:
            baud = self._probe_baud(raw_baud)
        except RpcError:
            self._audit_probe(session, port, "denied:params", baud=raw_baud)
            raise
        try:
            timeout = float(params.get("timeout", 2.0))
            settle = float(params.get("settle", 1.5))
        except (TypeError, ValueError) as e:
            raise RpcError(ERR_PARAMS, f"timeout/settle must be numbers: {e}") from e
        if timeout != timeout or settle != settle:  # NaN
            raise RpcError(ERR_PARAMS, "timeout/settle must be finite numbers")
        timeout = min(max(timeout, PROBE_TIMEOUT_RANGE_S[0]), PROBE_TIMEOUT_RANGE_S[1])
        settle = min(max(settle, PROBE_SETTLE_RANGE_S[0]), PROBE_SETTLE_RANGE_S[1])
        if self.is_job_running():
            self._audit_probe(session, port, "denied:busy")
            raise RpcError(
                ERR_BUSY,
                "probe refused while a job is running: it can issue a Ctrl-X soft reset",
            )
        if self._port is not None and _same_port(port, self._port):
            self._audit_probe(session, port, "denied:attached")
            raise RpcError(
                ERR_BUSY,
                f"probe refused on {port!r}: the daemon owns that port; detach first",
            )
        with self._serial_lock:
            r = probe(
                port,
                baud=baud,
                timeout=timeout,
                settle=settle,
                serial_factory=self.serial_factory,
            )
            if r.reset_used:
                # a soft reset wiped the controller's position reference; never leave a
                # stale homed flag behind (conservative even when the port name differs)
                self._homed = False
        self._audit_probe(
            session,
            port,
            "soft_reset" if r.reset_used else ("ok" if r.ok else "error"),
            baud=baud,
            timeout_s=timeout,
            settle_s=settle,
            reset_used=r.reset_used,
            banner_source=r.banner_source,
        )
        out = r.to_dict()
        out["timeout_s"] = timeout
        out["settle_s"] = settle
        return out

    # ------------------------------------------------------------------ #
    # access / grants
    # ------------------------------------------------------------------ #
    def _require_admin(self, session: Session, action: str) -> None:
        if not session.admin:
            self.audit(session.actor, action, {"admin": False}, "denied:admin")
            raise RpcError(
                ERR_PERMISSION,
                f"{action} is admin-only: use the human CLI admin channel "
                f"(the admin port: laserbeakd grant / mint-grant; no agent socket)",
            )

    def rpc_grant_access(self, session: Session, params: dict) -> dict:
        self._require_admin(session, "grant_access")
        level = params.get("level")
        if level not in LEVELS:
            raise RpcError(ERR_PARAMS, f"level must be one of {sorted(LEVELS)}")
        target_id = params.get("session_id")
        if target_id:
            with self._sessions_lock:
                target = self._sessions.get(target_id)
            if target is None:
                raise RpcError(ERR_NOT_FOUND, f"no active session {target_id!r}")
        else:
            target = session
        old = target.level
        target.level = level
        target.granted_at = self._clock()
        self.audit(
            session.actor,
            "grant_access",
            {"session_id": target.id, "from": old, "to": level},
            "ok",
        )
        return {"level": target.level, "session_id": target.id}

    def rpc_mint_grant(self, session: Session, params: dict) -> dict:
        self._require_admin(session, "mint_grant")
        kind = params.get("kind")
        scope = params.get("scope")
        if kind not in ("send", "set_profile") or not isinstance(scope, dict):
            raise RpcError(ERR_PARAMS, "kind must be send|set_profile with a dict scope")
        if kind == "send":
            if not scope.get("job_id"):
                raise RpcError(ERR_PARAMS, "send grant scope requires job_id")
            machine_id = scope.get("machine_id") or self.store.get_active_machine_id()
            if not machine_id:
                raise RpcError(ERR_STATE, "no active machine to bind the send grant to")
            try:
                self.store.get_machine(machine_id)
            except KeyError as e:
                raise RpcError(ERR_NOT_FOUND, str(e)) from e
            scope = {"job_id": str(scope["job_id"]), "machine_id": machine_id}
        if kind == "set_profile":
            scope = self._normalize_delta_scope(scope)
        ttl = params.get("ttl_s", self.token_ttl)
        ttl = None if ttl is None else float(ttl)
        token = self.tokens.mint(kind, scope, ttl_s=ttl)
        self.audit(
            session.actor,
            "mint_grant",
            {"kind": kind, "scope": scope, "ttl_s": ttl},
            "ok",
        )
        return {"token": token, "kind": kind, "scope": scope, "ttl_s": ttl}

    @staticmethod
    def _normalize_delta_scope(scope: dict) -> dict:
        machine_id = scope.get("machine_id")
        delta = scope.get("delta")
        if not machine_id or not isinstance(delta, dict) or not delta:
            raise RpcError(ERR_PARAMS, "set_profile scope requires machine_id and non-empty delta")
        norm = {}
        for k, v in delta.items():
            if not str(k).lstrip("-").isdigit() or isinstance(v, bool) or not isinstance(v, (int, float)):
                raise RpcError(ERR_PARAMS, f"invalid delta entry {k!r}: {v!r}")
            norm[str(int(k))] = v
        return {"machine_id": machine_id, "delta": norm}

    # ------------------------------------------------------------------ #
    # job lifecycle
    # ------------------------------------------------------------------ #
    def arm_job(self, job_id: str, meta: dict | None = None) -> JobProgress:
        """Validate a job folder's job.gcode and mark it armed (the job slot for the machine)."""
        if self.is_job_running():
            raise RpcError(ERR_BUSY, "another job is already running")
        try:
            folder = open_job(self.roots, job_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        if not folder.gcode_path.is_file():
            raise RpcError(ERR_NOT_FOUND, f"job {job_id} has no job.gcode")
        lines = self._read_gcode(folder.gcode_path)
        if not lines:
            raise RpcError(ERR_STATE, f"job {job_id} has no executable lines")
        result = folder.read_result() or {}
        active = self.store.get_active_machine_id()
        job_machine = result.get("machine_id")
        if job_machine and active and job_machine != active:
            raise RpcError(
                ERR_STATE,
                f"job {job_id} was prepared for machine '{job_machine}', active is '{active}'",
            )
        if meta:
            result.update(meta)
        result.setdefault("job_id", job_id)
        folder.write_result(result)
        self._set_state("preparing")
        self._job_folder = folder
        self._job = JobProgress(job_id=job_id, state="armed", lines_total=len(lines))
        self._set_state("armed")
        return self._job

    def rpc_arm_job(self, session: Session, params: dict) -> dict:
        job_id = params.get("job_id")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        prog = self.arm_job(job_id, params.get("meta"))
        self.audit(session.actor, "arm_job", {"job_id": job_id}, "ok")
        return prog.to_dict()

    @staticmethod
    def _read_gcode(path: Path) -> list[str]:
        lines = []
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s or s.startswith(";"):
                continue
            lines.append(s)
        return lines

    def rpc_home(self, session: Session, params: dict) -> dict:
        streamer = self._require_streamer()
        if streamer.stream_desynced and not streamer.try_restore_sync():
            self.audit(session.actor, "home", {}, "denied:desync")
            raise RpcError(
                ERR_STATE,
                "serial stream desynchronised after offset query timeout; re-attach the port or abort",
            )
        try:
            streamer.send_line("$H")
        except OSError as e:
            self._mark_serial_lost(str(e))
            raise RpcError(ERR_DEVICE, f"serial error: {e}") from e
        except (GrblDeviceError, GrblTimeout) as e:
            raise RpcError(ERR_DEVICE, str(e)) from e
        self._homed = True
        self.audit(session.actor, "home", {}, "ok")
        return {"homed": True}

    def rpc_frame(self, session: Session, params: dict) -> dict:
        """Beam-off bounding-box trace (G0 moves only — never turns the laser on)."""
        job_id = params.get("job_id")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        try:
            folder = open_job(self.roots, job_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        result = folder.read_result() or {}
        profile = self._active_profile()
        wa = profile.work_area
        bbox = result.get("bbox") or {}
        x0 = bbox.get("x_min", wa.margin_mm)
        y0 = bbox.get("y_min", wa.margin_mm)
        x1 = bbox.get("x_max", wa.x - wa.margin_mm)
        y1 = bbox.get("y_max", wa.y - wa.margin_mm)
        lines = [
            "G21",
            "G90",
            "M5",
            f"G0 X{x0:.3f} Y{y0:.3f}",
            f"G0 X{x1:.3f} Y{y0:.3f}",
            f"G0 X{x1:.3f} Y{y1:.3f}",
            f"G0 X{x0:.3f} Y{y1:.3f}",
            f"G0 X{x0:.3f} Y{y0:.3f}",
            "G0 X0.000 Y0.000",
        ]
        for line in lines:
            violation = validate_stream_line(line, profile, self._homed)
            if violation:
                raise RpcError(ERR_STATE, f"frame refused: {violation}")
        streamer = self._require_streamer()
        if streamer.stream_desynced and not streamer.try_restore_sync():
            self.audit(session.actor, "frame", {"job_id": job_id}, "denied:desync")
            raise RpcError(
                ERR_STATE,
                "serial stream desynchronised after offset query timeout; re-attach the port or abort",
            )
        try:
            for line in lines:
                streamer.send_line(line)
        except OSError as e:
            self._mark_serial_lost(str(e))
            raise RpcError(ERR_DEVICE, f"serial error: {e}") from e
        except (GrblDeviceError, GrblTimeout) as e:
            raise RpcError(ERR_DEVICE, str(e)) from e
        self.audit(session.actor, "frame", {"job_id": job_id}, "ok")
        return {"job_id": job_id, "lines": lines, "laser_on": False}

    def _wait_for_machine_idle(
        self,
        timeout_s: float,
        *,
        abort_gen: int,
        reset_gen: int,
        attach_gen: int,
    ) -> dict[str, Any]:
        """LBK-22: gate `send` on machine-status Idle with a bounded, abort-aware poll."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        last_state: str | None = None

        def _check_not_aborted(streamer: GrblStreamer | None) -> None:
            if (
                self._abort_generation != abort_gen
                or (streamer is not None and streamer.reset_generation != reset_gen)
            ):
                raise _IdleGateRefusal(
                    ERR_STATE,
                    "abort requested while waiting for machine Idle",
                    "denied:aborted",
                )
            if self._attach_generation != attach_gen:
                raise _IdleGateRefusal(
                    ERR_STATE,
                    "serial port detached while waiting for machine Idle",
                    "denied:detached",
                )

        while True:
            _check_not_aborted(self._streamer)
            with self._serial_lock:
                streamer = self._streamer
                if streamer is None or self._serial_lost:
                    raise _IdleGateRefusal(
                        ERR_STATE, "no serial port attached", "denied:detached"
                    )
                _check_not_aborted(streamer)
                try:
                    st = streamer.request_status()
                    self._last_machine_status = st
                except OSError as e:
                    self._mark_serial_lost(str(e))
                    raise _IdleGateRefusal(
                        ERR_DEVICE, f"serial error: {e}", "denied:serial_lost"
                    ) from e
                except (GrblTimeout, GrblDeviceError) as e:
                    last_state = last_state or f"poll_error: {e}"
                    st = None
            _check_not_aborted(streamer)
            if st is not None:
                state = str(st.get("state") or "")
                last_state = state
                if state == "Idle":
                    return st
                if state.startswith("Alarm"):
                    raise _IdleGateRefusal(
                        ERR_STATE,
                        f"machine is in '{state}' state; cannot send",
                        "denied:alarm",
                    )
            if time.monotonic() >= deadline:
                raise _IdleGateRefusal(
                    ERR_STATE,
                    f"machine did not become Idle within {timeout_s:.1f}s "
                    f"(last state: {last_state!r})",
                    "denied:not_idle",
                )
            time.sleep(min(self.idle_poll_interval_s, max(0.0, deadline - time.monotonic())))

    def rpc_send(self, session: Session, params: dict) -> dict:
        job_id = params.get("job_id")
        token = params.get("token")
        if not job_id:
            raise RpcError(ERR_PARAMS, "job_id is required")
        if self._job is None or self._job.job_id != job_id:
            raise RpcError(ERR_STATE, f"job {job_id} is not armed")
        if self._state != "armed":
            raise RpcError(ERR_STATE, f"cannot send while state is '{self._state}'")
        if self._streamer is None:
            raise RpcError(ERR_STATE, "no serial port attached")
        if self._serial_lost:
            raise RpcError(
                ERR_STATE, f"serial link lost ({self._serial_lost_error}); re-attach the port"
            )
        profile = self._active_profile()
        if profile.homing.require_homed and not self._homed:
            raise RpcError(ERR_STATE, "machine is not homed; run home first")
        folder_check = self._job_folder or open_job(self.roots, job_id)
        job_machine = (folder_check.read_result() or {}).get("machine_id")
        if job_machine and job_machine != profile.id:
            raise RpcError(
                ERR_STATE,
                f"job {job_id} was prepared for machine '{job_machine}', active is '{profile.id}'",
            )
        token_scope = {"job_id": job_id, "machine_id": profile.id}
        if not self.tokens.check(token, "send", token_scope):
            self.audit(session.actor, "send", {"job_id": job_id}, "denied:token", token)
            raise RpcError(
                ERR_PERMISSION,
                "missing or invalid single-use send grant for this job/machine",
            )
        machine_id = profile.id
        lock = self._slot_lock(machine_id)
        if not lock.acquire(blocking=False):
            raise RpcError(ERR_BUSY, f"machine '{machine_id}' already has a running job")
        try:
            streamer = self._streamer
            if streamer is None:
                raise RpcError(ERR_STATE, "no serial port attached")
            abort_gen = self._abort_generation
            reset_gen = streamer.reset_generation
            attach_gen = self._attach_generation
            wait_timeout_s = (
                self.idle_wait_timeout_s
                if self._idle_wait_explicit
                else frame_idle_wait_bound_s(
                    profile,
                    folder_check.read_result(),
                    floor_s=self.idle_wait_timeout_s,
                )
            )
            self._idle_wait_active = True
            try:
                self._wait_for_machine_idle(
                    wait_timeout_s,
                    abort_gen=abort_gen,
                    reset_gen=reset_gen,
                    attach_gen=attach_gen,
                )
            finally:
                self._idle_wait_active = False
            if (
                self._abort_generation != abort_gen
                or (self._streamer is not None and self._streamer.reset_generation != reset_gen)
            ):
                raise _IdleGateRefusal(
                    ERR_STATE,
                    "aborted before stream start",
                    "denied:aborted",
                )
            if (
                self._attach_generation != attach_gen
                or self._streamer is None
                or self._serial_lost
            ):
                raise _IdleGateRefusal(
                    ERR_STATE,
                    "serial port detached before stream start",
                    "denied:detached",
                )
            if self._streamer.stream_desynced and not self._streamer.try_restore_sync():
                raise _IdleGateRefusal(
                    ERR_STATE,
                    "serial stream desynchronised after offset query timeout; re-attach the port or abort",
                    "denied:desync",
                )
            if not self.tokens.consume(token, "send", token_scope):
                self.audit(session.actor, "send", {"job_id": job_id}, "denied:token", token)
                raise RpcError(
                    ERR_PERMISSION,
                    "missing or invalid single-use send grant for this job/machine",
                )
        except _IdleGateRefusal as e:
            lock.release()
            self.audit(session.actor, "send", {"job_id": job_id}, e.audit_result, token)
            raise
        except Exception:
            lock.release()
            raise
        try:
            folder = self._job_folder or open_job(self.roots, job_id)
            lines = self._read_gcode(folder.gcode_path)
            # LBK-28: derive the queued-motion budget from the job's own motion at its
            # actual feeds (floored by the profile bed traversal, ceilinged absolutely),
            # so a legitimate job slower than min_feed_mm_per_min is not timed out.
            if self._streamer is not None and self._streamer.motion is not None:
                # LBK-48 / D6-3: reset MotionModel at job start so a previous job's tail
                # cannot carry over into the new job's FIFO or modal state.
                self._streamer.motion.reset()
                self._streamer.motion.max_queued_s = queued_motion_budget_s(profile, lines)
                # LBK-40 / D4-2 / LBK-43: the sync-wait extension cap scales with the job's
                # own commanded motion so a long slow line is not truncated while the head
                # is really advancing. Derived per job from the CONFIGURED base cap — the
                # previous job's derived cap is never an input, so a big job cannot raise
                # the cap for a later one on the same attachment.
                self._streamer.apply_sync_extension_cap(
                    sync_extension_cap_s(
                        job_motion_time_s(lines, profile),
                        self._streamer.base_sync_extension_s,
                    )
                )
            self._aborted = False
            if (
                self._abort_generation != abort_gen
                or (self._streamer is not None and self._streamer.reset_generation != reset_gen)
            ):
                self._aborted = True
                raise _IdleGateRefusal(
                    ERR_STATE,
                    "aborted before stream start",
                    "denied:aborted",
                )
            if (
                self._attach_generation != attach_gen
                or self._streamer is None
                or self._serial_lost
            ):
                raise _IdleGateRefusal(
                    ERR_STATE,
                    "serial port detached before stream start",
                    "denied:detached",
                )
            self._watchdog_reason = None
            self._job_controller = session.id
            self._current_line = None
            self._last_sent_line = None
            self._job.state = "streaming"
            self._job.lines_done = 0
            self._job.percent = 0.0
            self._job.started_at = self._clock()
            self._job.errors = []
            self._set_state("streaming")
            self._watchdog_stop = threading.Event()
            self._stream_thread = threading.Thread(
                target=self._stream_worker,
                args=(machine_id, folder, lines, lock, profile),
                name=f"laserbeakd-stream-{job_id}",
                daemon=True,
            )
            self._watchdog_thread = None
            self._stream_thread.start()
        except _IdleGateRefusal as e:
            lock.release()
            self.audit(session.actor, "send", {"job_id": job_id}, e.audit_result, token)
            raise
        except Exception:
            lock.release()
            self._set_state("error")
            raise
        self.audit(session.actor, "send", {"job_id": job_id}, "started", token)
        return {"job_id": job_id, "started": True, "lines_total": len(lines)}

    # ------------------------------------------------------------------ #
    # stopped-sender watchdog
    # ------------------------------------------------------------------ #
    def end_session(self, session: Session) -> None:
        """Clean up a client session on disconnect (EOF or abrupt reset).

        Drops its elevated access level and in-flight controller state; if it was the
        controlling client of a streaming job the watchdog path runs.
        """
        try:
            session.level = "read"
            session.granted_at = 0.0
            with self._sessions_lock:
                self._sessions.pop(session.id, None)
            self.client_disconnected(session)
        except Exception:
            pass
        if self._job_controller == session.id and self._state != "streaming":
            self._job_controller = None

    def client_disconnected(self, session: Session) -> None:
        """Called by the RPC server when a client connection closes mid-job."""
        if (
            self._state == "streaming"
            and self._job_controller is not None
            and session.id == self._job_controller
            and self._watchdog_reason is None
        ):
            self._trigger_watchdog("client_disconnected")

    def _trigger_watchdog(self, reason: str) -> None:
        """Intervene from any thread: feed hold → M5/S0 → soft reset; record the offending line.

        LBK-33: every step is best-effort on its own — an unexpected error (a garbled
        report inside the safety M5, a dead handle) must never skip the remaining steps
        or leave the intervention half-done.

        LBK-40 / D4-5: the stop bytes go out FIRST. The audit record — the only step that
        can raise something other than OSError (a broken audit sink) — is written after
        the intervention and guarded on its own, so it can never leave the beam on.
        `_watchdog_reason` stays the first, infallible latch because the stream worker
        also reads it to stop sending further lines; nothing between the latch and the
        stop bytes can raise.
        """
        if self._watchdog_reason is not None:
            return
        self._watchdog_reason = reason
        offending = self._current_line or self._last_sent_line
        self._watchdog_offending = offending
        streamer = self._streamer
        if streamer is not None:
            # soft reset wipes GRBL's position reference; require homing again
            self._homed = False
            try:
                # realtime feed hold is a single byte and always immediate
                streamer.feed_hold()
            except Exception:
                pass
            time.sleep(0.02)
            acquired = self._serial_lock.acquire(timeout=1.0)
            try:
                if acquired:
                    prev_timeout = streamer.timeout
                    streamer.timeout = min(prev_timeout, 0.3)
                    try:
                        # safety M5: never wait for queued motion — the feed hold is
                        # already active and the soft reset follows immediately
                        streamer.send_line("M5", allow_sync_wait=False)
                    except Exception:
                        pass
                    finally:
                        streamer.timeout = prev_timeout
                try:
                    streamer.soft_reset(signal=True)
                except Exception:
                    pass
            finally:
                if acquired:
                    self._serial_lock.release()
        try:
            args: dict[str, Any] = {"reason": reason, "line": offending}
            if reason == "laser_on_no_motion" and self._last_motion_sample is not None:
                # LBK-40: what the last status sample showed (observed vs required head
                # rate) so a stall and an under-speed creep are diagnosable from the audit
                args["motion"] = dict(self._last_motion_sample)
            self.audit("watchdog", "intervene", args, "intervened")
        except Exception:
            pass

    def _note_watchdog_status(
        self,
        st: dict,
        state: dict,
        now: float | None = None,
        *,
        no_motion_s: float | None = None,
        expected_rate_mm_s: float | None = None,
    ) -> tuple[str | None, bool]:
        """Apply the beam-on / no-motion rule to one controller status sample.

        Shared by the between-line poll and the in-wait observer (LBK-27), so the rule
        means the same thing whether the daemon is between lines or waiting for an
        extended (motion-aware) `ok` — LBK-45: any line with queued motion, not only a
        planner-synced one. Returns (reason, moved).

        LBK-32: `moved` is positive evidence of *meaningful* progress — the head advanced
        by at least `MIN_PROGRESS_DISPLACEMENT_MM` and at a sufficient rate since the last
        progress anchor — not any position delta. A head that ticks, oscillates or creeps
        slower than that is treated as no-motion (the timer keeps running) and the rule
        intervenes.

        LBK-40: `expected_rate_mm_s` is the speed of the motion being waited on (the job's
        own commanded feed / 60, from the streamer's MotionModel). The required rate is
        `max(0.05, min(0.5, expected_rate_mm_s * 0.5))` (x 0.9 jitter tolerance): a
        legitimate slow preset (F10..F27) is progress, a head far slower than commanded
        (creep against F300) is not, and an absurdly slow command (F0.001) floors at
        0.05 mm/s so any genuine movement counts. With no expected rate (no MotionModel /
        no feed yet) the absolute fallback applies. The same rule is used by the
        between-line poll and the in-wait observer.

        LBK-35: a report with no position field is UNKNOWN (not "not moving"): the
        reported feed is used as the available evidence instead.

        `no_motion_s` selects the threshold: the between-line rule keeps
        `watchdog_no_motion_s` (2 s); the in-wait observer passes `in_wait_no_motion_s`
        (LBK-36: >= max(5 s, stream_timeout)).
        """
        now = time.monotonic() if now is None else now
        threshold = self.watchdog_no_motion_s if no_motion_s is None else float(no_motion_s)
        tracker = state.get("progress")
        if tracker is None:
            tracker = HeadProgress(state.get("min_progress_mm_s", self.min_progress_rate_mm_s))
            state["progress"] = tracker
        moved, basis, required, observed = evaluate_status_motion(
            st, tracker, now, expected_rate_mm_s=expected_rate_mm_s
        )
        self._last_motion_sample = {
            "basis": basis,
            "observed_rate_mm_s": None if observed is None else round(observed, 4),
            "required_rate_mm_s": round(required, 4),
            "expected_rate_mm_s": (
                None if expected_rate_mm_s is None else round(float(expected_rate_mm_s), 4)
            ),
            "moved": bool(moved),
        }
        if state.get("last_motion_at") is None:
            state["last_motion_at"] = now
        if moved:
            state["last_motion_at"] = now
        laser_on = bool(st.get("spindle"))
        if laser_on and (now - state["last_motion_at"]) >= threshold:
            return "laser_on_no_motion", moved
        return None, moved

    def _watchdog_poll(
        self,
        streamer: GrblStreamer,
        state: dict,
    ) -> str | None:
        """Poll `?` between lines; return a watchdog reason if beam is on without motion."""
        now = time.monotonic()
        try:
            with self._serial_lock:
                st = streamer.request_status()
        except OSError as e:
            # LBK-37: an OSError here is a dead link, not a timeout
            self._mark_serial_lost(str(e))
            return None
        except (GrblTimeout, GrblDeviceError):
            return None
        if not st:
            return None
        self._last_machine_status = st
        reason, _moved = self._note_watchdog_status(
            st,
            state,
            now,
            expected_rate_mm_s=streamer.expected_rate_mm_s(
                now, hold=is_paused_state(st.get("state"))
            ),
        )
        return reason

    def _make_wait_observer(
        self, wd_state: dict, streamer: GrblStreamer
    ) -> Callable[[dict[str, Any]], str | None]:
        """Status observer handed to send_line's extended ok-wait (LBK-27).

        Runs on the stream worker thread inside send_line's read loop — the worker owns
        the serial reader for the whole call, so the in-wait `?` poll cannot race the
        `ok` reader (no other thread ever polls while a job is running).

        LBK-40: the awaited motion's commanded feed (the streamer's MotionModel) is the
        yardstick for "is the head really moving" — a slow preset tracks its own feed.
        """

        def observe(st: dict[str, Any]) -> str | None:
            now = time.monotonic()
            self._last_machine_status = st
            reason, _moved = self._note_watchdog_status(
                st,
                wd_state,
                now,
                no_motion_s=self.in_wait_no_motion_s,
                expected_rate_mm_s=streamer.expected_rate_mm_s(
                    now, hold=is_paused_state(st.get("state"))
                ),
            )
            return reason

        return observe

    def _stream_worker(
        self,
        machine_id: str,
        folder: JobFolder,
        lines: list[str],
        lock: threading.Lock,
        profile: MachineProfile,
    ) -> None:
        streamer = self._streamer
        assert streamer is not None and self._job is not None
        job = self._job
        start = time.monotonic()
        lines_ok = 0
        errors: list[str] = []
        end_state = "Idle"
        aborted = False
        wd_state: dict = {
            "last_motion_at": time.monotonic(),
            "last_poll": 0.0,
            # LBK-32/40: the absolute rate is only the FALLBACK for when the awaited
            # motion's commanded feed is unknown (no MotionModel / no F yet). Progress is
            # judged relative to the job's own commanded feed, taken from the streamer's
            # MotionModel on every sample (`expected_rate_mm_s`).
            "min_progress_mm_s": min(
                self.min_progress_rate_mm_s, profile.min_feed_mm_per_min / 60.0
            ),
        }
        wait_observer = self._make_wait_observer(wd_state, streamer)
        try:
            with folder.evidence_path.open("w", encoding="utf-8") as ev:
                ev.write(f"# job {job.job_id} machine {machine_id} lines {len(lines)}\n")
                for i, line in enumerate(lines):
                    if self._aborted:
                        aborted = True
                        end_state = "Aborted"
                        break
                    if self._watchdog_reason:
                        end_state = "Watchdog"
                        break
                    # between-line status poll: beam on (S > 0) with no motion for N seconds?
                    if time.monotonic() - wd_state["last_poll"] >= self.watchdog_interval:
                        wd_state["last_poll"] = time.monotonic()
                        reason = self._watchdog_poll(streamer, wd_state)
                        if reason:
                            self._trigger_watchdog(reason)
                            end_state = "Watchdog"
                            break
                        if self._serial_lost:
                            msg = f"serial error: {self._serial_lost_error}"
                            errors.append(msg)
                            job.errors = errors
                            ev.write(f"< {msg}\n")
                            end_state = "Error"
                            break
                    # per-line safety gate: envelope clamp, S/F caps, homed-before-move
                    violation = validate_stream_line(line, profile, self._homed)
                    if violation is not None:
                        msg = f"guard violation: {violation}"
                        errors.append(msg)
                        job.errors = errors
                        ev.write(f"! {line}\n< {msg}\n")
                        end_state = "GuardViolation"
                        # fail closed: stop the beam via the watchdog intervention
                        self._current_line = line
                        self._trigger_watchdog("guard_violation")
                        self._current_line = None
                        break
                    ev.write(f"> {line}\n")
                    self._current_line = line
                    try:
                        with self._serial_lock:
                            streamer.send_line(line, status_observer=wait_observer)
                    except GrblWaitAbort as e:
                        # LBK-27: the beam-on/no-motion rule tripped inside the extended
                        # ok-wait — same intervention as the between-line watchdog
                        self._trigger_watchdog(e.reason)
                        end_state = "Watchdog"
                        self._current_line = None
                        break
                    except GrblDeviceError as e:
                        msg = str(e)
                        errors.append(msg)
                        end_state = "Alarm" if "ALARM" in msg else "Error"
                        ev.write(f"< {msg}\n")
                        job.errors = errors
                        # fail closed: error/ALARM must still stop the beam
                        self._trigger_watchdog("device_error")
                        self._current_line = None
                        break
                    except GrblTimeout as e:
                        if self._aborted:
                            # aborted while waiting: the abort's soft reset already stopped
                            # the machine, so do not run a second (watchdog) intervention
                            ev.write("< abort: no ok for in-flight line after soft reset\n")
                            aborted = True
                            end_state = "Aborted"
                            self._current_line = None
                            break
                        if self._watchdog_reason:
                            # LBK-31(a): the watchdog intervened from another thread and
                            # soft-reset the board; the reset generation ended this wait
                            # early. That is the intervention, not a second timeout.
                            ev.write("< reset by watchdog: no ok for in-flight line after soft reset\n")
                            end_state = "Watchdog"
                            self._current_line = None
                            break
                        msg = f"timeout: {e}"
                        errors.append(msg)
                        job.errors = errors
                        ev.write(f"< {msg}\n")
                        self._trigger_watchdog("ok_timeout")
                        end_state = "Watchdog"
                        self._current_line = None
                        break
                    except OSError as e:
                        # LBK-31(b) / LBK-37: the port was closed or unplugged underneath
                        # the worker — settle the job, mark the link lost (homed cleared,
                        # cached status dropped, audited) and attempt a best-effort
                        # fail-closed (feed hold -> M5 -> soft reset) on the dead handle
                        msg = f"serial error: {e}"
                        errors.append(msg)
                        job.errors = errors
                        ev.write(f"< {msg}\n")
                        end_state = "Error"
                        self._mark_serial_lost(str(e), line)
                        self._current_line = None
                        break
                    except Exception as e:  # noqa: BLE001 - LBK-33: fail closed on anything
                        # an unexpected error inside the stream (transport, parse, device):
                        # never die silently and never publish the job as done — stop the
                        # beam through the watchdog and settle as an error
                        msg = f"worker error: {type(e).__name__}: {e}"
                        errors.append(msg)
                        job.errors = errors
                        offending = self._current_line
                        ev.write(f"! {offending if offending is not None else '<none>'}\n< {msg}\n")
                        self._trigger_watchdog("worker_error")
                        end_state = "Error"
                        self._current_line = None
                        break
                    if self._aborted or self._watchdog_reason:
                        # the ok that satisfied this line arrived after an abort/watchdog
                        # soft reset, so the line never executed: do not count it as ok
                        # (lines_ok must never exceed lines_done)
                        ev.write("< abort/reset before ok; line not counted\n")
                        aborted = self._aborted
                        end_state = "Aborted" if aborted else "Watchdog"
                        self._current_line = None
                        break
                    lines_ok += 1
                    ev.write("ok\n")
                    self._last_sent_line = line
                    self._current_line = None
                    job.lines_done = i + 1
                    job.percent = round(100.0 * (i + 1) / max(len(lines), 1), 1)
                duration = time.monotonic() - start
                if self._aborted:
                    aborted = True
                    end_state = "Aborted"
                    # the intervention trail, recorded exactly once (was duplicated)
                    ev.write("# abort requested; stream stopped\n")
                    ev.write("# abort: feed hold -> soft reset (0x18); beam off; homed cleared\n")
                if self._watchdog_reason:
                    if end_state == "Idle":
                        end_state = "Watchdog"
                    offending = self._watchdog_offending
                    ev.write(
                        f"# watchdog: {self._watchdog_reason} offending_line="
                        f"{offending if offending is not None else '<none>'}\n"
                    )
                    ev.write("# watchdog: feed hold -> M5 -> soft reset\n")
                if aborted:
                    job.state = "aborted"
                elif self._watchdog_reason or errors:
                    job.state = "error"
                else:
                    job.state = "done"
                job.end_state = end_state
                job.finished_at = self._clock()
                ev.write(
                    f"# done lines_ok={lines_ok} lines_total={len(lines)} errors={len(errors)} "
                    f"duration_s={duration:.2f} end_state={end_state}\n"
                )
        except Exception as e:  # noqa: BLE001 - LBK-33: outer fail-closed boundary
            # an error outside the read loop (evidence file, between-line poll, per-line
            # validation) must still stop the beam and settle the job as an error
            msg = f"worker error: {type(e).__name__}: {e}"
            errors.append(msg)
            job.errors = errors
            try:
                folder.append_evidence(f"< {msg}\n")
            except OSError:
                pass
            self._trigger_watchdog("worker_error")
            if end_state == "Idle":
                end_state = "Error"
        finally:
            # LBK-40 / D4-4: settlement can fail (corrupt result.json, a disk error that
            # is not an OSError) — it must never escape this thread or leak the job-slot
            # lock, so the body is guarded and the lock is released in an inner finally.
            duration = time.monotonic() - start
            try:
                self._watchdog_stop.set()
                wt = self._watchdog_thread
                if wt is not None and wt is not threading.current_thread():
                    wt.join(timeout=1.0)
                if self._aborted:
                    end_state = "Aborted"
                    job.state = "aborted"
                    self._set_state("idle")
                elif (
                    self._watchdog_reason or errors or end_state != "Idle"
                    or lines_ok < len(lines)
                ):
                    # LBK-33: fail closed — only a clean, complete stream settles done/Idle;
                    # everything else is an error (never `done` with lines missing)
                    if end_state == "Idle":
                        end_state = "Error"
                    job.state = "error"
                    self._set_state("error")
                else:
                    job.state = "done"
                    self._set_state("idle")
                self._current_line = None
                self._last_job = {
                    "job_id": job.job_id,
                    "state": job.state,
                    "end_state": end_state,
                    "lines_ok": lines_ok,
                    "lines_total": len(lines),
                    "errors": errors,
                    "duration_s": round(duration, 3),
                }
                try:
                    result = folder.read_result() or {}
                    result.update(
                        {
                            "job_id": job.job_id,
                            "machine_id": machine_id,
                            "lines_total": len(lines),
                            "lines_ok": lines_ok,
                            "errors": errors,
                            "duration_s": round(duration, 3),
                            "end_state": end_state,
                            "state": job.state,
                        }
                    )
                    folder.write_result(result)
                except Exception:
                    pass
                try:
                    clear_tmp(self.roots)
                except Exception:
                    pass
            finally:
                lock.release()
                self._aborted = False

    # ------------------------------------------------------------------ #
    # settings write (token bound to exact delta + read-back diff)
    # ------------------------------------------------------------------ #
    def rpc_set_profile(self, session: Session, params: dict) -> dict:
        machine_id = params.get("machine_id") or self.store.get_active_machine_id()
        delta = params.get("delta")
        token = params.get("token")
        if not machine_id or not isinstance(delta, dict) or not delta:
            raise RpcError(ERR_PARAMS, "machine_id and non-empty delta are required")
        scope = self._normalize_delta_scope({"machine_id": machine_id, "delta": delta})
        if scope["machine_id"] != self.store.get_active_machine_id():
            raise RpcError(ERR_STATE, "set_profile only applies to the active machine")
        # D12-6 / D14-1: the slot lock alone gates against concurrent sends —
        # rpc_send holds it across the whole Idle wait and stream.  Check
        # stream_desynced before consuming the single-use token (D14-3), then
        # release the lock before any further serial I/O.
        lock = self._slot_lock(machine_id)
        if not lock.acquire(blocking=False):
            self.audit(session.actor, "set_profile", scope, "denied:busy", token)
            raise RpcError(
                ERR_BUSY, "cannot change profile while a send is waiting for Idle or streaming"
            )
        try:
            streamer = self._require_streamer()
            if streamer.stream_desynced and not streamer.try_restore_sync():
                self.audit(session.actor, "set_profile", scope, "denied:desync", token)
                raise RpcError(
                    ERR_STATE,
                    "serial stream desynchronised after offset query timeout; re-attach the port or abort",
                )
            if not self.tokens.consume(token, "set_profile", scope):
                self.audit(session.actor, "set_profile", scope, "denied:token", token)
                raise RpcError(
                    ERR_PERMISSION, "missing or invalid single-use grant for this exact delta"
                )
        finally:
            lock.release()
        try:
            profile = self.store.get_machine(machine_id)
        except KeyError as e:
            raise RpcError(ERR_NOT_FOUND, str(e)) from e
        try:
            for key, value in scope["delta"].items():
                v = int(value) if float(value).is_integer() else value
                streamer.send_line(f"${key}={v}")
            res = streamer.send_line("$$")
        except OSError as e:
            self._mark_serial_lost(str(e))
            self.audit(session.actor, "set_profile", scope, f"error:serial:{e}", token)
            raise RpcError(ERR_DEVICE, f"serial error: {e}") from e
        except (GrblDeviceError, GrblTimeout) as e:
            self.audit(session.actor, "set_profile", scope, f"error:{e}", token)
            raise RpcError(ERR_DEVICE, str(e)) from e
        readback: dict[str, float] = {}
        for msg in res.get("messages", []):
            s = msg.strip()
            if s.startswith("$") and "=" in s:
                k, _, val = s[1:].partition("=")
                try:
                    readback[str(int(k))] = float(val) if "." in val else int(val)
                except ValueError:
                    continue
        expected = dict(profile.grbl_settings)
        expected.update({k: (int(v) if float(v).is_integer() else v) for k, v in scope["delta"].items()})
        from laserbeakd.grbl_nc import settings_delta

        diff = settings_delta(expected, readback)
        if not diff and readback:
            profile.grbl_settings = {k: readback.get(k, v) for k, v in profile.grbl_settings.items()}
            self.store.save_machine(profile)
        out = {
            "machine_id": machine_id,
            "applied": scope["delta"],
            "readback": readback,
            "diff": diff,
            "zero": len(diff) == 0,
        }
        self.audit(session.actor, "set_profile", scope, "ok" if out["zero"] else "diff", token)
        return out

    # ------------------------------------------------------------------ #
    # abort / shutdown
    # ------------------------------------------------------------------ #
    def rpc_abort(self, session: Session, params: dict) -> dict:
        was_streaming = self._state == "streaming"
        self._abort_generation += 1
        self._aborted = True
        out: dict[str, Any] = {"aborted": True, "was_streaming": was_streaming, "delivered": None}
        if self._streamer is not None:
            try:
                self._streamer.abort()
            except Exception as e:
                # LBK-37: an abort that could not be delivered to a dead port says so
                # instead of reporting a silent success; mark the link lost and record
                # the best-effort fail-closed attempt
                out["delivered"] = False
                out["error"] = f"serial abort failed: {e}"
                self._mark_serial_lost(str(e))
            else:
                out["delivered"] = True
            # abort ends in a soft reset → position reference lost, must re-home
            self._homed = False
        self.audit(
            session.actor,
            "abort",
            {
                "was_streaming": was_streaming,
                "delivered": out["delivered"],
                "error": out.get("error"),
            },
            "serial_error" if out["delivered"] is False else "ok",
        )
        return out

    def wait_for_job(self, timeout: float = 5.0) -> bool:
        """Join the stream worker; return True when it is no longer running."""
        t = self._stream_thread
        if t is None:
            return True
        t.join(timeout=timeout)
        return not t.is_alive()

    def shutdown(self, actor: str = "daemon", session_id: str | None = None) -> dict:
        if self._closed:
            return {"ok": True, "was_streaming": False}
        was_streaming = self._state == "streaming"
        if was_streaming:
            try:
                self.rpc_abort(Session(actor="daemon"), {})
            except Exception:
                pass
        worker_done = self.wait_for_job(timeout=5.0)
        if not worker_done:
            # LBK-31(b): a stuck worker (e.g. mid-wait on a dead board) must not take the
            # daemon down or raise out of its thread when detach() closes the port under
            # it. The abort already stopped the beam; record the stuck join and close the
            # port anyway — the worker's OSError path settles the job.
            self.audit(
                "daemon",
                "shutdown_worker_stuck",
                {"was_streaming": was_streaming, "thread": getattr(self._stream_thread, "name", None)},
                "closed_port_anyway",
            )
        self.detach()
        try:
            rotate_logs(self.roots)
        except OSError:
            pass
        self._set_state("idle")
        self._closed = True
        self._shutdown_event.set()
        args: dict[str, Any] = {"was_streaming": was_streaming}
        if session_id is not None:
            # attribute the lifecycle action to the requesting session (LBK-30)
            args["session_id"] = session_id
        if not worker_done:
            args["worker_stuck"] = True
        self.audit(actor, "shutdown", args, "ok")
        out: dict[str, Any] = {"ok": True, "was_streaming": was_streaming}
        if not worker_done:
            out["worker_stuck"] = True
        return out

    def rpc_shutdown(self, session: Session, params: dict) -> dict:
        """Admin-only (LBK-30): shutdown is a lifecycle action, not an always-live safety
        action (abort is). Like grant_access/mint_grant it requires the human admin
        channel, so a read/design/machine agent session can never kill the daemon."""
        self._require_admin(session, "shutdown")
        return self.shutdown(actor=session.actor, session_id=session.id)
