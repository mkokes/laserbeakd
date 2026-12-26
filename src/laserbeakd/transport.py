"""GRBL serial transport: probe and single-outstanding-ok streamer with realtime controls."""

from __future__ import annotations

import math
import re
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

import serial

# LBK-26: absolute ceiling (seconds) on the motion-aware ok-wait budget. The budget is
# derived from profile data (bed size / slowest feed); without a ceiling a large bed or a
# tiny `min_feed_mm_per_min` would turn the dead-board watchdog into a multi-minute wait.
MAX_QUEUED_MOTION_S = 30.0

# LBK-32: the in-wait deadline extension used to trigger on ANY position delta, so a head
# that merely ticked (or crept) held the ok-wait — and the beam — open forever. Motion is
# now positive evidence only when the head advances by at least MIN_PROGRESS_DISPLACEMENT_MM
# and at a sufficient rate.
#
# LBK-40: that rate is RELATIVE TO THE JOB'S OWN COMMANDED MOTION, not a fixed floor. A
# fixed 0.5 mm/s could not tell the two cases apart: a legitimate slow preset (F10..F27 =
# 0.167..0.45 mm/s, honoured as requested since LBK-34) moves slower than the floor by
# design, while the T1 Pro fork clamping `F0.001` to `FS 1.0` and crawling ~0.36 mm/s is
# far FASTER than the feed the job actually asked for. The expected rate of the motion
# being waited on is known from the streamer's MotionModel: the commanded feed of the
# laser-mode segment the head is executing (the head of its queued-motion FIFO, LBK-42),
# falling back to the modal F of the in-flight G1, / 60; the head is progressing when its
# observed rate is at least PROGRESS_FEED_FRACTION of that expected rate (with the
# LBK-32 jitter tolerance), clamped:
#
#   required_mm_s = max(MIN_PROGRESS_RATE_FLOOR_MM_S,
#                       min(MIN_PROGRESS_RATE_MM_S, commanded_feed_mm_s * 0.5))
#
# The ceiling (0.5 mm/s) keeps today's threshold for fast jobs — the relative rule only
# ever LOWERS the bar for a slow feed, never raises it above the old floor. The floor
# (0.05 mm/s = 3 mm/min) means an absurdly slow command (F0.001 -> ~1.7e-5 mm/s) is
# satisfied by any real movement — the MIN_PROGRESS_DISPLACEMENT_MM ("moved at all")
# test — while a head that is far SLOWER than commanded (commanded F300 = 5 mm/s,
# observed 0.3 mm/s) still fails the rate test and the no-motion timer runs.
PROGRESS_FEED_FRACTION = 0.5
# LBK-47: upper plausibility bound for feed-only evidence (no-position boards). A parked
# board reporting e.g. FS:300 on an F1 job is > 2x the commanded feed and is rejected.
FEED_PLAUSIBILITY_MAX_RATIO = 2.0
# Lowest required rate (mm/s): 0.05 mm/s = 3 mm/min. Below this a head is effectively
# stationary (a 1 mm move would take > 20 s), so it counts as no-motion even when the
# command was F0.001 — while the fork's clamped 0.363 mm/s move is far above it.
MIN_PROGRESS_RATE_FLOOR_MM_S = 0.05
# Ceiling on the required rate, and the fallback when the commanded feed is unknown (no
# MotionModel, or no F commanded yet): 0.5 mm/s = 30 mm/min, half the schema-default
# slowest feed (60 mm/min) and 3x the hard `min_feed_mm_per_min` floor.
MIN_PROGRESS_RATE_MM_S = 0.5
# The reported position is quantised to 0.001 mm: a move below a few counts is noise, and
# the measured rate gets a little slack for poll jitter / rounding around the threshold.
MIN_PROGRESS_DISPLACEMENT_MM = 0.005
PROGRESS_RATE_TOLERANCE = 0.9
# LBK-35: when the status report carries no position field at all (e.g. GRBL `$10` position
# bits off, or a fork that omits it) motion is UNKNOWN — never "not moving". The reported
# feed is then the only evidence, compared against the same relative threshold (or this
# absolute floor, 10 mm/min, when the commanded feed is unknown): a zero feed (parked
# head) still lets the rule trip.
MIN_PROGRESS_FEED_MM_PER_MIN = 10.0
# LBK-32: hard cap (seconds) on the TOTAL time the in-wait motion evidence can add to an
# ok-wait. The base wait is bounded by MAX_QUEUED_MOTION_S; this bounds the rest, so a
# controller that reports endless "motion" cannot hold the wait (and the beam) open
# forever. A head that really stops still hits the no-motion rule; a dead board hits the
# base budget or this cap.
MAX_SYNC_EXTENSION_S = 60.0

# LBK-33: a status report that cannot be parsed (`<Run|MPos:1.0,zzz,0.0|...>`, noise on
# the wire, a firmware quirk) used to raise ValueError out of the read loop and kill the
# stream worker, which then published the job as done/Idle (fail open). An unparseable
# report is now a failed sample: counted and skipped; this many in a row means the status
# channel is broken and the wait fails closed with a device error.
MAX_MALFORMED_STATUS = 3

_LINE_ENDING = "\n"
_BANNER_RE = re.compile(r"^Grbl\s+([0-9]+\.[0-9]+[a-z]?)")
_INFO_RE = re.compile(r"^\[([A-Za-z_]+):(.*)\]\s*$")
_SETTING_RE = re.compile(r"^\$(\d+)\s*=\s*(-?\d+(?:\.\d+)?)\s*$")
_ERROR_RE = re.compile(r"^error:(\d+)\s*$")
_ALARM_RE = re.compile(r"^ALARM:(\d+)\s*$")


class GrblError(RuntimeError):
    """Base error for the serial/GRBL layer."""


class GrblTimeout(GrblError):
    """A request did not receive the expected reply in time."""


class GrblDeviceError(GrblError):
    """The controller answered error:N / ALARM:N."""


class GrblWaitAbort(GrblError):
    """A watchdog rule tripped while waiting for the ok of a line with queued motion.

    `reason` is the same reason string the between-line watchdog uses (`laser_on_no_motion`),
    so the caller runs the identical intervention (feed hold -> M5 -> soft reset).
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class ProbeResult:
    port: str
    banner: str = ""
    version: str = ""
    producer: str = ""
    options: str = ""
    info: dict[str, str] = field(default_factory=dict)
    settings: dict[str, float] = field(default_factory=dict)
    status_raw: str = ""
    status: dict[str, Any] = field(default_factory=dict)
    boot_noise: list[str] = field(default_factory=list)
    ok: bool = False
    error: str = ""
    banner_source: str = ""  # "drain" | "nudge" | "soft_reset" | "" (live, bannerless)
    reset_used: bool = False  # probe had to send Ctrl-X to elicit the banner
    timings: dict[str, float] = field(default_factory=dict)

    @property
    def healthy(self) -> bool:
        # A live controller that answers $I/$$ is healthy even when it never emitted a
        # banner (some ESP32 GRBL forks only banner on reset).
        return self.ok and bool(self.settings) and bool(self.banner or self.version or self.producer)

    def to_dict(self) -> dict:
        d = {
            "port": self.port,
            "banner": self.banner,
            "version": self.version,
            "producer": self.producer,
            "options": self.options,
            "info": dict(self.info),
            "settings": dict(self.settings),
            "status_raw": self.status_raw,
            "status": dict(self.status),
            "boot_noise": list(self.boot_noise),
            "banner_source": self.banner_source,
            "reset_used": self.reset_used,
            "timings": dict(self.timings),
            "healthy": self.healthy,
            "ok": self.ok,
            "error": self.error,
        }
        return d


def is_paused_state(state: Any) -> bool:
    """True when GRBL reports a feed Hold or Door safety pause (head stopped)."""
    s = str(state or "")
    return s.startswith("Hold") or s.startswith("Door")


def parse_status(line: str) -> dict[str, Any]:
    """Parse `<Idle|WPos:1.000,2.000,0.000|FS:0,0|Pn:XYZ>` into a dict."""
    s = line.strip()
    if s.startswith("<"):
        s = s[1:]
    if s.endswith(">"):
        s = s[:-1]
    parts = s.split("|")
    out: dict[str, Any] = {
        "state": parts[0] if parts else "",
        "wpos": None,
        "wpos_source": None,
        "mpos": None,
        "fs": None,
        "feed": None,
        "spindle": None,
        "fields": {},
    }
    for part in parts[1:]:
        if ":" not in part:
            out["fields"][part] = None
            continue
        key, val = part.split(":", 1)
        if key == "WPos":
            out["wpos"] = [float(x) for x in val.split(",")]
            out["wpos_source"] = "status"
        elif key == "MPos":
            out["mpos"] = [float(x) for x in val.split(",")]
        elif key == "FS":
            f, sp = (val.split(",") + ["0"])[:2]
            out["fs"] = [float(f), float(sp)]
            out["feed"] = float(f)
            out["spindle"] = float(sp)
        else:
            out["fields"][key] = val
    if out["wpos"] is None and out["mpos"] is not None and "WCO" in out["fields"]:
        try:
            wco = [float(x) for x in str(out["fields"]["WCO"]).split(",")]
            if len(wco) >= len(out["mpos"]):
                out["wpos"] = [
                    round(m - w, 6) for m, w in zip(out["mpos"], wco, strict=False)
                ]
                out["wpos_source"] = "status"
        except ValueError:
            pass
    return out


def status_position(st: dict[str, Any]) -> tuple[float, ...] | None:
    """Reported head position (`WPos` or `MPos`) as a float tuple (LBK-32/35).

    Returns None when the report carries no position field at all — motion is then
    UNKNOWN, not "not moving".
    """
    raw = st.get("wpos") or st.get("mpos")
    if not raw:
        return None
    try:
        return tuple(float(v) for v in raw)
    except (TypeError, ValueError):
        return None


def status_feed_mm_per_min(st: dict[str, Any]) -> float | None:
    """Reported `FS` feed rate (mm/min), or None when the report has none."""
    feed = st.get("feed")
    if feed is None:
        return None
    try:
        return float(feed)
    except (TypeError, ValueError):
        return None


def _distance(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    n = min(len(a), len(b))
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(n)))


def required_rate_mm_s(
    expected_rate_mm_s: float | None = None,
    fallback_mm_s: float = MIN_PROGRESS_RATE_MM_S,
    *,
    floor_mm_s: float = MIN_PROGRESS_RATE_FLOOR_MM_S,
) -> float:
    """Minimum head speed (mm/s) that counts as progress (LBK-40).

    `max(floor_mm_s, min(0.5, expected_rate_mm_s * 0.5))` where `expected_rate_mm_s` is
    the speed of the motion being waited on (commanded feed / 60). The 0.5 mm/s ceiling
    keeps the LBK-32 bar for fast jobs (the relative rule only lowers it for a slow
    feed); the 0.05 mm/s floor (the default for position-derived rates) makes a head
    moving slower than that — effectively stationary — count as no-motion even for an
    F0.001 command. The feed-only evidence of a board with no position field passes
    `floor_mm_s=0.0`: there the reported feed is a ratio heuristic, so any reported feed
    at least half the commanded one counts. The absolute `fallback_mm_s` applies only
    when the expected rate is unknown (no MotionModel, or no feed commanded yet).
    """
    if expected_rate_mm_s is not None and expected_rate_mm_s > 0:
        scaled = float(expected_rate_mm_s) * PROGRESS_FEED_FRACTION
        return max(float(floor_mm_s), min(MIN_PROGRESS_RATE_MM_S, scaled))
    return float(fallback_mm_s)


class HeadProgress:
    """Meaningful-progress tracker for a beam-on head (LBK-32 / LBK-40).

    A sample is positive evidence of motion only when the head has advanced by more than
    the report's 0.001 mm quantisation (`MIN_PROGRESS_DISPLACEMENT_MM`, the "moved at
    all" epsilon) AND at a rate that is at least `PROGRESS_FEED_FRACTION` of the expected
    rate of the motion being waited on (the job's own commanded feed / 60). A single
    tick, an oscillation around a corner, or a head far slower than commanded is NOT
    progress — the caller's no-motion timer keeps running.

    Without an expected rate (no MotionModel, or no feed commanded yet) the absolute
    `min_rate_mm_s` fallback applies.
    """

    def __init__(
        self,
        min_rate_mm_s: float = MIN_PROGRESS_RATE_MM_S,
        expected_rate_mm_s: float | None = None,
    ) -> None:
        self.min_rate_mm_s = float(min_rate_mm_s)
        self.expected_rate_mm_s = None if expected_rate_mm_s is None else float(expected_rate_mm_s)
        self.anchor_pos: tuple[float, ...] | None = None
        self.anchor_at: float | None = None
        # last sample's measured rate / required rate (diagnostics, watchdog audit)
        self.last_rate_mm_s: float | None = None
        self.last_required_rate_mm_s: float | None = None

    def required_rate_mm_s(self, expected_rate_mm_s: float | None = None) -> float:
        """Required rate for the next sample (instance expected rate by default)."""
        expected = self.expected_rate_mm_s if expected_rate_mm_s is None else expected_rate_mm_s
        return required_rate_mm_s(expected, self.min_rate_mm_s)

    def note(
        self,
        pos: tuple[float, ...] | None,
        now: float,
        expected_rate_mm_s: float | None = None,
    ) -> bool:
        """Feed one position sample; True only for meaningful progress."""
        if pos is None:
            return False
        if self.anchor_pos is None or self.anchor_at is None:
            # first sample is the baseline, not evidence of motion on its own
            self.anchor_pos, self.anchor_at = pos, now
            self.last_rate_mm_s = None
            self.last_required_rate_mm_s = None
            return False
        dt = now - self.anchor_at
        if dt <= 0:
            return False
        d = _distance(self.anchor_pos, pos)
        required = self.required_rate_mm_s(expected_rate_mm_s)
        self.last_rate_mm_s = d / dt
        self.last_required_rate_mm_s = required * PROGRESS_RATE_TOLERANCE
        if d < MIN_PROGRESS_DISPLACEMENT_MM:
            return False
        if d / dt < self.last_required_rate_mm_s:
            return False
        self.anchor_pos, self.anchor_at = pos, now
        return True


def evaluate_status_motion(
    st: dict[str, Any],
    progress: HeadProgress,
    now: float,
    expected_rate_mm_s: float | None = None,
) -> tuple[bool, str, float, float | None]:
    """Evaluate whether one parsed status sample is positive evidence of head motion.

    Returns ``(moved, basis, required_rate_mm_s, observed_rate_mm_s)`` so callers
    (like the watchdog audit) share the exact threshold and observation used by the
    motion rule without duplicating constants.

    LBK-32: with a position field, only meaningful progress counts (HeadProgress).
    LBK-35: without a position field the sample is *unknown*, not "not moving": the
    reported feed is used as the available evidence (a parked head reports feed 0).
    LBK-40: both tests are relative to the expected rate of the motion being waited on
    when it is known; the reported feed (mm/min -> mm/s) is compared the same way.
    """
    pos = status_position(st)
    if pos is None:
        # feed-only evidence: a ratio heuristic (no position to measure a rate from), so
        # no floor — any reported feed at least half the commanded one counts, provided
        # it is plausible against the commanded feed (<= 2x expected, LBK-47).
        required = required_rate_mm_s(
            expected_rate_mm_s, MIN_PROGRESS_FEED_MM_PER_MIN / 60.0, floor_mm_s=0.0
        )
        feed = status_feed_mm_per_min(st)
        if feed is None:
            return False, "feed", required, None
        rate = feed / 60.0
        if rate < required:
            return False, "feed", required, rate
        if expected_rate_mm_s is not None and expected_rate_mm_s > 0:
            plausible_max = max(
                expected_rate_mm_s * FEED_PLAUSIBILITY_MAX_RATIO,
                MIN_PROGRESS_RATE_FLOOR_MM_S,
            )
            if rate > plausible_max:
                return False, "feed", required, rate
        return True, "feed", required, rate
    moved = progress.note(pos, now, expected_rate_mm_s=expected_rate_mm_s)
    required = progress.required_rate_mm_s(expected_rate_mm_s) * PROGRESS_RATE_TOLERANCE
    observed = progress.last_rate_mm_s
    return moved, "position", required, observed


def status_shows_motion(
    st: dict[str, Any],
    progress: HeadProgress,
    now: float,
    expected_rate_mm_s: float | None = None,
) -> bool:
    """True when one parsed status sample is positive evidence of head motion."""
    moved, _basis, _required, _observed = evaluate_status_motion(
        st, progress, now, expected_rate_mm_s=expected_rate_mm_s
    )
    return moved


def classify_line(line: str) -> tuple[str, str]:
    """Classify one GRBL output line → (kind, payload)."""
    s = line.strip()
    if not s:
        return "blank", s
    if s == "ok":
        return "ok", s
    m = _ERROR_RE.match(s)
    if m:
        return "error", m.group(1)
    m = _ALARM_RE.match(s)
    if m:
        return "alarm", m.group(1)
    if s.startswith("<") and s.endswith(">"):
        return "status", s
    m = _BANNER_RE.match(s)
    if m:
        return "banner", s
    if s.startswith("[") and s.endswith("]"):
        return "info", s
    return "other", s


def parse_banner(line: str) -> str:
    m = _BANNER_RE.match(line.strip())
    return f"Grbl {m.group(1)}" if m else ""


def _default_factory(port: str, baudrate: int, timeout: float) -> Any:
    return serial.Serial(port=port, baudrate=baudrate, timeout=timeout)


def _read_line(conn: Any) -> str:
    raw = conn.readline()
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip()
    return str(raw).strip()


def _read_until(
    conn: Any,
    wanted: Callable[[str], bool],
    timeout: float,
    sink: list[str] | None = None,
    stop_on_error: bool = True,
) -> tuple[bool, str]:
    """Read lines until wanted(line) is true or timeout. Returns (found, last/trigger line)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = _read_line(conn)
        if not line:
            time.sleep(0.01)
            continue
        if sink is not None:
            sink.append(line)
        if wanted(line):
            return True, line
        if stop_on_error:
            kind, payload = classify_line(line)
            if kind in ("error", "alarm"):
                return False, line
    return False, ""


def probe(
    port: str,
    baud: int = 115200,
    timeout: float = 2.0,
    settle: float = 1.5,
    serial_factory: Callable[..., Any] | None = None,
) -> ProbeResult:
    """Open the port, drain boot noise, elicit a banner if needed, then query $I / $$ / ?

    NOT read-only: the probe may send one Ctrl-X (0x18) soft reset, so it is
    state-mutating. Reset-on-open is not universal: on the Hanboost T1 Pro (CH340 + ESP32
    GRBL 1.1h fork) opening the port with pyserial defaults (DTR/RTS asserted) emits
    nothing. So the probe drains `settle` seconds for boards that do reset on open, nudges
    with a blank line, and if no banner answers sends Ctrl-X (0x18) to elicit one — which
    clears the controller's position reference (the daemon refuses this while a job runs
    or on the port it owns and clears `_homed` when a reset was sent). A live controller
    that still answers `$I`/`$$` is accepted bannerless. `banner_source`, `reset_used` and
    `timings` report what the board actually needed.
    """
    factory = serial_factory or _default_factory
    result = ProbeResult(port=port)
    noise: list[str] = []
    t0 = time.monotonic()
    first_response: float | None = None
    try:
        conn = factory(port=port, baudrate=baud, timeout=0.1)
    except Exception as e:  # serial.SerialException and friends
        result.error = f"open failed: {e}"
        return result
    try:

        def write_line(text: str) -> None:
            conn.write((text + _LINE_ENDING).encode("ascii"))
            conn.flush()

        def mark(line: str) -> None:
            nonlocal first_response
            if line and first_response is None:
                first_response = time.monotonic() - t0
        # 1. Drain whatever the board emits on open (boards that reset on open).
        drained: list[str] = []
        deadline = time.monotonic() + settle
        while time.monotonic() < deadline:
            line = _read_line(conn)
            if line:
                mark(line)
                drained.append(line)
                noise.append(line)
            else:
                time.sleep(0.01)
        result.timings["settle_s"] = round(settle, 3)
        result.timings["drain_s"] = round(time.monotonic() - t0, 3)

        banner_line = next((ln for ln in drained if parse_banner(ln)), "")
        source = "drain" if banner_line else ""

        # 2. Nudge with an LF: a board that resets on open or welcomes on a blank line
        #    answers with its banner; a quiet running board answers `ok` only.
        if not banner_line:
            write_line("")
            found, line = _read_until(
                conn,
                lambda ln: bool(parse_banner(ln)),
                min(timeout, 0.5),
                sink=noise,
                stop_on_error=False,
            )
            if noise:
                mark(noise[-1])
            if found:
                banner_line, source = line, "nudge"

        # 3. Still no banner: elicit one with a Ctrl-X soft reset (bounded).
        if not banner_line:
            conn.write(b"\x18")
            conn.flush()
            result.reset_used = True
            found, line = _read_until(
                conn,
                lambda ln: bool(parse_banner(ln)),
                timeout,
                sink=noise,
                stop_on_error=False,
            )
            if noise:
                mark(noise[-1])
            if found:
                banner_line, source = line, "soft_reset"

        if banner_line:
            result.banner = parse_banner(banner_line)
            result.banner_source = source
        result.timings["banner_s"] = round(time.monotonic() - t0, 3)

        # Drain any trailing ok/banner lines already queued after the banner.
        while _read_line(conn):
            pass

        # $I → [KEY:VALUE]... ok (ignore stray ok / boot [MSG:...] before informative info lines)
        write_line("$I")
        info_lines: list[str] = []

        def _has_informative_info() -> bool:
            for x in info_lines:
                m = _INFO_RE.match(x.strip())
                if m and m.group(1).upper() in ("VER", "OPT", "PRODUCER"):
                    return True
            return False

        found, line = _read_until(
            conn,
            lambda ln: ln.strip() == "ok" and _has_informative_info(),
            timeout,
            sink=info_lines,
        )
        if info_lines:
            mark(info_lines[-1])
        if not found:
            result.boot_noise = noise
            result.timings["total_s"] = round(time.monotonic() - t0, 3)
            result.error = (
                f"no GRBL banner or $I reply within timeout: {line or 'timeout'}"
                if not result.banner
                else f"$I failed: {line or 'timeout'}"
            )
            return result
        for ln in info_lines:
            m = _INFO_RE.match(ln.strip())
            if m:
                result.info[m.group(1).upper()] = m.group(2)
        result.version = result.info.get("VER", "")
        result.producer = result.info.get("PRODUCER", "")
        result.options = result.info.get("OPT", "")

        # $$ → $n=value lines ... ok (ignore a stray ok before any setting line)
        write_line("$$")
        setting_lines: list[str] = []
        found, line = _read_until(
            conn,
            lambda ln: ln.strip() == "ok"
            and any(_SETTING_RE.match(x.strip()) for x in setting_lines),
            timeout,
            sink=setting_lines,
        )
        if not found:
            result.error = f"$$ failed: {line or 'timeout'}"
            result.boot_noise = noise
            result.timings["total_s"] = round(time.monotonic() - t0, 3)
            return result
        for ln in setting_lines:
            m = _SETTING_RE.match(ln.strip())
            if m:
                key, val = m.group(1), m.group(2)
                result.settings[key] = int(val) if "." not in val else float(val)

        # ? → <State|...>
        conn.write(b"?")
        conn.flush()
        found, line = _read_until(
            conn,
            lambda ln: ln.strip().startswith("<") and ln.strip().endswith(">"),
            timeout,
            sink=None,
            stop_on_error=False,
        )
        if found:
            result.status_raw = line.strip()
            try:
                result.status = parse_status(line)
            except (TypeError, ValueError):
                # LBK-33: a garbled `?` reply must not fail the whole probe
                result.status = {}

        result.boot_noise = noise
        result.timings["total_s"] = round(time.monotonic() - t0, 3)
        if first_response is not None:
            result.timings["first_response_s"] = round(first_response, 3)
        result.ok = True
        return result
    except Exception as e:
        result.boot_noise = noise
        result.timings["total_s"] = round(time.monotonic() - t0, 3)
        result.error = f"probe failed: {e}"
        return result
    finally:
        try:
            conn.close()
        except Exception:
            pass


_WORD_RE = re.compile(r"([A-Z])(-?\d+(?:\.\d+)?)")


class MotionModel:
    """Open-loop estimate of GRBL planner occupancy from the G-code that was sent.

    In laser mode (`$32=1`) GRBL withholds the `ok` for planner-synced lines — spindle
    on/off (`M3`/`M4`/`M5`), `S` changes and motion-mode switches (`G0` <-> `G1`) while
    the beam is on — until the planner buffer is empty (`spindle_sync()` calls
    `protocol_buffer_synchronize()`). A sync line's ack latency is therefore the
    remaining execution time of the motion already queued, not serial latency.

    `backlog_s` is that remaining execution time, estimated from the G-code geometry
    (modal X/Y position) and the feed, and drained with the wall clock. It is capped at
    `max_queued_s` (bed traversal at the slowest relevant feed), and that cap is itself
    clamped to `MAX_QUEUED_MOTION_S` (LBK-26) so a dead board always times out within an
    absolute bounded wait regardless of profile data.
    """

    def __init__(
        self,
        *,
        rapid_feed_mm_per_min: float = 1000.0,
        max_queued_s: float = 60.0,
    ):
        self.rapid_feed_mm_per_min = float(rapid_feed_mm_per_min)
        # an absolute ceiling no profile/job config can push past (LBK-26)
        self.max_queued_s = min(float(max_queued_s), MAX_QUEUED_MOTION_S)
        self.backlog_s = 0.0
        self._at: float | None = None
        # LBK-40: uncapped total commanded motion time (s) of everything noted since the
        # last reset — sizes the sync-wait extension cap so a long slow line is not
        # truncated while its head is really advancing (see job_motion_time_s).
        self.total_motion_s = 0.0
        # LBK-40 / LBK-42: the commanded feed of every laser-mode (G1) segment still
        # queued, in execution order: `(segment duration s, feed mm/min)`. The yardstick
        # for "is the head moving" is the feed of the segment the head is executing NOW —
        # the head of this FIFO — popped as `_drain` consumes its time. (LBK-40 took the
        # min over the whole backlog, so one slow G1 segment lowered the bar for every
        # later fast segment until the planner fully drained.) Cleared only on reset()
        # (not when the capped `backlog_s` drains to zero).
        self._queued_segments: deque[tuple[float, float]] = deque()
        self.pos: tuple[float, float] = (0.0, 0.0)
        self.feed_mm_per_min: float | None = None
        self.motion_mode = "G0"  # GRBL's power-on modal state
        self.spindle_on = False

    # --- time accounting ---
    def _drain(self, now: float, *, advance: bool = True) -> None:
        if self._at is None:
            self._at = now
            return
        if now <= self._at:
            return
        if advance:
            dt = now - self._at
            self.backlog_s = max(0.0, self.backlog_s - dt)
            self._advance_queue(dt)
        self._at = now

    def _advance_queue(self, dt: float) -> None:
        """Consume `dt` seconds of queued motion: pop finished segments (LBK-42)."""
        while dt > 0.0 and self._queued_segments:
            seg_s, feed = self._queued_segments[0]
            if seg_s <= dt:
                dt -= seg_s
                self._queued_segments.popleft()
            else:
                self._queued_segments[0] = (seg_s - dt, feed)
                dt = 0.0

    def remaining(self, now: float | None = None) -> float:
        """Estimated queued motion still to execute (seconds, capped)."""
        self._drain(time.monotonic() if now is None else now)
        return min(self.backlog_s, self.max_queued_s)

    def expected_feed_mm_per_min(
        self, now: float | None = None, *, advance: bool = True
    ) -> float | None:
        """Expected feed (mm/min) of the motion a wait is draining (LBK-40 / LBK-42 / LBK-46).

        The commanded feed of the laser-mode (G1) segment the head is executing now —
        the head of the queued-motion FIFO — so the yardstick follows the segment at the
        head of the planner, not the slowest segment somewhere behind it. A fast `F` line
        sent while a slow segment is still executing does not demand fast motion, and a
        slow segment queued behind a fast one no longer lowers the bar for the fast move
        (nor for the rest of the drain window). When nothing is queued the modal `F` of
        the in-flight G1 applies. None when there is no commanded feed to compare against
        — G1 with no `F` word yet, or a lone G0: the reported `FS` of a rapid is the modal
        feed setting rather than the rapid rate, so demanding rapid speed there would
        misjudge a healthy head, and the caller's absolute fallback rate covers it.

        When `now` is given, advances the FIFO by wall time first (unless `advance=False`,
        e.g. during a controller feed Hold) so a planner-synced wait spanning a feed
        change (fast->slow or slow->fast) judges the head against the segment it is
        executing at judgment time (LBK-46 / LBK-49).
        """
        if now is not None:
            self._drain(now, advance=advance)
        if self._queued_segments:
            return self._queued_segments[0][1]
        if self.motion_mode == "G0":
            return None
        return self.feed_mm_per_min

    def reset(self) -> None:
        """Soft reset / homing: planner emptied, GRBL modal state back to defaults."""
        self.backlog_s = 0.0
        self._at = None
        self.total_motion_s = 0.0
        self._queued_segments.clear()
        self.pos = (0.0, 0.0)
        self.feed_mm_per_min = None
        self.motion_mode = "G0"
        self.spindle_on = False

    # --- G-code accounting ---
    def note(self, line: str, now: float | None = None) -> bool:
        """Account one outbound line; return True when its `ok` is planner-synced."""
        if now is None:
            now = time.monotonic()
        self._drain(now)
        s = line.strip().upper()
        if not s or s.startswith((";", "(")):
            return False
        if s.startswith("$"):
            # $H homes and empties the planner; other $-commands are not modal G-code
            if s.split()[0] == "$H":
                self.reset()
            return False
        words = _WORD_RE.findall(s)
        if not words:
            return False
        codes = {letter: [] for letter in "GMXYFS"}
        for letter, value in words:
            if letter in codes:
                codes[letter].append(float(value))

        sync = False
        # M3/M4/M5: spindle state changes are always synced (even in laser mode)
        for m in codes["M"]:
            if m in (3.0, 4.0):
                self.spindle_on = True
                sync = True
            elif m == 5.0:
                self.spindle_on = False
                sync = True
        # S word: a spindle-speed change is synced when the spindle is on or turned on
        if codes["S"] and (self.spindle_on or any(m in (3.0, 4.0) for m in codes["M"])):
            sync = True

        g_codes = {int(g) for g in codes["G"] if float(g).is_integer()}
        mode: str | None = None
        if 0 in g_codes:
            mode = "G0"
        if 1 in g_codes:
            mode = "G1"
        if mode is not None:
            # switching between G0 and G1 with the beam on forces a laser-mode sync
            if mode != self.motion_mode and self.spindle_on:
                sync = True
            self.motion_mode = mode

        if codes["F"]:
            self.feed_mm_per_min = codes["F"][-1]

        if codes["X"] or codes["Y"]:
            x, y = self.pos
            if codes["X"]:
                x = codes["X"][-1]
            if codes["Y"]:
                y = codes["Y"][-1]
            dist = math.hypot(x - self.pos[0], y - self.pos[1])
            self.pos = (x, y)
            if self.motion_mode == "G0":
                feed = self.rapid_feed_mm_per_min
            else:
                feed = self.feed_mm_per_min or 0.0
            if dist > 0 and feed > 0:
                seg_s = dist * 60.0 / feed
                self.total_motion_s += seg_s
                self.backlog_s = min(self.max_queued_s, self.backlog_s + seg_s)
                if self.motion_mode == "G1":
                    # LBK-42: queue the segment's own feed; the yardstick is the head of
                    # this FIFO (the segment the head is executing), not the backlog min
                    self._queued_segments.append((seg_s, feed))
        return sync


class GrblStreamer:
    """Line streamer with single-outstanding-`ok` flow control and realtime controls."""

    def __init__(
        self,
        conn: Any,
        timeout: float = 2.0,
        line_ending: str = _LINE_ENDING,
        *,
        planner_sync: bool = True,
        rapid_feed_mm_per_min: float = 1000.0,
        max_queued_motion_s: float = 60.0,
        sync_margin_s: float = 1.0,
        abort_grace_s: float = 1.5,
        sync_poll_s: float = 0.25,
        max_sync_extension_s: float = MAX_SYNC_EXTENSION_S,
        min_progress_mm_s: float = MIN_PROGRESS_RATE_MM_S,
        offset_query_timeout_s: float = 1.0,
    ):
        self.conn = conn
        self.timeout = timeout
        self.offset_query_timeout_s = max(0.05, float(offset_query_timeout_s))
        self.line_ending = line_ending
        self.last_status: dict[str, Any] | None = None
        self._last_wco: list[float] | None = None
        self._last_wco_source: str | None = None
        self._wco_queried: bool = False
        self._stream_desynced: bool = False
        self.messages: list[str] = []
        self.sync_margin_s = float(sync_margin_s)
        self.abort_grace_s = float(abort_grace_s)
        # LBK-27: how often the extended (motion-aware) ok-wait polls `?` to keep the
        # beam-on/no-motion rule alive while it waits for an `ok` whose motion is queued
        self.sync_poll_s = float(sync_poll_s)
        # LBK-32: total extension cap + the rate that counts as real head motion.
        # LBK-43: the configured base cap is kept apart from the per-job derived cap
        # (`max_sync_extension_s`), so a big job's cap cannot ratchet for later jobs on
        # the same attachment. Setting `max_sync_extension_s` configures the base.
        self._base_sync_extension_s = max(0.0, float(max_sync_extension_s))
        self._max_sync_extension_s = self._base_sync_extension_s
        # LBK-48 / D6-5: cumulative extension budget spent across the current job
        self._job_extension_used_s = 0.0
        self.min_progress_mm_s = float(min_progress_mm_s)
        # LBK-33: unparseable status reports seen (total) / in a row (current streak)
        self.malformed_status = 0
        self._malformed_run = 0
        self.motion: MotionModel | None = (
            MotionModel(
                rapid_feed_mm_per_min=rapid_feed_mm_per_min,
                max_queued_s=max_queued_motion_s,
            )
            if planner_sync
            else None
        )
        self._reset_generation = 0
        self._reset_at: float | None = None

    # --- low level ---
    @property
    def reset_generation(self) -> int:
        """Monotonic counter incremented on every abort / signal soft reset."""
        return self._reset_generation

    @property
    def stream_desynced(self) -> bool:
        """True when an offset query timed out without a late ack being drained."""
        return self._stream_desynced

    def _rx_bytes_waiting(self) -> int | None:
        # D13-3: in_waiting is intentionally not exception-guarded; a raising driver fails closed at the daemon boundary (RpcError).
        waiting = getattr(self.conn, "in_waiting", None)
        if waiting is None:
            return None
        try:
            return int(waiting)
        except (TypeError, ValueError):
            return None

    def _drain_stale_rx(self) -> bool:
        """Drain any already-buffered lines before writing a new command.

        Returns True if a stale ack (`ok`/`error`/`alarm`) was drained.
        """
        saw_ack = False
        while True:
            # D13-4: microsecond check-then-write race if a late reply arrives right after
            # in_waiting == 0; safe because send, frame, home, and set_profile are all gated by _stream_desynced.
            if self._rx_bytes_waiting() == 0:
                break
            ln = self._read_line()
            if not ln:
                break
            kind, _ = classify_line(ln)
            if kind in ("ok", "error", "alarm"):
                saw_ack = True
                self._stream_desynced = False
            elif kind == "status":
                try:
                    st = parse_status(ln)
                except (TypeError, ValueError):
                    continue
                self._apply_wco(st, query_if_missing=False)
                self.last_status = st
        return saw_ack

    def _resync_after_timeout(self, wait_s: float) -> bool:
        """Wait briefly for a late `ok`/`error`/`alarm` after a query timeout and drain."""
        deadline = time.monotonic() + max(0.0, wait_s)
        saw_ack = self._drain_stale_rx()
        while not saw_ack and time.monotonic() < deadline:
            # D13-4: same microsecond in_waiting == 0 window; _stream_desynced remains True if missed.
            if self._rx_bytes_waiting() == 0:
                time.sleep(0.005)
                continue
            ln = self._read_line()
            if not ln:
                time.sleep(0.005)
                continue
            kind, _ = classify_line(ln)
            if kind in ("ok", "error", "alarm"):
                saw_ack = True
                break
            if kind == "status":
                try:
                    st = parse_status(ln)
                except (TypeError, ValueError):
                    continue
                self._apply_wco(st, query_if_missing=False)
                self.last_status = st
        if saw_ack:
            self._drain_stale_rx()
            self._stream_desynced = False
            return True
        self._stream_desynced = True
        return False

    def try_restore_sync(self) -> bool:
        """Attempt to restore stream sync by draining any late ack now in the buffer."""
        if not self._stream_desynced:
            return True
        self._drain_stale_rx()
        return not self._stream_desynced

    @property
    def max_sync_extension_s(self) -> float:
        """Total extension cap (s) of the ok-wait currently applied (LBK-32 / LBK-43)."""
        return self._max_sync_extension_s

    @max_sync_extension_s.setter
    def max_sync_extension_s(self, value: float) -> None:
        # A configured cap is the BASE: the per-job cap is derived from it anew for every
        # job (`apply_sync_extension_cap`), never from a previously derived value.
        base = max(0.0, float(value))
        self._base_sync_extension_s = base
        self._max_sync_extension_s = base
        self._job_extension_used_s = 0.0

    @property
    def base_sync_extension_s(self) -> float:
        """The configured (base) extension cap the per-job cap is derived from (LBK-43)."""
        return self._base_sync_extension_s

    def apply_sync_extension_cap(self, cap_s: float) -> float:
        """Apply a per-job derived extension cap: `max(configured base, cap_s)` (LBK-43).

        The base is never overwritten by the derived value, so a big job's cap cannot
        raise the cap of a later job on the same attachment (re-attach creates a new
        streamer and a fresh base).
        """
        self._max_sync_extension_s = max(self._base_sync_extension_s, float(cap_s))
        self._job_extension_used_s = 0.0
        return self._max_sync_extension_s

    def expected_rate_mm_s(
        self, now: float | None = None, *, hold: bool = False
    ) -> float | None:
        """Expected head speed (mm/s) of the motion being waited on, or None (LBK-40/42/46).

        The commanded feed of the segment the head is executing (MotionModel head of the
        queued-motion FIFO, modal F of the in-flight G1 as fallback) converted to mm/s;
        advances the FIFO to `now` (default current monotonic time) unless `hold=True`
        (controller in feed Hold) so a planner-synced wait spanning a feed change tracks
        the segment executing at judgment time.
        """
        if self.motion is None:
            return None
        feed = self.motion.expected_feed_mm_per_min(
            time.monotonic() if now is None else now, advance=not hold
        )
        if feed is None or feed <= 0:
            return None
        return feed / 60.0

    def _write(self, data: bytes) -> None:
        self.conn.write(data)
        self.conn.flush()

    def _read_line(self) -> str:
        return _read_line(self.conn)

    def send_line(
        self,
        line: str,
        *,
        allow_sync_wait: bool = True,
        status_observer: Callable[[dict[str, Any]], str | None] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send one line and wait for ok/error/ALARM. Raises GrblDeviceError/GrblTimeout.

        The ok-wait is motion-aware: a laser-mode planner-synced line (`M3`/`M4`/`M5`,
        S change, G0<->G1 switch with the beam on) is acknowledged only once the planner
        has drained, so its wait adds the estimated queued motion time to the base
        timeout. LBK-45 / D5-7: the same extended wait applies to ANY line that still has
        queued motion behind it — GRBL withholds the `ok` of a line its 16-block planner
        cannot buffer yet, so a slow vector job of consecutive G1 lines whose blocks are
        longer than `stream_timeout` would otherwise time out on a healthy burn; the
        planner-synced case is the subset whose `ok` is always withheld until the planner
        empties. `allow_sync_wait=False` keeps the flat timeout (safety interventions).

        LBK-27: during the extended wait the streamer polls `?` every `sync_poll_s` and
        parses the `<...>` reports interleaved with the still-withheld `ok`. This loop is
        the only reader of the port for the whole call, so the poll cannot race the `ok`
        reader. Every status sample goes to `status_observer` (the daemon's beam-on /
        no-motion rule): a non-empty return raises `GrblWaitAbort(reason)` immediately
        instead of waiting out the ok-timeout. The deadline is extended only on
        *meaningful* motion evidence (LBK-32: the head advances at least
        `min_progress_mm_s` since the last progress anchor — a tick or a crawl does not
        count; LBK-40: the required rate is `PROGRESS_FEED_FRACTION` of the expected
        rate of the motion being waited on, i.e. the job's own commanded feed / 60, with
        the absolute `min_progress_mm_s` only as a fallback when that feed is unknown)
        and never past `max_sync_extension_s` of total extension, so a slow job is
        not cut off but a silent, parked or creeping board still times out within the
        bound. LBK-47: feed-only evidence (a report with no position field) is a ratio
        heuristic, so it must fall within the plausibility band (`0.5x` to `max(2x, 0.05 mm/s)`
        of commanded feed) to use the job-scaled cap; when the commanded feed is unknown
        it stays bounded by the configured base cap (`base_sync_extension_s`, 60 s by
        default). An abort clamp never extends it.
        """
        line = line.strip()
        if not line:
            return {"line": line, "ok": True, "status": "blank", "messages": []}
        now = time.monotonic()
        # LBK-40 / D4-7: the malformed-status streak is per wait — three isolated garbled
        # reports spread across three different waits are not "three in a row"
        self._malformed_run = 0
        sync = self.motion is not None and self.motion.note(line, now)
        extra = 0.0
        if allow_sync_wait and self.motion is not None:
            # LBK-45 / D5-7: motion-aware for any line whose motion is still queued, not
            # only for planner-synced ones — GRBL withholds the ok of a line it cannot
            # buffer yet (full 16-block planner), so a slow vector job of consecutive G1
            # lines with blocks longer than stream_timeout would otherwise time out on a
            # healthy burn. A planner-synced line is the subset whose ok always waits for
            # the whole planner to drain (extra = margin even with nothing queued).
            queued = self.motion.remaining(now)
            if sync or queued > 0.0:
                extra = queued + self.sync_margin_s
        self._drain_stale_rx()
        self._write((line + self.line_ending).encode("ascii"))
        eff_timeout = self.timeout if timeout is None else max(0.01, float(timeout))
        start = time.monotonic()
        deadline = start + eff_timeout + extra
        reset_gen = self._reset_generation
        messages: list[str] = []
        # Poll `?` only inside an extended (motion-aware) wait and only when the caller
        # gave us an observer: flat waits and safety interventions never poll. LBK-45:
        # "extended" now covers any line with queued motion, so the beam-on/no-motion
        # rule also guards a slow vector line whose ok is withheld by a full planner.
        poll_s = self.sync_poll_s if (status_observer is not None and extra > 0.0) else 0.0
        next_poll: float | None = (time.monotonic() + poll_s) if poll_s > 0.0 else None
        # LBK-32 / LBK-48 (D6-5): hard ceiling on the total wait when motion evidence keeps
        # extending it, bounded by the remaining per-job extension budget.
        initial_deadline = deadline
        remaining_budget = max(0.0, self._max_sync_extension_s - self._job_extension_used_s)
        hard_deadline = deadline + remaining_budget if poll_s > 0.0 else deadline
        # LBK-44 / D5-4: ceiling for feed-only evidence (no position field in the report).
        # That evidence is a ratio heuristic, not measured head motion, so the job-scaled
        # cap is NOT applied to it: the configured base cap bounds it instead.
        feed_only_deadline = deadline + self.base_sync_extension_s
        tracker = HeadProgress(self.min_progress_mm_s)
        clamped = False
        try:
            while time.monotonic() < deadline:
                if self._reset_generation != reset_gen and self._reset_at is not None:
                    # an abort or a watchdog soft reset lands while we wait (LBK-21 / LBK-31a):
                    # only allow a short grace for the reset's own `ok`, then give the caller
                    # a bounded timeout instead of holding the worker to the motion budget
                    deadline = min(deadline, self._reset_at + self.abort_grace_s)
                    hard_deadline = min(hard_deadline, deadline)
                    reset_gen = self._reset_generation
                    clamped = True
                    next_poll = None
                if next_poll is not None and time.monotonic() >= next_poll:
                    next_poll = time.monotonic() + poll_s
                    try:
                        self._write(b"?")
                    except OSError:
                        next_poll = None
                ln = self._read_line()
                if not ln:
                    time.sleep(0.005)
                    continue
                kind, payload = classify_line(ln)
                if kind == "ok":
                    return {"line": line, "ok": True, "status": "ok", "messages": messages}
                if kind == "error":
                    raise GrblDeviceError(f"{line!r} -> error:{payload}")
                if kind == "alarm":
                    raise GrblDeviceError(f"{line!r} -> ALARM:{payload}")
                if kind == "status":
                    try:
                        st = parse_status(ln)
                    except (TypeError, ValueError) as e:
                        # LBK-33: a garbled report is a failed sample — never let the parse
                        # error escape the read loop and kill the stream worker. A run of
                        # them means the status channel itself is broken: fail closed.
                        self.malformed_status += 1
                        self._malformed_run += 1
                        self.messages.append(ln)
                        if self._malformed_run >= MAX_MALFORMED_STATUS:
                            raise GrblDeviceError(
                                f"{line!r} -> unparseable status report {ln!r}: {e}"
                            ) from e
                        continue
                    self._malformed_run = 0
                    self._apply_wco(st, query_if_missing=False)
                    self.last_status = st
                    now = time.monotonic()
                    hold = is_paused_state(st.get("state"))
                    expected = self.expected_rate_mm_s(now, hold=hold)
                    # LBK-40 / LBK-46: judge progress against the segment executing at `now`
                    if status_shows_motion(
                        st, tracker, now, expected_rate_mm_s=expected
                    ) and not clamped and poll_s > 0.0:
                        # meaningful motion: the planner is really executing, so a legitimate
                        # slow move may outlast the queued-motion budget — capped in total by
                        # hard_deadline (LBK-32). Plausible feed-only evidence keeps the
                        # job-scaled cap (LBK-47); unknown-feed feed-only evidence stays
                        # bounded by the base cap alone (LBK-44 / D5-4).
                        ceiling = hard_deadline
                        if status_position(st) is None and (expected is None or expected <= 0):
                            ceiling = min(ceiling, feed_only_deadline)
                        deadline = min(
                            max(deadline, now + self.timeout + self.sync_margin_s), ceiling
                        )
                    if status_observer is not None:
                        reason = status_observer(st)
                        if reason:
                            raise GrblWaitAbort(reason)
                    continue
                if kind == "info":
                    self.messages.append(ln)
                    messages.append(ln)
                elif kind == "banner":
                    continue
                else:
                    messages.append(ln)
            raise GrblTimeout(f"no ok for {line!r} within {eff_timeout + extra:.1f}s")
        finally:
            if deadline > initial_deadline:
                self._job_extension_used_s += max(
                    0.0, min(time.monotonic(), deadline) - initial_deadline
                )

    def stream(
        self,
        lines: Iterable[str],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield per-line results; line N+1 is only sent after line N's ok."""
        items = list(lines)
        for i, line in enumerate(items):
            res = self.send_line(line)
            if on_progress:
                on_progress(i + 1, len(items))
            yield res

    @staticmethod
    def _parse_active_wcs(messages: list[str]) -> str:
        """Extract active work coordinate system (G54..G59) from `$G` `[GC:...]` output."""
        for msg in messages:
            m = _INFO_RE.match(msg.strip())
            if m and m.group(1).upper() == "GC":
                for tok in m.group(2).upper().split():
                    if tok in ("G54", "G55", "G56", "G57", "G58", "G59"):
                        return tok
        return "G54"

    @staticmethod
    def _parse_work_offset(
        messages: list[str], wcs: str, axis_count: int
    ) -> list[float] | None:
        """Extract `wcs` (+ `G92` if present) offset vector from `$#` output."""
        wcs_vals: list[float] | None = None
        g92_vals: list[float] | None = None
        for msg in messages:
            s = msg.strip()
            if not (s.startswith("[") and s.endswith("]") and ":" in s):
                continue
            key, val = s[1:-1].split(":", 1)
            key = key.strip().upper()
            if key == wcs:
                try:
                    wcs_vals = [float(x) for x in val.split(",")]
                except ValueError:
                    pass
            elif key == "G92":
                try:
                    g92_vals = [float(x) for x in val.split(",")]
                except ValueError:
                    pass
        if wcs_vals is None or len(wcs_vals) < axis_count:
            return None
        if g92_vals is not None:
            return [
                round(wcs_vals[i] + (g92_vals[i] if i < len(g92_vals) else 0.0), 6)
                for i in range(len(wcs_vals))
            ]
        return wcs_vals

    def _resolve_wco_from_controller(self, axis_count: int) -> tuple[list[float], str]:
        """Query `$G` + `$#` once per attachment to learn WCO when `$10=1` omits `WCO:`."""
        self._wco_queried = True
        fallback = [0.0] * axis_count
        q_timeout = min(self.timeout, self.offset_query_timeout_s)
        resync_wait = min(self.timeout, 0.25)
        wcs = "G54"
        try:
            gc_res = self.send_line("$G", allow_sync_wait=False, timeout=q_timeout)
            wcs = self._parse_active_wcs(gc_res.get("messages", []))
        except GrblDeviceError:
            pass
        except GrblTimeout:
            self._resync_after_timeout(resync_wait)
            return fallback, "fallback"
        try:
            off_res = self.send_line("$#", allow_sync_wait=False, timeout=q_timeout)
        except GrblTimeout:
            self._resync_after_timeout(resync_wait)
            return fallback, "fallback"
        except GrblDeviceError:
            return fallback, "fallback"
        wco = self._parse_work_offset(off_res.get("messages", []), wcs, axis_count)
        if wco is not None:
            return wco, "offsets"
        return fallback, "fallback"

    def _apply_wco(self, st: dict[str, Any], *, query_if_missing: bool) -> None:
        """Populate `st['wpos']` from `WCO:` or cached/`$#` offset, falling back to `[0,0,0]`."""
        if "WCO" in st["fields"]:
            try:
                self._last_wco = [float(x) for x in str(st["fields"]["WCO"]).split(",")]
                self._last_wco_source = "status"
                self._wco_queried = True
            except ValueError:
                pass
        if st["wpos"] is None and st["mpos"] is not None:
            if query_if_missing and self._last_wco is None and not self._wco_queried:
                state = str(st.get("state") or "")
                if not state.startswith(("Run", "Hold", "Door", "Home", "Jog")):
                    self._last_wco, self._last_wco_source = self._resolve_wco_from_controller(
                        len(st["mpos"])
                    )
            wco = self._last_wco if self._last_wco is not None else [0.0] * len(st["mpos"])
            src = (
                self._last_wco_source
                if self._last_wco is not None and self._last_wco_source is not None
                else "fallback"
            )
            if len(wco) >= len(st["mpos"]):
                st["wpos"] = [
                    round(m - w, 6)
                    for m, w in zip(st["mpos"], wco, strict=False)
                ]
                st["wpos_source"] = src

    # --- realtime ---
    def request_status(self) -> dict[str, Any]:
        """Send `?` (no newline) and parse the status report.

        LBK-33: an unparseable `<...>` report is a failed sample (counted and skipped),
        not an exception out of the reader.
        """
        self._write(b"?")
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            ln = self._read_line()
            if not ln:
                time.sleep(0.005)
                continue
            kind, _ = classify_line(ln)
            if kind == "status":
                try:
                    st = parse_status(ln)
                except (TypeError, ValueError):
                    self.malformed_status += 1
                    continue
                self._malformed_run = 0
                self._apply_wco(st, query_if_missing=True)
                self.last_status = st
                return st
        raise GrblTimeout(f"no status report within {self.timeout}s")

    def feed_hold(self) -> None:
        """`!` — immediate hold."""
        self._write(b"!")

    def cycle_start(self) -> None:
        """`~` — resume after feed hold."""
        self._write(b"~")

    def soft_reset(self, *, signal: bool = False) -> None:
        """Ctrl-X (0x18) — soft reset, aborting any active motion/laser.

        `signal=True` is for interventions issued from another thread (the watchdog,
        LBK-31a): it stamps the reset generation/time first, so an in-flight `send_line`
        wait is clamped to `abort_grace_s` instead of holding the stream worker to its
        original (motion-budget-long) deadline when the board does not ack the reset.
        """
        if signal:
            self._reset_generation += 1
            self._reset_at = time.monotonic()
        self._write(b"\x18")
        was_fallback = self._last_wco_source == "fallback"
        self._last_wco = None
        self._last_wco_source = None
        if not was_fallback:
            self._wco_queried = False
        self._stream_desynced = False
        self._job_extension_used_s = 0.0
        if self.motion is not None:
            self.motion.reset()

    def unlock(self) -> dict[str, Any]:
        """`$X` — clear an alarm lock."""
        return self.send_line("$X")

    def abort(self) -> None:
        """Always-live abort: feed hold then soft reset."""
        self._reset_generation += 1
        self._reset_at = time.monotonic()
        try:
            self.feed_hold()
            time.sleep(0.05)
        finally:
            self.soft_reset()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
