"""GRBL serial transport: probe and single-outstanding-ok streamer with realtime controls."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

import serial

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

    @property
    def healthy(self) -> bool:
        return self.ok and bool(self.banner) and bool(self.settings)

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
            "healthy": self.healthy,
            "ok": self.ok,
            "error": self.error,
        }
        return d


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
        elif key == "MPos":
            out["mpos"] = [float(x) for x in val.split(",")]
        elif key == "FS":
            f, sp = (val.split(",") + ["0"])[:2]
            out["fs"] = [float(f), float(sp)]
            out["feed"] = float(f)
            out["spindle"] = float(sp)
        else:
            out["fields"][key] = val
    return out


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
    """Open the port, drain reset boot noise, then query banner / $I / $$ / ? (read-only)."""
    factory = serial_factory or _default_factory
    result = ProbeResult(port=port)
    noise: list[str] = []
    try:
        conn = factory(port=port, baudrate=baud, timeout=0.1)
    except Exception as e:  # serial.SerialException and friends
        result.error = f"open failed: {e}"
        return result
    try:
        # Drain boot noise: opening the port toggles DTR/RTS and resets an ESP32.
        deadline = time.monotonic() + settle
        while time.monotonic() < deadline:
            line = _read_line(conn)
            if line:
                noise.append(line)
            else:
                time.sleep(0.01)

        def write_line(text: str) -> None:
            conn.write((text + _LINE_ENDING).encode("ascii"))
            conn.flush()

        # Nudge with an LF; the reply is the banner (or nothing on a silent port).
        write_line("")
        found, line = _read_until(
            conn, lambda ln: bool(parse_banner(ln)), timeout, sink=noise, stop_on_error=False
        )
        if not found:
            result.boot_noise = noise
            result.error = "no GRBL banner within timeout"
            return result
        result.banner = parse_banner(line)

        # Drain any trailing ok/banner lines already queued after the banner.
        while _read_line(conn):
            pass

        # $I → [KEY:VALUE]... ok (ignore a stray ok that arrives before any info line)
        write_line("$I")
        info_lines: list[str] = []
        found, line = _read_until(
            conn,
            lambda ln: ln.strip() == "ok"
            and any(_INFO_RE.match(x.strip()) for x in info_lines),
            timeout,
            sink=info_lines,
        )
        if not found:
            result.error = f"$I failed: {line or 'timeout'}"
            result.boot_noise = noise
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
            result.status = parse_status(line)

        result.boot_noise = noise
        result.ok = True
        return result
    except Exception as e:
        result.boot_noise = noise
        result.error = f"probe failed: {e}"
        return result
    finally:
        try:
            conn.close()
        except Exception:
            pass


class GrblStreamer:
    """Line streamer with single-outstanding-`ok` flow control and realtime controls."""

    def __init__(self, conn: Any, timeout: float = 2.0, line_ending: str = _LINE_ENDING):
        self.conn = conn
        self.timeout = timeout
        self.line_ending = line_ending
        self.last_status: dict[str, Any] | None = None
        self.messages: list[str] = []

    # --- low level ---
    def _write(self, data: bytes) -> None:
        self.conn.write(data)
        self.conn.flush()

    def _read_line(self) -> str:
        return _read_line(self.conn)

    def send_line(self, line: str) -> dict[str, Any]:
        """Send one line and wait for ok/error/ALARM. Raises GrblDeviceError/GrblTimeout."""
        line = line.strip()
        if not line:
            return {"line": line, "ok": True, "status": "blank", "messages": []}
        self._write((line + self.line_ending).encode("ascii"))
        deadline = time.monotonic() + self.timeout
        messages: list[str] = []
        while time.monotonic() < deadline:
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
                self.last_status = parse_status(ln)
                continue
            if kind == "info":
                self.messages.append(ln)
                messages.append(ln)
            elif kind == "banner":
                continue
            else:
                messages.append(ln)
        raise GrblTimeout(f"no ok for {line!r} within {self.timeout}s")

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

    # --- realtime ---
    def request_status(self) -> dict[str, Any]:
        """Send `?` (no newline) and parse the status report."""
        self._write(b"?")
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            ln = self._read_line()
            if not ln:
                time.sleep(0.005)
                continue
            kind, _ = classify_line(ln)
            if kind == "status":
                self.last_status = parse_status(ln)
                return self.last_status
        raise GrblTimeout(f"no status report within {self.timeout}s")

    def feed_hold(self) -> None:
        """`!` — immediate hold."""
        self._write(b"!")

    def cycle_start(self) -> None:
        """`~` — resume after feed hold."""
        self._write(b"~")

    def soft_reset(self) -> None:
        """Ctrl-X (0x18) — soft reset, aborting any active motion/laser."""
        self._write(b"\x18")

    def unlock(self) -> dict[str, Any]:
        """`$X` — clear an alarm lock."""
        return self.send_line("$X")

    def abort(self) -> None:
        """Always-live abort: feed hold then soft reset."""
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
