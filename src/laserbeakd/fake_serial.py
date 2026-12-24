"""Fake GRBL serial device for tests (no hardware). Speaks the subset the daemon uses.

Simulates a GRBL 1.1h vendor fork: banner + boot noise on open/reset, $I, $$, $G, $#,
`?` status, `!` feed hold, `~` cycle start, 0x18 soft reset, $X unlock, $H homing, $n=v
writes, and G-code lines answered with `ok` / `error:N` / `ALARM:N`.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections import deque

_WORD_RE = re.compile(r"([A-Z])(-?\d+(?:\.\d+)?)")

DEFAULT_SETTINGS: dict[str, float] = {
    "0": 10,
    "10": 0,
    "20": 0,
    "21": 1,
    "22": 1,
    "23": 3,
    "30": 1000,
    "31": 0,
    "32": 1,
    "110": 1000,
    "111": 1000,
    "130": 55,
    "131": 55,
}


class FakeGrblSerial:
    """In-memory stand-in for serial.Serial with a GRBL firmware model."""

    def __init__(
        self,
        *,
        banner: str = "Grbl 1.1h ['$' for help]",
        producer: str = "THMG LS WIFI V1.1",
        version: str = "1.1h.20190825:",
        settings: dict[str, float] | None = None,
        boot_noise: list[str] | None = None,
        state: str = "Idle",
        line_ending_mode: str = "lf",
        stall_after: int | None = None,
        reply_delay: float = 0.0,
        run_feed: float | None = None,
        run_spindle: float = 0.0,
        error_on: str | None = None,
        laser_sync: bool = False,
        rapid_feed: float = 1000.0,
        reset_on_open: bool = True,
        banner_on_nudge: bool = True,
        reset_ok: bool = False,
        planner_time_scale: float = 1.0,
        planner_blocks: int | None = None,
    ):
        self.banner = banner
        self.producer = producer
        self.version = version
        self.settings: dict[str, float] = dict(DEFAULT_SETTINGS if settings is None else settings)
        self.boot_noise = (
            ["ESP-ROM:esp32s3-20210327", "E (43) efuse: Range of data does not match"]
            if boot_noise is None
            else list(boot_noise)
        )
        self.state = state
        self.line_ending_mode = line_ending_mode  # "lf" or "crlf-double-ok" (vendor quirk)
        self.stall_after = stall_after
        self.reply_delay = reply_delay
        self.run_feed = run_feed
        self.run_spindle = run_spindle
        self.error_on = error_on
        # GRBL 1.1h laser mode ($32=1) planner sync: spindle on/off, S changes and
        # G0<->G1 switches while the beam is on withhold `ok` until the planner drains.
        self.laser_sync = laser_sync
        self.rapid_feed = rapid_feed
        self.is_open = True
        self.timeout = 0.1
        self.closed = False
        self.written: list[bytes] = []
        self._out: deque[str] = deque()
        self._buf = ""
        self._welcomed = False
        self._line_count = 0
        self._lock = threading.Lock()
        # opening the port resets the ESP32 (not all boards do: the T1 Pro does not)
        self._reset_pending = reset_on_open
        self._banner_on_nudge = banner_on_nudge
        # a real GRBL soft reset flushes the sender with a bare `ok` after the banner
        self.reset_ok = reset_ok
        # test-only: compress/slow the planner drain time without changing the gcode
        self.planner_time_scale = float(planner_time_scale)
        # GRBL 1.1 has a 16-block planner. When `planner_blocks` is set the fake models
        # the buffer: a line whose block does not fit withholds its `ok` until the block
        # at the head of the planner has finished and freed a slot (LBK-45). Each block's
        # duration is kept in `planner_time_scale`-compressed seconds.
        self.planner_blocks = planner_blocks
        self._blocks: deque[float] = deque()
        self._blocks_at = time.monotonic()
        # planner / modal model (only meaningful when laser_sync models firmware sync)
        self._planner_s = 0.0
        self._planner_at = time.monotonic()
        self._pending_ok_at: float | None = None
        self._pos = (0.0, 0.0)
        self._feed: float | None = None
        self._motion_mode = "G0"
        self._spindle_on = False
        self._motion_running = False

    # --- pyserial-compatible surface ---
    @property
    def in_waiting(self) -> int:
        with self._lock:
            return sum(len(x) + 1 for x in self._out)

    def reset_input_buffer(self) -> None:
        with self._lock:
            self._out.clear()
            self._pending_ok_at = None

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        self.is_open = False

    def readline(self) -> bytes:
        with self._lock:
            if self._pending_ok_at is not None and time.monotonic() >= self._pending_ok_at:
                # the planner drained: the withheld `ok` is released now (status lines
                # queued in the meantime are answered immediately, like real GRBL)
                self._pending_ok_at = None
                self._drain_blocks()
                self._out.append("ok")
            pending = bool(self._out)
        if pending and self.reply_delay:
            time.sleep(self.reply_delay)
        with self._lock:
            if not self._out:
                return b""
            return (self._out.popleft() + "\n").encode("ascii", errors="replace")

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            if not self._out:
                return b""
            data = self._out.popleft().encode("ascii", errors="replace")
            return data[:size]

    def write(self, data: bytes) -> int:
        text = data.decode("ascii", errors="replace") if isinstance(data, bytes) else str(data)
        with self._lock:
            self.written.append(data if isinstance(data, bytes) else data.encode())
            if self._reset_pending:
                self._reset_pending = False
                self._on_reset()
            for ch in text:
                if ch == "\x18":
                    self._on_reset()
                    continue
                if ch == "?" and not self._buf:
                    self._emit(self._status_line())
                    continue
                if ch == "!" and not self._buf:
                    self.state = "Hold"
                    continue
                if ch == "~" and not self._buf:
                    self.state = "Run"
                    continue
                if ch == "\r":
                    # vendor fork treating CR as a line end -> double ok quirk on CRLF
                    if self.line_ending_mode == "crlf-double-ok":
                        self._process(self._buf)
                        self._buf = ""
                    continue
                if ch == "\n":
                    line = self._buf
                    self._buf = ""
                    self._process(line)
                    continue
                self._buf += ch
        return len(data) if hasattr(data, "__len__") else 0

    # --- firmware model ---
    def _emit(self, line: str) -> None:
        if line is not None:
            self._out.append(line)

    def _on_reset(self) -> None:
        for n in self.boot_noise:
            self._emit(n)
        if self.banner:
            self._emit(self.banner)
        if self.reset_ok:
            self._emit("ok")
        self.state = "Idle"
        self._planner_s = 0.0
        self._planner_at = time.monotonic()
        self._blocks.clear()
        self._blocks_at = time.monotonic()
        self._pending_ok_at = None
        self._pos = (0.0, 0.0)
        self._feed = None
        self._motion_mode = "G0"
        self._spindle_on = False
        self._motion_running = False

    # --- laser-mode planner model ---
    def _drain_planner(self) -> None:
        now = time.monotonic()
        dt = now - self._planner_at
        if dt > 0:
            self._planner_s = max(0.0, self._planner_s - dt)
            self._planner_at = now

    def _model_gcode(self, cmd: str) -> bool:
        """Update the planner model; return True when GRBL would planner-sync this line."""
        self._drain_planner()
        codes: dict[str, list[float]] = {letter: [] for letter in "GMXYFS"}
        for letter, value in _WORD_RE.findall(cmd):
            if letter in codes:
                codes[letter].append(float(value))
        sync = False
        for m in codes["M"]:
            if m in (3.0, 4.0):
                self._spindle_on = True
                sync = True
            elif m == 5.0:
                self._spindle_on = False
                sync = True
        if codes["S"] and self._spindle_on:
            sync = True
        mode: str | None = None
        if any(float(g).is_integer() and int(g) == 0 for g in codes["G"]):
            mode = "G0"
        if any(float(g).is_integer() and int(g) == 1 for g in codes["G"]):
            mode = "G1"
        if mode is not None:
            if mode != self._motion_mode and self._spindle_on:
                sync = True
            self._motion_mode = mode
        if codes["F"]:
            self._feed = codes["F"][-1]
        if codes["X"] or codes["Y"]:
            x = codes["X"][-1] if codes["X"] else self._pos[0]
            y = codes["Y"][-1] if codes["Y"] else self._pos[1]
            dist = math.hypot(x - self._pos[0], y - self._pos[1])
            self._pos = (x, y)
            feed = self.rapid_feed if self._motion_mode == "G0" else (self._feed or 0.0)
            if dist > 0 and feed > 0:
                dur = dist * 60.0 / feed
                self._planner_s = min(60.0, self._planner_s + dur)
                if self.planner_blocks is not None:
                    self._drain_blocks()
                    self._blocks.append(dur * self.planner_time_scale)
        return sync

    def _drain_blocks(self) -> None:
        """Pop the planner blocks that have finished executing (LBK-45)."""
        now = time.monotonic()
        dt = max(0.0, now - self._blocks_at)
        self._blocks_at = now
        while dt > 0.0 and self._blocks:
            if self._blocks[0] <= dt:
                dt -= self._blocks[0]
                self._blocks.popleft()
            else:
                self._blocks[0] -= dt
                dt = 0.0

    def _emit_ok(self, sync: bool) -> None:
        if self.laser_sync and self.planner_blocks is not None:
            # LBK-48 / D6-6: unified block-buffer model when planner_blocks is set.
            # Real GRBL 1.1's 16-block ring buffer acks 15 blocks (14 queued + 1 executing)
            # and withholds the 16th block once >= planner_blocks are buffered.
            self._drain_blocks()
            if sync:
                if self._blocks:
                    self._pending_ok_at = time.monotonic() + sum(self._blocks)
                    return
            elif len(self._blocks) >= self.planner_blocks:
                self._pending_ok_at = time.monotonic() + self._blocks[0]
                return
        elif sync and self.laser_sync:
            self._drain_planner()
            if self._planner_s > 0:
                # ok is withheld until the planner drains; realtime `?` status reports are
                # still answered immediately (a parked head with the beam on can be seen)
                self._pending_ok_at = time.monotonic() + self._planner_s * self.planner_time_scale
                return
        self._emit("ok")

    def _status_line(self) -> str:
        if self._motion_running and self.state == "Run":
            self._drain_planner()
            self._drain_blocks()
            if self._planner_s <= 0 and not self._blocks and self._pending_ok_at is None:
                self.state = "Idle"
                self._motion_running = False
        if self.state in ("Run", "Hold", "Idle"):
            coords = "0.000,0.000,0.000"
            if self.state == "Idle":
                feed, spindle = 0, 0
            else:
                feed = self.run_feed if self.run_feed is not None else self.settings.get("110", 0)
                spindle = self.run_spindle
            return f"<{self.state}|WPos:{coords}|FS:{feed},{spindle}|Pn:XYZ>"
        return f"<{self.state}>"

    def _process(self, line: str) -> None:
        cmd = line.strip().upper()  # GRBL accepts lowercase G-code; normalise like the firmware
        if self.stall_after is not None and self._line_count >= self.stall_after:
            return  # simulate a dropped reply / dead board
        if cmd == "":
            if not self._welcomed:
                self._welcomed = True
                if self._banner_on_nudge and self.banner:
                    self._emit(self.banner)
            self._emit("ok")
            return
        self._line_count += 1
        sync = False
        if self.error_on is not None and cmd == self.error_on:
            self._emit("error:20")
            return
        if cmd == "$I":
            self._emit(f"[PRODUCER:{self.producer}]")
            self._emit(f"[VER:{self.version}]")
            self._emit("[OPT:V,15,128]")
        elif cmd == "$$":
            for k, v in self.settings.items():
                self._emit(f"${k}={int(v) if float(v).is_integer() else v}")
        elif cmd == "$G":
            self._emit("[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]")
        elif cmd == "$#":
            self._emit("[G54:0.000,0.000,0.000]")
        elif cmd == "$X":
            self.state = "Idle"
        elif cmd == "$H":
            if self.state == "Alarm":
                self._emit("ALARM:1")
                self._emit("Homing fail")
                return
            self.state = "Idle"
            self._planner_s = 0.0
            self._planner_at = time.monotonic()
            self._blocks.clear()
            self._blocks_at = time.monotonic()
            self._pos = (0.0, 0.0)
            self._emit("[MSG:Home]")
        elif cmd.startswith("$") and "=" in cmd:
            key, _, val = cmd[1:].partition("=")
            try:
                float(val)
                int(key)
            except ValueError:
                self._emit("error:3")
                return
            self.settings[key] = int(val) if "." not in val else float(val)
        elif cmd.startswith("$"):
            self._emit("error:3")
            return
        elif cmd[0] in "GMFST":
            if self.state == "Alarm":
                self._emit("ALARM:2")
                return
            if cmd.startswith(("G0", "G1")):
                self.state = "Run"
                if self.laser_sync:
                    self._motion_running = True
            sync = self._model_gcode(cmd)
            if not self.laser_sync and cmd in ("M5", "M2", "M30") and self.state == "Run":
                self.state = "Idle"
        else:
            self._emit("error:20")
            return
        self._emit_ok(sync)
